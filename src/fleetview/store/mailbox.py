"""The mailbox repository -- the only module that writes `messages` SQL.

Deliberately *not* the event store's group-commit pattern. Every operation
here commits before it returns, on a connection opened at
``synchronous=FULL``. Mail is a handful of rows a minute, and the property it
must have is the opposite of telemetry's: once the daemon has said "queued" or
"delivered", that must survive a power cut. Telemetry can lose its last 50 ms
on power loss (§4.1). A message cannot.

That connection is separate from the event store's. ``synchronous`` is set per
connection, and putting FULL on the shared one would make every event batch
pay a full fsync, which is a cost the ingest gate has no headroom for
(CONTEXT finding 10). Both connections share the WAL; ``busy_timeout`` covers
the rare moment both want the write lock.
"""

from __future__ import annotations

from datetime import datetime

import aiosqlite

from fleetview.schema.messages import UNDELIVERED, Message

_COLUMNS = (
    "id", "conversation", "in_reply_to", "sender", "recipient", "act", "orchestration",
    "subject", "body", "hops", "requires_reply", "needs_human", "status",
    "created_at", "delivered_at",
)

_INSERT = (
    f"INSERT OR IGNORE INTO messages ({', '.join(_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in _COLUMNS)})"
)

#: FIFO per receiver. `id` breaks ties because UUIDv7 sorts by creation time.
_ORDER = "ORDER BY created_at, id"


def _row(row: aiosqlite.Row) -> Message:
    return Message(
        id=row["id"],
        conversation=row["conversation"],
        in_reply_to=row["in_reply_to"],
        sender=row["sender"],
        recipient=row["recipient"],
        act=row["act"],
        orchestration=row["orchestration"],
        subject=row["subject"],
        body=row["body"],
        hops=row["hops"],
        requires_reply=bool(row["requires_reply"]),
        needs_human=bool(row["needs_human"]),
        status=row["status"],
        created_at=row["created_at"],
        delivered_at=row["delivered_at"],
    )


class MailboxStore:
    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def insert(self, message: Message) -> bool:
        """Store a message. False if its id was already present (a no-op)."""
        values = (
            message.id, message.conversation, message.in_reply_to, message.sender,
            message.recipient, message.act, message.orchestration, message.subject,
            message.body, message.hops, int(message.requires_reply),
            int(message.needs_human), message.status, message.created_at.isoformat(),
            message.delivered_at.isoformat() if message.delivered_at else None,
        )
        cursor = await self._conn.execute(_INSERT, values)
        await self._conn.commit()
        return cursor.rowcount == 1

    async def get(self, message_id: str) -> Message | None:
        async with self._conn.execute(
            "SELECT * FROM messages WHERE id = ?", (message_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return _row(row) if row else None

    async def set_status(
        self, message_id: str, status: str, *, delivered_at: datetime | None = None
    ) -> None:
        if delivered_at is None:
            await self._conn.execute(
                "UPDATE messages SET status = ? WHERE id = ?", (status, message_id)
            )
        else:
            await self._conn.execute(
                "UPDATE messages SET status = ?, delivered_at = ? WHERE id = ?",
                (status, delivered_at.isoformat(), message_id),
            )
        await self._conn.commit()

    async def undelivered(self, recipient: str | None = None) -> list[Message]:
        """Messages still owed to a receiver, oldest first."""
        marks = ", ".join("?" for _ in UNDELIVERED)
        sql = f"SELECT * FROM messages WHERE status IN ({marks})"
        params: list = list(UNDELIVERED)
        if recipient is not None:
            sql += " AND recipient = ?"
            params.append(recipient)
        async with self._conn.execute(f"{sql} {_ORDER}", params) as cursor:
            return [_row(r) for r in await cursor.fetchall()]

    async def with_status(self, status: str) -> list[Message]:
        async with self._conn.execute(
            f"SELECT * FROM messages WHERE status = ? {_ORDER}", (status,)
        ) as cursor:
            return [_row(r) for r in await cursor.fetchall()]

    async def count(self) -> int:
        async with self._conn.execute("SELECT COUNT(*) FROM messages") as cursor:
            (n,) = await cursor.fetchone()
        return n
