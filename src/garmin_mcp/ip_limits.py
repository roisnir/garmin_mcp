"""Which network addresses may reach multi-user mode (#28).

Only Claude and ChatGPT use sign-in tokens over the network, so everything but
the sign-in pages and the probes is limited to their providers' addresses. The
one exception is a personal key on the MCP path: it is for assistants without
published addresses, and is accepted in the Authorization header only.
"""

import ipaddress
import json
import os
import re
import sys
import tempfile
import threading
from urllib.parse import quote, unquote

import requests
import uvicorn
from starlette.responses import JSONResponse

from garmin_mcp import oauth_provider, user_files

# https://platform.claude.com/docs/en/api/ip-addresses, checked 2027-01-01.
# The page is not machine-readable, hence a setting with these defaults.
_ANTHROPIC_RANGES = "160.79.104.0/21,153.61.208.0/20"

# ChatGPT's connector traffic, per
# https://developers.openai.com/api/docs/guides/ip-addresses, checked 2027-01-01.
_OPENAI_LIST_URL = "https://openai.com/chatgpt-connectors.json"
_OPENAI_SAVED_AS = "openai-ranges.json"
_FETCH_EVERY = 24 * 60 * 60
_RETRY_AFTER = 60 * 60
# A published range this wide is a broken list, not a provider's servers.
_WIDEST_PUBLISHED = 8

# People open these from their own browser; the probes carry no Garmin data.
# Everything else is restricted, so a new route is closed until added here.
_OPEN_PATHS = frozenset({"/authorize", oauth_provider.SIGN_IN_PATH, "/healthz", "/readyz"})
_OPEN_PREFIXES = (oauth_provider.SIGN_IN_PATH + "/", "/.well-known/")


_KEY_IN_TEXT = re.compile(
    re.escape(oauth_provider.KEY_PREFIX) + r"[A-Za-z0-9_-]*", re.IGNORECASE
)


def _redact_keys(scope) -> bool:
    """Blank any personal key in the request's address; True if there was one.

    The scope is changed in place because uvicorn's access log reads it.
    """
    path, paths = _KEY_IN_TEXT.subn("redacted", scope["path"])
    query = unquote(scope.get("query_string", b"").decode("latin-1"))
    query, queries = _KEY_IN_TEXT.subn("redacted", query)
    if not paths and not queries:
        return False
    scope["path"] = path
    scope["raw_path"] = quote(path).encode()
    scope["query_string"] = quote(query, safe="=&").encode()
    return True


def _presents_key(scope) -> bool:
    """Whether the credential the sign-in check will read is a personal key.

    With several Authorization headers it is not clear which that is, so none
    counts.
    """
    values = [
        value.decode("latin-1")
        for name, value in scope.get("headers") or ()
        if name.lower() == b"authorization"
    ]
    return (
        len(values) == 1
        and values[0].lower().startswith("bearer ")
        and values[0][7:].startswith(oauth_provider.KEY_PREFIX)
    )


def _is_open(path: str) -> bool:
    return path in _OPEN_PATHS or path.startswith(_OPEN_PREFIXES)


def _address(text: str):
    """The address, or None when ``text`` is not one."""
    try:
        address = ipaddress.ip_address(text.strip())
    except ValueError:
        return None
    # A dual-stack socket reports IPv4 callers as ::ffff:a.b.c.d.
    return getattr(address, "ipv4_mapped", None) or address


def _contains(networks, address) -> bool:
    return any(address in network for network in networks)


def _setting(name: str, default: str = "") -> list:
    """The comma-separated ranges of a setting. Raises ValueError on a bad one."""
    value = os.getenv(name, "").strip() or default
    networks = []
    for item in filter(None, (part.strip() for part in value.split(","))):
        try:
            network = ipaddress.ip_network(item)
        except ValueError:
            network = None
        if network is None or network.prefixlen == 0:
            raise ValueError(
                f"Invalid range {item!r} in {name}: give addresses or CIDR ranges "
                "such as 203.0.113.7 or 203.0.113.0/24, separated by commas"
            )
        networks.append(network)
    return networks


def _warn(message: str) -> None:
    print(f"WARNING: {message}", file=sys.stderr)


def _published_ranges(data) -> list:
    """The ranges in a list shaped as OpenAI publishes it. Raises ValueError."""
    entries = data.get("prefixes") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not entries:
        raise ValueError("no prefixes")
    networks = []
    for entry in entries:
        text = None
        if isinstance(entry, dict):
            text = entry.get("ipv4Prefix") or entry.get("ipv6Prefix")
        if not isinstance(text, str):
            raise ValueError(f"unknown entry {entry!r}")
        network = ipaddress.ip_network(text)
        if network.prefixlen < _WIDEST_PUBLISHED:
            raise ValueError(f"range {text} is too wide")
        networks.append(network)
    return networks


class OpenAIRanges:
    """OpenAI's published list, with the last good copy kept on disk.

    Without any good copy there are no ranges, so OpenAI is refused.
    """

    def __init__(self, folder: str):
        self._path = os.path.join(folder, _OPENAI_SAVED_AS)
        self.networks = self._saved()

    def _saved(self) -> list:
        try:
            with open(self._path, encoding="utf-8") as fh:
                return _published_ranges(json.load(fh))
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as exc:
            _warn(f"ignoring the saved OpenAI list {self._path}: {exc}")
            return []

    def refresh(self) -> bool:
        """Download the list. False, keeping the old one, when that fails."""
        try:
            response = requests.get(_OPENAI_LIST_URL, timeout=30)
            if response.status_code != 200:
                raise ValueError(f"HTTP {response.status_code}")
            data = response.json()
            self.networks = _published_ranges(data)
        except Exception as exc:  # noqa: BLE001 - the daily thread must live on
            kept = (
                "keeping the last good one"
                if self.networks
                else "there is none yet, so OpenAI is refused"
            )
            _warn(f"could not fetch OpenAI's address list ({exc}); {kept}.")
            return False
        self._save(data)
        return True

    def _save(self, data) -> None:
        folder = os.path.dirname(self._path)
        try:
            os.makedirs(folder, mode=0o700, exist_ok=True)
            # Written aside and renamed, so a crash cannot leave half a list.
            handle, temporary = tempfile.mkstemp(dir=folder, suffix=".tmp")
            with os.fdopen(handle, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(temporary, self._path)
        except OSError as exc:
            _warn(f"could not save OpenAI's address list: {exc}")

    def keep_fresh(self, stop: threading.Event) -> None:
        """Fetch now and then daily, until ``stop`` is set."""
        while True:
            wait = _FETCH_EVERY if self.refresh() else _RETRY_AFTER
            if stop.wait(wait):
                return


class IpLimits:
    """The allowed ranges, and whose word to take for a caller's address."""

    def __init__(self, allowed: list, trusted_proxies: list, openai: OpenAIRanges):
        self.openai = openai
        self._allowed = allowed
        self._trusted_proxies = trusted_proxies

    def caller(self, scope):
        """The caller's address, or None when it cannot be told.

        Through a trusted proxy it is the last X-Forwarded-For entry, which the
        proxy appended; anything before it is whatever the caller sent. A proxy
        that sends none gets None rather than its own address, which could be
        allowed (a local one) and would then let everybody in.
        """
        client = scope.get("client")
        peer = _address(client[0]) if client else None
        if peer is None or not _contains(self._trusted_proxies, peer):
            return peer
        forwarded = ",".join(
            value.decode("latin-1")
            for name, value in scope.get("headers") or ()
            if name.lower() == b"x-forwarded-for"
        )
        return _address(forwarded.rsplit(",", 1)[-1])

    def allows(self, address) -> bool:
        return address is not None and (
            _contains(self._allowed, address)
            or _contains(self.openai.networks, address)
        )


class IpGate:
    """ASGI wrapper that answers 403 to addresses outside the allowed ranges.

    It also refuses a personal key sent in the address of a request.
    """

    def __init__(self, app, limits: IpLimits, mcp_path: str):
        self._app = app
        self._limits = limits
        self._mcp_path = mcp_path

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self._app(scope, receive, send)
        if _redact_keys(scope):
            response = JSONResponse(
                {
                    "error": "invalid_request",
                    "detail": "Never put a personal key in an address. Cancel this "
                    "key, create a new one and send it in the Authorization header.",
                },
                status_code=400,
            )
            return await response(scope, receive, send)
        if scope["type"] != "http":
            # Nothing here speaks websocket (1008: policy violation).
            return await send({"type": "websocket.close", "code": 1008})
        # The MCP path is never open, even if configured under an open prefix.
        if scope["path"] == self._mcp_path:
            restricted = not _presents_key(scope)
        else:
            restricted = not _is_open(scope["path"])
        if restricted:
            address = self._limits.caller(scope)
            if not self._limits.allows(address):
                # The owner's go-live check reads which address was seen.
                print(f"Refused {scope['path']!r} from {address}.", file=sys.stderr)
                response = JSONResponse({"error": "forbidden"}, status_code=403)
                return await response(scope, receive, send)
        await self._app(scope, receive, send)


def from_env() -> IpLimits:
    """Read the ranges from the environment. Raises ValueError on a bad one."""
    return IpLimits(
        _setting("GARMIN_MCP_ANTHROPIC_RANGES", _ANTHROPIC_RANGES)
        + _setting("GARMIN_MCP_EXTRA_RANGES"),
        _setting("GARMIN_MCP_TRUSTED_PROXIES"),
        OpenAIRanges(user_files.data_root()),
    )


def install(fastmcp, limits: IpLimits) -> None:
    """Make ``IpGate`` the outermost middleware of fastmcp's streamable HTTP app."""
    builder = fastmcp.streamable_http_app
    mcp_path = fastmcp.settings.streamable_http_path

    def build():
        app = builder()
        app.add_middleware(IpGate, limits=limits, mcp_path=mcp_path)
        return app

    fastmcp.streamable_http_app = build

    async def serve():
        """FastMCP's own runner, without uvicorn's forwarding-header handling.

        uvicorn would replace the caller's address with X-Forwarded-For for
        local connections (or whatever FORWARDED_ALLOW_IPS says) before the
        gate sees it.
        """
        config = uvicorn.Config(
            fastmcp.streamable_http_app(),
            host=fastmcp.settings.host,
            port=fastmcp.settings.port,
            log_level=fastmcp.settings.log_level.lower(),
            proxy_headers=False,
        )
        stop = threading.Event()
        threading.Thread(
            target=limits.openai.keep_fresh,
            args=(stop,),
            name="openai-ranges",
            daemon=True,
        ).start()
        try:
            await uvicorn.Server(config).serve()
        finally:
            stop.set()

    fastmcp.run_streamable_http_async = serve
