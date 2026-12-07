"""Normalized Omnichannel Adapter abstractions (Email, WhatsApp, Instagram, Messenger, SMS)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import datetime
from typing import Any, Mapping


@dataclass(slots=True)
class InboundChannelMessage:
    """Canonical inbound event emitted by every channel adapter."""

    channel: str
    external_thread_id: str
    external_message_id: str
    sender_external_id: str
    text: str
    sender_name: str | None = None
    sender_email: str | None = None
    sender_phone: str | None = None
    subject: str | None = None
    attachments: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    received_at: datetime.datetime = field(
        default_factory=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )


@dataclass(slots=True)
class OutboundChannelPayload:
    """Canonical outbound reply dispatched to an external customer channel."""

    recipient_external_id: str
    text: str
    thread_id: str | None = None
    subject: str | None = None
    reply_to_message_id: str | None = None
    from_address: str | None = None
    sender_name: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ChannelDeliveryResult:
    """Outcome of dispatching an outbound message through a channel adapter."""

    ok: bool
    status: str  # "sent" | "queued_adapter_stub" | "failed"
    external_message_id: str | None = None
    detail: str | None = None


class ChannelAdapter(ABC):
    """Abstract base class implemented by all omnichannel connectors."""

    channel: str = "unknown"

    @abstractmethod
    def verify_signature(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
        secret: str | None,
    ) -> bool:
        """Fail-closed webhook signature validation when a channel secret is configured."""

    @abstractmethod
    def parse_inbound_webhook(
        self,
        headers: Mapping[str, str],
        payload: dict[str, Any],
    ) -> list[InboundChannelMessage]:
        """Convert raw channel webhook JSON into normalized InboundChannelMessage objects."""

    @abstractmethod
    async def send_outbound(
        self,
        config: dict[str, Any],
        credentials: dict[str, Any],
        payload: OutboundChannelPayload,
    ) -> ChannelDeliveryResult:
        """Send an outbound reply using channel credentials (or clean dry-run stub)."""
