"""Base alert channel abstractions for Layer 3 delivery."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from config.settings import Layer3Config

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class DeliveryResult:
    """Outcome of a single Layer 3 alert dispatch attempt."""

    delivered: bool
    channel: str
    detail: str


class AlertChannel(ABC):
    """Abstract alert transport for Layer 3 (Telegram, webhook, etc.)."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Short identifier of this delivery channel."""

    @abstractmethod
    def send(
        self,
        symbol: str,
        message: str,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> DeliveryResult:
        """Deliver an alert message and return a structured delivery result."""


class PlaceholderAlertChannel(AlertChannel):
    """No-op logging channel used when Telegram delivery is disabled or in tests."""

    def __init__(self, config: Layer3Config) -> None:
        self.config = config

    @property
    def name(self) -> str:
        return "placeholder"

    def send(
        self,
        symbol: str,
        message: str,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> DeliveryResult:
        logger.info("L3 [placeholder] alert for %s: %s", symbol, message[:160])
        return DeliveryResult(
            delivered=True,
            channel=self.name,
            detail="Placeholder alert logged (no external transport configured).",
        )
