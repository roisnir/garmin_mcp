"""GARMIN_MCP_MULTI_USER on the real HTTP app (#22). Offline: Garmin is faked.

Tokens come straight from the provider; test_oauth_sign_in.py covers getting one.
"""

import asyncio
import json
import threading
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import requests
from mcp.server.auth.provider import AuthorizationParams
from mcp.server.fastmcp import FastMCP
from mcp.shared.auth import OAuthClientInformationFull
from sse_starlette.sse import AppStatus
from starlette.testclient import TestClient

import garmin_mcp
from garmin_mcp import oauth_provider, user_clients
from garmin_mcp.user_clients import UserClients
from tests.unit.test_user_clients import FakeGarmin, signed_in_garmin

# Multi-user mode only listens to provider addresses (#28); this is Anthropic's.
CLAUDE = ("160.79.104.1", 50000)


@pytest.fixture
def env(monkeypatch, tmp_path):
    # sse-starlette keeps a process-wide event bound to the first loop it saw.
    monkeypatch.setattr(AppStatus, "should_exit_event", None, raising=False)
    for name in (
        "GARMIN_MCP_HOST", "GARMIN_MCP_PORT", "GARMIN_MCP_PATH", "GARMIN_MCP_HTTP_TOKEN",
        "GARMIN_TOOL_PROFILE", "GARMIN_ENABLED_TOOLS", "GARMIN_DISABLED_TOOLS",
        "GARMIN_MCP_ALLOWED_REDIRECT_URIS", "GARMIN_MCP_ANTHROPIC_RANGES",
        "GARMIN_MCP_EXTRA_RANGES", "GARMIN_MCP_TRUSTED_PROXIES",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GARMIN_MCP_MULTI_USER", "true")
    monkeypatch.setenv("GARMIN_MCP_STATELESS_HTTP", "true")
    monkeypatch.setenv("GARMIN_MCP_TRANSPORT", "streamable-http")
    monkeypatch.setenv("GARMIN_MCP_USER_TOKENS_DIR", str(tmp_path / "users"))
    monkeypatch.setenv("GARMIN_MCP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GARMIN_MCP_PUBLIC_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("GARMIN_MCP_OAUTH_DB", str(tmp_path / "oauth.db"))
    monkeypatch.setenv("GARMIN_MCP_INVITE_FILE", str(tmp_path / "invites.txt"))
    monkeypatch.setattr(user_clients, "Garmin", FakeGarmin)
    # A served app fetches OpenAI's address list; tests are offline.
    monkeypatch.setattr(requests, "get", Mock(side_effect=requests.ConnectionError))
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
    return built["app"]


async def _access_token(tmp_path, user_id):
    """Sign ``user_id`` in the way the sign-in page will."""
    email = f"{user_id}@example.com"
    with open(tmp_path / "invites.txt", "a") as invites:
        invites.write(email + "\n")
    provider = oauth_provider.from_env()
    client = OAuthClientInformationFull(
        client_id="claude", redirect_uris=["https://claude.ai/api/mcp/auth_callback"]
    )
    page = await provider.authorize(client, AuthorizationParams(
        state=None, scopes=None, code_challenge="c",
        redirect_uri="https://claude.ai/api/mcp/auth_callback", redirect_uri_provided_explicitly=True,
    ))
    request_id = parse_qs(urlsplit(page).query)["request"][0]
    back = provider.complete_sign_in(request_id, user_id, email)
    code = parse_qs(urlsplit(back).query)["code"][0]
    loaded = await provider.load_authorization_code(client, code)
    return (await provider.exchange_authorization_code(client, loaded)).access_token


def _request(name, arguments=None, token=None):
    headers = {"Accept": "application/json, text/event-stream", "Host": "127.0.0.1:8000"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": arguments or {}},
    }
    return {"url": "/mcp", "headers": headers, "json": body}


def _result_text(response):
    data = next(line for line in response.text.splitlines() if line.startswith("data:"))
    return json.loads(data[len("data:"):])["result"]["content"][0]["text"]


def _sign_in(tmp_path, **accounts):
    clients = UserClients(str(tmp_path / "users"))
    for user_id, owner in accounts.items():
        clients.store(user_id, signed_in_garmin(owner))


def test_every_tool_call_without_a_user_is_refused(env, tmp_path):
    _sign_in(tmp_path, alice_id="Alice")

    with TestClient(_build_app(env), client=CLAUDE) as client:
        account_tool = client.post(**_request("get_full_name"))
        # Would write a file, so it must not get as far as choosing a folder.
        file_tool = client.post(
            **_request("download_activity_file", {"activity_id": 1})
        )

    assert account_tool.status_code == 401 and "Alice" not in account_tool.text
    assert file_tool.status_code == 401
    assert not (tmp_path / "data").exists()


class FilesGarmin(FakeGarmin):
    """Each account's activity file says whose it is."""

    def download_activity(self, activity_id, dl_fmt=None):
        return f"<gpx>{self.owner}</gpx>".encode()


async def test_each_user_has_their_own_files(env, tmp_path):
    _sign_in(tmp_path, alice_id="Alice", bob_id="Bob")
    env.setattr(user_clients, "Garmin", FilesGarmin)
    app = _build_app(env)
    alice = await _access_token(tmp_path, "alice_id")
    bob = await _access_token(tmp_path, "bob_id")
    download = ("download_activity_file", {"activity_id": 5, "format": "gpx"})
    stolen = ("upload_course", {"saved_file": "activity-5.gpx"})

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=CLAUDE), base_url="http://127.0.0.1:8000"
        ) as client:
            async def call(tool, token):
                return _result_text(await client.post(**_request(*tool, token=token)))

            bobs = await call(download, bob)
            before = await call(stolen, alice)
            await call(download, alice)

    assert json.loads(bobs)["file_name"] == "activity-5.gpx"
    assert "You have no file named activity-5.gpx" in before
    files = tmp_path / "data" / "files"
    assert (files / "bob_id" / "activity-5.gpx").read_bytes() == b"<gpx>Bob</gpx>"
    assert (files / "alice_id" / "activity-5.gpx").read_bytes() == b"<gpx>Alice</gpx>"
    assert not (files / "local").exists()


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
    alice_token = await _access_token(tmp_path, "alice_id")
    bob_token = await _access_token(tmp_path, "bob_id")
    carol_token = await _access_token(tmp_path, "carol_id")  # no Garmin tokens stored

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=CLAUDE), base_url="http://127.0.0.1:8000"
        ) as client:

            async def call(token):
                response = await client.post(**_request("get_full_name", token=token))
                return _result_text(response)

            alice_pending = asyncio.create_task(call(alice_token))
            bob = await asyncio.wait_for(call(bob_token), 5)
            assert not alice_pending.done()
            bob_done.set()
            alice = await alice_pending
            unknown = await call(carol_token)

    assert "Bob" in bob and "Alice" not in bob
    assert "Alice" in alice and "Bob" not in alice
    assert "No usable Garmin tokens" in unknown
    assert "Alice" not in unknown and "Bob" not in unknown


def test_readyz_does_not_wait_for_a_global_login(env):
    with TestClient(_build_app(env), client=CLAUDE) as client:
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
