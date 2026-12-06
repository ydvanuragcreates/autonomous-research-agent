"""Transport security settings from the environment."""

from __future__ import annotations

import pytest

from research_server.server import ServerSettings, transport_security


def test_allowed_hosts_enable_rebinding_protection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RESEARCH_ALLOWED_HOSTS", "research-server:*, localhost:*")
    settings = ServerSettings.from_env()
    assert settings.allowed_hosts == ("research-server:*", "localhost:*")
    security = transport_security(settings)
    assert security is not None and security.enable_dns_rebinding_protection
    assert security.allowed_hosts == ["research-server:*", "localhost:*"]


def test_no_allowed_hosts_keeps_sdk_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RESEARCH_ALLOWED_HOSTS", raising=False)
    assert transport_security(ServerSettings.from_env()) is None
