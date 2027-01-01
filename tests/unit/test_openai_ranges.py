"""OpenAI's published connector addresses (#28). Offline: the download is faked."""

import ipaddress
import json
import time
from unittest.mock import Mock

import httpx
import pytest
import requests

from garmin_mcp import ip_limits
from tests.unit.test_multi_user_server import env  # noqa: F401
from tests.unit.uvicorn_server import running

URL = "https://openai.com/chatgpt-connectors.json"
CHATGPT = "9.129.0.7"
OTHER = "9.200.0.7"


def _published(*prefixes):
    return json.dumps(
        {
            "creationTime": "2026-12-20T08:33:15.137692",
            "prefixes": [{"ipv4Prefix": p} for p in prefixes],
        }
    )


def _downloads(env, body, status=200):  # noqa: F811
    response = requests.Response()
    response.status_code = status
    response._content = body.encode()
    get = Mock(return_value=response)
    env.setattr(requests, "get", get)
    return get


def _allows(limits, address):
    return limits.allows(ipaddress.ip_address(address))


def test_openai_is_refused_until_a_list_was_fetched(env):  # noqa: F811
    limits = ip_limits.from_env()
    assert not _allows(limits, CHATGPT)
    get = _downloads(env, _published("9.129.0.0/16", "104.192.219.204/30"))

    assert limits.openai.refresh()

    assert get.call_args.args == (URL,)
    assert _allows(limits, CHATGPT)
    assert _allows(limits, "104.192.219.205")
    assert not _allows(limits, OTHER)


def test_a_new_list_replaces_the_old_one(env):  # noqa: F811
    limits = ip_limits.from_env()
    _downloads(env, _published("9.129.0.0/16"))
    limits.openai.refresh()
    _downloads(env, _published("9.200.0.0/16"))
    limits.openai.refresh()

    assert _allows(limits, OTHER) and not _allows(limits, CHATGPT)


BAD_LISTS = {
    "server error": (_published("9.200.0.0/16"), 503),
    "not json": ("<html>Just a moment...</html>", 200),
    "not an object": ("[]", 200),
    "no prefixes": ('{"creationTime": "x"}', 200),
    "empty": (_published(), 200),
    "unknown entry": ('{"prefixes": [{"prefix": "9.200.0.0/16"}]}', 200),
    "bad entry": (_published("9.200.0.0/16", "nonsense"), 200),
    "everyone": (_published("0.0.0.0/0"), 200),
    "half of everyone": (_published("128.0.0.0/1"), 200),
}


@pytest.mark.parametrize("body,status", BAD_LISTS.values(), ids=BAD_LISTS)
def test_a_bad_download_keeps_the_last_good_list(env, capsys, body, status):  # noqa: F811
    limits = ip_limits.from_env()
    _downloads(env, _published("9.129.0.0/16"))
    limits.openai.refresh()
    _downloads(env, body, status)

    assert not limits.openai.refresh()

    assert _allows(limits, CHATGPT)
    assert not _allows(limits, OTHER) and not _allows(limits, "8.8.8.8")
    assert "WARNING" in capsys.readouterr().err
    # Nor does the bad one reach the saved copy.
    assert _allows(ip_limits.from_env(), CHATGPT)


def test_the_last_good_list_survives_a_restart(env, tmp_path):  # noqa: F811
    _downloads(env, _published("9.129.0.0/16"))
    ip_limits.from_env().openai.refresh()
    env.setattr(requests, "get", Mock(side_effect=requests.ConnectionError))

    restarted = ip_limits.from_env()

    assert not restarted.openai.refresh()
    assert _allows(restarted, CHATGPT)
    assert (tmp_path / "data" / "openai-ranges.json").exists()


def test_a_damaged_saved_list_means_refused(env, tmp_path, capsys):  # noqa: F811
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "openai-ranges.json").write_text(_published("0.0.0.0/0"))

    assert not _allows(ip_limits.from_env(), CHATGPT)
    assert "WARNING" in capsys.readouterr().err


def test_a_data_folder_that_cannot_be_written_still_uses_the_list(
    env, tmp_path, capsys  # noqa: F811
):
    (tmp_path / "data").write_text("a file, not a folder")
    limits = ip_limits.from_env()
    _downloads(env, _published("9.129.0.0/16"))

    assert limits.openai.refresh()

    assert _allows(limits, CHATGPT)
    assert "WARNING" in capsys.readouterr().err


class _Stop:
    """Stands in for the stop event: lets a few rounds pass, noting each wait."""

    def __init__(self, rounds):
        self.waits = []
        self.rounds = rounds

    def wait(self, seconds):
        self.waits.append(seconds)
        return len(self.waits) >= self.rounds


def test_it_fetches_daily_and_retries_a_failure_within_the_hour(env):  # noqa: F811
    good = _downloads(env, _published("9.129.0.0/16")).return_value
    env.setattr(requests, "get", Mock(side_effect=[requests.ConnectionError, good]))
    stop = _Stop(2)

    ip_limits.from_env().openai.keep_fresh(stop)

    assert stop.waits == [60 * 60, 24 * 60 * 60]


def test_a_running_server_fetches_the_list(env):  # noqa: F811
    env.setenv("GARMIN_MCP_TRUSTED_PROXIES", "127.0.0.1")
    _downloads(env, _published("9.129.0.0/16"))
    # httpx, which the test calls the server with, is not the faked download.
    with running(env) as url:
        deadline = time.monotonic() + 5
        while True:
            status = httpx.post(
                f"{url}/register", json={}, headers={"X-Forwarded-For": CHATGPT}
            ).status_code
            if status != 403 or time.monotonic() > deadline:
                break
            time.sleep(0.02)

    assert status == 400
