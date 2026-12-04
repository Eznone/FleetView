"""Quota: park, never retry, never deliver to a parked agent (HANDOFF item 6).

§8.5 requirement 2: on `quota.exhausted` the agent parks in `rate_limited`
and waits. Nothing retries, nothing types at it, and it is not a fault.

These tests drive a *real* `FleetProjection` into item 4's real delivery
service, so the rule is proven across the seam between them rather than per
module. The quota *signature* -- what a real wall looks like in the pane -- is
deliberately absent: there is no capture yet, and inventing a regex would
produce a detector that is confidently wrong. See `docs/PHASE_3.md`.
"""

from __future__ import annotations

import pytest

from fleetview.config import Settings
from fleetview.mailbox import DeliveryService, MailboxService
from fleetview.projection.fleet import FleetProjection
from fleetview.schema.events import AgentState, EventType, FleetViewEvent
from fleetview.schema.messages import Message
from fleetview.store import MailboxStore, apply_schema, connect


def ev(kind, agent="w1", **payload):
    return FleetViewEvent(run_id="r", agent_id=agent, channel="hook", event_type=kind,
                          payload=payload)


class Sink:
    def __init__(self, projection):
        self.events = []
        self.projection = projection

    def append(self, event):
        # What the daemon does: the log, then the fold.
        self.events.append(event)
        self.projection.apply(event)


class Sender:
    def __init__(self):
        self.typed = []

    def deliver(self, agent_id, text):
        self.typed.append((agent_id, text))


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
async def world(tmp_path):
    conn = await connect(tmp_path / "q.db", synchronous="FULL")
    await apply_schema(conn)
    settings = Settings(inbox_stall_threshold_s=15.0)
    projection = FleetProjection(settings=settings)
    sink, sender, clock = Sink(projection), Sender(), Clock()
    store = MailboxStore(conn)
    mailbox = MailboxService(store, events=sink, run_id="r", settings=settings)
    delivery = DeliveryService(settings, store=store, events=sink, run_id="r",
                               agent_state=projection.agent, sender=sender, clock=clock)
    yield projection, mailbox, delivery, sender, sink, clock
    await conn.close()


def test_exhaustion_parks_and_recovery_restores_the_prior_state():
    fleet = FleetProjection(settings=Settings())
    fleet.apply(ev(EventType.AGENT_READY))
    fleet.apply(ev(EventType.TASK_STARTED, prompt="work"))
    fleet.apply(ev(EventType.QUOTA_EXHAUSTED, provider="claude"))
    assert fleet.agent("w1").state is AgentState.RATE_LIMITED
    # A second wall notice while parked must not overwrite what to return to.
    fleet.apply(ev(EventType.QUOTA_EXHAUSTED, provider="claude"))
    assert fleet.agent("w1").state_before_rate_limit is AgentState.RUNNING

    fleet.apply(ev(EventType.QUOTA_RECOVERED))
    assert fleet.agent("w1").state is AgentState.RUNNING
    assert fleet.agent("w1").state_before_rate_limit is None


def test_a_wall_hit_while_idle_recovers_to_idle():
    fleet = FleetProjection(settings=Settings())
    fleet.apply(ev(EventType.AGENT_READY))
    fleet.apply(ev(EventType.QUOTA_EXHAUSTED))
    fleet.apply(ev(EventType.QUOTA_RECOVERED))
    assert fleet.agent("w1").state is AgentState.IDLE


async def test_nothing_is_delivered_to_a_parked_agent_and_it_is_not_a_fault(world):
    projection, mailbox, delivery, sender, sink, clock = world
    projection.apply(ev(EventType.AGENT_READY))
    projection.apply(ev(EventType.QUOTA_EXHAUSTED))
    await mailbox.send(Message(**{"from": "brain", "to": "w1"}, act="request", body="task"))

    for _ in range(20):          # well past the 15 s stall threshold
        await delivery.tick()
        clock.now += 5
    assert sender.typed == [], "never typed at a parked agent (§8.5 req 2)"
    assert not [e for e in sink.events if e.payload.get("status") == AgentState.WAITING_ON_INBOX], \
        "parked is not a delivery fault"
    assert projection.agent("w1").state is AgentState.RATE_LIMITED


async def test_after_recovery_mail_is_delivered_once_the_agent_is_idle(world):
    projection, mailbox, delivery, sender, sink, clock = world
    projection.apply(ev(EventType.AGENT_READY))
    projection.apply(ev(EventType.TASK_STARTED, prompt="earlier work"))
    projection.apply(ev(EventType.QUOTA_EXHAUSTED))
    await mailbox.send(Message(**{"from": "brain", "to": "w1"}, act="request", body="task"))
    await delivery.tick()

    # The window resets mid-turn: it goes back to running, not idle, so still
    # nothing is typed. Delivery waits for the turn to end.
    projection.apply(ev(EventType.QUOTA_RECOVERED))
    await delivery.tick()
    assert sender.typed == []

    projection.apply(ev(EventType.TERMINAL_STATUS_CHANGED, status=AgentState.IDLE))  # its Stop
    await delivery.tick()
    assert len(sender.typed) == 1


async def test_a_wall_during_an_unconfirmed_delivery_does_not_retype_it(world):
    """The prompt was typed, then the wall hit before the turn registered.
    After recovery the message is not typed again (item 4: never retype)."""
    projection, mailbox, delivery, sender, sink, clock = world
    projection.apply(ev(EventType.AGENT_READY))
    sent = await mailbox.send(Message(**{"from": "brain", "to": "w1"}, act="request", body="t"))
    await delivery.tick()
    assert len(sender.typed) == 1

    projection.apply(ev(EventType.QUOTA_EXHAUSTED))
    clock.now += 60
    await delivery.tick()
    projection.apply(ev(EventType.QUOTA_RECOVERED))
    clock.now += 60
    for _ in range(5):
        await delivery.tick()
    assert len(sender.typed) == 1
    assert (await mailbox.store.get(sent.message.id)).status == "unconfirmed"


def test_there_is_no_invented_quota_signature():
    """Item 6: detection waits on a real capture. If a pane-text quota regex
    appears before a fixture does, this fails and says why."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    fixtures = root / "tests" / "fixtures" / "quota"
    captures = [p for p in fixtures.glob("*") if p.name != "README.md"] if fixtures.exists() else []
    source = "\n".join(p.read_text() for p in (root / "src" / "fleetview").rglob("*.py"))
    has_detector = "QUOTA_SIGNATURE" in source or "QUOTA_PANE_RE" in source
    assert not has_detector or captures, (
        "a quota detector exists with no real capture under tests/fixtures/quota/ -- "
        "do not invent the signature (HANDOFF item 6)"
    )


@pytest.mark.skipif(__import__("shutil").which("tmux") is None, reason="tmux is not installed")
def test_terminal_snapshot_saves_the_screen_without_typing(tmp_path, monkeypatch):
    """`fleetview terminal snapshot`, against a real pane on an isolated
    socket. The pane's process counts its input lines, so a single stray
    keystroke would show up in what it prints."""
    import contextlib
    import json as _json
    import os
    import time

    import libtmux
    from typer.testing import CliRunner

    from fleetview import cli
    from fleetview.spawn import tmux as tmux_module

    server = libtmux.Server(socket_name=f"fleetview-snap-test-{os.getpid()}")
    try:
        server.new_session(
            session_name="fv-snap", attach=False, x=120, y=30,
            window_command="sh -c 'echo You have hit your usage limit FAKE-FIXTURE; "
                           "n=0; while read l; do n=$((n+1)); echo got-input-$n; done; sleep 60'",
            environment={"FLEETVIEW_AGENT_ID": "w-snap"},
        )
        time.sleep(0.5)
        monkeypatch.setenv("FLEETVIEW_HOME", str(tmp_path / "fv"))
        monkeypatch.setattr(tmux_module, "find_agent_sessions", lambda server=None: {"w-snap": "fv-snap"})
        monkeypatch.setattr(libtmux, "Server", lambda *a, **k: server)

        result = CliRunner().invoke(cli.app, ["terminal", "snapshot", "w-snap", "--label", "quota",
                                              "--out", str(tmp_path / "caps")])
        assert result.exit_code == 0, result.output
        [directory] = list((tmp_path / "caps").iterdir())
        assert directory.name.startswith("quota-w-snap-")
        screen = (directory / "screen.txt").read_text()
        assert "usage limit FAKE-FIXTURE" in screen
        assert "got-input" not in screen, "the snapshot typed into the pane"
        assert (directory / "screen.ansi").exists() and (directory / "scrollback.txt").exists()
        assert _json.loads((directory / "meta.json").read_text())["label"] == "quota"
        assert "Review for secrets" in result.output
    finally:
        with contextlib.suppress(Exception):
            server.kill()
