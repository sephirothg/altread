"""Extension interfaces for Layer 1 (pure Python, zero LLM).

Custom microstructure and signal modules can inject quantitative metrics into
``MarketSnapshot.extra_signals`` via ``SignalProvider`` and add custom
detection logic via ``AnomalyRule`` without modifying core Layer 1 code.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from typing import Any

from config.settings import Layer1Thresholds
from config.watchlist import CoinConfig
from utils.models import AnomalyHit, MarketSnapshot


class SignalProvider(ABC):
    """Hook that computes additional pure-Python signals for a coin snapshot.

    Example future implementations:
    - Order-book imbalance / depth ratio metrics
    - Funding-rate / spot-perp basis divergence signal
    - Exchange inflow/outflow delta signal
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """Unique name identifying this signal provider."""

    @abstractmethod
    def collect(
        self,
        coin: CoinConfig,
        snapshot: MarketSnapshot,
        history: Sequence[MarketSnapshot],
    ) -> dict[str, Any]:
        """Return key/value signals to merge into ``snapshot.extra_signals``."""


class AnomalyRule(ABC):
    """Pluggable anomaly detection rule evaluated on every Layer 1 snapshot."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Unique name identifying this rule."""

    @abstractmethod
    def evaluate(
        self,
        snapshot: MarketSnapshot,
        history: Sequence[MarketSnapshot],
        thresholds: Layer1Thresholds,
        coin: CoinConfig,
    ) -> AnomalyHit | None:
        """Return an ``AnomalyHit`` if the rule triggers, otherwise ``None``."""


class Layer1HookRegistry:
    """Registry holding optional Layer 1 signal providers and custom rules."""

    def __init__(self) -> None:
        self._signal_providers: list[SignalProvider] = []
        self._custom_rules: list[AnomalyRule] = []

    def register_signal_provider(self, provider: SignalProvider) -> None:
        self._signal_providers.append(provider)

    def register_rule(self, rule: AnomalyRule) -> None:
        self._custom_rules.append(rule)

    @property
    def signal_providers(self) -> tuple[SignalProvider, ...]:
        return tuple(self._signal_providers)

    @property
    def custom_rules(self) -> tuple[AnomalyRule, ...]:
        return tuple(self._custom_rules)
