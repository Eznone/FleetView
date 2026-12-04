"""Idle-gated delivery (§2.2, CAO's InboxService) and `waiting_on_inbox` (§5.3).

A message is typed into a receiver's pane **only** when the projection says
the receiver is ``idle`` (or already flagged ``waiting_on_inbox``) with no tool
in flight. That gate is what keeps a delivery from landing in the middle of a
turn, and it is also what keeps mail away from an agent that is
``rate_limited`` (§8.5 req 2: parked, not prodded) or sitting at the trust
dialog (Phase 0 F1: its default answer kills the agent).

**"Typed" is not "delivered."** Phase 0 F2's lesson is that ``send-keys`` can
report success for a turn that never happened. Each delivery therefore carries
a marker (:func:`delivery_marker`), and a message becomes ``delivered`` only
when a ``UserPromptSubmit`` from that receiver comes back carrying it. Until
then it is ``delivering``, and after ``delivery_confirm_timeout_s`` it is
``unconfirmed``.

**An unconfirmed message is never re-sent automatically.** Re-typing it could
produce a duplicate turn, and that is a worse failure than a stuck one. It
stays at the head of that receiver's queue, which holds back later mail and
keeps the order intact, and the receiver goes ``waiting_on_inbox``, which is the
fault state §5.3 defines for exactly this. Re-delivery belongs to the Phase 5
wake watchdog and its guards. A late confirmation still marks it delivered.

One receiver gets one message at a time. The next goes only after the first is
confirmed and the receiver is idle again.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Protocol

from fleetview.config import Settings
from fleetview.controlchars import strip_control
from fleetview.schema.events import AgentState, EventType, FleetViewEvent
from fleetview.schema.messages import Message
from fleetview.store.mailbox import MailboxStore

log = logging.getLogger(__name__)

#: Only these states may receive. Everything else -- running, waiting on a
#: tool, a human, a subagent, the trust dialog, a quota wall, failed -- waits.
DELIVERABLE_STATES = frozenset({AgentState.IDLE, AgentState.WAITING_ON_INBOX})

#: After a pane refuses a delivery (no session, a trust screen), wait this long
#: before trying that receiver again rather than hammering it every tick.
_REFUSAL_BACKOFF_S = 5.0

_SPACE_RE = re.compile(r"\s+")


class Sender(Protocol):
    def deliver(self, agent_id: str, text: str) -> None: ...


def delivery_marker(message_id: str) -> str:
    return f"[fleetview:{message_id}]"


def format_delivery(message: Message) -> str:
    """One line, marker first. Newlines would submit early (`send_prompt`
    refuses them), and the marker is what confirmation looks for.

    Control and format characters are stripped after whitespace is folded.
    The mailbox already refuses them in a subject or body; this also covers
    the sender name and anything older in the store, so a message can never
    reach `send_prompt` carrying a keystroke (fleetview.controlchars)."""
    reply = ", reply expected" if message.requires_reply else ""
    subject = f"{message.subject}: " if message.subject else ""
    text = (
        f"{delivery_marker(message.id)} from {message.sender} "
        f"({message.orchestration}/{message.act}{reply}) {subject}{message.body}"
    )
    return strip_control(_SPACE_RE.sub(" ", text)).strip()


class TmuxSender:
    """The real sender: `send_prompt` into the receiver's tmux pane.

    Synchronous (libtmux shells out). The delivery service calls it through
    ``asyncio.to_thread`` (CONTEXT finding 8).
    """

    def __init__(self, *, pause: float) -> None:
        self._pause = pause

    def deliver(self, agent_id: str, text: str) -> None:
        import libtmux

        from fleetview.spawn.tmux import PromptRefusedError, find_agent_sessions, send_prompt

        session_name = find_agent_sessions().get(agent_id)
        if session_name is None:
            raise PromptRefusedError(f"no live tmux session for agent {agent_id!r}")
        session = libtmux.Server().sessions.get(session_name=session_name, default=None)
        if session is None:
            raise PromptRefusedError(f"tmux session {session_name!r} vanished")
        send_prompt(session, text, pause=self._pause)


class DeliveryService:
    def __init__(
        self,
        settings: Settings,
        *,
        store: MailboxStore,
        events,
        run_id: str,
        agent_state: Callable[[str], object | None],
        sender: Sender,
        bus=None,
        clock: Callable[[], float] = time.monotonic,
        pane_agents: Callable[[], set[str]] | None = None,
    ) -> None:
        #: Who has a pane to type into: the tmux registry. Anyone else (the
        #: attached brain) is pull-delivered by `MailboxService.collect`, and
        #: is neither typed at nor counted as `waiting_on_inbox`. None means
        #: "everyone has a pane", which the unit tests use.
        self._pane_agents = pane_agents
        self._settings = settings
        self._store = store
        self._events = events
        self._run_id = run_id
        self._agent_state = agent_state
        self._sender = sender
        self._bus = bus
        self._clock = clock
        #: receiver -> (message id, confirm-by). At most one per receiver.
        self._awaiting: dict[str, tuple[str, float]] = {}
        #: receiver -> when it first sat idle with mail owed.
        self._stall_since: dict[str, float] = {}
        self._flagged: set[str] = set()
        self._backoff: dict[str, float] = {}
        self._sub = None
        self._tasks: list[asyncio.Task] = []

    # --- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        await self.recover()
        if self._bus is not None:
            self._sub = self._bus.subscribe("events")
        self._tasks = [asyncio.create_task(self._loop(), name="delivery-tick")]
        if self._sub is not None:
            self._tasks.append(asyncio.create_task(self._consume(), name="delivery-confirm"))

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks = []
        if self._sub is not None:
            self._bus.unsubscribe(self._sub)
            self._sub = None

    async def recover(self) -> None:
        """After a restart, a message left `delivering` may or may not have
        landed, and nothing can tell. It becomes `unconfirmed`, never re-sent."""
        for message in await self._store.with_status("delivering"):
            await self._store.set_status(message.id, "unconfirmed")
        for message in await self._store.with_status("unconfirmed"):
            # Still listen for it: a late UserPromptSubmit confirms it.
            self._awaiting.setdefault(message.recipient, (message.id, self._clock()))

    async def _loop(self) -> None:
        interval = self._settings.delivery_tick_ms / 1000.0
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("delivery tick failed")
            await asyncio.sleep(interval)

    async def _consume(self) -> None:
        while True:
            _topic, event = await self._sub.queue.get()
            if isinstance(event, FleetViewEvent):
                try:
                    await self.observe(event)
                except Exception:
                    log.exception("delivery confirmation failed")

    # --- the two entry points (public so tests drive them directly) --------

    async def observe(self, event: FleetViewEvent) -> None:
        """Confirm a delivery from the receiver's own `UserPromptSubmit`."""
        if event.event_type is not EventType.TASK_STARTED or event.agent_id is None:
            return
        pending = self._awaiting.get(event.agent_id)
        if pending is None:
            return
        message_id, _deadline = pending
        if delivery_marker(message_id) not in str(event.payload.get("prompt", "")):
            return
        del self._awaiting[event.agent_id]
        message = await self._store.get(message_id)
        if message is None or message.status in ("delivered", "acknowledged"):
            return
        await self._store.set_status(message_id, "delivered", delivered_at=datetime.now(timezone.utc))
        self._emit(EventType.MESSAGE_DELIVERED, message.recipient, {
            "message_id": message.id,
            "from": message.sender,
            "to": message.recipient,
            "orchestration": message.orchestration,
            "conversation": message.conversation,
        })

    async def tick(self) -> None:
        now = self._clock()
        owed: dict[str, list[Message]] = {}
        for message in await self._store.undelivered():
            owed.setdefault(message.recipient, []).append(message)

        for gone in set(self._stall_since) - set(owed):
            self._stall_since.pop(gone, None)
            self._flagged.discard(gone)

        panes = None
        if owed and self._pane_agents is not None:
            panes = await asyncio.to_thread(self._pane_agents)

        for recipient, messages in owed.items():
            if panes is not None and recipient not in panes:
                continue  # pull-delivered (the attached brain); see collect()
            if not self._deliverable(recipient):
                # Not idle: busy, parked or blocked. Neither deliver nor count
                # it as a stall. A rate-limited agent with mail is not a fault.
                self._stall_since.pop(recipient, None)
                self._flagged.discard(recipient)
                continue

            since = self._stall_since.setdefault(recipient, now)
            await self._advance(recipient, messages, now)

            if recipient not in self._flagged and now - since >= self._settings.inbox_stall_threshold_s:
                self._flagged.add(recipient)
                self._emit(EventType.TERMINAL_STATUS_CHANGED, recipient, {
                    "status": AgentState.WAITING_ON_INBOX,
                    "undelivered": len(messages),
                    "stalled_s": round(now - since, 1),
                    "head_message_id": messages[0].id,
                    "head_status": messages[0].status,
                })

    # --- internals ----------------------------------------------------------

    def _deliverable(self, recipient: str) -> bool:
        view = self._agent_state(recipient)
        if view is None or getattr(view, "terminated", False):
            return False
        return (
            getattr(view, "state", None) in DELIVERABLE_STATES
            and getattr(view, "current_tool", None) is None
        )

    async def _advance(self, recipient: str, messages: list[Message], now: float) -> None:
        head = messages[0]
        pending = self._awaiting.get(recipient)
        if pending is not None:
            message_id, deadline = pending
            if now >= deadline and head.id == message_id and head.status == "delivering":
                await self._store.set_status(message_id, "unconfirmed")
                log.warning("message %s to %s was typed but never confirmed", message_id, recipient)
            return  # one in flight per receiver, confirmed or not
        if head.status != "queued":
            return  # an unconfirmed head blocks the queue until someone acts
        if self._backoff.get(recipient, 0.0) > now:
            return

        await self._store.set_status(head.id, "delivering")
        # Registered *before* typing: `Enter` is the sender's last act, and the
        # receiver's UserPromptSubmit can come back before the call returns.
        self._awaiting[recipient] = (head.id, now + self._settings.delivery_confirm_timeout_s)
        try:
            await asyncio.to_thread(self._sender.deliver, recipient, format_delivery(head))
        except Exception as exc:
            # The pane refused (no session, a trust screen). Nothing was typed,
            # so it goes back to the queue, with a pause before the next try.
            self._awaiting.pop(recipient, None)
            await self._store.set_status(head.id, "queued")
            self._backoff[recipient] = now + _REFUSAL_BACKOFF_S
            log.info("delivery of %s to %s refused: %s", head.id, recipient, exc)

    def _emit(self, kind: EventType, agent_id: str, payload: dict) -> None:
        self._events.append(FleetViewEvent(
            run_id=self._run_id, agent_id=agent_id, channel="daemon",
            event_type=kind, payload=payload,
        ))
