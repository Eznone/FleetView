"""Inter-agent messaging: the mailbox and idle-gated delivery (§2.2, §5.5)."""

from fleetview.mailbox.delivery import DeliveryService, TmuxSender, delivery_marker, format_delivery
from fleetview.mailbox.service import MailboxError, MailboxService, SendResult

__all__ = [
    "DeliveryService",
    "MailboxError",
    "MailboxService",
    "SendResult",
    "TmuxSender",
    "delivery_marker",
    "format_delivery",
]
