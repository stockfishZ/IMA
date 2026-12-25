"""Visual grounding refinement, target cache, and screen annotation mixin."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time
from typing import Any

from ima.client.gateway_client import GatewayClient
from ima.client.gemini_client import GeminiClient
from ima.models import (
    ActionProposal,
    CaptureResult,
    PermissionTier,
)
from ima.vision.change_gate import (
    diff_score,
    thumbnail,
)
from ima.vision.grounding_refine import (
    RefineOutcome,
    apply_zoom_relative_payload,
    box_around_point,
    is_canvas_dismiss_label,
    normalize_box_2d,
    refine_annotation_payload,
    refine_gui_target,
)
from ima.vision.guide_grammar import (
    AnnotationKind,
    parse_annotations,
    rect_from_window_bounds,
    resolve_element_annotations,
)
from ima.controller.prompt_helpers import (
    _DESIGNATOR_TOKEN_RE,
    _build_action_proposal,
    _capture_window_rect,
    _client_model_name,
    _map_norm_box,
)

log = logging.getLogger("ima.main")

_REFINED_TARGET_CACHE_MAX = 16
_REFINED_TARGET_TTL_S = 90.0
_REFINED_TARGET_MAX_MAD = 15.0
_REFINED_WINDOW_SHIFT_FRAC = 0.10


class GroundingMixin:
    """Annotation/GUI target refinement, cache, and inspect_region mixin."""

    async def _refine_model_call(self, messages: list[dict[str, Any]]) -> str:
        """Issue one tool-less refinement request through the active backend client."""
        client = self.gateway_client
        if client is None:
            return ""
        kwargs: dict[str, Any] = {"tools": None}
        if isinstance(client, GeminiClient):
            kwargs.update({"temperature": 0.0, "max_tokens": 1024, "thinking_level": "low"})
        elif isinstance(client, GatewayClient):
            kwargs.update({"temperature": 0.0, "max_tokens": 256})
        else:
            try:
                sig = inspect.signature(client.stream_chat)
                has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                if has_var_kw or "temperature" in sig.parameters:
                    kwargs["temperature"] = 0.0
                if has_var_kw or "max_tokens" in sig.parameters:
                    kwargs["max_tokens"] = 256
                if has_var_kw or "thinking_level" in sig.parameters:
                    kwargs["thinking_level"] = "low"
            except (TypeError, ValueError):
                pass
        chunks: list[str] = []
        async for ev in client.stream_chat(messages, **kwargs):
            ev_type = ev.get("type")
            if ev_type == "delta":
                chunks.append(str(ev.get("content") or ""))
            elif ev_type == "error":
                return ""
            elif ev_type == "done":
                if self._active_turn_clock is not None:
                    self._active_turn_clock.add_usage(ev.get("usage"), model=_client_model_name(client))
                break
        return "".join(chunks)

    async def _maybe_refine_annotate_payload(
        self,
        prop: ActionProposal,
        cap: CaptureResult | None,
        *,
        context: str = "",
    ) -> ActionProposal:
        """Run code-side native-crop refinement for box_2d/point_2d annotations when enabled."""
        if (
            not self.settings.guide_overlay_enabled
            or not self.settings.guide_refine_enabled
            or self.gateway_client is None
            or cap is None
        ):
            return prop
        native_img = getattr(cap, "native_image", None)
        if native_img is None:
            return prop
        decision = self.policy.evaluate(prop)
        if not decision.allowed or decision.requires_approval:
            return prop
        try:
            new_payload, outcomes = await refine_annotation_payload(
                prop.payload,
                native_img,
                self._refine_model_call,
                timeout=self.settings.guide_refine_timeout_s,
                context=context,
                max_concurrency=3,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("Grounding refine hook skipped: %s", exc)
            return prop
        if not outcomes:
            return prop
        for outcome in outcomes:
            self._record_refined_target(cap, outcome.target, outcome.refined)
        log.debug("Refined %d annotation(s): %s", len(outcomes), outcomes)
        return prop.model_copy(update={"payload": new_payload})

    def _prune_refined_targets(self, now: float | None = None) -> None:
        cur = time.monotonic() if now is None else now
        self._last_refined_targets = [
            entry
            for entry in self._last_refined_targets
            if (cur - float(entry.get("timestamp", 0.0))) <= _REFINED_TARGET_TTL_S
        ][-_REFINED_TARGET_CACHE_MAX:]

    def _sync_refined_cache_window(self, cap: CaptureResult | None) -> bool:
        """Clear refined target & inspect-crop caches when hwnd changes or size shifts >10%."""
        if cap is None or cap.window is None:
            return False
        hwnd = int(cap.window.hwnd)
        win_rect = _capture_window_rect(cap)
        if win_rect is not None:
            w, h = int(win_rect[2]), int(win_rect[3])
        else:
            w, h = int(getattr(cap, "width", 0) or 0), int(getattr(cap, "height", 0) or 0)
        new_state = (hwnd, w, h)
        cleared = False
        prev_state = self._last_refined_window_state
        if prev_state is not None:
            prev_hwnd, prev_w, prev_h = prev_state
            hwnd_changed = hwnd != prev_hwnd
            w_shifted = prev_w > 0 and w > 0 and (abs(w - prev_w) / float(prev_w)) > _REFINED_WINDOW_SHIFT_FRAC
            h_shifted = prev_h > 0 and h > 0 and (abs(h - prev_h) / float(prev_h)) > _REFINED_WINDOW_SHIFT_FRAC
            if hwnd_changed or w_shifted or h_shifted:
                if self._last_refined_targets or self._last_inspect_crop is not None:
                    log.info(
                        "Cleared refined target cache (window state %s -> %s)",
                        prev_state,
                        new_state,
                    )
                self._last_refined_targets.clear()
                self._last_inspect_crop = None
                cleared = True
        self._last_refined_window_state = new_state
        return cleared

    @staticmethod
    def _capture_thumbnail(cap: CaptureResult | None) -> Any:
        if cap is None:
            return None
        img = getattr(cap, "native_image", None)
        if img is not None:
            try:
                return thumbnail(img)
            except Exception:
                return None
        raw_bytes = getattr(cap, "image_bytes", None)
        if raw_bytes:
            try:
                import io
                from PIL import Image

                with Image.open(io.BytesIO(raw_bytes)) as opened:
                    opened.load()
                    return thumbnail(opened)
            except Exception:
                return None
        return None

    def _record_refined_target(
        self,
        cap: CaptureResult | None,
        label: str,
        norm_box: tuple[float, float, float, float],
    ) -> None:
        target = (label or "").strip()
        if not target or cap is None or cap.window is None:
            return
        now = time.monotonic()
        self._sync_refined_cache_window(cap)
        self._prune_refined_targets(now)
        hwnd = int(cap.window.hwnd)
        if self._last_refined_targets and any(int(e.get("hwnd", 0)) != hwnd for e in self._last_refined_targets):
            self._last_refined_targets.clear()
        norm_low = target.lower()
        self._last_refined_targets = [
            e for e in self._last_refined_targets if str(e.get("label", "")).lower() != norm_low
        ]
        phys_rect = _map_norm_box(list(norm_box), _capture_window_rect(cap))
        self._last_refined_targets.append(
            {
                "hwnd": hwnd,
                "label": target,
                "norm_box": tuple(float(v) for v in norm_box),
                "phys_rect": phys_rect,
                "timestamp": now,
                "thumb": self._capture_thumbnail(cap),
            }
        )
        if len(self._last_refined_targets) > _REFINED_TARGET_CACHE_MAX:
            del self._last_refined_targets[: len(self._last_refined_targets) - _REFINED_TARGET_CACHE_MAX]

    def _lookup_cached_refined_target(
        self,
        cap: CaptureResult | None,
        label: str,
        prompt: str,
    ) -> dict[str, Any] | None:
        if cap is None or cap.window is None or not self._last_refined_targets:
            return None
        if self._sync_refined_cache_window(cap):
            return None
        now = time.monotonic()
        self._prune_refined_targets(now)
        if not self._last_refined_targets:
            return None
        hwnd = int(cap.window.hwnd)
        if any(int(e.get("hwnd", 0)) != hwnd for e in self._last_refined_targets):
            self._last_refined_targets.clear()
            return None
        label_low = (label or "").strip().lower()
        prompt_low = (prompt or "").strip().lower()
        label_desigs = {m.lower() for m in _DESIGNATOR_TOKEN_RE.findall(label_low)}
        prompt_desigs = {m.lower() for m in _DESIGNATOR_TOKEN_RE.findall(prompt_low)}
        cur_thumb = self._capture_thumbnail(cap)
        for entry in reversed(self._last_refined_targets):
            cached_label = str(entry.get("label") or "").strip().lower()
            if not cached_label:
                continue
            matched = False
            if label_low and cached_label == label_low:
                matched = True
            elif len(cached_label) >= 2 and (
                (label_low and re.search(rf"\b{re.escape(cached_label)}\b", label_low))
                or (prompt_low and re.search(rf"\b{re.escape(cached_label)}\b", prompt_low))
            ):
                matched = True
            elif len(label_low) >= 2 and re.search(rf"\b{re.escape(label_low)}\b", cached_label):
                matched = True
            else:
                cached_desigs = {m.lower() for m in _DESIGNATOR_TOKEN_RE.findall(cached_label)}
                if cached_desigs and (cached_desigs & (label_desigs or prompt_desigs)):
                    matched = True
            if not matched:
                continue
            entry_thumb = entry.get("thumb")
            if entry_thumb is not None and cur_thumb is not None:
                try:
                    if diff_score(entry_thumb, cur_thumb) > _REFINED_TARGET_MAX_MAD:
                        return None
                except Exception:
                    pass
            return entry
        return None

    async def _maybe_refine_gui_proposal_detailed(
        self,
        raw_ev: dict[str, Any],
        prop: ActionProposal,
        cap: CaptureResult | None,
        *,
        context: str = "",
        grounding_source: str | None = None,
    ) -> tuple[ActionProposal, RefineOutcome | None]:
        """Refine non-element_id GUI targets and return ``(proposal, outcome)``."""
        source = str(grounding_source or "").strip().lower()
        if source in ("uia", "rust_uia", "ocr"):
            return prop, None
        if (
            not self.settings.guide_refine_enabled
            or self.gateway_client is None
            or cap is None
        ):
            return prop, None
        native_img = getattr(cap, "native_image", None)
        if native_img is None:
            return prop, None
        raw_args = raw_ev.get("arguments")
        if not isinstance(raw_args, dict):
            return prop, None
        raw_eid = raw_args.get("element_id")
        if raw_eid is not None and str(raw_eid).strip():
            return prop, None
        if raw_args.get("zoom_relative"):
            return prop, None
        raw_label = str(raw_args.get("label") or "").strip()
        if raw_label and is_canvas_dismiss_label(raw_label):
            return prop, None
        if (
            normalize_box_2d(raw_args.get("box_2d")) is None
            and box_around_point(raw_args.get("point_2d") or raw_args.get("start_point_2d")) is None
        ):
            return prop, None

        seed_override: tuple[float, float, float, float] | None = None
        cached = self._lookup_cached_refined_target(cap, raw_label, context)
        if cached is not None:
            raw_norm = cached.get("norm_box")
            if isinstance(raw_norm, (tuple, list)) and len(raw_norm) == 4:
                seed_override = (float(raw_norm[0]), float(raw_norm[1]), float(raw_norm[2]), float(raw_norm[3]))
                log.info(
                    "Seeded refine from cached annotation: target=%r cached_label=%r norm_box=%s",
                    raw_label or context[:60],
                    cached.get("label"),
                    [round(v) for v in seed_override],
                )
        try:
            refine_kwargs: dict[str, Any] = {}
            if source == "pixel":
                refine_kwargs["tight_only"] = True
            updated_args, outcome = await refine_gui_target(
                prop.action_type.value,
                raw_args,
                native_img,
                self._refine_model_call,
                timeout=self.settings.guide_refine_timeout_s,
                context=context,
                seed_box_override=seed_override,
                **refine_kwargs,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("GUI grounding refine hook skipped: %s", exc)
            return prop, None
        if outcome is not None and outcome.not_found:
            return prop, outcome
        if updated_args is raw_args:
            return prop, None
        if outcome is not None:
            self._record_refined_target(cap, outcome.target or raw_label, outcome.refined)
        rebuilt = _build_action_proposal(
            {**raw_ev, "arguments": updated_args},
            cap,
            inspect_crop=self._last_inspect_crop,
        )
        return (rebuilt if rebuilt is not None else prop), outcome

    async def _maybe_refine_gui_proposal(
        self,
        raw_ev: dict[str, Any],
        prop: ActionProposal,
        cap: CaptureResult | None,
        *,
        context: str = "",
    ) -> ActionProposal:
        """Refine non-element_id GUI click/drag/scroll targets via native-resolution crops."""
        rebuilt, _ = await self._maybe_refine_gui_proposal_detailed(
            raw_ev,
            prop,
            cap,
            context=context,
        )
        return rebuilt

    def _execute_annotate_screen(self, prop: ActionProposal, cap: CaptureResult | None) -> str:
        """Validate and render read-only Guide Mode annotations on the Qt overlay."""
        if not self.settings.guide_overlay_enabled:
            return "Guide Mode screen annotations are disabled in settings."

        decision = self.policy.evaluate(prop)
        if not decision.allowed or decision.requires_approval:
            if decision.tier == PermissionTier.HARD_BLOCKED:
                self.audit.record(
                    self.audit.make_record(
                        session_id=self.session_id,
                        tier=decision.tier,
                        action_type=prop.action_type.value,
                        decision="blocked_policy",
                        payload=prop.payload,
                        target_app=prop.target_window.process_name if prop.target_window else None,
                        target_hwnd=prop.target_window.hwnd if prop.target_window else None,
                        result_status=decision.reason,
                    )
                )
            return f"Blocked by local safety policy: {decision.reason}"

        effective_payload = prop.payload
        if self._last_inspect_crop is not None:
            crop_rect, crop_img_size = self._last_inspect_crop
            effective_payload = apply_zoom_relative_payload(effective_payload, crop_rect, crop_img_size)
        else:
            effective_payload = apply_zoom_relative_payload(effective_payload, None, None)

        parsed = parse_annotations(effective_payload)
        if not parsed:
            return "Blocked by local safety policy: Empty or invalid annotation payload"

        target_rect: tuple[float, float, float, float] | None = None
        dpi_scale: float | None = None
        source_size: tuple[float, float] | None = None
        if cap is not None:
            if cap.window_rect is not None and cap.window_rect[2] > 0 and cap.window_rect[3] > 0:
                target_rect = (
                    float(cap.window_rect[0]),
                    float(cap.window_rect[1]),
                    float(cap.window_rect[2]),
                    float(cap.window_rect[3]),
                )
            elif cap.window is not None and cap.window.rect[2] > cap.window.rect[0] and cap.window.rect[3] > cap.window.rect[1]:
                r = rect_from_window_bounds(cap.window.rect)
                target_rect = (float(r[0]), float(r[1]), float(r[2]), float(r[3]))
            if cap.dpi_scale > 0:
                dpi_scale = float(cap.dpi_scale)
            if cap.width > 0 and cap.height > 0:
                source_size = (float(cap.width), float(cap.height))

        effective_dpi = dpi_scale if dpi_scale is not None else self.guide_overlay.resolve_dpi_scale(target_rect)
        resolved = resolve_element_annotations(
            parsed,
            getattr(cap, "ui_elements", None) if cap is not None else None,
            dpi_scale=effective_dpi,
        )
        if not resolved:
            return "No matching annotations or UI elements could be resolved on screen."

        if all(ann.kind == AnnotationKind.CLEAR for ann in resolved):
            self.guide_overlay.clear()
            result_msg = "Cleared screen annotations."
        elif all(ann.kind in (AnnotationKind.ERASE, AnnotationKind.CLEAR) for ann in resolved):
            remaining = self.guide_overlay.add_annotations(
                resolved,
                target_rect=target_rect,
                dpi_scale=dpi_scale,
                source_size=source_size,
            )
            result_msg = f"Updated screen annotations ({len(remaining)} active)."
        else:
            shown = self.guide_overlay.show_annotations(
                resolved,
                target_rect=target_rect,
                dpi_scale=dpi_scale,
                source_size=source_size,
            )
            result_msg = f"Displayed {len(shown)} screen annotation(s)."

        self.audit.record(
            self.audit.make_record(
                session_id=self.session_id,
                tier=decision.tier,
                action_type=prop.action_type.value,
                decision="auto_read",
                payload=effective_payload,
                target_app=cap.window.process_name if cap is not None else None,
                target_hwnd=cap.window.hwnd if cap is not None else None,
                result_status="ok",
            )
        )
        return result_msg

    @staticmethod
    def _prepare_inspect_region(
        prop: ActionProposal,
        cap: CaptureResult | None,
    ) -> tuple[str, tuple[str, list[int]] | None, tuple[tuple[int, int, int, int], tuple[int, int]] | None, str | None]:
        """Pure CPU helper: crop and 2x-upscale a native screenshot region for VLM inspection."""
        import base64
        import io
        from PIL import Image

        if cap is None:
            return "No captured screenshot available to inspect.", None, None, None

        try:
            args = json.loads(prop.payload or "{}")
        except ValueError:
            return "Invalid inspect_region arguments.", None, None, None
        raw_box = args.get("box_2d")
        if not isinstance(raw_box, (list, tuple)) or len(raw_box) != 4:
            return "inspect_region requires box_2d=[ymin, xmin, ymax, xmax].", None, None, None
        try:
            y0, x0, y1, x1 = (float(raw_box[0]), float(raw_box[1]), float(raw_box[2]), float(raw_box[3]))
        except (TypeError, ValueError):
            return "Invalid box_2d coordinates.", None, None, None

        ymin, ymax = sorted((max(0.0, min(1000.0, y0)), max(0.0, min(1000.0, y1))))
        xmin, xmax = sorted((max(0.0, min(1000.0, x0)), max(0.0, min(1000.0, x1))))
        # Add 15% contextual padding around requested crop
        pad_y = max(20.0, (ymax - ymin) * 0.15)
        pad_x = max(20.0, (xmax - xmin) * 0.15)
        pymin = max(0, int(round(ymin - pad_y)))
        pxmin = max(0, int(round(xmin - pad_x)))
        pymax = min(1000, int(round(ymax + pad_y)))
        pxmax = min(1000, int(round(xmax + pad_x)))
        if pymax <= pymin or pxmax <= pxmin:
            return "Empty inspect_region bounds.", None, None, None

        img = getattr(cap, "native_image", None)
        if img is None:
            try:
                img = Image.open(io.BytesIO(cap.image_bytes)).convert("RGB")
            except Exception as exc:
                return f"Failed to decode capture image: {exc}", None, None, None

        w, h = img.size
        cx0 = max(0, min(w - 1, int(pxmin / 1000.0 * w)))
        cy0 = max(0, min(h - 1, int(pymin / 1000.0 * h)))
        cx1 = max(cx0 + 1, min(w, int(pxmax / 1000.0 * w)))
        cy1 = max(cy0 + 1, min(h, int(pymax / 1000.0 * h)))
        crop = img.crop((cx0, cy0, cx1, cy1))
        scale = 2.0
        longest = max(crop.size) * scale
        if longest > 1440:
            scale = 1440.0 / max(1, max(crop.size))
        if scale > 1.05:
            crop = crop.resize(
                (max(1, round(crop.width * scale)), max(1, round(crop.height * scale))),
                Image.Resampling.LANCZOS,
            )

        buf = io.BytesIO()
        try:
            crop.save(buf, "WEBP", quality=88, method=1)
            mime = "image/webp"
        except Exception:
            buf = io.BytesIO()
            crop.save(buf, "PNG", optimize=False)
            mime = "image/png"
        uri = f"data:{mime};base64,{base64.b64encode(buf.getvalue()).decode('ascii')}"
        box_norm = [pymin, pxmin, pymax, pxmax]
        return (
            f"Zoomed native crop ready covering full-window box_2d={box_norm}. "
            "Use this zoomed image to verify the exact target before calling annotate_screen or "
            "GUI actions (click, double_click, right_click, move_mouse, drag) — you may pass "
            "zoom_relative: true with coordinates relative to this crop.",
            (uri, box_norm),
            ((cx0, cy0, cx1, cy1), (w, h)),
            f"box_2d={box_norm}",
        )

    def _execute_inspect_region(
        self,
        prop: ActionProposal,
        cap: CaptureResult | None,
    ) -> tuple[str, tuple[str, list[int]] | None]:
        """Crop and 2x-upscale a native-resolution screen region for follow-up VLM inspection."""
        decision = self.policy.evaluate(prop)
        if not decision.allowed or decision.requires_approval:
            if decision.tier == PermissionTier.HARD_BLOCKED:
                self.audit.record(
                    self.audit.make_record(
                        session_id=self.session_id,
                        tier=decision.tier,
                        action_type=prop.action_type.value,
                        decision="blocked_policy",
                        payload=prop.payload,
                        target_app=prop.target_window.process_name if prop.target_window else None,
                        target_hwnd=prop.target_window.hwnd if prop.target_window else None,
                        result_status=decision.reason,
                    )
                )
            return f"Blocked by local safety policy: {decision.reason}", None

        out_txt, zoom_info, crop_meta, audit_payload = self._prepare_inspect_region(prop, cap)
        if crop_meta is not None:
            self._last_inspect_crop = crop_meta
        if audit_payload is not None:
            self.audit.record(
                self.audit.make_record(
                    session_id=self.session_id,
                    tier=decision.tier,
                    action_type=prop.action_type.value,
                    decision="auto_read",
                    payload=audit_payload,
                    target_app=cap.window.process_name if cap is not None else None,
                    target_hwnd=cap.window.hwnd if cap is not None else None,
                    result_status="ok",
                )
            )
        return out_txt, zoom_info
