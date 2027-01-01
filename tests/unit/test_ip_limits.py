"""Who may reach multi-user mode over the network (#28). Offline: Garmin is faked."""

import httpx
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tests.unit.test_multi_user_server import _request, _result_text, env  # noqa: F401
from tests.unit.uvicorn_server import running
from tests.unit.test_oauth_sign_in import BASE, _sign_in, server  # noqa: F401

CLAUDE = "160.79.104.1"
OUTSIDE = "203.0.113.9"


@pytest.fixture
def app(server):  # noqa: F811
    return server()


def _from(app, address):
    """A client connecting from ``address``."""
    return TestClient(app, base_url=BASE, client=(address, 50000))


def test_a_sign_in_token_only_works_from_a_provider_address(app, tmp_path):
    with _from(app, CLAUDE) as claude:
        token = _sign_in(claude, tmp_path)["access_token"]
        allowed = claude.post(**_request("get_full_name", token=token))
        refused = _from(app, OUTSIDE).post(**_request("get_full_name", token=token))

    assert "alice_id" in _result_text(allowed)
    assert refused.status_code == 403, refused.text
    assert "alice_id" not in refused.text


@pytest.mark.parametrize("path", ["/mcp", "/mcp/", "/token", "/register", "/revoke", "/new"])
def test_outside_addresses_are_refused(app, path):
    with _from(app, OUTSIDE) as outside:
        assert outside.post(path, follow_redirects=False).status_code == 403


@pytest.mark.parametrize("address", [CLAUDE, "153.61.223.255", f"::ffff:{CLAUDE}"])
def test_anthropic_addresses_are_allowed(app, address):
    with _from(app, address) as claude:
        assert claude.post(**_request("get_full_name")).status_code == 401
        assert claude.post("/register", json={}).status_code == 400


@pytest.mark.parametrize(
    "path",
    [
        "/authorize",
        "/signin",
        "/signin/code",
        "/.well-known/oauth-authorization-server",
        "/.well-known/oauth-protected-resource/mcp",
        "/healthz",
        "/readyz",
    ],
)
def test_sign_in_pages_and_probes_are_open_to_anyone(app, path):
    with _from(app, OUTSIDE) as outside:
        assert outside.get(path).status_code != 403


PROXY = "172.18.0.1"


def _register_via(app, peer, *forwarded):
    """Status of a /register from ``peer`` with these X-Forwarded-For headers.

    400 means it got through: the body is not a valid registration.
    """
    headers = [("X-Forwarded-For", value) for value in forwarded]
    # /register needs no lifespan, so one app can serve many clients.
    return _from(app, peer).post("/register", json={}, headers=headers).status_code


@pytest.fixture
def proxied(server, env):  # noqa: F811
    env.setenv("GARMIN_MCP_TRUSTED_PROXIES", PROXY)
    return server()


def test_a_forwarding_header_from_anyone_else_is_ignored(proxied):
    assert _register_via(proxied, OUTSIDE, CLAUDE) == 403
    assert _register_via(proxied, CLAUDE, OUTSIDE) == 400


def test_no_proxy_is_trusted_unless_configured(app):
    assert _register_via(app, "127.0.0.1", CLAUDE) == 403


def test_through_the_proxy_the_address_it_added_counts(proxied):
    assert _register_via(proxied, PROXY, CLAUDE) == 400
    assert _register_via(proxied, PROXY, f"{OUTSIDE}, {CLAUDE}") == 400
    assert _register_via(proxied, PROXY, f"{CLAUDE}, {OUTSIDE}") == 403
    assert _register_via(proxied, PROXY, CLAUDE, OUTSIDE) == 403
    assert _register_via(proxied, PROXY, OUTSIDE, CLAUDE) == 400


@pytest.mark.parametrize("forwarded", [(), ("",), ("unknown",), (f"{CLAUDE}, junk",)])
def test_a_proxy_that_names_no_caller_is_refused(server, env, forwarded):  # noqa: F811
    env.setenv("GARMIN_MCP_TRUSTED_PROXIES", PROXY)
    # Even if the proxy's own address was added as allowed.
    env.setenv("GARMIN_MCP_EXTRA_RANGES", PROXY)

    assert _register_via(server(), PROXY, *forwarded) == 403


def test_the_owner_can_add_ranges(server, env):  # noqa: F811
    env.setenv("GARMIN_MCP_EXTRA_RANGES", " 203.0.113.0/24, 2001:db8::/32,")
    app = server()

    assert _register_via(app, OUTSIDE) == 400
    assert _register_via(app, "2001:db8::7") == 400
    assert _register_via(app, "198.51.100.1") == 403


def test_the_anthropic_ranges_can_be_replaced(server, env):  # noqa: F811
    env.setenv("GARMIN_MCP_ANTHROPIC_RANGES", "198.51.100.0/24")
    app = server()

    assert _register_via(app, "198.51.100.1") == 400
    assert _register_via(app, CLAUDE) == 403


@pytest.mark.parametrize(
    "setting",
    ["GARMIN_MCP_EXTRA_RANGES", "GARMIN_MCP_TRUSTED_PROXIES", "GARMIN_MCP_ANTHROPIC_RANGES"],
)
@pytest.mark.parametrize("value", ["nonsense", "10.0.0.1/8", "0.0.0.0/0", "::/0", "1.2.3.4/33"])
def test_an_invalid_range_stops_the_server(server, env, capsys, setting, value):  # noqa: F811
    env.setenv(setting, f"192.0.2.1,{value}")

    with pytest.raises(SystemExit):
        server()

    assert setting in capsys.readouterr().err


@pytest.mark.parametrize("forwarded_allow_ips", [None, "*"])
def test_the_web_server_does_not_believe_forwarding_headers_itself(
    env, forwarded_allow_ips  # noqa: F811
):
    # uvicorn trusts them from 127.0.0.1 unless told not to, as nginx connects.
    if forwarded_allow_ips:
        env.setenv("FORWARDED_ALLOW_IPS", forwarded_allow_ips)

    with running(env) as url:
        response = httpx.post(
            f"{url}/register", json={}, headers={"X-Forwarded-For": CLAUDE}
        )

    assert response.status_code == 403, response.text


@pytest.mark.parametrize("path", ["/.well-known/mcp", "/signin/mcp"])
def test_the_mcp_path_stays_restricted_wherever_it_is(server, env, path):  # noqa: F811
    env.setenv("GARMIN_MCP_PATH", path)

    assert _from(server(), OUTSIDE).post(path).status_code == 403


@pytest.mark.parametrize("path", ["/mcp", "/signin"])
def test_websockets_are_closed(app, path):
    with pytest.raises(WebSocketDisconnect) as closed:
        with _from(app, CLAUDE).websocket_connect(path):
            pass

    assert closed.value.code == 1008
