"""Accepting a message: the anti-livelock rules live here (§5.5).

MD's rules, verbatim from §5.5 and enforced here rather than trusted from the
sender:

- Only ``request``/``query``/``propose`` obligate a reply. ``requires_reply``
  is *derived* from the act. A sender cannot mark an ``inform`` as needing an
  answer and start a loop.
- Every reply increments ``hops``. The count is computed from the parent
  message in the store, never taken from the sender.
- Past ``mailbox_hop_cap`` the message is stored as ``escalated``, an event is
  raised for the operator, and it is **not delivered** (§6 clause 6).
- Re-seeing a processed id is a no-op. A retried MCP call cannot deliver twice.

Accepting a message records it durably and emits ``message.inter_agent.sent``.
Delivering it is :mod:`fleetview.mailbox.delivery`'s job, and only happens when
the receiver is idle.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone

from fleetview.config import Settings
from fleetview.controlchars import control_chars, describe
from fleetview.schema.events import EventType, FleetViewEvent
from fleetview.schema.messages import BROADCAST, HUMAN, REPLY_OBLIGATING, Message
from fleetview.store.mailbox import MailboxStore


class MailboxError(ValueError):
    """A message the mailbox will not accept. The text names the remedy."""


@dataclass(frozen=True)
class SendResult:
    message: Message
    #: The id had been seen before; nothing was stored or emitted.
    duplicate: bool = False

    @property
    def escalated(self) -> bool:
        return self.message.status == "escalated"


class MailboxService:
    def __init__(self, store: MailboxStore, *, events, run_id: str, settings: Settings) -> None:
        self._store = store
        self._events = events
        self._run_id = run_id
        self._settings = settings
        # Serialises "seen this id?" + "who is the parent?" + insert, so two
        # concurrent sends of one id cannot both pass the check.
        self._lock = asyncio.Lock()

    @property
    def store(self) -> MailboxStore:
        return self._store

    async def send(self, incoming: Message) -> SendResult:
        if incoming.recipient == BROADCAST:
            raise MailboxError("broadcast is not supported yet; address one agent")
        if incoming.recipient == incoming.sender:
            raise MailboxError("an agent cannot message itself")
        # Tabs and newlines are ordinary text (delivery folds them to spaces).
        # Any other control or format character could act as a keystroke in
        # the receiving agent's pane (fleetview.controlchars): refused, not
        # silently cleaned, so the sender learns its message was malformed.
        bad = control_chars(incoming.subject + incoming.body, allow="\t\n\r")
        if bad:
            raise MailboxError(
                f"message contains control or invisible formatting characters "
                f"({describe(bad)}); send plain text"
            )
        if len(incoming.subject) + len(incoming.body) > self._settings.message_max_chars:
            raise MailboxError(
                f"message is over {self._settings.message_max_chars} characters. Write the "
                f"spec to a file and send its absolute path instead (§6 clause 4)."
            )

        async with self._lock:
            existing = await self._store.get(incoming.id)
            if existing is not None:
                return SendResult(existing, duplicate=True)

            parent = await self._store.get(incoming.in_reply_to) if incoming.in_reply_to else None
            if parent is not None:
                hops = parent.hops + 1
                conversation = parent.conversation
            else:
                # A reply to a message this mailbox never saw still counts as
                # a reply, so it cannot reset the chain to zero.
                hops = 1 if incoming.in_reply_to else 0
                conversation = incoming.conversation

            over_cap = hops > self._settings.mailbox_hop_cap
            to_human = incoming.recipient == HUMAN
            message = incoming.model_copy(update={
                "hops": hops,
                "conversation": conversation,
                "requires_reply": incoming.act in REPLY_OBLIGATING,
                "needs_human": incoming.needs_human or over_cap or to_human,
                "status": "escalated" if (over_cap or to_human) else "queued",
                "delivered_at": None,
            })

            if not await self._store.insert(message):  # lost a race to the same id
                return SendResult(await self._store.get(message.id) or message, duplicate=True)

            self._emit(EventType.MESSAGE_SENT, message.sender, _edge(message) | {
                "act": message.act,
                "hops": message.hops,
                "requires_reply": message.requires_reply,
                "status": message.status,
                "subject": message.subject,
            })
            if message.status == "escalated":
                reason = "hop_cap_exceeded" if over_cap else "addressed_to_human"
                self._emit(EventType.HUMAN_INTERVENTION_REQUESTED, message.sender, {
                    "reason": reason,
                    "message_id": message.id,
                    "conversation": message.conversation,
                    "hops": message.hops,
                    "hop_cap": self._settings.mailbox_hop_cap,
                    "message": (
                        f"conversation {message.conversation} reached {message.hops} hops "
                        f"(cap {self._settings.mailbox_hop_cap}); not delivered"
                        if over_cap else f"{message.sender} asks the operator: {message.subject}"
                    ),
                })

            if parent is not None and parent.recipient == message.sender \
                    and parent.status == "delivered":
                # The receiver answered: the original is acknowledged.
                await self._store.set_status(parent.id, "acknowledged")
                self._emit(EventType.MESSAGE_ACKNOWLEDGED, parent.recipient,
                           _edge(parent) | {"reply_id": message.id})

            return SendResult(message)

    async def collect(self, agent_id: str) -> list[Message]:
        """Pull delivery, for a receiver with no pane to type into: the
        attached brain (§3.3.1). Its queued mail is handed over in a hook's
        `additionalContext` or a `list_agents` result, and is marked delivered
        as it is handed over, because the reply carrying it *is* the delivery.

        Callers must only use this for agents that are not in the tmux registry.
        Those get push delivery, and both paths together could deliver twice.
        """
        async with self._lock:
            queued = [m for m in await self._store.undelivered(agent_id) if m.status == "queued"]
            now = datetime.now(timezone.utc)
            for message in queued:
                await self._store.set_status(message.id, "delivered", delivered_at=now)
                self._emit(EventType.MESSAGE_DELIVERED, agent_id, _edge(message) | {"via": "pull"})
            return [m.model_copy(update={"status": "delivered", "delivered_at": now}) for m in queued]

    def _emit(self, kind: EventType, agent_id: str, payload: dict) -> None:
        self._events.append(FleetViewEvent(
            run_id=self._run_id, agent_id=agent_id, channel="daemon",
            event_type=kind, payload=payload,
        ))


def _edge(message: Message) -> dict:
    """What the projection's edge fold reads (`projection/fleet.py`). The body
    is left out on purpose: it can be long, and it can hold anything an agent
    read (item 7 scrubs the browser view, but the log need not carry it twice)."""
    return {
        "message_id": message.id,
        "from": message.sender,
        "to": message.recipient,
        "orchestration": message.orchestration,
        "conversation": message.conversation,
    }
