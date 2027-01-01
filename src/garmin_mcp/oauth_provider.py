"""OAuth sign-in for multi-user mode: invite list and token storage (#23).

The MCP SDK serves discovery, client registration, PKCE and the 401; this is
the provider behind it. The sign-in page (#24) finishes a request started here
with ``complete_sign_in``. Importable without starting the server, so other
services can reuse it.
"""

import contextlib
import hashlib
import json
import os
import secrets
import sqlite3
import time
from dataclasses import dataclass
from collections.abc import Callable, Iterable
from urllib.parse import parse_qs, urlsplit

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.shared.auth import (
    InvalidRedirectUriError,
    OAuthClientInformationFull,
    OAuthToken,
)
from pydantic import AnyUrl, PrivateAttr
from starlette.responses import PlainTextResponse

from garmin_mcp import token_utils

SIGN_IN_PATH = "/signin"
# Endpoints multi-user mode serves next to the MCP one.
RESERVED_PATHS = (SIGN_IN_PATH, "/authorize", "/token", "/register", "/revoke")

_SIGN_IN_TTL = 30 * 60
_CODE_TTL = 5 * 60
_ACCESS_TTL = 60 * 60
# Each refresh issues a new refresh token, so this is the idle limit.
_REFRESH_TTL = 365 * 24 * 60 * 60

# Claude's callback addresses; any other app has to be added by the owner.
_CLAUDE_REDIRECT_URIS = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
)

_LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")

# Marks a personal key (#28). The dot cannot occur in the tokens issued here.
KEY_PREFIX = "gmcp."
# The client_id of a key's requests; registered clients get random UUIDs.
_KEY_CLIENT_ID = "personal-key"
MAX_KEYS = 10
MAX_KEY_NAME = 100

_DEFAULT_DB = "~/.garmin-mcp/oauth.db"
_DEFAULT_INVITES = "~/.garmin-mcp/invites.txt"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (client_id TEXT PRIMARY KEY, info TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sign_ins (
    id_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, params TEXT NOT NULL,
    expires_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS codes (
    code_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, params TEXT NOT NULL,
    user_id TEXT NOT NULL, email TEXT NOT NULL, expires_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS tokens (
    token_hash TEXT PRIMARY KEY, kind TEXT NOT NULL, grant_id TEXT NOT NULL,
    client_id TEXT NOT NULL, user_id TEXT NOT NULL, email TEXT NOT NULL,
    resource TEXT, scopes TEXT NOT NULL, expires_at INTEGER NOT NULL,
    used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS personal_keys (
    key_hash TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE, user_id TEXT NOT NULL,
    email TEXT NOT NULL, name TEXT NOT NULL, created_at INTEGER NOT NULL,
    last_used_at INTEGER);
"""


class NotInvitedError(RuntimeError):
    """This email is not on the invite list."""


class SignInExpiredError(RuntimeError):
    """The sign-in request is unknown, already used or too old."""


class RedirectNotApprovedError(RuntimeError):
    """The app's redirect address is no longer approved."""


class TooManyKeysError(RuntimeError):
    """This person already has ``MAX_KEYS`` personal keys."""


@dataclass(frozen=True)
class PersonalKey:
    """What can be shown about a key after it was created. Times are Unix seconds."""

    id: str
    name: str
    created_at: int
    last_used_at: int | None


class InviteList:
    """One email per line; ``#`` starts a comment. Read on every check.

    A missing or unreadable file invites nobody.
    """

    def __init__(self, path: str):
        self.path = token_utils.resolve_token_path(path)

    def is_invited(self, email: str) -> bool:
        try:
            with open(self.path, encoding="utf-8-sig") as fh:
                lines = fh.readlines()
        except (OSError, UnicodeError):
            return False
        invited = {line.split("#", 1)[0].strip().casefold() for line in lines}
        return email.strip().casefold() in invited - {""}


def _is_exact_address(uri: str) -> bool:
    try:
        AnyUrl(uri)  # rejects a bad port or host
        parts = urlsplit(uri)
    except ValueError:
        return False
    return bool(
        "://" in uri
        and parts.hostname
        and "@" not in parts.netloc
        and not any(c.isspace() or c in "#*" for c in uri)
        and (parts.scheme != "http" or parts.hostname in _LOOPBACK_HOSTS)
    )


def _approved_redirects(value: str) -> list[str]:
    """The addresses in the comma-separated setting. Raises ValueError on a bad one."""
    uris = [item.strip() for item in value.split(",") if item.strip()]
    for uri in uris:
        if not _is_exact_address(uri):
            raise ValueError(
                f"Invalid address {uri!r} in GARMIN_MCP_ALLOWED_REDIRECT_URIS: give "
                "exact addresses, separated by commas, without wildcards, user names "
                "or '#'; http:// is only for localhost"
            )
    return uris


class _Client(OAuthClientInformationFull):
    """A registered client that can only be sent to an approved address.

    The SDK redirects errors to any address this accepts, so an unapproved one
    has to be refused here rather than in ``authorize``.
    """

    _is_approved: Callable[[AnyUrl], bool] = PrivateAttr()

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        uri = super().validate_redirect_uri(redirect_uri)
        if not self._is_approved(uri):
            raise InvalidRedirectUriError(f"Redirect URI '{uri}' is not approved")
        return uri


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


class GarminOAuthProvider:
    """The SDK's ``OAuthAuthorizationServerProvider``, stored in one SQLite file.

    Sign-in ids, codes and tokens are stored hashed. Registered client secrets
    are not: the SDK compares them as plain text.
    """

    def __init__(
        self,
        db_path: str,
        invites: InviteList,
        public_url: str,
        extra_redirect_uris: Iterable[str] = (),
    ):
        self.invites = invites
        # Parsed, so that only the whole address matches.
        self._approved = frozenset(
            str(AnyUrl(uri))
            for uri in (*_CLAUDE_REDIRECT_URIS, *extra_redirect_uris)
        )
        self.public_url = public_url.rstrip("/")
        self._db_path = token_utils.resolve_token_path(db_path)
        parent = os.path.dirname(self._db_path)
        if parent:
            os.makedirs(parent, mode=0o700, exist_ok=True)
        os.close(os.open(self._db_path, os.O_RDWR | os.O_CREAT, 0o600))
        os.chmod(self._db_path, 0o600)
        with self._db() as db:
            db.executescript(_SCHEMA)

    @contextlib.contextmanager
    def _db(self):
        """A connection of its own per operation, committed on success."""
        with contextlib.closing(sqlite3.connect(self._db_path)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db

    # --- Clients --------------------------------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self._db() as db:
            row = db.execute(
                "SELECT info FROM clients WHERE client_id = ?", (client_id,)
            ).fetchone()
        if not row:
            return None
        client = _Client.model_validate_json(row["info"])
        client._is_approved = self.is_approved_redirect
        return client

    def is_approved_redirect(self, uri: AnyUrl) -> bool:
        return str(uri) in self._approved

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = client_info.redirect_uris
        if not uris or not all(map(self.is_approved_redirect, uris)):
            raise RegistrationError(
                "invalid_redirect_uri",
                "This server only accepts approved apps: a redirect address is not approved.",
            )
        with self._db() as db:
            db.execute(
                "INSERT INTO clients VALUES (?, ?)",
                (client_info.client_id, client_info.model_dump_json()),
            )

    # --- Sign-in --------------------------------------------------------------

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        request_id = secrets.token_urlsafe(32)
        now = int(time.time())
        with self._db() as db:
            db.execute("DELETE FROM sign_ins WHERE expires_at < ?", (now,))
            db.execute(
                "INSERT INTO sign_ins VALUES (?, ?, ?, ?)",
                (_hash(request_id), client.client_id, params.model_dump_json(),
                 now + _SIGN_IN_TTL),
            )
        return construct_redirect_uri(self.public_url + SIGN_IN_PATH, request=request_id)

    def complete_sign_in(self, request_id: str, user_id: str, email: str) -> str:
        """Finish a sign-in once Garmin accepted ``email`` as account ``user_id``.

        Returns the URL to send the browser back to. Store the user's Garmin
        tokens first. Check ``invites.is_invited`` before sending a password to
        Garmin; it is checked again here.
        """
        if not self.invites.is_invited(email):
            raise NotInvitedError("This email has not been invited.")
        now = int(time.time())
        code = secrets.token_urlsafe(32)
        with self._db() as db:
            key = (_hash(request_id), now)
            row = db.execute(
                "SELECT * FROM sign_ins WHERE id_hash = ? AND expires_at >= ?", key
            ).fetchone()
            deleted = db.execute(
                "DELETE FROM sign_ins WHERE id_hash = ? AND expires_at >= ?", key
            ).rowcount
            if not row or not deleted:
                raise SignInExpiredError("This sign-in has expired. Start again.")
            params = AuthorizationParams.model_validate_json(row["params"])
            if not self.is_approved_redirect(params.redirect_uri):
                raise RedirectNotApprovedError("This app is not approved.")
            db.execute("DELETE FROM codes WHERE expires_at < ?", (now,))
            db.execute(
                "INSERT INTO codes VALUES (?, ?, ?, ?, ?, ?)",
                (_hash(code), row["client_id"], row["params"], user_id, email,
                 now + _CODE_TTL),
            )
        return construct_redirect_uri(
            str(params.redirect_uri), code=code, state=params.state
        )

    # --- Personal keys --------------------------------------------------------

    # For assistants that connect from no published address. The caller (the
    # "My connection" page, #30) passes the signed-in person's own account.

    def create_key(self, user_id: str, email: str, name: str) -> str:
        """A new key for ``user_id``. Only its hash is kept: show it now or never."""
        if not self.invites.is_invited(email):
            raise NotInvitedError("This email has not been invited.")
        name = name.strip()
        if not 0 < len(name) <= MAX_KEY_NAME:
            raise ValueError(f"Give the key a name of 1 to {MAX_KEY_NAME} characters.")
        key = KEY_PREFIX + secrets.token_urlsafe(32)
        with self._db() as db:
            # One statement, so two requests cannot both take the last place.
            added = db.execute(
                "INSERT INTO personal_keys SELECT ?, ?, ?, ?, ?, ?, NULL "
                "WHERE (SELECT COUNT(*) FROM personal_keys WHERE user_id = ?) < ?",
                (_hash(key), secrets.token_hex(8), user_id, email, name,
                 int(time.time()), user_id, MAX_KEYS),
            ).rowcount
        if not added:
            raise TooManyKeysError(
                f"You already have {MAX_KEYS} keys. Cancel one to create another."
            )
        return key

    def list_keys(self, user_id: str) -> list[PersonalKey]:
        with self._db() as db:
            rows = db.execute(
                "SELECT id, name, created_at, last_used_at FROM personal_keys "
                "WHERE user_id = ? ORDER BY created_at, rowid",
                (user_id,),
            ).fetchall()
        return [PersonalKey(**row) for row in rows]

    def cancel_key(self, user_id: str, key_id: str) -> bool:
        """Stop a key of ``user_id``'s at once. False if they have no such key."""
        with self._db() as db:
            return bool(
                db.execute(
                    "DELETE FROM personal_keys WHERE id = ? AND user_id = ?",
                    (key_id, user_id),
                ).rowcount
            )

    def _load_key(self, key: str) -> AccessToken | None:
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM personal_keys WHERE key_hash = ?", (_hash(key),)
            ).fetchone()
            if not row or not self.invites.is_invited(row["email"]):
                return None
            db.execute(
                "UPDATE personal_keys SET last_used_at = ? WHERE key_hash = ?",
                (int(time.time()), row["key_hash"]),
            )
        return AccessToken(
            token=key, client_id=_KEY_CLIENT_ID, scopes=[], subject=row["user_id"]
        )

    # --- Codes and tokens -----------------------------------------------------

    def _code_row(self, code: str):
        with self._db() as db:
            return db.execute(
                "SELECT * FROM codes WHERE code_hash = ?", (_hash(code),)
            ).fetchone()

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        row = self._code_row(authorization_code)
        if (
            not row
            or row["client_id"] != client.client_id
            or not self.invites.is_invited(row["email"])
        ):
            return None
        params = AuthorizationParams.model_validate_json(row["params"])
        return AuthorizationCode(
            code=authorization_code,
            client_id=row["client_id"],
            scopes=params.scopes or [],
            expires_at=row["expires_at"],
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
            subject=row["user_id"],
        )

    async def exchange_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: AuthorizationCode,
    ) -> OAuthToken:
        row = self._code_row(authorization_code.code)
        tokens = None
        with self._db() as db:
            # The delete decides which of two exchanges wins.
            deleted = db.execute(
                "DELETE FROM codes WHERE code_hash = ?",
                (_hash(authorization_code.code),),
            ).rowcount
            if row and deleted and self.invites.is_invited(row["email"]):
                tokens = self._issue(
                    db,
                    grant_id=secrets.token_hex(16),
                    client_id=row["client_id"],
                    user_id=row["user_id"],
                    email=row["email"],
                    resource=authorization_code.resource,
                    scopes=authorization_code.scopes,
                )
        # Raised outside the block: TokenError is frozen, so it cannot pass
        # through a context manager.
        if tokens is None:
            raise TokenError("invalid_grant", "authorization code is not valid")
        return tokens

    def _issue(
        self, db, *, grant_id, client_id, user_id, email, resource, scopes,
        refresh_scopes=None,
    ) -> OAuthToken:
        now = int(time.time())
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        db.execute("DELETE FROM tokens WHERE expires_at < ?", (now,))
        for token, kind, ttl, granted in (
            (access, "access", _ACCESS_TTL, scopes),
            (refresh, "refresh", _REFRESH_TTL,
             scopes if refresh_scopes is None else refresh_scopes),
        ):
            db.execute(
                "INSERT INTO tokens VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (_hash(token), kind, grant_id, client_id, user_id, email, resource,
                 json.dumps(granted), now + ttl),
            )
        return OAuthToken(
            access_token=access,
            refresh_token=refresh,
            expires_in=_ACCESS_TTL,
            scope=" ".join(scopes) or None,
        )

    def _token_row(self, token: str, kind: str):
        """The unexpired token of an invited user, or None."""
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM tokens WHERE token_hash = ? AND kind = ?",
                (_hash(token), kind),
            ).fetchone()
        if (
            not row
            or row["expires_at"] <= time.time()
            or not self.invites.is_invited(row["email"])
        ):
            return None
        return row

    async def load_access_token(self, token: str) -> AccessToken | None:
        """The signed-in user of a sign-in token or a personal key."""
        # A key is looked up only as a key: it skipped the address check.
        if token.startswith(KEY_PREFIX):
            return self._load_key(token)
        row = self._token_row(token, "access")
        if not row:
            return None
        return AccessToken(
            token=token,
            client_id=row["client_id"],
            scopes=json.loads(row["scopes"]),
            expires_at=row["expires_at"],
            resource=row["resource"],
            subject=row["user_id"],
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        row = self._token_row(refresh_token, "refresh")
        if not row or row["client_id"] != client.client_id:
            return None
        if row["used"]:
            # A rotated token came back: someone holds a copy, so end the sign-in.
            self._end_grant(row["grant_id"])
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row["client_id"],
            scopes=json.loads(row["scopes"]),
            expires_at=row["expires_at"],
            resource=row["resource"],
            subject=row["user_id"],
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        row = self._token_row(refresh_token.token, "refresh")
        tokens = None
        with self._db() as db:
            # Used tokens are kept, so that a second use can be recognised.
            rotated = db.execute(
                "UPDATE tokens SET used = 1 WHERE token_hash = ? AND used = 0",
                (_hash(refresh_token.token),),
            ).rowcount
            if row and rotated:
                db.execute(
                    "DELETE FROM tokens WHERE grant_id = ? AND kind = 'access'",
                    (row["grant_id"],),
                )
                tokens = self._issue(
                    db,
                    grant_id=row["grant_id"],
                    client_id=row["client_id"],
                    user_id=row["user_id"],
                    email=row["email"],
                    resource=row["resource"],
                    scopes=scopes,
                    refresh_scopes=json.loads(row["scopes"]),
                )
        if tokens is None:
            raise TokenError("invalid_grant", "refresh token is not valid")
        return tokens

    def _end_grant(self, grant_id: str) -> None:
        with self._db() as db:
            db.execute("DELETE FROM tokens WHERE grant_id = ?", (grant_id,))

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        """Disconnect: end every token of the sign-in this one belongs to."""
        with self._db() as db:
            row = db.execute(
                "SELECT grant_id FROM tokens WHERE token_hash = ?", (_hash(token.token),)
            ).fetchone()
        if row:
            self._end_grant(row["grant_id"])


_MAX_REVOKE_BODY = 64 * 1024


class _PublicClientRevocation:
    """Let a client without a secret revoke its tokens.

    The SDK's /revoke handler insists on a ``client_secret`` field even from a
    client that has none, so add an empty one when it is missing. The SDK still
    authenticates the client.
    """

    def __init__(self, app):
        self._app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] != "/revoke" or scope["method"] != "POST":
            return await self._app(scope, receive, send)
        body, more = b"", True
        while more and len(body) <= _MAX_REVOKE_BODY:
            message = await receive()
            body += message.get("body", b"")
            more = message.get("more_body", False)
        if more or len(body) > _MAX_REVOKE_BODY:
            response = PlainTextResponse("Request body too large", status_code=413)
            return await response(scope, receive, send)
        if b"client_secret" not in parse_qs(body, keep_blank_values=True):
            body += b"&client_secret="
        headers = [(k, v) for k, v in scope["headers"] if k.lower() != b"content-length"]
        headers.append((b"content-length", str(len(body)).encode()))
        sent = False

        async def replay():
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self._app({**scope, "headers": headers}, replay, send)


def install_public_client_revocation(fastmcp) -> None:
    """Apply ``_PublicClientRevocation`` to fastmcp's streamable HTTP app."""
    builder = fastmcp.streamable_http_app

    def build():
        app = builder()
        app.add_middleware(_PublicClientRevocation)
        return app

    fastmcp.streamable_http_app = build


def from_env() -> GarminOAuthProvider:
    """Build the provider from the environment. Raises ValueError on bad input."""
    public_url = os.getenv("GARMIN_MCP_PUBLIC_URL", "").strip()
    parts = urlsplit(public_url)
    local = parts.hostname in ("localhost", "127.0.0.1")
    if (
        not parts.hostname
        or not (parts.scheme == "https" or (parts.scheme == "http" and local))
        or parts.query
        or parts.fragment
    ):
        raise ValueError(
            "GARMIN_MCP_MULTI_USER requires GARMIN_MCP_PUBLIC_URL, the https:// "
            "address people reach this server at"
        )
    return GarminOAuthProvider(
        os.getenv("GARMIN_MCP_OAUTH_DB", "").strip() or _DEFAULT_DB,
        InviteList(os.getenv("GARMIN_MCP_INVITE_FILE", "").strip() or _DEFAULT_INVITES),
        public_url,
        _approved_redirects(os.getenv("GARMIN_MCP_ALLOWED_REDIRECT_URIS", "")),
    )


def auth_settings(public_url: str, mcp_path: str) -> AuthSettings:
    """What FastMCP needs beside the provider to run its OAuth endpoints."""
    return AuthSettings(
        issuer_url=public_url,
        resource_server_url=public_url.rstrip("/") + mcp_path,
        # Only tokens from this provider's own file are accepted, so none can
        # have been issued for another server.
        validate_token_resource=False,
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=True),
    )
