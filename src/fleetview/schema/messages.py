"""The inter-agent message (PROJECT_PLAN.md §5.5).

MD's FIPA-lite speech act plus CAO's orchestration type. On the wire the
sender and receiver are ``from`` and ``to``, as §5.5 writes them; in Python
they are ``sender``/``recipient``, because ``from`` is a keyword.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from fleetview.ids import new_event_id

Act = Literal["request", "inform", "propose", "query", "agree", "refuse", "done"]
Orchestration = Literal["send_message", "handoff", "assign"]
MessageStatus = Literal[
    "queued", "delivering", "delivered", "acknowledged", "escalated", "unconfirmed"
]

#: §5.5, MD's anti-livelock rule verbatim: only these obligate a reply.
#: `inform` and `done` are terminal, so two agents exchanging them cannot
#: ping-pong forever.
REPLY_OBLIGATING: frozenset[str] = frozenset({"request", "query", "propose"})

#: Addressed to the operator rather than an agent: stored, escalated, never
#: typed into a pane.
HUMAN = "human"
#: §5.5 lists it; nothing delivers it yet. Refused rather than half-done.
BROADCAST = "broadcast"

#: Still owed to its receiver. `unconfirmed` counts: the receiver may never
#: have seen it, which is exactly what `waiting_on_inbox` exists to surface.
UNDELIVERED: tuple[str, ...] = ("queued", "delivering", "unconfirmed")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Message(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    id: str = Field(default_factory=new_event_id)
    conversation: str = Field(default_factory=new_event_id)
    in_reply_to: str | None = None
    sender: str = Field(alias="from")
    recipient: str = Field(alias="to")
    act: Act
    orchestration: Orchestration = "send_message"
    subject: str = ""
    body: str
    hops: int = 0
    requires_reply: bool = False
    needs_human: bool = False
    status: MessageStatus = "queued"
    created_at: datetime = Field(default_factory=_utcnow)
    delivered_at: datetime | None = None

    def to_wire(self) -> dict:
        return self.model_dump(by_alias=True, mode="json")
