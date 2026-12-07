"""Omnichannel adapter exports for Email, WhatsApp, Instagram, Messenger & SMS."""

from .adapters import (
    SUPPORTED_CHANNELS,
    EmailChannelAdapter,
    MetaSocialChannelAdapter,
    SmsChannelAdapter,
    WhatsAppChannelAdapter,
    get_channel_adapter,
)
from .base import (
    ChannelAdapter,
    ChannelDeliveryResult,
    InboundChannelMessage,
    OutboundChannelPayload,
)

__all__ = [
    "SUPPORTED_CHANNELS",
    "ChannelAdapter",
    "ChannelDeliveryResult",
    "EmailChannelAdapter",
    "InboundChannelMessage",
    "MetaSocialChannelAdapter",
    "OutboundChannelPayload",
    "SmsChannelAdapter",
    "WhatsAppChannelAdapter",
    "get_channel_adapter",
]
