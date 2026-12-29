"""Pure-Python 3-dimensional independent resonance risk scorer for Layer 1 (0 LLM cost).

Eliminates weak-factor point padding ("wolf-cry" P0 spam) by requiring independent
multi-dimensional confirmation before escalating to P1 (2/3 dims) or P0 (3/3 dims):
  - Precondition gate (0 pts): elevated price zone (price >= 1.8x 30d low) with
    substantive pullback/breakdown (never awards standalone points).
  - Dim 1 (Structure): >= 2 consecutive closed 4H candles below EMA20/EMA50
    (or critical external spot detachment >= 8% with price weakness).
  - Dim 2 (Chip handoff): 24h-48h retail GLS relative surge >= +20% (or fresh
    cross above 1.0) while top-trader TLS is flat/falling (not following).
  - Dim 3 (Capital / OI / Spot confirmation): 48h native-coin OI net unwind
    <= -15%, OR post-EMA50 breakdown 24h-48h native-coin OI short buildup >= +15%,
    OR fresh 1h non-mirror realized CEX/DEX outflow >= severe USD floor ($150k cap),
    OR external spot discount >= 4%.

High-false-positive single indicators (static high zone, positive funding,
un-realized on-chain fan-out splits, stale 24h on-chain ledger, lagged Smart Money,
static high GLS, isolated 15m/1m drops) are strictly excluded from P0 point padding.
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
    dimension: str = "context"  # "structure" | "chips" | "capital" | "context"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class RiskAssessment:
    """Composite 3-dimensional risk evaluation for one snapshot."""

    score: int
    tier: str  # "P0" | "P1" | "P2"
    factors: list[RiskFactorHit] = field(default_factory=list)
    dampened_from_p0: bool = False
    note_zh: str = ""
    trend_supported: bool = False
    resonance_dims: int = 0
    resonance_labels: list[str] = field(default_factory=list)
    high_zone: bool = False

    @property
    def summary_zh(self) -> str:
        base = "；".join(f"{f.label_zh}(+{f.points})" for f in self.factors if f.points > 0)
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
            "resonance_dims": self.resonance_dims,
            "resonance_labels": list(self.resonance_labels),
            "high_zone": self.high_zone,
            "factors": [f.to_dict() for f in self.factors],
            "dampened_from_p0": self.dampened_from_p0,
            "note_zh": self.note_zh,
            "summary_zh": self.summary_zh,
        }


def _sf(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


class RiskScorer:
    """Evaluates 3 independent risk dimensions (Structure, Chip Handoff, Capital/OI/Spot)."""

    def __init__(
        self,
        *,
        p1_score_threshold: int = 3,
        p0_score_threshold: int = 6,
        p0_min_factors: int = 3,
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

        ms = snapshot.extra_signals.get("microstructure")
        ms = ms if isinstance(ms, dict) else {}
        cx = snapshot.extra_signals.get("cross_exchange_spot")
        cx = cx if isinstance(cx, dict) else {}
        onchain = snapshot.extra_signals.get("onchain_flow")
        onchain = onchain if isinstance(onchain, dict) else {}

        # ------------------------------------------------------------------
        # Precondition Gate (0 points): High Zone (>= 1.8x 30d low) + pullback
        # ------------------------------------------------------------------
        price_mult_30d = (
            snapshot.price / snapshot.low_30d
            if snapshot.low_30d is not None and snapshot.low_30d > 0
            else None
        )
        drawdown_30d_pct = (
            (snapshot.price / snapshot.high_30d - 1.0) * 100.0
            if snapshot.high_30d is not None and snapshot.high_30d > 0
            else None
        )
        high_zone = bool(price_mult_30d is not None and price_mult_30d >= 1.8)

        # Extract cross-exchange spot metrics early (used in Dim 1 & Dim 3)
        cx_valid = cx.get("status") not in (None, "unavailable")
        eff_prem = float(cx.get("effective_premium_pct") or 0.0) if cx_valid else 0.0
        worst_prem = float(cx.get("worst_major_premium_pct") or 0.0) if cx_valid else 0.0
        lead_venue = str(cx.get("lead_venue") or "外所现货")
        worst_venue = str(cx.get("worst_major_venue") or lead_venue)
        spot_1h = _sf(cx.get("spot_chg_1h_pct")) if cx_valid else None
        div_1h = _sf(cx.get("spot_perp_1h_divergence_pct")) if cx_valid else None
        velocity_dump = bool(
            cx_valid
            and spot_1h is not None
            and div_1h is not None
            and spot_1h <= -6.0
            and div_1h >= 5.0
        )
        cx_nuclear_dump = bool(cx_valid and (eff_prem >= 15.0 or worst_prem >= 20.0))
        cx_critical_dump = bool(
            cx_valid and (eff_prem >= 8.0 or worst_prem >= 12.0 or velocity_dump)
        )
        cx_warn_discount = bool(cx_valid and eff_prem >= 4.0)

        # ------------------------------------------------------------------
        # Dimension 1: Structural Breakdown (2x closed 4H < EMA20/50)
        # ------------------------------------------------------------------
        regime_4h = str(ms.get("regime_4h") or "unknown")
        two_4h_e20 = bool(ms.get("two_4h_below_ema20"))
        two_4h_e50 = bool(ms.get("two_4h_below_ema50"))
        e20_streak = int(ms.get("closed_below_ema20_streak") or (2 if two_4h_e20 else 0))
        e50_streak = int(ms.get("closed_below_ema50_streak") or (2 if two_4h_e50 else 0))
        bar15m_cls = str(ms.get("bar15m_classification") or "none")
        bar15m_solid = bar15m_cls == "solid_breakdown"

        dim_structure = False
        if two_4h_e50:
            dim_structure = True
            factors.append(
                RiskFactorHit(
                    code="struct_2x4h_ema50_break",
                    points=2,
                    label_zh=f"连续{max(2, e50_streak)}根4H收破EMA50",
                    detail=f"Consecutive {max(2, e50_streak)} closed 4H bars below EMA50",
                    dimension="structure",
                )
            )
        elif two_4h_e20:
            dim_structure = True
            factors.append(
                RiskFactorHit(
                    code="struct_2x4h_ema20_break",
                    points=2,
                    label_zh=f"连续{max(2, e20_streak)}根4H收破EMA20",
                    detail=f"Consecutive {max(2, e20_streak)} closed 4H bars below EMA20",
                    dimension="structure",
                )
            )
        elif cx_critical_dump and (regime_4h == "bearish" or bar15m_solid or cx_nuclear_dump):
            dim_structure = True

        # Substantive pullback check (prevent P0 right at fresh ATH unless 4H structure already broke or CX nuclear)
        has_pullback = bool(
            dim_structure
            or cx_nuclear_dump
            or drawdown_30d_pct is None
            or drawdown_30d_pct <= -8.0
        )

        # Auxiliary short-horizon price weakness (NEVER satisfies Dim 1 alone for P0)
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
        has_1m_oi_unwind = bool(
            price_chg_1m is not None
            and price_chg_1m <= -adaptive.risk_1m_drop_pct
            and (
                (oi_chg_1m is not None and oi_chg_1m <= -4.0)
                or (oi_chg_win is not None and oi_chg_win <= -6.0)
            )
        )
        if bar15m_solid and (regime_4h == "bearish" or high_zone) and not dim_structure:
            body_p = float(ms.get("bar15m_body_pct") or 0.0)
            factors.append(
                RiskFactorHit(
                    code="solid_15m_breakdown",
                    points=1,
                    label_zh=f"15m实心破位无收回({body_p:+.1f}%)",
                    detail=f"15m solid breakdown {body_p:+.2f}% in {regime_4h} regime (auxiliary)",
                    dimension="context",
                )
            )
        if has_1m_oi_unwind:
            drop_ref = oi_chg_1m if (oi_chg_1m is not None and oi_chg_1m <= -4.0) else (oi_chg_win or 0.0)
            factors.append(
                RiskFactorHit(
                    code="oi_unwind_drop",
                    points=1,
                    label_zh=f"短线持仓骤降({drop_ref:+.1f}%)+急跌({price_chg_1m:+.1f}%)",
                    detail=f"Short-term OI unwind {drop_ref:+.2f}% with drop {price_chg_1m:+.2f}%",
                    dimension="context",
                )
            )

        # ------------------------------------------------------------------
        # Dimension 2: Chip Handoff / Retail Takeover (24h-48h GLS surge >= +20%
        # or fresh cross > 1.0, while TLS is flat/down; static GLS & lagged SM removed)
        # ------------------------------------------------------------------
        ls_24h = _sf(ms.get("ls_change_24h_pct"))
        ls_48h = _sf(ms.get("ls_change_48h_pct"))
        gls_now = _sf(ms.get("gls_now")) or snapshot.long_short_ratio
        gls_prev_24h = _sf(ms.get("gls_prev_24h"))
        tls_24h = _sf(ms.get("tls_change_24h_pct"))
        tls_48h = _sf(ms.get("tls_change_48h_pct"))

        gls_surge_candidates = [v for v in (ls_24h, ls_48h) if v is not None]
        max_gls_surge = max(gls_surge_candidates) if gls_surge_candidates else None
        tls_candidates = [v for v in (tls_24h, tls_48h) if v is not None]
        max_tls_chg = max(tls_candidates) if tls_candidates else None

        gls_crossed_1 = bool(
            gls_now is not None
            and gls_prev_24h is not None
            and gls_prev_24h < 1.0 <= gls_now
        )
        tls_not_following = (
            max_tls_chg is None
            or max_tls_chg < 15.0
            or (max_gls_surge is not None and max_tls_chg < max_gls_surge * 0.5)
        )

        dim_chips = False
        if ((max_gls_surge is not None and max_gls_surge >= 20.0) or gls_crossed_1) and tls_not_following:
            dim_chips = True
            if max_gls_surge is not None and max_gls_surge >= 20.0:
                lbl = f"散户多空比飙升({max_gls_surge:+.0f}%，大户未跟)"
                det = f"Retail GLS surged {max_gls_surge:+.1f}% (TLS {max_tls_chg if max_tls_chg is not None else 'NA'})"
            else:
                lbl = f"散户多空比上穿1.0接盘({gls_prev_24h:.2f}→{gls_now:.2f})"
                det = f"Retail GLS crossed above 1.0 ({gls_prev_24h:.2f}->{gls_now:.2f})"
            factors.append(
                RiskFactorHit(
                    code="retail_gls_surge_handoff",
                    points=2,
                    label_zh=lbl,
                    detail=det,
                    dimension="chips",
                )
            )

        # ------------------------------------------------------------------
        # Dimension 3: Capital / Native-OI / Verified Spot or On-Chain Confirmation
        # ------------------------------------------------------------------
        oi_24h = _sf(ms.get("oi_change_24h_pct"))
        oi_48h = _sf(ms.get("oi_change_48h_pct"))
        in_pct = float(onchain.get("realized_1h_pct", onchain.get("cex_inflow_pct") or 0.0)) if onchain else 0.0
        in_usd = float(onchain.get("realized_1h_usd", onchain.get("cex_inflow_usd") or 0.0)) if onchain else 0.0

        dim_capital = False
        has_severe_onchain = False

        # 3A) 48h native-coin OI net withdrawal (<= -15%)
        if oi_48h is not None and oi_48h <= -15.0:
            dim_capital = True
            factors.append(
                RiskFactorHit(
                    code="oi_native_48h_unwind",
                    points=2,
                    label_zh=f"48h币本位持仓净撤({oi_48h:+.1f}%)",
                    detail=f"48h native-coin OI contracted {oi_48h:+.2f}%",
                    dimension="capital",
                )
            )
        # 3B) Post-EMA50 breakdown native-coin OI reverse surge (>= +15% short waterfall)
        elif (two_4h_e50 or (two_4h_e20 and regime_4h == "bearish")) and (
            (oi_48h is not None and oi_48h >= 15.0)
            or (oi_24h is not None and oi_24h >= 15.0)
        ):
            dim_capital = True
            ref_oi = oi_48h if (oi_48h is not None and oi_48h >= 15.0) else (oi_24h or 0.0)
            factors.append(
                RiskFactorHit(
                    code="oi_native_short_waterfall",
                    points=2,
                    label_zh=f"破位后币本位持仓反增({ref_oi:+.1f}%·空头瀑布)",
                    detail=f"Post-breakdown native-coin OI surged {ref_oi:+.2f}% (short waterfall)",
                    dimension="capital",
                )
            )

        # 3C) Fresh 1h non-mirror realized CEX/DEX cash-out (>= severe USD floor, e.g. $150k cap)
        if in_usd >= adaptive.onchain_1h_severe_usd:
            dim_capital = True
            has_severe_onchain = True
            factors.append(
                RiskFactorHit(
                    code="onchain_cex_inflow",
                    points=2,
                    label_zh=f"链上1h大额进所/卖池(约{in_usd / 10_000.0:.1f}万U)",
                    detail=f"Fresh 1h realized CEX/DEX outflow {in_pct:.2f}% (~${in_usd:,.0f})",
                    dimension="capital",
                )
            )

        # 3D) Cross-exchange external spot detachment / dump
        if cx_nuclear_dump:
            dim_capital = True
            ref_v = worst_venue if worst_prem > eff_prem else lead_venue
            ref_p = max(eff_prem, worst_prem)
            factors.append(
                RiskFactorHit(
                    code="cross_exchange_spot_dump_extreme",
                    points=5,
                    label_zh=f"外所现货极端脱锚砸盘({ref_v}折价{ref_p:.1f}%)",
                    detail=f"Extreme perp-vs-spot detachment: +{ref_p:.2f}% over {ref_v}",
                    dimension="capital",
                )
            )
            factors.append(
                RiskFactorHit(
                    code="perp_isolated_premium_trap",
                    points=3,
                    label_zh="币安合约孤立托盘(严防补跌)",
                    detail=f"Effective perp premium +{eff_prem:.2f}% vs external spot VWAP",
                    dimension="structure",
                )
            )
        elif cx_critical_dump:
            dim_capital = True
            ref_v = worst_venue if (worst_prem >= 12.0 and worst_prem > eff_prem) else lead_venue
            ref_p = max(eff_prem, worst_prem if worst_prem >= 12.0 else 0.0)
            if velocity_dump and ref_p < 8.0:
                lbl = f"外所现货1h急砸({float(spot_1h or 0.0):+.1f}%)而合约坚挺"
            else:
                lbl = f"外所现货大幅折价出货({ref_v}低{ref_p:.1f}%)"
            factors.append(
                RiskFactorHit(
                    code="cross_exchange_spot_dump",
                    points=4,
                    label_zh=lbl,
                    detail=(
                        f"External spot dump: eff_prem={eff_prem:+.2f}%, "
                        f"worst_major={worst_prem:+.2f}%, spot_1h={spot_1h}, div_1h={div_1h}"
                    ),
                    dimension="capital",
                )
            )
        elif cx_warn_discount:
            dim_capital = True
            factors.append(
                RiskFactorHit(
                    code="cross_exchange_spot_divergence",
                    points=2,
                    label_zh=f"外所现货折价({lead_venue}低{eff_prem:.1f}%)",
                    detail=f"Perp premium +{eff_prem:.2f}% above external spot ({lead_venue})",
                    dimension="capital",
                )
            )

        # ------------------------------------------------------------------
        # Independent 3-Dimension Resonance Aggregation
        # ------------------------------------------------------------------
        resonance_labels: list[str] = []
        if dim_structure:
            resonance_labels.append("结构破位")
        if dim_chips:
            resonance_labels.append("筹码转手")
        if dim_capital:
            resonance_labels.append("资金/持仓确认")
        resonance_dims = len(resonance_labels)

        total_score = sum(f.points for f in factors)

        # Tier gate: NO weak-factor point padding!
        # P0 requires:
        #   - Nuclear cross-exchange detachment (>= 15% / >= 20% worst major), OR
        #   - High zone + pullback + ALL 3 independent dimensions (Structure + Chips + Capital), OR
        #   - High zone + critical external spot dump (>= 8%) + at least one other independent dim/severe onchain
        if cx_nuclear_dump:
            tier = "P0"
        elif high_zone and has_pullback and resonance_dims == 3:
            tier = "P0"
        elif high_zone and cx_critical_dump and (dim_structure or dim_chips or has_severe_onchain):
            tier = "P0"
        elif cx_critical_dump:
            tier = "P1"
        elif high_zone and resonance_dims >= 2:
            tier = "P1"
        elif high_zone and dim_capital and (bar15m_solid or regime_4h == "bearish" or has_1m_oi_unwind):
            tier = "P1"
        else:
            tier = "P2"

        # Trend-supported flag (used by paper_trader to avoid premature trailing stops in intact uptrends)
        trend_supported = bool(
            not dim_structure
            and not cx_warn_discount
            and not cx_critical_dump
            and not bar15m_solid
            and (not cx_valid or (abs(eff_prem) < 3.5 and abs(worst_prem) < 6.0))
            and regime_4h in {"bullish", "neutral"}
            and (regime_4h == "bullish" or bar15m_cls == "shakeout_recovery")
            and in_usd < adaptive.onchain_1h_early_usd
        )

        # Short-squeeze anti-premature-exit guard: if retail is overwhelmingly short (GLS < 0.70),
        # no chip handoff has happened, and no critical external spot dump exists, cap at P1.
        dampened_from_p0 = False
        note_zh = ""
        if (
            tier == "P0"
            and not cx_nuclear_dump
            and not cx_critical_dump
            and not dim_chips
            and gls_now is not None
            and gls_now < 0.70
        ):
            tier = "P1"
            dampened_from_p0 = True
            note_zh = f"散户仍极度偏空(GLS={gls_now:.2f})无接盘共振，暂按P1警惕"

        return RiskAssessment(
            score=total_score,
            trend_supported=trend_supported,
            tier=tier,
            factors=factors,
            dampened_from_p0=dampened_from_p0,
            note_zh=note_zh,
            resonance_dims=resonance_dims,
            resonance_labels=resonance_labels,
            high_zone=high_zone,
        )
