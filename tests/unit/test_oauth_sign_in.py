"""OAuth sign-in and the invite list on the real HTTP app (#23). Offline: Garmin is faked.

The sign-in page is #24, so ``_finish_sign_in`` does what it will do: store the
user's Garmin tokens, then tell the provider who signed in.
"""

import base64
import hashlib
import os
import secrets
import stat
import time
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from mcp.server.auth.provider import TokenError
from mcp.server.fastmcp import FastMCP
from starlette.testclient import TestClient

import garmin_mcp
from garmin_mcp import oauth_provider, user_clients
from garmin_mcp.user_clients import UserClients
from tests.unit.test_multi_user_server import (
    CLAUDE,
    _request,
    _result_text,
    env,  # noqa: F401
)
from tests.unit.test_user_clients import signed_in_garmin

BASE = "http://127.0.0.1:8000"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
HOUR = 3600
YEAR = 365 * 24 * HOUR


@pytest.fixture
def server(env, tmp_path):  # noqa: F811
    """Build the multi-user app from main(); each call is a fresh server start."""
    (tmp_path / "invites.txt").write_text("alice@example.com\nbob@example.com\n")

    def build():
        built = {}
        env.setattr(
            FastMCP, "run", lambda self, **_: built.update(app=self.streamable_http_app())
        )
        garmin_mcp.main()
        return built["app"]

    return build


@pytest.fixture
def client(server):
    with TestClient(server(), base_url=BASE, client=CLAUDE) as client:
        yield client


def _register(client):
    response = client.post(
        "/register",
        json={"redirect_uris": [REDIRECT], "token_endpoint_auth_method": "none",
              "client_name": "Claude"},
    )
    assert response.status_code == 201, response.text
    return response.json()["client_id"]


def _authorize(client, client_id):
    """Start a sign-in; returns the pending request id and the PKCE verifier."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    response = client.get(
        "/authorize",
        params={
            "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
            "code_challenge": challenge.decode().rstrip("="), "code_challenge_method": "S256",
            "state": "xyz", "resource": f"{BASE}/mcp",
        },
        follow_redirects=False,
    )
    assert response.status_code == 302, response.text
    page = urlsplit(response.headers["location"])
    assert (page.netloc, page.path) == ("127.0.0.1:8000", "/signin")
    return parse_qs(page.query)["request"][0], verifier


def _finish_sign_in(tmp_path, request_id, user_id, email):
    """What the sign-in page does; returns the authorization code."""
    UserClients(str(tmp_path / "users")).store(user_id, signed_in_garmin(user_id))
    back = urlsplit(oauth_provider.from_env().complete_sign_in(request_id, user_id, email))
    query = parse_qs(back.query)
    assert f"{back.scheme}://{back.netloc}{back.path}" == REDIRECT
    assert query["state"] == ["xyz"]
    return query["code"][0]


def _token(client, client_id, **form):
    return client.post("/token", data={"client_id": client_id, **form})


def _exchange(client, client_id, code, verifier):
    return _token(
        client, client_id, grant_type="authorization_code", code=code,
        code_verifier=verifier, redirect_uri=REDIRECT,
    )


def _sign_in(client, tmp_path, user_id="alice_id", email="alice@example.com"):
    client_id = _register(client)
    request_id, verifier = _authorize(client, client_id)
    code = _finish_sign_in(tmp_path, request_id, user_id, email)
    response = _exchange(client, client_id, code, verifier)
    assert response.status_code == 200, response.text
    return {"client_id": client_id, **response.json()}


def _refresh(client, grant):
    return _token(
        client, grant["client_id"], grant_type="refresh_token",
        refresh_token=grant["refresh_token"],
    )


def _call(client, access_token=None, name="get_full_name"):
    return client.post(**_request(name, token=access_token))


def _assert_refused(response):
    assert response.status_code == 401, response.text
    assert "resource_metadata=" in response.headers["WWW-Authenticate"]
    assert "_id" not in response.text  # no account was served


def test_a_signed_in_user_reaches_their_own_account(client, tmp_path):
    alice = _sign_in(client, tmp_path, "alice_id", "alice@example.com")
    bob = _sign_in(client, tmp_path, "bob_id", "bob@example.com")

    assert "alice_id" in _result_text(_call(client, alice["access_token"]))
    assert "bob_id" in _result_text(_call(client, bob["access_token"]))
    assert alice["expires_in"] == HOUR


def test_claude_can_discover_how_to_sign_in(client):
    anonymous = _call(client)
    _assert_refused(anonymous)
    metadata_url = anonymous.headers["WWW-Authenticate"].split('resource_metadata="')[1].split('"')[0]

    resource = client.get(metadata_url).json()
    issuer = client.get("/.well-known/oauth-authorization-server").json()

    assert resource["resource"] == f"{BASE}/mcp"
    assert resource["authorization_servers"] == [f"{BASE}/"]
    assert issuer["registration_endpoint"] == f"{BASE}/register"
    assert issuer["revocation_endpoint"] == f"{BASE}/revoke"
    assert issuer["code_challenge_methods_supported"] == ["S256"]


# --- Refused: always 401, never another account -----------------------------


def test_a_missing_or_unknown_token_is_refused(client, tmp_path):
    grant = _sign_in(client, tmp_path)

    _assert_refused(_call(client))
    _assert_refused(_call(client, "not-a-token"))
    _assert_refused(_call(client, grant["refresh_token"]))


def test_an_access_token_expires_after_an_hour_and_renews(client, tmp_path, monkeypatch):
    grant = _sign_in(client, tmp_path)
    start = time.time()
    monkeypatch.setattr(time, "time", lambda: start + HOUR + 1)

    _assert_refused(_call(client, grant["access_token"]))
    renewed = _refresh(client, grant)

    assert renewed.status_code == 200, renewed.text
    assert "alice_id" in _result_text(_call(client, renewed.json()["access_token"]))


def test_a_sign_in_lasts_while_used_and_ends_after_a_year_idle(
    client, tmp_path, monkeypatch
):
    grant = _sign_in(client, tmp_path)
    start = time.time()
    monkeypatch.setattr(time, "time", lambda: start + YEAR - HOUR)
    renewed = _refresh(client, grant).json()
    grant = {**grant, **renewed}

    monkeypatch.setattr(time, "time", lambda: start + 2 * YEAR - 2 * HOUR)
    grant = {**grant, **_refresh(client, grant).json()}
    monkeypatch.setattr(time, "time", lambda: start + 3 * YEAR)

    assert _refresh(client, grant).json()["error"] == "invalid_grant"


def test_a_refresh_token_works_once_and_reuse_ends_the_sign_in(client, tmp_path):
    first = _sign_in(client, tmp_path)
    second = {**first, **_refresh(client, first).json()}

    assert second["refresh_token"] != first["refresh_token"]
    _assert_refused(_call(client, first["access_token"]))
    assert _refresh(client, first).json()["error"] == "invalid_grant"
    _assert_refused(_call(client, second["access_token"]))
    assert _refresh(client, second).json()["error"] == "invalid_grant"


async def test_two_refreshes_at_once_issue_only_one_token(client, tmp_path):
    grant = _sign_in(client, tmp_path)
    provider = oauth_provider.from_env()
    registered = await provider.get_client(grant["client_id"])
    loaded = await provider.load_refresh_token(registered, grant["refresh_token"])

    await provider.exchange_refresh_token(registered, loaded, [])

    with pytest.raises(TokenError, match="invalid_grant"):
        await provider.exchange_refresh_token(registered, loaded, [])


@pytest.mark.parametrize("revoked", ["access_token", "refresh_token"])
def test_disconnecting_revokes_every_token_of_that_sign_in(client, tmp_path, revoked):
    grant = _sign_in(client, tmp_path)
    other = _sign_in(client, tmp_path, "bob_id", "bob@example.com")

    response = client.post("/revoke", data={
        "client_id": grant["client_id"], "token": grant[revoked],
    })

    assert response.status_code == 200, response.text
    _assert_refused(_call(client, grant["access_token"]))
    assert _refresh(client, grant).json()["error"] == "invalid_grant"
    assert "bob_id" in _result_text(_call(client, other["access_token"]))


def test_a_client_with_a_secret_must_send_it_to_revoke(client, tmp_path):
    registered = client.post("/register", json={"redirect_uris": [REDIRECT]}).json()
    client_id, secret = registered["client_id"], registered["client_secret"]
    request_id, verifier = _authorize(client, client_id)
    code = _finish_sign_in(tmp_path, request_id, "alice_id", "alice@example.com")
    access = _token(
        client, client_id, grant_type="authorization_code", code=code,
        code_verifier=verifier, redirect_uri=REDIRECT, client_secret=secret,
    ).json()["access_token"]
    form = {"client_id": client_id, "token": access}

    assert client.post("/revoke", data=form).status_code == 401
    assert client.post("/revoke", data={**form, "client_secret": "x"}).status_code == 401
    assert "alice_id" in _result_text(_call(client, access))
    assert client.post("/revoke", data={**form, "client_secret": secret}).status_code == 200
    _assert_refused(_call(client, access))


def test_another_client_cannot_use_a_code_or_refresh_token(client, tmp_path):
    client_id, stranger = _register(client), _register(client)
    request_id, verifier = _authorize(client, client_id)
    code = _finish_sign_in(tmp_path, request_id, "alice_id", "alice@example.com")

    assert _exchange(client, stranger, code, verifier).json()["error"] == "invalid_grant"
    grant = {"client_id": client_id, **_exchange(client, client_id, code, verifier).json()}
    stolen = {**grant, "client_id": stranger}
    assert _refresh(client, stolen).json()["error"] == "invalid_grant"
    assert "alice_id" in _result_text(_call(client, grant["access_token"]))


def test_a_code_works_once_and_not_after_five_minutes(client, tmp_path, monkeypatch):
    client_id = _register(client)
    request_id, verifier = _authorize(client, client_id)
    code = _finish_sign_in(tmp_path, request_id, "alice_id", "alice@example.com")
    assert _exchange(client, client_id, code, verifier).status_code == 200
    assert _exchange(client, client_id, code, verifier).json()["error"] == "invalid_grant"

    request_id, verifier = _authorize(client, client_id)
    code = _finish_sign_in(tmp_path, request_id, "alice_id", "alice@example.com")
    start = time.time()
    monkeypatch.setattr(time, "time", lambda: start + 5 * 60 + 2)
    assert _exchange(client, client_id, code, verifier).json()["error"] == "invalid_grant"


def test_a_sign_in_request_works_once_and_expires(client, tmp_path, monkeypatch):
    client_id = _register(client)
    request_id, _ = _authorize(client, client_id)
    _finish_sign_in(tmp_path, request_id, "alice_id", "alice@example.com")
    with pytest.raises(oauth_provider.SignInExpiredError):
        _finish_sign_in(tmp_path, request_id, "alice_id", "alice@example.com")

    request_id, _ = _authorize(client, client_id)
    start = time.time()
    monkeypatch.setattr(time, "time", lambda: start + HOUR)
    with pytest.raises(oauth_provider.SignInExpiredError):
        _finish_sign_in(tmp_path, request_id, "alice_id", "alice@example.com")


# --- Approved apps ----------------------------------------------------------


def _register_redirects(client, *uris):
    return client.post(
        "/register",
        json={"redirect_uris": list(uris), "token_endpoint_auth_method": "none"},
    )


@pytest.mark.parametrize(
    "uri", [REDIRECT, "https://claude.com/api/mcp/auth_callback"]
)
def test_claude_can_register_without_any_setting(client, uri):
    assert _register_redirects(client, uri).status_code == 201


@pytest.mark.parametrize(
    "uri",
    [
        "https://evil.example.com/cb",
        "https://claude.ai.evil.example.com/api/mcp/auth_callback",
        "https://evil.example.com/https://claude.ai/api/mcp/auth_callback",
        "https://claude.ai@evil.example.com/api/mcp/auth_callback",
        "https://evil@claude.ai/api/mcp/auth_callback",
        "https://claude.ai./api/mcp/auth_callback",
        "https://claude.ai:8443/api/mcp/auth_callback",
        "http://claude.ai/api/mcp/auth_callback",
        "https://claude.ai/api/mcp/auth_callback/",
        "https://claude.ai/api/mcp/auth_callback/more",
        "https://claude.ai/api/mcp/auth_callbac",
        "https://claude.ai/api/mcp/auth_callback?next=https://evil.example.com",
        "https://claude.ai/api/mcp/auth_callback#x",
        "http://localhost/callback",
        "http://localhost:3118/callback",
        "http://127.0.0.1:3118/callback",
    ],
)
def test_an_app_that_is_not_approved_cannot_register(client, uri):
    response = _register_redirects(client, uri)

    assert response.status_code == 400, response.text
    assert response.json()["error"] == "invalid_redirect_uri"


def test_one_unapproved_address_refuses_the_whole_registration(client, tmp_path):
    response = _register_redirects(client, REDIRECT, "https://evil.example.com/cb")

    assert response.status_code == 400, response.text
    assert response.json()["error"] == "invalid_redirect_uri"
    assert "client_id" not in response.json()


OTHER_APP = "https://app.example.com/oauth/callback"
SETTING = "GARMIN_MCP_ALLOWED_REDIRECT_URIS"


@pytest.mark.parametrize(
    "extra_params",
    [{}, {"code_challenge": None}, {"scope": "nope"}, {"redirect_uri": None}],
    ids=["valid", "no-challenge", "bad-scope", "implied-redirect"],
)
def test_removing_an_address_stops_a_registered_client_at_authorize(
    server, env, extra_params  # noqa: F811
):
    env.setenv(SETTING, OTHER_APP)
    with TestClient(server(), base_url=BASE, client=CLAUDE) as client:
        client_id = _register_redirects(client, OTHER_APP).json()["client_id"]
    env.delenv(SETTING)
    params = {
        "response_type": "code", "client_id": client_id, "redirect_uri": OTHER_APP,
        "code_challenge": "c" * 43, "code_challenge_method": "S256", **extra_params,
    }

    with TestClient(server(), base_url=BASE, client=CLAUDE) as client:
        response = client.get(
            "/authorize",
            params={k: v for k, v in params.items() if v is not None},
            follow_redirects=False,
        )

    assert response.status_code == 400, response.headers.get("location")
    assert "location" not in response.headers  # never sent to the removed address
    assert response.json()["error"] == "invalid_request"


def test_removing_an_address_stops_a_sign_in_already_started(
    server, env, tmp_path  # noqa: F811
):
    env.setenv(SETTING, OTHER_APP)
    with TestClient(server(), base_url=BASE, client=CLAUDE) as client:
        client_id = _register_redirects(client, OTHER_APP).json()["client_id"]
        response = client.get(
            "/authorize",
            params={"response_type": "code", "client_id": client_id,
                    "redirect_uri": OTHER_APP, "code_challenge": "c" * 43},
            follow_redirects=False,
        )
    page = urlsplit(response.headers["location"])
    request_id = parse_qs(page.query)["request"][0]
    env.delenv(SETTING)

    with pytest.raises(oauth_provider.RedirectNotApprovedError):
        oauth_provider.from_env().complete_sign_in(
            request_id, "alice_id", "alice@example.com"
        )


@pytest.mark.parametrize(
    "uri",
    [OTHER_APP, "http://localhost:3118/callback", "http://[::1]:3118/callback",
     "cursor://anysphere.cursor-mcp/oauth/callback"],
)
def test_an_address_the_owner_added_can_sign_in(server, env, uri):  # noqa: F811
    env.setenv(SETTING, f" https://one.example.com/cb, {uri},")

    with TestClient(server(), base_url=BASE, client=CLAUDE) as client:
        assert _register_redirects(client, uri, REDIRECT).status_code == 201
        client_id = _register_redirects(client, uri).json()["client_id"]
        response = client.get(
            "/authorize",
            params={"response_type": "code", "client_id": client_id,
                    "redirect_uri": uri, "code_challenge": "c" * 43},
            follow_redirects=False,
        )
        other_port = _register_redirects(client, "http://localhost:9999/callback")

    assert urlsplit(response.headers["location"]).path == "/signin"
    assert other_port.status_code == 400


# --- Invite list ------------------------------------------------------------


def test_someone_not_invited_cannot_finish_signing_in(client, tmp_path):
    request_id, _ = _authorize(client, _register(client))
    provider = oauth_provider.from_env()

    assert not provider.invites.is_invited("mallory@example.com")
    with pytest.raises(oauth_provider.NotInvitedError):
        provider.complete_sign_in(request_id, "mallory_id", "mallory@example.com")


def test_removing_an_invite_blocks_the_next_request(client, tmp_path):
    client_id = _register(client)
    request_id, verifier = _authorize(client, client_id)
    code = _finish_sign_in(tmp_path, request_id, "bob_id", "bob@example.com")
    alice = _sign_in(client, tmp_path)
    bob = _sign_in(client, tmp_path, "bob_id", "bob@example.com")

    (tmp_path / "invites.txt").write_text("alice@example.com\n# bob@example.com\n")

    _assert_refused(_call(client, bob["access_token"]))
    assert _refresh(client, bob).json()["error"] == "invalid_grant"
    assert _exchange(client, client_id, code, verifier).json()["error"] == "invalid_grant"
    assert "alice_id" in _result_text(_call(client, alice["access_token"]))


@pytest.mark.parametrize("content", [None, "", "# nobody yet\n\n"])
def test_without_a_list_nobody_is_invited(tmp_path, content):
    path = tmp_path / "list.txt"
    if content is not None:
        path.write_text(content)

    invites = oauth_provider.InviteList(str(path))

    assert not invites.is_invited("alice@example.com")
    assert not invites.is_invited("")


def test_invited_emails_ignore_case_spaces_and_comments(tmp_path):
    path = tmp_path / "list.txt"
    path.write_text("\ufeff  Alice@Example.com  # my sister\r\n", encoding="utf-8")

    assert oauth_provider.InviteList(str(path)).is_invited(" alice@example.COM ")


# --- Storage and logs -------------------------------------------------------


def test_sign_ins_survive_a_restart(server, tmp_path):
    with TestClient(server(), base_url=BASE, client=CLAUDE) as client:
        grant = _sign_in(client, tmp_path)
    with TestClient(server(), base_url=BASE, client=CLAUDE) as client:
        assert "alice_id" in _result_text(_call(client, grant["access_token"]))
        assert _refresh(client, grant).status_code == 200


def test_no_code_or_token_is_stored_in_the_clear_or_logged(
    client, tmp_path, caplog, capsys
):
    caplog.set_level("DEBUG")
    client_id = _register(client)
    request_id, verifier = _authorize(client, client_id)
    code = _finish_sign_in(tmp_path, request_id, "alice_id", "alice@example.com")
    stored_before = (tmp_path / "oauth.db").read_bytes()
    grant = {"client_id": client_id, **_exchange(client, client_id, code, verifier).json()}
    renewed = _refresh(client, grant).json()
    _call(client, renewed["access_token"])
    _call(client, grant["access_token"])
    _refresh(client, grant)

    secrets_used = [
        code, grant["access_token"], grant["refresh_token"],
        renewed["access_token"], renewed["refresh_token"],
    ]
    stored = stored_before + (tmp_path / "oauth.db").read_bytes()
    output = capsys.readouterr()
    # The test client logs its own requests; only the server's records count.
    logged = output.out + output.err + "".join(
        r.getMessage() for r in caplog.records if r.name != "httpx"
    )
    for secret in secrets_used:
        assert secret.encode() not in stored
        assert secret not in logged
    assert request_id.encode() not in stored
    assert stat.S_IMODE(os.stat(tmp_path / "oauth.db").st_mode) == 0o600


# --- Configuration ------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("GARMIN_MCP_PUBLIC_URL", "", "GARMIN_MCP_PUBLIC_URL"),
        ("GARMIN_MCP_PUBLIC_URL", "http://garmin.example.com", "GARMIN_MCP_PUBLIC_URL"),
        ("GARMIN_MCP_PUBLIC_URL", "https://garmin.example.com/?a=1", "GARMIN_MCP_PUBLIC_URL"),
        ("GARMIN_MCP_HTTP_TOKEN", "shared", "GARMIN_MCP_HTTP_TOKEN"),
        ("GARMIN_MCP_PATH", "/token", "GARMIN_MCP_PATH"),
        ("GARMIN_MCP_PATH", "/signin", "GARMIN_MCP_PATH"),
        *(
            (SETTING_NAME, value, SETTING_NAME)
            for SETTING_NAME in ["GARMIN_MCP_ALLOWED_REDIRECT_URIS"]
            for value in [
                "app.example.com/cb",
                "localhost:3118/callback",
                "/oauth/callback",
                "https://",
                "http://app.example.com/cb",
                "http://localhost.evil.example.com/cb",
                "https://*.example.com/cb",
                "https://user@app.example.com/cb",
                "https://app.example.com/cb#x",
                "https://app.example.com/cb https://two.example.com/cb",
                "https://app.example.com:99999/cb",
                "https://[oops/cb",
                "https://app.example.com/cb,nonsense",
            ]
        ),
    ],
)
def test_unsafe_configuration_stops_the_server(env, capsys, name, value, message):  # noqa: F811
    env.setenv(name, value)
    env.setattr(FastMCP, "run", Mock(side_effect=AssertionError("server started")))

    with pytest.raises(SystemExit):
        garmin_mcp.main()

    assert message in capsys.readouterr().err
