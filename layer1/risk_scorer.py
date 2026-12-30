"""Pure-Python 3-dimensional independent resonance risk scorer for Layer 1 (0 LLM cost).

Eliminates weak-factor point padding ("wolf-cry" P0 spam) while preserving high recall
on genuine top-distribution crashes & flash-crash waterfalls:
  - Precondition gate (0 pts): 72h high-zone memory (max_72h_high / low_30d >= 1.8) so a
    violent single-bar crash never erases exit eligibility.
  - Anti-V-rebound guard: if the current 4H bar is rebounding >= +5.0%, suppress lagged
    P0/P1 washout alerts (unless nuclear >=15% external spot detachment is active).
  - Dim 1 (Structure): >= 2 consecutive closed 4H candles below EMA20/EMA50, OR
    flash-crash fast-track (single 4H <= -15% below EMA20 + 24h/48h native OI <= -15%
    or severe 1h on-chain inflow), OR critical external spot detachment >= 8% with breakdown.
  - Dim 2 (Chip handoff): 24h-48h retail GLS relative surge >= +20% (or fresh cross > 1.0)
    within trailing 12h stagger window while TLS is not following (TLS gate relaxed during
    heavy native OI unwind <= -20% / 24h <= -15% paired with 2x4H EMA break).
  - Dim 3 (Capital / Native OI / Spot confirmation): 48h native-coin OI <= -15%, OR
    24h acute native-coin OI <= -12% with >= -10% drawdown from 72h high, OR post-EMA50
    native-coin OI reverse surge >= +15% (short waterfall), OR fresh 1h non-mirror realized
    CEX/DEX outflow >= severe USD floor ($150k cap), OR external spot discount >= 4%.
  - Strict P1 pullback gate: requires 72h high-zone, drawdown from 72h high <= -10%,
    close below 4H EMA20, and bar4h_change_pct < +5% (eliminates sideways P1 spam).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from config.settings import Layer1Thresholds
from config.watchlist import CoinConfig
from layer1.adaptive import AdaptiveThresholds, compute_adaptive_thresholds
from layer1.profiles import DEFAULT_PROFILE, MicrostructureProfile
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
                    "cross_exchange_spot_dump",
                    "cross_exchange_spot_dump_extreme",
                    "struct_flash_crash_break",
                    "struct_climax_drain_top",
                    "struct_guillotine_oi_surge",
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
        profile: MicrostructureProfile | None = None,
    ) -> RiskAssessment:
        prof = profile or DEFAULT_PROFILE
        is_default_prof = prof.name == "default"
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
        # Precondition Gate (0 pts): 72h High-Zone Memory + Pullback + Anti-V-Rebound
        # ------------------------------------------------------------------
        high_72h = _sf(ms.get("high_72h")) or _sf(ms.get("high_3d"))
        ref_high_72h = (
            max(high_72h, snapshot.price)
            if (high_72h is not None and high_72h > 0)
            else snapshot.price
        )
        mult_30d = (
            snapshot.price / snapshot.low_30d
            if snapshot.low_30d is not None and snapshot.low_30d > 0
            else None
        )
        max_72h_mult_30d = (
            ref_high_72h / snapshot.low_30d
            if snapshot.low_30d is not None and snapshot.low_30d > 0
            else None
        )
        drawdown_30d_pct = (
            (snapshot.price / snapshot.high_30d - 1.0) * 100.0
            if snapshot.high_30d is not None and snapshot.high_30d > 0
            else None
        )
        drawdown_72h_pct = (
            (snapshot.price / ref_high_72h - 1.0) * 100.0
            if (high_72h is not None and high_72h > 0 and ref_high_72h > 0)
            else drawdown_30d_pct
        )
        high_zone = bool(max_72h_mult_30d is not None and max_72h_mult_30d >= 1.8)

        bar4h_chg = _sf(ms.get("bar4h_change_pct"))
        v_rebound_now = bool(bar4h_chg is not None and bar4h_chg >= 5.0)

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

        # Extract native OI, positioning, funding, & 1h on-chain early.
        # Strict default isolation: when prof.name == "default", never read any v3.1.1
        # backfill or aligned fields so default stays 100% identical to 984a6cd.
        oi_24h = _sf(ms.get("oi_change_24h_pct"))
        oi_48h = _sf(ms.get("oi_change_48h_pct"))
        oi_24h_native = None if is_default_prof else _sf(ms.get("oi_change_24h_native_pct"))
        oi_48h_native = None if is_default_prof else _sf(ms.get("oi_change_48h_native_pct"))
        oi_72h_native = None if is_default_prof else _sf(ms.get("oi_change_72h_native_pct"))
        ls_24h = _sf(ms.get("ls_change_24h_pct"))
        ls_48h = _sf(ms.get("ls_change_48h_pct"))
        max_ls_12h = _sf(ms.get("max_ls_surge_12h_pct"))
        gls_now = _sf(ms.get("gls_now")) or snapshot.long_short_ratio
        gls_prev_24h = _sf(ms.get("gls_prev_24h"))
        gls_crossed_1_12h = bool(ms.get("gls_crossed_1_recent_12h"))
        tls_now = (
            snapshot.top_trader_long_short_ratio
            if is_default_prof
            else (
                snapshot.top_trader_long_short_ratio
                if snapshot.top_trader_long_short_ratio is not None
                else _sf(ms.get("tls_now"))
            )
        )
        tls_24h = _sf(ms.get("tls_change_24h_pct"))
        tls_48h = _sf(ms.get("tls_change_48h_pct"))
        # Strictly timestamp-aligned TLS for all v3.1.x profile-gated branches (fail-closed:
        # NEVER falls back to legacy positional tls_change_24h_pct / tls_change_48h_pct).
        tls_24h_aligned = None if is_default_prof else _sf(ms.get("tls_change_24h_aligned_pct"))
        tls_48h_aligned = None if is_default_prof else _sf(ms.get("tls_change_48h_aligned_pct"))
        fr_now = snapshot.funding_rate

        gls_surge_candidates = [v for v in (ls_24h, ls_48h, max_ls_12h) if v is not None]
        max_gls_surge = max(gls_surge_candidates) if gls_surge_candidates else None
        tls_candidates = [v for v in (tls_24h, tls_48h) if v is not None]
        max_tls_chg = max(tls_candidates) if tls_candidates else None

        in_pct = float(onchain.get("realized_1h_pct", onchain.get("cex_inflow_pct") or 0.0)) if onchain else 0.0
        in_usd = float(onchain.get("realized_1h_usd", onchain.get("cex_inflow_usd") or 0.0)) if onchain else 0.0
        has_severe_onchain = in_usd >= adaptive.onchain_1h_severe_usd

        # ------------------------------------------------------------------
        # Dimension 1: Structural Breakdown (2x closed 4H < EMA20/50 OR Fast-Track)
        # ------------------------------------------------------------------
        regime_4h = str(ms.get("regime_4h") or "unknown")
        ema20_4h = _sf(ms.get("ema20_4h"))
        ema50_4h = _sf(ms.get("ema50_4h"))
        two_4h_e20 = bool(ms.get("two_4h_below_ema20"))
        two_4h_e50 = bool(ms.get("two_4h_below_ema50"))
        e20_streak = int(ms.get("closed_below_ema20_streak") or (2 if two_4h_e20 else 0))
        e50_streak = int(ms.get("closed_below_ema50_streak") or (2 if two_4h_e50 else 0))
        bar15m_cls = str(ms.get("bar15m_classification") or "none")
        bar15m_solid = bar15m_cls == "solid_breakdown"

        below_ema20 = bool(
            (ema20_4h is not None and ema20_4h > 0 and snapshot.price < ema20_4h)
            or two_4h_e20
            or two_4h_e50
            or regime_4h == "bearish"
        )
        below_ema50 = bool(
            (ema50_4h is not None and ema50_4h > 0 and snapshot.price < ema50_4h)
            or two_4h_e50
        )

        # Profile-gated Channel A fast-track (Climax Drain Top): parabolic vertical blowoff
        # collapsing >= -20% in one 4H bar while strictly native timestamp-aligned OI drains
        # violently (48h_native <= -35%, 24h_native <= -18%); fail-closed on missing native/aligned fields.
        climax_drain_top = bool(
            prof.enable_climax_drain_top
            and max_72h_mult_30d is not None
            and max_72h_mult_30d >= 3.0
            and bar4h_chg is not None
            and bar4h_chg <= -20.0
            and drawdown_72h_pct is not None
            and drawdown_72h_pct <= -20.0
            and oi_48h_native is not None
            and oi_48h_native <= -35.0
            and oi_24h_native is not None
            and oi_24h_native <= -18.0
            and (
                (
                    below_ema20
                    and (
                        (fr_now is not None and fr_now <= -0.0030)
                        or (
                            tls_now is not None
                            and tls_now < 1.05
                            and tls_48h_aligned is not None
                            and tls_48h_aligned <= -10.0
                        )
                    )
                )
                or (
                    bar4h_chg <= -25.0
                    and oi_48h_native <= -45.0
                    and fr_now is not None
                    and fr_now <= -0.0050
                )
            )
        )

        # Profile-gated Channel B fast-track (Depth-Guarded Guillotine OI-Surge):
        # requires drawdown not already exhausted (> guillotine_max_drawdown_72h_pct, e.g. > -65%)
        # and strictly native timestamp-aligned 24h OI >= +25% + non-null TLS (fail-closed).
        guillotine_depth_ok = bool(
            drawdown_72h_pct is not None
            and drawdown_72h_pct > prof.guillotine_max_drawdown_72h_pct
            and (
                not prof.guillotine_require_live_high_zone
                or (mult_30d is not None and mult_30d >= 1.8)
            )
        )
        retail_crowded_knife_catch = bool(
            (gls_now is not None and gls_now >= 1.80)
            or (
                gls_now is not None
                and gls_now >= 1.35
                and max_gls_surge is not None
                and max_gls_surge >= 25.0
            )
        )
        # Fail-closed: missing TLS (tls_now is None) must NEVER be treated as "whales not defending".
        whales_not_defending_guillotine = bool(
            tls_now is not None
            and (tls_now < 1.35 or (gls_now is not None and tls_now < gls_now))
        )
        guillotine_oi_surge = bool(
            prof.enable_guillotine_fast_track
            and guillotine_depth_ok
            and oi_24h_native is not None
            and oi_24h_native >= 25.0
            and retail_crowded_knife_catch
            and whales_not_defending_guillotine
        )
        guillotine_flash_break = bool(
            high_zone
            and bar4h_chg is not None
            and bar4h_chg <= -15.0
            and (below_ema20 or (drawdown_72h_pct is not None and drawdown_72h_pct <= -22.0))
            and guillotine_oi_surge
        )

        # Flash-crash fast-track: do not wait 8h-60h for a 2nd 4H bar during a violent -15%+ rug bar
        # backed by acute native OI withdrawal (<= -15%) or severe 1h on-chain/spot dump!
        flash_crash_capital_ok = bool(
            (oi_24h is not None and oi_24h <= -15.0)
            or (oi_48h is not None and oi_48h <= -15.0 and (oi_24h is None or oi_24h <= -8.0))
            or has_severe_onchain
            or cx_critical_dump
        )
        flash_crash_break = bool(
            high_zone
            and bar4h_chg is not None
            and bar4h_chg <= -15.0
            and (below_ema20 or below_ema50)
            and flash_crash_capital_ok
        )

        dim_structure = False
        if climax_drain_top:
            dim_structure = True
            factors.append(
                RiskFactorHit(
                    code="struct_climax_drain_top",
                    points=3,
                    label_zh=f"高位高潮抽血急崩({bar4h_chg:+.1f}%·48h OI {oi_48h_native:+.0f}%)",
                    detail=(
                        f"Climax drain top 4H {bar4h_chg:+.2f}%, 48h native OI {oi_48h_native:+.1f}%, "
                        f"24h native OI {oi_24h_native:+.1f}%, funding={fr_now}"
                    ),
                    dimension="structure",
                )
            )
        elif guillotine_flash_break:
            dim_structure = True
            factors.append(
                RiskFactorHit(
                    code="struct_guillotine_oi_surge",
                    points=3,
                    label_zh=f"高位急跌增仓核砸({bar4h_chg:+.1f}%·24h OI {oi_24h_native:+.0f}%)",
                    detail=(
                        f"Guillotine breakdown 4H {bar4h_chg:+.2f}% with 24h native OI "
                        f"{oi_24h_native:+.1f}% and crowded retail GLS={gls_now}"
                    ),
                    dimension="structure",
                )
            )
        elif flash_crash_break:
            dim_structure = True
            factors.append(
                RiskFactorHit(
                    code="struct_flash_crash_break",
                    points=3,
                    label_zh=f"单4H急崩破位({bar4h_chg:+.1f}%)+资金骤撤",
                    detail=f"Flash-crash 4H {bar4h_chg:+.2f}% below EMA20/50 with capital exit",
                    dimension="structure",
                )
            )
        elif two_4h_e50:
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

        # Substantive pullback check (prevent P0 right at fresh ATH unless structure broke or CX nuclear)
        has_pullback = bool(
            dim_structure
            or cx_nuclear_dump
            or drawdown_72h_pct is None
            or drawdown_72h_pct <= -8.0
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
        # within trailing 12h stagger window, or fresh cross > 1.0; TLS check relaxed
        # on heavy OI unwind <= -20% / 24h <= -15% with 2x4H EMA breakdown)
        # ------------------------------------------------------------------
        gls_crossed_1 = bool(
            gls_crossed_1_12h
            or (
                gls_now is not None
                and gls_prev_24h is not None
                and gls_prev_24h < 1.0 <= gls_now
            )
        )
        # Fail-closed 72h native-coin OI unwind: requires strictly native-coin 72h AND 24h
        # values to be non-null (never mixes USD notional fallback and never passes on missing 24h).
        has_oi_72h_unwind = bool(
            prof.enable_oi_72h_unwind
            and oi_72h_native is not None
            and oi_72h_native <= prof.oi_72h_unwind_threshold_pct
            and oi_24h_native is not None
            and oi_24h_native <= -6.0
        )
        heavy_unwind_with_break = bool(
            (two_4h_e20 or two_4h_e50)
            and (
                (oi_48h is not None and oi_48h <= -20.0)
                or (oi_24h is not None and oi_24h <= -15.0)
                or has_oi_72h_unwind
            )
        )
        tls_not_following = (
            heavy_unwind_with_break
            or max_tls_chg is None
            or max_tls_chg < 15.0
            or (max_gls_surge is not None and max_tls_chg < max_gls_surge * 0.5)
        )
        crowded_bagholder_on_72h_unwind = bool(
            has_oi_72h_unwind
            and two_4h_e50
            and gls_now is not None
            and gls_now >= 1.65
            and tls_not_following
        )

        dim_chips = False
        if (
            ((max_gls_surge is not None and max_gls_surge >= 20.0) or gls_crossed_1)
            and tls_not_following
        ) or crowded_bagholder_on_72h_unwind:
            dim_chips = True
            if max_gls_surge is not None and max_gls_surge >= 20.0:
                suffix = "，重撤仓确认" if heavy_unwind_with_break else "，大户未跟"
                lbl = f"散户多空比飙升({max_gls_surge:+.0f}%{suffix})"
                det = f"Retail GLS surged {max_gls_surge:+.1f}% (TLS {max_tls_chg if max_tls_chg is not None else 'NA'})"
            elif gls_crossed_1:
                prev_s = f"{gls_prev_24h:.2f}→" if gls_prev_24h is not None else ""
                now_s = f"{gls_now:.2f}" if gls_now is not None else ">1.0"
                lbl = f"散户多空比上穿1.0接盘({prev_s}{now_s})"
                det = f"Retail GLS crossed above 1.0 ({prev_s}{now_s})"
            else:
                lbl = f"高位散户拥挤套牢(GLS={gls_now:.2f})+72h持续撤仓"
                det = f"Crowded retail GLS={gls_now:.2f} during 72h native OI unwind ({oi_72h_native:+.1f}%)"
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
        # Dimension 3: Capital / Native-OI (48h, 24h Acute, Profile 72h/Guillotine) / Spot or On-Chain
        # ------------------------------------------------------------------
        dim_capital = False
        has_oi_48h_unwind = bool(oi_48h is not None and oi_48h <= -15.0)
        has_oi_24h_unwind = bool(
            oi_24h is not None
            and oi_24h <= -12.0
            and (drawdown_72h_pct is None or drawdown_72h_pct <= -10.0)
        )
        post_ema50_waterfall = bool(
            (two_4h_e50 or (two_4h_e20 and regime_4h == "bearish"))
            and (
                (oi_48h is not None and oi_48h >= 15.0)
                or (oi_24h is not None and oi_24h >= 15.0)
            )
        )
        high_alt_guillotine_waterfall = bool(
            (two_4h_e20 or guillotine_flash_break)
            and (drawdown_72h_pct is not None and drawdown_72h_pct <= -18.0)
            and guillotine_oi_surge
        )
        has_short_waterfall = bool(post_ema50_waterfall or high_alt_guillotine_waterfall)

        # 3A) 48h native-coin OI net withdrawal (<= -15%)
        if has_oi_48h_unwind:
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
        # 3B) 24h acute native-coin OI withdrawal (<= -12% with >= -10% drawdown from 72h high)
        elif has_oi_24h_unwind:
            dim_capital = True
            factors.append(
                RiskFactorHit(
                    code="oi_native_24h_unwind",
                    points=2,
                    label_zh=f"24h币本位持仓急撤({oi_24h:+.1f}%)",
                    detail=f"24h acute native-coin OI contracted {oi_24h:+.2f}% (dd72h={drawdown_72h_pct})",
                    dimension="capital",
                )
            )
        # 3B-ext) Profile-gated 72h native-coin OI unwind (<= -22% with active native 24h <= -6%)
        elif has_oi_72h_unwind:
            dim_capital = True
            factors.append(
                RiskFactorHit(
                    code="oi_native_72h_unwind",
                    points=2,
                    label_zh=f"72h币本位持仓持续撤离({oi_72h_native:+.1f}%)",
                    detail=f"72h native-coin OI contracted {oi_72h_native:+.2f}% (24h_native={oi_24h_native:+.2f}%)",
                    dimension="capital",
                )
            )
        # 3C) Post-EMA50 breakdown native-coin OI reverse surge (>= +15% short waterfall)
        if has_short_waterfall:
            dim_capital = True
            ref_oi = (
                oi_48h
                if (post_ema50_waterfall and oi_48h is not None and oi_48h >= 15.0)
                else (
                    oi_24h
                    if (post_ema50_waterfall and oi_24h is not None)
                    else (oi_24h_native if oi_24h_native is not None else (oi_24h or 0.0))
                )
            )
            factors.append(
                RiskFactorHit(
                    code="oi_native_short_waterfall",
                    points=2,
                    label_zh=f"破位后币本位持仓反增({ref_oi:+.1f}%·空头瀑布)",
                    detail=f"Post-breakdown native-coin OI surged {ref_oi:+.2f}% (short waterfall)",
                    dimension="capital",
                )
            )

        # 3D) Fresh 1h non-mirror realized CEX/DEX cash-out (>= severe USD floor, e.g. $150k cap)
        if has_severe_onchain:
            dim_capital = True
            factors.append(
                RiskFactorHit(
                    code="onchain_cex_inflow",
                    points=2,
                    label_zh=f"链上1h大额进所/卖池(约{in_usd / 10_000.0:.1f}万U)",
                    detail=f"Fresh 1h realized CEX/DEX outflow {in_pct:.2f}% (~${in_usd:,.0f})",
                    dimension="capital",
                )
            )

        # v2.2 Fix 1: If Dim 3 relies ONLY on 48h OI unwind while 24h OI unwind has already cooled
        # (oi_24h > -8.0%) without short-waterfall, severe 1h on-chain inflow, or cross-exchange dump,
        # keep P1 warning but do not promote to P0 (prevents stale pre-bounce P0 alerts).
        oi_48h_only_cooled_24h = bool(
            has_oi_48h_unwind
            and oi_24h is not None
            and oi_24h > -8.0
            and not has_short_waterfall
            and not has_severe_onchain
            and not cx_nuclear_dump
            and not cx_critical_dump
            and not cx_warn_discount
        )

        # v2.2 Fix 2: When high-zone eligibility relies on 72h memory (current mult_30d < 1.8),
        # upgrading to P0 requires either fresh 24h price breakdown OR acute 24h capital acceleration.
        in_memory_only_high_zone = bool(
            high_zone and (mult_30d is None or mult_30d < 1.8)
        )
        low_24h = _sf(ms.get("low_24h"))
        prior_24h_low_close = _sf(ms.get("prior_24h_low_close"))
        making_24h_new_low = bool(
            (low_24h is not None and low_24h > 0 and snapshot.price <= low_24h * 1.01)
            or (
                prior_24h_low_close is not None
                and prior_24h_low_close > 0
                and snapshot.price < prior_24h_low_close
            )
            or (low_24h is None and prior_24h_low_close is None)
        )
        acute_24h_capital_accel = bool(
            (oi_24h is not None and oi_24h <= -12.0)
            or has_short_waterfall
            or has_severe_onchain
            or cx_nuclear_dump
            or cx_critical_dump
        )
        memory_high_zone_p0_ok = bool(
            not in_memory_only_high_zone
            or making_24h_new_low
            or acute_24h_capital_accel
        )

        # 3E) Cross-exchange external spot detachment / dump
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
        # Independent 3-Dimension Resonance Aggregation + V-Rebound & P1 Pullback Gates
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

        # Strict P1 pullback gate: eliminates sideways P1 false alarms (STAR/GWEI/龙虾)
        px_12h = _sf(ms.get("px_change_12h_pct"))
        bar4h_vm7d = _sf(ms.get("bar4h_vol_mult_7d"))
        active_selloff_momentum = bool(
            (bar4h_chg is not None and bar4h_chg <= -2.0)
            or (px_12h is not None and px_12h <= -5.0)
            or two_4h_e50
            or bar15m_solid
            or has_1m_oi_unwind
            or has_severe_onchain
            or cx_critical_dump
            or cx_warn_discount
            or (bar4h_chg is None and px_12h is None)
        )
        # Blow-off reversal dump (single 4H <= -15% with >= -20% dd72 & extreme volume >= 8x)
        blowoff_dump_p1 = bool(
            high_zone
            and not flash_crash_break
            and bar4h_chg is not None
            and bar4h_chg <= -15.0
            and drawdown_72h_pct is not None
            and drawdown_72h_pct <= -20.0
            and bar4h_vm7d is not None
            and bar4h_vm7d >= 8.0
        )
        if blowoff_dump_p1:
            factors.append(
                RiskFactorHit(
                    code="blowoff_reversal_dump",
                    points=2,
                    label_zh=f"高位放量长阴急杀({bar4h_chg:+.1f}%·{bar4h_vm7d:.0f}x量)",
                    detail=f"High-zone blow-off reversal 4H {bar4h_chg:+.2f}% on {bar4h_vm7d:.1f}x 7d vol",
                    dimension="structure",
                )
            )
            total_score = sum(f.points for f in factors)
        p1_pullback_ok = bool(
            high_zone
            and below_ema20
            and not v_rebound_now
            and active_selloff_momentum
            and (drawdown_72h_pct is None or drawdown_72h_pct <= -10.0)
        )

        dampened_from_p0 = False
        note_zh = ""

        # Anti-V-rebound guard: suppress lagged P0/P1 when current 4H candle is surging >= +5%
        # (never suppress when external spot is actively detaching >= 8% below a pumped perp!)
        if v_rebound_now and not cx_nuclear_dump and not cx_critical_dump:
            tier = "P2"
            note_zh = f"当根4H暴力反包({bar4h_chg:+.1f}%)，拦截滞后洗盘警报"
        elif cx_nuclear_dump:
            tier = "P0"
        elif climax_drain_top and memory_high_zone_p0_ok:
            tier = "P0"
        elif guillotine_flash_break and memory_high_zone_p0_ok:
            tier = "P0"
        elif flash_crash_break and memory_high_zone_p0_ok:
            tier = "P0"
        elif high_zone and has_pullback and resonance_dims == 3 and active_selloff_momentum:
            if oi_48h_only_cooled_24h:
                tier = "P1"
                dampened_from_p0 = True
                note_zh = f"48h撤仓但24h已缓和(24h OI {oi_24h:+.1f}%)，降级P1预警观察"
            elif not memory_high_zone_p0_ok:
                tier = "P1"
                dampened_from_p0 = True
                note_zh = "72h记忆高位区未创24h新低且无24h撤仓加速，降级P1观察"
            else:
                tier = "P0"
        elif high_zone and cx_critical_dump and (dim_structure or dim_chips or has_severe_onchain):
            tier = "P0"
        elif climax_drain_top or guillotine_flash_break or flash_crash_break:
            tier = "P1"
            dampened_from_p0 = True
            note_zh = "72h记忆高位区急杀未创24h新低且无24h撤仓加速，降级P1观察"
        elif cx_critical_dump:
            tier = "P1"
        elif blowoff_dump_p1:
            tier = "P1"
        elif p1_pullback_ok and resonance_dims >= 2:
            tier = "P1"
        elif p1_pullback_ok and dim_capital and (bar15m_solid or has_1m_oi_unwind):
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

        # Profile-gated Washout Immunity Shield: strictly requires ALL native timestamp-aligned OI
        # and timestamp-aligned TLS fields to be non-null (NEVER falls back to legacy positional
        # TLS or USD notional OI so missing/unaligned telemetry can never downgrade a real P0).
        strict_telemetry_present = (
            oi_48h_native is not None
            and oi_24h_native is not None
            and gls_now is not None
            and tls_now is not None
            and tls_24h_aligned is not None
            and tls_48h_aligned is not None
        )
        if (
            prof.enable_washout_immunity_shield
            and tier == "P0"
            and strict_telemetry_present
            and not cx_nuclear_dump
            and not cx_critical_dump
            and not has_severe_onchain
            and not climax_drain_top
            and not guillotine_flash_break
            and not guillotine_oi_surge
            and not has_short_waterfall
            and not has_oi_72h_unwind
            and oi_48h_native > prof.washout_max_oi_48h_drop_pct
            and oi_24h_native > -20.0
            and tls_now >= 1.45
            and (tls_now - gls_now) >= 0.40
            and tls_24h_aligned > -10.0
            and tls_48h_aligned > -12.0
        ):
            tier = "P1"
            dampened_from_p0 = True
            note_zh = (
                f"洗盘免疫护盾：原生OI未见持续出逃且大户持仓维持强势"
                f"(TLS={tls_now:.2f} vs GLS={gls_now:.2f})，暂按P1观察"
            )

        # Short-squeeze anti-premature-exit guard: if retail is overwhelmingly short (GLS < 0.70),
        # no chip handoff has happened, and no critical external spot dump / flash-crash exists, cap at P1.
        if (
            tier == "P0"
            and not cx_nuclear_dump
            and not cx_critical_dump
            and not climax_drain_top
            and not guillotine_flash_break
            and not flash_crash_break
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
