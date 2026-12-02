"""Workspace-trust detection (§5.3), against a real captured dialog.

The fixture is the screen live run 1 recorded on 2026-11-30 from Claude Code
2.1.332 (`docs/PHASE_3.md`). If a CLI update rewords the dialog, the fixture
tests here still pass and the detector silently misses in production -- so
re-capture and replace the fixture when the CLI changes; do not edit markers
to match a guess.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import os
import re
import shutil
from functools import partial
from pathlib import Path

import pytest

from fleetview.config import Settings
from fleetview.daemon import trust_watch
from fleetview.daemon.trust_watch import TrustWatcher
from fleetview.projection.fleet import FleetProjection
from fleetview.schema.events import AgentState, EventType, FleetViewEvent
from fleetview.spawn.trust import TRUST_DIALOG_MARKERS, is_trust_dialog

FIXTURES = Path(__file__).parent / "fixtures" / "trust_dialog"
PLAIN = (FIXTURES / "claude-pane.txt").read_text()
STYLED = (FIXTURES / "claude-pane.ansi").read_text()

#: What Claude's ready screen looks like with no dialog -- written by hand,
#: so it is only a negative control, not a pinned capture.
READY_SCREEN = """\
 ✻ Welcome to Claude Code!
   /help for help, /status for your current setup
   cwd: /tmp/fv-smoke-cwd-xyz

 > Try "write a test for <filepath>"
"""


# --- the detector ------------------------------------------------------------


def test_the_fixture_is_a_real_capture_with_no_exit_preselected():
    """Phase 0 F1, re-confirmed by the capture itself."""
    assert "❯ No, exit" in PLAIN


def test_the_captured_dialog_is_detected():
    assert is_trust_dialog(PLAIN)


def test_the_styled_capture_is_detected_through_escape_sequences():
    assert "\x1b[" in STYLED, "the .ansi fixture should carry SGR sequences"
    assert is_trust_dialog(STYLED)


def test_detection_survives_rewrapping_at_a_narrower_pane():
    narrow = "\n".join(re.findall(r".{1,40}(?:\s|$)", PLAIN.replace("\n", " ")))
    assert is_trust_dialog(narrow)


def test_every_marker_is_present_in_the_fixture():
    for marker in TRUST_DIALOG_MARKERS:
        assert marker in PLAIN, marker


@pytest.mark.parametrize("screen", [
    "",
    READY_SCREEN,
    # An agent *talking about* trust must not be parked.
    "I added the folder to the list of trusted folders. Do you trust this folder?",
    "> Yes, I trust this folder\n",
])
def test_ordinary_screens_are_not_the_dialog(screen):
    assert not is_trust_dialog(screen)


# --- the watcher ---------------------------------------------------------------


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class Sink:
    def __init__(self):
        self.events: list[FleetViewEvent] = []

    def append(self, event):
        self.events.append(event)

    @property
    def statuses(self):
        return [str(e.payload["status"]) for e in self.events]


def make_watcher(screens: dict[str, str], agents: dict[str, str] | None = None, **settings):
    sink, clock = Sink(), Clock()
    registry = agents if agents is not None else {"w1": "fv-w1"}
    watcher = TrustWatcher(
        Settings(**settings), events=sink, run_id="run-1",
        list_agents=lambda: dict(registry),
        read_screen=lambda session: screens.get(session, ""),
        clock=clock,
    )
    return watcher, sink, clock, registry


async def test_the_dialog_sets_waiting_on_workspace_trust_once():
    screens = {"fv-w1": PLAIN}
    watcher, sink, _clock, _ = make_watcher(screens)
    await watcher.scan()
    await watcher.scan()
    assert sink.statuses == [AgentState.WAITING_ON_WORKSPACE_TRUST]
    event = sink.events[0]
    assert event.event_type is EventType.TERMINAL_STATUS_CHANGED
    assert event.agent_id == "w1"
    assert event.channel == "terminal"
    assert event.payload["tmux_session"] == "fv-w1"


async def test_answering_the_dialog_clears_it_and_stops_scanning():
    screens = {"fv-w1": PLAIN}
    watcher, sink, _clock, _ = make_watcher(screens)
    await watcher.scan()
    screens["fv-w1"] = READY_SCREEN
    await watcher.scan()
    assert sink.statuses == [AgentState.WAITING_ON_WORKSPACE_TRUST, AgentState.IDLE]
    assert sink.events[1].payload["workspace_trust_cleared"] is True

    screens["fv-w1"] = PLAIN  # stale text later on must not re-park it
    await watcher.scan()
    assert len(sink.events) == 2


async def test_an_agent_is_only_scanned_inside_its_startup_window():
    screens = {"fv-w1": READY_SCREEN}
    watcher, sink, clock, _ = make_watcher(screens, trust_scan_window_s=120)
    await watcher.scan()
    clock.now = 121
    screens["fv-w1"] = PLAIN
    await watcher.scan()
    assert sink.events == []


async def test_a_dialog_that_stays_up_is_watched_past_the_window():
    screens = {"fv-w1": PLAIN}
    watcher, sink, clock, _ = make_watcher(screens, trust_scan_window_s=120)
    await watcher.scan()
    clock.now = 600
    screens["fv-w1"] = READY_SCREEN
    await watcher.scan()
    assert sink.statuses == [AgentState.WAITING_ON_WORKSPACE_TRUST, AgentState.IDLE]


async def test_an_agent_that_exits_at_the_dialog_is_forgotten_not_cleared():
    """'No, exit' ends the session: the agent leaves the registry, and that is
    not the same as the dialog being answered Yes."""
    screens = {"fv-w1": PLAIN}
    watcher, sink, _clock, registry = make_watcher(screens)
    await watcher.scan()
    registry.clear()
    await watcher.scan()
    assert sink.statuses == [AgentState.WAITING_ON_WORKSPACE_TRUST]


async def test_a_respawn_under_the_same_id_is_watched_again():
    screens = {"fv-w1": PLAIN, "fv-w1b": PLAIN}
    watcher, sink, _clock, registry = make_watcher(screens)
    await watcher.scan()
    screens["fv-w1"] = READY_SCREEN
    await watcher.scan()
    registry["w1"] = "fv-w1b"
    await watcher.scan()
    assert sink.statuses[-1] == AgentState.WAITING_ON_WORKSPACE_TRUST


async def test_a_failing_screen_read_is_skipped():
    def boom(session):
        raise RuntimeError("tmux went away")

    sink = Sink()
    watcher = TrustWatcher(Settings(), events=sink, run_id="r",
                           list_agents=lambda: {"w1": "fv-w1"}, read_screen=boom)
    await watcher.scan()
    assert sink.events == []


# --- no input, ever ----------------------------------------------------------------


def test_the_watcher_issues_capture_pane_and_nothing_else(monkeypatch):
    """The real screen reader, against a fake libtmux: the only tmux command
    it may run is capture-pane, on the visible screen (no -S scrollback)."""
    issued: list[tuple] = []

    class Pane:
        def cmd(self, *args):
            issued.append(args)
            return type("R", (), {"stdout": PLAIN.splitlines()})()

    class Session:
        active_window = type("W", (), {"active_pane": Pane()})()

    class Sessions:
        def get(self, **kw):
            return Session()

    class Server:
        sessions = Sessions()

    import libtmux
    monkeypatch.setattr(libtmux, "Server", lambda *a, **k: Server())
    assert is_trust_dialog(trust_watch._read_screen("fv-w1"))
    assert issued == [("capture-pane", "-p")]


@pytest.mark.parametrize("module", [
    "src/fleetview/daemon/trust_watch.py",
    "src/fleetview/spawn/trust.py",
])
def test_no_trust_code_path_can_send_keys(module):
    """Static, and deliberately blunt: neither module may contain a call that
    types into a pane. `send_prompt` refusing at the dialog is tested in
    test_live_guard.py; this keeps the detector from growing a 'helpful' Enter."""
    root = Path(__file__).resolve().parents[1]
    tree = ast.parse((root / module).read_text())
    strings = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert "send-keys" not in strings
    assert not {"send_keys", "send_prompt", "paste_buffer"} & names


def test_detection_never_reads_claudes_config():
    root = Path(__file__).resolve().parents[1]
    for module in ("src/fleetview/daemon/trust_watch.py", "src/fleetview/spawn/trust.py"):
        source = (root / module).read_text()
        code = "\n".join(l for l in source.splitlines() if not l.lstrip().startswith(("#", '"')))
        assert ".claude.json" not in code and "~/.claude" not in code


# --- the projection ---------------------------------------------------------------


def _ev(kind, **payload):
    return FleetViewEvent(run_id="r", agent_id="w1", channel="terminal",
                          event_type=kind, payload=payload)


def test_the_projection_parks_then_releases_on_session_start():
    projection = FleetProjection(settings=Settings())
    projection.apply(_ev(EventType.TERMINAL_STATUS_CHANGED,
                         status=AgentState.WAITING_ON_WORKSPACE_TRUST))
    assert projection.agent("w1").state is AgentState.WAITING_ON_WORKSPACE_TRUST
    projection.apply(_ev(EventType.AGENT_READY))
    assert projection.agent("w1").state is AgentState.IDLE


def test_the_projection_releases_on_the_cleared_event_without_hooks():
    projection = FleetProjection(settings=Settings())
    projection.apply(_ev(EventType.TERMINAL_STATUS_CHANGED,
                         status=AgentState.WAITING_ON_WORKSPACE_TRUST))
    projection.apply(_ev(EventType.TERMINAL_STATUS_CHANGED, status=AgentState.IDLE,
                         workspace_trust_cleared=True))
    assert projection.agent("w1").state is AgentState.IDLE


needs_tmux = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is not installed")


@needs_tmux
async def test_against_real_tmux_the_watcher_sees_the_rendered_dialog(tmp_path):
    """The captured dialog, printed into a real pane, found through the real
    registry and the real screen reader. No input is sent to the pane."""
    import libtmux

    from fleetview.spawn.tmux import find_agent_sessions

    server = libtmux.Server(socket_name=f"fleetview-trust-test-{os.getpid()}")
    fixture = FIXTURES / "claude-pane.txt"
    try:
        server.new_session(
            session_name="fv-trust", attach=False, x=220, y=50,
            window_command=f"sh -c 'cat {fixture}; sleep 30'",
            environment={"FLEETVIEW_AGENT_ID": "w-real"},
        )
        sink = Sink()
        watcher = TrustWatcher(
            Settings(), events=sink, run_id="r",
            list_agents=lambda: find_agent_sessions(server),
            read_screen=partial(trust_watch._read_screen, server=server),
        )
        for _ in range(20):
            await watcher.scan()
            if sink.events:
                break
            await asyncio.sleep(0.1)
        assert sink.statuses == [AgentState.WAITING_ON_WORKSPACE_TRUST]
        assert sink.events[0].agent_id == "w-real"
    finally:
        with contextlib.suppress(Exception):
            server.kill()
