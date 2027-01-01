"""Files the tools keep for a user. The only place that builds a file path.

No path ever comes from the client. Files live in
``<data root>/files/<Garmin account id>/`` under names made here, and a name a
client sends back must be exactly one of those names.
"""

import os
import re
import stat
import tempfile

from garmin_mcp import token_utils
from garmin_mcp.user_clients import NotSignedInError, is_user_id, signed_in_user

_DEFAULT_ROOT = "~/.garmin-mcp"
# The one folder of single-user and stdio mode.
_LOCAL_USER = "local"

_ID = r"[1-9][0-9]{0,19}"
_NAME = re.compile(rf"activity-{_ID}\.(?:fit|gpx|tcx|csv)|course-{_ID}\.gpx")

_multi_user = False


class FileError(ValueError):
    """A file request that was refused or failed. Never names a server path."""


def configure(multi_user: bool) -> None:
    """In multi-user mode every file belongs to the request's signed-in user."""
    global _multi_user
    _multi_user = multi_user


def data_root() -> str:
    """The folder the server keeps its data in (GARMIN_MCP_DATA_DIR)."""
    return token_utils.resolve_token_path(
        os.getenv("GARMIN_MCP_DATA_DIR", "").strip() or _DEFAULT_ROOT
    )


def require_id(value) -> int:
    """``value`` as a Garmin id: a positive whole number. Raises FileError."""
    if isinstance(value, (int, str)) and not isinstance(value, bool):
        if re.fullmatch(_ID, str(value)):
            return int(value)
    raise FileError("Ids must be positive whole numbers.")


def _user_folder() -> str:
    """The current user's folder, created if needed."""
    user = signed_in_user() if _multi_user else _LOCAL_USER
    if not is_user_id(user):
        raise NotSignedInError("Invalid user id.")
    folder = os.path.realpath(data_root())
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        for part in ("files", user):
            folder = os.path.join(folder, part)
            try:
                os.mkdir(folder, 0o700)
            except FileExistsError:
                pass
            # lstat: a symlink here could lead into someone else's files.
            if not stat.S_ISDIR(os.lstat(folder).st_mode):
                raise FileError("Your file folder is not usable: it is not a plain folder.")
            os.chmod(folder, 0o700)
    except OSError as exc:
        raise FileError(f"Your file folder is not usable: {exc.strerror}.") from None
    return folder


def _path(name: str) -> str:
    """Where ``name`` is kept for the current user, if it is a name made here."""
    if not _NAME.fullmatch(name):
        raise FileError(
            "Not a file name from this server. Use the file_name a download "
            "returned, such as course-123.gpx."
        )
    path = os.path.join(_user_folder(), name)
    if os.path.islink(path):
        raise FileError(f"{name} is a symlink, which is refused.")
    return path


def save(kind: str, item_id, extension: str, data: bytes) -> str:
    """Keep ``data`` for the current user; return the name it was given."""
    name = f"{kind}-{require_id(item_id)}.{extension}"
    path = _path(name)
    temporary = None
    try:
        # Renaming into place never writes through a link or leaves half a file.
        handle, temporary = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".part")
        with os.fdopen(handle, "wb") as fh:
            fh.write(data)
        os.replace(temporary, path)
    except OSError as exc:
        raise FileError(f"Could not save {name}: {exc.strerror}.") from None
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)
    return name


def read_gpx(name: str) -> bytes:
    """The contents of a GPX file the current user downloaded earlier."""
    if not name.endswith(".gpx"):
        raise FileError("Only a .gpx file can be read back.")
    path = _path(name)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        with os.fdopen(os.open(path, flags | getattr(os, "O_BINARY", 0)), "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise FileError(f"{name} is not a regular file.")
            return fh.read()
    except FileNotFoundError:
        raise FileError(f"You have no file named {name}. Download it first.") from None
    except OSError as exc:
        raise FileError(f"Could not read {name}: {exc.strerror}.") from None
