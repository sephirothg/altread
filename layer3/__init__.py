"""Layer 3: Dual-layer alert gate, per-tier cooldown, and Telegram Bot delivery."""

from layer3.alert_manager import Layer3AlertManager
from layer3.channels import AlertChannel, DeliveryResult, PlaceholderAlertChannel
from layer3.cooldown import CooldownManager
from layer3.paper_trader import (
    PaperTradingSimulator,
    PerpPosition,
    RestingLimitOrder,
    SimulatedTrade,
)
from layer3.telegram import (
    CompositeAlertChannel,
    TelegramAlertChannel,
    TelegramSubscriberStore,
)
from layer3.telegram_bot import TelegramOnDemandBot

__all__ = [
    "AlertChannel",
    "CompositeAlertChannel",
    "CooldownManager",
    "DeliveryResult",
    "Layer3AlertManager",
    "PaperTradingSimulator",
    "PerpPosition",
    "PlaceholderAlertChannel",
    "RestingLimitOrder",
    "SimulatedTrade",
    "TelegramAlertChannel",
    "TelegramOnDemandBot",
    "TelegramSubscriberStore",
]
