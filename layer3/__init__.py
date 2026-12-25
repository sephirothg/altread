"""Layer 3: Dual-layer alert gate, 30-minute per-coin cooldown, Tailscale iMessage."""

from layer3.alert_manager import Layer3AlertManager
from layer3.cooldown import CooldownManager
from layer3.imessage import (
    AlertChannel,
    DeliveryResult,
    IMessageChannel,
    IMessagePlaceholderChannel,
    IMessageSSHChannel,
    IMessageWebhookChannel,
)

__all__ = [
    "AlertChannel",
    "CooldownManager",
    "DeliveryResult",
    "IMessageChannel",
    "IMessagePlaceholderChannel",
    "IMessageSSHChannel",
    "IMessageWebhookChannel",
    "Layer3AlertManager",
]
