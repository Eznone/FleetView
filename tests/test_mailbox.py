"""The mailbox and idle-gated delivery (§2.2, §5.3, §5.5) -- HANDOFF item 4.

Everything here runs against a real SQLite file with a *fake sender* and a
fake clock: no tmux, no model. What the sender would have typed is recorded,
and confirmation is simulated by feeding the receiver's `UserPromptSubmit`
(a `task.lifecycle.started` event) back in, which is exactly what the real
hook plane does.
"""

from __future__ import annotations

import sqlite3

import pytest

from fleetview.config import Settings
from fleetview.mailbox import (
    DeliveryService, MailboxError, MailboxService, delivery_marker, format_delivery,
)
from fleetview.projection.fleet import FleetProjection
from fleetview.projection.state import AgentView
from fleetview.schema.events import AgentState, EventType, FleetViewEvent
from fleetview.schema.messages import Message
from fleetview.spawn.tmux import PromptRefusedError
from fleetview.store import MailboxStore, apply_schema, connect


# --- harness -------------------------------------------------------------------


class Sink:
    def __init__(self):
        self.events: list[FleetViewEvent] = []

    def append(self, event):
        self.events.append(event)

    def of(self, kind: EventType) -> list[FleetViewEvent]:
        return [e for e in self.events if e.event_type is kind]


class FakeSender:
    def __init__(self):
        self.typed: list[tuple[str, str]] = []
        self.refuse: Exception | None = None

    def deliver(self, agent_id, text):
        if self.refuse is not None:
            raise self.refuse
        self.typed.append((agent_id, text))


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Rig:
    """One mailbox, one delivery service, a fleet of fake agent views."""

    def __init__(self, conn, settings):
        self.sink = Sink()
        self.sender = FakeSender()
        self.clock = Clock()
        self.views: dict[str, AgentView] = {}
        self.store = MailboxStore(conn)
        self.mailbox = MailboxService(self.store, events=self.sink, run_id="r", settings=settings)
        self.delivery = DeliveryService(
            settings, store=self.store, events=self.sink, run_id="r",
            agent_state=self.views.get, sender=self.sender, clock=self.clock,
        )

    def agent(self, agent_id, state=AgentState.IDLE, **fields) -> AgentView:
        view = AgentView(agent_id=agent_id, state=state, **fields)
        self.views[agent_id] = view
        return view

    async def send(self, **fields):
        fields.setdefault("from", "brain")
        fields.setdefault("to", "w1")
        fields.setdefault("act", "request")
        fields.setdefault("body", "do the thing")
        return await self.mailbox.send(Message(**fields))

    async def confirm(self, agent_id, text):
        """The receiver's UserPromptSubmit, carrying what was typed."""
        await self.delivery.observe(FleetViewEvent(
            run_id="r", agent_id=agent_id, channel="hook",
            event_type=EventType.TASK_STARTED, payload={"prompt": text},
        ))
        self.views[agent_id].state = AgentState.RUNNING  # what the projection does

    async def status(self, message_id):
        return (await self.store.get(message_id)).status


@pytest.fixture
async def db(tmp_path):
    path = tmp_path / "fv.db"
    conn = await connect(path, synchronous="FULL")
    await apply_schema(conn)
    yield conn, path
    await conn.close()


@pytest.fixture
async def rig(db):
    conn, _path = db
    return Rig(conn, Settings(mailbox_hop_cap=3, inbox_stall_threshold_s=15.0,
                              delivery_confirm_timeout_s=30.0))


# --- durability ------------------------------------------------------------------


async def test_the_mailbox_connection_is_synchronous_full(tmp_path):
    """And the default connection -- the event store's -- stays NORMAL, so
    ingest is not paying a full fsync per batch."""
    mail = await connect(tmp_path / "a.db", synchronous="FULL")
    events = await connect(tmp_path / "a.db")
    try:
        async with mail.execute("PRAGMA synchronous") as c:
            assert (await c.fetchone())[0] == 2  # FULL
        async with events.execute("PRAGMA synchronous") as c:
            assert (await c.fetchone())[0] == 1  # NORMAL
    finally:
        await mail.close()
        await events.close()


async def test_an_unknown_synchronous_level_is_refused(tmp_path):
    with pytest.raises(ValueError):
        await connect(tmp_path / "a.db", synchronous="OFF")


async def test_a_queued_message_is_committed_before_send_returns(rig, db):
    """Readable from an unrelated connection the moment send() returns."""
    _conn, path = db
    result = await rig.send()
    other = sqlite3.connect(path)
    try:
        row = other.execute("SELECT status FROM messages WHERE id = ?",
                            (result.message.id,)).fetchone()
    finally:
        other.close()
    assert row == ("queued",)


async def test_the_schema_has_delivered_at_and_a_checked_status(db):
    conn, _ = db
    async with conn.execute("PRAGMA table_info(messages)") as c:
        columns = {row[1] for row in await c.fetchall()}
    assert {"delivered_at", "status", "hops", "requires_reply", "in_reply_to"} <= columns
    with pytest.raises(sqlite3.IntegrityError):
        await conn.execute(
            "INSERT INTO messages (id, conversation, sender, recipient, act, orchestration, "
            "body, status, created_at) VALUES ('x','c','a','b','request','assign','b','lost','t')"
        )


# --- accepting a message: the anti-livelock rules ----------------------------------


async def test_send_queues_and_emits_sent_without_the_body(rig):
    result = await rig.send(subject="refactor", body="secret-ish body text",
                            orchestration="assign")
    assert result.message.status == "queued"
    [sent] = rig.sink.of(EventType.MESSAGE_SENT)
    assert sent.agent_id == "brain"
    assert sent.payload["from"] == "brain" and sent.payload["to"] == "w1"
    assert sent.payload["orchestration"] == "assign"
    assert "secret-ish body text" not in str(sent.payload)


async def test_a_re_seen_id_is_a_no_op(rig):
    first = await rig.send(id="m-1")
    again = await rig.send(id="m-1", body="different")
    assert again.duplicate is True
    assert again.message.body == first.message.body
    assert await rig.store.count() == 1
    assert len(rig.sink.of(EventType.MESSAGE_SENT)) == 1


@pytest.mark.parametrize("act,obligated", [
    ("request", True), ("query", True), ("propose", True),
    ("inform", False), ("done", False), ("agree", False), ("refuse", False),
])
async def test_requires_reply_is_derived_from_the_act_not_trusted(rig, act, obligated):
    result = await rig.send(act=act, requires_reply=not obligated)
    assert result.message.requires_reply is obligated


async def test_each_reply_increments_hops_and_keeps_the_conversation(rig):
    first = await rig.send(id="m0", conversation="conv-1")
    reply = await rig.send(id="m1", **{"from": "w1", "to": "brain"}, in_reply_to="m0",
                           act="inform", hops=0, conversation="ignored")
    again = await rig.send(id="m2", in_reply_to="m1", hops=99)
    assert [first.message.hops, reply.message.hops, again.message.hops] == [0, 1, 2]
    assert reply.message.conversation == "conv-1" == again.message.conversation


async def test_a_reply_to_an_unknown_message_still_counts_as_a_reply(rig):
    result = await rig.send(in_reply_to="never-seen")
    assert result.message.hops == 1


async def test_past_the_hop_cap_it_escalates_and_is_never_delivered(rig):
    rig.agent("w1")
    rig.agent("brain")
    await rig.send(id="h0")                                                     # hops 0
    await rig.send(id="h1", **{"from": "w1", "to": "brain"}, in_reply_to="h0")  # 1
    await rig.send(id="h2", in_reply_to="h1")                                   # 2
    await rig.send(id="h3", **{"from": "w1", "to": "brain"}, in_reply_to="h2")  # 3 = cap
    over = await rig.send(id="h4", in_reply_to="h3")                            # 4 > cap

    assert over.escalated and over.message.needs_human
    [escalation] = rig.sink.of(EventType.HUMAN_INTERVENTION_REQUESTED)
    assert escalation.payload["reason"] == "hop_cap_exceeded"
    assert escalation.payload["message_id"] == "h4"
    assert escalation.payload["hops"] == 4 and escalation.payload["hop_cap"] == 3

    for _ in range(20):  # drain everything deliverable
        await rig.delivery.tick()
        for agent_id, text in list(rig.sender.typed):
            if rig.views[agent_id].state is AgentState.IDLE:
                await rig.confirm(agent_id, text)
                rig.views[agent_id].state = AgentState.IDLE
    assert not any(delivery_marker("h4") in text for _a, text in rig.sender.typed)
    assert await rig.status("h4") == "escalated"


async def test_mail_to_the_operator_is_escalated_not_typed(rig):
    rig.agent("brain")
    result = await rig.send(**{"from": "w1", "to": "human"}, subject="need a decision")
    assert result.escalated
    assert rig.sink.of(EventType.HUMAN_INTERVENTION_REQUESTED)[0].payload["reason"] == \
        "addressed_to_human"
    await rig.delivery.tick()
    assert rig.sender.typed == []


@pytest.mark.parametrize("fields,needle", [
    ({"to": "broadcast"}, "broadcast"),
    ({"to": "brain"}, "itself"),
    ({"body": "x" * 5000}, "absolute path"),
])
async def test_messages_the_mailbox_refuses(rig, fields, needle):
    with pytest.raises(MailboxError) as excinfo:
        await rig.send(**fields)
    assert needle in str(excinfo.value)
    assert await rig.store.count() == 0


async def test_a_reply_from_the_receiver_acknowledges_the_original(rig):
    rig.agent("w1")
    original = await rig.send(id="a0")
    await rig.delivery.tick()
    await rig.confirm("w1", rig.sender.typed[0][1])
    assert await rig.status("a0") == "delivered"

    await rig.send(id="a1", **{"from": "w1", "to": "brain"}, act="done", in_reply_to="a0")
    assert await rig.status("a0") == "acknowledged"
    [ack] = rig.sink.of(EventType.MESSAGE_ACKNOWLEDGED)
    assert ack.payload["message_id"] == original.message.id
    assert ack.payload["reply_id"] == "a1"


# --- delivery: idle gating, ordering, confirmation ----------------------------------


@pytest.mark.parametrize("state,fields", [
    (AgentState.RUNNING, {}),
    (AgentState.WAITING_ON_TOOL, {}),
    (AgentState.WAITING_ON_HUMAN, {}),
    (AgentState.WAITING_ON_SUBAGENT, {}),
    (AgentState.WAITING_ON_WORKSPACE_TRUST, {}),
    (AgentState.RATE_LIMITED, {}),
    (AgentState.FAILED, {}),
    (AgentState.IDLE, {"current_tool": "Bash"}),
    (AgentState.IDLE, {"terminated": True}),
])
async def test_nothing_is_typed_unless_the_receiver_is_idle(rig, state, fields):
    rig.agent("w1", state, **fields)
    await rig.send()
    await rig.delivery.tick()
    assert rig.sender.typed == []


async def test_nothing_is_typed_to_an_agent_the_projection_does_not_know(rig):
    await rig.send(to="ghost")
    await rig.delivery.tick()
    assert rig.sender.typed == []


async def test_an_idle_receiver_gets_one_message_marked_with_its_id(rig):
    rig.agent("w1")
    sent = await rig.send(subject="task", body="see /abs/spec.md")
    await rig.delivery.tick()
    [(agent_id, text)] = rig.sender.typed
    assert agent_id == "w1"
    assert text.startswith(delivery_marker(sent.message.id))
    assert "/abs/spec.md" in text
    assert await rig.status(sent.message.id) == "delivering"
    assert rig.sink.of(EventType.MESSAGE_DELIVERED) == []


async def test_delivered_only_once_a_user_prompt_submit_carries_the_marker(rig):
    rig.agent("w1")
    sent = await rig.send()
    await rig.delivery.tick()

    # A prompt without the marker -- the operator typing, say -- confirms nothing.
    await rig.delivery.observe(FleetViewEvent(
        run_id="r", agent_id="w1", channel="hook",
        event_type=EventType.TASK_STARTED, payload={"prompt": "something else"}))
    # Nor does the right marker from the wrong agent.
    await rig.delivery.observe(FleetViewEvent(
        run_id="r", agent_id="w2", channel="hook", event_type=EventType.TASK_STARTED,
        payload={"prompt": rig.sender.typed[0][1]}))
    assert await rig.status(sent.message.id) == "delivering"

    await rig.confirm("w1", rig.sender.typed[0][1])
    message = await rig.store.get(sent.message.id)
    assert message.status == "delivered" and message.delivered_at is not None
    [delivered] = rig.sink.of(EventType.MESSAGE_DELIVERED)
    assert delivered.agent_id == "w1"
    assert delivered.payload["message_id"] == sent.message.id


async def test_one_at_a_time_in_order(rig):
    rig.agent("w1")
    ids = [(await rig.send(id=f"o{n}", body=f"step {n}")).message.id for n in range(3)]

    await rig.delivery.tick()
    await rig.delivery.tick()  # still waiting on o0's confirmation: nothing new
    assert [t for _a, t in rig.sender.typed] == [rig.sender.typed[0][1]]
    assert delivery_marker(ids[0]) in rig.sender.typed[0][1]

    await rig.confirm("w1", rig.sender.typed[0][1])
    await rig.delivery.tick()  # receiver is running now: nothing new
    assert len(rig.sender.typed) == 1

    rig.views["w1"].state = AgentState.IDLE  # its Stop
    await rig.delivery.tick()
    await rig.confirm("w1", rig.sender.typed[1][1])
    rig.views["w1"].state = AgentState.IDLE
    await rig.delivery.tick()

    order = [next(i for i in ids if delivery_marker(i) in t) for _a, t in rig.sender.typed]
    assert order == ids


async def test_an_unconfirmed_delivery_is_never_retyped_and_blocks_the_queue(rig):
    rig.agent("w1")
    first = await rig.send(id="u0")
    await rig.send(id="u1")
    await rig.delivery.tick()
    rig.clock.now += 31
    for _ in range(5):
        await rig.delivery.tick()
        rig.clock.now += 1

    assert len(rig.sender.typed) == 1, "an unconfirmed message must not be re-sent"
    assert await rig.status("u0") == "unconfirmed"
    assert await rig.status("u1") == "queued", "later mail waits behind it"

    # A late confirmation still counts.
    await rig.confirm("w1", rig.sender.typed[0][1])
    assert await rig.status(first.message.id) == "delivered"


async def test_a_refused_delivery_goes_back_to_the_queue_with_a_pause(rig):
    rig.agent("w1")
    sent = await rig.send()
    rig.sender.refuse = PromptRefusedError("trust dialog on screen")
    await rig.delivery.tick()
    assert await rig.status(sent.message.id) == "queued"

    rig.sender.refuse = None
    await rig.delivery.tick()               # inside the backoff: no attempt
    assert rig.sender.typed == []
    rig.clock.now += 6
    await rig.delivery.tick()
    assert len(rig.sender.typed) == 1


async def test_a_message_left_delivering_by_a_crash_becomes_unconfirmed(rig, db):
    conn, _ = db
    rig.agent("w1")
    sent = await rig.send()
    await rig.store.set_status(sent.message.id, "delivering")  # the daemon died here

    fresh = DeliveryService(Settings(), store=MailboxStore(conn), events=rig.sink,
                            run_id="r", agent_state=rig.views.get, sender=rig.sender,
                            clock=rig.clock)
    await fresh.recover()
    await fresh.tick()
    assert await rig.status(sent.message.id) == "unconfirmed"
    assert rig.sender.typed == [], "it may already have landed; never re-typed"


def test_a_delivery_is_one_line_with_the_marker_first():
    # requires_reply as MailboxService.send derives it for a request.
    message = Message(id="m9", **{"from": "brain", "to": "w1"}, act="request",
                      requires_reply=True, orchestration="assign",
                      subject="Fix\nit", body="line one\n\nline   two")
    text = format_delivery(message)
    assert "\n" not in text
    assert text.startswith("[fleetview:m9] from brain (assign/request, reply expected)")
    assert text.endswith("Fix it: line one line two")


# --- waiting_on_inbox ---------------------------------------------------------------


def _inbox_flags(rig):
    return [e for e in rig.sink.of(EventType.TERMINAL_STATUS_CHANGED)
            if e.payload["status"] == AgentState.WAITING_ON_INBOX]


async def test_waiting_on_inbox_fires_once_past_the_threshold(rig):
    rig.agent("w1")
    rig.sender.refuse = PromptRefusedError("pane will not take input")
    await rig.send()
    await rig.delivery.tick()
    rig.clock.now += 14
    await rig.delivery.tick()
    assert _inbox_flags(rig) == []

    rig.clock.now += 2
    await rig.delivery.tick()
    await rig.delivery.tick()
    [flag] = _inbox_flags(rig)
    assert flag.agent_id == "w1"
    assert flag.payload["undelivered"] == 1


async def test_a_healthy_delivery_never_raises_waiting_on_inbox(rig):
    rig.agent("w1")
    await rig.send()
    await rig.delivery.tick()
    rig.clock.now += 1
    await rig.confirm("w1", rig.sender.typed[0][1])
    rig.clock.now += 60
    await rig.delivery.tick()
    assert _inbox_flags(rig) == []


async def test_waiting_on_inbox_never_fires_for_a_rate_limited_agent(rig):
    """Parked, not faulty (§8.5 req 2). Mail waits for the window to reset."""
    rig.agent("w1", AgentState.RATE_LIMITED)
    await rig.send()
    for _ in range(10):
        await rig.delivery.tick()
        rig.clock.now += 10
    assert _inbox_flags(rig) == []
    assert rig.sender.typed == []


async def test_waiting_on_inbox_is_still_deliverable_and_re_arms(rig):
    rig.agent("w1")
    rig.sender.refuse = PromptRefusedError("not yet")
    await rig.send(id="w0")
    await rig.delivery.tick()
    rig.clock.now += 16
    await rig.delivery.tick()
    assert len(_inbox_flags(rig)) == 1
    rig.views["w1"].state = AgentState.WAITING_ON_INBOX  # what the projection does

    rig.sender.refuse = None
    rig.clock.now += 6  # past the refusal backoff
    await rig.delivery.tick()
    assert len(rig.sender.typed) == 1, "a flagged receiver can still be delivered to"
    await rig.confirm("w1", rig.sender.typed[0][1])
    rig.views["w1"].state = AgentState.IDLE
    await rig.delivery.tick()  # nothing owed: the flag clears

    rig.sender.refuse = PromptRefusedError("again")
    await rig.send(id="w1-second")
    await rig.delivery.tick()
    rig.clock.now += 16
    await rig.delivery.tick()
    assert len(_inbox_flags(rig)) == 2


# --- the projection draws it --------------------------------------------------------


async def test_the_canvas_gets_an_edge_that_closes_on_delivery(rig):
    rig.agent("w1")
    await rig.send(orchestration="assign")
    await rig.delivery.tick()
    await rig.confirm("w1", rig.sender.typed[0][1])

    projection = FleetProjection(settings=Settings())
    for event in rig.sink.events:
        projection.apply(event)
    [edge] = projection.snapshot().edges
    assert (edge.source, edge.target, edge.orchestration) == ("brain", "w1", "assign")
    assert edge.state == "closed"


async def test_mail_to_the_operator_draws_no_edge(rig):
    await rig.send(**{"from": "w1", "to": "human"})
    projection = FleetProjection(settings=Settings())
    for event in rig.sink.events:
        projection.apply(event)
    assert projection.snapshot().edges == []


async def test_the_inbox_state_reaches_the_projection(rig):
    rig.agent("w1")
    rig.sender.refuse = PromptRefusedError("x")
    await rig.send()
    await rig.delivery.tick()
    rig.clock.now += 16
    await rig.delivery.tick()
    projection = FleetProjection(settings=Settings())
    projection.apply(FleetViewEvent(run_id="r", agent_id="w1", channel="hook",
                                    event_type=EventType.AGENT_READY))
    for event in rig.sink.events:
        projection.apply(event)
    assert projection.agent("w1").state is AgentState.WAITING_ON_INBOX
