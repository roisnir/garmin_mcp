"""One Garmin client and token directory per signed-in user (multi-user mode).

Importable without starting the server, so other services can reuse it.
"""

import os
import re
import threading

from garminconnect import Garmin
from mcp.server.auth.middleware.auth_context import get_access_token

from garmin_mcp import token_utils

# A Garmin account ID becomes a directory name, so nothing that could leave the
# base directory or be expanded by resolve_token_path() is accepted.
_USER_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


_DEFAULT_ROOT = "~/.garmin-mcp/users"


def users_root() -> str:
    """Base token folder; give each service its own, never a shared one."""
    return os.getenv("GARMIN_MCP_USER_TOKENS_DIR", "").strip() or _DEFAULT_ROOT


class NotSignedInError(RuntimeError):
    """There is no Garmin account to serve this request with. Never fall back."""


def is_user_id(user_id: str) -> bool:
    """Whether ``user_id`` is safe to use as a folder name."""
    return _USER_ID.fullmatch(user_id) is not None


def signed_in_user() -> str:
    """The user named by the current request's access token."""
    access_token = get_access_token()
    if access_token is None or not access_token.subject:
        raise NotSignedInError("Not signed in. Connect your Garmin account first.")
    return access_token.subject


class UserClients:
    """Stands in for a Garmin client and resolves to the signed-in user's own.

    Attribute access reads the user from the current request's access token, so
    wrapped in ``_GarminProxy`` the tool modules need no per-user code.
    """

    def __init__(self, root: str, is_cn: bool = False):
        self._root = token_utils.resolve_token_path(root)
        self._is_cn = is_cn
        self._clients = {}
        self._locks = {}
        self._locks_guard = threading.Lock()

    def _lock(self, user_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(user_id, threading.Lock())

    def token_dir(self, user_id: str) -> str:
        if not is_user_id(user_id):
            raise NotSignedInError("Invalid user id.")
        return os.path.join(self._root, user_id)

    def store(self, user_id: str, garmin) -> None:
        """Save a freshly signed-in client's tokens as ``user_id``'s."""
        path = self.token_dir(user_id)
        with self._lock(user_id):
            os.makedirs(self._root, mode=0o700, exist_ok=True)
            os.chmod(self._root, 0o700)
            token_utils.save_tokens(garmin.client, path)
            self._clients.pop(user_id, None)

    def for_user(self, user_id: str):
        """Return ``user_id``'s Garmin client, loading it on first use.

        One client per user: garminconnect locks token refresh per client, so
        two calls cannot refresh the same tokens at once.
        """
        path = self.token_dir(user_id)
        with self._lock(user_id):
            client = self._clients.get(user_id)
            if client is None:
                store = token_utils.inspect_token_store(path)
                if not store["has_token_file"] or store["token_file_error"]:
                    raise NotSignedInError(
                        "No usable Garmin tokens for this user. Sign in again."
                    )
                client = Garmin(is_cn=self._is_cn)
                client.login(path)
                self._clients[user_id] = client
        return client

    def __getattr__(self, name):
        return getattr(self.for_user(signed_in_user()), name)
