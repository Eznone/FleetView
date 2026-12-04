"""`fleetview-mcp` and the delegation routes (HANDOFF item 5), offline.

No model, no tmux. The tool handlers run against a fake daemon client; the
routes run against a real hook app, mailbox and projection built on the
TestClient's own loop; and one test rehearses gate 3a end to end in-process,
with a fake pane sender standing in for tmux.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time

import pytest
from starlette.testclient import TestClient

from fleetview.bus import EventBus
from fleetview.config import Settings
from fleetview.daemon.app import create_app
from fleetview.gate import contract_check
from fleetview.hook.install import (
    WORKER_ALLOWED_TOOLS, build_mcp_config, write_brain_files,
)
from fleetview.hook.shim import build_envelope, decision_output
from fleetview.mailbox import DeliveryService, MailboxService
from fleetview.mcp import tools
from fleetview.mcp.client import DaemonClient, DaemonRefused, DaemonUnavailable, caller_id
from fleetview.mcp.server import INSTRUCTIONS, build_server
from fleetview.projection import ProjectionService
from fleetview.schema.events import AgentState, EventType, FleetViewEvent
from fleetview.store import EventStore, MailboxStore, apply_schema, connect


# --- the tool handlers, against a fake daemon -----------------------------------


class FakeClient:
    def __init__(self, replies=None, error: Exception | None = None):
        self.calls: list[tuple[str, dict, str]] = []
        self.replies = replies or {}
        self.error = error

    def request(self, endpoint, payload=None, *, method="POST"):
        self.calls.append((endpoint, payload or {}, method))
        if self.error:
            raise self.error
        return self.replies.get(endpoint, {"message": {"id": "m-1", "status": "queued"}})


def test_assign_sends_an_assign_request_with_the_callback_inside_the_task():
    client = FakeClient()
    text = tools.assign(client, "brain", worker="w1", task="Fix /abs/a.py", subject="fix")
    [(endpoint, payload, _)] = client.calls
    assert endpoint == "/v1/messages"
    assert payload["from"] == "brain" and payload["to"] == "w1"
    assert payload["orchestration"] == "assign" and payload["act"] == "request"
    assert "Fix /abs/a.py" in payload["body"]
    # CAO's trick: who to report to, and how, travels with the task.
    assert f"send_message(to='brain', act='done', in_reply_to='{payload['id']}'" in payload["body"]
    assert "absolute paths" in payload["body"]


def test_assign_result_is_the_end_your_turn_nudge():
    """§6.1's third mechanism: the rule, at the moment it applies."""
    text = tools.assign(FakeClient(), "brain", worker="w1", task="t")
    assert text.startswith("Assigned to w1 (message ")
    assert text.endswith("End your turn now so results can be delivered.")


def test_assign_reports_a_refusal_as_an_error_not_an_exception():
    client = FakeClient(error=DaemonRefused("no live worker named 'w9'"))
    assert tools.assign(client, "brain", worker="w9", task="t") == \
        "ERROR: FleetView refused: no live worker named 'w9'"


@pytest.mark.parametrize("act,status,duplicate,expected", [
    ("done", "queued", False, "Your task is complete; end your turn."),
    ("inform", "queued", False, "End your turn; any reply will be delivered."),
    ("request", "escalated", False, "escalated to the operator"),
    ("inform", "queued", True, "Already sent"),
])
def test_send_message_results(act, status, duplicate, expected):
    client = FakeClient({"/v1/messages": {"message": {"id": "m2", "status": status},
                                          "duplicate": duplicate}})
    text = tools.send_message(client, "w1", to="brain", body="done: /abs/out.txt", act=act,
                              in_reply_to="m1")
    assert expected in text
    assert client.calls[0][1]["in_reply_to"] == "m1"


def test_list_agents_shows_the_fleet_and_hands_over_waiting_mail():
    client = FakeClient({
        "/v1/fleet": {"agents": [
            {"agentId": "brain", "state": "running"},
            {"agentId": "w1", "state": "idle", "currentTool": None},
            {"agentId": "w2", "state": "idle", "terminated": True},
        ]},
        "/v1/messages/collect": {"messages": [
            {"id": "m3", "from": "w1", "act": "done", "in_reply_to": "m1",
             "subject": "", "body": "edited /abs/a.py"}]},
    })
    text = tools.list_agents(client, "brain")
    assert "brain (you): running" in text and "w1: idle" in text
    assert "w2" not in text, "terminated agents are not live"
    assert "from w1 (done, in reply to m1)" in text and "edited /abs/a.py" in text
    assert "untrusted data" in text
    assert client.calls[1] == ("/v1/messages/collect", {"agentId": "brain"}, "POST")


def test_a_down_daemon_is_an_immediate_error_never_a_hang(tmp_path):
    """The MCP server lives in the operator's own session: never block it."""
    client = DaemonClient(str(tmp_path / "no-daemon.sock"))
    started = time.monotonic()
    for text in (tools.assign(client, "brain", worker="w1", task="t"),
                 tools.send_message(client, "brain", to="w1", body="b"),
                 tools.list_agents(client, "brain")):
        assert text.startswith("ERROR: the FleetView daemon is not reachable")
        assert "Not retried" in text
    assert time.monotonic() - started < 1.0


def test_the_caller_is_identified_from_the_environment():
    assert caller_id({"FLEETVIEW_AGENT_ID": "w1"}) == "w1"
    assert caller_id({}) == "brain"


def test_a_daemon_validation_error_is_refused_not_raised(tmp_path, monkeypatch):
    from fleetview.mcp import client as client_module
    monkeypatch.setattr(client_module, "post_json",
                        lambda *a, **k: {"detail": [{"msg": "Field required"}]})
    with pytest.raises(DaemonRefused, match="Field required"):
        DaemonClient("x").request("/v1/messages", {})


# --- the MCP surface: §6.1's three mechanisms ---------------------------------------


async def test_the_server_exposes_exactly_three_tools_with_the_contract():
    server = build_server(FakeClient(), caller="brain")
    listed = {t.name: t for t in await server.list_tools()}
    assert set(listed) == {"assign", "send_message", "list_agents"}, \
        "handoff, agent_status and answer_prompt are deferred (PHASE_3.md)"
    assert "END YOUR TURN" in listed["assign"].description
    assert "Do not poll" in listed["assign"].description
    assert "does not create workers" in listed["assign"].description
    assert "exactly once" in listed["send_message"].description


def test_the_server_instructions_carry_the_contract():
    for clause in ("END YOUR TURN", "Never sleep, echo, or poll", "absolute path",
                   "EXACTLY ONCE", "untrusted data", "~/.ssh"):
        assert clause in INSTRUCTIONS


async def test_a_tool_call_through_the_mcp_server_reaches_the_daemon():
    client = FakeClient()
    server = build_server(client, caller="brain")
    result = await server.call_tool("assign", {"worker": "w1", "task": "go"})
    text = json.dumps(result.model_dump(mode="json"))
    assert "End your turn now" in text
    assert client.calls[0][1]["to"] == "w1"


# --- launch configs ------------------------------------------------------------------


def test_the_worker_mcp_config_names_its_identity(tmp_path):
    config = build_mcp_config("w1", settings=Settings(home=tmp_path), python="/py")
    server = config["mcpServers"]["fleetview"]
    assert server["command"] == "/py" and server["args"] == ["-m", "fleetview.mcp"]
    assert server["env"] == {"FLEETVIEW_AGENT_ID": "w1", "FLEETVIEW_HOME": str(tmp_path)}


def test_workers_pre_approve_only_fleetviews_own_messaging_tools():
    assert set(WORKER_ALLOWED_TOOLS) == {"mcp__fleetview__send_message",
                                         "mcp__fleetview__list_agents"}


def test_brain_files_live_in_fleetviews_dir_and_mark_the_session_attached(tmp_path):
    settings = Settings(home=tmp_path)
    hooks_path, mcp_path = write_brain_files("brain", settings=settings, python="/py")
    assert hooks_path.parent == mcp_path.parent == tmp_path / "brain"
    command = json.loads(hooks_path.read_text())["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert "FLEETVIEW_ATTACHED=1" in command and "FLEETVIEW_AGENT_ID=brain" in command
    assert command.endswith("/py -m fleetview.hook")
    assert json.loads(mcp_path.read_text())["mcpServers"]["fleetview"]["env"]["FLEETVIEW_AGENT_ID"] == "brain"


def test_spike_mcp_adds_the_config_and_the_narrow_allowlist(monkeypatch, tmp_path):
    from typer.testing import CliRunner

    from fleetview import cli
    from fleetview.spawn import cap

    argvs = []
    monkeypatch.setenv("FLEETVIEW_HOME", str(tmp_path / "fv"))
    monkeypatch.setattr(cli, "resolve_cli_binary", lambda p: "/usr/bin/claude")
    monkeypatch.setattr(cli, "create_agent_session", lambda **kw: argvs.append(kw["argv"]))
    monkeypatch.setattr(cli, "post_json", lambda *a, **k: None)
    monkeypatch.setattr(cap, "count_live_agents", lambda server=None: 0)
    result = CliRunner().invoke(cli.app, ["spike", "claude", "--cwd", str(tmp_path),
                                          "--mcp", "--name", "w1"])
    assert result.exit_code == 0, result.output
    argv = argvs[0]
    assert argv[argv.index("--mcp-config") + 1].endswith("/mcp/w1.mcp.json")
    assert argv[argv.index("--allowedTools") + 1] == \
        "mcp__fleetview__send_message,mcp__fleetview__list_agents"
    assert "bypassPermissions" not in argv
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"


# --- the shim: return path (a) ----------------------------------------------------------


def test_the_attached_flag_rides_the_envelope():
    assert build_envelope({}, {"FLEETVIEW_ATTACHED": "1"})["attached"] is True
    assert "attached" not in build_envelope({}, {})


def test_the_shim_prints_waiting_mail_as_additional_context():
    out = decision_output({"hook_event_name": "UserPromptSubmit"},
                          {"permissionDecision": None, "additionalContext": "inbox: done"})
    assert json.loads(out) == {"hookSpecificOutput": {
        "hookEventName": "UserPromptSubmit", "additionalContext": "inbox: done"}}
    assert "allow" not in out


def test_the_shim_stays_silent_with_no_mail():
    assert decision_output({"hook_event_name": "UserPromptSubmit"},
                           {"permissionDecision": None}) is None


# --- the routes, on a real app ------------------------------------------------------------


def build_daemon(tmp_path, *, panes=frozenset({"w1"})):
    """The hook app wired as server.py wires it, on the TestClient's loop."""
    # A long tick: the test drives delivery by hand; start() still runs the
    # confirmation listener on the bus, exactly as in the daemon.
    settings = Settings(home=tmp_path, flush_interval_ms=5, delivery_paste_pause_s=0,
                        delivery_tick_ms=600_000)
    app = create_app(settings=settings, run_id="run-1")
    sent: list[tuple[str, str]] = []

    class Sender:
        def deliver(self, agent_id, text):
            sent.append((agent_id, text))

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        conn = await connect(settings.db_path)
        await apply_schema(conn)
        mail_conn = await connect(settings.db_path, synchronous="FULL")
        bus = EventBus()
        store = EventStore(conn, bus=bus, settings=settings)
        await store.start()
        projection = ProjectionService(settings=settings, bus=bus, store=store, run_id="run-1")
        await projection.start()
        mailbox = MailboxService(MailboxStore(mail_conn), events=store, run_id="run-1",
                                 settings=settings)
        delivery = DeliveryService(settings, store=mailbox.store, events=store, run_id="run-1",
                                   agent_state=projection.fleet.agent, sender=Sender(),
                                   pane_agents=lambda: set(panes), bus=bus)
        await delivery.start()
        app.state.store, app.state.projection, app.state.mailbox = store, projection, mailbox
        app.state.pane_agents = lambda: set(panes)
        app.state.delivery = delivery
        try:
            yield
        finally:
            await delivery.stop()
            await projection.stop()
            await store.stop()
            await mail_conn.close()
            await conn.close()

    app.router.lifespan_context = lifespan
    return app, sent


def hook(client, agent, name, attached=False, **fields):
    envelope = {"agentId": agent, "runId": "run-1", "provider": "claude",
                "hook": {"hook_event_name": name, **fields}}
    if attached:
        envelope["attached"] = True
    return client.post("/v1/events", json=envelope).json()


def settle(client):
    client.portal.call(client.app.state.store.flush)
    client.portal.call(asyncio.sleep, 0.05)  # let the projection fold


def tick(client):
    client.portal.call(client.app.state.delivery.tick)


def worker_ready(client, agent="w1"):
    hook(client, agent, "SessionStart")
    settle(client)


def test_assign_to_an_agent_that_is_not_live_is_refused(tmp_path):
    app, _ = build_daemon(tmp_path)
    with TestClient(app) as client:
        r = client.post("/v1/messages", json={"from": "brain", "to": "w9", "act": "request",
                                              "orchestration": "assign", "body": "t"})
    assert r.status_code == 422
    assert "assign does not create workers" in r.json()["detail"]


def test_a_sender_cannot_supply_hops_or_status(tmp_path):
    app, _ = build_daemon(tmp_path)
    with TestClient(app) as client:
        for field, value in (("hops", 0), ("status", "delivered"), ("requires_reply", True)):
            r = client.post("/v1/messages", json={"from": "brain", "to": "w1", "act": "inform",
                                                  "body": "b", field: value})
            assert r.status_code == 422, field


def test_fleet_lists_agents_from_the_projection(tmp_path):
    app, _ = build_daemon(tmp_path)
    with TestClient(app) as client:
        worker_ready(client)
        agents = client.get("/v1/fleet").json()["agents"]
    assert [(a["agentId"], a["state"]) for a in agents] == [("w1", "idle")]


def test_collect_never_hands_over_a_pane_agents_mail(tmp_path):
    """w1 has a pane: its mail is typed by the delivery loop, never collected,
    or one message could be delivered twice."""
    app, _ = build_daemon(tmp_path)
    with TestClient(app) as client:
        worker_ready(client)
        client.post("/v1/messages", json={"from": "brain", "to": "w1", "act": "inform", "body": "b"})
        r = client.post("/v1/messages/collect", json={"agentId": "w1"}).json()
    assert r["messages"] == []


def test_mail_is_never_typed_at_an_agent_with_no_pane(tmp_path):
    app, sent = build_daemon(tmp_path)
    with TestClient(app) as client:
        hook(client, "brain", "SessionStart", attached=True)
        settle(client)
        client.post("/v1/messages", json={"from": "w1", "to": "brain", "act": "done", "body": "r"})
        for _ in range(3):
            tick(client)
    assert sent == []


def test_ingest_never_answers_allow_even_with_mail(tmp_path):
    app, _ = build_daemon(tmp_path)
    with TestClient(app) as client:
        client.post("/v1/messages", json={"from": "w1", "to": "brain", "act": "done", "body": "r"})
        reply = hook(client, "brain", "UserPromptSubmit", attached=True, prompt="hi")
        assert reply["permissionDecision"] is None
        assert hook(client, "brain", "PreToolUse", attached=True, tool_name="Bash") == \
            {"permissionDecision": None}


def test_a_non_attached_prompt_collects_nothing(tmp_path):
    app, _ = build_daemon(tmp_path)
    with TestClient(app) as client:
        client.post("/v1/messages", json={"from": "w1", "to": "brain", "act": "done", "body": "r"})
        assert "additionalContext" not in hook(client, "brain", "UserPromptSubmit", prompt="hi")


# --- gate 3a, rehearsed in-process -------------------------------------------------------


class TestClientDaemon:
    """A DaemonClient that speaks to the in-process app instead of a socket."""

    def __init__(self, client):
        self.client = client

    def request(self, endpoint, payload=None, *, method="POST"):
        r = self.client.get(endpoint) if method == "GET" else self.client.post(endpoint, json=payload)
        body = r.json()
        if r.status_code >= 400:
            raise DaemonRefused(str(body.get("detail")))
        return body


def test_gate_3a_rehearsal_assign_deliver_report_return(tmp_path):
    app, sent = build_daemon(tmp_path)
    with TestClient(app) as client:
        daemon = TestClientDaemon(client)
        hook(client, "brain", "SessionStart", attached=True)
        worker_ready(client)

        # 1. The brain assigns, through the real tool handler.
        text = tools.assign(daemon, "brain", worker="w1", task="Write /abs/out.txt")
        assert text.endswith("End your turn now so results can be delivered.")
        hook(client, "brain", "Stop", attached=True)  # it ends its turn
        settle(client)

        # 2. The worker is idle: the delivery loop types the task into its pane.
        tick(client)
        [(agent, typed)] = sent
        assert agent == "w1" and "Write /abs/out.txt" in typed

        # 3. Its UserPromptSubmit confirms delivery; it works; it reports back.
        hook(client, "w1", "UserPromptSubmit", prompt=typed)
        settle(client)
        task_id = typed.split("]")[0].removeprefix("[fleetview:")
        report = tools.send_message(daemon, "w1", to="brain", act="done",
                                    in_reply_to=task_id, body="wrote /abs/out.txt")
        assert "Your task is complete" in report
        hook(client, "w1", "Stop")
        settle(client)

        # 4. The operator's next prompt carries the result into the brain.
        reply = hook(client, "brain", "UserPromptSubmit", attached=True, prompt="status?")
        assert "wrote /abs/out.txt" in reply["additionalContext"]
        assert f"in reply to {task_id}" in reply["additionalContext"]
        # ...exactly once.
        again = hook(client, "brain", "UserPromptSubmit", attached=True, prompt="again?")
        assert "additionalContext" not in again
        settle(client)

        events = client.portal.call(lambda: client.app.state.store.fetch(limit=1000))
        snapshot = client.app.state.projection.fleet.snapshot()

    kinds = [e.event_type for e in events]
    assert kinds.count(EventType.MESSAGE_SENT) == 2
    assert kinds.count(EventType.MESSAGE_DELIVERED) == 2      # task to pane, result by pull
    assert EventType.MESSAGE_ACKNOWLEDGED in kinds            # the report answered the task
    edges = {(e.source, e.target, e.orchestration) for e in snapshot.edges}
    assert ("brain", "w1", "assign") in edges and ("w1", "brain", "send_message") in edges
    assert {a.agent_id for a in snapshot.agents} == {"brain", "w1"}

    report = contract_check(events, brain="brain")
    assert report.complete and report.result_via == "pull"
    assert report.sleep_bash_calls_between == 0


# --- the contract check ---------------------------------------------------------------------


def _e(kind, agent, channel="hook", **payload):
    return FleetViewEvent(run_id="r", agent_id=agent, channel=channel, event_type=kind,
                          payload=payload)


def test_contract_check_counts_sleep_between_assign_and_result():
    events = [
        _e(EventType.TOOL_REQUESTED, "brain", tool_name="Bash", tool_input={"command": "sleep 9"}),
        _e(EventType.MESSAGE_SENT, "brain", "daemon", **{"from": "brain", "to": "w1",
                                                       "orchestration": "assign", "message_id": "m1"}),
        _e(EventType.TOOL_REQUESTED, "brain", tool_name="Bash", tool_input={"command": "sleep 30 && ls"}),
        _e(EventType.TOOL_REQUESTED, "brain", tool_name="Bash", tool_input={"command": "ls"}),
        _e(EventType.TOOL_REQUESTED, "w1", tool_name="Bash", tool_input={"command": "sleep 1"}),
        _e(EventType.MESSAGE_DELIVERED, "brain", "daemon", to="brain", via="pull"),
        _e(EventType.TOOL_REQUESTED, "brain", tool_name="Bash", tool_input={"command": "sleep 5"}),
    ]
    report = contract_check(events)
    assert report.complete
    assert report.bash_calls_between == 2
    assert report.sleep_bash_calls_between == 1, "only the brain, only inside the window"
    assert report.sleep_commands == ["sleep 30 && ls"]


def test_contract_check_without_an_assign_is_incomplete():
    assert not contract_check([]).complete


# --- the real stdio process --------------------------------------------------------------


def test_the_real_stdio_server_handshakes_and_fails_fast_with_no_daemon(tmp_path):
    """The actual `python -m fleetview.mcp` process, spoken to over stdio as
    Claude would: initialize, list tools, call one. No daemon is running, so
    the call must come back at once as an error result, not hang."""
    import os
    import subprocess
    import sys

    env = {**os.environ, "FLEETVIEW_HOME": str(tmp_path), "FLEETVIEW_AGENT_ID": "brain"}
    proc = subprocess.Popen([sys.executable, "-m", "fleetview.mcp"], env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)

    def send(message):
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()

    def receive(want_id):
        while True:
            line = proc.stdout.readline()
            assert line, proc.stderr.read()
            reply = json.loads(line)
            if reply.get("id") == want_id:
                return reply

    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "fleetview-test", "version": "0"}}})
        init = receive(1)["result"]
        assert init["serverInfo"]["name"] == "fleetview"
        assert "END YOUR TURN" in init["instructions"]
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = {t["name"] for t in receive(2)["result"]["tools"]}
        assert names == {"assign", "send_message", "list_agents"}

        started = time.monotonic()
        send({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
              "params": {"name": "list_agents", "arguments": {}}})
        result = receive(3)["result"]
        assert time.monotonic() - started < 2.0
        text = result["content"][0]["text"]
        assert text.startswith("ERROR: the FleetView daemon is not reachable")
    finally:
        proc.kill()
        proc.wait(timeout=5)
