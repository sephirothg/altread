"""Stateful Layer 1 anomaly detector maintaining rolling per-coin history."""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Sequence

from config.settings import Layer1Config
from config.watchlist import CoinConfig
from layer1.extensions import AnomalyRule
from layer1.rules import build_default_rules
from utils.models import AnomalyHit, MarketSnapshot, TriggerEvent

logger = logging.getLogger(__name__)


class AnomalyDetector:
    """Evaluates snapshots against built-in and injected rules (pure Python)."""

    def __init__(
        self,
        config: Layer1Config,
        *,
        rules: Sequence[AnomalyRule] | None = None,
    ) -> None:
        self.config = config
        self._rules: list[AnomalyRule] = (
            list(rules) if rules is not None else build_default_rules()
        )
        self._history: dict[str, deque[MarketSnapshot]] = {}

    @property
    def rules(self) -> tuple[AnomalyRule, ...]:
        return tuple(self._rules)

    def add_rule(self, rule: AnomalyRule) -> None:
        """Dynamically add a custom rule (e.g., future microstructure rule)."""
        self._rules.append(rule)

    def get_history(self, symbol: str) -> tuple[MarketSnapshot, ...]:
        bucket = self._history.get(symbol)
        return tuple(bucket) if bucket else ()

    def evaluate(self, coin: CoinConfig, snapshot: MarketSnapshot) -> TriggerEvent | None:
        """Evaluate all rules for ``snapshot``, update history, and emit a TriggerEvent."""
        history = self._history.setdefault(
            coin.symbol,
            deque(maxlen=max(2, self.config.history_window_size)),
        )
        prior_snapshots = tuple(history)
        effective_thresholds = self.config.thresholds.with_overrides(coin.threshold_overrides)

        anomalies: list[AnomalyHit] = []
        for rule in self._rules:
            try:
                hit = rule.evaluate(snapshot, prior_snapshots, effective_thresholds, coin)
            except Exception:
                logger.exception(
                    "Layer 1 rule '%s' failed for %s", rule.name, coin.symbol
                )
                continue
            if hit is not None:
                anomalies.append(hit)

        history.append(snapshot)

        if len(anomalies) < self.config.min_anomalies_to_trigger:
            return None

        extra_context = {
            "tags": list(coin.tags),
            "custom_metadata": dict(coin.custom_metadata),
            "extra_signals": dict(snapshot.extra_signals),
        }
        return TriggerEvent(
            symbol=coin.symbol,
            binance_symbol=coin.binance_symbol,
            snapshot=snapshot,
            anomalies=anomalies,
            extra_context=extra_context,
        )
