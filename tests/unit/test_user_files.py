"""Per-user file folders (#27): every path is built by the server."""

import os
import stat

import pytest

from garmin_mcp import user_files
from garmin_mcp.user_clients import NotSignedInError


@pytest.fixture
def root(monkeypatch, tmp_path):
    root = tmp_path / "data"
    monkeypatch.setenv("GARMIN_MCP_DATA_DIR", str(root))
    return root


@pytest.fixture
def sign_in(monkeypatch):
    """Multi-user mode; returns a function choosing the request's user."""
    current = {"user": None}

    def signed_in_user():
        if current["user"] is None:
            raise NotSignedInError("Not signed in.")
        return current["user"]

    monkeypatch.setattr(user_files, "signed_in_user", signed_in_user)
    user_files.configure(multi_user=True)
    return lambda user: current.update(user=user)


def test_saves_into_the_local_folder_under_a_server_made_name(root):
    name = user_files.save("activity", 42, "gpx", b"<gpx/>")

    assert name == "activity-42.gpx"
    assert (root / "files" / "local" / name).read_bytes() == b"<gpx/>"
    assert user_files.read_gpx(name) == b"<gpx/>"


def test_folders_and_files_are_readable_by_the_service_only(root):
    user_files.save("course", 7, "gpx", b"x")

    for path, mode in (
        (root / "files", 0o700),
        (root / "files" / "local", 0o700),
        (root / "files" / "local" / "course-7.gpx", 0o600),
    ):
        assert stat.S_IMODE(os.stat(path).st_mode) == mode


def test_saving_again_replaces_the_file(root):
    user_files.save("course", 7, "gpx", b"old")
    user_files.save("course", 7, "gpx", b"new")

    assert user_files.read_gpx("course-7.gpx") == b"new"
    assert os.listdir(root / "files" / "local") == ["course-7.gpx"]


@pytest.mark.parametrize(
    "item_id", [0, -1, "0", "-3", "../7", "7/../8", " 7", "+7", "1_000", "", "١", 7.0, True, 10**30]
)
def test_only_positive_whole_numbers_are_ids(root, item_id):
    with pytest.raises(user_files.FileError):
        user_files.save("activity", item_id, "fit", b"x")


@pytest.mark.parametrize("kind, ext", [("../../x", "gpx"), ("activity", "gpx/../../x"), ("course", "fit")])
def test_no_other_names_can_be_made(root, kind, ext):
    with pytest.raises(user_files.FileError):
        user_files.save(kind, 7, ext, b"x")


@pytest.mark.parametrize(
    "name",
    [
        "../bob/course-7.gpx",
        "..",
        "/etc/passwd",
        "course-7.gpx/",
        "course-7.gpx\n",
        "course-7.gpx\x00",
        "./course-7.gpx",
        "..\\bob\\course-7.gpx",
        "course-07.gpx",
        "course-7.fit",
        "Course-7.gpx",
        "",
    ],
)
def test_a_name_from_the_client_must_match_exactly(root, name):
    user_files.save("course", 7, "gpx", b"x")

    with pytest.raises(user_files.FileError):
        user_files.read_gpx(name)


def test_users_cannot_reach_each_others_files(root, sign_in):
    sign_in("bob")
    user_files.save("course", 7, "gpx", b"bob's")
    sign_in("alice")

    for name in ("course-7.gpx", "../bob/course-7.gpx", str(root / "files" / "bob" / "course-7.gpx")):
        with pytest.raises(user_files.FileError):
            user_files.read_gpx(name)
    user_files.save("course", 7, "gpx", b"alice's")

    assert (root / "files" / "bob" / "course-7.gpx").read_bytes() == b"bob's"


def test_a_symlinked_file_is_neither_read_nor_written_through(root, sign_in):
    sign_in("bob")
    user_files.save("course", 7, "gpx", b"bob's")
    sign_in("alice")
    user_files.save("course", 8, "gpx", b"x")
    link = root / "files" / "alice" / "course-7.gpx"
    link.symlink_to(root / "files" / "bob" / "course-7.gpx")

    with pytest.raises(user_files.FileError):
        user_files.read_gpx("course-7.gpx")
    with pytest.raises(user_files.FileError):
        user_files.save("course", 7, "gpx", b"alice's")

    assert (root / "files" / "bob" / "course-7.gpx").read_bytes() == b"bob's"


@pytest.mark.parametrize("linked", ["files/alice", "files"])
def test_a_symlinked_folder_is_refused(root, sign_in, tmp_path, linked):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    link = root / linked
    link.parent.mkdir(parents=True)
    link.symlink_to(elsewhere)
    sign_in("alice")

    with pytest.raises(user_files.FileError):
        user_files.save("course", 7, "gpx", b"x")
    with pytest.raises(user_files.FileError):
        user_files.read_gpx("course-7.gpx")

    assert list(elsewhere.iterdir()) == []


@pytest.mark.parametrize("user", [None, "..", "../bob", "a/b", "", "/etc", "."])
def test_without_a_valid_signed_in_user_nothing_is_written(root, sign_in, user):
    sign_in(user)

    with pytest.raises(NotSignedInError):
        user_files.save("course", 7, "gpx", b"x")
    with pytest.raises(NotSignedInError):
        user_files.read_gpx("course-7.gpx")

    assert not root.exists()


def test_errors_never_name_a_server_path(root):
    root.parent.mkdir(exist_ok=True)
    root.write_text("not a folder")

    with pytest.raises(user_files.FileError) as error:
        user_files.save("course", 7, "gpx", b"x")

    assert str(root.parent) not in str(error.value)
