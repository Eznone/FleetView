"""The app's connection to the daemon: its Unix socket, never TCP.

A `QThread` running its own asyncio loop holds `/ws/live` open and turns each
frame into a Qt signal, which Qt delivers on the GUI thread. Nothing here
touches a widget.

If the daemon isn't running, the link says `offline` and tries again every
couple of seconds. That is reconnecting to FleetView's *own* local daemon,
which is unrelated to §8.5 requirement 2 (no retrying through a provider's
rate limit): nothing here talks to a model or a provider.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from fleetview.hook.shim import post_json

RECONNECT_SECONDS = 2.0


class DaemonLink(QThread):
    snapshot = Signal(dict)
    event = Signal(dict)
    history = Signal(list)
    connection = Signal(str)  # "connecting" | "live" | "offline"

    def __init__(self, socket_path: Path | str, parent=None) -> None:
        super().__init__(parent)
        self._socket = str(socket_path)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._stopping = False

    @property
    def socket_path(self) -> str:
        return self._socket

    def run(self) -> None:  # runs on the worker thread
        self._loop = asyncio.new_event_loop()
        try:
            self._task = self._loop.create_task(self._main())
            with contextlib.suppress(asyncio.CancelledError):
                self._loop.run_until_complete(self._task)
        finally:
            self._loop.close()

    def stop(self) -> None:
        """Called from the GUI thread. Returns once the thread has finished."""
        self._stopping = True
        if self._loop is not None and self._task is not None:
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._task.cancel)
        self.wait(5000)

    async def _main(self) -> None:
        from websockets.asyncio.client import unix_connect

        while not self._stopping:
            self.connection.emit("connecting")
            try:
                async with unix_connect(self._socket, "ws://fleetview/ws/live") as ws:
                    self.connection.emit("live")
                    recent = await asyncio.to_thread(
                        post_json, {}, self._socket,
                        endpoint="/v1/events?limit=400&newest=true", method="GET",
                    )
                    if isinstance(recent, list):
                        self.history.emit(recent)
                    async for raw in ws:
                        if self._stopping:
                            # Nothing may reach a window that is closing.
                            break
                        frame = json.loads(raw)
                        if frame.get("type") == "snapshot":
                            self.snapshot.emit(frame["snapshot"])
                        elif frame.get("type") == "event":
                            self.event.emit(frame["event"])
            except asyncio.CancelledError:
                raise
            except Exception:
                pass  # down, refused, or dropped: say so, then try again
            if self._stopping:
                break
            self.connection.emit("offline")
            await asyncio.sleep(RECONNECT_SECONDS)
