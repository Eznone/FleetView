"""Watching new agents' panes for the workspace-trust dialog (§5.3).

The dialog arrives before any hook fires, so without this an agent parked on
it is a node that never wakes and never says why. With it, the agent enters
`waiting_on_workspace_trust` -- a setup error the operator can act on.

**Read-only by construction.** The only tmux command this module issues is
``capture-pane``. It never sends input: the dialog's preselected answer is
"No, exit" (Phase 0 F1), so a keystroke here could kill the agent it is
trying to help. ``test_trust.py`` asserts the command set.

Scanning is bounded. The dialog only appears at startup, so each agent is
scanned for ``trust_scan_window_s`` after FleetView first sees it, and for as
long as the dialog is showing -- not forever. At the default cap of 3 that is
at most three ``capture-pane`` calls a second, each on a worker thread
(CONTEXT finding 8), and none on the ingest path.

Only the *visible* screen is read, never scrollback. After the operator
answers, the dialog's text can linger in the history; matching against that
would hold an agent in `waiting_on_workspace_trust` after it started work.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from fleetview.config import Settings
from fleetview.schema.events import AgentState, EventType, FleetViewEvent
from fleetview.spawn.trust import is_trust_dialog

log = logging.getLogger(__name__)


@dataclass
class _Track:
    session: str
    first_seen: float
    showing: bool = False
    done: bool = False


def _list_agents() -> dict[str, str]:
    from fleetview.spawn.tmux import find_agent_sessions

    return find_agent_sessions()


def _read_screen(session_name: str, server=None) -> str:
    """The visible screen of a session's active pane. ``capture-pane`` only."""
    import libtmux

    srv = server if server is not None else libtmux.Server()
    session = srv.sessions.get(session_name=session_name, default=None)
    if session is None:
        return ""
    pane = session.active_window.active_pane
    if pane is None:
        return ""
    return "\n".join(pane.cmd("capture-pane", "-p").stdout)


class TrustWatcher:
    """Emit `terminal.status_changed` when an agent's pane shows the dialog."""

    def __init__(
        self,
        settings: Settings,
        *,
        events,
        run_id: str,
        list_agents: Callable[[], dict[str, str]] = _list_agents,
        read_screen: Callable[[str], str] = _read_screen,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._events = events
        self._run_id = run_id
        self._list_agents = list_agents
        self._read_screen = read_screen
        self._clock = clock
        self._tracks: dict[str, _Track] = {}
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="trust-watch")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _run(self) -> None:
        interval = self._settings.trust_scan_interval_ms / 1000.0
        while True:
            try:
                await self.scan()
            except Exception:  # a tmux hiccup must not end the watch
                log.exception("trust scan failed")
            await asyncio.sleep(interval)

    async def scan(self) -> None:
        """One pass over the registry."""
        agents = await asyncio.to_thread(self._list_agents)
        now = self._clock()
        window = self._settings.trust_scan_window_s

        for gone in set(self._tracks) - set(agents):
            del self._tracks[gone]

        for agent_id, session in agents.items():
            track = self._tracks.get(agent_id)
            if track is None or track.session != session:
                # A new session under a known id is a respawn: a new startup,
                # so a new chance of meeting the dialog.
                track = self._tracks[agent_id] = _Track(session=session, first_seen=now)
            if track.done:
                continue
            if not track.showing and now - track.first_seen > window:
                track.done = True
                continue

            try:
                screen = await asyncio.to_thread(self._read_screen, session)
            except Exception:
                continue
            showing = is_trust_dialog(screen)

            if showing and not track.showing:
                self._emit(agent_id, session, AgentState.WAITING_ON_WORKSPACE_TRUST)
            elif track.showing and not showing:
                # Answered "Yes" and the session is still alive (a "No, exit"
                # ends the session, and the agent leaves the registry instead).
                # Emitted for agents spawned without hooks, which will never
                # send the `SessionStart` that would otherwise move them on.
                self._emit(agent_id, session, AgentState.IDLE, cleared=True)
                track.done = True
            track.showing = showing

    def _emit(self, agent_id: str, session: str, status: AgentState, *, cleared: bool = False) -> None:
        payload: dict = {"status": status, "tmux_session": session, "detected_from": "pane"}
        if cleared:
            payload["workspace_trust_cleared"] = True
        self._events.append(FleetViewEvent(
            run_id=self._run_id,
            agent_id=agent_id,
            channel="terminal",
            event_type=EventType.TERMINAL_STATUS_CHANGED,
            payload=payload,
        ))


class NullTrustWatcher:
    async def start(self) -> None: ...
    async def stop(self) -> None: ...
