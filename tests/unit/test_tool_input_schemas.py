"""Contract tests for the input schemas the server advertises in tools/list."""

import asyncio
import re
from unittest.mock import Mock

import pytest
from mcp.server.fastmcp import FastMCP

from scripts.generate_dxt_tools import MODULES


def _accepts_null(schema):
    if schema.get("type") == "null":
        return True
    if isinstance(schema.get("type"), list) and "null" in schema["type"]:
        return True
    return any(_accepts_null(option) for option in schema.get("anyOf", []))


def test_parameters_defaulting_to_none_accept_null():
    """A parameter advertised with "default": null must accept null.

    Otherwise a client that sends the advertised default explicitly gets a
    validation error before the tool runs.
    """
    app = FastMCP("input schema contract")
    for module in MODULES:
        module.configure(Mock())
        module.register_tools(app)

    rejects_null = []
    for tool in asyncio.run(app.list_tools()):
        for name, prop in tool.inputSchema.get("properties", {}).items():
            if "default" in prop and prop["default"] is None and not _accepts_null(prop):
                rejects_null.append(f"{tool.name}.{name}")

    assert rejects_null == []


_PATH_WORDS = {
    "path", "paths", "dir", "dirs", "directory", "folder", "file", "files",
    "filename", "filepath", "dirname", "pathname",
}
# Takes the server-given name of the caller's own download, never a path; the
# name is matched exactly by user_files.
_CHECKED_FILE_NAMES = {"upload_course.saved_file"}


def _parameter_names(schema):
    """Every property name in a schema, nested objects and $defs included."""
    if isinstance(schema, dict):
        yield from schema.get("properties", {})
        for value in schema.values():
            yield from _parameter_names(value)
    elif isinstance(schema, list):
        for value in schema:
            yield from _parameter_names(value)


def _looks_like_a_path(name):
    words = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower().split("_")
    return any(w in _PATH_WORDS or w.endswith(("path", "dir")) for w in words)


def test_no_tool_takes_a_path_from_the_client():
    """Paths are built by the server only (#27)."""
    app = FastMCP("no client paths")
    for module in MODULES:
        module.configure(Mock())
        module.register_tools(app)

    path_like = {
        f"{tool.name}.{name}"
        for tool in asyncio.run(app.list_tools())
        for name in _parameter_names(tool.inputSchema)
        if _looks_like_a_path(name)
    }

    assert path_like - _CHECKED_FILE_NAMES == set()


@pytest.mark.parametrize(
    "name", ["output_dir", "path", "gpx_path", "outputPath", "directory", "filepath", "workdir"]
)
def test_the_path_check_recognises_path_parameters(name):
    assert _looks_like_a_path(name)
