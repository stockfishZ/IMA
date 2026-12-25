"""Unit & policy-integration tests for IMA's deterministic local instant command matcher."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from ima.actions.audit import AuditLogger
from ima.actions.executor import ActionExecutor
from ima.actions.instant import InstantCommandMatcher, InstantMatch
from ima.actions.policy import ActionPolicy
from ima.config import ImaSettings
from ima.memory.store import MemoryStore
from ima.models import ActionType, PermissionTier


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class _FakeClipboard:
    def __init__(self) -> None:
        self.value: str | None = None

    def snapshot(self) -> str | None:
        return self.value

    def set_text(self, text: str) -> None:
        self.value = text

    def restore(self, snap: str | None) -> None:
        self.value = snap


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    src = tmp_path / "ima"
    src.mkdir()
    (src / "notes.txt").write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# Demo Workspace\n", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=12345\n", encoding="utf-8")
    return tmp_path


@pytest.fixture()
def settings(workspace: Path) -> ImaSettings:
    return ImaSettings(
        project_root=workspace,
        data_dir=workspace / "data",
        db_path=workspace / "data" / "ima.db",
        screenshots_dir=workspace / "data" / "shots",
        audit_jsonl_path=workspace / "data" / "logs" / "audit.jsonl",
        allowed_project_roots=[str(workspace)],
        allowed_read_roots=[str(workspace)],
    )


def test_open_app_and_polite_wrappers(workspace: Path):
    matcher = InstantCommandMatcher(default_root=workspace)

    m1 = matcher.match("open notepad")
    assert isinstance(m1, InstantMatch)
    assert m1.action_type == ActionType.OPEN_APP
    assert m1.args == {"app": "notepad"}
    assert "notepad" in m1.summary.lower()
    assert m1.spoken_ack

    m2 = matcher.match("Hey IMA, please open the calculator app please!")
    assert m2 is not None
    assert m2.action_type == ActionType.OPEN_APP
    assert m2.args == {"app": "calculator"}

    m3 = matcher.match("launch vscode")
    assert m3 is not None
    assert m3.action_type == ActionType.OPEN_APP
    assert m3.args == {"app": "vscode"}


def test_open_url_explicit_and_bare_domains(workspace: Path):
    matcher = InstantCommandMatcher(default_root=workspace)

    m1 = matcher.match("open https://docs.python.org/3/library/re.html")
    assert m1 is not None
    assert m1.action_type == ActionType.OPEN_URL
    assert m1.args == {"url": "https://docs.python.org/3/library/re.html"}

    m2 = matcher.match("Open github.com.")
    assert m2 is not None
    assert m2.action_type == ActionType.OPEN_URL
    assert m2.args == {"url": "https://github.com"}

    m3 = matcher.match("open localhost:8080")
    assert m3 is not None
    assert m3.action_type == ActionType.OPEN_URL
    assert m3.args == {"url": "http://localhost:8080"}


def test_copy_to_clipboard(workspace: Path):
    matcher = InstantCommandMatcher(default_root=workspace)

    m1 = matcher.match('copy "git status -sb"')
    assert m1 is not None
    assert m1.action_type == ActionType.COPY_TO_CLIPBOARD
    assert m1.args == {"payload": "git status -sb"}

    m2 = matcher.match("copy .tran 10m to clipboard")
    assert m2 is not None
    assert m2.action_type == ActionType.COPY_TO_CLIPBOARD
    assert m2.args == {"payload": ".tran 10m"}

    m3 = matcher.match("copy 192.168.1.50")
    assert m3 is not None
    assert m3.action_type == ActionType.COPY_TO_CLIPBOARD
    assert m3.args == {"payload": "192.168.1.50"}


def test_list_read_and_search_commands(workspace: Path):
    matcher = InstantCommandMatcher(default_root=workspace)

    m_list = matcher.match(f"list {workspace}")
    assert m_list is not None
    assert m_list.action_type == ActionType.LIST_DIRECTORY
    assert m_list.args["path"] == str(workspace)

    m_list_rel = matcher.match("list files in ima")
    assert m_list_rel is not None
    assert m_list_rel.action_type == ActionType.LIST_DIRECTORY
    assert Path(m_list_rel.args["path"]) == (workspace / "ima")

    m_read = matcher.match("read ima/notes.txt lines 2 to 3")
    assert m_read is not None
    assert m_read.action_type == ActionType.READ_FILE
    assert Path(m_read.args["path"]) == (workspace / "ima" / "notes.txt")
    assert m_read.args["line_range"] == "2:3"

    m_read_pref = matcher.match("read lines 1:2 of README.md")
    assert m_read_pref is not None
    assert m_read_pref.action_type == ActionType.READ_FILE
    assert Path(m_read_pref.args["path"]) == (workspace / "README.md")
    assert m_read_pref.args["line_range"] == "1:2"

    m_read_abs = matcher.match(f"read {workspace / 'ima' / 'notes.txt'}")
    assert m_read_abs is not None
    assert m_read_abs.action_type == ActionType.READ_FILE
    assert Path(m_read_abs.args["path"]) == (workspace / "ima" / "notes.txt")

    m_search = matcher.match("find *.txt in ima")
    assert m_search is not None
    assert m_search.action_type == ActionType.SEARCH_FILES
    assert m_search.args["pattern"] == "*.txt"
    assert Path(m_search.args["root_dir"]) == (workspace / "ima")

    m_search_root = matcher.match("search for notes")
    assert m_search_root is not None
    assert m_search_root.action_type == ActionType.SEARCH_FILES
    assert m_search_root.args == {"root_dir": str(workspace), "pattern": "notes"}


def test_repeat_within_15_seconds_and_expiry(workspace: Path):
    clock = _FakeClock(start=500.0)
    matcher = InstantCommandMatcher(default_root=workspace, clock=clock)

    assert matcher.match("again") is None

    first = matcher.match("list ima")
    assert first is not None

    clock.now = 510.0  # 10 s later (< 15 s)
    again = matcher.match("again")
    assert again == first

    clock.now = 526.0  # 16 s after the repeated command (> 15 s)
    assert matcher.match("again") is None


@pytest.mark.parametrize(
    "utterance",
    [
        "",
        "   ",
        "hey ima how are you",
        "what is on my screen right now",
        "open the settings and turn on dark mode",
        "open notepad and write a grocery list",
        "open chrome to check my email",
        "open a file",
        "open the browser",
        "open it",
        "open the file README.md",
        "copy that",
        "copy this error",
        "copy the code from the screen",
        "copy a reply to Anna",
        "read this file and explain it",
        "read the error on screen",
        "read my mind",
        "list three things I should fix",
        "list the bugs in this project",
        "find out why the server crashed",
        "search the web for LM2596 datasheet",
        "find a bug in my code",
        "search for how voltage regulators work",
        "open notepad\ncalc",
    ],
)
def test_ambiguous_or_conversational_utterances_fall_through_to_vlm(workspace: Path, utterance: str):
    matcher = InstantCommandMatcher(default_root=workspace)
    assert matcher.match(utterance) is None


def test_instant_matches_flow_through_action_policy_and_executor(workspace: Path, settings: ImaSettings):
    settings.ensure_data_dirs()
    store = MemoryStore(settings.db_path)
    audit = AuditLogger(store, settings.audit_jsonl_path)
    policy = ActionPolicy(settings)
    clip = _FakeClipboard()
    opened_apps: list[str] = []
    opened_urls: list[str] = []
    executor = ActionExecutor(
        policy,
        audit,
        clipboard=clip,
        open_app_fn=lambda app: opened_apps.append(app) or True,
        open_url_fn=lambda url: opened_urls.append(url) or True,
    )
    matcher = InstantCommandMatcher(default_root=workspace)

    # 1. Tier-0 read auto-runs after ActionPolicy check
    read_match = matcher.match("read ima/notes.txt lines 2 to 3")
    assert read_match is not None
    read_prop = read_match.to_proposal()
    read_dec = policy.evaluate(read_prop)
    assert read_dec.allowed is True
    assert read_dec.tier == PermissionTier.READ_ONLY
    assert read_dec.requires_approval is False
    read_res = executor.execute(read_prop, approved=True)
    assert read_res.ok is True
    assert "2: line2" in read_res.output and "3: line3" in read_res.output

    # 2. v2 default policy auto-approves bare allowlisted apps and clipboard copy;
    #    open_url stays gated. Explicit opt-out restores gating for all three.
    strict_policy = ActionPolicy(
        settings,
        auto_approve_copy=False,
        auto_approve_allowlisted_apps=False,
    )
    strict_executor = ActionExecutor(
        strict_policy,
        audit,
        clipboard=clip,
        open_app_fn=lambda app: opened_apps.append(app) or True,
        open_url_fn=lambda url: opened_urls.append(url) or True,
    )
    for cmd, expected_type, expected_auto in [
        ("open notepad", ActionType.OPEN_APP, True),
        ("open https://example.com", ActionType.OPEN_URL, False),
        ('copy "hello"', ActionType.COPY_TO_CLIPBOARD, True),
    ]:
        m = matcher.match(cmd)
        assert m is not None and m.action_type == expected_type
        prop = m.to_proposal()
        dec = policy.evaluate(prop)
        assert dec.allowed is True
        assert dec.tier == PermissionTier.LOW_IMPACT
        assert dec.requires_approval is (not expected_auto)

        strict_dec = strict_policy.evaluate(prop)
        assert strict_dec.allowed is True
        assert strict_dec.tier == PermissionTier.LOW_IMPACT
        assert strict_dec.requires_approval is True
        # Denied/cancelled before approval under strict policy -> must not execute
        cancel_res = strict_executor.execute(prop, approved=False)
        assert cancel_res.ok is False and cancel_res.decision == "cancelled"

    assert opened_apps == []
    assert opened_urls == []
    assert clip.value is None

    # 3. Tier-3 denylist still hard-blocks dangerous targets matched locally
    blocked_app = matcher.match("open cmd")
    assert blocked_app is not None
    blocked_app_dec = policy.evaluate(blocked_app.to_proposal())
    assert blocked_app_dec.allowed is False
    assert blocked_app_dec.tier == PermissionTier.HARD_BLOCKED

    blocked_env = matcher.match("read .env")
    assert blocked_env is not None
    blocked_env_dec = policy.evaluate(blocked_env.to_proposal())
    assert blocked_env_dec.allowed is False
    assert blocked_env_dec.tier == PermissionTier.HARD_BLOCKED


def test_phase3_instant_matchers_and_proposals(workspace: Path):
    import json

    matcher = InstantCommandMatcher(default_root=workspace)

    for phrase in ("list windows", "show windows", "what windows are open", "what windows are open?"):
        m = matcher.match(phrase)
        assert m is not None, phrase
        assert m.action_type == ActionType.LIST_WINDOWS
        assert m.args == {}
        prop = m.to_proposal()
        assert prop.action_type == ActionType.LIST_WINDOWS
        assert prop.payload == ""
        assert prop.tier == PermissionTier.READ_ONLY

    for phrase, expected in (
        ("switch to notepad", "notepad"),
        ("focus notepad", "notepad"),
        ("go to window notepad", "notepad"),
        ("switch to the notepad", "notepad"),
    ):
        m = matcher.match(phrase)
        assert m is not None, phrase
        assert m.action_type == ActionType.FOCUS_WINDOW
        assert m.args == {"target": expected}
        prop = m.to_proposal()
        assert prop.action_type == ActionType.FOCUS_WINDOW
        assert json.loads(prop.payload) == {"target": expected}
        assert prop.tier == PermissionTier.LOW_IMPACT

    for phrase in (
        "read clipboard",
        "what's in my clipboard",
        "what is in my clipboard",
        "show clipboard",
    ):
        m = matcher.match(phrase)
        assert m is not None, phrase
        assert m.action_type == ActionType.READ_CLIPBOARD
        assert m.args == {}
        prop = m.to_proposal()
        assert prop.action_type == ActionType.READ_CLIPBOARD
        assert prop.payload == ""
        assert prop.tier == PermissionTier.READ_ONLY

    for phrase, seconds in (
        ("wait 2 seconds", 2.0),
        ("pause 0.5 seconds", 0.5),
        ("wait 10 seconds", 10.0),
        ("wait 0.1 seconds", 0.1),
    ):
        m = matcher.match(phrase)
        assert m is not None, phrase
        assert m.action_type == ActionType.WAIT
        assert m.args == {"seconds": seconds}
        prop = m.to_proposal()
        assert prop.action_type == ActionType.WAIT
        assert json.loads(prop.payload) == {"seconds": seconds}
        assert prop.tier == PermissionTier.READ_ONLY

    m_grep = matcher.match("grep TODO in ima")
    assert m_grep is not None
    assert m_grep.action_type == ActionType.GREP_FILES
    assert m_grep.args["pattern"] == "TODO"
    assert Path(m_grep.args["root_dir"]) == (workspace / "ima")
    prop = m_grep.to_proposal()
    assert prop.action_type == ActionType.GREP_FILES
    assert prop.working_dir == str(workspace / "ima")
    assert json.loads(prop.payload) == {"pattern": "TODO"}
    assert prop.tier == PermissionTier.READ_ONLY

    m_quoted = matcher.match('grep "hello world" in ima')
    assert m_quoted is not None
    assert m_quoted.action_type == ActionType.GREP_FILES
    assert m_quoted.args["pattern"] == "hello world"


@pytest.mark.parametrize(
    "utterance",
    [
        "switch to dark mode and save",
        "focus notepad and type hello",
        "focus on my code",
        "wait 99 seconds",
        "wait 0 seconds",
        "wait 10.5 seconds",
        "wait 2 minutes",
        "grep foo",
        "grep foo in my code",
        "list windows and close them",
        "show windows on screen",
        "what's in my clipboard and copy it",
        "what is in the clipboard store",
    ],
)
def test_phase3_ambiguous_utterances_fall_through_to_vlm(workspace: Path, utterance: str):
    matcher = InstantCommandMatcher(default_root=workspace)
    assert matcher.match(utterance) is None


def test_instant_match_latency_is_sub_millisecond(workspace: Path):
    matcher = InstantCommandMatcher(default_root=workspace)
    samples = [
        "open notepad",
        "open https://github.com/openai",
        'copy "pytest -q"',
        "list ima",
        "read README.md",
        "find *.txt",
        "explain why this buck converter oscillates",
    ]
    t0 = time.perf_counter()
    for _ in range(100):
        for s in samples:
            matcher.match(s)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    per_call_ms = elapsed_ms / (100 * len(samples))
    assert per_call_ms < 1.0
