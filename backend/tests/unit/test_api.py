from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.config import Settings
from app.core.container import build_container
from app.core.logging import redact_processor
from app.main import create_app
from app.mcp.config import MCPConfig
from tests.fakes import ScriptedProvider, calls, gateway_with, text
from tests.unit.test_mcp import config as mcp_server_config
from tests.unit.test_mcp import factory_for, research_server

TOKEN = "dev-token"  # noqa: S105 - test fixture


@pytest.fixture
def provider() -> ScriptedProvider:
    return ScriptedProvider([])


@pytest.fixture
def client(provider: ScriptedProvider) -> Iterator[TestClient]:
    settings = Settings(
        app_env="test", api_token=SecretStr(TOKEN), anthropic_api_key=None, database_url=None, redis_url=None
    )
    mcp_config = MCPConfig(
        servers={
            "research": mcp_server_config(
                "research", allow=["web_search"], overrides={"web_search": {"permission": "read"}}
            ),
            "offline": mcp_server_config("offline", allow=["*"], enabled=False, disabled_reason="test"),
        }
    )
    container = build_container(
        settings,
        gateway=gateway_with(provider),
        mcp_config=mcp_config,
        mcp_client_factory=factory_for({"research": research_server()}),
    )
    with TestClient(create_app(settings, container=container)) as c:
        yield c


AUTH = {"Authorization": f"Bearer {TOKEN}"}


def test_health_is_public_and_ready_checks_provider(client: TestClient) -> None:
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/ready").json()["default_profile"] == "test"


def test_auth_required(client: TestClient) -> None:
    assert client.get("/api/v1/tools").status_code == 401
    assert client.get("/api/v1/tools", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_lists_models_and_tools(client: TestClient) -> None:
    models = {m["name"]: m for m in client.get("/api/v1/models", headers=AUTH).json()}
    assert models["test"]["is_default"] and models["test"]["available"]
    assert models["missing"]["available"] is False
    tools = {t["qualified_name"]: t for t in client.get("/api/v1/tools", headers=AUTH).json()}
    assert set(tools) == {
        "builtin__calculator",
        "builtin__current_time",
        "workspace__save_file",
        "research__web_search",
        "research__flaky",
    }
    assert tools["workspace__save_file"]["permission"] == "write"
    assert tools["research__web_search"]["source"] == "mcp"
    assert tools["research__web_search"]["permission"] == "read"
    assert tools["research__flaky"]["enabled"] is False
    assert tools["research__flaky"]["permission"] == "write"


def test_mcp_status_and_refresh(client: TestClient) -> None:
    servers = {s["name"]: s for s in client.get("/api/v1/mcp/servers", headers=AUTH).json()}
    assert servers["research"]["state"] == "connected"
    assert servers["research"]["enabled_tool_count"] == 1
    assert servers["offline"]["state"] == "disabled"
    refreshed = client.post("/api/v1/tools/refresh", headers=AUTH).json()
    assert refreshed["servers"] == {"research": None}
    assert refreshed["tool_count"] == 5


def test_agent_run(client: TestClient, provider: ScriptedProvider) -> None:
    provider.script.extend([calls(("builtin__calculator", {"expression": "6*7"})), text("42")])
    resp = client.post("/api/v1/agent/runs", json={"objective": "6 times 7?"}, headers=AUTH)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["answer"] == "42"
    assert body["tool_invocations"][0]["status"] == "succeeded"
    assert body["usage"]["llm_calls"] == 2


def test_agent_run_errors(client: TestClient) -> None:
    assert client.post("/api/v1/agent/runs", json={"objective": ""}, headers=AUTH).status_code == 422
    r = client.post("/api/v1/agent/runs", json={"objective": "x", "profile": "nope"}, headers=AUTH)
    assert r.status_code == 422
    r = client.post("/api/v1/agent/runs", json={"objective": "x", "profile": "missing"}, headers=AUTH)
    assert r.status_code == 503


def test_production_requires_token() -> None:
    with pytest.raises(RuntimeError, match="API_TOKEN"):
        create_app(Settings(app_env="production", api_token=None))
    # docker compose passes an unset variable as "": that must not count as a token
    with pytest.raises(RuntimeError, match="API_TOKEN"):
        create_app(Settings(app_env="production", api_token="  "))  # type: ignore[arg-type]  # noqa: S106
    assert Settings(anthropic_api_key="", llm_profile="", database_url="").anthropic_api_key is None  # type: ignore[arg-type]


def test_log_redaction() -> None:
    event = redact_processor(
        None,
        "info",
        {"event": "x", "api_key": "sk-1", "input_tokens": 5, "headers": {"Authorization": "Bearer a"}},
    )
    assert event["api_key"] == "***redacted***"
    assert event["input_tokens"] == 5
    assert event["headers"] == {"Authorization": "***redacted***"}
