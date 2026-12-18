"""Unit tests for fail-closed egress policy (`ima.security.egress`)."""

from __future__ import annotations

import pytest

from ima.config import ImaSettings
from ima.security.egress import EgressError, EgressPolicy, is_loopback_host


def test_default_policy_fails_closed() -> None:
    policy = EgressPolicy()
    assert policy.local_only is True
    assert policy.allow_cloud_tts is False
    assert policy.allowed_gateway_hosts == ()
    assert policy.can_use_cloud_tts() is False

    with pytest.raises(EgressError):
        policy.check_gateway_url("https://abc.trycloudflare.com")
    assert policy.check_gateway_url("http://127.0.0.1:8000/") == "http://127.0.0.1:8000"


@pytest.mark.parametrize(
    "local_only,allow_cloud_tts,expected",
    [
        (True, True, False),
        (True, False, False),
        (False, False, False),
        (False, True, True),
    ],
)
def test_can_use_cloud_tts_matrix(local_only: bool, allow_cloud_tts: bool, expected: bool) -> None:
    policy = EgressPolicy(local_only=local_only, allow_cloud_tts=allow_cloud_tts)
    assert policy.can_use_cloud_tts() is expected


@pytest.mark.parametrize(
    "host,expected",
    [
        ("127.0.0.1", True),
        ("localhost", True),
        ("LOCALHOST", True),
        ("::1", True),
        ("[::1]", True),
        ("127.0.0.1.evil.com", False),
        ("localhost.evil.com", False),
        ("192.168.1.10", False),
        ("abc.trycloudflare.com", False),
        (None, False),
        ("", False),
    ],
)
def test_is_loopback_host(host: str | None, expected: bool) -> None:
    assert is_loopback_host(host) is expected


def test_local_only_blocks_remote_even_if_allowlisted() -> None:
    policy = EgressPolicy(
        local_only=True,
        allow_cloud_tts=True,
        allowed_gateway_hosts=("abc.trycloudflare.com", "*"),
    )
    assert policy.can_use_cloud_tts() is False
    with pytest.raises(EgressError, match="local_only=True"):
        policy.check_gateway_url("https://abc.trycloudflare.com")
    assert policy.check_gateway_url("http://localhost:8080/") == "http://localhost:8080"
    assert policy.check_gateway_url("http://[::1]:8080") == "http://[::1]:8080"


def test_remote_allowlist_exact_wildcard_and_rejections() -> None:
    policy = EgressPolicy(
        local_only=False,
        allow_cloud_tts=False,
        allowed_gateway_hosts=("exact.ngrok.app", "*.trycloudflare.com"),
    )
    assert policy.check_gateway_url("https://exact.ngrok.app/") == "https://exact.ngrok.app"
    assert policy.check_gateway_url("https://my-tunnel.trycloudflare.com") == "https://my-tunnel.trycloudflare.com"

    for bad in (
        "https://trycloudflare.com",
        "https://eviltrycloudflare.com",
        "https://other.example.com",
        "http://exact.ngrok.app",  # non-TLS remote rejected
        "https://user:pass@exact.ngrok.app",
        "ftp://exact.ngrok.app",
        "   ",
        "",
    ):
        with pytest.raises(EgressError):
            policy.check_gateway_url(bad)


def test_empty_allowlist_fails_closed_when_not_local_only() -> None:
    policy = EgressPolicy(local_only=False, allow_cloud_tts=False, allowed_gateway_hosts=())
    with pytest.raises(EgressError, match="empty"):
        policy.check_gateway_url("https://abc.trycloudflare.com")
    assert policy.check_gateway_url("http://127.0.0.1:8000") == "http://127.0.0.1:8000"


def test_from_settings_extracts_hosts_and_respects_local_tts() -> None:
    settings = ImaSettings(
        gateway_url="https://gw.trycloudflare.com",
        fallback_gateway_url="https://fb.ngrok.app",
        tts_provider="local",
    )
    policy = EgressPolicy.from_settings(settings)
    assert policy.local_only is False
    assert policy.can_use_cloud_tts() is False
    assert policy.allowed_gateway_hosts == ("gw.trycloudflare.com", "fb.ngrok.app")
    assert policy.check_gateway_url("https://gw.trycloudflare.com") == "https://gw.trycloudflare.com"
    with pytest.raises(EgressError):
        policy.check_gateway_url("https://unlisted.trycloudflare.com")
