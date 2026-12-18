"""Unit tests for linear-time secret redaction (`ima.security.redact`)."""

from __future__ import annotations

import time

import pytest

from ima.security.redact import MARK, MAX_SCAN, redact_secrets, remember_env, scrub_long_tokens


def test_empty_and_plain_text_preserved() -> None:
    assert redact_secrets("") == ""
    msg = "HTTP 502 Bad Gateway from Qwen/Qwen2.5-VL-7B-Instruct (id 550e8400-e29b-41d4-a716-446655440000)"
    assert redact_secrets(msg) == msg


def test_bearer_and_basic_and_custom_auth_headers() -> None:
    assert redact_secrets("Authorization: Bearer tok_supersecret123") == f"Authorization: Bearer {MARK}"
    assert redact_secrets("authorization: Basic dXNlcjpwYXNzMTIz") == f"authorization: Basic {MARK}"
    assert redact_secrets("Authorization: ApiKey abcdef123456") == f"Authorization: ApiKey {MARK}"
    assert redact_secrets("Authorization: CustomScheme secretval999") == f"Authorization: {MARK}"


def test_common_api_keys_and_jwts() -> None:
    cases = [
        "failed with sk-proj-abc123def456ghi789",
        "key sk-ant-api03-abcdef1234567890",
        "slack xoxb-1234567890-abcdef1234",
        "vercel vck_1234567890abcdef1234",
        "google AIzaSyDummyKeyValue1234567890abcdefg",
        "github ghp_1234567890abcdef1234567890abcdef",
        "hf hf_AbCdEfGhIjKlMnOpQrStUvWxYz",
        "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.sigValue1234",
    ]
    for sample in cases:
        out = redact_secrets(sample)
        assert MARK in out, f"Expected {sample!r} to be redacted, got {out!r}"


def test_signed_url_query_params_scrubbed() -> None:
    url = (
        "https://storage.example.com/blob?key=mysecretkey123&token=tok999&sig=abc123def"
        "&signature=sigval&X-Amz-Signature=deadbeef1234&access_token=at_123456&safe=ok"
    )
    out = redact_secrets(url)
    assert "mysecretkey123" not in out
    assert "tok999" not in out
    assert "abc123def" not in out
    assert "sigval" not in out
    assert "deadbeef1234" not in out
    assert "at_123456" not in out
    assert "&safe=ok" in out
    assert out.startswith("https://storage.example.com/blob?key=[REDACTED]")


def test_url_userinfo_scrubbed_including_at_and_slash_in_password() -> None:
    s1 = "Connect failed via https://alice:s3cr@t/pass@proxy.local:8443/v1"
    out1 = redact_secrets(s1)
    assert "alice" not in out1
    assert "s3cr@t/pass" not in out1
    assert f"https://{MARK}@proxy.local:8443/v1" in out1

    s2 = '"http://u1:p1@a.example.com","http://u2:p2@b.example.com"'
    out2 = redact_secrets(s2)
    assert "p1" not in out2 and "p2" not in out2
    assert "@a.example.com" in out2 and "@b.example.com" in out2


def test_configured_env_and_extra_secrets_longest_first(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IMA_GATEWAY_TOKEN", "short_secret_123")
    monkeypatch.setenv("CUSTOM_APP_API_KEY", "short_secret_123_extended_tail")
    remember_env("MY_SPECIAL_VAR")
    monkeypatch.setenv("MY_SPECIAL_VAR", "custom_env_secret_9876")

    text = "err short_secret_123_extended_tail and custom_env_secret_9876 and extra_tok_val"
    out = redact_secrets(text, extra_secrets=("extra_tok_val", "extra_tok"))
    assert "extended_tail" not in out
    assert "custom_env_secret_9876" not in out
    assert "extra_tok" not in out
    assert out == f"err {MARK} and {MARK} and {MARK}"


def test_high_entropy_token_runs_and_support_id_preservation() -> None:
    raw = (
        "unknown key 9aB3cD7eF1gH5iJ2kL8mN4pQ6rS0tU, "
        "masked gsk_ab12****************wxyz, "
        "b64 Ab3Cd9Ef2Gh7Jk4Mn8Pq1Rs5Tu6Vw0Xy/Za+Bc= "
        "keep req_8f1a2b3c4d5e6f70 gen-9f8e7d6c5b4a3f2e "
        "request_id=8f1a2b3c4d5e6f70 trace_id=1234567890abcdef1234567890abcdef"
    )
    out = redact_secrets(raw)
    assert "9aB3cD7eF1gH5iJ2kL8mN4pQ6rS0tU" not in out
    assert "gsk_ab12****************wxyz" not in out
    assert "Ab3Cd9Ef2Gh7Jk4Mn8Pq1Rs5Tu6Vw0Xy/Za+Bc=" not in out
    assert "req_8f1a2b3c4d5e6f70" in out
    assert "gen-9f8e7d6c5b4a3f2e" in out
    assert "request_id=8f1a2b3c4d5e6f70" in out
    assert "trace_id=1234567890abcdef1234567890abcdef" in out


def test_linear_time_on_large_adversarial_input() -> None:
    payload = ("https://example.com/" + "a" * 200 + " ") * 600
    t0 = time.monotonic()
    out = redact_secrets(payload)
    elapsed = time.monotonic() - t0
    assert len(out) <= MAX_SCAN
    assert elapsed < 0.5
    assert scrub_long_tokens("") == ""
