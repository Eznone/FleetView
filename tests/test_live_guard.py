"""Routine runs stay free: nothing here, or anywhere in the default run,
starts a model. These tests prove the guard around the one test that does.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from fleetview import cli, smoke
from fleetview.schema.events import AgentState, EventType, FleetViewEvent
from fleetview.spawn import cap
from fleetview.spawn.tmux import PromptRefusedError, send_prompt

ROOT = Path(__file__).resolve().parents[1]


# --- the marker ----------------------------------------------------------------


def test_the_live_test_is_deselected_by_default():
    """Collect with the repo's own addopts, as a bare `pytest` would."""
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "tests/test_live_smoke.py"],
        cwd=ROOT, capture_output=True, text=True,
    )
    out = result.stdout + result.stderr
    assert "1 deselected" in out, out
    assert "test_live_smoke_one_worker_one_prompt" not in out.split("deselected")[0]


def test_the_live_marker_is_registered_and_excluded_in_addopts():
    text = (ROOT / "pyproject.toml").read_text()
    assert "not live" in text
    assert '"live:' in text


# --- the runtime guard ----------------------------------------------------------


@pytest.mark.parametrize("value", [None, "", "0", "true", "yes"])
def test_the_guard_refuses_without_fleetview_live_1(value):
    env = {} if value is None else {smoke.LIVE_ENV: value}
    with pytest.raises(smoke.LiveRunRefused):
        smoke.require_live(env)


def test_the_guard_admits_exactly_1():
    smoke.require_live({smoke.LIVE_ENV: "1"})


async def test_run_smoke_refuses_before_doing_anything(monkeypatch):
    """No daemon, no tmux, no subprocess of any kind without the opt-in."""
    def explode(*a, **k):
        raise AssertionError("the guard let a live run start")

    monkeypatch.setattr(smoke.subprocess, "Popen", explode)
    monkeypatch.setattr(smoke.subprocess, "run", explode)
    with pytest.raises(smoke.LiveRunRefused):
        await smoke.run_smoke("any-model", environ={})


async def test_run_smoke_refuses_without_a_named_model(monkeypatch):
    monkeypatch.setattr(smoke.subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("spawned without a model")))
    with pytest.raises(smoke.LiveRunRefused):
        await smoke.run_smoke("", environ={smoke.LIVE_ENV: "1"})


# --- `spike --model` -------------------------------------------------------------


@pytest.fixture
def recorded(monkeypatch, tmp_path):
    calls: list[list[str]] = []
    monkeypatch.setenv("FLEETVIEW_HOME", str(tmp_path / "fv"))
    monkeypatch.setattr(cli, "resolve_cli_binary", lambda provider: "/usr/bin/claude")
    monkeypatch.setattr(cli, "create_agent_session", lambda **kw: calls.append(kw["argv"]))
    monkeypatch.setattr(cli, "post_json", lambda *a, **k: None)
    monkeypatch.setattr(cap, "count_live_agents", lambda server=None: 0)
    return calls


def test_spike_passes_model_through(recorded, tmp_path):
    result = CliRunner().invoke(
        cli.app, ["spike", "claude", "--cwd", str(tmp_path), "--model", "some-model"])
    assert result.exit_code == 0, result.output
    argv = recorded[0]
    assert argv[argv.index("--model") + 1] == "some-model"


def test_spike_passes_no_model_by_default(recorded, tmp_path):
    """Routine spawns use the CLI's own default; nothing here picks a model."""
    result = CliRunner().invoke(cli.app, ["spike", "claude", "--cwd", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "--model" not in recorded[0]


# --- send_prompt: Phase 0 F1 and F2 ----------------------------------------------


class FakePane:
    def __init__(self, screen: str):
        self.screen = screen
        self.calls: list[tuple] = []

    def cmd(self, *args):
        self.calls.append(args)
        out = self.screen.splitlines() if args[0] == "capture-pane" else []
        return type("R", (), {"stdout": out})()


class FakeSession:
    name = "s1"

    def __init__(self, pane):
        self.active_window = type("W", (), {"active_pane": pane})()


def test_send_prompt_is_literal_then_pause_then_enter():
    pane = FakePane("> ")
    pauses: list[float] = []
    send_prompt(FakeSession(pane), "say pong", pause=3.0, sleep=pauses.append)
    sends = [c for c in pane.calls if c[0] == "send-keys"]
    assert sends == [("send-keys", "-l", "say pong"), ("send-keys", "Enter")]
    assert pauses == [3.0]


def test_send_prompt_refuses_at_a_trust_dialog():
    """Never type into it: its default is 'No, exit'."""
    pane = FakePane("Do you trust the files in this folder?\n> 1. Yes\n  2. No, exit")
    with pytest.raises(PromptRefusedError):
        send_prompt(FakeSession(pane), "say pong", sleep=lambda s: None)
    assert not [c for c in pane.calls if c[0] == "send-keys"]


@pytest.mark.parametrize("bad", ["", "two\nlines", "-flag"])
def test_send_prompt_refuses_malformed_text(bad):
    pane = FakePane("> ")
    with pytest.raises(PromptRefusedError):
        send_prompt(FakeSession(pane), bad, sleep=lambda s: None)
    assert not [c for c in pane.calls if c[0] == "send-keys"]


# --- turn counting ----------------------------------------------------------------


def _ev(kind, hook, **payload):
    return FleetViewEvent(run_id="r", agent_id="a", channel="hook", event_type=kind,
                          payload=payload, provider_metadata={"hookEventName": hook})


def test_turns_are_counted_from_stop_hooks_only():
    events = [
        _ev(EventType.AGENT_READY, "SessionStart"),
        _ev(EventType.TASK_STARTED, "UserPromptSubmit", prompt="say pong"),
        _ev(EventType.TASK_COMPLETED, "SubagentStop"),
        # An idle Notification also becomes status_changed; it is not a turn.
        _ev(EventType.TERMINAL_STATUS_CHANGED, "Notification", status=AgentState.IDLE),
        _ev(EventType.TERMINAL_STATUS_CHANGED, "Stop", status=AgentState.IDLE,
            last_assistant_message="pong"),
    ]
    summary = smoke.SmokeSummary(model="m", agent_id="a", cwd="/x", home="/y")
    smoke.count_turns(events, summary)
    assert summary.model_turns == 1
    assert summary.prompts_submitted == 1
    assert summary.internal_subagent_stops == 1
    assert summary.last_assistant_message == "pong"


async def test_run_smoke_refuses_a_live_cwd_that_is_not_a_directory(monkeypatch, tmp_path):
    monkeypatch.setattr(smoke.subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("spawned into a missing directory")))
    with pytest.raises(smoke.LiveRunRefused):
        await smoke.run_smoke("m", cwd=tmp_path / "nope", environ={smoke.LIVE_ENV: "1"})


def test_send_prompt_types_into_a_pane_that_merely_discusses_trust():
    """Item 4 narrowed the guard: an agent whose screen *talks about* trusted
    folders must still receive mail. Only the dialog's option is refused."""
    pane = FakePane("I checked which folders you trust and updated the config.\n> ")
    send_prompt(FakeSession(pane), "say pong", sleep=lambda s: None)
    assert ("send-keys", "-l", "say pong") in pane.calls


@pytest.mark.parametrize("screen", ["❯ No, exit", "  no,exit  ", "> NO,   EXIT"])
def test_send_prompt_refuses_any_screen_offering_no_exit(screen):
    pane = FakePane(screen)
    with pytest.raises(PromptRefusedError):
        send_prompt(FakeSession(pane), "say pong", sleep=lambda s: None)
    assert not [c for c in pane.calls if c[0] == "send-keys"]
