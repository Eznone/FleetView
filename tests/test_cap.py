"""Enforcing the concurrency cap (PROJECT_PLAN.md §8.5 requirement 1).

Until these tests existed the cap was only *displayed*: `test_daemon.py` and
`test_ui_app.py` assert the number 3 appears in health, and nothing asserted
that a fourth agent is actually refused. These do. No test here starts a model
-- the spawn itself is replaced by a recorder, and the real-tmux test runs
`sleep`.
"""

from __future__ import annotations

import contextlib
import os
import shutil
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from fleetview import cli
from fleetview.bus import EventBus
from fleetview.config import DEFAULT_MAX_CONCURRENT_AGENTS, Settings
from fleetview.daemon.app import create_app
from fleetview.projection.fleet import FleetProjection
from fleetview.schema.events import EventType, FleetViewEvent
from fleetview.spawn import cap
from fleetview.store import EventStore, apply_schema, connect

ACK = cap.ACKNOWLEDGEMENT


# --- the rule ------------------------------------------------------------------


@pytest.mark.parametrize("live", [0, 1, 2])
def test_spawns_below_the_cap_are_allowed(live):
    decision = cap.check_spawn(configured=3, live=live)
    assert decision.limit == 3
    assert decision.overridden is False


def test_the_fourth_spawn_is_refused_naming_the_cap_and_the_remedy():
    with pytest.raises(cap.CapExceededError) as excinfo:
        cap.check_spawn(configured=3, live=3)
    message = str(excinfo.value)
    assert "cap is 3" in message
    assert "kill-session" in message
    assert "--max-agents 4" in message and ACK in message


def test_raising_without_the_acknowledgement_is_refused():
    with pytest.raises(cap.CapAcknowledgementError) as excinfo:
        cap.check_spawn(configured=3, live=3, requested=5)
    assert f'--acknowledge "{ACK}"' in str(excinfo.value)


@pytest.mark.parametrize("wrong", ["yes", "ordinary individual usage", "", "I agree"])
def test_a_near_miss_acknowledgement_is_refused(wrong):
    """The acknowledgement is the clause itself, typed out. Anything else --
    including a flag value someone guessed -- is not an acknowledgement."""
    with pytest.raises(cap.CapAcknowledgementError):
        cap.check_spawn(configured=3, live=3, requested=5, acknowledgement=wrong)


def test_an_acknowledged_override_is_accepted_and_flagged():
    decision = cap.check_spawn(configured=3, live=3, requested=5, acknowledgement=ACK)
    assert decision.limit == 5
    assert decision.overridden is True


def test_an_override_is_still_a_cap():
    with pytest.raises(cap.CapExceededError):
        cap.check_spawn(configured=3, live=5, requested=5, acknowledgement=ACK)


def test_an_acknowledged_raise_that_is_not_needed_is_not_an_override():
    """Only a spawn that actually goes past the configured cap is recorded."""
    decision = cap.check_spawn(configured=3, live=1, requested=5, acknowledgement=ACK)
    assert decision.overridden is False


def test_max_agents_below_the_cap_lowers_it_without_acknowledgement():
    with pytest.raises(cap.CapExceededError):
        cap.check_spawn(configured=3, live=1, requested=1)


# --- the environment can lower, never raise -------------------------------------


def test_the_env_var_alone_cannot_raise_the_cap():
    settings = Settings.from_env({"FLEETVIEW_MAX_CONCURRENT_AGENTS": "10"})
    assert settings.max_concurrent_active_agents == DEFAULT_MAX_CONCURRENT_AGENTS == 3
    assert settings.max_concurrent_agents_requested == 10


def test_the_env_var_can_lower_the_cap():
    settings = Settings.from_env({"FLEETVIEW_MAX_CONCURRENT_AGENTS": "2"})
    assert settings.max_concurrent_active_agents == 2
    assert settings.max_concurrent_agents_requested is None


def test_a_negative_env_cap_is_rejected():
    with pytest.raises(ValueError):
        Settings.from_env({"FLEETVIEW_MAX_CONCURRENT_AGENTS": "-1"})


# --- `fleetview spike`, with the spawn replaced by a recorder -------------------


class FakeFleet:
    """Stands in for tmux and the daemon. `sessions` is the registry."""

    def __init__(self, *, daemon_up: bool = True):
        self.sessions: list[str] = []
        self.daemon_up = daemon_up
        self.posts: list[tuple[str, dict]] = []

    def create(self, *, session_name, argv, cwd, env, **_):
        self.sessions.append(session_name)

    def post(self, payload, socket_path, *, endpoint="/v1/events", method="POST", **_):
        self.posts.append((endpoint, payload))
        if not self.daemon_up:
            return None
        if endpoint == cap.OVERRIDE_ENDPOINT:
            return {"recorded": True, "eventId": "e1"}
        return {"fifo": "/dev/null"}

    @property
    def overrides(self) -> list[dict]:
        return [p for e, p in self.posts if e == cap.OVERRIDE_ENDPOINT]


@pytest.fixture
def fleet(monkeypatch, tmp_path):
    fake = FakeFleet()
    monkeypatch.setenv("FLEETVIEW_HOME", str(tmp_path / "fv"))
    monkeypatch.delenv("FLEETVIEW_MAX_CONCURRENT_AGENTS", raising=False)
    monkeypatch.setattr(cli, "resolve_cli_binary", lambda provider: "/bin/true")
    monkeypatch.setattr(cli, "create_agent_session", fake.create)
    monkeypatch.setattr(cli, "post_json", fake.post)
    monkeypatch.setattr(cap, "count_live_agents", lambda server=None: len(fake.sessions))
    return fake


def spike(tmp_path, *args):
    return CliRunner().invoke(cli.app, ["spike", "claude", "--cwd", str(tmp_path), *args])


def test_cli_allows_three_spawns_and_refuses_the_fourth(fleet, tmp_path):
    for n in range(3):
        result = spike(tmp_path, "--name", f"a{n}")
        assert result.exit_code == 0, result.output

    fourth = spike(tmp_path, "--name", "a3")
    assert fourth.exit_code == 1
    assert "spawn refused" in fourth.output
    assert "cap is 3" in fourth.output
    assert fleet.sessions == ["a0", "a1", "a2"], "the refused spawn must not reach tmux"
    assert fleet.overrides == []


def test_cli_env_var_does_not_admit_a_fourth(fleet, tmp_path, monkeypatch):
    monkeypatch.setenv("FLEETVIEW_MAX_CONCURRENT_AGENTS", "10")
    fleet.sessions[:] = ["a0", "a1", "a2"]
    result = spike(tmp_path, "--name", "a3")
    assert result.exit_code == 1
    assert "ignored above 3" in result.output
    assert fleet.sessions == ["a0", "a1", "a2"]


def test_cli_max_agents_without_acknowledgement_is_refused(fleet, tmp_path):
    fleet.sessions[:] = ["a0", "a1", "a2"]
    result = spike(tmp_path, "--name", "a3", "--max-agents", "4")
    assert result.exit_code == 1
    assert "acknowledgement" in result.output
    assert fleet.sessions == ["a0", "a1", "a2"]


def test_cli_acknowledged_override_is_recorded_then_spawned(fleet, tmp_path):
    fleet.sessions[:] = ["a0", "a1", "a2"]
    result = spike(tmp_path, "--name", "a3", "--max-agents", "4", "--acknowledge", ACK)
    assert result.exit_code == 0, result.output
    assert "override recorded" in result.output
    assert fleet.sessions == ["a0", "a1", "a2", "a3"]
    assert fleet.overrides == [{
        "agentId": "a3", "configured": 3, "limit": 4, "liveAgents": 4, "acknowledgement": ACK,
    }]
    # Recorded before the spawn, not after.
    endpoints = [e for e, _ in fleet.posts]
    assert endpoints.index(cap.OVERRIDE_ENDPOINT) == 0


def test_cli_override_is_per_spawn_not_sticky(fleet, tmp_path):
    fleet.sessions[:] = ["a0", "a1", "a2"]
    assert spike(tmp_path, "--name", "a3", "--max-agents", "5", "--acknowledge", ACK).exit_code == 0
    # The next spawn without the flags is held to the configured cap again.
    result = spike(tmp_path, "--name", "a4")
    assert result.exit_code == 1
    assert fleet.sessions == ["a0", "a1", "a2", "a3"]


def test_cli_override_with_no_daemon_to_record_it_is_refused(fleet, tmp_path):
    """Ordinary spawns stay fail-open toward a missing daemon. An override does
    not: an agent over the cap with no record of the acknowledgement is the
    silent scale creep the requirement exists to prevent."""
    fleet.daemon_up = False
    fleet.sessions[:] = ["a0", "a1", "a2"]
    result = spike(tmp_path, "--name", "a3", "--max-agents", "4", "--acknowledge", ACK)
    assert result.exit_code == 1
    assert "must be recorded" in result.output
    assert fleet.sessions == ["a0", "a1", "a2"]


def test_cli_ordinary_spawn_still_works_with_the_daemon_down(fleet, tmp_path):
    fleet.daemon_up = False
    result = spike(tmp_path, "--name", "a0")
    assert result.exit_code == 0, result.output
    assert fleet.sessions == ["a0"]


# --- the record: daemon route and projection ------------------------------------


@pytest.fixture
async def hook_client(tmp_path):
    conn = await connect(tmp_path / "d.db")
    await apply_schema(conn)
    store = EventStore(conn, bus=EventBus(), settings=Settings(home=tmp_path, flush_interval_ms=10))
    await store.start()
    app = create_app(store, settings=Settings(home=tmp_path), run_id="run-1")
    with TestClient(app) as client:
        client.store = store
        yield client
    await store.stop()
    await conn.close()


def _override_body(**changes):
    body = {"agentId": "a3", "configured": 3, "limit": 4, "liveAgents": 4, "acknowledgement": ACK}
    body.update(changes)
    return body


async def test_the_override_is_recorded_as_policy_rule_updated(hook_client):
    response = hook_client.post(cap.OVERRIDE_ENDPOINT, json=_override_body())
    assert response.status_code == 201
    assert response.json()["recorded"] is True

    await hook_client.store.flush()
    [event] = await hook_client.store.fetch(event_type=EventType.POLICY_RULE_UPDATED)
    assert event.channel == "daemon"
    assert event.agent_id == "a3"
    assert event.payload == {
        "rule": cap.CAP_RULE, "configured": 3, "limit": 4,
        "live_agents": 4, "acknowledgement": ACK,
    }


@pytest.mark.parametrize("changes", [
    {"acknowledgement": "yes"},
    {"limit": 3},
    {"limit": 2},
])
async def test_the_daemon_refuses_to_record_an_illegitimate_override(hook_client, changes):
    response = hook_client.post(cap.OVERRIDE_ENDPOINT, json=_override_body(**changes))
    assert response.status_code == 422
    await hook_client.store.flush()
    assert await hook_client.store.count() == 0


def test_health_reports_a_clamped_env_request(tmp_path):
    settings = Settings.from_env({
        "FLEETVIEW_HOME": str(tmp_path), "FLEETVIEW_MAX_CONCURRENT_AGENTS": "9",
    })
    assert cap.cap_health(settings) == {
        "maxConcurrentAgents": 3, "capDefault": 3, "capRequestedByEnv": 9,
    }


def _override_event(**payload) -> FleetViewEvent:
    body = {"rule": cap.CAP_RULE, "configured": 3, "limit": 4, "live_agents": 4,
            "acknowledgement": ACK}
    body.update(payload)
    return FleetViewEvent(
        run_id="r", agent_id="a3", channel="daemon",
        event_type=EventType.POLICY_RULE_UPDATED, payload=body,
        timestamp=datetime(2026, 11, 30, tzinfo=timezone.utc),
    )


def test_the_projection_carries_the_override_on_the_snapshot():
    projection = FleetProjection(settings=Settings())
    assert projection.snapshot().cap_override is None

    assert projection.apply(_override_event()) is True
    override = projection.snapshot().cap_override
    assert override is not None
    assert (override.agent_id, override.configured, override.limit, override.live_agents) == (
        "a3", 3, 4, 4,
    )
    # Fleet-level: it does not conjure a node for an agent that has not spoken.
    assert projection.agent("a3") is None
    wire = projection.snapshot().model_dump(by_alias=True, mode="json")
    assert wire["capOverride"]["liveAgents"] == 4


def test_a_malformed_override_does_not_take_the_projection_down():
    projection = FleetProjection(settings=Settings())
    assert projection.apply(_override_event(limit="lots")) is False
    assert projection.snapshot().cap_override is None


def test_rebuild_lands_where_apply_does_for_overrides():
    live = FleetProjection(settings=Settings())
    live.apply(_override_event())
    rebuilt = FleetProjection(settings=Settings())
    rebuilt.rebuild([_override_event()])
    assert rebuilt.snapshot().cap_override == live.snapshot().cap_override


def test_ui_health_reports_the_effective_cap_and_the_override(tmp_path):
    from functools import partial

    from starlette.testclient import TestClient as UiClient

    from uiharness import BASE_URL, build, emit

    ui, hook, _settings = build(tmp_path)
    with UiClient(ui, base_url=BASE_URL) as client:
        before = client.get("/v1/health").json()
        assert before["maxConcurrentAgents"] == 3
        assert before["capOverride"] is None
        assert before["overCap"] is False

        client.portal.call(partial(emit, hook.state.store, _override_event()))
        after = client.get("/v1/health").json()

    assert after["capOverride"]["limit"] == 4
    assert after["capOverride"]["agentId"] == "a3"


# --- the registry, against a real tmux -------------------------------------------

needs_tmux = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is not installed")


@needs_tmux
def test_against_real_tmux_three_live_agents_refuse_a_fourth():
    """The count comes from the real registry: sessions carrying
    FLEETVIEW_AGENT_ID. An unrelated session on the same server is not an agent."""
    import libtmux

    server = libtmux.Server(socket_name=f"fleetview-cap-test-{os.getpid()}")
    try:
        for n in range(3):
            server.new_session(
                session_name=f"fv-cap-{n}", attach=False,
                window_command="sh -c 'while true; do sleep 1; done'",
                environment={"FLEETVIEW_AGENT_ID": f"agent-{n}"},
            )
        server.new_session(session_name="not-an-agent", attach=False,
                           window_command="sh -c 'while true; do sleep 1; done'")

        live = cap.count_live_agents(server)
        assert live == 3
        with pytest.raises(cap.CapExceededError):
            cap.check_spawn(configured=3, live=live)
    finally:
        with contextlib.suppress(Exception):
            server.kill()


def test_the_spawn_lock_file_is_private(tmp_path):
    with cap.spawn_lock(tmp_path):
        pass
    assert (tmp_path / "spawn.lock").stat().st_mode & 0o777 == 0o600
