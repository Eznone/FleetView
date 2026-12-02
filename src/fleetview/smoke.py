"""The live smoke run: one real Claude worker, one prompt, hooks observed.

Every live run spends the operator's real subscription window, so this module
is built to be **deliberate, single and cheap**:

- It refuses to do anything unless ``FLEETVIEW_LIVE=1`` (:func:`require_live`).
  The only sanctioned entry point is ``pytest -m live``, and the ``live``
  marker is deselected by default, so a routine ``pytest`` never reaches it.
- The model is always passed explicitly. Nothing here defaults one.
- Exactly one prompt is sent, and it is **never retried** -- not on a timeout,
  not on a quota wall (§8.5 requirement 2). A failed run reports and stops.

It runs against an **isolated daemon** in its own short ``FLEETVIEW_HOME``,
with the UI and terminal capture switched off. Capture is off for a reason that
is not obvious: a second daemon's tap reconcile would ``pipe-pane -O`` every
FleetView agent on the tmux server, *closing the operator's own daemon's
pipes* on agents it does not own. Pane text comes from ``capture-pane``
instead.

The spawn goes through the real ``fleetview spike``, so the concurrency cap
(item 1) applies to the smoke run like anything else.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from fleetview.config import Settings
from fleetview.schema.events import AgentState, EventType, FleetViewEvent

LIVE_ENV = "FLEETVIEW_LIVE"

#: Short and inert. The answer is one word, so the turn costs as little as a
#: turn can, and it asks for no tool use.
DEFAULT_PROMPT = "Reply with exactly one word: pong. Do not use any tools."

#: Broad on purpose, same reasoning as `spawn.tmux._TRUST_GUARD_RE`: the smoke
#: run only uses it to decide "capture this screen and wait for the operator".
_TRUST_HINT_RE = re.compile(r"\btrust", re.IGNORECASE)


class LiveRunRefused(RuntimeError):
    """The live guard said no. Nothing was spawned."""


def require_live(environ: dict[str, str] | None = None) -> None:
    """Refuse unless the operator has opted in for this invocation."""
    env = os.environ if environ is None else environ
    if env.get(LIVE_ENV) != "1":
        raise LiveRunRefused(
            f"live runs spend the operator's subscription window; set {LIVE_ENV}=1 to "
            f"opt in for this one invocation (got {env.get(LIVE_ENV)!r})"
        )


@dataclass
class SmokeSummary:
    """What the run observed. Printed as JSON and written beside the store."""

    model: str
    agent_id: str
    cwd: str
    home: str
    claude_version: str = ""
    spawned: bool = False
    trust_dialog_seen: bool = False
    trust_capture: str | None = None
    final_screen: str | None = None
    #: Item 3, live: did the daemon's trust watcher put the agent into
    #: `waiting_on_workspace_trust`, and take it out again once answered?
    trust_state_emitted: bool = False
    trust_cleared_emitted: bool = False
    session_started: bool = False
    prompt_landed: bool = False
    stopped: bool = False
    #: From the hook events, not the pane: each `Stop` closes one model turn.
    model_turns: int = 0
    prompts_submitted: int = 0
    tool_calls: int = 0
    #: Claude Code's own internal subagents (CONTEXT finding 2), counted apart.
    internal_subagent_stops: int = 0
    last_assistant_message: str | None = None
    event_types: list[str] = field(default_factory=list)
    seconds: dict[str, float] = field(default_factory=dict)
    error: str | None = None

    @property
    def passed(self) -> bool:
        return self.spawned and self.session_started and self.prompt_landed and self.stopped

    def to_json(self) -> str:
        return json.dumps({**asdict(self), "passed": self.passed}, indent=2)


def count_turns(events: list[FleetViewEvent], summary: SmokeSummary) -> None:
    """Fill the counters from the hook events. Pure, so it is tested offline."""
    summary.event_types = [e.event_type.value for e in events]
    summary.prompts_submitted = sum(e.event_type is EventType.TASK_STARTED for e in events)
    summary.tool_calls = sum(e.event_type is EventType.TOOL_REQUESTED for e in events)
    summary.internal_subagent_stops = sum(e.event_type is EventType.TASK_COMPLETED for e in events)
    statuses = [e.payload for e in events if e.event_type is EventType.TERMINAL_STATUS_CHANGED]
    summary.trust_state_emitted = any(
        str(p.get("status")) == AgentState.WAITING_ON_WORKSPACE_TRUST for p in statuses)
    summary.trust_cleared_emitted = any(p.get("workspace_trust_cleared") for p in statuses)
    stops = [e for e in events if _is_stop(e)]
    summary.model_turns = len(stops)
    if stops and stops[-1].payload.get("last_assistant_message"):
        summary.last_assistant_message = str(stops[-1].payload["last_assistant_message"])


def _is_stop(event: FleetViewEvent) -> bool:
    """A `Stop` hook, not any idle status: an idle `Notification` also becomes
    `terminal.status_changed` (CONTEXT finding 3) and is not a turn."""
    meta = event.provider_metadata or {}
    return (
        event.event_type is EventType.TERMINAL_STATUS_CHANGED
        and meta.get("hookEventName") == "Stop"
    )


async def run_smoke(
    model: str,
    *,
    prompt: str = DEFAULT_PROMPT,
    ready_timeout: float = 300.0,
    landed_timeout: float = 30.0,
    stop_timeout: float = 180.0,
    cwd: Path | str | None = None,
    runs_dir: Path | str | None = None,
    environ: dict[str, str] | None = None,
) -> SmokeSummary:
    """Spawn, prompt once, observe, tear down. Never retries anything.

    ``cwd`` is for a directory the operator has *already* trusted, by running
    `claude` there once themselves. Then the run meets no dialog and needs
    nobody at the terminal. Unset, a fresh scratch directory is used and the
    operator must answer the dialog inside ``ready_timeout``. Live runs 1 and 2
    both timed out waiting on exactly that.

    ``runs_dir`` is where each run's private daemon home (event store, hook
    settings, captures, summary) is kept. Unset, it is a fresh ``/tmp`` dir.
    """
    require_live(environ)
    if not model:
        raise LiveRunRefused("a model must be named explicitly; none is defaulted")
    if cwd is not None:
        cwd = Path(cwd).expanduser().resolve()
        if not cwd.is_dir():
            raise LiveRunRefused(f"FLEETVIEW_LIVE_CWD is not a directory: {cwd}")

    import libtmux

    from fleetview.spawn.tmux import send_prompt
    from fleetview.store import EventStore, connect

    # Short paths: the socket must stay under 107 bytes (CONTEXT, setup list).
    if runs_dir is not None:
        Path(runs_dir).mkdir(parents=True, exist_ok=True)
        home = Path(tempfile.mkdtemp(prefix="fv-smoke-", dir=runs_dir))
    else:
        home = Path(tempfile.mkdtemp(prefix="fv-smoke-"))
    if cwd is None:
        cwd = Path(tempfile.mkdtemp(prefix="fv-smoke-cwd-"))
    agent_id = f"fv-smoke-{secrets.token_hex(3)}"
    summary = SmokeSummary(model=model, agent_id=agent_id, cwd=str(cwd), home=str(home))
    started = time.monotonic()

    def mark(name: str) -> None:
        summary.seconds[name] = round(time.monotonic() - started, 2)

    env = {
        **os.environ,
        "FLEETVIEW_HOME": str(home),
        "FLEETVIEW_UI": "0",
        "FLEETVIEW_TERMINAL_CAPTURE": "0",
    }
    summary.claude_version = _claude_version()

    daemon = subprocess.Popen(
        [sys.executable, "-m", "fleetview.cli", "daemon"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    server = libtmux.Server()
    conn = None
    session = None
    try:
        settings = Settings(home=home)
        if not await _wait_for(lambda: settings.socket_path.exists(), 15.0):
            raise RuntimeError("isolated daemon did not open its socket within 15 s")
        mark("daemon_up")

        spike = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "fleetview.cli", "spike", "claude",
             "--cwd", str(cwd), "--hooks", "--model", model, "--name", agent_id],
            env=env, capture_output=True, text=True,
        )
        if spike.returncode != 0:
            raise RuntimeError(f"spike refused or failed:\n{spike.stdout}{spike.stderr}")
        summary.spawned = True
        mark("spawned")

        conn = await connect(settings.db_path)
        store = EventStore(conn, settings=settings)

        async def events() -> list[FleetViewEvent]:
            return await store.fetch(agent_id=agent_id, limit=1000)

        session = await asyncio.to_thread(server.sessions.get, session_name=agent_id)

        # --- wait for a ready, trust-free pane. Never type into the dialog. ---
        deadline = time.monotonic() + ready_timeout
        while time.monotonic() < deadline:
            screen = await asyncio.to_thread(_screen, session)
            if _TRUST_HINT_RE.search(screen):
                if not summary.trust_dialog_seen:
                    summary.trust_dialog_seen = True
                    summary.trust_capture = await asyncio.to_thread(
                        _save_capture, session, home / "captures"
                    )
                    mark("trust_dialog")
                    print(
                        f"\n  [smoke] workspace trust dialog in {cwd}. FleetView sends it no "
                        f"input (its default is 'No, exit').\n"
                        f"          Answer it yourself:  tmux attach -t {agent_id}\n"
                        f"          then detach (Ctrl-b d). Waiting up to {int(ready_timeout)} s.\n"
                        f"          Screen saved to {summary.trust_capture}\n",
                        flush=True,
                    )
            elif any(e.event_type is EventType.AGENT_READY for e in await events()):
                summary.session_started = True
                break
            await asyncio.sleep(1.0)
        if not summary.session_started:
            raise RuntimeError(f"no SessionStart within {ready_timeout:.0f} s")
        mark("session_started")
        # Let the TUI finish painting its input box before typing into it.
        await asyncio.sleep(2.0)

        # --- one prompt, verified, never resent -----------------------------
        await asyncio.to_thread(send_prompt, session, prompt)
        mark("prompt_sent")

        def landed(evs: list[FleetViewEvent]) -> bool:
            return any(
                e.event_type is EventType.TASK_STARTED and prompt in str(e.payload.get("prompt", ""))
                for e in evs
            )

        if not await _wait_for_events(events, landed, landed_timeout):
            raise RuntimeError(
                f"prompt was sent but no UserPromptSubmit carried it within {landed_timeout:.0f} s "
                f"-- not resent (Phase 0 F2: 'sent' is not 'received')"
            )
        summary.prompt_landed = True
        mark("prompt_landed")

        if not await _wait_for_events(events, lambda evs: any(_is_stop(e) for e in evs),
                                      stop_timeout):
            raise RuntimeError(f"no Stop within {stop_timeout:.0f} s of the prompt")
        summary.stopped = True
        mark("stopped")
        # Let the group commit catch any trailing events before counting.
        await asyncio.sleep(0.5)
    except Exception as exc:  # reported, never retried
        summary.error = str(exc)
        # The first live run timed out with nothing to say *why* -- the pane
        # could have been still on the dialog or somewhere else entirely. A
        # failure now always leaves the last screen behind.
        with contextlib.suppress(Exception):
            if session is not None:
                final = await asyncio.to_thread(_screen, session)
                (home / "captures").mkdir(parents=True, exist_ok=True)
                (home / "captures" / "final-screen.txt").write_text(final)
                summary.final_screen = str(home / "captures" / "final-screen.txt")
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                count_turns(await EventStore(conn, settings=Settings(home=home)).fetch(
                    agent_id=agent_id, limit=1000), summary)
            await conn.close()
        with contextlib.suppress(Exception):
            await asyncio.to_thread(_kill_session, server, agent_id)
        daemon.send_signal(signal.SIGTERM)
        with contextlib.suppress(subprocess.TimeoutExpired):
            daemon.wait(timeout=10)
        if daemon.poll() is None:
            daemon.kill()
        mark("done")
        (home / "smoke-summary.json").write_text(summary.to_json())
    return summary


# --- helpers -----------------------------------------------------------------


async def _wait_for(predicate, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.2)
    return predicate()


async def _wait_for_events(fetch, predicate, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate(await fetch()):
            return True
        await asyncio.sleep(0.5)
    return predicate(await fetch())


def _screen(session) -> str:
    pane = session.active_window.active_pane
    return "\n".join(pane.cmd("capture-pane", "-p").stdout) if pane else ""


def _save_capture(session, directory: Path) -> str:
    """Plain text and with escapes (`-e`), for item 3 to pin as a fixture."""
    directory.mkdir(parents=True, exist_ok=True)
    pane = session.active_window.active_pane
    plain = "\n".join(pane.cmd("capture-pane", "-p").stdout)
    styled = "\n".join(pane.cmd("capture-pane", "-p", "-e").stdout)
    (directory / "trust-dialog.txt").write_text(plain)
    (directory / "trust-dialog.ansi").write_text(styled)
    return str(directory / "trust-dialog.txt")


def _kill_session(server, name: str) -> None:
    if server.has_session(name):
        server.cmd("kill-session", "-t", name)


def _claude_version() -> str:
    """`claude --version` makes no model call."""
    binary = shutil.which("claude")
    if not binary:
        return ""
    with contextlib.suppress(Exception):
        out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=20)
        return out.stdout.strip()
    return ""
