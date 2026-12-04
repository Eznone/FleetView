"""The hook plane's HTTP surface, served over a Unix socket.

§3.3 describes the hook shim as POSTing to a Unix domain socket, and that is
exactly what this is: an ordinary FastAPI app that uvicorn binds to
``~/.fleetview/daemon.sock`` rather than a TCP port. The socket's file
permissions are the access control, and this app holds **every route that
mutates anything** — ingest, tap attach, tap detach, cap-override record, the
mailbox. Since Phase 4 it also serves the fleet read surface
(:mod:`fleetview.daemon.read_api`) to the native desktop app.

That last sentence used to read "nothing is listening on the network".
Phase 2 spends that, because a browser cannot dial an AF_UNIX socket
(`PHASE_2.md`). What replaces it is a split rather than a weakening: the
daemon runs a *second* listener on 127.0.0.1 (:mod:`fleetview.daemon.ui_app`)
which is read-only, loopback-only and `Host`-validated, and which
`test_no_mutating_route_is_reachable_over_tcp` keeps that way by walking its
route table. Nothing below is reachable over TCP. Adding a mutating route to
the other app dissolves the argument; the Phase 5 control plane has to make
that case on its own terms.

``POST /v1/events`` is both the hook plane's ingest and the reply channel for
``PreToolUse``. The response is a *policy* decision only: Phase 1 has no policy
engine, so it always answers "no opinion", and the CLI's own permission prompt
handles every case (§3.5.1).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from fleetview.bus import EventBus
from fleetview.config import Settings
from fleetview.daemon.translate import translate
from fleetview.ids import new_event_id
from fleetview.mailbox.service import MailboxError
from fleetview.mcp.tools import format_inbox
from fleetview.schema.events import EventType, FleetViewEvent
from fleetview.schema.messages import Act, Message, Orchestration
from fleetview.daemon.read_api import WebSocketRegistry, add_read_routes, fleet_health
from fleetview.spawn.cap import ACKNOWLEDGEMENT, CAP_RULE, OVERRIDE_ENDPOINT
from fleetview.spawn.tmux import TerminalTapError, find_agent_sessions
from fleetview.terminal.supervisor import NullTerminalSupervisor
from fleetview.store import EventStore

log = logging.getLogger(__name__)


def create_app(
    store: EventStore | None = None,
    *,
    bus: EventBus | None = None,
    settings: Settings | None = None,
    run_id: str | None = None,
    lifespan: Any = None,
) -> FastAPI:
    """Build the app.

    Handlers reach the store through ``request.app.state`` rather than closing
    over it, because the daemon opens the database in a **lifespan** (see
    ``server.py``) and therefore has no store to pass in at construction time.

    That indirection is load-bearing, not taste. uvicorn's ``capture_signals``
    re-raises SIGTERM to the default handler once ``serve()`` returns, so any
    cleanup written after ``await server.serve()`` never runs — the process is
    already gone. Shutdown work has to happen inside the lifespan, while
    uvicorn still owns the process. Symptom when this is wrong: queued events
    are lost and the SQLite WAL is never checkpointed, on every single stop.
    """
    app = FastAPI(title="FleetView daemon", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.store = store
    app.state.bus = bus
    app.state.settings = settings or Settings()
    # Replaced by the lifespan when the daemon runs for real. Defaulted here so
    # an app built directly — which the tests do, and which has no FIFOs to own
    # — still answers every route instead of raising AttributeError.
    app.state.chunks = None
    app.state.terminals = NullTerminalSupervisor()
    app.state.mailbox = None
    app.state.projection = None
    app.state.clients = WebSocketRegistry()
    #: Who has a tmux pane (push delivery) versus not (pull delivery). The
    #: tmux registry in the real daemon; replaced in tests.
    app.state.pane_agents = lambda: set(find_agent_sessions())
    # One daemon process is one run, for now. Phase 3 scopes runs to a fleet
    # the operator actually started; until then this keeps sequences coherent.
    app.state.run_id = run_id or new_event_id()

    @app.get("/v1/health")
    async def health(request: Request) -> dict[str, Any]:
        # `pending` in here is the load gate's stall signal: a queue that grows
        # monotonically is what "the daemon is not keeping up" looks like.
        return await fleet_health(request.app.state, request.app.state.settings,
                                  request.app.state.clients)

    # The fleet read surface -- snapshot, events, terminal history and the two
    # live sockets -- for the native desktop app (Phase 4), which dials this
    # socket directly. Shared with the TCP UI app while that still exists.
    add_read_routes(app, state_of=lambda conn: conn.app.state)

    @app.post("/v1/events")
    async def ingest(request: Request) -> dict[str, Any]:
        envelope = await request.json()

        event = translate(envelope, default_run_id=request.app.state.run_id)
        if event is None:
            # An unrecognised hook type. A CLI update must not be able to make
            # ingest fail; log it and move on.
            log.info("ignoring unknown hook: %r", (envelope.get("hook") or {}).get("hook_event_name"))
            return _no_opinion()

        request.app.state.store.append(event)

        # Return path (a) for the attached brain (§3.3.1): its own
        # UserPromptSubmit collects any mail waiting for it, and the shim
        # hands it to Claude as `additionalContext`. Only for an envelope the
        # brain's hook config marks as attached, and only on this one hook, so
        # the PreToolUse hot path the load gate measures never touches the
        # mailbox.
        mailbox = request.app.state.mailbox
        if (
            mailbox is not None
            and envelope.get("attached")
            and (envelope.get("hook") or {}).get("hook_event_name") == "UserPromptSubmit"
            and event.agent_id
        ):
            collected = await mailbox.collect(event.agent_id)
            if collected:
                return {**_no_opinion(),
                        "additionalContext": format_inbox([m.to_wire() for m in collected])}
        return _no_opinion()

    # --- the mailbox (§5.5): what fleetview-mcp talks to --------------------

    @app.post("/v1/messages", status_code=201)
    async def post_message(request: Request, body: MessageRequest) -> dict[str, Any]:
        mailbox = request.app.state.mailbox
        if mailbox is None:
            raise HTTPException(status_code=503, detail="the mailbox is not running")
        if body.orchestration == "assign":
            # §3.3: `assign` targets an existing live worker. It does not spawn.
            # Spawn-on-assign comes later, through the concurrency cap.
            projection = request.app.state.projection
            view = projection.fleet.agent(body.recipient) if projection else None
            if view is None or view.terminated:
                live = sorted(
                    a.agent_id for a in (projection.fleet.snapshot().agents if projection else [])
                    if not a.terminated and a.agent_id != body.sender
                )
                raise HTTPException(status_code=422, detail=(
                    f"no live worker named {body.recipient!r}; assign does not create workers. "
                    f"Live: {', '.join(live) or 'none'}"
                ))
        try:
            result = await mailbox.send(Message(**body.model_dump(exclude_none=True)))
        except MailboxError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"message": result.message.to_wire(), "duplicate": result.duplicate}

    @app.post("/v1/messages/collect")
    async def collect_messages(request: Request, body: CollectRequest) -> dict[str, Any]:
        """Return path (b): `list_agents` collects the caller's waiting mail.

        Only for an agent with no tmux pane. A worker's mail is typed into its
        pane by the delivery loop, and letting it be collected here as well
        could deliver the same message twice.
        """
        mailbox = request.app.state.mailbox
        if mailbox is None:
            raise HTTPException(status_code=503, detail="the mailbox is not running")
        panes = await asyncio.to_thread(request.app.state.pane_agents)
        if body.agent_id in panes:
            return {"messages": [], "note": "delivered into your pane, not collected"}
        collected = await mailbox.collect(body.agent_id)
        return {"messages": [m.to_wire() for m in collected]}

    @app.get("/v1/fleet")
    async def fleet(request: Request) -> dict[str, Any]:
        """Who is live, for `list_agents`. From the projection, never the DB."""
        projection = request.app.state.projection
        if projection is None:
            raise HTTPException(status_code=503, detail="projection is not running")
        return {"agents": [
            {"agentId": a.agent_id, "state": a.state, "provider": a.provider,
             "currentTool": a.current_tool, "terminated": a.terminated}
            for a in projection.fleet.snapshot().agents
        ]}

    # --- the concurrency cap (§8.5 requirement 1) ---------------------------
    #
    # The CLI enforces the cap against tmux; this route is only where an
    # acknowledged override is *recorded*. It is here, on the Unix socket,
    # because it writes to the log -- the TCP app stays GET-only.

    @app.post(OVERRIDE_ENDPOINT, status_code=201)
    async def record_cap_override(request: Request, body: CapOverrideRequest) -> dict[str, Any]:
        # Re-checked here rather than trusted from the CLI: this route is what
        # makes an override legitimate in the log, so it must not record one
        # that was never acknowledged or that raises nothing.
        if body.acknowledgement.strip() != ACKNOWLEDGEMENT:
            raise HTTPException(status_code=422, detail=f'acknowledgement must be "{ACKNOWLEDGEMENT}"')
        if body.limit <= body.configured:
            raise HTTPException(status_code=422, detail="an override must raise the cap")

        event = FleetViewEvent(
            run_id=request.app.state.run_id,
            agent_id=body.agent_id,
            channel="daemon",
            event_type=EventType.POLICY_RULE_UPDATED,
            payload={
                "rule": CAP_RULE,
                "configured": body.configured,
                "limit": body.limit,
                "live_agents": body.live_agents,
                "acknowledgement": body.acknowledgement.strip(),
            },
        )
        request.app.state.store.append(event)
        return {"recorded": True, "eventId": event.id}

    # --- the terminal plane (channel B) ------------------------------------
    #
    # The daemon owns the FIFO, so it owns the tap. Spawning still lives in the
    # CLI: this route is the fast path so `fleetview spike` does not wait a
    # reconcile interval, and tmux remains the registry either way.

    @app.post("/v1/terminals", status_code=201)
    async def attach_terminal(request: Request, body: AttachRequest) -> dict[str, Any]:
        try:
            handle = await request.app.state.terminals.attach(
                body.agent_id, body.tmux_session
            )
        except TerminalTapError as exc:
            # "no such session" is the caller's mistake; a tap that would not
            # verify is a conflict with the live state of the pane.
            status = 404 if "no tmux session" in str(exc) else 409
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        return {
            "agentId": handle.agent_id,
            "tmuxSession": handle.tmux_session,
            "fifo": str(handle.fifo),
            "attachedAt": handle.attached_at.isoformat(),
        }

    @app.delete("/v1/terminals/{agent_id}")
    async def detach_terminal(request: Request, agent_id: str) -> dict[str, Any]:
        return {"detached": await request.app.state.terminals.detach(agent_id)}

    @app.get("/v1/terminals")
    async def list_terminals(request: Request) -> list[dict[str, Any]]:
        return request.app.state.terminals.status()

    return app


class AttachRequest(BaseModel):
    """Body of POST /v1/terminals.

    camelCase on the wire and ``extra="forbid"``, matching
    :mod:`fleetview.schema.events` — a typo'd field should be a 422, not a
    silently ignored key that leaves the caller thinking it asked for something
    it did not.
    """

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid"
    )

    agent_id: str
    tmux_session: str


class MessageRequest(BaseModel):
    """Body of POST /v1/messages. §5.5's field names, `from`/`to` included.

    Only what a *sender* may say. `hops`, `requires_reply`, `status` and
    `delivered_at` are absent on purpose: the mailbox derives them, and
    `extra="forbid"` turns an attempt to supply one into a 422 rather than a
    silently ignored field.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    id: str | None = None
    conversation: str | None = None
    in_reply_to: str | None = None
    sender: str = Field(alias="from")
    recipient: str = Field(alias="to")
    act: Act
    orchestration: Orchestration = "send_message"
    subject: str = ""
    body: str
    needs_human: bool = False


class CollectRequest(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    agent_id: str


class CapOverrideRequest(BaseModel):
    """Body of POST /v1/policy/cap-override. See :mod:`fleetview.spawn.cap`."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid"
    )

    agent_id: str
    configured: int
    limit: int
    live_agents: int
    acknowledgement: str


def _no_opinion() -> dict[str, Any]:
    """FleetView's policy layer has nothing to say about this call.

    Deliberately NOT ``{"permissionDecision": "allow"}``. An allow would
    suppress the CLI's own permission prompt and leave the fleet running with
    the vendor guardrail switched off — the full-bypass posture §3.5.1 rejects.
    The policy engine that can answer "deny" arrives in Phase 5; until then the
    honest answer is silence.
    """
    return {"permissionDecision": None}
