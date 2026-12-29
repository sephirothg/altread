"""Pure-Python continuous clamped adaptive threshold scaler for Layer 1 (0 LLM cost).

Replaces rigid one-size-fits-all USD and percentage thresholds with smooth,
continuous functions of real-time market anchors:
- ``fdv_usd``: live price * total_supply (auto-scales if a micro-cap pumps 10x-50x)
- ``oi_usd``: live Binance perpetual open interest in USD
- ``atr_4h_pct``: median 14-bar 4H True Range % clamped to [2.5%, 12.0%]

Every dynamic threshold enforces BOTH a lower floor (preventing micro-cap dust
noise, e.g. fixed $50k on-chain floor) AND a hard upper cap (preventing vertical
10x pumps from inflating exit thresholds and blinding top detection).
No static market-cap tier labels are ever stored or required.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from statistics import median
from typing import Any

from config.watchlist import CoinConfig
from utils.models import MarketSnapshot

DEFAULT_ATR_4H_PCT: float = 5.0
ATR_4H_FLOOR_PCT: float = 2.5
ATR_4H_CAP_PCT: float = 12.0


def clamp(value: float, low: float, high: float) -> float:
    """Clamp ``value`` strictly into ``[low, high]``."""
    return max(low, min(high, value))


def compute_bar15m_move_threshold(atr_raw_pct: float | None) -> tuple[float | None, float]:
    """Single source of truth for clamped 4H ATR% and 15m shakeout/breakdown move threshold."""
    if atr_raw_pct is not None and atr_raw_pct > 0:
        atr_clamped = round(clamp(atr_raw_pct, ATR_4H_FLOOR_PCT, ATR_4H_CAP_PCT), 2)
        return atr_clamped, round(clamp(atr_clamped * 0.60, 2.2, 5.5), 2)
    return None, 3.0


def compute_median_atr_pct(klines: Sequence[Sequence[Any]], *, period: int = 14) -> float | None:
    """Compute median True Range % across the last ``period`` closed bars.

    Using the median instead of a simple mean keeps the volatility anchor
    resistant to single parabolic breakout candles or flash wicks.
    Expects Binance kline rows ``[open_time, open, high, low, close, ...]``.
    """
    valid: list[tuple[float, float, float]] = []
    for k in klines:
        if not isinstance(k, (list, tuple)) or len(k) < 5:
            continue
        try:
            h = float(k[2])
            l = float(k[3])
            c = float(k[4])
        except (TypeError, ValueError):
            continue
        if h > 0 and l > 0 and c > 0 and h >= l:
            valid.append((h, l, c))

    # Exclude the live unfinished tail bar when enough closed bars exist
    closed = valid[:-1] if len(valid) >= 3 else valid
    if len(closed) < 2:
        return None

    tr_pcts: list[float] = []
    start = max(1, len(closed) - period)
    for idx in range(start, len(closed)):
        h, l, _ = closed[idx]
        prev_c = closed[idx - 1][2]
        if prev_c <= 0:
            continue
        tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
        tr_pcts.append((tr / prev_c) * 100.0)

    if not tr_pcts:
        return None
    return round(float(median(tr_pcts)), 2)


def extract_live_fdv_usd(snapshot: MarketSnapshot, coin: CoinConfig | None = None) -> float:
    """Resolve live FDV (USD) from coin metadata ``total_supply`` or onchain payload."""
    if snapshot.price > 0 and coin is not None:
        oc_meta = coin.custom_metadata.get("onchain")
        if isinstance(oc_meta, dict):
            try:
                supply = float(oc_meta.get("total_supply") or 0.0)
            except (TypeError, ValueError):
                supply = 0.0
            if supply > 0:
                return snapshot.price * supply

    oc = snapshot.extra_signals.get("onchain_flow")
    if isinstance(oc, dict):
        try:
            fdv = float(oc.get("fdv_usd") or 0.0)
        except (TypeError, ValueError):
            fdv = 0.0
        if fdv > 0:
            return fdv
        try:
            supply = float(oc.get("total_supply") or 0.0)
        except (TypeError, ValueError):
            supply = 0.0
        if supply > 0 and snapshot.price > 0:
            return snapshot.price * supply

    return 0.0


def extract_live_oi_usd(snapshot: MarketSnapshot) -> float:
    """Resolve live Binance perpetual Open Interest in USD."""
    if snapshot.open_interest_value is not None and snapshot.open_interest_value > 0:
        return float(snapshot.open_interest_value)
    if snapshot.open_interest > 0 and snapshot.price > 0:
        return float(snapshot.open_interest * snapshot.price)
    ms = snapshot.extra_signals.get("microstructure")
    if isinstance(ms, dict):
        try:
            v = float(ms.get("oi_usd_12h_now") or 0.0)
        except (TypeError, ValueError):
            v = 0.0
        if v > 0:
            return v
    return 0.0


def extract_atr_4h_pct(snapshot: MarketSnapshot) -> float | None:
    """Extract raw median 4H ATR% from the microstructure provider payload if present."""
    ms = snapshot.extra_signals.get("microstructure")
    if not isinstance(ms, dict):
        return None
    raw = ms.get("atr_4h_pct")
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


@dataclass(frozen=True, slots=True)
class AdaptiveThresholds:
    """Continuous, clamped per-snapshot thresholds that auto-adapt to scale & volatility."""

    # Live anchors
    fdv_usd: float
    oi_usd: float
    atr_4h_raw_pct: float | None
    atr_4h_pct: float  # clamped median 4H ATR% in [2.5, 12.0]

    # 1. On-chain realized cash-out thresholds (fixed $50k floor + hard upper cap)
    onchain_1h_early_usd: float
    onchain_1h_severe_usd: float
    onchain_24h_usd: float

    # 2. Derivatives & capital-flow thresholds (OI/FDV anchored + floor/cap)
    liq_1pt_usd: float
    liq_2pt_usd: float
    sm_outflow_1h_usd: float
    sm_inflow_1h_usd: float
    sm_inflow_24h_usd: float
    min_short_notional_usd: float
    min_stealth_oi_usd: float

    # 3. Volatility-scaled move thresholds (clamped median 4H ATR%)
    bar4h_awake_pct: float
    bar15m_move_pct: float
    risk_1m_drop_pct: float
    price_1m_alert_pct: float
    oi_1m_alert_pct: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_adaptive_thresholds(
    snapshot: MarketSnapshot,
    coin: CoinConfig | None = None,
    *,
    onchain_usd_floor: float = 50_000.0,
) -> AdaptiveThresholds:
    """Compute continuous clamped thresholds for one coin snapshot.

    When an anchor (FDV, OI, or ATR) is unavailable, each parameter falls back
    to its calibrated baseline so partial snapshots and unit tests stay predictable.
    """
    fdv_usd = extract_live_fdv_usd(snapshot, coin)
    oi_usd = extract_live_oi_usd(snapshot)
    atr_raw = extract_atr_4h_pct(snapshot)
    atr_clamped = (
        round(clamp(atr_raw, ATR_4H_FLOOR_PCT, ATR_4H_CAP_PCT), 2)
        if atr_raw is not None
        else DEFAULT_ATR_4H_PCT
    )

    # 1. On-chain realized outflow:
    #    - Never drop below onchain_usd_floor ($50k project invariant)
    #    - Hard cap at $150k (1h severe & 24h ant-moving) so a 20x microcap->midcap run NEVER blinds top exits
    floor_1h = max(50_000.0, float(onchain_usd_floor))
    if fdv_usd > 0:
        oc_1h_severe = clamp(fdv_usd * 0.0020, max(75_000.0, floor_1h * 1.5), max(150_000.0, floor_1h * 3.0))
        oc_24h = clamp(fdv_usd * 0.0030, max(100_000.0, floor_1h * 2.0), max(150_000.0, floor_1h * 3.0))
    else:
        oc_1h_severe = max(150_000.0, floor_1h * 3.0)
        oc_24h = max(150_000.0, floor_1h * 3.0)

    # 2. Derivatives thresholds anchored to live OI_USD (and FDV for stealth OI floor)
    if oi_usd > 0:
        liq_1pt = clamp(oi_usd * 0.008, 30_000.0, 120_000.0)
        liq_2pt = clamp(oi_usd * 0.025, 100_000.0, 350_000.0)
        sm_out_1h = clamp(oi_usd * 0.015, 40_000.0, 200_000.0)
        sm_in_1h = clamp(oi_usd * 0.005, 30_000.0, 100_000.0)
        sm_in_24h = clamp(oi_usd * 0.010, 60_000.0, 200_000.0)
        min_short_not = clamp(oi_usd * 0.030, 50_000.0, 250_000.0)
    else:
        liq_1pt = 50_000.0
        liq_2pt = 200_000.0
        sm_out_1h = 100_000.0
        sm_in_1h = 50_000.0
        sm_in_24h = 100_000.0
        min_short_not = 150_000.0

    if fdv_usd > 0:
        min_stealth_oi = clamp(fdv_usd * 0.040, 500_000.0, 1_500_000.0)
    else:
        min_stealth_oi = 1_500_000.0

    # 3. Volatility-scaled move thresholds from clamped median 4H ATR%
    #    At default 5.0% ATR: bar4h_awake=4.5%, bar15m_move=3.0%, risk_1m_drop=2.0%, price_1m_alert=3.0%
    bar4h_awake = round(clamp(atr_clamped * 0.90, 3.5, 9.0), 2)
    bar15m_move = round(clamp(atr_clamped * 0.60, 2.2, 5.5), 2)
    risk_1m_drop = round(clamp(atr_clamped * 0.40, 1.5, 4.0), 2)
    price_1m_alert = round(clamp(atr_clamped * 0.60, 2.2, 6.0), 2)
    if oi_usd > 0:
        oi_1m_alert = round(clamp(5.0 * ((8_000_000.0 / oi_usd) ** 0.25), 3.2, 8.0), 2)
    else:
        oi_1m_alert = 5.0

    return AdaptiveThresholds(
        fdv_usd=round(fdv_usd, 2),
        oi_usd=round(oi_usd, 2),
        atr_4h_raw_pct=atr_raw,
        atr_4h_pct=atr_clamped,
        onchain_1h_early_usd=round(floor_1h, 2),
        onchain_1h_severe_usd=round(oc_1h_severe, 2),
        onchain_24h_usd=round(oc_24h, 2),
        liq_1pt_usd=round(liq_1pt, 2),
        liq_2pt_usd=round(liq_2pt, 2),
        sm_outflow_1h_usd=round(sm_out_1h, 2),
        sm_inflow_1h_usd=round(sm_in_1h, 2),
        sm_inflow_24h_usd=round(sm_in_24h, 2),
        min_short_notional_usd=round(min_short_not, 2),
        min_stealth_oi_usd=round(min_stealth_oi, 2),
        bar4h_awake_pct=bar4h_awake,
        bar15m_move_pct=bar15m_move,
        risk_1m_drop_pct=risk_1m_drop,
        price_1m_alert_pct=price_1m_alert,
        oi_1m_alert_pct=oi_1m_alert,
    )
