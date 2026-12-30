"""Pure-Python high-confidence launch scorer and 1x-spot entry planner (0 LLM cost).

Design principles calibrated against multi-month accumulation bases vs. true liftoffs:
1. Quiet multi-month accumulation (``BASE_WATCH``) NEVER spams push alerts — it is
   tracked silently as an ammunition score bonus and displayed on-demand (/list, /coin).
2. Push alerts fire ONLY when a coin wakes up from its 7-day sleep with high
   composite confidence (0-100%):
   - ``PRE_LIFTOFF`` (confidence 70-84%): First volume+structure wakeup out of a tight
     4H EMA20/EMA50 ribbon / 7d range (optimal early 1x-spot ambush point with shallow
     pullbacks).
   - ``IGNITION`` (confidence 85-100%): Full multi-factor main-wave ignition backed by
     OI expansion, counter-retail shorting fuel, and/or short-cost breakout.
3. Entry plans are tailored for **1x unleveraged spot** staging (no tight leverage
   stop-outs on normal flush wicks; structural 4H/72h invalidation + exact stop-loss %).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from config.watchlist import CoinConfig
from layer1.adaptive import AdaptiveThresholds, compute_adaptive_thresholds
from layer1.profiles import DEFAULT_PROFILE, MicrostructureProfile
from utils.models import MarketSnapshot


@dataclass(slots=True)
class LaunchFactor:
    """Single quantitative launch confidence factor with percentage points."""

    code: str
    points: int
    label_zh: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "points": self.points,
            "label_zh": self.label_zh,
            "detail": self.detail,
        }


@dataclass(slots=True)
class EntryPlan:
    """Deterministic 1x-spot staged entry zone and structural invalidation plan."""

    buy_zone_low: float | None = None
    buy_zone_high: float | None = None
    deep_retest_price: float | None = None
    invalidation_price: float | None = None
    stop_loss_pct: float | None = None
    position_sizing_zh: str = ""
    strategy_zh: str = ""
    abort_conditions_zh: str = (
        "外所现货折价≥4% / 链上1h集中进所≥$15万 / 跌破结构失效线，立即放弃或减仓"
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "buy_zone_low": self.buy_zone_low,
            "buy_zone_high": self.buy_zone_high,
            "deep_retest_price": self.deep_retest_price,
            "invalidation_price": self.invalidation_price,
            "stop_loss_pct": self.stop_loss_pct,
            "position_sizing_zh": self.position_sizing_zh,
            "strategy_zh": self.strategy_zh,
            "abort_conditions_zh": self.abort_conditions_zh,
        }


@dataclass(slots=True)
class LaunchAssessment:
    """Composite pure-Python launch evaluation (0-100% confidence) and 1x-spot plan."""

    stage: str  # "NONE" | "BASE_WATCH" | "PRE_LIFTOFF" | "IGNITION"
    stage_label_zh: str
    confidence_pct: int  # 0..100
    score: int  # alias equal to confidence_pct for uniform downstream telemetry
    should_alert: bool = False
    factors: list[LaunchFactor] = field(default_factory=list)
    summary_zh: str = ""
    entry_plan: EntryPlan | None = None
    vetoed: bool = False
    veto_reason_zh: str = ""
    fake_breakout_trap: bool = False
    trap_reason_zh: str = ""
    short_covering_watch: bool = False
    overextended_watch: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "stage_label_zh": self.stage_label_zh,
            "confidence_pct": self.confidence_pct,
            "score": self.score,
            "should_alert": self.should_alert,
            "factors": [f.to_dict() for f in self.factors],
            "summary_zh": self.summary_zh,
            "entry_plan": self.entry_plan.to_dict() if self.entry_plan is not None else None,
            "vetoed": self.vetoed,
            "veto_reason_zh": self.veto_reason_zh,
            "fake_breakout_trap": self.fake_breakout_trap,
            "trap_reason_zh": self.trap_reason_zh,
            "short_covering_watch": self.short_covering_watch,
            "overextended_watch": self.overextended_watch,
        }


def _sf(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _round_px(val: float | None) -> float | None:
    if val is None or val <= 0:
        return None
    if val >= 100:
        return round(val, 2)
    if val >= 1:
        return round(val, 4)
    if val >= 0.01:
        return round(val, 5)
    return round(val, 7)


class LaunchScorer:
    """High-confidence wakeup & main-wave scorer calibrated for 1x unleveraged spot."""

    def __init__(
        self,
        *,
        pre_liftoff_confidence: int = 70,
        ignition_confidence: int = 85,
    ) -> None:
        self.pre_liftoff_confidence = pre_liftoff_confidence
        self.ignition_confidence = ignition_confidence

    def _build_spot_entry_plan(
        self,
        stage: str,
        snapshot: MarketSnapshot,
        ms: dict[str, Any],
    ) -> EntryPlan | None:
        price = snapshot.price
        if price <= 0 or stage not in {"BASE_WATCH", "PRE_LIFTOFF", "IGNITION"}:
            return None

        washout_low = _sf(ms.get("washout_low_72h"))
        bar_open = _sf(ms.get("bar4h_open"))
        ema20 = _sf(ms.get("ema20_4h"))
        ema50 = _sf(ms.get("ema50_4h"))
        high_7d = _sf(ms.get("high_7d"))

        if stage == "BASE_WATCH":
            z_low = max(washout_low * 1.01, price * 0.92) if (washout_low and 0 < washout_low < price) else price * 0.94
            z_high = price
            inv = washout_low * 0.96 if (washout_low and 0 < washout_low < z_low) else z_low * 0.92
            mid = (z_low + z_high) / 2.0
            sl_pct = round((inv / mid - 1.0) * 100.0, 1) if mid > 0 else None
            return EntryPlan(
                buy_zone_low=_round_px(z_low),
                buy_zone_high=_round_px(z_high),
                deep_retest_price=_round_px(washout_low * 1.02) if washout_low else None,
                invalidation_price=_round_px(inv),
                stop_loss_pct=sl_pct,
                position_sizing_zh="静默蓄筹期（暂不主动报警）：不急于重仓死等，等待放量突破7日箱体后再上车",
                strategy_zh="筹码正在底部锁仓蓄力，保持观察名单跟踪，等醒来放量首枪信号再介入",
            )

        if stage == "PRE_LIFTOFF":
            # Early wakeup out of tight base (e.g. CATI 12-23, SKYAI 12-07): pullbacks are shallow (-1%..-6%).
            # Anchor primary spot zone between 7d neckline / bar open and shallow -1.5% pullback so 1x spot never misses fast trains.
            neckline_candidates = [
                x for x in (high_7d, bar_open, ema20) if x is not None and price * 0.85 <= x <= price * 0.995
            ]
            z_low = min(neckline_candidates) * 0.99 if neckline_candidates else price * 0.93
            z_high = price * 0.985
            if z_low > z_high:
                z_low = z_high * 0.95

            deep_candidates = [x for x in (ema50, washout_low) if x is not None and 0 < x < z_low]
            deep = max(deep_candidates) * 1.02 if deep_candidates else z_low * 0.93

            inv_candidates = [x for x in (washout_low, ema50) if x is not None and 0 < x < z_low]
            inv = min(inv_candidates) * 0.96 if inv_candidates else z_low * 0.90
            # Keep structural 1x-spot invalidation practical: between -6% and -24% below z_low
            inv = max(z_low * 0.76, min(inv, z_low * 0.94))
            mid = (z_low + z_high) / 2.0
            sl_pct = round((inv / mid - 1.0) * 100.0, 1) if mid > 0 else None

            return EntryPlan(
                buy_zone_low=_round_px(z_low),
                buy_zone_high=_round_px(z_high),
                deep_retest_price=_round_px(deep),
                invalidation_price=_round_px(inv),
                stop_loss_pct=sl_pct,
                position_sizing_zh="无杠杆现货分批：现价/颈线先建底仓30%（防踏空快车），回踩区间接主仓50%，留20%挂深洗位",
                strategy_zh="刚打破7日沉寂与均线粘合，属于最佳早期起飞埋伏点；无杠杆不怕插针，重点守住结构失效线",
            )

        # IGNITION (85-100%): strong main-wave bar — do not chase the peak wick; stage across bar open + deep retest.
        z_low = (
            bar_open * 0.99
            if (bar_open and price * 0.72 <= bar_open < price * 0.96)
            else price * 0.88
        )
        z_high = price * 0.965
        if z_low > z_high:
            z_low = z_high * 0.94

        deep = (
            washout_low * 1.03
            if (washout_low and z_low * 0.78 <= washout_low < z_low)
            else (ema20 if (ema20 and z_low * 0.78 <= ema20 < z_low) else z_low * 0.90)
        )
        raw_inv = (
            washout_low * 0.96
            if (washout_low and 0 < washout_low < z_low)
            else z_low * 0.88
        )
        inv = max(z_low * 0.76, min(raw_inv, z_low * 0.93))
        mid = (z_low + z_high) / 2.0
        sl_pct = round((inv / mid - 1.0) * 100.0, 1) if mid > 0 else None
        return EntryPlan(
            buy_zone_low=_round_px(z_low),
            buy_zone_high=_round_px(z_high),
            deep_retest_price=_round_px(deep),
            invalidation_price=_round_px(inv),
            stop_loss_pct=sl_pct,
            position_sizing_zh="无杠杆现货勿追尖尖！回踩买点区接主仓50%，留30%挂深洗二踩针，20%放量突破后右侧补齐",
            strategy_zh="多维主升共振已确认（放量+持仓扩容+逼空燃料），无杠杆按分批区间从容承接，回踩见OI稳住即有效",
        )

    def evaluate(
        self,
        snapshot: MarketSnapshot,
        history: Sequence[MarketSnapshot] = (),
        *,
        risk_assessment: dict[str, Any] | None = None,
        coin: CoinConfig | None = None,
        adaptive: AdaptiveThresholds | None = None,
        profile: MicrostructureProfile | None = None,
    ) -> LaunchAssessment:
        """Compute 0-100% launch confidence, alert gate, and 1x-spot entry plan."""
        prof = profile or DEFAULT_PROFILE
        is_default_prof = prof.name == "default"
        ms = snapshot.extra_signals.get("microstructure")
        ms = ms if isinstance(ms, dict) else {}
        cx = snapshot.extra_signals.get("cross_exchange_spot")
        cx = cx if isinstance(cx, dict) else {}
        oc = snapshot.extra_signals.get("onchain_flow")
        oc = oc if isinstance(oc, dict) else {}
        risk = risk_assessment if isinstance(risk_assessment, dict) else {}
        adaptive = adaptive or compute_adaptive_thresholds(snapshot, coin)

        # ------------------------------------------------------------------
        # 1) Hard Safety Veto: never call a long launch while distributing!
        # ------------------------------------------------------------------
        risk_tier = str(risk.get("tier") or "P2").upper()
        cx_valid = cx.get("status") not in ("unavailable",)
        cx_prem = _sf(cx.get("effective_premium_pct"))
        cx_worst_prem = _sf(cx.get("worst_major_premium_pct"))
        cx_spot_1h = _sf(cx.get("spot_chg_1h_pct"))
        cx_div_1h = _sf(cx.get("spot_perp_1h_divergence_pct"))
        cx_vel_dump = bool(
            cx_spot_1h is not None
            and cx_div_1h is not None
            and cx_spot_1h <= -6.0
            and cx_div_1h >= 5.0
        )
        oc_r1_usd = _sf(oc.get("realized_1h_usd")) or _sf(oc.get("cex_inflow_usd")) or 0.0
        oc_r1_pct = _sf(oc.get("realized_1h_pct")) or _sf(oc.get("cex_inflow_pct")) or 0.0

        if risk_tier == "P0":
            return LaunchAssessment(
                stage="NONE",
                stage_label_zh="风控禁多（P0高危）",
                confidence_pct=0,
                score=0,
                vetoed=True,
                veto_reason_zh="当前处于P0逃顶高危状态，禁止任何做多/起飞信号",
            )
        if cx_valid and (
            (cx_prem is not None and cx_prem >= 4.0)
            or (cx_worst_prem is not None and cx_worst_prem >= 12.0)
            or cx_vel_dump
        ):
            eff_p = max(cx_prem or 0.0, cx_worst_prem or 0.0)
            return LaunchAssessment(
                stage="NONE",
                stage_label_zh="风控禁多（外所折价出货）",
                confidence_pct=0,
                score=0,
                vetoed=True,
                veto_reason_zh=(
                    f"跨所现货显著偏弱（折价 {eff_p:+.1f}% / 1h现货 {cx_spot_1h or 0.0:+.1f}%），疑似外所出货，禁止做多"
                ),
            )
        if oc_r1_usd >= adaptive.onchain_1h_severe_usd or (
            oc_r1_pct >= 0.20 and oc_r1_usd >= adaptive.onchain_1h_early_usd
        ):
            return LaunchAssessment(
                stage="NONE",
                stage_label_zh="风控禁多（链上集中进所）",
                confidence_pct=0,
                score=0,
                vetoed=True,
                veto_reason_zh=f"近1h链上已有 ~${oc_r1_usd:,.0f}（{oc_r1_pct:.2f}%供应量）流向交易所/池子，禁止做多",
            )

        # ------------------------------------------------------------------
        # 2) Telemetry Extraction
        # ------------------------------------------------------------------
        oi_vol = _sf(ms.get("oi_to_24h_vol_ratio"))
        if oi_vol is None:
            oi_usd = snapshot.open_interest_value or (
                snapshot.open_interest * snapshot.price if snapshot.price > 0 else 0.0
            )
            if oi_usd > 0 and snapshot.quote_volume_24h > 0:
                oi_vol = round(oi_usd / snapshot.quote_volume_24h, 2)
        peak_oi_vol = _sf(ms.get("peak_oi_to_24h_vol_ratio")) or oi_vol

        regime_4h = str(ms.get("regime_4h") or "unknown")
        ribbon_gap = _sf(ms.get("ema_ribbon_gap_pct"))
        px_12h = _sf(ms.get("px_change_12h_pct"))
        oi_12h = _sf(ms.get("oi_change_12h_pct"))
        oi_4h = _sf(ms.get("oi_change_4h_pct"))
        ls_4h = _sf(ms.get("ls_change_4h_pct"))
        ls_12h = _sf(ms.get("ls_change_12h_pct"))
        bar4h_chg = _sf(ms.get("bar4h_change_pct"))
        bar4h_vm = _sf(ms.get("bar4h_vol_mult"))
        bar4h_vm7d = _sf(ms.get("bar4h_vol_mult_7d"))
        v24_vs_7d = _sf(ms.get("vol_24h_vs_7d_ratio"))
        washout_low = _sf(ms.get("washout_low_72h"))
        low_7d = _sf(ms.get("low_7d")) or washout_low
        high_3d = _sf(ms.get("high_3d"))
        high_7d = _sf(ms.get("high_7d"))
        prior_24h_high = _sf(ms.get("prior_24h_high"))
        broke_3d = bool(ms.get("broke_3d_high")) or bool(high_3d and snapshot.price > high_3d)
        broke_7d = bool(ms.get("broke_7d_high")) or bool(high_7d and snapshot.price > high_7d)
        broke_24h = bool(prior_24h_high and snapshot.price >= prior_24h_high * 0.995)
        bar15m_cls = str(ms.get("bar15m_classification") or "none")

        ls = snapshot.long_short_ratio
        # Strict default isolation: when prof.name == "default", never backfill top_ls
        # from ms["tls_now"] so snapshots with missing top-level TLS stay 100% identical to 984a6cd.
        top_ls = (
            snapshot.top_trader_long_short_ratio
            if is_default_prof
            else (
                snapshot.top_trader_long_short_ratio
                if snapshot.top_trader_long_short_ratio is not None
                else _sf(ms.get("tls_now"))
            )
        )
        fr = snapshot.funding_rate
        whale_retail_spread = (
            round(top_ls - ls, 3)
            if (top_ls is not None and ls is not None)
            else None
        )

        # Effective volume wake-up multiplier (prefer 7-day baseline to kill sideways noise!)
        eff_vm = bar4h_vm7d if bar4h_vm7d is not None else bar4h_vm

        # ------------------------------------------------------------------
        # 3) Single-Bar Parabolic Top Guard & Crowded-Retail Trap Guards
        # ------------------------------------------------------------------
        # Hard cap: ANY single 4H candle >= +22.0% NEVER directly fires IGNITION/PRE_LIFTOFF
        # (blocks NOT +97.4% top chase regardless of deep_bottom_reversal).
        # If backed by real volume + strong native OI expansion (e.g. AKE 9/18, 11/13),
        # classify as overextended_watch (wait for pullback to hold support) instead of chasing peak.
        native_oi_lagging = (
            (oi_12h is not None and oi_12h < 3.0)
            or (oi_12h is None and oi_4h is not None and oi_4h < 3.0)
        )
        strong_native_oi = (
            (oi_12h is not None and oi_12h >= 12.0)
            or (oi_4h is not None and oi_4h >= 8.0)
        )
        gls_not_worsening = (
            (ls_4h is not None and ls_4h <= 0.0)
            or (ls_12h is not None and ls_12h <= 0.0)
        )
        retail_extreme = ls is not None and ls >= 1.80 and not (strong_native_oi and gls_not_worsening)

        if bar4h_chg is not None and bar4h_chg >= prof.max_single_bar_chg_pct:
            oi_ref = oi_12h if oi_12h is not None else (oi_4h or 0.0)
            if native_oi_lagging or retail_extreme:
                return LaunchAssessment(
                    stage="NONE",
                    stage_label_zh="一柱顶出货陷阱（严禁追高）",
                    confidence_pct=0,
                    score=0,
                    fake_breakout_trap=True,
                    trap_reason_zh=(
                        f"单根4H暴涨 +{bar4h_chg:.1f}%（>={prof.max_single_bar_chg_pct:.1f}%极端透支），但币本位持仓仅变 {oi_ref:+.1f}% "
                        f"或散户已拥挤（GLS {ls if ls is not None else 0.0:.2f}），典型借流动性派发陷阱"
                    ),
                )
            return LaunchAssessment(
                stage="BASE_WATCH",
                stage_label_zh=f"单柱暴涨过热观察（+{bar4h_chg:.1f}%，严禁追尖等回踩）",
                confidence_pct=55,
                score=55,
                should_alert=False,
                summary_zh=f"单根4H涨幅+{bar4h_chg:.1f}%>={prof.max_single_bar_chg_pct:.1f}%且伴随持仓扩容({oi_ref:+.1f}%)，标记过热观察，等回踩守住支撑再复核",
                entry_plan=self._build_spot_entry_plan("BASE_WATCH", snapshot, ms),
                overextended_watch=True,
            )

        if bar4h_chg is not None and bar4h_chg > 20.0 and (native_oi_lagging or retail_extreme):
            oi_ref = oi_12h if oi_12h is not None else (oi_4h or 0.0)
            return LaunchAssessment(
                stage="NONE",
                stage_label_zh="一柱顶出货陷阱（严禁追高）",
                confidence_pct=0,
                score=0,
                fake_breakout_trap=True,
                trap_reason_zh=(
                    f"单根4H暴涨 +{bar4h_chg:.1f}%（>20%透支），但币本位持仓仅变 {oi_ref:+.1f}% "
                    f"或散户已拥挤（GLS {ls if ls is not None else 0.0:.2f}），典型借流动性派发陷阱"
                ),
            )

        price_spiked = (bar4h_chg is not None and bar4h_chg >= 8.0) or (
            px_12h is not None and px_12h >= 10.0
        )
        oi_stagnant = (oi_4h is not None and oi_4h < 5.0) and (
            oi_12h is None or oi_12h < 6.0
        )
        retail_chasing = (
            ls is not None
            and ls >= 1.50
            and (ls_4h is None or ls_4h >= 0.0)
        )
        if price_spiked and oi_stagnant and retail_chasing:
            return LaunchAssessment(
                stage="NONE",
                stage_label_zh="疑似诱多假突破（勿追）",
                confidence_pct=0,
                score=0,
                fake_breakout_trap=True,
                trap_reason_zh=(
                    f"价格脉冲（4H {bar4h_chg or 0.0:+.1f}%），但4H持仓仅变 {oi_4h:+.1f}% "
                    f"且散户多空比高达 {ls:.2f}（{ls_4h or 0.0:+.1f}%，散户追多无逼空燃料），警惕假突破反杀"
                ),
            )

        # Profile-gated whale net-short trap veto (top traders net short while retail is way more long)
        if (
            prof.enable_whale_short_trap_veto
            and top_ls is not None
            and top_ls < 1.0
            and whale_retail_spread is not None
            and whale_retail_spread <= -0.35
            and (
                (eff_vm is not None and eff_vm >= 1.8)
                or price_spiked
                or broke_7d
                or broke_3d
            )
        ):
            return LaunchAssessment(
                stage="NONE",
                stage_label_zh="大户净空反手压制（散户接盘陷阱）",
                confidence_pct=0,
                score=0,
                fake_breakout_trap=True,
                trap_reason_zh=(
                    f"大户持仓多空比净空({top_ls:.2f}<1.0)且远弱于散户({ls:.2f}，"
                    f"剪刀差 {whale_retail_spread:+.2f})，缺乏大户净多支撑，禁止追涨点火"
                ),
            )

        # Profile-gated overheated retail crowding veto (enabled only for high-control box profiles)
        if prof.enable_retail_crowding_veto:
            mult_30d = (
                snapshot.price / snapshot.low_30d
                if (snapshot.low_30d is not None and snapshot.low_30d > 0)
                else None
            )
            retail_not_flipping_short = bool(ls_4h is None or ls_4h > -5.0)
            in_elevated_chase_zone = bool(
                mult_30d is not None
                and mult_30d >= 2.00
                and ls is not None
                and ls >= 1.95
                and whale_retail_spread is not None
                and whale_retail_spread <= -0.45
            )
            if (
                ls is not None
                and top_ls is not None
                and ls >= 1.85
                and whale_retail_spread is not None
                and whale_retail_spread <= -0.25
                and (retail_not_flipping_short or in_elevated_chase_zone)
                and (
                    (eff_vm is not None and eff_vm >= 1.8)
                    or price_spiked
                    or broke_7d
                    or broke_3d
                )
            ):
                return LaunchAssessment(
                    stage="NONE",
                    stage_label_zh="散户过热拥挤（大户无净多优势）",
                    confidence_pct=0,
                    score=0,
                    fake_breakout_trap=True,
                    trap_reason_zh=(
                        f"散户多空比过热({ls:.2f})且大户持仓多空比({top_ls:.2f})无净多优势"
                        f"（剪刀差 {whale_retail_spread:+.2f}），禁止追高点火"
                    ),
                )

        # Profile-gated climax-volume chase watch (for pullback_no_chase regime):
        # extreme single-bar volume climax after moving away from 7d low waits for pullback.
        if prof.climax_vol_chase_mult_7d is not None and eff_vm is not None and eff_vm >= prof.climax_vol_chase_mult_7d:
            bar4h_open_px_chk = _sf(ms.get("bar4h_open"))
            pre_bar_px_chk = bar4h_open_px_chk if (bar4h_open_px_chk and bar4h_open_px_chk > 0) else snapshot.price
            if low_7d and low_7d > 0 and (pre_bar_px_chk / low_7d) >= prof.climax_vol_chase_min_low_7d_mult:
                return LaunchAssessment(
                    stage="BASE_WATCH",
                    stage_label_zh=f"放量脉冲等待回踩（{eff_vm:.1f}x量，勿追单柱脉冲）",
                    confidence_pct=55,
                    score=55,
                    should_alert=False,
                    summary_zh=(
                        f"4H脉冲放量{eff_vm:.1f}x且起爆前已高于7日低点{pre_bar_px_chk / low_7d:.2f}x，"
                        "按回踩确认模板静默观察，等回踩守住OI再介入"
                    ),
                    entry_plan=self._build_spot_entry_plan("BASE_WATCH", snapshot, ms),
                    overextended_watch=True,
                )

        # Avoid falsely vetoing structurally high-GLS coins when GLS is falling/flat AND native OI surges
        retail_way_more_bullish = (
            ls is not None
            and top_ls is not None
            and ls >= 1.80
            and ls >= top_ls * 1.25
            and not (strong_native_oi and gls_not_worsening)
            and (oi_4h is None or oi_4h < 10.0)
        )
        if retail_way_more_bullish and (eff_vm is not None and eff_vm >= 2.0):
            return LaunchAssessment(
                stage="NONE",
                stage_label_zh="散户扎堆追多（大户未跟）",
                confidence_pct=0,
                score=0,
                fake_breakout_trap=True,
                trap_reason_zh=(
                    f"虽有放量，但散户多空比({ls:.2f})远高于大户持仓多空比({top_ls:.2f})，"
                    "属于散户扎堆追多形态，起飞置信度低"
                ),
            )

        # ------------------------------------------------------------------
        # 4) Wake-Up Gate: separate sleeping multi-month bases from liftoffs!
        # ------------------------------------------------------------------
        oi_surging_now = (oi_4h is not None and oi_4h >= 12.0) or (oi_12h is not None and oi_12h >= 18.0)
        vol_awake = (
            (eff_vm is not None and eff_vm >= 2.5)
            or (v24_vs_7d is not None and v24_vs_7d >= 2.2 and (eff_vm is None or eff_vm >= 1.8))
            or (oi_surging_now and ((eff_vm is not None and eff_vm >= 1.8) or (bar4h_vm is not None and bar4h_vm >= 2.5)))
        )
        px_awake = (bar4h_chg is not None and bar4h_chg >= adaptive.bar4h_awake_pct) or (
            px_12h is not None
            and px_12h >= round(adaptive.bar4h_awake_pct * 1.33, 2)
            and (bar4h_chg is None or bar4h_chg >= 2.0)
        )
        deep_bottom_reversal = (
            (bar4h_chg is not None and bar4h_chg >= 12.0)
            and (eff_vm is not None and eff_vm >= 2.2)
            and (oi_4h is not None and oi_4h >= 15.0)
            and (ls_4h is not None and ls_4h <= -6.0)
        )
        coiled_box_breakout = bool(
            prof.enable_coiled_box_support
            and broke_7d
            and (eff_vm is not None and eff_vm >= 4.0)
            and (bar4h_chg is not None and bar4h_chg >= 6.0)
            and (
                (oi_4h is not None and oi_4h >= 8.0)
                or (oi_12h is not None and oi_12h >= 12.0)
            )
            and (
                (whale_retail_spread is not None and whale_retail_spread >= 0.35)
                or (ls is not None and ls < 1.0)
            )
        )
        structure_ok = (
            regime_4h == "bullish"
            or deep_bottom_reversal
            or coiled_box_breakout
            or (regime_4h != "bearish" and (broke_7d or broke_3d or (eff_vm is not None and eff_vm >= 4.0)))
        )

        # If coin is still asleep (boring multi-month accumulation), NEVER push an alert!
        if not (vol_awake and px_awake and structure_ok):
            base_pts = 0
            base_parts: list[str] = []
            if (oi_vol is not None and oi_vol >= 0.8) or (peak_oi_vol is not None and peak_oi_vol >= 1.2):
                base_pts += 20
                base_parts.append(f"OI/成交锁仓{max(oi_vol or 0.0, peak_oi_vol or 0.0):.2f}x")
            if ribbon_gap is not None and ribbon_gap <= 4.5:
                base_pts += 15
                base_parts.append(f"4H均线紧粘合({ribbon_gap:.1f}%)")
            if top_ls is not None and ls is not None and ls > 0 and top_ls >= ls * 1.20 and top_ls >= 1.20:
                base_pts += 10
                base_parts.append(f"大户{top_ls:.2f}>散户{ls:.2f}")
            if oi_12h is not None and oi_12h >= 10.0:
                base_pts += 10
                base_parts.append(f"12h静默增仓+{oi_12h:.1f}%")
            coiled_box_watch_ok = bool(
                regime_4h != "bearish"
                or (
                    prof.enable_coiled_box_support
                    and ribbon_gap is not None
                    and ribbon_gap <= 6.0
                    and whale_retail_spread is not None
                    and whale_retail_spread >= 0.80
                    and oi_vol is not None
                    and oi_vol >= 1.0
                )
            )
            if base_pts >= 25 and coiled_box_watch_ok:
                conf = min(55, base_pts)
                return LaunchAssessment(
                    stage="BASE_WATCH",
                    stage_label_zh="静默蓄筹底座（等待醒来放量）",
                    confidence_pct=conf,
                    score=conf,
                    should_alert=False,
                    summary_zh=" + ".join(base_parts) + "（尚未放量突破7日沉寂，静默跟踪不打扰）",
                    entry_plan=self._build_spot_entry_plan("BASE_WATCH", snapshot, ms),
                )
            return LaunchAssessment(
                stage="NONE",
                stage_label_zh="暂无起飞信号",
                confidence_pct=0,
                score=0,
                should_alert=False,
                summary_zh="尚未出现打破7日沉寂的放量突破信号",
            )

        # ------------------------------------------------------------------
        # 5) Awake & Breaking Out: Score 0-100% Liftoff Confidence
        # ------------------------------------------------------------------
        factors: list[LaunchFactor] = []
        conf = 0

        # Pillar 1: 7-Day Volume Wakeup + Range Breakout (max +30%)
        p1 = 0
        p1_parts: list[str] = []
        if eff_vm is not None and eff_vm >= 3.5:
            p1 += 20
            p1_parts.append(f"4H成交放量{eff_vm:.1f}倍(破7日沉寂)")
        elif eff_vm is not None and eff_vm >= 2.5:
            p1 += 15
            p1_parts.append(f"4H成交放量{eff_vm:.1f}倍")
        elif eff_vm is not None and eff_vm >= 1.8 and oi_surging_now:
            p1 += 15
            p1_parts.append(f"放量{eff_vm:.1f}倍叠加持仓突增")
        elif v24_vs_7d is not None and v24_vs_7d >= 2.2:
            p1 += 15
            p1_parts.append(f"24h成交达7日均量{v24_vs_7d:.1f}倍")

        if broke_7d:
            p1 += 10
            p1_parts.append("突破7日箱体前高")
        elif broke_3d or broke_24h:
            p1 += 6
            p1_parts.append("突破3日/24h前高")

        p1 = min(30, p1)
        if p1 > 0:
            conf += p1
            factors.append(
                LaunchFactor(
                    code="wakeup_breakout",
                    points=p1,
                    label_zh="打破7日沉寂放量突破",
                    detail="，".join(p1_parts),
                )
            )

        # Pillar 2: 4H EMA20/EMA50 Coiled Ribbon Breakout (max +20%)
        p2 = 0
        p2_parts: list[str] = []
        if regime_4h == "bullish":
            p2 += 10
            p2_parts.append("站稳4H EMA20/EMA50上方")
        elif deep_bottom_reversal:
            p2 += 15
            p2_parts.append("深跌底部放量+持仓暴增V反起爆")
        elif coiled_box_breakout:
            p2 += 12
            p2_parts.append("缩量箱体放量突破+原生OI扩张")
        if ribbon_gap is not None:
            if ribbon_gap <= 4.5:
                p2 += 10
                p2_parts.append(f"双均线极致粘合({ribbon_gap:.1f}%)首次发散")
            elif ribbon_gap <= 8.0:
                p2 += 5
                p2_parts.append(f"双均线较紧({ribbon_gap:.1f}%)")
        p2 = min(20, p2)
        if p2 > 0:
            conf += p2
            factors.append(
                LaunchFactor(
                    code="ema_ribbon_breakout",
                    points=p2,
                    label_zh="4H均线收口发散",
                    detail="，".join(p2_parts),
                )
            )

        # Pillar 3: Real OI Expansion (max +20%)
        p3 = 0
        p3_detail = ""
        has_oi_expansion = False
        if (oi_4h is not None and oi_4h >= 15.0) or (oi_12h is not None and oi_12h >= 25.0):
            p3 = 20
            has_oi_expansion = True
            p3_detail = f"4H持仓暴增+{oi_4h:.1f}%" if (oi_4h is not None and oi_4h >= 15.0) else f"12H持仓暴增+{oi_12h:.1f}%"
        elif (oi_4h is not None and oi_4h >= 7.0) or (oi_12h is not None and oi_12h >= 12.0):
            p3 = 14
            has_oi_expansion = True
            p3_detail = f"4H持仓增长+{oi_4h:.1f}%" if (oi_4h is not None and oi_4h >= 7.0) else f"12H持仓增长+{oi_12h:.1f}%"
        elif (oi_4h is not None and oi_4h >= 3.0) or (oi_12h is not None and oi_12h >= 5.0):
            p3 = 7
            p3_detail = f"持仓温和抬升({oi_4h if oi_4h is not None else oi_12h:+.1f}%)"
        elif oi_4h is None and oi_12h is None and eff_vm is not None and eff_vm >= 6.0 and (bar4h_chg or 0.0) >= 12.0:
            # OHLCV-only fallback (e.g. >30d historical waves like AKE W1/W2/W3 or brand-new listings)
            p3 = 20
            has_oi_expansion = True
            p3_detail = f"极端放量爆发({eff_vm:.1f}x量 / +{bar4h_chg:.1f}%)"
        if p3 > 0:
            conf += p3
            factors.append(
                LaunchFactor(
                    code="oi_expansion",
                    points=p3,
                    label_zh="真实资金持仓扩容",
                    detail=p3_detail,
                )
            )

        # Pillar 4: Counter-Retail Squeeze Fuel & Whale Alignment (max +20%)
        p4 = 0
        p4_parts: list[str] = []
        has_squeeze_fuel = False
        if (ls_4h is not None and ls_4h <= -6.0) or (ls_12h is not None and ls_12h <= -10.0):
            p4 += 12
            has_squeeze_fuel = True
            v = ls_4h if (ls_4h is not None and ls_4h <= -6.0) else (ls_12h or 0.0)
            p4_parts.append(f"散户多空比急降{v:+.1f}%(反手做空当燃料)")
        elif ls_4h is not None and ls_4h < 0.0:
            p4 += 5
            p4_parts.append(f"散户多空比拐头向下({ls_4h:+.1f}%)")

        if ls is not None and ls < 1.0:
            p4 += 10 if ls < 0.85 else 8
            has_squeeze_fuel = True
            p4_parts.append(f"散户多空比仅{ls:.2f}")

        short_avg = snapshot.whale_short_avg_price
        if short_avg and short_avg > 0 and snapshot.price > short_avg * 1.005 and (snapshot.whale_short_qty or 0.0) > 0:
            p4 += 10
            has_squeeze_fuel = True
            p4_parts.append(f"站稳空头成本线(${short_avg:.6g})上方")
        elif top_ls is not None and ls is not None and ls > 0 and top_ls >= ls * 1.15 and top_ls >= 1.10:
            p4 += 8
            p4_parts.append(f"大户多空{top_ls:.2f}>散户{ls:.2f}")
        elif (
            (snapshot.smart_money_net_1h_usd or 0.0) >= adaptive.sm_inflow_1h_usd
            or (snapshot.smart_money_net_24h_usd or 0.0) >= adaptive.sm_inflow_24h_usd
        ):
            p4 += 6
            p4_parts.append("聪明钱持续净流入")

        p4 = min(20, p4)
        if p4 > 0:
            conf += p4
            factors.append(
                LaunchFactor(
                    code="counter_retail_squeeze",
                    points=p4,
                    label_zh="筹码结构/逼空燃料",
                    detail="，".join(p4_parts),
                )
            )

        # Pillar 5: Long-Base Accumulation Ammo Bonus (max +15%)
        p5 = 0
        p5_parts: list[str] = []
        if (oi_vol is not None and oi_vol >= 0.7) or (peak_oi_vol is not None and peak_oi_vol >= 1.2):
            p5 += 10
            p5_parts.append(f"前期高锁仓底座(OI/成交{max(oi_vol or 0.0, peak_oi_vol or 0.0):.2f}x)")
        if bar15m_cls == "shakeout_recovery":
            p5 += 8
            p5_parts.append("15m深针洗盘V反")
        elif washout_low and 0 < washout_low < snapshot.price <= washout_low * 1.65:
            p5 += 6
            bounce = (snapshot.price / washout_low - 1.0) * 100.0
            p5_parts.append(f"72h洗盘低点反抽+{bounce:.1f}%")
        p5 = min(15, p5)
        if p5 > 0:
            conf += p5
            factors.append(
                LaunchFactor(
                    code="accumulation_ammo_base",
                    points=p5,
                    label_zh="底部蓄筹弹药充足",
                    detail="，".join(p5_parts),
                )
            )

        # Penalties
        if fr is not None and fr >= 0.0005:
            conf -= 15
            factors.append(
                LaunchFactor(
                    code="overheated_funding",
                    points=-15,
                    label_zh="正资费偏热(-15%)",
                    detail=f"资费+{fr * 100.0:.3f}%，谨防短线洗多",
                )
            )
        if high_7d and high_7d > 0 and snapshot.price > high_7d * 1.28:
            conf -= 10
            factors.append(
                LaunchFactor(
                    code="extended_above_7d",
                    points=-10,
                    label_zh="已远离7日突破口(-10%)",
                    detail=f"高于7日突破口+{(snapshot.price / high_7d - 1.0) * 100:.0f}%，仅等回踩不追高",
                )
            )
        bar4h_open_px = _sf(ms.get("bar4h_open"))
        pre_bar_px = bar4h_open_px if (bar4h_open_px and bar4h_open_px > 0) else snapshot.price
        low_7d_mult: float | None = None
        if low_7d and low_7d > 0:
            low_7d_mult = pre_bar_px / low_7d
            if low_7d_mult >= 1.65:
                return LaunchAssessment(
                    stage="BASE_WATCH",
                    stage_label_zh=f"位置偏高观察（距7日低点{low_7d_mult:.2f}x，禁追顶）",
                    confidence_pct=50,
                    score=50,
                    should_alert=False,
                    summary_zh=f"起爆前已高于7日低点{low_7d_mult:.2f}x（>=1.65x禁推追顶线），仅静默观察等待回踩",
                    entry_plan=self._build_spot_entry_plan("BASE_WATCH", snapshot, ms),
                    overextended_watch=True,
                )
            if low_7d_mult >= 1.40:
                conf -= 20
                factors.append(
                    LaunchFactor(
                        code="extended_above_7d_low",
                        points=-20,
                        label_zh=f"距7日低点已涨{low_7d_mult:.2f}x(-20%)",
                        detail=f"起爆前已高于7日低点{low_7d_mult:.2f}x（>=1.40x偏高区），谨防追高透支",
                    )
                )
        if bar4h_chg is not None and bar4h_chg > 18.0:
            conf -= 15
            factors.append(
                LaunchFactor(
                    code="overextended_single_4h_bar",
                    points=-15,
                    label_zh="单4H涨幅超18%透支(-15%)",
                    detail=f"单柱已涨+{bar4h_chg:.1f}%（超出+4%~+18%最优首枪区），仅等回踩不追尖",
                )
            )
        if (
            ls is not None
            and top_ls is not None
            and ls >= 1.60
            and ls > top_ls * 1.15
            and not (strong_native_oi and gls_not_worsening)
        ):
            conf -= 15
            factors.append(
                LaunchFactor(
                    code="retail_crowded",
                    points=-15,
                    label_zh="散户偏拥挤(-15%)",
                    detail=f"散户多空比{ls:.2f}高于大户{top_ls:.2f}",
                )
            )

        conf = max(0, min(100, conf))

        # Short-covering breakout observation (Codex finding): volume+structure broke out
        # while native OI contracted (<0%). Retain gentle watch status instead of pushing a
        # high-conviction chase alert.
        is_short_covering_only = bool(
            (oi_12h is not None and oi_12h < 0.0)
            and (oi_4h is None or oi_4h < 0.0)
            and not has_oi_expansion
        )
        if is_short_covering_only:
            watch_conf = min(conf, self.pre_liftoff_confidence - 5)
            pos_factors = [f for f in factors if f.points > 0]
            summary_zh = " + ".join(f"{f.label_zh}({f.detail})" for f in pos_factors)
            return LaunchAssessment(
                stage="BASE_WATCH",
                stage_label_zh=f"放量突破·空头回补观察（置信度{watch_conf}%，OI回落暂不强推）",
                confidence_pct=watch_conf,
                score=watch_conf,
                should_alert=False,
                factors=factors,
                summary_zh=summary_zh + f" ｜ 币本位OI回落({oi_12h:+.1f}%)，按空头回补温和观察",
                entry_plan=self._build_spot_entry_plan("BASE_WATCH", snapshot, ms),
                short_covering_watch=True,
            )

        # Reject dead-cat bounces still >= 10% below a recent 72h blow-off peak when current 4H OI is weak
        high_72h = _sf(ms.get("high_72h")) or _sf(ms.get("high_3d"))
        dd_from_72h = (
            (snapshot.price / high_72h - 1.0) * 100.0
            if (high_72h is not None and high_72h > 0)
            else None
        )
        if (
            dd_from_72h is not None
            and dd_from_72h <= -10.0
            and (oi_4h is not None and oi_4h < 5.0)
            and (ls is not None and ls >= 1.80)
        ):
            return LaunchAssessment(
                stage="NONE",
                stage_label_zh="暴跌反抽陷阱（距72h高点深套）",
                confidence_pct=0,
                score=0,
                fake_breakout_trap=True,
                trap_reason_zh=(
                    f"现价仍较72h高点回撤 {dd_from_72h:.1f}%，且4H原生持仓仅 {oi_4h:+.1f}%、散户拥挤({ls:.2f})，属急跌反抽陷阱"
                ),
            )

        # Hard native-OI backing gate for PRE_LIFTOFF / IGNITION alerts:
        # require oi_4h >= +5% OR oi_12h >= +8% (unless OI telemetry is absent in OHLCV-only mode).
        has_oi_telemetry = oi_4h is not None or oi_12h is not None
        has_min_oi_backing = (
            not has_oi_telemetry
            or (oi_4h is not None and oi_4h >= 5.0)
            or (oi_12h is not None and oi_12h >= 8.0)
        )

        # ------------------------------------------------------------------
        # 6) Stage Classification (only >=70% + real OI backing triggers push!)
        # ------------------------------------------------------------------
        if conf >= self.ignition_confidence and has_min_oi_backing and (has_oi_expansion or has_squeeze_fuel):
            stage = "IGNITION"
            stage_label = f"主升确认·逼空点火（置信度{conf}%）"
            should_alert = True
        elif conf >= self.pre_liftoff_confidence and has_min_oi_backing:
            stage = "PRE_LIFTOFF"
            stage_label = f"即将起飞·首枪突破（置信度{conf}%）"
            should_alert = True
        else:
            stage = "BASE_WATCH" if (p5 >= 8 or conf >= 55) else "NONE"
            no_oi_note = "，原生OI增仓不足" if (conf >= self.pre_liftoff_confidence and not has_min_oi_backing) else "，未达70%推送线"
            stage_label = (
                f"异动待确认（置信度{conf}%{no_oi_note}）"
                if stage == "BASE_WATCH"
                else "暂无起飞信号"
            )
            should_alert = False

        pos_factors = [f for f in factors if f.points > 0]
        neg_factors = [f for f in factors if f.points < 0]
        summary_zh = " + ".join(f"{f.label_zh}({f.detail})" for f in pos_factors)
        if neg_factors:
            summary_zh += " ｜ 扣分：" + "；".join(f"{f.label_zh}" for f in neg_factors)

        entry_plan = self._build_spot_entry_plan(stage, snapshot, ms) if stage != "NONE" else None

        return LaunchAssessment(
            stage=stage,
            stage_label_zh=stage_label,
            confidence_pct=conf,
            score=conf,
            should_alert=should_alert,
            factors=factors,
            summary_zh=summary_zh,
            entry_plan=entry_plan,
        )
