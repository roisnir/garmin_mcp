"""Personal keys, the way in for assistants without provider addresses (#28)."""

import sqlite3
import time

import httpx
import pytest
from starlette.testclient import TestClient

from garmin_mcp import oauth_provider
from garmin_mcp.user_clients import UserClients
from tests.unit.test_multi_user_server import _request, _result_text, env  # noqa: F401
from tests.unit.test_oauth_sign_in import BASE, _sign_in, server  # noqa: F401
from tests.unit.test_user_clients import signed_in_garmin
from tests.unit.uvicorn_server import running

CLAUDE = "160.79.104.1"
OUTSIDE = "203.0.113.9"


def _key(tmp_path, user_id="alice_id", email="alice@example.com", name="Muse"):
    """What the "My connection" page (#30) does for a signed-in person."""
    UserClients(str(tmp_path / "users")).store(user_id, signed_in_garmin(user_id))
    return oauth_provider.from_env().create_key(user_id, email, name)


def _from(app, address):
    return TestClient(app, base_url=BASE, client=(address, 50000))


@pytest.fixture
def outside(server):  # noqa: F811
    with _from(server(), OUTSIDE) as client:
        yield client


def _call(client, credential):
    return client.post(**_request("get_full_name", token=credential))


def test_a_key_works_from_any_address_for_its_owner_only(outside, tmp_path):
    alice = _key(tmp_path)
    bob = _key(tmp_path, "bob_id", "bob@example.com")

    assert "alice_id" in _result_text(_call(outside, alice))
    assert "bob_id" in _result_text(_call(outside, bob))


def test_a_key_does_not_expire(outside, tmp_path, monkeypatch):
    key = _key(tmp_path)
    start = time.time()
    monkeypatch.setattr(time, "time", lambda: start + 10 * 365 * 24 * 3600)

    assert "alice_id" in _result_text(_call(outside, key))


def test_the_key_prefix_does_not_get_a_token_past_the_address_check(
    server, tmp_path  # noqa: F811
):
    app = server()
    with _from(app, CLAUDE) as claude:
        token = _sign_in(claude, tmp_path)["access_token"]
        prefixed = _call(claude, "gmcp." + token)
    outside = _from(app, OUTSIDE)
    headers = _request("get_full_name")["headers"]
    key = _key(tmp_path)

    assert prefixed.status_code == 401
    for authorization in (
        [f"Bearer {token}"],
        [f"Bearer  {key}"],
        [f"Basic {key}"],
        [key],
        # Which of two headers the sign-in check reads must not matter.
        [f"Bearer {key}", f"Bearer {token}"],
        [f"Bearer {token}", f"Bearer {key}"],
    ):
        response = outside.post(
            "/mcp",
            headers=[*headers.items(), *(("Authorization", a) for a in authorization)],
            json=_request("get_full_name")["json"],
        )
        assert response.status_code == 403, authorization


def test_unknown_cancelled_and_uninvited_keys_are_refused(outside, tmp_path):
    cancelled = _key(tmp_path)
    kept = _key(tmp_path, name="Instinct")
    provider = oauth_provider.from_env()
    assert provider.cancel_key("alice_id", provider.list_keys("alice_id")[0].id)

    assert _call(outside, "gmcp.unknown").status_code == 401
    assert _call(outside, cancelled).status_code == 401
    assert _call(outside, kept).status_code == 200
    (tmp_path / "invites.txt").write_text("bob@example.com\n")
    assert _call(outside, kept).status_code == 401


def test_someone_not_invited_cannot_create_a_key(server, tmp_path):  # noqa: F811
    server()

    with pytest.raises(oauth_provider.NotInvitedError):
        _key(tmp_path, "carol_id", "carol@example.com")


@pytest.mark.parametrize("path", ["/token", "/register", "/revoke"])
def test_a_key_is_no_help_outside_the_mcp_path(outside, tmp_path, path):
    key = _key(tmp_path)

    response = outside.post(
        path, headers={"Authorization": f"Bearer {key}"}, data={"token": key}
    )

    assert response.status_code == 403


def test_listing_shows_names_and_times_but_never_the_key(
    outside, tmp_path, monkeypatch
):
    monkeypatch.setattr(time, "time", lambda: 1_800_000_000.0)
    key = _key(tmp_path, name="  Muse  ")
    provider = oauth_provider.from_env()
    (new,) = provider.list_keys("alice_id")
    monkeypatch.setattr(time, "time", lambda: 1_800_000_600.0)
    _call(outside, key)
    (used,) = provider.list_keys("alice_id")

    assert (new.name, new.created_at, new.last_used_at) == ("Muse", 1_800_000_000, None)
    assert used.last_used_at == 1_800_000_600
    assert key not in repr(new) and key.startswith("gmcp.") and len(key) > 40


def test_a_person_cannot_see_or_cancel_someone_elses_key(outside, tmp_path):
    key = _key(tmp_path)
    provider = oauth_provider.from_env()
    (alices,) = provider.list_keys("alice_id")

    assert provider.list_keys("bob_id") == []
    assert not provider.cancel_key("bob_id", alices.id)
    assert _call(outside, key).status_code == 200


def test_ten_keys_per_person_at_most(server, tmp_path):  # noqa: F811
    server()
    for number in range(10):
        _key(tmp_path, name=f"key {number}")

    with pytest.raises(oauth_provider.TooManyKeysError):
        _key(tmp_path, name="one more")

    _key(tmp_path, "bob_id", "bob@example.com")  # other people are unaffected
    provider = oauth_provider.from_env()
    provider.cancel_key("alice_id", provider.list_keys("alice_id")[0].id)
    _key(tmp_path, name="room again")


@pytest.mark.parametrize("name", ["", "   ", "x" * 101])
def test_a_key_needs_a_short_name(server, tmp_path, name):  # noqa: F811
    server()

    with pytest.raises(ValueError):
        _key(tmp_path, name=name)


def test_the_database_does_not_hold_the_key(outside, tmp_path):
    key = _key(tmp_path)
    _call(outside, key)

    with sqlite3.connect(tmp_path / "oauth.db") as db:
        dump = "\n".join(db.iterdump())

    assert "Muse" in dump
    assert key.removeprefix("gmcp.") not in dump


@pytest.mark.parametrize(
    "address",
    [
        "/mcp?key={key}",
        "/mcp?access_token={encoded}",
        "/mcp/{key}",
        "/mcp/{encoded}",
        "/signin?request={key}",
        "/healthz?{key}",
        "/mcp?{upper}",
    ],
)
def test_a_key_in_an_address_is_refused_and_not_logged(
    env, tmp_path, capsys, caplog, address  # noqa: F811
):
    (tmp_path / "invites.txt").write_text("alice@example.com\n")
    key = _key(tmp_path)
    secret = key.removeprefix("gmcp.")
    address = address.format(
        key=key, encoded=key.replace("g", "%67").replace(".", "%2E"), upper=key.upper()
    )

    with running(env) as url:
        # A valid key in the header does not make up for one in the address.
        response = httpx.post(url + address, **_post(key))
        used = httpx.post(url + "/mcp", **_post(key))

    assert response.status_code == 400, response.text
    assert secret not in response.text
    assert "alice_id" in _result_text(used)
    output = capsys.readouterr()
    # The test's own client logs the address it calls; that is not the server.
    server_records = "\n".join(
        record.getMessage()
        for record in caplog.records
        if not record.name.startswith(("httpx", "httpcore"))
    )
    logged = output.out + output.err + server_records
    assert '400 Bad Request' in output.out  # the access log was captured
    assert secret.lower() not in logged.lower()


def _post(key):
    request = _request("get_full_name", token=key)
    del request["url"], request["headers"]["Host"]
    return {"headers": request["headers"], "json": request["json"]}


def test_without_multi_user_mode_nothing_changes(env):  # noqa: F811
    env.delenv("GARMIN_MCP_MULTI_USER")
    env.delenv("GARMIN_MCP_STATELESS_HTTP")
    env.setattr("garmin_mcp.init_api", lambda *_: None)
    # Would stop a multi-user server from starting.
    env.setenv("GARMIN_MCP_EXTRA_RANGES", "nonsense")

    with running(env) as url:
        health = httpx.get(f"{url}/healthz")
        in_address = httpx.get(f"{url}/healthz?gmcp.abc")
        mcp = httpx.post(f"{url}/mcp", json={})

    assert health.status_code == in_address.status_code == 200
    assert mcp.status_code not in (401, 403)
