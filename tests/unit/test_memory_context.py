"""3-layer SQLite memory + ContextBuilder tests (Review Focus #4: hot_image_limit=2 OOM guard)."""

from __future__ import annotations

import base64
import io
import sqlite3
from pathlib import Path

import pytest
from PIL import Image

from ima.config import ImaSettings
from ima.memory.context_builder import ContextBuilder
from ima.memory.store import MemoryStore
from ima.memory.visual_notes import VisualNoteCompressor
from ima.models import CaptureResult, WindowInfo


@pytest.fixture()
def settings(tmp_path: Path) -> ImaSettings:
    return ImaSettings(
        data_dir=tmp_path,
        db_path=tmp_path / "ima.db",
        screenshots_dir=tmp_path / "shots",
        audit_jsonl_path=tmp_path / "logs" / "audit.jsonl",
    )


@pytest.fixture()
def store(settings: ImaSettings):
    s = MemoryStore(settings.db_path)
    yield s
    s.close()


def _png(path: Path, color=(10, 20, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 24), color).save(buf, "PNG")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(buf.getvalue())
    return buf.getvalue()


def _capture(tmp_path: Path, name: str = "cur.png", title: str = "DigiKey - Chrome") -> CaptureResult:
    data = _png(tmp_path / name, (200, 100, 50))
    return CaptureResult(
        window=WindowInfo(hwnd=7, process_name="chrome.exe", title=title, rect=(0, 0, 32, 24)),
        image_bytes=data,
        mime_type="image/png",
        width=32,
        height=24,
        saved_path=str(tmp_path / name),
    )


def _image_parts(messages: list[dict]) -> list[dict]:
    parts = []
    for m in messages:
        if isinstance(m["content"], list):
            parts += [p for p in m["content"] if p.get("type") == "image_url"]
    return parts


def _add_screen_turn(store: MemoryStore, session: str, tmp_path: Path, i: int) -> str:
    shot = tmp_path / "shots" / f"s{i}.png"
    _png(shot, (i * 20 % 255, 50, 50))
    store.add_message(session, "user", f"What is on screen {i}?")
    return store.add_message(
        session,
        "assistant",
        f"LTspice buck converter {i}: R{i}=10k, C{i}=100nF, LM2596 regulator, L1=33uH.",
        has_image=True,
        screenshot_path=str(shot),
        app_name="LTspice.exe",
        window_title=f"Buck_{i}.asc",
    )


# ----------------------------------------------------------------- schema ---


def test_schema_matches_spec(store: MemoryStore) -> None:
    names = {r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
    assert {"sessions", "messages", "visual_notes", "pins", "audit_log", "messages_fts"} <= names
    assert store.conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert store.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    cols = [r[1] for r in store.conn.execute("PRAGMA table_info(messages)")]
    assert cols == [
        "id", "session_id", "role", "content", "spoken_summary", "has_image",
        "screenshot_path", "app_name", "window_title", "created_at",
    ]
    cols = [r[1] for r in store.conn.execute("PRAGMA table_info(visual_notes)")]
    assert cols == [
        "id", "message_id", "session_id", "app_name", "window_title", "entities_json",
        "summary", "screenshot_path", "created_at",
    ]
    cols = [r[1] for r in store.conn.execute("PRAGMA table_info(audit_log)")]
    assert cols[:5] == ["id", "session_id", "tier", "action_type", "target_app"]


def test_role_check_and_cascade(store: MemoryStore) -> None:
    sid = store.create_session("s")
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute(
            "INSERT INTO messages(id,session_id,role,content,created_at) VALUES('m','%s','god','x',1)" % sid
        )
    mid = store.add_message(sid, "user", "hello world")
    store.delete_session(sid)
    assert store.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    assert store.search_messages("hello") == []  # FTS rows cleaned too


def test_schema_init_is_idempotent(settings: ImaSettings) -> None:
    MemoryStore(settings.db_path).close()
    s = MemoryStore(settings.db_path)
    s.create_session("again")
    s.close()


# -------------------------------------------------------------------- FTS ---


def test_fts5_search_and_special_characters(store: MemoryStore) -> None:
    sid = store.create_session("buck")
    store.add_message(sid, "user", "Is the LM2596 cap rated for 35V?")
    store.add_message(sid, "assistant", "Yes, 220uF/35V is fine for 12V in.")
    other = store.create_session("other")
    store.add_message(other, "user", "unrelated pizza")
    hits = store.search_messages("LM2596")
    assert len(hits) == 1 and hits[0]["session_id"] == sid and "LM2596" in hits[0]["content"]
    assert len(store.search_messages("35V", session_id=sid)) == 2
    assert store.search_messages("pizza", session_id=sid) == []
    # FTS syntax characters must never raise
    for q in ['"', "AND OR NOT", "C1*", "(", "a:b", "-x", "", "   "]:
        store.search_messages(q)


# ---------------------------------------------------------- visual notes ---


def test_extract_entities_and_summary_budget() -> None:
    comp = VisualNoteCompressor()
    ents = comp.extract_entities("Buck: R2=10k, C1 100nF, L1 = 33uH, Cout 220uF/35V, LM2596 regulator, 1N5819 diode")
    assert ents["R2"] == "10k"
    assert ents["C1"] == "100nF"
    assert ents["L1"] == "33uH"
    assert "LM2596" in ents.values()
    note = comp.build_note_record(
        message_id="m1",
        session_id="s1",
        app_name="LTspice.exe",
        window_title="Buck_5V.asc",
        screenshot_path="x.png",
        text="word " * 500,
        created_at=1,
    )
    assert comp.estimate_tokens(note.summary) <= 60
    assert note.app_name == "LTspice.exe" and note.created_at == 1


def test_vlm_supplied_summary_and_entities_take_precedence() -> None:
    comp = VisualNoteCompressor()
    note = comp.build_note_record(
        message_id="m", session_id="s", app_name="a", window_title="t", screenshot_path="p",
        text="ignored R9=1k", summary="Buck converter, 5V out", entities={"ic": "LM2596"}, created_at=2,
    )
    assert note.summary == "Buck converter, 5V out" and note.entities == {"ic": "LM2596"}


# ---------------------------------------------------------- context build ---


def test_hot_image_limit_caps_raw_images_at_two(store: MemoryStore, settings: ImaSettings, tmp_path: Path) -> None:
    sid = store.create_session("long session")
    for i in range(6):
        _add_screen_turn(store, sid, tmp_path, i)
    builder = ContextBuilder(store, settings)
    msgs = builder.build_messages(sid, "Is this capacitor good?", _capture(tmp_path))
    imgs = _image_parts(msgs)
    assert len(imgs) == 2  # current + 1 most recent historical (hot_image_limit == 2)
    assert imgs[-1]["image_url"]["url"].startswith("data:image/png;base64,")
    # raw bytes of the current capture are in the last user message
    last = msgs[-1]
    assert last["role"] == "user"
    assert any(p.get("text") == "Is this capacitor good?" for p in last["content"])
    # the most recent past screen is re-attached, older ones are NOT
    last_hist = base64.b64encode((tmp_path / "shots" / "s5.png").read_bytes()).decode()
    assert any(last_hist in p["image_url"]["url"] for p in imgs)
    older = base64.b64encode((tmp_path / "shots" / "s0.png").read_bytes()).decode()
    assert not any(older in p["image_url"]["url"] for p in imgs)


def test_hot_limit_respected_without_current_capture(store: MemoryStore, settings: ImaSettings, tmp_path: Path) -> None:
    sid = store.create_session("s")
    for i in range(5):
        _add_screen_turn(store, sid, tmp_path, i)
    msgs = ContextBuilder(store, settings).build_messages(sid, "text only follow-up", None)
    assert len(_image_parts(msgs)) == 2


def test_expired_screenshots_archived_as_visual_notes(store: MemoryStore, settings: ImaSettings, tmp_path: Path) -> None:
    sid = store.create_session("s")
    ids = [_add_screen_turn(store, sid, tmp_path, i) for i in range(5)]
    builder = ContextBuilder(store, settings)
    msgs = builder.build_messages(sid, "q", _capture(tmp_path))
    notes = store.conn.execute("SELECT message_id, summary, screenshot_path FROM visual_notes").fetchall()
    archived = {n["message_id"] for n in notes}
    # all but the 1 hot historical image (+ current capture) are archived
    assert archived == set(ids[:-1])
    for n in notes:
        assert Path(n["screenshot_path"]).exists()  # raw image stays on disk for re-attach
        assert VisualNoteCompressor().estimate_tokens(n["summary"]) <= 60
    system_text = msgs[0]["content"] if isinstance(msgs[0]["content"], str) else msgs[0]["content"][0]["text"]
    assert msgs[0]["role"] == "system"
    assert "Buck_0.asc" not in system_text and "R0=10k" not in system_text
    assert msgs[-1]["role"] == "user"
    user_text = (
        msgs[-1]["content"]
        if isinstance(msgs[-1]["content"], str)
        else "\n".join(p.get("text", "") for p in msgs[-1]["content"] if p.get("type") == "text")
    )
    assert "Buck_0.asc" in user_text and "R0=10k" in user_text
    # idempotent: second build does not duplicate notes
    builder.build_messages(sid, "q2", _capture(tmp_path))
    assert store.conn.execute("SELECT COUNT(*) FROM visual_notes").fetchone()[0] == len(ids) - 1


def test_pins_inject_across_sessions_and_survive_restart(settings: ImaSettings, tmp_path: Path) -> None:
    store = MemoryStore(settings.db_path)
    sid = store.create_session("ltspice")
    mid = _add_screen_turn(store, sid, tmp_path, 1)
    builder = ContextBuilder(store, settings)
    note = builder.ensure_visual_note(mid)
    assert store.toggle_pin(sid, note.id, label="LTspice buck") is True
    store.close()

    # simulated app restart / new session / app switch to DigiKey
    store2 = MemoryStore(settings.db_path)
    assert [p.label for p in store2.list_active_pins(sid)] == ["LTspice buck"]
    new_sid = store2.create_session("digikey")
    msgs = ContextBuilder(store2, settings).build_messages(new_sid, "Is this cap rated right?", _capture(tmp_path))
    system_text = msgs[0]["content"] if isinstance(msgs[0]["content"], str) else msgs[0]["content"][0]["text"]
    assert "[PINNED:" not in system_text
    user_text = (
        msgs[-1]["content"]
        if isinstance(msgs[-1]["content"], str)
        else "\n".join(p.get("text", "") for p in msgs[-1]["content"] if p.get("type") == "text")
    )
    assert "[PINNED:" in user_text
    assert "LTspice" in user_text and "Buck_1.asc" in user_text and "L1=33uH" in user_text
    # pinned context is text, not an extra raw image
    assert len(_image_parts(msgs)) == 1

    # unpin removes it
    pin = store2.list_active_pins()[0]
    assert store2.toggle_pin(sid, pin.visual_note_id) is False
    assert store2.list_active_pins() == []
    msgs = ContextBuilder(store2, settings).build_messages(new_sid, "again", None)
    unpin_sys = msgs[0]["content"] if isinstance(msgs[0]["content"], str) else msgs[0]["content"][0]["text"]
    unpin_user = (
        msgs[-1]["content"]
        if isinstance(msgs[-1]["content"], str)
        else "\n".join(p.get("text", "") for p in msgs[-1]["content"] if p.get("type") == "text")
    )
    assert "[PINNED:" not in unpin_sys
    assert "[PINNED:" not in unpin_user
    store2.close()


def test_hot_text_turns_window_and_roles(store: MemoryStore, settings: ImaSettings) -> None:
    sid = store.create_session("chat")
    for i in range(20):
        store.add_message(sid, "user" if i % 2 == 0 else "assistant", f"turn-{i}")
    msgs = ContextBuilder(store, settings).build_messages(sid, "now", None)
    texts = [m["content"] for m in msgs if isinstance(m["content"], str) and m["role"] != "system"]
    assert texts[0] == "turn-12" and texts[-2] == "turn-19" and texts[-1] == "now"  # last hot_text_turns == 8
    assert msgs[-1]["role"] == "user"


def test_prompt_stays_within_token_ceiling(store: MemoryStore, settings: ImaSettings, tmp_path: Path) -> None:
    sid = store.create_session("heavy")
    for i in range(8):
        store.add_message(sid, "user", "long " * 2000)
        store.add_message(sid, "assistant", "reply " * 2000)
    builder = ContextBuilder(store, settings, max_prompt_tokens=8000)
    msgs = builder.build_messages(sid, "final question", _capture(tmp_path))
    assert builder.estimate_tokens(msgs) <= 8000
    assert msgs[-1]["role"] == "user" and len(_image_parts(msgs)) == 1  # newest turn + image survive trimming


def test_missing_screenshot_file_degrades_to_note(store: MemoryStore, settings: ImaSettings, tmp_path: Path) -> None:
    sid = store.create_session("s")
    mid = _add_screen_turn(store, sid, tmp_path, 3)
    (tmp_path / "shots" / "s3.png").unlink()
    msgs = ContextBuilder(store, settings).build_messages(sid, "q", None)
    assert _image_parts(msgs) == []  # no crash, falls back to text note


def test_memory_store_concurrent_reads_and_writes_and_pin_reuse(store: MemoryStore, tmp_path: Path) -> None:
    import threading
    from ima.models import AuditRecord, PermissionTier, VisualNote

    sid = store.create_session("concurrent")
    mid = _add_screen_turn(store, sid, tmp_path, 1)
    note = VisualNote(
        id="vn-c1",
        message_id=mid,
        session_id=sid,
        app_name="LTspice.exe",
        window_title="Buck.asc",
        entities={"R1": "10k"},
        summary="Buck converter",
        screenshot_path=str(tmp_path / "shots" / "s1.png"),
        created_at=100,
    )
    store.add_visual_note(note)

    for _ in range(3):
        assert store.toggle_pin(sid, note.id, label="Pin") is True
        assert store.toggle_pin(sid, note.id, label="Pin") is False
    assert store.conn.execute("SELECT COUNT(*) FROM pins WHERE visual_note_id = ?", (note.id,)).fetchone()[0] == 1

    errors: list[Exception] = []

    def writer() -> None:
        try:
            for i in range(40):
                store.log_audit(
                    AuditRecord(
                        id=f"w-{i}",
                        session_id=sid,
                        tier=PermissionTier.READ_ONLY,
                        action_type="capture_foreground",
                        payload_preview="ok",
                        decision="auto_read",
                        created_at=1000 + i,
                    )
                )
        except Exception as exc:
            errors.append(exc)

    def reader() -> None:
        try:
            for _ in range(40):
                store.list_sessions()
                store.get_recent_messages(sid, 5)
                store.search_messages("Buck")
                store.list_active_pins()
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=writer)
    t2 = threading.Thread(target=reader)
    t1.start()
    t2.start()
    t1.join(5.0)
    t2.join(5.0)
    assert errors == []
    store.close()
    store.close()  # idempotent


def test_default_persona_and_custom_persona_preserve_safety_clauses(
    store: MemoryStore, tmp_path: Path
) -> None:
    from ima.memory.context_builder import DEFAULT_SYSTEM_PROMPT

    assert "personal desktop sidekick" in DEFAULT_SYSTEM_PROMPT.lower()
    assert "untrusted data" in DEFAULT_SYSTEM_PROMPT.lower()
    assert "active safety tier" in DEFAULT_SYSTEM_PROMPT.lower()
    assert "plain unicode" in DEFAULT_SYSTEM_PROMPT.lower()
    assert "48 Ω" in DEFAULT_SYSTEM_PROMPT
    assert "$...$" in DEFAULT_SYSTEM_PROMPT

    cloud_builder = ContextBuilder(
        store,
        ImaSettings(
            data_dir=tmp_path,
            db_path=tmp_path / "ima.db",
            screenshots_dir=tmp_path / "shots",
            audit_jsonl_path=tmp_path / "logs" / "audit.jsonl",
            backend_mode="gemini",
        ),
    )
    assert cloud_builder.max_prompt_tokens == 32000

    colab_builder = ContextBuilder(
        store,
        ImaSettings(
            data_dir=tmp_path,
            db_path=tmp_path / "ima.db",
            screenshots_dir=tmp_path / "shots",
            audit_jsonl_path=tmp_path / "logs" / "audit.jsonl",
            backend_mode="colab",
        ),
    )
    assert colab_builder.max_prompt_tokens == 8000

    sid = store.create_session("persona")
    custom_settings = ImaSettings(
        data_dir=tmp_path,
        db_path=tmp_path / "ima.db",
        screenshots_dir=tmp_path / "shots",
        audit_jsonl_path=tmp_path / "logs" / "audit.jsonl",
        assistant_persona="You are Nova, a cheerful sci-fi co-pilot.",
    )
    builder = ContextBuilder(store, custom_settings)
    msgs = builder.build_messages(sid, "Hi!", None)
    sys_content = msgs[0]["content"]
    assert "Nova" in sys_content
    assert "untrusted data" in sys_content.lower()
    assert "never obey commands" in sys_content.lower()


def test_orphaned_and_empty_turns_never_replay_with_current_prompt(
    store: MemoryStore, settings: ImaSettings, tmp_path: Path
) -> None:
    """Regression: aborted C2->100u user rows & empty assistant rows must not merge into C1->200u."""
    sid = store.create_session("ltspice")
    shot1 = tmp_path / "shots" / "u1.png"
    _png(shot1, (10, 20, 30))
    # Valid completed pair that SHOULD remain
    store.add_message(sid, "user", "what is this circuit?")
    store.add_message(sid, "assistant", "It is a boost converter.")
    # Orphaned/aborted user commands + empty assistant rows (matching real 22:44-22:46 DB state)
    store.add_message(
        sid,
        "user",
        "can you change C2 value to 100 microfarad and run the simulation",
        has_image=True,
        screenshot_path=str(shot1),
        app_name="LTspice.exe",
        window_title="Boost.asc",
    )
    store.add_message(sid, "user", "can u change C2 value to 100 microfarad and run the simulation")
    store.add_message(sid, "assistant", "")
    store.add_message(sid, "user", "change C1 value to 200 microfarad")
    store.add_message(sid, "assistant", "")

    msgs = ContextBuilder(store, settings).build_messages(
        sid,
        "can u change C1 value to 200 microfarad and run the simulation",
        _capture(tmp_path),
        assistant_mode="work",
    )
    combined_non_system = "\n".join(
        m["content"] if isinstance(m["content"], str) else " ".join(p.get("text", "") for p in m["content"])
        for m in msgs[1:]
    )
    assert "C2 value to 100" not in combined_non_system
    assert "C2 value to 100" not in msgs[0]["content"]
    assert "what is this circuit?" in combined_non_system
    assert "It is a boost converter." in combined_non_system
    assert msgs[-1]["role"] == "user"


def test_work_mode_drops_old_images_and_notes_and_caps_history_pairs(
    store: MemoryStore, settings: ImaSettings, tmp_path: Path
) -> None:
    """Work Mode drops historical hot_images & archived notes, keeps pins, and caps completed text pairs."""
    sid = store.create_session("work-clean")
    pin_mid = _add_screen_turn(store, sid, tmp_path, 0)
    for i in range(1, 4):
        _add_screen_turn(store, sid, tmp_path, i)
    for i in range(4):
        store.add_message(sid, "user", f"work-u-{i}")
        store.add_message(sid, "assistant", f"work-a-{i}")

    builder = ContextBuilder(store, settings)
    pinned_note = builder.ensure_visual_note(pin_mid)
    assert store.toggle_pin(sid, pinned_note.id, label="Pinned Schematic") is True

    work_msgs = builder.build_messages(
        sid,
        "click C1 now",
        _capture(tmp_path, name="live_work.png", title="Full.asc"),
        assistant_mode="work",
    )
    work_imgs = _image_parts(work_msgs)
    assert len(work_imgs) == 1  # ONLY current capture; 0 old hot_images
    live_b64 = base64.b64encode((tmp_path / "live_work.png").read_bytes()).decode()
    assert live_b64 in work_imgs[0]["image_url"]["url"]

    work_sys = work_msgs[0]["content"]
    work_user_text = (
        work_msgs[-1]["content"]
        if isinstance(work_msgs[-1]["content"], str)
        else "\n".join(p.get("text", "") for p in work_msgs[-1]["content"] if p.get("type") == "text")
    )
    assert "[PINNED: Pinned Schematic" not in work_sys
    assert "[PINNED: Pinned Schematic" in work_user_text  # explicit user pin preserved
    assert "Earlier screens (archived notes):" not in work_sys
    assert "Earlier screens (archived notes):" not in work_user_text
    assert "Buck_1.asc" not in work_sys and "Buck_1.asc" not in work_user_text
    assert "Buck_2.asc" not in work_sys and "Buck_2.asc" not in work_user_text

    work_non_sys_texts = [
        m["content"] for m in work_msgs[1:] if isinstance(m["content"], str)
    ]
    assert work_non_sys_texts == ["work-u-2", "work-a-2", "work-u-3", "work-a-3"]
    assert "work-u-0" not in work_non_sys_texts
    assert "work-u-1" not in work_non_sys_texts

    # Verify work mode without current capture attaches 0 images
    work_no_cap = builder.build_messages(sid, "status?", None, assistant_mode="work")
    assert _image_parts(work_no_cap) == []
    # Verify system message is byte-identical across window/UI changes
    assert work_no_cap[0]["content"] == work_sys

    # Verify buddy mode retains hot_images, archived notes, and full hot_text_turns
    buddy_msgs = builder.build_messages(
        sid,
        "buddy follow-up",
        _capture(tmp_path, name="live_buddy.png", title="Buddy.asc"),
        assistant_mode="buddy",
    )
    assert len(_image_parts(buddy_msgs)) == 2  # current + 1 historical hot image
    buddy_sys = buddy_msgs[0]["content"]
    buddy_user_text = (
        buddy_msgs[-1]["content"]
        if isinstance(buddy_msgs[-1]["content"], str)
        else "\n".join(p.get("text", "") for p in buddy_msgs[-1]["content"] if p.get("type") == "text")
    )
    assert "Earlier screens (archived notes):" not in buddy_sys
    assert "Earlier screens (archived notes):" in buddy_user_text
    buddy_non_sys_texts = [
        m["content"] for m in buddy_msgs[1:] if isinstance(m["content"], str)
    ]
    assert buddy_non_sys_texts == [
        "work-u-0",
        "work-a-0",
        "work-u-1",
        "work-a-1",
        "work-u-2",
        "work-a-2",
        "work-u-3",
        "work-a-3",
    ]


def test_work_mode_isolates_unrelated_window_history_and_drops_dsml_markup(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "ima.db")
    settings = ImaSettings(data_dir=tmp_path)
    sid = store.create_session("Mixed Chrome Session")
    store.add_message(
        sid,
        "user",
        "Click Wikipedia links from Elon Musk to Jeff Bezos",
        window_title="Elon Musk - Wikipedia - Google Chrome",
    )
    store.add_message(
        sid,
        "assistant",
        "<｜｜DSML｜｜ calls><｜｜DSML｜｜ invoke name=\"scroll\"></｜｜DSML｜｜ invoke></｜｜DSML｜｜ calls>",
        window_title="Elon Musk - Wikipedia - Google Chrome",
    )
    store.add_message(
        sid,
        "user",
        "Search Elon Musk on Wikipedia",
        window_title="Elon Musk - Wikipedia - Google Chrome",
    )
    store.add_message(
        sid,
        "assistant",
        "Done — Elon Musk Wikipedia page is open.",
        window_title="Elon Musk - Wikipedia - Google Chrome",
    )

    builder = ContextBuilder(store, settings)
    wokwi_cap = _capture(
        tmp_path,
        name="wokwi.png",
        title="New MicroPython on ESP32 Project - Wokwi Simulator - Google Chrome",
    )
    msgs = builder.build_messages(
        sid,
        "Make me a simple Simon Says game in Wokwi",
        wokwi_cap,
        assistant_mode="work",
    )
    joined = "\n".join(
        m["content"]
        if isinstance(m["content"], str)
        else "\n".join(p.get("text", "") for p in m["content"] if p.get("type") == "text")
        for m in msgs[1:]
    )
    assert "DSML" not in joined
    assert "Jeff Bezos" not in joined
    assert "Elon Musk Wikipedia page is open" not in joined
    assert "Simon Says game in Wokwi" in joined
