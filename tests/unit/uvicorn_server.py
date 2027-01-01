"""The server as ``main()`` really serves it, on a loopback port in a thread."""

import contextlib
import threading
import time

import uvicorn

import garmin_mcp


@contextlib.contextmanager
def running(env):
    """Yield the base URL of a started server; ``env`` is a monkeypatch."""
    env.setenv("GARMIN_MCP_PORT", "0")
    started = []
    serve = uvicorn.Server.serve

    async def recording_serve(self, sockets=None):
        started.append(self)
        await serve(self, sockets)

    env.setattr(uvicorn.Server, "serve", recording_serve)
    thread = threading.Thread(target=garmin_mcp.main, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not (started and started[0].started):
            assert thread.is_alive() and time.monotonic() < deadline, "no server"
            time.sleep(0.01)
        port = started[0].servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        if started:
            started[0].should_exit = True
        thread.join(10)
