"""The browser's surface: a second listener, and a deliberately smaller one.

Phase 1 could say that nothing was listening on the network and that the
socket's file permissions *were* the access control (:mod:`fleetview.daemon.app`).
A browser cannot dial an AF_UNIX socket, so Phase 2 has to give that up. What
replaces it is a split rather than a weakening:

- The hook plane keeps the Unix socket, unchanged, and keeps every mutating
  route. Ingest, tap attach and tap detach are not reachable over TCP at all.
- This app is **read-only**, and `test_no_mutating_route_is_reachable_over_tcp`
  enforces that by walking the route table rather than trusting review.
- The bind is loopback, and refused otherwise (`check_ui_host`) rather than
  merely defaulted. Redaction (`fleetview.redact`) scrubs *known* secret
  shapes from everything this app sends, but anything without a recognisable
  shape, such as a sign-in URL an agent echoed, still passes through.

Loopback is not on its own access control: any page the operator visits can
resolve a name to 127.0.0.1 and reach this port. So `LoopbackGuard` validates
`Host` on every request and `Origin` on every upgrade. The Phase 5 control
plane (`/ws/control`) is a separate decision, and this file is where it will
have to be argued for rather than something this phase leaks in.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import socket
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers, State

from fleetview.config import Settings
from fleetview.projection import PROJECTION_TOPIC
from fleetview.daemon.read_api import WebSocketRegistry, add_read_routes, fleet_health
from fleetview.terminal.writer import output_topic

log = logging.getLogger(__name__)

#: Nothing is served from here without a Host header in this set.
def _allowed_hosts(host: str, port: int) -> set[str]:
    names = {host, "localhost", "127.0.0.1", "[::1]"}
    return {n.lower() for n in names} | {f"{n}:{port}".lower() for n in names}


class UiHostNotLoopbackError(RuntimeError):
    """Raised when the UI would bind somewhere a browser is not the only reader."""


def check_ui_host(host: str) -> None:
    """Refuse any bind address that is not loopback.

    Same spirit as the 9p refusal and the socket-length check: fail at startup,
    naming the setting that caused it, rather than working until the day it
    matters. What is at stake is specific -- `GET /v1/terminals/{id}/history`
    and `/ws/terminal/{id}` serve an agent's screen verbatim, and
    :mod:`fleetview.config` records that a screen can contain a sign-in URL or
    a token the agent echoed back. On 0.0.0.0 that is served to the network.
    """
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is None or not address.is_loopback:
        raise UiHostNotLoopbackError(
            f"refusing to bind the FleetView UI to {host!r}: it is not a loopback address.\n"
            "The UI serves captured terminal bytes. Known token shapes are "
            "redacted, but anything without one, such as a sign-in URL an agent "
            "echoed to its screen, is not.\n"
            "Set FLEETVIEW_UI_HOST to 127.0.0.1, or FLEETVIEW_UI=0 to run headless."
        )


class UiPortInUseError(RuntimeError):
    """Raised when the UI's TCP port is already taken."""


def check_ui_port(host: str, port: int) -> None:
    """Refuse a port that is already bound, before uvicorn tries it.

    Left alone this surfaces as ``OSError: [Errno 98] address already in use``
    from inside uvicorn's startup, under a traceback that never mentions
    FleetView's own setting -- while the overwhelmingly likely cause is the
    benign one: a second daemon, or one the operator forgot was running. Same
    posture as the socket-length refusal (`PHASE_1.md` F10): fail early, name
    the setting, say what to do.
    """
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    probe = socket.socket(family)
    try:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind((host, port))
    except OSError as exc:
        raise UiPortInUseError(
            f"cannot bind the FleetView UI to {host}:{port} -- {exc.strerror}.\n"
            "Another FleetView daemon is probably already running.\n"
            "Set FLEETVIEW_UI_PORT to a free port, or FLEETVIEW_UI=0 to run headless."
        ) from exc
    finally:
        probe.close()


class LoopbackGuard:
    """Host and Origin validation, as raw ASGI so it covers upgrades too.

    Starlette's `BaseHTTPMiddleware` only sees `http` scopes, and the two
    WebSockets are the routes with the most to lose, so this is written at the
    ASGI layer instead.

    An absent `Origin` is allowed on purpose: a browser always sends one on a
    WebSocket handshake and cannot be made not to, so absence means a
    non-browser client -- `curl`, a test, a future CLI -- which the `Host`
    check already covers.
    """

    def __init__(self, app: Any, *, hosts: set[str]) -> None:
        self.app = app
        self._hosts = hosts

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] in ("http", "websocket"):
            headers = Headers(scope=scope)
            host = headers.get("host", "").split(",")[0].strip().lower()
            if host not in self._hosts:
                await self._reject(scope, send, f"unexpected Host header: {host!r}")
                return
            origin = headers.get("origin")
            if origin is not None:
                name = origin.split("//", 1)[-1].strip().lower()
                if name not in self._hosts:
                    await self._reject(scope, send, f"unexpected Origin: {origin!r}")
                    return
        await self.app(scope, receive, send)

    async def _reject(self, scope, send, reason: str) -> None:
        log.warning("refused a request to the UI listener: %s", reason)
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        body = b"FleetView serves 127.0.0.1 only.\n"
        await send({
            "type": "http.response.start",
            "status": 403,
            "headers": [(b"content-type", b"text/plain; charset=utf-8"),
                        (b"content-length", str(len(body)).encode())],
        })
        await send({"type": "http.response.body", "body": body})


def find_ui_dist() -> Path | None:
    """Where the built SPA lives, or None if it has not been built.

    `FLEETVIEW_UI_DIST` wins, then a bundled build inside the package, then the
    working tree's `ui/dist`. A missing build is answered with a page naming
    the command to run -- a silent 404 is the failure shape this project keeps
    finding, and it is not worth repeating on the first screen a new operator
    ever sees.
    """
    override = os.environ.get("FLEETVIEW_UI_DIST")
    if override:
        candidate = Path(override).expanduser()
        return candidate if (candidate / "index.html").is_file() else None
    for candidate in (
        Path(__file__).resolve().parents[1] / "ui_dist",
        Path(__file__).resolve().parents[3] / "ui" / "dist",
    ):
        if (candidate / "index.html").is_file():
            return candidate
    return None


_NO_BUILD_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>FleetView</title>
<style>body{font:15px/1.6 ui-monospace,monospace;margin:4rem auto;max-width:44rem;
padding:0 1.5rem;background:#0f1115;color:#d8dee9}code{background:#1c2029;padding:.15em .4em;
border-radius:4px}h1{font-size:1.3rem}</style></head><body>
<h1>FleetView &mdash; the UI is not built yet</h1>
<p>The daemon is running and its read API is live, but the single-page app has
not been compiled. From the repository root:</p>
<p><code>cd ui &amp;&amp; npm install &amp;&amp; npm run build</code></p>
<p>Then reload this page. The API is available meanwhile at
<code>/v1/agents</code>, <code>/v1/events</code> and <code>/v1/health</code>.</p>
</body></html>
"""


def create_ui_app(
    *, settings: Settings, source: State, lifespan: Any = None
) -> FastAPI:
    """Build the read-only UI app.

    ``source`` is the hook app's ``app.state``, not a bag of resources copied
    out of it. The daemon opens everything in a lifespan on *that* app, and the
    existing tests inject fakes by assigning to it after construction; reading
    through the same object means both keep working and neither can drift.

    ``lifespan`` is for tests. The daemon runs its lifespan on the *hook* app,
    which owns every resource; a test driving this app through Starlette's
    ``TestClient`` needs those resources created on the portal's loop instead,
    because an aiosqlite connection opened on one loop cannot be awaited from
    another.
    """
    app = FastAPI(
        title="FleetView UI", docs_url=None, redoc_url=None, lifespan=lifespan
    )
    app.state.source = source
    app.state.settings = settings
    app.state.clients = WebSocketRegistry()
    app.add_middleware(LoopbackGuard, hosts=_allowed_hosts(settings.ui_host, settings.ui_port))

    def _state(request: Request) -> State:
        return request.app.state.source

    # --- read API (shared with the Unix-socket app: daemon/read_api.py) ------

    @app.get("/v1/health")
    async def health(request: Request) -> dict[str, Any]:
        return await fleet_health(_state(request), request.app.state.settings,
                                  request.app.state.clients)

    @app.get("/v1/terminals")
    async def terminals(request: Request) -> list[dict[str, Any]]:
        return _state(request).terminals.status()

    add_read_routes(app, state_of=_state)

    # --- the SPA, mounted last so it cannot shadow the API -----------------

    dist = find_ui_dist()
    if dist is not None:
        app.mount("/", StaticFiles(directory=str(dist), html=True), name="ui")
        log.info("serving the FleetView UI from %s", dist)
    else:
        @app.get("/", response_class=HTMLResponse)
        async def no_build() -> str:
            return _NO_BUILD_PAGE

    return app


__all__ = [
    "PROJECTION_TOPIC",
    "LoopbackGuard",
    "UiHostNotLoopbackError",
    "UiPortInUseError",
    "WebSocketRegistry",
    "check_ui_host",
    "check_ui_port",
    "create_ui_app",
    "find_ui_dist",
    "output_topic",
]
