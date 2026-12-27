"""Per-user Garmin clients (#22). Offline: Garmin is faked, token files are real."""

import os
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from garminconnect.client import Client
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken

from garmin_mcp import _GarminProxy, user_clients
from garmin_mcp.user_clients import NotSignedInError, UserClients


class FakeGarmin:
    """Loads the token file like the real client; answers with its owner."""

    def __init__(self, is_cn=False):
        self.client = Client()

    def login(self, tokenstore):
        self.client.load(tokenstore)
        self.owner = self.client.di_token

    def get_full_name(self):
        return self.owner


def signed_in_garmin(owner):
    """What a sign-in hands to UserClients.store(): a client holding tokens."""
    client = Client()
    client.di_token, client.di_refresh_token, client.di_client_id = owner, "r", "c"
    return SimpleNamespace(client=client)


@contextmanager
def signed_in(user_id):
    """Set the request's access token the way the SDK's middleware does."""
    token = AccessToken(token="t", client_id="claude", scopes=[], subject=user_id)
    reset = auth_context_var.set(AuthenticatedUser(token))
    try:
        yield
    finally:
        auth_context_var.reset(reset)


@pytest.fixture
def clients(tmp_path, monkeypatch):
    monkeypatch.setattr(user_clients, "Garmin", FakeGarmin)
    return UserClients(str(tmp_path / "users"))


def test_each_signed_in_user_gets_their_own_account(clients):
    clients.store("111", signed_in_garmin("alice"))
    clients.store("222", signed_in_garmin("bob"))

    with signed_in("111"):
        assert clients.get_full_name() == "alice"
    with signed_in("222"):
        assert clients.get_full_name() == "bob"


def test_no_signed_in_user_is_an_error(clients):
    clients.store("111", signed_in_garmin("alice"))

    with pytest.raises(NotSignedInError, match="Not signed in"):
        clients.get_full_name()
    with signed_in(None), pytest.raises(NotSignedInError, match="Not signed in"):
        clients.get_full_name()


@pytest.mark.parametrize("token_file", [None, "not json", "{}"])
def test_user_without_usable_tokens_is_an_error_not_another_account(
    clients, token_file
):
    clients.store("111", signed_in_garmin("alice"))
    with signed_in("111"):
        clients.get_full_name()
    if token_file is not None:
        os.makedirs(clients.token_dir("999"))
        with open(os.path.join(clients.token_dir("999"), "garmin_tokens.json"), "w") as f:
            f.write(token_file)

    with signed_in("999"), pytest.raises(NotSignedInError, match="Garmin tokens"):
        clients.get_full_name()


@pytest.mark.parametrize(
    "user_id", ["", "..", "../111", "a/b", "/etc", "~", "$HOME", "1" * 65, "111\n"]
)
def test_unsafe_user_id_is_refused(clients, tmp_path, user_id):
    with pytest.raises(NotSignedInError):
        clients.store(user_id, signed_in_garmin("mallory"))
    with signed_in(user_id), pytest.raises(NotSignedInError):
        clients.get_full_name()
    assert not list(tmp_path.rglob("garmin_tokens.json"))


def test_token_directories_and_files_are_owner_only(tmp_path):
    previous = os.umask(0)
    try:
        clients = UserClients(str(tmp_path / "service" / "users"))
        clients.store("111", signed_in_garmin("alice"))
    finally:
        os.umask(previous)

    mode = lambda path: stat.S_IMODE(os.stat(path).st_mode)
    assert mode(tmp_path / "service" / "users") == 0o700
    assert mode(clients.token_dir("111")) == 0o700
    assert mode(os.path.join(clients.token_dir("111"), "garmin_tokens.json")) == 0o600


def test_two_simultaneous_first_calls_load_the_client_once(clients, monkeypatch):
    clients.store("111", signed_in_garmin("alice"))
    loads, release = [], threading.Event()

    class SlowGarmin(FakeGarmin):
        def login(self, tokenstore):
            loads.append(tokenstore)
            release.wait(5)
            super().login(tokenstore)

    monkeypatch.setattr(user_clients, "Garmin", SlowGarmin)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(clients.for_user, "111")
        second = pool.submit(clients.for_user, "111")
        time.sleep(0.2)  # both are now inside for_user
        release.set()

    assert first.result() is second.result()
    assert len(loads) == 1


def test_one_users_slow_load_does_not_block_another(clients, monkeypatch):
    clients.store("111", signed_in_garmin("alice"))
    clients.store("222", signed_in_garmin("bob"))
    release = threading.Event()

    class SlowForAlice(FakeGarmin):
        def login(self, tokenstore):
            if tokenstore.endswith("111"):
                release.wait(5)
            super().login(tokenstore)

    monkeypatch.setattr(user_clients, "Garmin", SlowForAlice)
    with ThreadPoolExecutor(2) as pool:
        slow = pool.submit(clients.for_user, "111")
        assert pool.submit(clients.for_user, "222").result(2).owner == "bob"
        assert not slow.done()
        release.set()


def test_signing_in_again_replaces_the_loaded_client(clients):
    clients.store("111", signed_in_garmin("old"))
    with signed_in("111"):
        clients.get_full_name()
        clients.store("111", signed_in_garmin("new"))
        assert clients.get_full_name() == "new"


def test_user_is_resolved_in_the_callers_context(clients):
    """_GarminProxy runs the call on its own thread, which has no request context."""
    clients.store("111", signed_in_garmin("alice"))
    proxy = _GarminProxy(clients, timeout=5)

    with signed_in("111"):
        assert proxy.get_full_name() == "alice"


def test_concurrent_users_through_the_proxy_each_get_their_own_data(
    clients, monkeypatch
):
    clients.store("111", signed_in_garmin("alice"))
    clients.store("222", signed_in_garmin("bob"))
    bob_done = threading.Event()

    class AliceIsSlow(FakeGarmin):
        def get_full_name(self):
            if self.owner == "alice":
                assert bob_done.wait(5)
            return self.owner

    monkeypatch.setattr(user_clients, "Garmin", AliceIsSlow)
    proxy = _GarminProxy(clients, timeout=5)

    def call(user_id):
        with signed_in(user_id):
            return proxy.get_full_name()

    with ThreadPoolExecutor(2) as pool:
        alice = pool.submit(call, "111")
        assert pool.submit(call, "222").result(5) == "bob"
        bob_done.set()
        assert alice.result(5) == "alice"
