"""Stateful Layer 1 anomaly detector maintaining rolling per-coin history."""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Sequence

from config.settings import Layer1Config
from config.watchlist import CoinConfig
from layer1.extensions import AnomalyRule
from layer1.risk_scorer import RiskScorer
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
        risk_scorer: RiskScorer | None = None,
    ) -> None:
        self.config = config
        self._rules: list[AnomalyRule] = (
            list(rules) if rules is not None else build_default_rules()
        )
        self.risk_scorer = risk_scorer or RiskScorer()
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

        risk = self.risk_scorer.evaluate(snapshot, prior_snapshots, effective_thresholds)
        if risk.tier in {"P0", "P1"}:
            anomalies.append(
                AnomalyHit(
                    rule_name="risk_critical" if risk.tier == "P0" else "risk_pivot_warning",
                    metric="composite_risk_score",
                    current_value=float(risk.score),
                    baseline_value=0.0,
                    threshold=float(
                        self.risk_scorer.p0_score_threshold
                        if risk.tier == "P0"
                        else self.risk_scorer.p1_score_threshold
                    ),
                    severity="high" if risk.tier == "P0" else "medium",
                    description=f"{risk.tier} risk score {risk.score}: {risk.summary_zh}",
                    metadata=risk.to_dict(),
                )
            )

        history.append(snapshot)

        if len(anomalies) < self.config.min_anomalies_to_trigger:
            return None

        prev = prior_snapshots[-1] if prior_snapshots else None
        oldest = prior_snapshots[0] if prior_snapshots else None
        oi_window_change_pct: float | None = None
        oi_window_minutes: int | None = None
        if oldest is not None and oldest.open_interest > 0:
            oi_window_change_pct = round(
                (snapshot.open_interest - oldest.open_interest) / oldest.open_interest * 100.0, 2
            )
            elapsed_m = max(1, round((snapshot.timestamp - oldest.timestamp).total_seconds() / 60.0))
            oi_window_minutes = elapsed_m

        metrics_delta = {
            "prev_whale_long_qty": prev.whale_long_qty if prev is not None else None,
            "prev_whale_short_qty": prev.whale_short_qty if prev is not None else None,
            "prev_smart_money_ls": prev.smart_money_ls_ratio if prev is not None else None,
            "prev_top_trader_ls": prev.top_trader_long_short_ratio if prev is not None else None,
            "prev_price": prev.price if prev is not None else None,
            "oi_window_change_pct": oi_window_change_pct,
            "oi_window_minutes": oi_window_minutes,
        }

        # Deterministic Python pre-diagnosis so Layer 2 local LLM never miscalculates ratios/PnL.
        sm_diag: dict[str, object] = {}
        if snapshot.whale_long_count is not None and snapshot.whale_long_count > 0:
            l_win = (
                round(snapshot.whale_long_profit_count / snapshot.whale_long_count * 100.0, 1)
                if snapshot.whale_long_profit_count is not None
                else None
            )
            l_pnl = (
                round((snapshot.price / snapshot.whale_long_avg_price - 1.0) * 100.0, 1)
                if snapshot.whale_long_avg_price and snapshot.whale_long_avg_price > 0
                else None
            )
            s_pnl = (
                round((1.0 - snapshot.price / snapshot.whale_short_avg_price) * 100.0, 1)
                if snapshot.whale_short_avg_price and snapshot.whale_short_avg_price > 0
                else None
            )
            flags: list[str] = []
            if l_pnl is not None and l_pnl <= -20.0 and (l_win is None or l_win < 45.0):
                flags.append("trapped_long_whales_not_bullish_support")
            if s_pnl is not None and s_pnl <= -15.0 and (l_win is None or l_win >= 65.0):
                flags.append("short_squeeze_fuel")
            if snapshot.whale_long_oi_share_pct is not None and snapshot.whale_long_oi_share_pct >= 25.0:
                flags.append("high_long_whale_oi_concentration")
            sm_diag = {
                "long_win_rate_pct": l_win,
                "long_unrealized_pnl_pct": l_pnl,
                "short_unrealized_pnl_pct": s_pnl,
                "long_oi_share_pct": snapshot.whale_long_oi_share_pct,
                "net_flow_1h_usd": snapshot.smart_money_net_1h_usd,
                "net_flow_24h_usd": snapshot.smart_money_net_24h_usd,
                "flags": flags,
            }

        extra_context = {
            "tags": list(coin.tags),
            "custom_metadata": dict(coin.custom_metadata),
            "extra_signals": dict(snapshot.extra_signals),
            "metrics_delta": metrics_delta,
            "smart_money_diagnosis": sm_diag,
            "risk_assessment": risk.to_dict(),
        }
        return TriggerEvent(
            symbol=coin.symbol,
            binance_symbol=coin.binance_symbol,
            snapshot=snapshot,
            anomalies=anomalies,
            priority=risk.tier,
            extra_context=extra_context,
        )
