"""Persistence. All SQL in FleetView lives under this package (§4.1)."""

from fleetview.store.db import apply_schema, connect
from fleetview.store.events import EventStore
from fleetview.store.mailbox import MailboxStore
from fleetview.store.terminal import TerminalChunk, TerminalChunkStore

__all__ = [
    "EventStore",
    "MailboxStore",
    "TerminalChunk",
    "TerminalChunkStore",
    "apply_schema",
    "connect",
]
