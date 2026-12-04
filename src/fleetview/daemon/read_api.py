"""The fleet read surface, mounted on both listeners.

The canvas, the inspector, the event timeline and the terminal pane all read
through these five routes: `/v1/agents`, `/v1/events`,
`/v1/terminals/{id}/history`, `/ws/live` and `/ws/terminal/{id}`.

They used to live only in :mod:`fleetview.daemon.ui_app`, the TCP listener a
browser needs. Phase 4 replaces the browser with a native Qt app that can dial
the **Unix socket** directly, so the same handlers are now mounted on the hook
app too (:mod:`fleetview.daemon.app`). While both listeners exist, one
implementation serves both. When the TCP listener is retired, these stay.

Every route here is read-only, and everything it sends is redacted (item 7:
the view is what gets screenshotted, whichever program draws it).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response
from starlette.datastructures import State

from fleetview.redact import StreamRedactor, redact_bytes, redact_obj
from fleetview.spawn.cap import cap_health
from fleetview.terminal.paths import (
    UnsafeAgentIdError,
    agent_log_dir,
    agent_slug,
    list_segments,
    read_from,
    seek_back,
)

#: How often a pane WebSocket looks for new bytes.
#:
#: The pane follows the *file*, not the bus, and that is a decision rather than
#: an oversight. The writer is itself a bus subscriber, so the file lags the
#: bus by an unbounded-in-principle amount -- which means no ordering of
#: "subscribe, then replay from disk" can close the seam between them: bytes
#: published just before the subscribe may not be on disk when the replay reads
#: it, and they are in neither stream. Following one source has no seam at all,
#: reuses the read path `fleetview terminal tail` already proves, and keeps the
#: file authoritative exactly as §2.5 intends. The cost is this much latency on
#: pane bytes, which no gate measures -- §7's <100 ms budget is node *state*.
TERMINAL_POLL_MS = 100
#: Flush a held possible-token fragment after this many quiet polls (~300 ms).
REDACT_IDLE_FLUSH_POLLS = 3

class WebSocketRegistry:
    """Every live UI socket, so shutdown can close them deliberately.

    Ordering matters at teardown: these close *before* the terminal supervisor
    stops, so a connected pane sees `terminal.tap.closed` arrive rather than
    its socket vanishing underneath it. See the lifespan in
    :mod:`fleetview.daemon.server`.
    """

    def __init__(self) -> None:
        self._sockets: set[WebSocket] = set()

    def add(self, socket: WebSocket) -> None:
        self._sockets.add(socket)

    def discard(self, socket: WebSocket) -> None:
        self._sockets.discard(socket)

    @property
    def count(self) -> int:
        return len(self._sockets)

    async def close_all(self) -> None:
        for socket in list(self._sockets):
            with contextlib.suppress(Exception):
                await socket.close(code=1001)
        self._sockets.clear()



async def fleet_health(state: State, settings, clients: WebSocketRegistry) -> dict[str, Any]:
    """The health body both listeners report."""
    fleet = getattr(state, "projection", None)
    live = fleet.fleet.agent_count if fleet else 0
    override = fleet.fleet.cap_override if fleet else None
    return {
        "status": "ok",
        "runId": state.run_id,
        "events": await state.store.count(),
        **cap_health(settings),
        # Over the cap is only legitimate under an acknowledged override;
        # both facts are reported so neither has to be inferred.
        "overCap": live > settings.max_concurrent_active_agents,
        "capOverride": override.model_dump(by_alias=True, mode="json") if override else None,
        "pending": state.store.pending,
        "terminals": state.terminals.count,
        "agents": live,
        "uiClients": clients.count,
    }


def add_read_routes(app: FastAPI, *, state_of: Callable[[Any], State]) -> None:
    """Mount the read routes. ``state_of(request_or_socket)`` returns the
    object holding the daemon's resources (store, bus, projection, chunks);
    ``app.state.settings`` and ``app.state.clients`` must be set."""

    def _state(conn) -> State:
        return state_of(conn)

    def _slug(agent_id: str) -> str:
        try:
            return agent_slug(agent_id)
        except UnsafeAgentIdError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/v1/agents")
    async def agents(request: Request) -> dict[str, Any]:
        """The canvas, from memory. §4.1 tier 3: the DB is never the render path."""
        fleet = getattr(_state(request), "projection", None)
        if fleet is None:
            raise HTTPException(status_code=503, detail="projection is not running")
        return redact_obj(fleet.fleet.snapshot().model_dump(by_alias=True, mode="json"))

    @app.get("/v1/events")
    async def events(
        request: Request,
        run: str | None = Query(None),
        agent: str | None = Query(None),
        type: str | None = Query(None),
        grep: str | None = Query(None),
        after_id: str | None = Query(None, alias="afterId"),
        limit: int = Query(200, ge=1, le=5000),
        newest: bool = Query(True),
    ) -> list[dict[str, Any]]:
        found = await _state(request).store.fetch(
            run_id=run, agent_id=agent, event_type=type, grep=grep,
            after_id=after_id, limit=limit, newest=newest,
        )
        # The raw-payload drawer reads providerMetadata.raw from here: the
        # vendor's verbatim hook JSON, tool inputs and outputs included.
        return [redact_obj(event.to_wire()) for event in found]

    @app.get("/v1/terminals/{agent_id}/history")
    async def history(
        request: Request,
        agent_id: str,
        bytes_: int = Query(65536, alias="bytes", ge=0, le=8 * 1024 * 1024),
        since: str | None = Query(None),
    ) -> Response:
        """Raw ANSI, for xterm.js to replay, with known secret shapes scrubbed.

        Deliberately not stripped: the CLI's escape-sequence filter exists so a
        human can grep a log, and handing a terminal emulator the same output
        would strip exactly the bytes it is built to render. Redaction is a
        different matter (:mod:`fleetview.redact`): the read can start mid-token,
        so the bytes just before it are scanned too.
        """
        agent = _slug(agent_id)
        state = _state(request)
        segments = list_segments(agent_log_dir(request.app.state.settings, agent))
        if not segments:
            return Response(content=b"", media_type="application/octet-stream")

        if since is not None and state.chunks is not None:
            try:
                start = datetime.fromisoformat(since)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"bad since: {since!r}") from exc
            rows = await state.chunks.fetch(agent, since=start, limit=1)
            position = (Path(rows[0].path), rows[0].byte_offset) if rows else (segments[0], 0)
        else:
            position = seek_back(segments, bytes_)

        payload = await asyncio.to_thread(read_from, segments, position[0], position[1])
        before = await asyncio.to_thread(_lookbehind, position[0], position[1])
        return Response(content=redact_bytes(payload, lookbehind=before),
                        media_type="application/octet-stream")

    # --- the live feed -----------------------------------------------------

    @app.websocket("/ws/live")
    async def live(websocket: WebSocket) -> None:
        state = _state(websocket)
        bus = state.bus
        fleet = getattr(state, "projection", None)
        if bus is None or fleet is None:
            await websocket.close(code=1011)
            return

        await websocket.accept()
        registry = websocket.app.state.clients
        registry.add(websocket)
        depth = websocket.app.state.settings.ui_bus_queue_size

        events_sub = bus.subscribe("events", maxsize=depth)
        fleet_sub = bus.subscribe("projection", maxsize=depth)
        sink: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=depth)
        tasks = [
            asyncio.create_task(_pump(events_sub, sink, _wrap_event)),
            asyncio.create_task(_pump(fleet_sub, sink, _wrap_snapshot)),
        ]
        gone = asyncio.create_task(_until_disconnect(websocket))
        tasks.append(gone)
        try:
            await websocket.send_json(_wrap_snapshot(fleet.fleet.snapshot()))
            while True:
                # Race the next frame against the client leaving. Waiting on
                # the queue alone, a quiet fleet would keep this handler (and
                # its two bus subscriptions) alive after the client was gone.
                nxt = asyncio.ensure_future(sink.get())
                done, _ = await asyncio.wait({nxt, gone}, return_when=asyncio.FIRST_COMPLETED)
                if gone in done:
                    nxt.cancel()
                    break
                await websocket.send_json(nxt.result())
        except (WebSocketDisconnect, RuntimeError, ConnectionError):
            pass
        finally:
            # `Subscription.close()` only sets a flag; it does not wake a task
            # blocked in `queue.get()`. Unsubscribing without cancelling would
            # leave both pumps alive forever, and every leaked subscription is
            # permanent work on the ingest fan-out.
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            bus.unsubscribe(events_sub)
            bus.unsubscribe(fleet_sub)
            registry.discard(websocket)

    @app.websocket("/ws/terminal/{agent_id}")
    async def terminal(websocket: WebSocket, agent_id: str) -> None:
        try:
            agent = agent_slug(agent_id)
        except UnsafeAgentIdError:
            await websocket.close(code=1008)
            return

        await websocket.accept()
        registry = websocket.app.state.clients
        registry.add(websocket)
        settings = websocket.app.state.settings
        directory = agent_log_dir(settings, agent)
        # One redactor per socket, for its whole life: a token split across
        # two reads is held back and caught on the next one (item 7).
        redactor = StreamRedactor()
        idle_polls = 0

        async def send(data: bytes) -> None:
            if data:
                await websocket.send_bytes(data)

        gone = asyncio.create_task(_until_disconnect(websocket))
        try:
            segments = await asyncio.to_thread(list_segments, directory)
            if segments:
                start, offset = seek_back(segments, 65536)
                backlog = await asyncio.to_thread(read_from, segments, start, offset)
                redactor = StreamRedactor(
                    lookbehind=await asyncio.to_thread(_lookbehind, start, offset)
                )
                if backlog:
                    await send(redactor.feed(backlog))
                current, cursor = segments[-1], segments[-1].stat().st_size
            else:
                current, cursor = None, 0

            while True:
                # Sleep *or* notice the client left, whichever is first. An
                # idle pane never sends, so a send failing can't be relied on to
                # end this loop: without this, every closed pane left a poller
                # running forever and a shutdown waited on it (Phase 4, F26).
                await asyncio.wait({gone}, timeout=TERMINAL_POLL_MS / 1000.0)
                if gone.done():
                    break
                live_segments = await asyncio.to_thread(list_segments, directory)
                grew = False
                if live_segments:
                    if current is None:
                        current, cursor = live_segments[0], 0
                    if live_segments[-1] != current:
                        # Re-listed every pass because the writer may have
                        # rotated underneath us; following only the file we
                        # opened would go quiet at the rotation while the
                        # agent kept talking.
                        tail = await asyncio.to_thread(_read_at, current, cursor)
                        if tail:
                            await send(redactor.feed(tail))
                            grew = True
                        current, cursor = live_segments[-1], 0
                    size = current.stat().st_size
                    if size > cursor:
                        chunk = await asyncio.to_thread(_read_at, current, cursor)
                        if chunk:
                            await send(redactor.feed(chunk))
                            grew = True
                        cursor = size
                # An idle agent whose last output ended on a possible token
                # start (`sk`, `-----BEG`…) would otherwise sit one fragment
                # short on screen until it printed again.
                idle_polls = 0 if grew else idle_polls + 1
                if redactor.pending and idle_polls >= REDACT_IDLE_FLUSH_POLLS:
                    await send(redactor.flush())
        except (WebSocketDisconnect, RuntimeError, ConnectionError, OSError):
            pass
        finally:
            if not gone.done():
                with contextlib.suppress(Exception):
                    await send(redactor.flush())
            gone.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await gone
            registry.discard(websocket)


def _lookbehind(path: Path, offset: int, size: int = StreamRedactor.CONTEXT) -> bytes:
    """The raw bytes just before a read's start point, for redaction context
    only. Never sent anywhere."""
    if offset <= 0:
        return b""
    with open(path, "rb") as handle:
        handle.seek(max(0, offset - size))
        return handle.read(min(size, offset))


def _read_at(path: Path, offset: int) -> bytes:
    with open(path, "rb") as handle:
        handle.seek(offset)
        return handle.read()


def _wrap_event(item: Any) -> dict[str, Any]:
    return {"type": "event", "event": redact_obj(item.to_wire())}


def _wrap_snapshot(item: Any) -> dict[str, Any]:
    return {"type": "snapshot",
            "snapshot": redact_obj(item.model_dump(by_alias=True, mode="json"))}


async def _until_disconnect(websocket: WebSocket) -> None:
    """Return when the client goes away. These sockets are send-only, so
    anything the client sends is read and ignored."""
    with contextlib.suppress(Exception):
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                return


async def _pump(subscription, sink: asyncio.Queue, wrap) -> None:
    """Merge one subscription into the socket's single send queue.

    Blocking on a full ``sink`` is the intended backpressure: it stalls this
    pump, the subscription's own queue then fills, and the *bus* drops its
    oldest item. That is the designed failure mode -- a UI that cannot keep up
    falls behind and recovers, and never pushes back toward a hook shim.
    """
    while True:
        _topic, item = await subscription.queue.get()
        with contextlib.suppress(Exception):
            await sink.put(wrap(item))
