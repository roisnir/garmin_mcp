"""GARMIN_MCP_MULTI_USER on the real HTTP app (#22). Offline: Garmin is faked.

Signing in arrives in part 2, so a test header stands in for the access token.
"""

import asyncio
import json
import threading
from unittest.mock import Mock

import httpx
import pytest
from mcp.server.fastmcp import FastMCP
from sse_starlette.sse import AppStatus
from starlette.testclient import TestClient

import garmin_mcp
from garmin_mcp import user_clients
from garmin_mcp.user_clients import UserClients
from tests.unit.test_user_clients import FakeGarmin, signed_in, signed_in_garmin


@pytest.fixture
def env(monkeypatch, tmp_path):
    # sse-starlette keeps a process-wide event bound to the first loop it saw.
    monkeypatch.setattr(AppStatus, "should_exit_event", None, raising=False)
    for name in (
        "GARMIN_MCP_HOST", "GARMIN_MCP_PORT", "GARMIN_MCP_PATH", "GARMIN_MCP_HTTP_TOKEN",
        "GARMIN_TOOL_PROFILE", "GARMIN_ENABLED_TOOLS", "GARMIN_DISABLED_TOOLS",
        "GARMIN_FIT_DOWNLOAD_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GARMIN_MCP_MULTI_USER", "true")
    monkeypatch.setenv("GARMIN_MCP_STATELESS_HTTP", "true")
    monkeypatch.setenv("GARMIN_MCP_TRANSPORT", "streamable-http")
    monkeypatch.setenv("GARMIN_MCP_USER_TOKENS_DIR", str(tmp_path / "users"))
    monkeypatch.setenv("GARMIN_FIT_CONFIG", str(tmp_path / "fit.json"))
    monkeypatch.setattr(user_clients, "Garmin", FakeGarmin)
    # The single global account must never be logged in to in this mode.
    monkeypatch.setattr(
        garmin_mcp, "init_api", Mock(side_effect=AssertionError("global login"))
    )
    return monkeypatch


def _build_app(monkeypatch):
    built = {}
    monkeypatch.setattr(
        FastMCP, "run", lambda self, **_: built.update(app=self.streamable_http_app())
    )
    garmin_mcp.main()
    app = built["app"]

    async def with_test_user(scope, receive, send):
        user = dict(scope.get("headers") or ()).get(b"x-test-user")
        if user is None:
            return await app(scope, receive, send)
        with signed_in(user.decode()):
            await app(scope, receive, send)

    with_test_user.starlette = app
    return with_test_user


def _request(name, arguments=None, user=None):
    headers = {"Accept": "application/json, text/event-stream", "Host": "127.0.0.1:8000"}
    if user:
        headers["X-Test-User"] = user
    body = {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": arguments or {}},
    }
    return {"url": "/mcp", "headers": headers, "json": body}


def _result_text(response):
    data = next(line for line in response.text.splitlines() if line.startswith("data:"))
    return json.loads(data[len("data:"):])["result"]["content"][0]["text"]


def _call_tool(client, name, arguments=None, user=None):
    return _result_text(client.post(**_request(name, arguments, user)))


def _sign_in(tmp_path, **accounts):
    clients = UserClients(str(tmp_path / "users"))
    for user_id, owner in accounts.items():
        clients.store(user_id, signed_in_garmin(owner))


def test_every_tool_call_without_a_user_is_refused(env, tmp_path):
    _sign_in(tmp_path, alice_id="Alice")

    with TestClient(_build_app(env)) as client:
        account_tool = _call_tool(client, "get_full_name")
        # Never touches Garmin, but writes server configuration.
        offline_tool = _call_tool(client, "set_fit_download_dir", {"path": str(tmp_path)})

    assert "Not signed in" in account_tool and "Alice" not in account_tool
    assert "Not signed in" in offline_tool
    assert not (tmp_path / "fit.json").exists()


async def test_each_request_is_served_from_its_own_users_account(env, tmp_path):
    _sign_in(tmp_path, alice_id="Alice", bob_id="Bob")
    bob_done = threading.Event()

    class AliceIsSlow(FakeGarmin):
        def get_full_name(self):
            if self.owner == "Alice":
                assert bob_done.wait(5)
            return self.owner

    env.setattr(user_clients, "Garmin", AliceIsSlow)
    app = _build_app(env)

    async with app.starlette.router.lifespan_context(app.starlette):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000"
        ) as client:

            async def call(user=None):
                response = await client.post(**_request("get_full_name", user=user))
                return _result_text(response)

            alice_pending = asyncio.create_task(call("alice_id"))
            bob = await asyncio.wait_for(call("bob_id"), 5)
            assert not alice_pending.done()
            bob_done.set()
            alice = await alice_pending
            unknown = await call("carol_id")
            anonymous = await call()

    assert "Bob" in bob and "Alice" not in bob
    assert "Alice" in alice and "Bob" not in alice
    assert "No usable Garmin tokens" in unknown
    assert "Not signed in" in anonymous
    for refused in (unknown, anonymous):
        assert "Alice" not in refused and "Bob" not in refused


def test_readyz_does_not_wait_for_a_global_login(env):
    with TestClient(_build_app(env)) as client:
        ready = client.get("/readyz")

    assert ready.status_code == 200
    assert ready.json() == {"status": "ready"}


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("GARMIN_MCP_TRANSPORT", "stdio", "GARMIN_MCP_TRANSPORT=streamable-http"),
        ("GARMIN_MCP_TRANSPORT", "sse", "GARMIN_MCP_TRANSPORT=streamable-http"),
        ("GARMIN_MCP_STATELESS_HTTP", "false", "GARMIN_MCP_STATELESS_HTTP=true"),
        ("GARMIN_MCP_MULTI_USER", "maybe", "Invalid GARMIN_MCP_MULTI_USER"),
    ],
)
def test_unsafe_configuration_stops_the_server(env, capsys, name, value, message):
    env.setenv(name, value)
    env.setattr(FastMCP, "run", Mock(side_effect=AssertionError("server started")))

    with pytest.raises(SystemExit):
        garmin_mcp.main()

    assert message in capsys.readouterr().err
