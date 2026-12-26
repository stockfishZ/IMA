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
    _parse_refine_status,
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
_REFINED_TARGET_MAX_MAD = 3.0
_REFINED_WINDOW_SHIFT_FRAC = 0.10
_REFINE_MAX_TOKENS = 256
_REFINE_REASONING_RETRY_MAX_TOKENS = 768
_REFINE_DEFAULT_TIMEOUT_S = 2.5
_INSPECT_CROP_CACHE_MAX = 16
_INSPECT_MAX_AREA_FRAC = 0.80


def _usage_indicates_reasoning_or_starvation(
    usage: Any,
    *,
    max_tokens: int | None,
    text: str,
) -> bool:
    """Return True when token usage signals reasoning-token consumption or output budget exhaustion."""
    if not isinstance(usage, dict):
        return False
    details = usage.get("completion_tokens_details")
    if isinstance(details, dict):
        try:
            if int(details.get("reasoning_tokens") or 0) > 0:
                return True
        except (TypeError, ValueError):
            pass
    try:
        if int(usage.get("thoughtsTokenCount") or 0) > 0:
            return True
    except (TypeError, ValueError):
        pass
    if max_tokens is not None and max_tokens > 0 and not (text or "").strip():
        try:
            comp = int(usage.get("completion_tokens") or usage.get("candidatesTokenCount") or 0)
            if comp >= max_tokens:
                return True
        except (TypeError, ValueError):
            pass
    return False


def _mark_proposal_refine_fallback(prop: ActionProposal) -> ActionProposal:
    """Annotate a GUI ActionProposal JSON payload with ``refine_fallback=True``."""
    raw = (prop.payload or "").strip()
    if not raw.startswith("{"):
        return prop
    try:
        data = json.loads(raw)
    except ValueError:
        return prop
    if not isinstance(data, dict):
        return prop
    data["refine_fallback"] = True
    return prop.model_copy(update={"payload": json.dumps(data, ensure_ascii=False)})


class GroundingMixin:
    """Annotation/GUI target refinement, cache, and inspect_region mixin."""

    def _inspect_crop_store(self) -> dict[str, tuple[tuple[int, int, int, int], tuple[int, int]]]:
        store = getattr(self, "_inspect_crops", None)
        if not isinstance(store, dict):
            store = {}
            self._inspect_crops = store
        return store

    def _register_inspect_crop(
        self,
        crop_meta: tuple[tuple[int, int, int, int], tuple[int, int]],
        *,
        crop_id: str | None = None,
    ) -> str:
        """Store an inspect_region crop under a unique ``crop_id`` while preserving ``_last_inspect_crop``."""
        store = self._inspect_crop_store()
        key = str(crop_id or "").strip()
        if not key:
            (cx0, cy0, cx1, cy1), _ = crop_meta
            key = f"crop_{cx0}_{cy0}_{cx1}_{cy1}"
        store.pop(key, None)
        store[key] = crop_meta
        while len(store) > _INSPECT_CROP_CACHE_MAX:
            oldest = next(iter(store))
            store.pop(oldest, None)
        self._last_inspect_crop = crop_meta
        return key

    def _resolve_inspect_crop(
        self,
        crop_id: str | None = None,
    ) -> tuple[tuple[int, int, int, int], tuple[int, int]] | None:
        """Look up a crop by ``crop_id``, falling back to ``_last_inspect_crop``."""
        key = str(crop_id or "").strip()
        if key:
            found = self._inspect_crop_store().get(key)
            if found is not None:
                return found
        return getattr(self, "_last_inspect_crop", None)

    async def _refine_model_call(
        self,
        messages: list[dict[str, Any]],
        *,
        timeout: float | None = None,
    ) -> str:
        """Issue one bounded, tool-less refinement request through the active backend client."""
        client = self.gateway_client
        if client is None:
            return ""
        kwargs: dict[str, Any] = {"tools": None}
        if isinstance(client, GeminiClient):
            kwargs.update(
                {
                    "temperature": 0.0,
                    "max_tokens": _REFINE_MAX_TOKENS,
                    "thinking_level": "off",
                }
            )
        elif isinstance(client, GatewayClient):
            kwargs.update(
                {
                    "temperature": 0.0,
                    "max_tokens": _REFINE_MAX_TOKENS,
                    "thinking_level": "off",
                }
            )
        else:
            try:
                sig = inspect.signature(client.stream_chat)
                has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                if has_var_kw or "temperature" in sig.parameters:
                    kwargs["temperature"] = 0.0
                if has_var_kw or "max_tokens" in sig.parameters:
                    kwargs["max_tokens"] = _REFINE_MAX_TOKENS
                if has_var_kw or "thinking_level" in sig.parameters:
                    kwargs["thinking_level"] = "off"
            except (TypeError, ValueError):
                pass
        eff_timeout = (
            min(_REFINE_DEFAULT_TIMEOUT_S, max(0.05, float(timeout)))
            if timeout is not None
            else _REFINE_DEFAULT_TIMEOUT_S
        )

        async def _consume(call_kwargs: dict[str, Any]) -> tuple[str, bool, str]:
            chunks: list[str] = []
            saw_reasoning_or_trunc = False
            finish_reason = ""
            async for ev in client.stream_chat(messages, **call_kwargs):
                ev_type = ev.get("type")
                if ev_type == "delta":
                    chunks.append(str(ev.get("content") or ""))
                elif ev_type == "error":
                    return "", False, "error"
                elif ev_type == "done":
                    finish_reason = str(ev.get("finish_reason") or "").strip().lower()
                    usage = ev.get("usage")
                    if self._active_turn_clock is not None:
                        self._active_turn_clock.add_usage(usage, model=_client_model_name(client))
                    if (
                        finish_reason in ("length", "max_tokens")
                        or bool(ev.get("saw_reasoning"))
                        or bool(getattr(client, "_last_stream_saw_reasoning", False))
                    ):
                        saw_reasoning_or_trunc = True
                    elif _usage_indicates_reasoning_or_starvation(
                        usage,
                        max_tokens=call_kwargs.get("max_tokens"),
                        text="".join(chunks),
                    ):
                        saw_reasoning_or_trunc = True
                    break
            return "".join(chunks), saw_reasoning_or_trunc, finish_reason

        started = time.monotonic()
        try:
            text, saw_reasoning_or_trunc, finish_reason = await asyncio.wait_for(
                _consume(kwargs), timeout=eff_timeout
            )
        except asyncio.TimeoutError:
            log.debug("Grounding refine model call timed out after %.2fs", eff_timeout)
            return ""

        crop_box, is_explicit_null = _parse_refine_status(text)
        if (
            crop_box is None
            and not is_explicit_null
            and saw_reasoning_or_trunc
            and "max_tokens" in kwargs
            and int(kwargs.get("max_tokens") or 0) < _REFINE_REASONING_RETRY_MAX_TOKENS
        ):
            remaining = eff_timeout - (time.monotonic() - started)
            if remaining > 0.1:
                retry_kwargs = {**kwargs, "max_tokens": _REFINE_REASONING_RETRY_MAX_TOKENS}
                log.info(
                    "Grounding refine reply empty/unparseable after reasoning/truncation (finish=%s); retrying once with max_tokens=%d",
                    finish_reason or "unknown",
                    _REFINE_REASONING_RETRY_MAX_TOKENS,
                )
                try:
                    retry_text, _, _ = await asyncio.wait_for(
                        _consume(retry_kwargs), timeout=remaining
                    )
                    if retry_text:
                        return retry_text
                except asyncio.TimeoutError:
                    log.debug("Grounding refine reasoning retry timed out after %.2fs", remaining)
        return text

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
            eff_timeout = min(
                float(getattr(self.settings, "guide_refine_timeout_s", _REFINE_DEFAULT_TIMEOUT_S) or _REFINE_DEFAULT_TIMEOUT_S),
                _REFINE_DEFAULT_TIMEOUT_S,
            )
            new_payload, outcomes = await refine_annotation_payload(
                prop.payload,
                native_img,
                self._refine_model_call,
                timeout=eff_timeout,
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
        """Clear refined target & inspect-crop caches when hwnd/title changes or size shifts >10%."""
        if cap is None or cap.window is None:
            return False
        hwnd = int(cap.window.hwnd)
        title = str(getattr(cap.window, "title", "") or "")
        win_rect = _capture_window_rect(cap)
        if win_rect is not None:
            w, h = int(win_rect[2]), int(win_rect[3])
        else:
            w, h = int(getattr(cap, "width", 0) or 0), int(getattr(cap, "height", 0) or 0)
        new_state = (hwnd, w, h, title)
        cleared = False
        prev_state = self._last_refined_window_state
        if prev_state is not None:
            prev_hwnd = int(prev_state[0])
            prev_w = int(prev_state[1])
            prev_h = int(prev_state[2])
            prev_title = str(prev_state[3]) if len(prev_state) >= 4 else ""
            hwnd_changed = hwnd != prev_hwnd
            title_changed = bool(prev_title != title)
            w_shifted = prev_w > 0 and w > 0 and (abs(w - prev_w) / float(prev_w)) > _REFINED_WINDOW_SHIFT_FRAC
            h_shifted = prev_h > 0 and h > 0 and (abs(h - prev_h) / float(prev_h)) > _REFINED_WINDOW_SHIFT_FRAC
            if hwnd_changed or title_changed or w_shifted or h_shifted:
                store = getattr(self, "_inspect_crops", None)
                if self._last_refined_targets or self._last_inspect_crop is not None or store:
                    log.info(
                        "Cleared refined target cache (window state %s -> %s)",
                        prev_state,
                        new_state,
                    )
                self._last_refined_targets.clear()
                self._last_inspect_crop = None
                if isinstance(store, dict):
                    store.clear()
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
        orig_box = normalize_box_2d(raw_args.get("box_2d")) or box_around_point(
            raw_args.get("point_2d") or raw_args.get("start_point_2d")
        )
        if orig_box is None:
            return prop, None

        crop_id = str(raw_args.get("crop_id") or "").strip() or None
        resolved_crop = self._resolve_inspect_crop(crop_id)

        cached = self._lookup_cached_refined_target(cap, raw_label, context)
        if cached is not None:
            raw_norm = cached.get("norm_box")
            if isinstance(raw_norm, (tuple, list)) and len(raw_norm) == 4:
                cached_box = (
                    float(raw_norm[0]),
                    float(raw_norm[1]),
                    float(raw_norm[2]),
                    float(raw_norm[3]),
                )
                updated_cached = dict(raw_args)
                if "box_2d" in raw_args:
                    updated_cached["box_2d"] = [round(v) for v in cached_box]
                else:
                    cy = round((cached_box[0] + cached_box[2]) * 0.5)
                    cx = round((cached_box[1] + cached_box[3]) * 0.5)
                    if "start_point_2d" in raw_args:
                        updated_cached["start_point_2d"] = [cy, cx]
                    else:
                        updated_cached["point_2d"] = [cy, cx]
                log.info(
                    "Fast-returned verified cached refine hit (0 VLM calls): target=%r cached_label=%r norm_box=%s",
                    raw_label or context[:60],
                    cached.get("label"),
                    [round(v) for v in cached_box],
                )
                self._last_refine_fallback = False
                rebuilt_cached = _build_action_proposal(
                    {**raw_ev, "arguments": updated_cached},
                    cap,
                    inspect_crop=resolved_crop,
                )
                return (
                    (rebuilt_cached if rebuilt_cached is not None else prop),
                    RefineOutcome(
                        index=0,
                        target=str(cached.get("label") or raw_label),
                        original=orig_box,
                        refined=cached_box,
                        stage="cache_hit",
                    ),
                )
        try:
            refine_kwargs: dict[str, Any] = {}
            if source == "pixel":
                refine_kwargs["tight_only"] = True
            eff_timeout = min(
                float(getattr(self.settings, "guide_refine_timeout_s", _REFINE_DEFAULT_TIMEOUT_S) or _REFINE_DEFAULT_TIMEOUT_S),
                _REFINE_DEFAULT_TIMEOUT_S,
            )
            updated_args, outcome = await refine_gui_target(
                prop.action_type.value,
                raw_args,
                native_img,
                self._refine_model_call,
                timeout=eff_timeout,
                context=context,
                **refine_kwargs,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("GUI grounding refine hook skipped: %s", exc)
            self._last_refine_fallback = True
            return _mark_proposal_refine_fallback(prop), None
        if outcome is not None and outcome.not_found:
            self._last_refine_fallback = False
            return prop, outcome
        if updated_args is raw_args:
            self._last_refine_fallback = True
            return _mark_proposal_refine_fallback(prop), None
        self._last_refine_fallback = False
        if outcome is not None:
            self._record_refined_target(cap, outcome.target or raw_label, outcome.refined)
        rebuilt = _build_action_proposal(
            {**raw_ev, "arguments": updated_args},
            cap,
            inspect_crop=resolved_crop,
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
        requested_crop_id: str | None = None
        try:
            parsed_raw = json.loads(prop.payload or "")
            if isinstance(parsed_raw, dict):
                requested_crop_id = str(parsed_raw.get("crop_id") or "").strip() or None
                if not requested_crop_id and isinstance(parsed_raw.get("annotations"), list):
                    for ann_it in parsed_raw["annotations"]:
                        if isinstance(ann_it, dict) and ann_it.get("crop_id"):
                            requested_crop_id = str(ann_it["crop_id"]).strip() or None
                            break
        except ValueError:
            pass
        resolved_crop = self._resolve_inspect_crop(requested_crop_id)
        if resolved_crop is not None:
            crop_rect, crop_img_size = resolved_crop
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
        area_frac = ((ymax - ymin) * (xmax - xmin)) / (1000.0 * 1000.0)
        if area_frac >= _INSPECT_MAX_AREA_FRAC:
            return (
                "Box covers almost the entire screen; zoom into a specific quadrant or region (<=50% area) instead.",
                None,
                None,
                None,
            )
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
        crop_id = str(args.get("crop_id") or "").strip() or f"crop_{pymin}_{pxmin}_{pymax}_{pxmax}"
        return (
            f"Zoomed native crop (crop_id={crop_id}) ready covering full-window box_2d={box_norm}. "
            "Use this zoomed image to verify the exact target before calling annotate_screen or "
            "GUI actions (click, double_click, right_click, move_mouse, drag) — you may pass "
            f"zoom_relative: true (and crop_id: '{crop_id}') with coordinates relative to this crop.",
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
            crop_id: str | None = None
            if zoom_info is not None and len(zoom_info) >= 2 and isinstance(zoom_info[1], list) and len(zoom_info[1]) == 4:
                b = zoom_info[1]
                crop_id = f"crop_{b[0]}_{b[1]}_{b[2]}_{b[3]}"
            try:
                raw_args = json.loads(prop.payload or "{}")
                if isinstance(raw_args, dict) and raw_args.get("crop_id"):
                    crop_id = str(raw_args["crop_id"]).strip() or crop_id
            except ValueError:
                pass
            self._register_inspect_crop(crop_meta, crop_id=crop_id)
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
