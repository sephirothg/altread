"""Pure-Python universal cycle-stage classifier and dynamic milestone detector (zero LLM).

Applies uniformly to ANY Binance perpetual futures symbol in the watchlist:
1. Computes 90-day structural range (low_90d, high_90d, bottom multiple, drawdown)
   and 7-day OI trend with 30-minute per-symbol TTL caching.
2. Classifies the coin's current market cycle stage deterministically from
   objective derivatives, Smart Money, microstructure, and on-chain metrics,
   generating plain-Chinese descriptions of:
   - Current cycle stage (当前阶段)
   - Active large-capital behavior (大资金当前动向)
   - High-probability next scenarios & invalidation levels (接下来大概率剧本与关键位)
3. Detects universal cycle milestones (approaching/breaking 90d high, crossing
   3x / 5x / 8x / 10x from 90d low) without hard-coding coin-specific prices.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.parse
import urllib.request
import zlib
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from config.settings import Layer1Thresholds
from config.watchlist import CoinConfig
from layer1.adaptive import compute_adaptive_thresholds
from layer1.extensions import AnomalyRule, SignalProvider
from utils.models import AnomalyHit, MarketSnapshot

logger = logging.getLogger(__name__)

_CYCLE_MULTIPLES: tuple[tuple[float, str], ...] = (
    (3.0, "3x 第一大浪目标区"),
    (5.0, "5x 二波主升目标区"),
    (8.0, "8x 加速拓展目标区"),
    (10.0, "10x 情绪极值脉冲区"),
)


@dataclass(slots=True)
class CycleContext:
    """90-day and 30-day price range, daily upper wick, and 7-day OI context for one perp symbol."""

    low_90d: float
    high_90d: float
    oi_change_7d_pct: float | None = None
    low_30d: float | None = None
    high_30d: float | None = None
    daily_upper_wick_pct: float | None = None


@dataclass(slots=True)
class CycleStageAssessment:
    """Structured universal cycle stage diagnosis and actionable reference levels."""

    stage_code: str
    stage_label_zh: str
    capital_action_zh: str
    next_playbook_zh: str
    low_90d: float | None
    high_90d: float | None
    mult_90d: float | None
    drawdown_from_90d_high_pct: float | None
    defense_price: float | None
    defense_label_zh: str
    next_milestone_price: float | None
    next_milestone_label_zh: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class CycleDataClient(ABC):
    """Abstract client providing throttled 90d range and 7d OI trend."""

    @abstractmethod
    def fetch_cycle_context(self, binance_symbol: str) -> CycleContext | None:
        """Fetch 90d daily range and 7d OI trend."""


class LiveCycleDataClient(CycleDataClient):
    """Pure-Python stdlib Binance Futures client with 30-min per-symbol TTL cache."""

    def __init__(
        self,
        *,
        base_url: str = "https://fapi.binance.com",
        timeout_seconds: float = 10.0,
        ttl_seconds: float = 1800.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._ttl = ttl_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, CycleContext | None]] = {}

    def _effective_ttl(self, binance_symbol: str) -> float:
        # Deterministic per-symbol jitter (+/-10%) prevents synchronized 14-coin cache expiry
        if self._ttl <= 60.0:
            return self._ttl
        bucket = (zlib.crc32(binance_symbol.upper().encode("utf-8")) % 21) - 10
        return self._ttl * (1.0 + bucket * 0.01)

    def _get_json(self, path: str, params: dict[str, Any]) -> Any:
        url = f"{self._base_url}{path}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"User-Agent": "altcoin-monitor-cycle/0.1"})
        with urllib.request.urlopen(req, timeout=self._timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def fetch_cycle_context(self, binance_symbol: str) -> CycleContext | None:
        now = self._clock()
        eff_ttl = self._effective_ttl(binance_symbol)
        with self._lock:
            cached = self._cache.get(binance_symbol)
            if cached is not None and (now - cached[0]) < eff_ttl:
                return cached[1]

        result: CycleContext | None = None
        try:
            kl = self._get_json(
                "/fapi/v1/klines",
                {"symbol": binance_symbol, "interval": "1d", "limit": 90},
            )
            valid_kl = [k for k in kl if isinstance(k, list) and len(k) >= 5]
            lows = [float(k[3]) for k in valid_kl if float(k[3]) > 0]
            highs = [float(k[2]) for k in valid_kl if float(k[2]) > 0]
            if lows and highs:
                recent30 = valid_kl[-30:]
                lows30 = [float(k[3]) for k in recent30 if float(k[3]) > 0]
                highs30 = [float(k[2]) for k in recent30 if float(k[2]) > 0]
                low_30d = min(lows30) if lows30 else None
                high_30d = max(highs30) if highs30 else None
                upper_wick_pct: float | None = None
                last_bar = valid_kl[-1]
                o, h, c = float(last_bar[1]), float(last_bar[2]), float(last_bar[4])
                if o > 0 and h > 0 and c > 0:
                    body_top = max(o, c)
                    upper_wick_pct = round(max(0.0, (h - body_top) / body_top * 100.0), 2)

                oi_7d: float | None = None
                try:
                    oi_hist = self._get_json(
                        "/futures/data/openInterestHist",
                        {"symbol": binance_symbol, "period": "1d", "limit": 8},
                    )
                    vals = [
                        float(x.get("sumOpenInterestValue") or 0.0)
                        for x in oi_hist
                        if float(x.get("sumOpenInterestValue") or 0.0) > 0
                    ]
                    if len(vals) >= 2:
                        oi_7d = round((vals[-1] / vals[0] - 1.0) * 100.0, 1)
                except Exception:
                    oi_7d = None
                result = CycleContext(
                    low_90d=min(lows),
                    high_90d=max(highs),
                    oi_change_7d_pct=oi_7d,
                    low_30d=low_30d,
                    high_30d=high_30d,
                    daily_upper_wick_pct=upper_wick_pct,
                )
        except Exception as exc:
            logger.debug("Cycle 90d context unavailable for %s: %s", binance_symbol, exc)
            result = cached[1] if cached is not None else None

        with self._lock:
            self._cache[binance_symbol] = (now, result)
        return result


def _next_milestone(
    price: float,
    low_90d: float | None,
    high_90d: float | None,
    *,
    high_30d: float | None = None,
    high_7d: float | None = None,
) -> tuple[float | None, str]:
    """Compute the nearest meaningful upside milestone above current price.

    Handles both early-cycle bases (3x/5x/8x/10x off 90d low + 90d high) AND
    multi-wave extensions after a micro-cap has already surged >=5x into mid-cap
    territory (30d/7d consolidation breakouts & 1.25x/1.50x wave extensions).
    """
    candidates: list[tuple[float, str]] = []
    if high_30d and high_30d > price * 1.03 and (not high_90d or high_30d < high_90d * 0.97):
        candidates.append((high_30d, "30日波段前高阻力位"))
    if high_90d and high_90d > price * 1.03:
        candidates.append((high_90d, "90日前高阻力位"))
    if low_90d and low_90d > 0:
        for mult, label in _CYCLE_MULTIPLES:
            lvl = low_90d * mult
            if lvl > price * 1.05:
                candidates.append((lvl, f"90日低点 {label}"))
    if not candidates and price > 0:
        # Post-10x / price-discovery multi-wave extension targets anchored to recent structure
        anchor = max(x for x in (high_90d or 0.0, high_30d or 0.0, high_7d or 0.0, price) if x > 0)
        for ext, lbl in ((1.25, "高位波段+25%拓展位"), (1.50, "高位波段+50%拓展位")):
            lvl = anchor * ext
            if lvl > price * 1.05:
                candidates.append((lvl, lbl))
                break
    if not candidates:
        return None, "已处高位拓展区（关注分批止盈）"
    candidates.sort(key=lambda x: x[0])
    return round(candidates[0][0], 8), candidates[0][1]


def _defense_level(snapshot: MarketSnapshot, low_90d: float | None) -> tuple[float | None, str]:
    """Compute the most relevant dynamic defense / invalidation price below current price."""
    if (
        snapshot.whale_long_avg_price
        and snapshot.whale_long_avg_price > 0
        and snapshot.whale_long_avg_price < snapshot.price
    ):
        return snapshot.whale_long_avg_price, "聪明钱多头平均成本线"
    if snapshot.low_30d and snapshot.low_30d > 0 and snapshot.low_30d < snapshot.price:
        return snapshot.low_30d, "30日阶段低点支撑"
    if low_90d and low_90d > 0 and low_90d < snapshot.price:
        return low_90d, "90日底部结构底线"
    return None, "暂无明确下方成本支撑"


def _fmt_u_compact(usd: float | None, *, signed: bool = False) -> str:
    """Format a USD figure compactly in plain Chinese (万U / U)."""
    if usd is None:
        return "未知"
    sign = "-" if usd < 0 else ("+" if signed and usd > 0 else "")
    a = abs(usd)
    if a >= 100_000_000.0:
        return f"{sign}{a / 100_000_000.0:.2f}亿U"
    if a >= 10_000.0:
        return f"{sign}{a / 10_000.0:.1f}万U"
    return f"{sign}{a:,.0f}U"


def _quantified_capital_note(snapshot: MarketSnapshot) -> str:
    """Explicitly state WHERE (Binance perp Smart Money), LONG vs SHORT, and USD size."""
    parts: list[str] = []
    px = snapshot.ref_minute_price or snapshot.price
    l_not = (snapshot.whale_long_qty * px) if (snapshot.whale_long_qty and px > 0) else None
    s_not = (snapshot.whale_short_qty * px) if (snapshot.whale_short_qty and px > 0) else None

    if l_not is not None or s_not is not None:
        l_pnl_s = ""
        if snapshot.whale_long_avg_price and snapshot.whale_long_avg_price > 0 and snapshot.price > 0:
            lp = (snapshot.price / snapshot.whale_long_avg_price - 1.0) * 100.0
            l_pnl_s = f",{'浮盈' if lp >= 0 else '浮亏'}{lp:+.1f}%"
        s_pnl_s = ""
        if snapshot.whale_short_avg_price and snapshot.whale_short_avg_price > 0 and snapshot.price > 0:
            sp = (1.0 - snapshot.price / snapshot.whale_short_avg_price) * 100.0
            s_pnl_s = f",{'浮盈' if sp >= 0 else '浮亏'}{sp:+.1f}%"
        has_sm_headcount = snapshot.whale_long_count is not None or snapshot.whale_short_count is not None
        if has_sm_headcount:
            l_cnt_s = f"{snapshot.whale_long_count}人" if snapshot.whale_long_count is not None else ""
            s_cnt_s = f"{snapshot.whale_short_count}人" if snapshot.whale_short_count is not None else ""
            l_str = f"多单{l_cnt_s}约{_fmt_u_compact(l_not)}{l_pnl_s}" if l_not is not None else ""
            s_str = f"空单{s_cnt_s}约{_fmt_u_compact(s_not)}{s_pnl_s}" if s_not is not None else ""
            venue_lbl = "币安合约聪明钱"
        else:
            l_str = f"多单约{_fmt_u_compact(l_not)}{l_pnl_s}" if l_not is not None else ""
            s_str = f"空单约{_fmt_u_compact(s_not)}{s_pnl_s}" if s_not is not None else ""
            venue_lbl = "币安大户持仓估算"
        side_txt = " vs ".join(x for x in (l_str, s_str) if x)
        if side_txt:
            parts.append(f"{venue_lbl}({side_txt})")

    if snapshot.smart_money_net_1h_usd is not None or snapshot.smart_money_net_24h_usd is not None:
        net_bits: list[str] = []
        if snapshot.smart_money_net_1h_usd is not None:
            net_bits.append(f"1h{_fmt_u_compact(snapshot.smart_money_net_1h_usd, signed=True)}")
        if snapshot.smart_money_net_24h_usd is not None:
            net_bits.append(f"24h{_fmt_u_compact(snapshot.smart_money_net_24h_usd, signed=True)}")
        prefix = "净流" if parts else "币安合约聪明钱净流"
        parts.append(f"{prefix}{' / '.join(net_bits)}")

    return "，".join(parts)


def classify_cycle_stage(
    snapshot: MarketSnapshot,
    cycle_ctx: CycleContext | None,
    *,
    microstructure: dict[str, Any] | None = None,
    risk: dict[str, Any] | None = None,
    coin: CoinConfig | None = None,
) -> CycleStageAssessment:
    """Deterministically classify any coin's cycle stage and large-capital playbook."""
    ms = microstructure or snapshot.extra_signals.get("microstructure") or {}
    risk = risk or {}
    onchain = snapshot.extra_signals.get("onchain_flow") or {}
    cx = snapshot.extra_signals.get("cross_exchange_spot") or {}
    adaptive = compute_adaptive_thresholds(snapshot, coin)

    low_90d = cycle_ctx.low_90d if cycle_ctx else snapshot.low_30d
    high_90d = cycle_ctx.high_90d if cycle_ctx else snapshot.high_30d
    oi_7d = cycle_ctx.oi_change_7d_pct if cycle_ctx else None

    mult_90d = round(snapshot.price / low_90d, 2) if (low_90d and low_90d > 0) else None
    dd_90d = (
        round((snapshot.price / high_90d - 1.0) * 100.0, 1)
        if (high_90d and high_90d > 0)
        else None
    )

    oi_usd = snapshot.open_interest_value or (
        snapshot.open_interest * snapshot.price if snapshot.price > 0 else 0.0
    )
    oi_vol = (
        float(ms["oi_to_24h_vol_ratio"])
        if ms.get("oi_to_24h_vol_ratio") is not None
        else (round(oi_usd / snapshot.quote_volume_24h, 2) if (oi_usd > 0 and snapshot.quote_volume_24h > 0) else None)
    )
    regime_4h = str(ms.get("regime_4h") or "unknown")
    oi_12h = ms.get("oi_change_12h_pct")

    sm_1h = snapshot.smart_money_net_1h_usd
    sm_24h = snapshot.smart_money_net_24h_usd
    l_pnl = (
        (snapshot.price / snapshot.whale_long_avg_price - 1.0) * 100.0
        if (snapshot.whale_long_avg_price and snapshot.whale_long_avg_price > 0)
        else None
    )
    l_win_rate = (
        (snapshot.whale_long_profit_count / snapshot.whale_long_count * 100.0)
        if (snapshot.whale_long_count and snapshot.whale_long_profit_count is not None)
        else None
    )
    l_oi_share = snapshot.whale_long_oi_share_pct or 0.0
    ref_px = snapshot.ref_minute_price or snapshot.price
    l_notional = (snapshot.whale_long_qty * ref_px) if (snapshot.whale_long_qty and ref_px > 0) else 0.0
    s_notional = (snapshot.whale_short_qty * ref_px) if (snapshot.whale_short_qty and ref_px > 0) else 0.0
    retail_ls = snapshot.long_short_ratio
    top_ls = snapshot.top_trader_long_short_ratio
    fr_pct = (snapshot.funding_rate * 100.0) if snapshot.funding_rate is not None else 0.0
    risk_score = int(risk.get("score") or 0)
    risk_tier = str(risk.get("tier") or "P2").upper()
    onchain_cex_in = (
        float(onchain.get("realized_1h_usd", onchain.get("cex_inflow_usd") or 0.0))
        if isinstance(onchain, dict)
        else 0.0
    )
    w24 = onchain.get("window_24h") if isinstance(onchain, dict) and isinstance(onchain.get("window_24h"), dict) else {}
    onchain_24h_realized = float(
        w24.get("realized_usd") or (onchain.get("realized_24h_live_usd") if isinstance(onchain, dict) else 0.0) or 0.0
    )
    onchain_24h_redist = float(
        w24.get("redistributed_usd")
        or (onchain.get("redistributed_24h_live_usd") if isinstance(onchain, dict) else 0.0)
        or 0.0
    )
    cx_prem = (
        float(cx.get("effective_premium_pct") or 0.0)
        if isinstance(cx, dict) and cx.get("status") not in (None, "unavailable")
        else 0.0
    )
    cx_lead = str(cx.get("lead_venue") or "外所现货") if isinstance(cx, dict) else "外所现货"
    cap_quant = _quantified_capital_note(snapshot)

    def _enrich_action(base: str) -> str:
        notes: list[str] = []
        if cap_quant:
            notes.append(cap_quant)
        if cx_prem >= 4.0:
            notes.append(f"外所现货({cx_lead})已较币安合约折价{cx_prem:.1f}%，警惕外部先行抛售")
        if onchain_24h_realized >= 50_000.0:
            notes.append(f"链上24h已变现进所/卖池约{onchain_24h_realized / 10_000.0:.1f}万U")
        elif onchain_24h_redist >= 80_000.0:
            notes.append(f"链上24h约{onchain_24h_redist / 10_000.0:.1f}万U筹码换地址(尚未进所)")
        if not notes:
            return base
        return base.rstrip("。") + "｜" + "；".join(notes) + "。"

    next_px, next_lbl = _next_milestone(
        snapshot.price,
        low_90d,
        high_90d,
        high_30d=snapshot.high_30d,
        high_7d=ms.get("high_7d") if isinstance(ms, dict) else None,
    )
    def_px, def_lbl = _defense_level(snapshot, low_90d)
    def_str = f"${def_px:.6g}" if def_px else "前低支撑"
    next_str = f"${next_px:.6g}" if next_px else "高位拓展区"

    # 1. Critical Distribution / Active Dump (P0, severe external spot dump, or heavy on-chain + SM bleed)
    if (
        risk_tier == "P0"
        or cx_prem >= 8.0
        or (
            onchain_cex_in >= adaptive.onchain_1h_early_usd
            and sm_1h is not None
            and sm_1h <= -(adaptive.sm_outflow_1h_usd * 0.5)
        )
    ):
        base_action = (
            f"外部现货({cx_lead})已较币安合约大幅折价 {cx_prem:.1f}%，疑似外所先行集中砸盘而币安合约高位承压。"
            if cx_prem >= 8.0
            else "多维高危信号共振，大资金正加速减仓或向交易所转移筹码，盘面承压明显。"
        )
        return CycleStageAssessment(
            stage_code="active_distribution_dump",
            stage_label_zh="高危派发 / 疑似砸盘撤退期",
            capital_action_zh=_enrich_action(base_action) if cx_prem < 8.0 else base_action,
            next_playbook_zh="大概率延续加速回撤或币安合约向外部现货价回归补跌；优先风控减仓/离场，切忌被负费率诱多接飞刀。",
            low_90d=low_90d,
            high_90d=high_90d,
            mult_90d=mult_90d,
            drawdown_from_90d_high_pct=dd_90d,
            defense_price=def_px,
            defense_label_zh=def_lbl,
            next_milestone_price=next_px,
            next_milestone_label_zh=next_lbl,
        )

    # 2. Post-Peak Reset / Bearish Bleed (deep drawdown from 90d high + bearish structure + trapped longs)
    if (
        dd_90d is not None
        and dd_90d <= -45.0
        and regime_4h == "bearish"
        and (l_pnl is None or l_pnl <= -12.0)
        and (sm_24h is None or sm_24h <= 0)
    ):
        return CycleStageAssessment(
            stage_code="post_peak_bleed",
            stage_label_zh="退潮阴跌 / 派发后重置期",
            capital_action_zh=_enrich_action("前期筹码已大幅回撤，聪明钱多头普遍深套且近期无明显回流，空头占优。"),
            next_playbook_zh="大概率继续阴跌磨底或仅出现弱反弹诱多；右侧放量重新站上均线且资金翻正前宜观望。",
            low_90d=low_90d,
            high_90d=high_90d,
            mult_90d=mult_90d,
            drawdown_from_90d_high_pct=dd_90d,
            defense_price=def_px,
            defense_label_zh=def_lbl,
            next_milestone_price=next_px,
            next_milestone_label_zh=next_lbl,
        )

    # 3. High-Zone Overheated / Positive-Funding Crowding Watch (P1, >=3x overheated, or extreme +funding crowding)
    if (
        risk_tier == "P1"
        or (
            fr_pct >= 0.08
            and (
                (retail_ls is not None and retail_ls >= 1.8)
                or (sm_24h is not None and sm_24h <= 0)
            )
        )
        or (
            mult_90d is not None
            and mult_90d >= 3.0
            and (fr_pct >= 0.06 or (retail_ls is not None and retail_ls >= 2.2))
            and (sm_24h is not None and sm_24h < 0)
        )
    ):
        return CycleStageAssessment(
            stage_code="elevated_distribution_watch",
            stage_label_zh="过热警戒 / 多头拥挤易洗盘期",
            capital_action_zh=_enrich_action("正资费或散户多头偏拥挤且大资金未继续净流入，警惕高位或缩量洗多砸盘。"),
            next_playbook_zh=f"大概率出现插针洗多或冲高回落；守住 {def_str} 可观望/轻仓看 {next_str}，跌穿或见持续净流出应果断减仓。",
            low_90d=low_90d,
            high_90d=high_90d,
            mult_90d=mult_90d,
            drawdown_from_90d_high_pct=dd_90d,
            defense_price=def_px,
            defense_label_zh=def_lbl,
            next_milestone_price=next_px,
            next_milestone_label_zh=next_lbl,
        )

    # 4. Mid-Cycle Controlled Markup (elevated multiple, high whale win-rate/OI lock, still inflowing, retail not FOMO)
    if (
        mult_90d is not None
        and mult_90d >= 2.5
        and (l_win_rate is not None and l_win_rate >= 70.0)
        and (sm_24h is None or sm_24h >= 0)
        and (retail_ls is None or retail_ls < 2.2)
    ):
        lock_note = f"（控盘度 {oi_vol:.2f}x、多头占OI {l_oi_share:.0f}%）" if oi_vol is not None else ""
        return CycleStageAssessment(
            stage_code="mid_cycle_markup",
            stage_label_zh="中段控盘推升 / 二波冲击前高期",
            capital_action_zh=_enrich_action(f"大资金多头高比例浮盈且继续净流入{lock_note}，散户尚未疯狂接盘，筹码锁定度高、暂未见大规模出货。"),
            next_playbook_zh=f"大概率边插针洗杠杆边推向 {next_str}（{next_lbl}），直到放天量吸引散户追高才易派发；防守盯紧 {def_str}。",
            low_90d=low_90d,
            high_90d=high_90d,
            mult_90d=mult_90d,
            drawdown_from_90d_high_pct=dd_90d,
            defense_price=def_px,
            defense_label_zh=def_lbl,
            next_milestone_price=next_px,
            next_milestone_label_zh=next_lbl,
        )

    # 5. Early Breakout / Wave 1 Launch (strictly requires real whale long inflow, non-trapped longs, and non-overheated funding)
    longs_not_deeply_trapped = l_pnl is None or l_pnl > -8.0
    longs_not_dwarfed = l_notional <= 0 or s_notional <= 0 or l_notional >= s_notional * 0.60
    real_inflow = (
        (sm_24h is not None and sm_24h >= adaptive.sm_inflow_24h_usd)
        or (oi_7d is not None and oi_7d >= 25.0 and sm_24h is not None and sm_24h >= adaptive.sm_inflow_24h_usd * 0.5)
        or (
            fr_pct <= -0.03
            and cx_prem < 4.0
            and sm_1h is not None
            and sm_1h >= adaptive.sm_inflow_1h_usd
            and sm_24h is not None
            and sm_24h >= adaptive.sm_inflow_24h_usd * 0.8
        )
    )
    if (
        regime_4h == "bullish"
        and (mult_90d is None or mult_90d <= 3.0)
        and fr_pct < 0.06
        and longs_not_deeply_trapped
        and longs_not_dwarfed
        and real_inflow
    ):
        squeeze_hint = "叠加深度负费率逼空燃料，" if (fr_pct <= -0.03 and cx_prem < 4.0) else ""
        return CycleStageAssessment(
            stage_code="early_breakout_wave1",
            stage_label_zh="早期点火 / 主升第一浪启动期",
            capital_action_zh=_enrich_action(f"币安合约大资金持续净流入做多且多头均价接近现价，{squeeze_hint}散户尚未过热追高。"),
            next_playbook_zh=f"短线易在冲向 {next_str} 前后出现插针洗盘，守住 {def_str} 且净流入不转负可顺势观察主升。",
            low_90d=low_90d,
            high_90d=high_90d,
            mult_90d=mult_90d,
            drawdown_from_90d_high_pct=dd_90d,
            defense_price=def_px,
            defense_label_zh=def_lbl,
            next_milestone_price=next_px,
            next_milestone_label_zh=next_lbl,
        )

    # 5B. Negative-Funding Watch (fuel exists, but whale long buildup NOT yet confirmed)
    if (
        regime_4h == "bullish"
        and fr_pct <= -0.03
        and cx_prem < 4.0
        and (mult_90d is None or mult_90d <= 3.0)
    ):
        s_avg_hint = (
            f"放量站稳空头成本线 ${snapshot.whale_short_avg_price:.6g}"
            if (snapshot.whale_short_avg_price and snapshot.whale_short_avg_price > 0)
            else f"放量突破 {next_str}"
        )
        return CycleStageAssessment(
            stage_code="negative_funding_watch",
            stage_label_zh="底部负费率试盘 / 观察期",
            capital_action_zh=_enrich_action("负费率具备潜在逼空燃料，但大资金多单净流入体量偏小或前期多单仍被套，尚未确认主升点火。"),
            next_playbook_zh=f"未必立刻拉升，易先横盘磨底或向下插针；建议等{s_avg_hint}且24h净流入放大再确认右侧，防守看 {def_str}。",
            low_90d=low_90d,
            high_90d=high_90d,
            mult_90d=mult_90d,
            drawdown_from_90d_high_pct=dd_90d,
            defense_price=def_px,
            defense_label_zh=def_lbl,
            next_milestone_price=next_px,
            next_milestone_label_zh=next_lbl,
        )

    # 6. Bottom Stealth Accumulation / Coiling (low multiple + high OI/Vol coil or quiet OI build)
    if (
        (mult_90d is None or mult_90d < 2.2)
        and (
            (oi_vol is not None and oi_vol >= 1.5)
            or (oi_12h is not None and float(oi_12h) >= 10.0)
            or (oi_7d is not None and oi_7d >= 15.0)
        )
        and (retail_ls is None or top_ls is None or top_ls >= retail_ls * 0.85)
    ):
        return CycleStageAssessment(
            stage_code="stealth_accumulation_coil",
            stage_label_zh="底部缩量蓄力 / 变盘酝酿期",
            capital_action_zh=_enrich_action("价格仍在相对低位缩量横盘，但合约持仓占比较高或悄悄抬升，筹码正在沉淀酝酿方向。"),
            next_playbook_zh=f"大概率在放量瞬间选择大波段方向；向上突破并站稳可看 {next_str}，若向下跌穿 {def_str} 则先避险。",
            low_90d=low_90d,
            high_90d=high_90d,
            mult_90d=mult_90d,
            drawdown_from_90d_high_pct=dd_90d,
            defense_price=def_px,
            defense_label_zh=def_lbl,
            next_milestone_price=next_px,
            next_milestone_label_zh=next_lbl,
        )

    # 7. Default: Bottom Consolidation / Sideways Wait
    heavy_retail = retail_ls is not None and retail_ls >= 2.0 and (sm_24h is not None and sm_24h < 0)
    if heavy_retail:
        action = "价格处于低位整理，但散户抄底偏拥挤且聪明钱仍在净流出，大资金尚未主动拉盘。"
        playbook = f"大概率继续磨底或反复洗盘去杠杆，建议等放量站稳均线且聪明钱转净流入的右侧信号再看 {next_str}。"
    else:
        action = "当前处于区间震荡换手阶段，多空力量相对均衡，暂未出现明确单边吸筹或派发共振。"
        playbook = f"大概率延续箱体震荡；向上放量突破看 {next_str}，向下有效跌穿 {def_str} 则转弱防范回撤。"

    return CycleStageAssessment(
        stage_code="range_consolidation",
        stage_label_zh="区间震荡 / 方向等待期",
        capital_action_zh=_enrich_action(action),
        next_playbook_zh=playbook,
        low_90d=low_90d,
        high_90d=high_90d,
        mult_90d=mult_90d,
        drawdown_from_90d_high_pct=dd_90d,
        defense_price=def_px,
        defense_label_zh=def_lbl,
        next_milestone_price=next_px,
        next_milestone_label_zh=next_lbl,
    )


class CycleStageSignalProvider(SignalProvider):
    """Attaches universal ``cycle_stage`` assessment to every Layer 1 snapshot."""

    def __init__(self, client: CycleDataClient | None = None) -> None:
        self.client = client or LiveCycleDataClient()

    @property
    def name(self) -> str:
        return "cycle_stage"

    def collect(
        self,
        coin: CoinConfig,
        snapshot: MarketSnapshot,
        history: Sequence[MarketSnapshot],
    ) -> dict[str, Any]:
        ctx = self.client.fetch_cycle_context(coin.binance_symbol)
        assessment = classify_cycle_stage(
            snapshot,
            ctx,
            microstructure=snapshot.extra_signals.get("microstructure"),
            coin=coin,
        )
        return assessment.to_dict()


class CycleMilestoneRule(AnomalyRule):
    """Universal milestone detector firing when ANY coin hits 90d high or 3x/5x/8x/10x target zones."""

    def __init__(
        self,
        *,
        cooldown_seconds: float = 24 * 3600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._last_fired: dict[tuple[str, str], float] = {}

    @property
    def name(self) -> str:
        return "cycle_milestone"

    def _can_fire(self, symbol: str, key: str) -> bool:
        now = self._clock()
        last = self._last_fired.get((symbol, key))
        if last is not None and (now - last) < self.cooldown_seconds:
            return False
        self._last_fired[(symbol, key)] = now
        return True

    def evaluate(
        self,
        snapshot: MarketSnapshot,
        history: Sequence[MarketSnapshot],
        thresholds: Layer1Thresholds,
        coin: CoinConfig,
    ) -> AnomalyHit | None:
        if not history:
            return None
        cs = snapshot.extra_signals.get("cycle_stage")
        if not isinstance(cs, dict):
            return None

        prev = history[-1]
        low_90d = cs.get("low_90d")
        high_90d = cs.get("high_90d")
        if not low_90d or float(low_90d) <= 0:
            return None
        low_f = float(low_90d)
        prev_mult = prev.price / low_f
        curr_mult = snapshot.price / low_f

        # 1) Freshly crossing 3x / 5x / 8x / 10x cycle multiple milestones off 90d low
        for target_mult, label_zh in reversed(_CYCLE_MULTIPLES):
            if prev_mult < target_mult <= curr_mult:
                if self._can_fire(coin.symbol, f"mult_{target_mult}x"):
                    return AnomalyHit(
                        rule_name="milestone_cycle_multiple",
                        metric="mult_90d",
                        current_value=round(curr_mult, 2),
                        baseline_value=target_mult,
                        threshold=target_mult,
                        severity="high",
                        description=(
                            f"Reached {label_zh} ({curr_mult:.2f}x above 90d low ${low_f:.6g})"
                        ),
                        metadata={
                            "milestone_mult": target_mult,
                            "milestone_label_zh": label_zh,
                            "low_90d": low_f,
                            "curr_mult": round(curr_mult, 2),
                        },
                    )
                break

        # 2) Testing or breaking 90d high (conservative target / double-top test) after >=2x run-up
        if high_90d and float(high_90d) > 0 and curr_mult >= 2.0:
            high_f = float(high_90d)
            zone_trigger = high_f * 0.96
            if prev.price < zone_trigger <= snapshot.price:
                if self._can_fire(coin.symbol, "90d_high_zone"):
                    return AnomalyHit(
                        rule_name="milestone_90d_high",
                        metric="price_vs_90d_high",
                        current_value=snapshot.price,
                        baseline_value=high_f,
                        threshold=zone_trigger,
                        severity="high",
                        description=(
                            f"Entered 90d high target zone (${snapshot.price:.6g} vs 90d high ${high_f:.6g})"
                        ),
                        metadata={
                            "high_90d": high_f,
                            "curr_mult": round(curr_mult, 2),
                        },
                    )

        return None
