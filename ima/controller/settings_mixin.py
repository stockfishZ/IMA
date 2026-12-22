"""Settings, session history, HUD toggles, gateway health, and Drive sync mixin."""

from __future__ import annotations

import json
import logging
import time
import webbrowser
from urllib.parse import urlparse

from ima.audio.recorder import AudioRecorder
from ima.audio.speech_filter import filter_for_speech
from ima.config import (
    normalize_security_tier,
    save_settings,
    set_windows_autostart,
)
from ima.models import (
    AssistantReply,
    GatewayHealth,
    GlassTheme,
    ImaState,
    MascotExpression,
    PinRecord,
    VisualNote,
)
from ima.security.egress import EgressPolicy
from ima.security.logging_setup import update_log_redaction_secrets
from ima.ui.settings_presets import (
    format_sync_path_diagnostic,
    is_linux_drive_sync_path,
)
from ima.controller.prompt_helpers import (
    _collect_runtime_secrets,
    _extract_snippet,
    _friendly_app_name,
    _main_attr,
    _resolve_colab_notebook_url,
    _resolve_sync_file_path,
)

log = logging.getLogger("ima.main")


class SettingsMixin:
    """HUD/session/history/theme/settings/gateway/Colab/Drive sync mixin."""

    def set_muted(self, muted: bool) -> None:
        self.settings.tts_enabled = not muted
        self.tts.set_enabled(not muted)
        if muted:
            self._stop_tts()
        self.hud.set_muted(muted)
        save_settings(self.settings, self._settings_path)

    def _on_hud_copy_clicked(self, _snippet: str) -> None:
        self.orb.set_expression(MascotExpression.WINK)
        self._wink_timer.start()

    def _on_hud_closed(self) -> None:
        self._stop_tts()
        self.guide_overlay.clear()
        if self._pending_proposal is None:
            self._set_idle_or_offline()

    def _restore_after_wink(self) -> None:
        if self.orb.state == ImaState.ANSWERING:
            self.orb.set_expression(MascotExpression.HAPPY)

    def _on_hud_pin_toggled(self, pinned: bool) -> None:
        if self._last_user_message_id is None:
            self.hud.set_pinned(False)
            return
        note_id = self._last_visual_note_id
        if note_id is None:
            existing = self.store.get_visual_note_for_message(self._last_user_message_id)
            if existing is not None:
                note_id = existing.id
            elif self._last_capture is not None:
                reply_text = self._last_reply.text if self._last_reply else ""
                note = self.compressor.build_note_record(
                    message_id=self._last_user_message_id,
                    session_id=self.session_id,
                    app_name=self._last_capture.window.process_name,
                    window_title=self._last_capture.window.title,
                    screenshot_path=self._last_capture.saved_path or "",
                    text=reply_text,
                    summary=self._last_reply.visual_note_summary if self._last_reply else None,
                    entities=self._last_reply.visual_entities if self._last_reply else None,
                )
                saved = self.store.upsert_visual_note(note)
                note_id = saved.id
            else:
                self.hud.set_pinned(False)
                return
            self._last_visual_note_id = note_id

        active_pins = self.store.list_active_pins(None)
        is_currently_active = any(p.visual_note_id == note_id for p in active_pins)
        if pinned != is_currently_active:
            label = None
            if self._last_capture is not None:
                label = f"{_friendly_app_name(self._last_capture.window)} · {self._last_capture.window.title}".strip(" ·")
            new_state = self.store.toggle_pin(self.session_id, note_id, label=label)
            self.hud.set_pinned(new_state)
        if self.history_drawer.isVisible():
            self._refresh_history_drawer()

    def _maybe_auto_refresh_session(self) -> bool:
        """Rotate to a fresh SQLite session when idle or turn-limit thresholds are reached."""
        max_turns = int(getattr(self.settings, "session_max_turns", 20))
        idle_minutes = float(getattr(self.settings, "session_idle_reset_minutes", 10.0))
        if max_turns <= 0 and idle_minutes <= 0:
            return False
        rows = [
            m
            for m in self.store.get_messages(self.session_id)
            if m.get("role") in ("user", "assistant")
        ]
        if not rows:
            return False

        completed_turns = 0
        idx = 0
        while idx < len(rows):
            msg = rows[idx]
            if msg["role"] == "user":
                if idx + 1 < len(rows) and rows[idx + 1]["role"] == "assistant":
                    if (msg.get("content") or "").strip() and (rows[idx + 1].get("content") or "").strip():
                        completed_turns += 1
                    idx += 2
                    continue
            idx += 1

        last_ts = max(int(m.get("created_at") or 0) for m in rows)
        idle_s = max(0.0, time.time() - last_ts) if last_ts > 0 else 0.0
        turns_hit = max_turns > 0 and completed_turns >= max_turns
        idle_hit = idle_minutes > 0 and last_ts > 0 and idle_s >= idle_minutes * 60.0
        if not (turns_hit or idle_hit):
            return False

        reason = f"idle={idle_s / 60.0:.1f}m, turns={completed_turns}"
        self.start_new_session()
        log.info("Auto-refreshed session (%s)", reason)
        return True

    def start_new_session(self) -> str:
        """Start a fresh SQLite conversation session so prior replies stop biasing the prompt."""
        self._stop_tts()
        self.guide_overlay.clear()
        self._pending_proposal = None
        self._last_capture = None
        self._last_inspect_crop = None
        self._last_refined_targets.clear()
        self._last_refined_window_state = None
        self._last_user_message_id = None
        self._last_reply = None
        self._last_visual_note_id = None
        self.session_id = self.store.create_session("IMA Session")
        self.hud.hide_animated()
        self._set_idle_or_offline()
        if self.history_drawer.isVisible():
            self._refresh_history_drawer()
        return self.session_id

    def open_history_drawer(self) -> None:
        self._refresh_history_drawer()
        self.history_drawer.show_near(self.orb.center_point())

    def _load_pins_and_notes(self) -> tuple[list[PinRecord], dict[str, VisualNote]]:
        pins = self.store.list_active_pins(None)
        notes: dict[str, VisualNote] = {}
        for pin in pins:
            note = self.store.get_visual_note(pin.visual_note_id)
            if note is not None:
                notes[note.id] = note
        return pins, notes

    def _refresh_history_drawer(self) -> None:
        pins, notes = self._load_pins_and_notes()
        messages = self.store.get_recent_messages(self.session_id, 30)
        self.history_drawer.set_items(messages=messages, pins=pins, notes=notes)

    def _on_history_search(self, query: str) -> None:
        clean = (query or "").strip()
        if not clean:
            self._refresh_history_drawer()
            return
        rows = self.store.search_messages(clean, limit=25)
        normalized = [{**row, "id": row.get("id") or row.get("message_id", "")} for row in rows]
        self.history_drawer.set_search_results(normalized)

    def _on_drawer_pin_toggled(self, pin_id: str, _active: bool) -> None:
        pins = self.store.list_active_pins(None)
        target = next((p for p in pins if p.id == pin_id), None)
        if target is None:
            return
        new_active = self.store.toggle_pin(target.session_id, target.visual_note_id, label=target.label)
        if target.visual_note_id == self._last_visual_note_id:
            self.hud.set_pinned(new_active)
        query = self.history_drawer.search_input.text().strip()
        if query:
            pins_now, notes_now = self._load_pins_and_notes()
            self.history_drawer.set_pins(pins_now, notes_now)
            self._on_history_search(query)
        else:
            self._refresh_history_drawer()

    def _on_history_item_selected(self, message_id: str) -> None:
        msg = self.store.get_message(message_id)
        if msg is None:
            return
        content = str(msg.get("content") or "")
        spoken = str(msg.get("spoken_summary") or filter_for_speech(content))
        reply = AssistantReply(
            text=content,
            spoken_text=spoken,
            snippet=_extract_snippet(content, None),
        )
        self._last_reply = reply
        self._last_user_message_id = message_id
        note = self.store.get_visual_note_for_message(message_id)
        self._last_visual_note_id = note.id if note is not None else None
        is_pinned = bool(
            note is not None
            and any(p.visual_note_id == note.id for p in self.store.list_active_pins(None))
        )
        self.hud.set_pinned(is_pinned)
        self.hud.show_reply(reply, anchor_center=self.orb.center_point())

    def set_theme(self, theme: GlassTheme) -> None:
        self.settings.glass_theme = theme
        self.orb.set_theme(theme)
        self.hud.set_theme(theme)
        self.safety_sheet.set_theme(theme)
        self.history_drawer.set_theme(theme)
        self.tray.set_theme(theme)
        if hasattr(self.guide_overlay, "set_theme"):
            self.guide_overlay.set_theme(theme)
        aura = getattr(self, "aura_overlay", None)
        if aura is not None and hasattr(aura, "set_theme"):
            aura.set_theme(theme)
        save_settings(self.settings, self._settings_path)

    def set_privacy_shield(self, enabled: bool) -> None:
        self.privacy_guard.set_manual_shield(enabled)
        self.safety_sheet.privacy_btn.setChecked(enabled)
        self.safety_sheet._privacy_enabled = bool(enabled)
        self.tray.set_privacy_shield(enabled)

    def _switch_backend_client(self, *, poll: bool = True) -> bool:
        """Close the current backend client cleanly and connect the newly configured backend."""
        self._close_stt_client_async()
        old_client = self.gateway_client
        if old_client is not None:
            old_client.abort()
            self._schedule_coro(old_client.aclose())

        new_client = self._build_backend_client()
        self.gateway_client = new_client
        self._active_backend_signature = self._backend_signature()
        self.session_monitor.set_client(new_client)
        self._was_connected = False
        self.orb.set_gpu_connected(False)
        self.tray.set_connected(False)
        if new_client is None:
            return False
        self.session_monitor.begin_session()
        if poll:
            self._schedule_coro(self.session_monitor.poll_once())
        return True

    def apply_settings(self) -> None:
        """Propagate updated ImaSettings flags (egress, TTS, capture profile, Guide Mode, VAD, logging) live."""
        policy = self._build_egress_policy()
        self._egress_policy = policy
        runtime_secrets = _collect_runtime_secrets(self.settings)
        update_log_redaction_secrets(runtime_secrets)
        if hasattr(self.telemetry, "_extra_secrets"):
            self.telemetry._extra_secrets = tuple(runtime_secrets)
        if hasattr(self.tts, "set_allow_cloud_tts"):
            self.tts.set_allow_cloud_tts(policy.can_use_cloud_tts())
        if hasattr(self.tts, "set_egress_policy"):
            self.tts.set_egress_policy(policy)
        if hasattr(self.tts, "configure_voice"):
            self.tts.configure_voice(
                provider=self.settings.tts_provider,
                pocket_voice=self.settings.pocket_tts_voice,
                voice=self.settings.tts_voice,
                edge_voice=self.settings.edge_tts_voice,
                chatterbox_variant=self.settings.chatterbox_variant,
                chatterbox_voice_prompt=self.settings.chatterbox_voice_prompt,
                chatterbox_device=self.settings.chatterbox_device,
                chatterbox_exaggeration=self.settings.chatterbox_exaggeration,
                chatterbox_cfg_weight=self.settings.chatterbox_cfg_weight,
            )
        if hasattr(self.capturer, "set_capture_profile") and self.settings.capture_max_edge > 0:
            self.capturer.set_capture_profile(self.settings.capture_max_edge)
        if not self.settings.guide_overlay_enabled:
            self.guide_overlay.clear()
        self.telemetry.enabled = bool(self.settings.telemetry_enabled)
        if isinstance(self.recorder, AudioRecorder):
            self.recorder.noise_escape_enabled = bool(self.settings.vad_noise_escape_enabled)
            self.recorder.silence_ms = int(self.settings.vad_silence_ms)
            self.recorder.adaptive_silence_ms = (
                int(self.settings.vad_adaptive_silence_ms)
                if self.settings.vad_adaptive_silence_ms > 0
                else None
            )
            if hasattr(self.recorder, "smart_endpoint_enabled"):
                self.recorder.smart_endpoint_enabled = bool(
                    getattr(self.settings, "vad_smart_endpoint_enabled", True)
                )
            if hasattr(self.recorder, "unfinished_silence_ms"):
                self.recorder.unfinished_silence_ms = int(
                    getattr(self.settings, "vad_unfinished_silence_ms", 2200)
                )
        if self.local_stt is not None and hasattr(self.local_stt, "configure"):
            self.local_stt.configure(model_name=self.settings.local_stt_model)
        normalized_tier = normalize_security_tier(getattr(self.settings, "security_tier", "balanced"))
        self.settings.security_tier = normalized_tier
        self._sync_policy_from_settings()
        if hasattr(self.tray, "set_security_tier"):
            self.tray.set_security_tier(normalized_tier)
        self.set_assistant_mode(
            self.settings.assistant_mode,
            persist=False,
            show_feedback=False,
        )
        if not self.settings.agent_cursor_enabled and hasattr(self.guide_overlay, "hide_cursor"):
            self.guide_overlay.hide_cursor()
        if not self.settings.agent_takeover_enabled and not self._takeover_monitor_injected:
            self._stop_takeover_monitor()
        elif not self.settings.agent_takeover_enabled:
            self._set_takeover_armed(False)
        if hasattr(self.change_gate, "heartbeat_s"):
            self.change_gate.heartbeat_s = (
                float(self.settings.screen_heartbeat_s)
                if self.settings.screen_heartbeat_s > 0
                else None
            )
        if self._stt_client is not None:
            if self.settings.local_only_privacy:
                self._close_stt_client_async()
            elif self._stt_client_signature is not None:
                kind = self._stt_client_signature[0]
                if kind == "gemini":
                    expected = self._stt_signature(
                        "gemini",
                        key=self.settings.resolve_gemini_api_key(),
                        model=self.settings.gemini_model,
                        stt_model=self.settings.gemini_stt_model,
                    )
                else:
                    stt_url = (self.settings.stt_api_url or "").strip()
                    stt_key = (self.settings.stt_api_key or "").strip()
                    if not stt_key and stt_url:
                        stt_host = (urlparse(stt_url).hostname or "").lower()
                        gw_host = (
                            urlparse((self.settings.gateway_url or "").strip()).hostname or ""
                        ).lower()
                        if stt_host and stt_host == gw_host:
                            stt_key = self.settings.resolve_gateway_token()
                    expected = self._stt_signature(
                        "openai_compatible",
                        url=stt_url,
                        key=stt_key,
                        stt_model=self.settings.openai_stt_model,
                    )
                if expected != self._stt_client_signature:
                    self._close_stt_client_async()

        new_sig = self._backend_signature()
        if new_sig != self._active_backend_signature:
            self._switch_backend_client(poll=True)
        elif self.gateway_client is not None and hasattr(self.gateway_client, "set_egress_policy"):
            self.gateway_client.set_egress_policy(policy)

        save_settings(self.settings, self._settings_path)

    def preview_voice(self, provider: str, pocket_voice: str) -> None:
        """Preview a voice selection live from the Settings dialog."""
        clean_provider = (provider or "auto").strip().lower() or "auto"
        clean_voice = (pocket_voice or "").strip()
        if clean_provider in ("edge", "gemini") and not self.settings.local_only_privacy:
            preview_policy = EgressPolicy.from_settings(
                self.settings,
                local_only=False,
                allow_cloud_tts=True,
            )
            if hasattr(self.tts, "set_allow_cloud_tts"):
                self.tts.set_allow_cloud_tts(True)
            if hasattr(self.tts, "set_egress_policy"):
                self.tts.set_egress_policy(preview_policy)
        else:
            if hasattr(self.tts, "set_allow_cloud_tts"):
                self.tts.set_allow_cloud_tts(self._egress_policy.can_use_cloud_tts())
            if hasattr(self.tts, "set_egress_policy"):
                self.tts.set_egress_policy(self._egress_policy)
        if hasattr(self.tts, "configure_voice"):
            if clean_provider == "edge":
                edge_voice = (
                    clean_voice
                    if ("-" in clean_voice or "Neural" in clean_voice)
                    else self.settings.edge_tts_voice
                )
                self.tts.configure_voice(provider=clean_provider, edge_voice=edge_voice)
            else:
                self.tts.configure_voice(provider=clean_provider, pocket_voice=clean_voice)
        speak_fn = getattr(self.tts, "speak", None)
        if callable(speak_fn):
            self._schedule_coro(speak_fn("Hey — all systems green. What are we building?"))

    def update_gateway(self, url: str, token: str, *, check_sync: bool = True) -> bool:
        """Persist new gateway URL & Bearer token and rewire active client + SessionMonitor."""
        clean_url = (url or "").strip().rstrip("/")
        clean_tok = (token or "").strip()
        cur_sync = (self.settings.gateway_sync_file or "").strip()
        if cur_sync != self._last_sync_path:
            self._last_sync_path = cur_sync
            self._sync_file_mtime_ns = None

        self.settings.gateway_url = clean_url
        self.settings.gateway_token = clean_tok
        prev_client = self.gateway_client
        self.apply_settings()

        if check_sync and cur_sync and (not clean_url or not clean_tok) and self.settings.effective_backend_mode() != "gemini":
            if self.check_gateway_sync_file(force=True):
                return True

        if self.gateway_client is prev_client:
            if (
                self.settings.effective_backend_mode() in ("gemini", "opencode_cli")
                and self.gateway_client is not None
            ):
                if not self.orb.gpu_connected:
                    self._schedule_coro(self.session_monitor.poll_once())
                return True
            ok = self._switch_backend_client(poll=True)
            if not ok:
                self._handle_gateway_disconnect(self._last_backend_error or "not configured")
            return ok

        if self.gateway_client is None:
            self._handle_gateway_disconnect(self._last_backend_error or "not configured")
            return False
        return True

    def _on_health_update(self, connected: bool, health: GatewayHealth | None) -> None:
        if connected and health is not None and health.vlm_model:
            self.settings.vlm_model = health.vlm_model
        gpu_name = health.gpu if health is not None else ""
        if connected and not self._was_connected:
            self.tray.show_connected_toast(gpu_name)
        self._was_connected = bool(connected)
        self.orb.set_gpu_connected(connected)
        self.tray.set_connected(connected, gpu_name)
        if connected:
            if self._using_fallback_backend:
                reason = self._fallback_reason or "Primary backend unavailable"
                self.tray.settings_dialog.set_diagnostic(f"Using fallback backend ({reason})")
            else:
                self.tray.settings_dialog.set_diagnostic("")
        else:
            parts = [
                p
                for p in (
                    self.session_monitor.last_error,
                    self._fallback_reason if self._using_fallback_backend else "",
                    self._sync_file_diagnostic_hint(),
                )
                if p
            ]
            self.tray.settings_dialog.set_diagnostic(" · ".join(parts))
        self._refresh_uptime_ui()

    def _on_idle_ccu_warning(self, idle_minutes: int) -> None:
        self.tray.show_ccu_warning(idle_minutes)

    @staticmethod
    def _format_age(seconds: float) -> str:
        secs = max(0, int(seconds))
        if secs < 60:
            return f"{secs}s ago"
        if secs < 3600:
            return f"{secs // 60}m ago"
        return f"{secs // 3600}h {(secs % 3600) // 60}m ago"

    def _sync_file_diagnostic_hint(self) -> str:
        if self.settings.effective_backend_mode() != "colab":
            return ""
        if not (self.settings.gateway_url or self.settings.gateway_sync_file):
            return ""
        raw_path = (self.settings.gateway_sync_file or "").strip()
        if not raw_path:
            return ""
        sync_path = _resolve_sync_file_path(raw_path)
        if sync_path is None:
            return format_sync_path_diagnostic(raw_path)
        try:
            st = sync_path.stat()
        except OSError:
            return format_sync_path_diagnostic(raw_path)
        ts = st.st_mtime
        try:
            payload = json.loads(sync_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and isinstance(payload.get("updated_at"), (int, float)):
                ts = float(payload["updated_at"])
        except (OSError, ValueError):
            pass
        return f"Drive sync JSON: {self._format_age(time.time() - ts)}"

    def open_colab_notebook(self) -> bool:
        """Open the configured Colab notebook URL (or Colab home) in the default browser."""
        raw = (self.settings.colab_notebook_url or "").strip()
        target, rejected = _resolve_colab_notebook_url(raw, gateway_token=self.settings.gateway_token)
        if rejected and raw:
            log.warning("Ignoring invalid colab_notebook_url (%r); opening Colab home", raw[:24])
        try:
            return bool(_main_attr("webbrowser", webbrowser).open(target))
        except Exception as exc:
            log.warning("Failed to open Colab notebook URL %r: %s", target, exc)
            return False

    def set_autostart(self, enabled: bool) -> bool:
        """Enable or disable launching IMA automatically when Windows starts."""
        actual = set_windows_autostart(enabled, project_root=self.settings.project_root)
        self.tray.set_autostart_checked(actual)
        return actual

    def sync_gateway_from_drive_now(self) -> bool:
        """Persist Drive sync / notebook fields and force an immediate reload + health poll."""
        if not self.orb.gpu_connected:
            self.tray.settings_dialog.set_diagnostic("Checking Google Drive sync & gateway…")
        save_settings(self.settings, self._settings_path)
        changed = self.check_gateway_sync_file(force=True)
        if not changed and self.gateway_client is not None:
            self._schedule_coro(self.session_monitor.poll_once())
        elif self.gateway_client is None and not self.orb.gpu_connected:
            self.tray.settings_dialog.set_diagnostic(
                self._sync_file_diagnostic_hint() or "Gateway not configured"
            )
        self.tray.settings_dialog.sync_from_settings()
        return changed

    def check_gateway_sync_file(self, *, force: bool = False) -> bool:
        """Auto-reload gateway URL & token when ``settings.gateway_sync_file`` updates (e.g. via Google Drive)."""
        raw_path = (self.settings.gateway_sync_file or "").strip()
        if not raw_path:
            return False
        if raw_path != self._last_sync_path:
            self._last_sync_path = raw_path
            self._sync_file_mtime_ns = None
        sync_path = _resolve_sync_file_path(raw_path)
        if sync_path is None:
            if is_linux_drive_sync_path(raw_path):
                log.debug("Linux Drive sync path %r could not be mapped to a mounted Windows drive yet", raw_path)
            return False
        try:
            st = sync_path.stat()
        except OSError:
            return False
        if not force and self._sync_file_mtime_ns == st.st_mtime_ns:
            return False
        try:
            payload = json.loads(sync_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("Failed to parse gateway sync file %s: %s", sync_path, exc)
            return False
        if not isinstance(payload, dict):
            return False
        url = str(payload.get("gateway_url") or "").strip().rstrip("/")
        token = str(payload.get("gateway_token") or "").strip()
        vlm_model = str(payload.get("vlm_model") or "").strip()
        if not url or not token:
            return False
        self._sync_file_mtime_ns = st.st_mtime_ns
        if vlm_model:
            self.settings.vlm_model = vlm_model
        cur_url = (self.settings.gateway_url or "").strip().rstrip("/")
        cur_token = (self.settings.gateway_token or "").strip()
        if url != cur_url or token != cur_token:
            ok = self.update_gateway(url, token, check_sync=False)
            self.tray.settings_dialog.sync_from_settings()
            return ok
        if not self.orb.gpu_connected and self.gateway_client is not None:
            self._schedule_coro(self.session_monitor.poll_once())
            return True
        return False

    def _poll_gateway_sync(self) -> None:
        self.check_gateway_sync_file()

    def _refresh_uptime_ui(self) -> None:
        self.check_gateway_sync_file()
        self.tray.update_uptime(self.session_monitor.uptime_seconds())
