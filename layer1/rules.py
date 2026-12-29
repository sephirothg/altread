"""Configurable pure-Python anomaly detection rules for Layer 1.

Rules focus on *dynamic changes* (price moves, real volume surges, OI shifts,
L/S shifts or fresh threshold crossings, and sudden smart-money shifts) rather
than static structural baselines that would re-trigger every minute.
"""

from __future__ import annotations

from collections.abc import Sequence

from config.settings import Layer1Thresholds
from config.watchlist import CoinConfig
from layer1.adaptive import compute_adaptive_thresholds
from layer1.extensions import AnomalyRule
from utils.models import AnomalyHit, MarketSnapshot


def _pct_change(current: float, previous: float) -> float | None:
    if previous == 0:
        return None
    return ((current - previous) / abs(previous)) * 100.0


def _severity(ratio: float) -> str:
    if ratio >= 2.0:
        return "high"
    if ratio >= 1.35:
        return "medium"
    return "low"


class PriceChangeRule(AnomalyRule):
    """Detect abnormal price move (up or down) relative to the previous snapshot."""

    @property
    def name(self) -> str:
        return "price_change"

    def evaluate(
        self,
        snapshot: MarketSnapshot,
        history: Sequence[MarketSnapshot],
        thresholds: Layer1Thresholds,
        coin: CoinConfig,
    ) -> AnomalyHit | None:
        if not history:
            return None
        prev = history[-1]
        pct = _pct_change(snapshot.price, prev.price)
        adaptive = compute_adaptive_thresholds(snapshot, coin)
        eff_thr = (
            adaptive.price_1m_alert_pct
            if (
                adaptive.atr_4h_raw_pct is not None
                and "price_change_pct" not in coin.threshold_overrides
            )
            else thresholds.price_change_pct
        )
        if pct is None or abs(pct) < eff_thr:
            return None
        direction = "up" if pct > 0 else "down"
        return AnomalyHit(
            rule_name=self.name,
            metric="price_change_pct",
            current_value=round(pct, 3),
            baseline_value=prev.price,
            threshold=eff_thr,
            severity=_severity(abs(pct) / max(eff_thr, 1e-6)),
            description=(
                f"Price moved {direction} {pct:+.2f}% "
                f"({prev.price:.6g} -> {snapshot.price:.6g}, "
                f"threshold +/-{eff_thr:.2f}%)"
            ),
            metadata={"direction": direction, "previous_price": prev.price},
        )


class VolumeSpikeRule(AnomalyRule):
    """Detect abnormal 1m futures volume spike with a dynamic OI + 24h-volume floor."""

    @property
    def name(self) -> str:
        return "volume_spike"

    @staticmethod
    def effective_volume_floor(snapshot: MarketSnapshot, thresholds: Layer1Thresholds) -> float:
        """Scale minimum 1m USD floor by absolute base, OI share, and 24h avg per-min turnover."""
        floor = thresholds.min_interval_volume_usd
        oi_usd = snapshot.open_interest_value or (
            snapshot.open_interest * snapshot.price if snapshot.price > 0 else 0.0
        )
        if oi_usd > 0 and thresholds.min_volume_oi_pct > 0:
            floor = max(floor, oi_usd * (thresholds.min_volume_oi_pct / 100.0))
        if snapshot.quote_volume_24h > 0 and thresholds.min_volume_24h_avg_multiplier > 0:
            avg_per_min_24h = snapshot.quote_volume_24h / 1440.0
            floor = max(floor, avg_per_min_24h * thresholds.min_volume_24h_avg_multiplier)
        return floor

    def evaluate(
        self,
        snapshot: MarketSnapshot,
        history: Sequence[MarketSnapshot],
        thresholds: Layer1Thresholds,
        coin: CoinConfig,
    ) -> AnomalyHit | None:
        current_vol = snapshot.interval_volume
        if current_vol is None or current_vol <= 0:
            return None

        dynamic_floor = self.effective_volume_floor(snapshot, thresholds)
        if current_vol < dynamic_floor:
            return None

        past_vols = [
            item.interval_volume
            for item in history
            if item.interval_volume is not None and item.interval_volume > 0
        ]
        if not past_vols:
            return None

        baseline = sum(past_vols) / len(past_vols)
        if baseline <= 0:
            return None

        multiplier = current_vol / baseline
        if multiplier < thresholds.volume_spike_multiplier:
            return None

        return AnomalyHit(
            rule_name=self.name,
            metric="volume_spike_multiplier",
            current_value=round(multiplier, 3),
            baseline_value=round(baseline, 2),
            threshold=thresholds.volume_spike_multiplier,
            severity=_severity(multiplier / max(thresholds.volume_spike_multiplier, 1e-6)),
            description=(
                f"Futures 1m volume spiked {multiplier:.2f}x baseline "
                f"(${current_vol:,.0f} vs avg ${baseline:,.0f}, "
                f"threshold {thresholds.volume_spike_multiplier:.2f}x, "
                f"dynamic floor ${dynamic_floor:,.0f})"
            ),
            metadata={
                "interval_volume": current_vol,
                "dynamic_floor_usd": round(dynamic_floor, 2),
                "samples": len(past_vols),
            },
        )


class OpenInterestSpikeRule(AnomalyRule):
    """Detect sharp Open Interest expansion or contraction vs previous snapshot."""

    @property
    def name(self) -> str:
        return "open_interest_spike"

    def evaluate(
        self,
        snapshot: MarketSnapshot,
        history: Sequence[MarketSnapshot],
        thresholds: Layer1Thresholds,
        coin: CoinConfig,
    ) -> AnomalyHit | None:
        if not history:
            return None
        prev = history[-1]
        pct = _pct_change(snapshot.open_interest, prev.open_interest)
        adaptive = compute_adaptive_thresholds(snapshot, coin)
        eff_oi_thr = (
            adaptive.oi_1m_alert_pct
            if (
                adaptive.oi_usd > 0
                and "oi_change_pct" not in coin.threshold_overrides
                and abs(thresholds.oi_change_pct - 5.0) < 1e-9
            )
            else thresholds.oi_change_pct
        )
        if pct is None or abs(pct) < eff_oi_thr:
            return None

        direction = "surge" if pct > 0 else "drop"
        return AnomalyHit(
            rule_name=self.name,
            metric="oi_change_pct",
            current_value=round(pct, 3),
            baseline_value=prev.open_interest,
            threshold=eff_oi_thr,
            severity=_severity(abs(pct) / max(eff_oi_thr, 1e-6)),
            description=(
                f"Open Interest {direction} {pct:+.2f}% "
                f"({prev.open_interest:,.2f} -> {snapshot.open_interest:,.2f}, "
                f"threshold +/-{eff_oi_thr:.2f}%)"
            ),
            metadata={"direction": direction, "previous_oi": prev.open_interest},
        )


class LongShortRatioRule(AnomalyRule):
    """Detect rapid Long/Short ratio shifts or *fresh crossings* into extreme skew."""

    @property
    def name(self) -> str:
        return "long_short_ratio"

    def evaluate(
        self,
        snapshot: MarketSnapshot,
        history: Sequence[MarketSnapshot],
        thresholds: Layer1Thresholds,
        coin: CoinConfig,
    ) -> AnomalyHit | None:
        current = snapshot.long_short_ratio
        if current is None:
            return None

        prev_ratios = [h.long_short_ratio for h in history if h.long_short_ratio is not None]
        if not prev_ratios:
            return None

        prev = prev_ratios[-1]

        # Only trigger extreme skew on a fresh crossing, not every poll while flat.
        if prev < thresholds.ls_ratio_extreme_high <= current:
            return AnomalyHit(
                rule_name=self.name,
                metric="long_short_ratio_extreme_cross",
                current_value=round(current, 4),
                baseline_value=round(prev, 4),
                threshold=thresholds.ls_ratio_extreme_high,
                severity="high",
                description=(
                    f"Long/Short ratio freshly crossed into crowded long: "
                    f"{prev:.2f} -> {current:.2f} (>= {thresholds.ls_ratio_extreme_high:.2f})"
                ),
                metadata={"condition": "crossed_extreme_high"},
            )
        if prev > thresholds.ls_ratio_extreme_low >= current:
            return AnomalyHit(
                rule_name=self.name,
                metric="long_short_ratio_extreme_cross",
                current_value=round(current, 4),
                baseline_value=round(prev, 4),
                threshold=thresholds.ls_ratio_extreme_low,
                severity="high",
                description=(
                    f"Long/Short ratio freshly crossed into crowded short: "
                    f"{prev:.2f} -> {current:.2f} (<= {thresholds.ls_ratio_extreme_low:.2f})"
                ),
                metadata={"condition": "crossed_extreme_low"},
            )

        pct = _pct_change(current, prev)
        if pct is None or abs(pct) < thresholds.ls_ratio_change_pct:
            return None

        return AnomalyHit(
            rule_name=self.name,
            metric="long_short_ratio_change_pct",
            current_value=round(pct, 3),
            baseline_value=prev,
            threshold=thresholds.ls_ratio_change_pct,
            severity=_severity(abs(pct) / max(thresholds.ls_ratio_change_pct, 1e-6)),
            description=(
                f"Long/Short ratio shifted {pct:+.2f}% "
                f"({prev:.3f} -> {current:.3f}, "
                f"threshold +/-{thresholds.ls_ratio_change_pct:.2f}%)"
            ),
            metadata={"condition": "shift", "previous_ratio": prev},
        )


class SmartMoneyProxyRule(AnomalyRule):
    """Pure-Python dynamic smart-money proxies (delta-based, noise-filtered).

    Detects:
    1. Sudden *change* in top-trader vs. global L/S divergence (percentage-point delta)
       rather than static structural gaps that stay constant every minute.
    2. Aggressive taker buy/sell imbalance when candle USD volume exceeds the
       configured ``min_interval_volume_usd`` floor and freshly crosses the threshold.
    """

    @property
    def name(self) -> str:
        return "smart_money_proxy"

    @staticmethod
    def _divergence_pct(snap: MarketSnapshot) -> float | None:
        if (
            snap.top_trader_long_short_ratio is None
            or snap.long_short_ratio is None
            or snap.long_short_ratio <= 0
        ):
            return None
        return (
            (snap.top_trader_long_short_ratio - snap.long_short_ratio)
            / snap.long_short_ratio
            * 100.0
        )

    def evaluate(
        self,
        snapshot: MarketSnapshot,
        history: Sequence[MarketSnapshot],
        thresholds: Layer1Thresholds,
        coin: CoinConfig,
    ) -> AnomalyHit | None:
        if not history:
            return None
        prev = history[-1]

        # Proxy 1: Sudden shift in top-trader vs global L/S divergence.
        curr_div = self._divergence_pct(snapshot)
        prev_div = self._divergence_pct(prev)
        if curr_div is not None and prev_div is not None:
            div_delta = curr_div - prev_div
            if abs(div_delta) >= thresholds.smart_money_divergence_pct:
                direction = "more bullish" if div_delta > 0 else "more bearish"
                return AnomalyHit(
                    rule_name=self.name,
                    metric="top_vs_global_ls_divergence_delta_pct",
                    current_value=round(div_delta, 2),
                    baseline_value=round(prev_div, 2),
                    threshold=thresholds.smart_money_divergence_pct,
                    severity=_severity(
                        abs(div_delta) / max(thresholds.smart_money_divergence_pct, 1e-6)
                    ),
                    description=(
                        f"Smart-money proxy: top-trader divergence shifted {direction} by "
                        f"{div_delta:+.1f}pp ({prev_div:+.1f}% -> {curr_div:+.1f}%, "
                        f"top {snapshot.top_trader_long_short_ratio:.2f} vs "
                        f"global {snapshot.long_short_ratio:.2f})"
                    ),
                    metadata={
                        "proxy": "top_trader_divergence_delta",
                        "current_divergence_pct": round(curr_div, 2),
                        "previous_divergence_pct": round(prev_div, 2),
                    },
                )

        # Proxy 2: Aggressive taker buy/sell imbalance on meaningful USD volume (fresh crossing).
        # Scales minimum 1m volume floor dynamically with OI and 24h average per-minute turnover
        # so high-volume coins ($300M/day) and low-volume coins ($1M/day) are filtered evenly.
        taker = snapshot.taker_buy_sell_ratio
        prev_taker = prev.taker_buy_sell_ratio
        px_move_pct = abs(_pct_change(snapshot.price, prev.price) or 0.0)
        ivol = snapshot.interval_volume
        dyn_vol_floor = VolumeSpikeRule.effective_volume_floor(snapshot, thresholds)
        has_sufficient_vol = (
            ivol is not None
            and ivol >= dyn_vol_floor
            and (px_move_pct >= 0.4 or ivol >= dyn_vol_floor * 2.0)
        )
        if taker is not None and prev_taker is not None and has_sufficient_vol:
            if prev_taker < thresholds.taker_buy_sell_high <= taker:
                return AnomalyHit(
                    rule_name=self.name,
                    metric="taker_buy_sell_ratio",
                    current_value=round(taker, 3),
                    baseline_value=round(prev_taker, 3),
                    threshold=thresholds.taker_buy_sell_high,
                    severity="medium",
                    description=(
                        f"Smart-money proxy: aggressive taker buying spike "
                        f"(buy/sell ratio {prev_taker:.2f} -> {taker:.2f} "
                        f">= {thresholds.taker_buy_sell_high:.2f})"
                    ),
                    metadata={"proxy": "taker_imbalance", "side": "buy"},
                )
            if prev_taker > thresholds.taker_buy_sell_low >= taker:
                return AnomalyHit(
                    rule_name=self.name,
                    metric="taker_buy_sell_ratio",
                    current_value=round(taker, 3),
                    baseline_value=round(prev_taker, 3),
                    threshold=thresholds.taker_buy_sell_low,
                    severity="medium",
                    description=(
                        f"Smart-money proxy: aggressive taker selling spike "
                        f"(buy/sell ratio {prev_taker:.2f} -> {taker:.2f} "
                        f"<= {thresholds.taker_buy_sell_low:.2f})"
                    ),
                    metadata={"proxy": "taker_imbalance", "side": "sell"},
                )

        return None


def build_default_rules() -> list[AnomalyRule]:
    """Return the default pure-Python Layer 1 rule suite."""
    return [
        PriceChangeRule(),
        VolumeSpikeRule(),
        OpenInterestSpikeRule(),
        LongShortRatioRule(),
        SmartMoneyProxyRule(),
    ]
