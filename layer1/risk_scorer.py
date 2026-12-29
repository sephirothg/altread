"""Pure-Python multi-factor pivot & distribution risk scorer for Layer 1 (0 LLM cost).

Computes a transparent weighted risk score from objective market-microstructure
and on-chain signals so critical exit/pivot warnings can be routed into higher
priority tiers (P1 Pivot Warning / P0 Critical Risk) without waiting on normal
cooldowns or LLM arithmetic.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from config.settings import Layer1Thresholds
from config.watchlist import CoinConfig
from layer1.adaptive import AdaptiveThresholds, compute_adaptive_thresholds
from utils.models import MarketSnapshot


@dataclass(slots=True)
class RiskFactorHit:
    """Single objective risk factor contributing to the composite risk score."""

    code: str
    points: int
    label_zh: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class RiskAssessment:
    """Composite risk evaluation for one snapshot."""

    score: int
    tier: str  # "P0" | "P1" | "P2"
    factors: list[RiskFactorHit] = field(default_factory=list)
    dampened_from_p0: bool = False
    note_zh: str = ""
    trend_supported: bool = False

    @property
    def summary_zh(self) -> str:
        base = "；".join(f"{f.label_zh}(+{f.points})" for f in self.factors)
        if self.note_zh:
            return f"{base}（{self.note_zh}）" if base else self.note_zh
        return base

    def to_dict(self) -> dict[str, Any]:
        return {
            "score": self.score,
            "trend_supported": self.trend_supported,
            "hard_exit": self.tier == "P0" and (
                self.score >= 8 or any(f.code in {
                    "cross_exchange_spot_dump", "cross_exchange_spot_dump_extreme"
                } for f in self.factors)
            ),
            "tier": self.tier,
            "factors": [f.to_dict() for f in self.factors],
            "dampened_from_p0": self.dampened_from_p0,
            "note_zh": self.note_zh,
            "summary_zh": self.summary_zh,
        }


class RiskScorer:
    """Evaluates 7 objective microstructure, cross-exchange, & on-chain risk dimensions."""

    def __init__(
        self,
        *,
        p1_score_threshold: int = 3,
        p0_score_threshold: int = 5,
        p0_min_factors: int = 2,
    ) -> None:
        self.p1_score_threshold = p1_score_threshold
        self.p0_score_threshold = p0_score_threshold
        self.p0_min_factors = p0_min_factors

    def evaluate(
        self,
        snapshot: MarketSnapshot,
        history: Sequence[MarketSnapshot],
        thresholds: Layer1Thresholds,
        *,
        coin: CoinConfig | None = None,
        adaptive: AdaptiveThresholds | None = None,
    ) -> RiskAssessment:
        factors: list[RiskFactorHit] = []
        prev = history[-1] if history else None
        oldest = history[0] if history else None
        adaptive = adaptive or compute_adaptive_thresholds(snapshot, coin)

        price_mult_30d = (
            snapshot.price / snapshot.low_30d
            if snapshot.low_30d is not None and snapshot.low_30d > 0
            else None
        )

        # Factor 1: On-chain realized cash-out (CEX/DEX LP) or elevated fan-out split (+2 to +3 pts)
        onchain = snapshot.extra_signals.get("onchain_flow")
        if isinstance(onchain, dict) and onchain:
            in_pct = float(onchain.get("realized_1h_pct", onchain.get("cex_inflow_pct") or 0.0))
            in_usd = float(onchain.get("realized_1h_usd", onchain.get("cex_inflow_usd") or 0.0))
            r24_usd = float(onchain.get("realized_24h_live_usd") or 0.0)
            split_n = int(onchain.get("max_split_recipients") or 0)
            split_pct = float(onchain.get("max_split_pct") or 0.0)
            split_usd = float(onchain.get("max_split_usd") or 0.0)
            if in_usd >= adaptive.onchain_1h_severe_usd or (
                in_pct >= 0.20 and in_usd >= adaptive.onchain_1h_early_usd
            ):
                factors.append(
                    RiskFactorHit(
                        code="onchain_cex_inflow",
                        points=3,
                        label_zh=f"链上大额进所/卖池({in_pct:.2f}%,约{in_usd/10_000.0:.1f}万U)",
                        detail=f"Realized CEX/DEX outflow {in_pct:.2f}% (~${in_usd:,.0f})",
                    )
                )
            elif in_usd >= adaptive.onchain_1h_early_usd:
                factors.append(
                    RiskFactorHit(
                        code="onchain_cex_inflow_early",
                        points=2,
                        label_zh=f"链上初现进所/卖池(约{in_usd/10_000.0:.1f}万U)",
                        detail=f"Early realized CEX/DEX outflow {in_pct:.2f}% (~${in_usd:,.0f})",
                    )
                )
            elif r24_usd >= adaptive.onchain_24h_usd:
                factors.append(
                    RiskFactorHit(
                        code="onchain_realized_24h",
                        points=2,
                        label_zh=f"24h链上累计进所/卖池(约{r24_usd/10_000.0:.1f}万U)",
                        detail=f"24h cumulative realized outflow ~${r24_usd:,.0f}",
                    )
                )
            elif (
                split_n >= 3
                and split_pct >= 0.25
                and (split_usd == 0.0 or split_usd >= adaptive.onchain_1h_early_usd)
                and (price_mult_30d is None or price_mult_30d >= 1.8)
            ):
                factors.append(
                    RiskFactorHit(
                        code="onchain_split",
                        points=2,
                        label_zh=f"链上打散分发至{split_n}地址",
                        detail=f"Fan-out split to {split_n} addresses ({split_pct:.2f}%)",
                    )
                )

        # Factor 2: Elevated price zone vs 30d low + upper-wick stall (max +2 pts)
        zone_pts = 0
        zone_labels: list[str] = []
        if price_mult_30d is not None and price_mult_30d >= 3.0:
            zone_pts = 2
            zone_labels.append(f"处于30日低点{price_mult_30d:.1f}x超高位")
        elif price_mult_30d is not None and price_mult_30d >= 2.2:
            zone_pts = 1
            zone_labels.append(f"处于30日低点{price_mult_30d:.1f}x高位")
        if snapshot.daily_upper_wick_pct is not None and snapshot.daily_upper_wick_pct >= 8.0:
            zone_pts = min(2, zone_pts + 1)
            zone_labels.append(f"高位长上影({snapshot.daily_upper_wick_pct:.1f}%)")
        if zone_pts > 0:
            factors.append(
                RiskFactorHit(
                    code="elevated_zone_stall",
                    points=zone_pts,
                    label_zh="且".join(zone_labels),
                    detail=f"price_mult_30d={price_mult_30d}, upper_wick={snapshot.daily_upper_wick_pct}",
                )
            )

        # Factor 3: OI unwind + price drop OR Smart-Money outflow + retail crowding (+2 pts)
        price_chg_1m = (
            ((snapshot.price - prev.price) / prev.price * 100.0)
            if prev is not None and prev.price > 0
            else None
        )
        oi_chg_1m = (
            ((snapshot.open_interest - prev.open_interest) / prev.open_interest * 100.0)
            if prev is not None and prev.open_interest > 0
            else None
        )
        oi_chg_win = (
            ((snapshot.open_interest - oldest.open_interest) / oldest.open_interest * 100.0)
            if oldest is not None and oldest.open_interest > 0
            else None
        )

        if (
            price_chg_1m is not None
            and price_chg_1m <= -adaptive.risk_1m_drop_pct
            and ((oi_chg_1m is not None and oi_chg_1m <= -4.0) or (oi_chg_win is not None and oi_chg_win <= -6.0))
        ):
            drop_ref = oi_chg_1m if (oi_chg_1m is not None and oi_chg_1m <= -4.0) else oi_chg_win
            factors.append(
                RiskFactorHit(
                    code="oi_unwind_drop",
                    points=2,
                    label_zh=f"持仓骤降({drop_ref:+.1f}%)+急跌({price_chg_1m:+.1f}%)",
                    detail=f"OI unwind {drop_ref:+.2f}% with price drop {price_chg_1m:+.2f}%",
                )
            )
        elif (
            snapshot.smart_money_net_1h_usd is not None
            and snapshot.smart_money_net_1h_usd <= -adaptive.sm_outflow_1h_usd
            and snapshot.long_short_ratio is not None
            and snapshot.long_short_ratio >= 1.6
        ):
            factors.append(
                RiskFactorHit(
                    code="smart_money_exit_retail_crowd",
                    points=2,
                    label_zh="聪明钱1h净流出+散户接盘",
                    detail=(
                        f"SM 1h net ${snapshot.smart_money_net_1h_usd:,.0f}, "
                        f"global L/S {snapshot.long_short_ratio:.2f}"
                    ),
                )
            )

        # Factor 4: Whale long cost-basis breakdown OR sharp whale long reduction (+2 pts)
        if (
            prev is not None
            and snapshot.whale_long_avg_price is not None
            and snapshot.whale_long_avg_price > 0
            and (snapshot.whale_long_oi_share_pct is None or snapshot.whale_long_oi_share_pct >= 18.0)
            and prev.price >= snapshot.whale_long_avg_price
            and snapshot.price < snapshot.whale_long_avg_price
        ):
            factors.append(
                RiskFactorHit(
                    code="whale_cost_breakdown",
                    points=2,
                    label_zh=f"跌穿巨鲸多头均价({snapshot.whale_long_avg_price:.6g})",
                    detail=f"Broke below whale avg entry {snapshot.whale_long_avg_price:.6g}",
                )
            )
        elif (
            prev is not None
            and prev.whale_long_qty is not None
            and prev.whale_long_qty > 0
            and snapshot.whale_long_qty is not None
            and (snapshot.whale_long_qty - prev.whale_long_qty) / prev.whale_long_qty * 100.0 <= -5.0
            and (price_chg_1m is None or price_chg_1m <= -1.0)
        ):
            pct_cut = (snapshot.whale_long_qty - prev.whale_long_qty) / prev.whale_long_qty * 100.0
            factors.append(
                RiskFactorHit(
                    code="whale_long_reduction",
                    points=2,
                    label_zh=f"巨鲸多头单轮大减仓({pct_cut:+.1f}%)",
                    detail=f"Whale long qty cut {pct_cut:+.2f}%",
                )
            )

        # Factor 5: Long liquidation wave OR heavy aggressive sell pressure (+1 to +2 pts)
        liq_long = snapshot.liq_long_usd or 0.0
        liq_short = snapshot.liq_short_usd or 0.0
        if (
            snapshot.liq_covered_minutes
            and snapshot.liq_covered_minutes > 0
            and liq_long >= adaptive.liq_1pt_usd
            and liq_long >= liq_short * 2.0
        ):
            pts = 2 if liq_long >= adaptive.liq_2pt_usd else 1
            factors.append(
                RiskFactorHit(
                    code="long_liquidation_wave",
                    points=pts,
                    label_zh=f"多头集中强平(约{liq_long / 10_000.0:.1f}万U)",
                    detail=f"5m long liquidations ${liq_long:,.0f} vs short ${liq_short:,.0f}",
                )
            )
        elif (
            snapshot.taker_buy_sell_ratio is not None
            and snapshot.taker_buy_sell_ratio <= 0.55
            and price_chg_1m is not None
            and price_chg_1m <= -adaptive.risk_1m_drop_pct
            and (
                snapshot.interval_volume is None
                or snapshot.interval_volume >= thresholds.min_interval_volume_usd
            )
        ):
            factors.append(
                RiskFactorHit(
                    code="aggressive_sell_dump",
                    points=1,
                    label_zh=f"主动大单砸盘(买卖比{snapshot.taker_buy_sell_ratio:.2f})",
                    detail=f"Taker ratio {snapshot.taker_buy_sell_ratio:.2f} with {price_chg_1m:+.2f}% drop",
                )
            )

        # Factor 6: Extreme positive funding crowding OR confirmed 15m solid breakdown (+1 to +2 pts)
        if snapshot.funding_rate is not None and snapshot.funding_rate >= 0.0010:
            fr_pct = snapshot.funding_rate * 100.0
            factors.append(
                RiskFactorHit(
                    code="extreme_positive_funding",
                    points=2,
                    label_zh=f"极端正资费过热({fr_pct:+.3f}%)",
                    detail=f"Funding rate {fr_pct:+.4f}% (>= +0.10%)",
                )
            )
        elif snapshot.funding_rate is not None and snapshot.funding_rate >= 0.0005:
            fr_pct = snapshot.funding_rate * 100.0
            factors.append(
                RiskFactorHit(
                    code="elevated_positive_funding",
                    points=1,
                    label_zh=f"偏高正资费({fr_pct:+.3f}%)",
                    detail=f"Funding rate {fr_pct:+.4f}% (>= +0.05%)",
                )
            )

        ms = snapshot.extra_signals.get("microstructure")
        if isinstance(ms, dict) and ms.get("bar15m_classification") == "solid_breakdown":
            regime = str(ms.get("regime_4h") or "unknown")
            if regime == "bearish" or (price_mult_30d is not None and price_mult_30d >= 2.2):
                body_p = float(ms.get("bar15m_body_pct") or 0.0)
                factors.append(
                    RiskFactorHit(
                        code="solid_15m_breakdown",
                        points=1,
                        label_zh=f"15m实心破位无收回({body_p:+.1f}%)",
                        detail=f"15m solid breakdown {body_p:+.2f}% in {regime} regime",
                    )
                )

        # Factor 7: Cross-exchange external spot distribution / perp-spot basis detachment (+2 to +5 pts)
        cx = snapshot.extra_signals.get("cross_exchange_spot")
        if isinstance(cx, dict) and cx.get("status") not in (None, "unavailable"):
            eff_prem = float(cx.get("effective_premium_pct") or 0.0)
            worst_prem = float(cx.get("worst_major_premium_pct") or 0.0)
            lead_venue = str(cx.get("lead_venue") or "外所现货")
            worst_venue = str(cx.get("worst_major_venue") or lead_venue)
            spot_1h = cx.get("spot_chg_1h_pct")
            div_1h = cx.get("spot_perp_1h_divergence_pct")
            velocity_dump = (
                spot_1h is not None
                and div_1h is not None
                and float(spot_1h) <= -6.0
                and float(div_1h) >= 5.0
            )
            if eff_prem >= 15.0 or worst_prem >= 20.0:
                ref_v = worst_venue if worst_prem > eff_prem else lead_venue
                ref_p = max(eff_prem, worst_prem)
                factors.append(
                    RiskFactorHit(
                        code="cross_exchange_spot_dump_extreme",
                        points=3,
                        label_zh=f"外所现货极端脱锚砸盘({ref_v}较合约折价{ref_p:.1f}%)",
                        detail=f"Extreme perp-vs-spot detachment: +{ref_p:.2f}% over {ref_v}",
                    )
                )
                factors.append(
                    RiskFactorHit(
                        code="perp_isolated_premium_trap",
                        points=2,
                        label_zh="币安合约高位孤立托盘(谨防补跌归零)",
                        detail=f"Effective perp premium +{eff_prem:.2f}% vs external spot VWAP",
                    )
                )
            elif eff_prem >= 8.0 or worst_prem >= 12.0 or velocity_dump:
                ref_v = worst_venue if (worst_prem >= 12.0 and worst_prem > eff_prem) else lead_venue
                ref_p = max(eff_prem, worst_prem if worst_prem >= 12.0 else 0.0)
                if velocity_dump and ref_p < 8.0:
                    lbl = f"外所现货1h放量急砸({float(spot_1h):+.1f}%)而合约坚挺"
                else:
                    lbl = f"外所现货大幅折价出货({ref_v}较合约低{ref_p:.1f}%)"
                factors.append(
                    RiskFactorHit(
                        code="cross_exchange_spot_dump",
                        points=4,
                        label_zh=lbl,
                        detail=(
                            f"External spot dump: eff_prem={eff_prem:+.2f}%, "
                            f"worst_major={worst_prem:+.2f}%, spot_1h={spot_1h}, div_1h={div_1h}"
                        ),
                    )
                )
            elif eff_prem >= 4.0:
                factors.append(
                    RiskFactorHit(
                        code="cross_exchange_spot_divergence",
                        points=2,
                        label_zh=f"外所现货折价预警({lead_venue}比合约低{eff_prem:.1f}%)",
                        detail=f"Perp premium +{eff_prem:.2f}% above external spot ({lead_venue})",
                    )
                )

        total_score = sum(f.points for f in factors)
        if total_score >= self.p0_score_threshold and len(factors) >= self.p0_min_factors:
            tier = "P0"
        elif total_score >= self.p1_score_threshold:
            tier = "P1"
        else:
            tier = "P2"

        codes = {f.code for f in factors}
        trend_supported = bool(
            codes <= {"onchain_realized_24h", "elevated_zone_stall",
                      "extreme_positive_funding", "elevated_positive_funding"}
            and isinstance(cx, dict) and cx.get("status") == "normal"
            and cx.get("effective_premium_pct") is not None
            and abs(float(cx["effective_premium_pct"])) < 3.5
            and abs(float(cx.get("worst_major_premium_pct") or 0)) < 6
            and isinstance(ms, dict) and ms.get("regime_4h") in {"neutral", "bullish"}
            and ms.get("bar15m_classification") in {"none", "shakeout_recovery"}
            and (ms["regime_4h"] == "bullish" or ms["bar15m_classification"] == "shakeout_recovery")
            and isinstance(onchain, dict) and onchain.get("realized_1h_usd") is not None
            and float(onchain["realized_1h_usd"]) < adaptive.onchain_1h_early_usd
        )

        # Main-wave short-squeeze anti-premature-exit calibration:
        # During a mid-trend squeeze where retail is overwhelmingly short (L/S < 0.70),
        # external spot is aligned (<3.5% premium), and NO structural breakdown/unwind or
        # mega on-chain dump (>=0.50% supply/1h) has occurred, cap pure zone+funding+minor-inflow
        # alerts at P1 (trailing take-profit watch) rather than firing P0 emergency exit.
        dampened_from_p0 = False
        note_zh = ""
        if tier == "P0" and trend_supported and "onchain_realized_24h" in codes:
            tier = "P1"
            dampened_from_p0 = True
            note_zh = "累计风险偏高，短期流出低且外所同步、结构完整，暂按P1观察"
        elif (
            tier == "P0" and total_score < 8
            and snapshot.long_short_ratio is not None and snapshot.long_short_ratio < 0.70
            and "onchain_cex_inflow" not in codes
            and (not isinstance(ms, dict) or ms.get("bar15m_classification") != "solid_breakdown")
        ):
            factor_codes = {f.code for f in factors}
            hard_breakdown_codes = {
                "oi_unwind_drop",
                "whale_cost_breakdown",
                "whale_long_reduction",
                "long_liquidation_wave",
                "aggressive_sell_dump",
                "solid_15m_breakdown",
                "cross_exchange_spot_dump",
                "cross_exchange_spot_dump_extreme",
                "perp_isolated_premium_trap",
            }
            cx_eff = float(cx.get("effective_premium_pct") or 0.0) if isinstance(cx, dict) else 0.0
            cx_worst = float(cx.get("worst_major_premium_pct") or 0.0) if isinstance(cx, dict) else 0.0
            oc_1h_pct = (
                float(onchain.get("realized_1h_pct", onchain.get("cex_inflow_pct") or 0.0))
                if isinstance(onchain, dict)
                else 0.0
            )
            if (
                not (factor_codes & hard_breakdown_codes)
                and cx_eff < 3.5
                and cx_worst < 6.0
                and oc_1h_pct < 0.50
            ):
                tier = "P1"
                dampened_from_p0 = True
                note_zh = f"散户极度偏空(L/S={snapshot.long_short_ratio:.2f})且外所基差正常无破位，暂压P1分批止盈/移动止损"

        return RiskAssessment(
            score=total_score,
            trend_supported=trend_supported,
            tier=tier,
            factors=factors,
            dampened_from_p0=dampened_from_p0,
            note_zh=note_zh,
        )
