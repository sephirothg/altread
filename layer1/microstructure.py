"""Pure-Python microstructure signal plugins for Layer 1 (zero LLM cost).

Implements three empirically calibrated quantitative modules:
- Priority #2: Regime-gated 15m Shakeout V-Recovery vs. Solid Breakdown rule
- Priority #1: 12h Stealth OI Compression (volatility squeeze pre-breakout) radar
- Priority #3: OI/24h-Volume Concentration Ratio & Extreme Funding inflection rules
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from config.settings import Layer1Thresholds
from config.watchlist import CoinConfig
from layer1.adaptive import (
    compute_adaptive_thresholds,
    compute_bar15m_move_threshold,
    compute_median_atr_pct,
)
from layer1.extensions import AnomalyRule, SignalProvider
from utils.models import AnomalyHit, MarketSnapshot

logger = logging.getLogger(__name__)


def compute_ema_series(values: Sequence[float], period: int) -> list[float | None]:
    """Compute rolling exponential moving average series aligned to ``values``."""
    if not values or period <= 0 or len(values) < period:
        return [None] * len(values)
    k = 2.0 / (period + 1.0)
    out: list[float | None] = [None] * (period - 1)
    ema = sum(values[:period]) / period
    out.append(ema)
    for v in values[period:]:
        ema = v * k + ema * (1.0 - k)
        out.append(ema)
    return out


def compute_ema(values: Sequence[float], period: int) -> float | None:
    """Compute exponential moving average for a sequence of closes."""
    series = compute_ema_series(values, period)
    return series[-1] if series else None


@dataclass(slots=True)
class Bar15mMetrics:
    """Closed 15m candlestick metrics used for shakeout vs breakdown classification."""

    open_time_ms: int
    open_price: float
    high_price: float
    low_price: float
    close_price: float
    quote_volume: float
    drop_from_open_pct: float  # negative when low < open
    body_pct: float
    lower_wick_pct: float
    recovery_ratio: float  # (close - low) / (open - low) when open > low


@dataclass(slots=True)
class Regime4hMetrics:
    """4H trend regime, EMA ribbon coil, and 7-day breakout context."""

    regime: str  # "bullish" | "neutral" | "bearish"
    close_price: float
    ema20: float | None
    ema50: float | None
    ema_ribbon_gap_pct: float | None = None
    washout_low_72h: float | None = None
    prior_24h_high: float | None = None
    low_24h: float | None = None
    prior_24h_low_close: float | None = None
    high_3d: float | None = None
    high_72h: float | None = None
    high_7d: float | None = None
    low_7d: float | None = None
    low_7d_close: float | None = None
    bar4h_open: float | None = None
    bar4h_high: float | None = None
    bar4h_low: float | None = None
    bar4h_close: float | None = None
    bar4h_quote_vol: float | None = None
    avg_4h_vol_24h: float | None = None
    avg_4h_vol_7d: float | None = None
    bar4h_change_pct: float | None = None
    bar4h_vol_mult: float | None = None
    bar4h_vol_mult_7d: float | None = None
    vol_24h_vs_7d_ratio: float | None = None
    broke_3d_high: bool = False
    broke_7d_high: bool = False
    bar4h_ts_ms: int | None = None
    atr_4h_pct: float | None = None
    closed_below_ema20_streak: int = 0
    closed_below_ema50_streak: int = 0
    two_4h_below_ema20: bool = False
    two_4h_below_ema50: bool = False


@dataclass(slots=True)
class Stealth12hMetrics:
    """12h/48h price compression, native-coin OI expansion/unwind, GLS/TLS shift, and 24h taker sell."""

    px_change_12h_pct: float
    range_12h_pct: float
    oi_change_12h_pct: float
    oi_usd_now: float
    oi_change_4h_pct: float | None = None
    oi_change_24h_pct: float | None = None
    oi_change_48h_pct: float | None = None
    oi_change_24h_native_pct: float | None = None
    oi_change_48h_native_pct: float | None = None
    oi_change_72h_native_pct: float | None = None
    oi_native_now: float | None = None
    oi_change_unit: str = "native_coin"
    ls_change_4h_pct: float | None = None
    ls_change_12h_pct: float | None = None
    ls_change_24h_pct: float | None = None
    ls_change_48h_pct: float | None = None
    max_ls_surge_12h_pct: float | None = None
    gls_crossed_1_recent_12h: bool = False
    gls_now: float | None = None
    gls_prev_24h: float | None = None
    tls_now: float | None = None
    tls_prev_24h_aligned: float | None = None
    tls_change_12h_aligned_pct: float | None = None
    tls_change_24h_aligned_pct: float | None = None
    tls_change_48h_aligned_pct: float | None = None
    tls_change_24h_pct: float | None = None
    tls_change_48h_pct: float | None = None
    px_change_24h_pct: float | None = None
    taker_sell_24h_usd: float | None = None
    taker_sell_24h_tokens: float | None = None
    taker_net_24h_usd: float | None = None
    taker_sell_share_24h_pct: float | None = None


def lookup_series_value_at_hours_ago(
    rows: Sequence[dict[str, Any]],
    value_key: str,
    hours_back: float,
    *,
    fallback_idx_offset: int | None = None,
    max_staleness_hours: float = 6.0,
    require_timestamp: bool = True,
) -> float | None:
    """Lookup a historical metric value at least ``hours_back`` prior to the latest row.

    Aligns strictly by epoch-ms ``timestamp`` and rejects stale matches older than
    ``hours_back + max_staleness_hours`` (returning ``None`` across data gaps).
    When ``require_timestamp`` is True (default for all v3.1.1 aligned fields), rows
    lacking valid timestamps fail closed and return ``None`` instead of using positional
    index guesses.
    """
    if not rows:
        return None

    def _to_pos_float(raw: Any) -> float | None:
        try:
            v = float(raw)
        except (TypeError, ValueError):
            return None
        return v if v > 0 else None

    def _to_ts_ms(row: Any) -> int | None:
        if not isinstance(row, dict):
            return None
        raw = row.get("timestamp")
        if raw is None:
            return None
        try:
            ts = int(raw)
        except (TypeError, ValueError):
            return None
        return ts if ts > 0 else None

    latest_ts = _to_ts_ms(rows[-1])
    if latest_ts is not None:
        target_ms = latest_ts - int(round(hours_back * 3_600_000))
        min_valid_ms = target_ms - int(round(max_staleness_hours * 3_600_000))
        best_ts = -1
        best_val: float | None = None
        for row in rows[:-1]:
            ts = _to_ts_ms(row)
            if ts is None or ts > target_ms or ts < min_valid_ms:
                continue
            val = _to_pos_float(row.get(value_key)) if isinstance(row, dict) else None
            if val is not None and ts >= best_ts:
                best_ts = ts
                best_val = val
        return best_val

    if require_timestamp or fallback_idx_offset is None:
        return None
    if len(rows) >= fallback_idx_offset:
        ref = rows[-fallback_idx_offset]
        if isinstance(ref, dict):
            return _to_pos_float(ref.get(value_key))
    return None


def compute_24h_taker_sell_from_klines(
    klines: Sequence[Sequence[Any]],
) -> tuple[float | None, float | None, float | None, float | None]:
    """Aggregate 24h futures taker sell USD/tokens, net buy-sell USD, and sell share % from 1h klines.

    Expects Binance kline rows where:
      k[5] = total base volume, k[7] = total quote volume (USD),
      k[9] = taker buy base volume, k[10] = taker buy quote volume (USD).
    Uses the latest 24 completed 1h candles (``klines[-25:-1]`` when >=25 bars are present).
    """
    if not isinstance(klines, Sequence) or len(klines) < 25:
        return None, None, None, None
    window_24h = klines[-25:-1]
    total_base = 0.0
    total_quote = 0.0
    buy_base = 0.0
    buy_quote = 0.0
    valid_bars = 0
    for bar in window_24h:
        if not isinstance(bar, Sequence) or len(bar) < 11:
            continue
        try:
            tb = float(bar[5])
            tq = float(bar[7])
            bb = float(bar[9])
            bq = float(bar[10])
        except (TypeError, ValueError):
            continue
        if tq < 0 or tb < 0:
            continue
        total_base += tb
        total_quote += tq
        buy_base += min(tb, max(0.0, bb))
        buy_quote += min(tq, max(0.0, bq))
        valid_bars += 1

    if valid_bars < 20 or total_quote <= 0:
        return None, None, None, None
    sell_quote = max(0.0, total_quote - buy_quote)
    sell_base = max(0.0, total_base - buy_base)
    net_quote = buy_quote - sell_quote
    sell_share_pct = (sell_quote / total_quote) * 100.0
    return (
        round(sell_quote, 2),
        round(sell_base, 4),
        round(net_quote, 2),
        round(sell_share_pct, 2),
    )


class MicrostructureDataClient(ABC):
    """Abstract client for throttled multi-timeframe Binance futures context."""

    @abstractmethod
    def fetch_4h_regime(self, binance_symbol: str) -> Regime4hMetrics | None:
        """Fetch 4H EMA20/EMA50 trend regime."""

    @abstractmethod
    def fetch_latest_15m_bar(self, binance_symbol: str) -> Bar15mMetrics | None:
        """Fetch the latest closed 15m kline metrics."""

    @abstractmethod
    def fetch_12h_stealth_metrics(self, binance_symbol: str) -> Stealth12hMetrics | None:
        """Fetch 12h price change, price range, and 12h OI expansion."""


class LiveMicrostructureClient(MicrostructureDataClient):
    """Pure-Python stdlib Binance Futures client with per-symbol TTL caching."""

    def __init__(
        self,
        *,
        base_url: str = "https://fapi.binance.com",
        timeout_seconds: float = 5.0,
        regime_ttl_seconds: float = 300.0,
        bar15m_ttl_seconds: float = 180.0,
        stealth_ttl_seconds: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = min(float(timeout_seconds), 5.0)
        self._regime_ttl = regime_ttl_seconds
        self._bar15m_ttl = bar15m_ttl_seconds
        self._stealth_ttl = stealth_ttl_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="ms-http")
        self._regime_cache: dict[str, tuple[float, Regime4hMetrics | None]] = {}
        self._bar15m_cache: dict[str, tuple[float, Bar15mMetrics | None]] = {}
        self._stealth_cache: dict[str, tuple[float, Stealth12hMetrics | None]] = {}

    @staticmethod
    def _jittered_ttl(base_ttl: float, key: str) -> float:
        if base_ttl <= 30.0:
            return base_ttl
        pct = ((zlib.crc32(key.encode("utf-8")) % 21) - 10) * 0.01
        return base_ttl * (1.0 + pct)

    def _get_json(self, path: str, params: dict[str, Any]) -> Any:
        url = f"{self._base_url}{path}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"User-Agent": "altcoin-monitor-ms/0.1"})
        with urllib.request.urlopen(req, timeout=self._timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def fetch_4h_regime(self, binance_symbol: str) -> Regime4hMetrics | None:
        now = self._clock()
        eff_ttl = self._jittered_ttl(self._regime_ttl, f"4h:{binance_symbol}")
        with self._lock:
            cached = self._regime_cache.get(binance_symbol)
            if cached is not None and (now - cached[0]) < eff_ttl:
                return cached[1]
        try:
            klines = self._get_json(
                "/fapi/v1/klines",
                {"symbol": binance_symbol, "interval": "4h", "limit": 65},
            )
            closes = [float(k[4]) for k in klines if len(k) >= 5 and float(k[4]) > 0]
            if len(closes) < 20:
                with self._lock:
                    self._regime_cache[binance_symbol] = (now, None)
                return None
            last_close = closes[-1]
            ema20_series = compute_ema_series(closes, 20)
            ema50_series = compute_ema_series(closes, 50)
            ema20 = ema20_series[-1]
            ema50 = ema50_series[-1]
            if ema20 is not None and ema50 is not None:
                if last_close > ema20 and last_close > ema50:
                    regime = "bullish"
                elif last_close < ema20 and last_close < ema50:
                    regime = "bearish"
                else:
                    regime = "neutral"
            elif ema20 is not None:
                regime = "bullish" if last_close > ema20 else "bearish"
            else:
                regime = "neutral"

            # Count consecutive *closed* 4H candles below EMA20 and EMA50 (exclude in-progress last bar)
            closed_end = len(closes) - 1 if len(closes) >= 22 else len(closes)
            below_e20_streak = 0
            for idx in range(closed_end - 1, -1, -1):
                e20_v = ema20_series[idx]
                if e20_v is not None and closes[idx] < e20_v:
                    below_e20_streak += 1
                else:
                    break
            below_e50_streak = 0
            for idx in range(closed_end - 1, -1, -1):
                e50_v = ema50_series[idx]
                if e50_v is not None and closes[idx] < e50_v:
                    below_e50_streak += 1
                else:
                    break

            # Extract 72h washout low, 7d range/volume baseline, EMA ribbon gap, and active 4H bar.
            ema_ribbon_gap_pct = (
                round(abs(ema20 - ema50) / ema50 * 100.0, 2)
                if (ema20 is not None and ema50 is not None and ema50 > 0)
                else None
            )
            valid_bars = [k for k in klines if isinstance(k, list) and len(k) >= 8 and float(k[1]) > 0]
            washout_low_72h: float | None = None
            prior_24h_high: float | None = None
            low_24h: float | None = None
            prior_24h_low_close: float | None = None
            high_3d: float | None = None
            high_72h: float | None = None
            high_7d: float | None = None
            low_7d: float | None = None
            low_7d_close: float | None = None
            b_o = b_h = b_l = b_c = b_qv = avg_v = avg_v7d = b_chg = b_vmult = b_vmult7d = v24_vs_7d = None
            broke_3d = False
            broke_7d = False
            b_ts: int | None = None
            if len(valid_bars) >= 8:
                live_bar = valid_bars[-1]
                closed_bar = valid_bars[-2]
                live_prior6 = valid_bars[-7:-1]
                live_avg_v = sum(float(k[7]) for k in live_prior6) / len(live_prior6)
                live_o, live_c, live_qv = float(live_bar[1]), float(live_bar[4]), float(live_bar[7])
                live_chg = (live_c / live_o - 1.0) * 100.0 if live_o > 0 else 0.0
                live_vm = (live_qv / live_avg_v) if live_avg_v > 0 else 0.0

                if live_chg >= 4.5 and live_vm >= 1.8:
                    active = live_bar
                    prior6 = live_prior6
                    prior18 = valid_bars[-19:-1] if len(valid_bars) >= 19 else valid_bars[:-1]
                    prior42 = valid_bars[-43:-1] if len(valid_bars) >= 43 else valid_bars[:-1]
                    last6_incl = valid_bars[-6:]
                else:
                    active = closed_bar
                    prior6 = valid_bars[-8:-2]
                    prior18 = valid_bars[-20:-2] if len(valid_bars) >= 20 else valid_bars[:-2]
                    prior42 = valid_bars[-44:-2] if len(valid_bars) >= 44 else valid_bars[:-2]
                    last6_incl = valid_bars[-7:-1]

                b_ts = int(active[0])
                b_o = float(active[1])
                b_h = float(active[2])
                b_l = float(active[3])
                b_c = float(active[4])
                b_qv = float(active[7])
                avg_v = sum(float(k[7]) for k in prior6) / len(prior6) if prior6 else None
                avg_v7d = sum(float(k[7]) for k in prior42) / len(prior42) if prior42 else None
                b_chg = round((b_c / b_o - 1.0) * 100.0, 2) if b_o > 0 else None
                b_vmult = round(b_qv / avg_v, 2) if (avg_v and avg_v > 0) else None
                b_vmult7d = round(b_qv / avg_v7d, 2) if (avg_v7d and avg_v7d > 0) else None
                avg_24h_bar = sum(float(k[7]) for k in last6_incl) / len(last6_incl) if last6_incl else None
                v24_vs_7d = round(avg_24h_bar / avg_v7d, 2) if (avg_24h_bar and avg_v7d and avg_v7d > 0) else None

                lows18 = [float(k[3]) for k in prior18 if float(k[3]) > 0]
                highs6 = [float(k[2]) for k in prior6 if float(k[2]) > 0]
                lows6 = [float(k[3]) for k in prior6 if float(k[3]) > 0]
                closes6 = [float(k[4]) for k in prior6 if float(k[4]) > 0]
                highs18 = [float(k[2]) for k in prior18 if float(k[2]) > 0]
                highs18_incl = [float(k[2]) for k in valid_bars[-18:] if float(k[2]) > 0]
                highs42 = [float(k[2]) for k in prior42 if float(k[2]) > 0]
                lows42 = [float(k[3]) for k in prior42 if float(k[3]) > 0]
                closes42 = [float(k[4]) for k in prior42 if float(k[4]) > 0]
                washout_low_72h = min(lows18) if lows18 else None
                prior_24h_high = max(highs6) if highs6 else None
                low_24h = min(lows6) if lows6 else None
                prior_24h_low_close = min(closes6) if closes6 else None
                high_3d = max(highs18) if highs18 else None
                high_72h = max(highs18_incl) if highs18_incl else high_3d
                high_7d = max(highs42) if highs42 else None
                low_7d = min(lows42) if lows42 else None
                low_7d_close = min(closes42) if closes42 else None
                broke_3d = bool(high_3d and b_c > high_3d)
                broke_7d = bool(high_7d and b_c > high_7d)

            atr_4h_pct = compute_median_atr_pct(klines, period=14)
            result = Regime4hMetrics(
                regime=regime,
                close_price=last_close,
                ema20=round(ema20, 8) if ema20 is not None else None,
                ema50=round(ema50, 8) if ema50 is not None else None,
                ema_ribbon_gap_pct=ema_ribbon_gap_pct,
                washout_low_72h=washout_low_72h,
                prior_24h_high=prior_24h_high,
                low_24h=low_24h,
                prior_24h_low_close=prior_24h_low_close,
                high_3d=high_3d,
                high_72h=high_72h,
                high_7d=high_7d,
                low_7d=low_7d,
                low_7d_close=low_7d_close,
                bar4h_open=b_o,
                bar4h_high=b_h,
                bar4h_low=b_l,
                bar4h_close=b_c,
                bar4h_quote_vol=round(b_qv, 2) if b_qv is not None else None,
                avg_4h_vol_24h=round(avg_v, 2) if avg_v is not None else None,
                avg_4h_vol_7d=round(avg_v7d, 2) if avg_v7d is not None else None,
                bar4h_change_pct=b_chg,
                bar4h_vol_mult=b_vmult,
                bar4h_vol_mult_7d=b_vmult7d,
                vol_24h_vs_7d_ratio=v24_vs_7d,
                broke_3d_high=broke_3d,
                broke_7d_high=broke_7d,
                bar4h_ts_ms=b_ts,
                atr_4h_pct=atr_4h_pct,
                closed_below_ema20_streak=below_e20_streak,
                closed_below_ema50_streak=below_e50_streak,
                two_4h_below_ema20=below_e20_streak >= 2,
                two_4h_below_ema50=below_e50_streak >= 2,
            )
        except Exception as exc:
            logger.debug("4H regime fetch unavailable for %s: %s", binance_symbol, exc)
            result = cached[1] if cached is not None else None
        with self._lock:
            self._regime_cache[binance_symbol] = (now, result)
        return result

    def fetch_latest_15m_bar(self, binance_symbol: str) -> Bar15mMetrics | None:
        now = self._clock()
        eff_ttl = self._jittered_ttl(self._bar15m_ttl, f"15m:{binance_symbol}")
        with self._lock:
            cached = self._bar15m_cache.get(binance_symbol)
            if cached is not None and (now - cached[0]) < eff_ttl:
                return cached[1]
        try:
            klines = self._get_json(
                "/fapi/v1/klines",
                {"symbol": binance_symbol, "interval": "15m", "limit": 2},
            )
            if not isinstance(klines, list) or len(klines) < 2:
                with self._lock:
                    self._bar15m_cache[binance_symbol] = (now, None)
                return None
            # klines[-2] is the most recently closed 15m bar
            bar = klines[-2]
            ts_ms = int(bar[0])
            o, h, l, c, qv = float(bar[1]), float(bar[2]), float(bar[3]), float(bar[4]), float(bar[7])
            if o <= 0 or l <= 0:
                with self._lock:
                    self._bar15m_cache[binance_symbol] = (now, None)
                return None
            drop_from_open = (l - o) / o * 100.0
            body_pct = (c - o) / o * 100.0
            body_low = min(o, c)
            lower_wick_pct = ((body_low - l) / body_low * 100.0) if body_low > 0 else 0.0
            span = o - l
            recovery_ratio = ((c - l) / span) if span > 0 else 0.0
            result = Bar15mMetrics(
                open_time_ms=ts_ms,
                open_price=o,
                high_price=h,
                low_price=l,
                close_price=c,
                quote_volume=qv,
                drop_from_open_pct=round(drop_from_open, 3),
                body_pct=round(body_pct, 3),
                lower_wick_pct=round(lower_wick_pct, 3),
                recovery_ratio=round(max(0.0, min(2.0, recovery_ratio)), 3),
            )
        except Exception as exc:
            logger.debug("15m bar fetch unavailable for %s: %s", binance_symbol, exc)
            result = cached[1] if cached is not None else None
        with self._lock:
            self._bar15m_cache[binance_symbol] = (now, result)
        return result

    def fetch_12h_stealth_metrics(self, binance_symbol: str) -> Stealth12hMetrics | None:
        now = self._clock()
        eff_ttl = self._jittered_ttl(self._stealth_ttl, f"12h:{binance_symbol}")
        with self._lock:
            cached = self._stealth_cache.get(binance_symbol)
            if cached is not None and (now - cached[0]) < eff_ttl:
                return cached[1]
        try:
            f_kl = self._pool.submit(
                self._get_json,
                "/fapi/v1/klines",
                {"symbol": binance_symbol, "interval": "1h", "limit": 25},
            )
            f_oi = self._pool.submit(
                self._get_json,
                "/futures/data/openInterestHist",
                {"symbol": binance_symbol, "period": "1h", "limit": 75},
            )
            f_ls = self._pool.submit(
                self._get_json,
                "/futures/data/globalLongShortAccountRatio",
                {"symbol": binance_symbol, "period": "1h", "limit": 64},
            )
            f_tls = self._pool.submit(
                self._get_json,
                "/futures/data/topLongShortPositionRatio",
                {"symbol": binance_symbol, "period": "1h", "limit": 50},
            )
            klines = f_kl.result()
            oi_hist = f_oi.result()
            if not isinstance(klines, list) or len(klines) < 13 or not isinstance(oi_hist, list) or len(oi_hist) < 12:
                with self._lock:
                    self._stealth_cache[binance_symbol] = (now, None)
                return None
            # Aggregate 24h futures taker sell metrics from the latest 24 completed 1h bars (0 extra API calls)
            (
                taker_sell_24h_usd,
                taker_sell_24h_tokens,
                taker_net_24h_usd,
                taker_sell_share_24h_pct,
            ) = compute_24h_taker_sell_from_klines(klines)
            # Use closed hourly bars [-13:-1]
            window = klines[-13:-1]
            c_start = float(window[0][1])
            c_end = float(window[-1][4])
            hi = max(float(k[2]) for k in window)
            lo = min(float(k[3]) for k in window)
            if c_start <= 0 or lo <= 0:
                with self._lock:
                    self._stealth_cache[binance_symbol] = (now, None)
                return None
            px_chg = (c_end / c_start - 1.0) * 100.0
            range_pct = (hi - lo) / lo * 100.0
            # Strictly timestamp-aligned 24h price change from closed 1h klines (fail-closed if missing timestamps)
            px_chg_24h: float | None = None
            try:
                closed_klines = klines[:-1]
                if len(closed_klines) >= 24:
                    last_closed_ts = int(closed_klines[-1][0])
                    if last_closed_ts > 0:
                        target_24h_open_ts = last_closed_ts - 23 * 3_600_000
                        min_valid_open_ts = target_24h_open_ts - 3 * 3_600_000
                        ref_open: float | None = None
                        best_k_ts = -1
                        for bar in closed_klines:
                            if not isinstance(bar, Sequence) or len(bar) < 5:
                                continue
                            b_ts = int(bar[0])
                            if min_valid_open_ts <= b_ts <= target_24h_open_ts and b_ts >= best_k_ts:
                                o_val = float(bar[1])
                                if o_val > 0:
                                    best_k_ts = b_ts
                                    ref_open = o_val
                        if ref_open is not None and ref_open > 0:
                            px_chg_24h = round((c_end / ref_open - 1.0) * 100.0, 2)
            except Exception:
                px_chg_24h = None

            # Prefer coin-denominated native OI (sumOpenInterest) to eliminate price-inflation distortion.
            # Fallback to sumOpenInterestValue only if legacy test payloads omit sumOpenInterest.
            def _extract_oi(row: dict[str, Any], key: str) -> float:
                try:
                    return float(row.get(key) or 0.0)
                except (TypeError, ValueError):
                    return 0.0

            has_native = (
                _extract_oi(oi_hist[-1], "sumOpenInterest") > 0
                and _extract_oi(oi_hist[-12], "sumOpenInterest") > 0
            )
            oi_key = "sumOpenInterest" if has_native else "sumOpenInterestValue"
            oi_unit = "native_coin" if has_native else "usd_notional_fallback"

            oi_start = _extract_oi(oi_hist[-12], oi_key)
            oi_end = _extract_oi(oi_hist[-1], oi_key)
            oi_usd_end = _extract_oi(oi_hist[-1], "sumOpenInterestValue") or (
                oi_end * c_end if has_native else oi_end
            )
            oi_native_end = _extract_oi(oi_hist[-1], "sumOpenInterest") if has_native else None
            if oi_start <= 0 or oi_end <= 0:
                with self._lock:
                    self._stealth_cache[binance_symbol] = (now, None)
                return None
            oi_chg = (oi_end / oi_start - 1.0) * 100.0
            oi_chg_4h: float | None = None
            if len(oi_hist) >= 5:
                oi_4h_start = _extract_oi(oi_hist[-5], oi_key)
                if oi_4h_start > 0:
                    oi_chg_4h = round((oi_end / oi_4h_start - 1.0) * 100.0, 2)
            oi_chg_24h: float | None = None
            if len(oi_hist) >= 24:
                oi_24h_start = _extract_oi(oi_hist[-24], oi_key)
                if oi_24h_start > 0:
                    oi_chg_24h = round((oi_end / oi_24h_start - 1.0) * 100.0, 2)
            oi_chg_48h: float | None = None
            if len(oi_hist) >= 48:
                oi_48h_start = _extract_oi(oi_hist[-48], oi_key)
                if oi_48h_start > 0:
                    oi_chg_48h = round((oi_end / oi_48h_start - 1.0) * 100.0, 2)
            # Strictly native-coin & timestamp-aligned 24h / 48h / 72h OI changes (never mixes USD notional!)
            oi_chg_24h_native: float | None = None
            oi_chg_48h_native: float | None = None
            oi_chg_72h_native: float | None = None
            if oi_native_end is not None and oi_native_end > 0:
                try:
                    oi_24h_nat_start = lookup_series_value_at_hours_ago(
                        oi_hist,
                        "sumOpenInterest",
                        24.0,
                        max_staleness_hours=6.0,
                        require_timestamp=True,
                    )
                    if oi_24h_nat_start is not None and oi_24h_nat_start > 0:
                        oi_chg_24h_native = round((oi_native_end / oi_24h_nat_start - 1.0) * 100.0, 2)
                except Exception:
                    oi_chg_24h_native = None
                try:
                    oi_48h_nat_start = lookup_series_value_at_hours_ago(
                        oi_hist,
                        "sumOpenInterest",
                        48.0,
                        max_staleness_hours=6.0,
                        require_timestamp=True,
                    )
                    if oi_48h_nat_start is not None and oi_48h_nat_start > 0:
                        oi_chg_48h_native = round((oi_native_end / oi_48h_nat_start - 1.0) * 100.0, 2)
                except Exception:
                    oi_chg_48h_native = None
                try:
                    oi_72h_nat_start = lookup_series_value_at_hours_ago(
                        oi_hist,
                        "sumOpenInterest",
                        72.0,
                        max_staleness_hours=6.0,
                        require_timestamp=True,
                    )
                    if oi_72h_nat_start is not None and oi_72h_nat_start > 0:
                        oi_chg_72h_native = round((oi_native_end / oi_72h_nat_start - 1.0) * 100.0, 2)
                except Exception:
                    oi_chg_72h_native = None

            # 1h Global L/S shift (4h / 12h / 24h / 48h + trailing 12h stagger peak)
            ls_chg_4h: float | None = None
            ls_chg_12h: float | None = None
            ls_chg_24h: float | None = None
            ls_chg_48h: float | None = None
            max_ls_surge_12h: float | None = None
            gls_crossed_1_12h = False
            gls_now: float | None = None
            gls_prev_24h: float | None = None
            try:
                ls_hist = f_ls.result()
                if isinstance(ls_hist, list) and len(ls_hist) >= 5:
                    ls_vals = [float(r.get("longShortRatio") or 0.0) for r in ls_hist]
                    ls_now_v = ls_vals[-1]
                    if ls_now_v > 0:
                        gls_now = round(ls_now_v, 4)
                        if ls_vals[-5] > 0:
                            ls_chg_4h = round((ls_now_v / ls_vals[-5] - 1.0) * 100.0, 2)
                        if len(ls_vals) >= 12 and ls_vals[-12] > 0:
                            ls_chg_12h = round((ls_now_v / ls_vals[-12] - 1.0) * 100.0, 2)
                        if len(ls_vals) >= 24 and ls_vals[-24] > 0:
                            gls_prev_24h = round(ls_vals[-24], 4)
                            ls_chg_24h = round((ls_now_v / ls_vals[-24] - 1.0) * 100.0, 2)
                        if len(ls_vals) >= 48 and ls_vals[-48] > 0:
                            ls_chg_48h = round((ls_now_v / ls_vals[-48] - 1.0) * 100.0, 2)
                        # Trailing 12h (3x 4H bars) stagger peak for Dim 2 chip handoff
                        stagger_surges: list[float] = []
                        n_ls = len(ls_vals)
                        for back in (0, 4, 8, 12):
                            end_i = n_ls - 1 - back
                            if end_i < 0 or ls_vals[end_i] <= 0:
                                continue
                            cur_g = ls_vals[end_i]
                            for win in (23, 47):
                                ref_i = end_i - win
                                if ref_i >= 0 and ls_vals[ref_i] > 0:
                                    stagger_surges.append((cur_g / ls_vals[ref_i] - 1.0) * 100.0)
                                    if win == 23 and ls_vals[ref_i] < 1.0 <= cur_g:
                                        gls_crossed_1_12h = True
                        if stagger_surges:
                            max_ls_surge_12h = round(max(stagger_surges), 2)
            except Exception:
                pass

            # 1h Top-trader Position L/S shift:
            # 1) Legacy 24h/48h fields preserve exact 984a6cd baseline semantics for default profile.
            # 2) New aligned fields (tls_now / *_aligned) use strict timestamp alignment in isolated
            #    try/except blocks and fail closed to None if timestamps are absent or gapped.
            tls_chg_24h: float | None = None
            tls_chg_48h: float | None = None
            tls_now: float | None = None
            tls_prev_24h_aligned: float | None = None
            tls_chg_12h_aligned: float | None = None
            tls_chg_24h_aligned: float | None = None
            tls_chg_48h_aligned: float | None = None
            tls_hist: Any = None
            try:
                tls_hist = f_tls.result()
            except Exception:
                tls_hist = None
            if isinstance(tls_hist, list) and len(tls_hist) >= 1:
                # Preserve exact 984a6cd tls_change_24h_pct / tls_change_48h_pct
                try:
                    if len(tls_hist) >= 24:
                        tls_now_legacy = float(tls_hist[-1].get("longShortRatio") or 0.0)
                        if tls_now_legacy > 0:
                            tls_24h = float(tls_hist[-24].get("longShortRatio") or 0.0)
                            if tls_24h > 0:
                                tls_chg_24h = round((tls_now_legacy / tls_24h - 1.0) * 100.0, 2)
                            if len(tls_hist) >= 48:
                                tls_48h = float(tls_hist[-48].get("longShortRatio") or 0.0)
                                if tls_48h > 0:
                                    tls_chg_48h = round((tls_now_legacy / tls_48h - 1.0) * 100.0, 2)
                except Exception:
                    pass

                # Strictly timestamp-aligned TLS fields (isolated try/except per horizon)
                tls_now_v = 0.0
                try:
                    tls_now_v = float(tls_hist[-1].get("longShortRatio") or 0.0)
                    if tls_now_v > 0:
                        tls_now = round(tls_now_v, 4)
                except Exception:
                    tls_now_v = 0.0
                if tls_now_v > 0:
                    try:
                        tls_12h_al = lookup_series_value_at_hours_ago(
                            tls_hist,
                            "longShortRatio",
                            12.0,
                            max_staleness_hours=3.0,
                            require_timestamp=True,
                        )
                        if tls_12h_al is not None and tls_12h_al > 0:
                            tls_chg_12h_aligned = round((tls_now_v / tls_12h_al - 1.0) * 100.0, 2)
                    except Exception:
                        tls_chg_12h_aligned = None
                    try:
                        tls_24h_al = lookup_series_value_at_hours_ago(
                            tls_hist,
                            "longShortRatio",
                            24.0,
                            max_staleness_hours=6.0,
                            require_timestamp=True,
                        )
                        if tls_24h_al is not None and tls_24h_al > 0:
                            tls_prev_24h_aligned = round(tls_24h_al, 4)
                            tls_chg_24h_aligned = round((tls_now_v / tls_24h_al - 1.0) * 100.0, 2)
                    except Exception:
                        tls_prev_24h_aligned = None
                        tls_chg_24h_aligned = None
                    try:
                        tls_48h_al = lookup_series_value_at_hours_ago(
                            tls_hist,
                            "longShortRatio",
                            48.0,
                            max_staleness_hours=6.0,
                            require_timestamp=True,
                        )
                        if tls_48h_al is not None and tls_48h_al > 0:
                            tls_chg_48h_aligned = round((tls_now_v / tls_48h_al - 1.0) * 100.0, 2)
                    except Exception:
                        tls_chg_48h_aligned = None

            result = Stealth12hMetrics(
                px_change_12h_pct=round(px_chg, 2),
                range_12h_pct=round(range_pct, 2),
                oi_change_12h_pct=round(oi_chg, 2),
                oi_usd_now=round(oi_usd_end, 2),
                oi_change_4h_pct=oi_chg_4h,
                oi_change_24h_pct=oi_chg_24h,
                oi_change_48h_pct=oi_chg_48h,
                oi_change_24h_native_pct=oi_chg_24h_native,
                oi_change_48h_native_pct=oi_chg_48h_native,
                oi_change_72h_native_pct=oi_chg_72h_native,
                oi_native_now=round(oi_native_end, 2) if oi_native_end is not None else None,
                oi_change_unit=oi_unit,
                ls_change_4h_pct=ls_chg_4h,
                ls_change_12h_pct=ls_chg_12h,
                ls_change_24h_pct=ls_chg_24h,
                ls_change_48h_pct=ls_chg_48h,
                max_ls_surge_12h_pct=max_ls_surge_12h,
                gls_crossed_1_recent_12h=gls_crossed_1_12h,
                gls_now=gls_now,
                gls_prev_24h=gls_prev_24h,
                tls_now=tls_now,
                tls_prev_24h_aligned=tls_prev_24h_aligned,
                tls_change_12h_aligned_pct=tls_chg_12h_aligned,
                tls_change_24h_aligned_pct=tls_chg_24h_aligned,
                tls_change_48h_aligned_pct=tls_chg_48h_aligned,
                tls_change_24h_pct=tls_chg_24h,
                tls_change_48h_pct=tls_chg_48h,
                px_change_24h_pct=px_chg_24h,
                taker_sell_24h_usd=taker_sell_24h_usd,
                taker_sell_24h_tokens=taker_sell_24h_tokens,
                taker_net_24h_usd=taker_net_24h_usd,
                taker_sell_share_24h_pct=taker_sell_share_24h_pct,
            )
        except Exception as exc:
            logger.debug("12h stealth metrics unavailable for %s: %s", binance_symbol, exc)
            result = cached[1] if cached is not None else None
        with self._lock:
            self._stealth_cache[binance_symbol] = (now, result)
        return result


class MicrostructureSignalProvider(SignalProvider):
    """Injects throttled #2 (4H regime + 15m bar), #1 (12h OI compression), and #3 (OI/Vol) signals."""

    def __init__(self, client: MicrostructureDataClient | None = None) -> None:
        self.client = client or LiveMicrostructureClient()
        self._peak_oi_vol_ratio: dict[str, float] = {}

    @property
    def name(self) -> str:
        return "microstructure"

    def collect(
        self,
        coin: CoinConfig,
        snapshot: MarketSnapshot,
        history: Sequence[MarketSnapshot],
    ) -> dict[str, Any]:
        # Priority #3: OI / 24h Volume Concentration Ratio
        oi_usd = snapshot.open_interest_value or (
            snapshot.open_interest * snapshot.price if snapshot.price > 0 else 0.0
        )
        oi_vol_ratio: float | None = None
        if oi_usd > 0 and snapshot.quote_volume_24h > 0:
            oi_vol_ratio = round(oi_usd / snapshot.quote_volume_24h, 2)
            prev_peak = self._peak_oi_vol_ratio.get(coin.symbol, 0.0)
            if oi_vol_ratio > prev_peak:
                self._peak_oi_vol_ratio[coin.symbol] = oi_vol_ratio

        concentration_tier = "normal"
        if oi_vol_ratio is not None:
            if oi_vol_ratio >= 2.0:
                concentration_tier = "high"
            elif oi_vol_ratio >= 1.2:
                concentration_tier = "elevated"

        # Priority #2 & #1: Fetch 4H regime, 15m bar, and 12h stealth concurrently when live
        if isinstance(self.client, LiveMicrostructureClient):
            f_reg = self.client._pool.submit(self.client.fetch_4h_regime, coin.binance_symbol)
            f_bar = self.client._pool.submit(self.client.fetch_latest_15m_bar, coin.binance_symbol)
            f_stl = self.client._pool.submit(self.client.fetch_12h_stealth_metrics, coin.binance_symbol)
            regime_4h = f_reg.result()
            bar15m = f_bar.result()
            stealth = f_stl.result()
        else:
            regime_4h = self.client.fetch_4h_regime(coin.binance_symbol)
            bar15m = self.client.fetch_latest_15m_bar(coin.binance_symbol)
            stealth = self.client.fetch_12h_stealth_metrics(coin.binance_symbol)

        atr_raw = regime_4h.atr_4h_pct if regime_4h is not None else None
        atr_clamped, bar15m_move_thr = compute_bar15m_move_threshold(atr_raw)
        wick_floor = round(max(1.5, bar15m_move_thr * 0.65), 2)
        bar15m_class = "none"
        if bar15m is not None:
            if (
                bar15m.drop_from_open_pct <= -bar15m_move_thr
                and bar15m.recovery_ratio >= 0.60
                and bar15m.lower_wick_pct >= wick_floor
            ):
                bar15m_class = "shakeout_recovery"
            elif bar15m.body_pct <= -bar15m_move_thr and bar15m.recovery_ratio < 0.25:
                bar15m_class = "solid_breakdown"

        out: dict[str, Any] = {
            "oi_to_24h_vol_ratio": oi_vol_ratio,
            "peak_oi_to_24h_vol_ratio": self._peak_oi_vol_ratio.get(coin.symbol),
            "concentration_tier": concentration_tier,
            "regime_4h": regime_4h.regime if regime_4h is not None else "unknown",
            "ema20_4h": regime_4h.ema20 if regime_4h is not None else None,
            "ema50_4h": regime_4h.ema50 if regime_4h is not None else None,
            "atr_4h_pct": atr_raw,
            "atr_4h_clamped_pct": atr_clamped,
            "bar15m_classification": bar15m_class,
        }
        if regime_4h is not None:
            out.update(
                {
                    "ema_ribbon_gap_pct": regime_4h.ema_ribbon_gap_pct,
                    "washout_low_72h": regime_4h.washout_low_72h,
                    "prior_24h_high": regime_4h.prior_24h_high,
                    "low_24h": regime_4h.low_24h,
                    "prior_24h_low_close": regime_4h.prior_24h_low_close,
                    "high_3d": regime_4h.high_3d,
                    "high_72h": regime_4h.high_72h,
                    "high_7d": regime_4h.high_7d,
                    "low_7d": regime_4h.low_7d,
                    "low_7d_close": regime_4h.low_7d_close,
                    "bar4h_open": regime_4h.bar4h_open,
                    "bar4h_high": regime_4h.bar4h_high,
                    "bar4h_low": regime_4h.bar4h_low,
                    "bar4h_close": regime_4h.bar4h_close,
                    "bar4h_quote_vol": regime_4h.bar4h_quote_vol,
                    "avg_4h_vol_24h": regime_4h.avg_4h_vol_24h,
                    "avg_4h_vol_7d": regime_4h.avg_4h_vol_7d,
                    "bar4h_change_pct": regime_4h.bar4h_change_pct,
                    "bar4h_vol_mult": regime_4h.bar4h_vol_mult,
                    "bar4h_vol_mult_7d": regime_4h.bar4h_vol_mult_7d,
                    "vol_24h_vs_7d_ratio": regime_4h.vol_24h_vs_7d_ratio,
                    "broke_3d_high": regime_4h.broke_3d_high,
                    "broke_7d_high": regime_4h.broke_7d_high,
                    "bar4h_ts_ms": regime_4h.bar4h_ts_ms,
                    "closed_below_ema20_streak": regime_4h.closed_below_ema20_streak,
                    "closed_below_ema50_streak": regime_4h.closed_below_ema50_streak,
                    "two_4h_below_ema20": regime_4h.two_4h_below_ema20,
                    "two_4h_below_ema50": regime_4h.two_4h_below_ema50,
                }
            )
        if bar15m is not None:
            out.update(
                {
                    "bar15m_ts_ms": bar15m.open_time_ms,
                    "bar15m_drop_from_open_pct": bar15m.drop_from_open_pct,
                    "bar15m_body_pct": bar15m.body_pct,
                    "bar15m_lower_wick_pct": bar15m.lower_wick_pct,
                    "bar15m_recovery_ratio": bar15m.recovery_ratio,
                }
            )
        if stealth is not None:
            out.update(
                {
                    "px_change_12h_pct": stealth.px_change_12h_pct,
                    "range_12h_pct": stealth.range_12h_pct,
                    "oi_change_12h_pct": stealth.oi_change_12h_pct,
                    "oi_usd_12h_now": stealth.oi_usd_now,
                    "oi_change_4h_pct": stealth.oi_change_4h_pct,
                    "oi_change_24h_pct": stealth.oi_change_24h_pct,
                    "oi_change_48h_pct": stealth.oi_change_48h_pct,
                    "oi_change_24h_native_pct": stealth.oi_change_24h_native_pct,
                    "oi_change_48h_native_pct": stealth.oi_change_48h_native_pct,
                    "oi_change_72h_native_pct": stealth.oi_change_72h_native_pct,
                    "oi_native_now": stealth.oi_native_now,
                    "oi_change_unit": stealth.oi_change_unit,
                    "ls_change_4h_pct": stealth.ls_change_4h_pct,
                    "ls_change_12h_pct": stealth.ls_change_12h_pct,
                    "ls_change_24h_pct": stealth.ls_change_24h_pct,
                    "ls_change_48h_pct": stealth.ls_change_48h_pct,
                    "max_ls_surge_12h_pct": stealth.max_ls_surge_12h_pct,
                    "gls_crossed_1_recent_12h": stealth.gls_crossed_1_recent_12h,
                    "gls_now": stealth.gls_now,
                    "gls_prev_24h": stealth.gls_prev_24h,
                    "tls_now": stealth.tls_now,
                    "tls_prev_24h_aligned": stealth.tls_prev_24h_aligned,
                    "tls_change_12h_aligned_pct": stealth.tls_change_12h_aligned_pct,
                    "tls_change_24h_aligned_pct": stealth.tls_change_24h_aligned_pct,
                    "tls_change_48h_aligned_pct": stealth.tls_change_48h_aligned_pct,
                    "tls_change_24h_pct": stealth.tls_change_24h_pct,
                    "tls_change_48h_pct": stealth.tls_change_48h_pct,
                    "px_change_24h_pct": stealth.px_change_24h_pct,
                    "taker_sell_24h_usd": stealth.taker_sell_24h_usd,
                    "taker_sell_24h_tokens": stealth.taker_sell_24h_tokens,
                    "taker_net_24h_usd": stealth.taker_net_24h_usd,
                    "taker_sell_share_24h_pct": stealth.taker_sell_share_24h_pct,
                }
            )
        return out


class ShakeoutVsBreakdownRule(AnomalyRule):
    """Priority #2: Regime-gated 15m Shakeout V-Recovery vs. Solid Breakdown rule.

    Empirical finding across cohort & active perp pairs:
    - 15m deep-wick V-recovery has high forward expectancy ONLY inside bullish/constructive
      4H structure (and clean on-chain flows); in bearish downtrends it traps knife-catchers.
    - Solid 15m breakdown bars with poor recovery in bearish or elevated zones signal real dumps.
    """

    def __init__(self) -> None:
        self._last_alerted_bar_ts: dict[str, int] = {}

    @property
    def name(self) -> str:
        return "shakeout_vs_breakdown"

    def evaluate(
        self,
        snapshot: MarketSnapshot,
        history: Sequence[MarketSnapshot],
        thresholds: Layer1Thresholds,
        coin: CoinConfig,
    ) -> AnomalyHit | None:
        ms = snapshot.extra_signals.get("microstructure")
        if not isinstance(ms, dict):
            return None
        bar_ts = ms.get("bar15m_ts_ms")
        bar_class = str(ms.get("bar15m_classification") or "none")
        if not isinstance(bar_ts, int) or bar_class == "none":
            return None
        if self._last_alerted_bar_ts.get(coin.symbol) == bar_ts:
            return None

        regime = str(ms.get("regime_4h") or "unknown")
        drop_pct = float(ms.get("bar15m_drop_from_open_pct") or 0.0)
        body_pct = float(ms.get("bar15m_body_pct") or 0.0)
        wick_pct = float(ms.get("bar15m_lower_wick_pct") or 0.0)
        rec_ratio = float(ms.get("bar15m_recovery_ratio") or 0.0)

        adaptive = compute_adaptive_thresholds(snapshot, coin)
        # Check on-chain cleanliness (never flag bullish shakeout during active CEX dump/split)
        onchain = snapshot.extra_signals.get("onchain_flow")
        onchain_dump_risk = bool(
            isinstance(onchain, dict)
            and (
                float(onchain.get("realized_1h_usd", onchain.get("cex_inflow_usd") or 0.0))
                >= adaptive.onchain_1h_early_usd
                or int(onchain.get("max_split_recipients") or 0) >= 3
            )
        )

        cx = snapshot.extra_signals.get("cross_exchange_spot")
        external_spot_dumping = (
            isinstance(cx, dict)
            and float(cx.get("effective_premium_pct") or 0.0) >= 4.0
        )

        # Case A: Regime-gated Bullish Shakeout V-Recovery
        if bar_class == "shakeout_recovery":
            constructive_regime = (
                regime == "bullish"
                or (
                    regime == "neutral"
                    and snapshot.smart_money_net_24h_usd is not None
                    and snapshot.smart_money_net_24h_usd > 0
                )
            )
            sm_not_bleeding = (
                snapshot.smart_money_net_1h_usd is None
                or snapshot.smart_money_net_1h_usd > -adaptive.sm_outflow_1h_usd
            )
            taker_ok = (
                snapshot.taker_buy_sell_ratio is None
                or snapshot.taker_buy_sell_ratio >= 0.90
            )
            if constructive_regime and sm_not_bleeding and taker_ok and not onchain_dump_risk and not external_spot_dumping:
                self._last_alerted_bar_ts[coin.symbol] = bar_ts
                return AnomalyHit(
                    rule_name="shakeout_recovery",
                    metric="bar15m_lower_wick_pct",
                    current_value=wick_pct,
                    baseline_value=0.0,
                    threshold=adaptive.bar15m_move_pct,
                    severity="high" if abs(drop_pct) >= adaptive.bar15m_move_pct * 1.5 else "medium",
                    description=(
                        f"15m shakeout V-recovery in {regime} 4H regime: "
                        f"flushed {drop_pct:.2f}% then recovered {rec_ratio * 100:.0f}% "
                        f"(lower wick {wick_pct:.2f}%, body {body_pct:+.2f}%)"
                    ),
                    metadata={
                        "regime_4h": regime,
                        "drop_from_open_pct": drop_pct,
                        "recovery_ratio": rec_ratio,
                        "lower_wick_pct": wick_pct,
                        "body_pct": body_pct,
                        "bar15m_ts_ms": bar_ts,
                    },
                )
            return None

        # Case B: Solid Breakdown (no meaningful recovery) in bearish or elevated zone
        if bar_class == "solid_breakdown":
            price_mult_30d = (
                snapshot.price / snapshot.low_30d
                if snapshot.low_30d is not None and snapshot.low_30d > 0
                else None
            )
            prev = history[-1] if history else None
            oi_drop = (
                ((snapshot.open_interest - prev.open_interest) / prev.open_interest * 100.0)
                if prev is not None and prev.open_interest > 0
                else None
            )
            confirmed = (
                regime == "bearish"
                or (price_mult_30d is not None and price_mult_30d >= 2.2)
                or (oi_drop is not None and oi_drop <= -1.5)
                or (snapshot.taker_buy_sell_ratio is not None and snapshot.taker_buy_sell_ratio <= 0.70)
            )
            if confirmed:
                self._last_alerted_bar_ts[coin.symbol] = bar_ts
                return AnomalyHit(
                    rule_name="solid_breakdown",
                    metric="bar15m_body_pct",
                    current_value=body_pct,
                    baseline_value=0.0,
                    threshold=-adaptive.bar15m_move_pct,
                    severity="high" if body_pct <= -(adaptive.bar15m_move_pct * 1.5) else "medium",
                    description=(
                        f"15m solid breakdown ({body_pct:+.2f}%, recovery only {rec_ratio * 100:.0f}%) "
                        f"in {regime} 4H regime"
                    ),
                    metadata={
                        "regime_4h": regime,
                        "body_pct": body_pct,
                        "recovery_ratio": rec_ratio,
                        "price_mult_30d": round(price_mult_30d, 2) if price_mult_30d else None,
                        "bar15m_ts_ms": bar_ts,
                    },
                )
        return None


class StealthOICompressionRule(AnomalyRule):
    """Priority #1: Detects 12h flat-price consolidation + quiet OI buildup (volatility squeeze)."""

    def __init__(
        self,
        *,
        max_abs_px_change_pct: float = 5.0,
        max_range_12h_pct: float = 12.0,
        min_oi_change_12h_pct: float = 15.0,
        min_oi_usd: float = 1_500_000.0,
        cooldown_seconds: float = 24 * 3600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_abs_px_change_pct = max_abs_px_change_pct
        self.max_range_12h_pct = max_range_12h_pct
        self.min_oi_change_12h_pct = min_oi_change_12h_pct
        self.min_oi_usd = min_oi_usd
        self.cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._last_fired: dict[str, float] = {}

    @property
    def name(self) -> str:
        return "stealth_oi_compression"

    def evaluate(
        self,
        snapshot: MarketSnapshot,
        history: Sequence[MarketSnapshot],
        thresholds: Layer1Thresholds,
        coin: CoinConfig,
    ) -> AnomalyHit | None:
        ms = snapshot.extra_signals.get("microstructure")
        if not isinstance(ms, dict):
            return None
        px12 = ms.get("px_change_12h_pct")
        rng12 = ms.get("range_12h_pct")
        oi12 = ms.get("oi_change_12h_pct")
        oi_usd = float(ms.get("oi_usd_12h_now") or snapshot.open_interest_value or 0.0)
        if px12 is None or rng12 is None or oi12 is None:
            return None

        adaptive = compute_adaptive_thresholds(snapshot, coin)
        eff_min_oi_usd = min(self.min_oi_usd, adaptive.min_stealth_oi_usd)
        if abs(float(px12)) > self.max_abs_px_change_pct:
            return None
        if float(rng12) > self.max_range_12h_pct:
            return None
        if float(oi12) < self.min_oi_change_12h_pct:
            return None
        if oi_usd < eff_min_oi_usd:
            return None

        now = self._clock()
        last = self._last_fired.get(coin.symbol)
        if last is not None and (now - last) < self.cooldown_seconds:
            return None

        self._last_fired[coin.symbol] = now
        return AnomalyHit(
            rule_name="stealth_oi_compression",
            metric="oi_change_12h_pct",
            current_value=float(oi12),
            baseline_value=0.0,
            threshold=self.min_oi_change_12h_pct,
            severity="high" if float(oi12) >= 22.0 else "medium",
            description=(
                f"12h stealth OI buildup +{float(oi12):.1f}% while price stayed compressed "
                f"({float(px12):+.1f}%, 12h range {float(rng12):.1f}%, OI ${oi_usd / 1e6:.2f}M)"
            ),
            metadata={
                "px_change_12h_pct": float(px12),
                "range_12h_pct": float(rng12),
                "oi_change_12h_pct": float(oi12),
                "oi_usd": oi_usd,
                "regime_4h": ms.get("regime_4h"),
                "oi_to_24h_vol_ratio": ms.get("oi_to_24h_vol_ratio"),
            },
        )


class ConcentrationFundingRule(AnomalyRule):
    """Priority #3: Extreme funding inflections & high-concentration (OI/24hVol) ignition."""

    def __init__(
        self,
        *,
        extreme_pos_funding: float = 0.0006,  # +0.06% (~65.7% annualized)
        extreme_neg_funding: float = -0.0003,  # -0.03% (~-32.8% annualized)
        cooldown_seconds: float = 4 * 3600.0,
        clock: Callable[[], float] | None = None,
        state_path: Path | None = None,
    ) -> None:
        self.extreme_pos_funding = extreme_pos_funding
        self.extreme_neg_funding = extreme_neg_funding
        self.cooldown_seconds = cooldown_seconds
        self.state_path = state_path
        self._clock: Callable[[], float] = clock or (time.time if state_path is not None else time.monotonic)
        self._last_fired: dict[tuple[str, str], float] = {}
        self._load_state()

    def _load_state(self) -> None:
        if self.state_path is None or not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if "|" in k:
                        sym, kind = k.split("|", 1)
                        self._last_fired[(sym, kind)] = float(v)
        except Exception as exc:
            logger.debug("Failed to load microstructure cooldown state: %s", exc)

    def _save_state(self) -> None:
        if self.state_path is None:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            serializable = {f"{sym}|{kind}": ts for (sym, kind), ts in self._last_fired.items()}
            self.state_path.write_text(json.dumps(serializable, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.debug("Failed to save microstructure cooldown state: %s", exc)

    @property
    def name(self) -> str:
        return "concentration_funding"

    def _can_fire(self, symbol: str, kind: str) -> bool:
        now = self._clock()
        last = self._last_fired.get((symbol, kind))
        if last is not None and (now - last) < self.cooldown_seconds:
            return False
        self._last_fired[(symbol, kind)] = now
        self._save_state()
        return True

    def evaluate(
        self,
        snapshot: MarketSnapshot,
        history: Sequence[MarketSnapshot],
        thresholds: Layer1Thresholds,
        coin: CoinConfig,
    ) -> AnomalyHit | None:
        ms = snapshot.extra_signals.get("microstructure")
        oi_vol = ms.get("oi_to_24h_vol_ratio") if isinstance(ms, dict) else None
        peak_oi_vol = ms.get("peak_oi_to_24h_vol_ratio") if isinstance(ms, dict) else None

        # 1) High-concentration ignition: previously coiled >=2.0x OI/24hVol and now volume breaking out
        if (
            peak_oi_vol is not None
            and oi_vol is not None
            and float(peak_oi_vol) >= 2.0
            and float(oi_vol) <= float(peak_oi_vol) * 0.65
            and snapshot.interval_volume is not None
            and snapshot.interval_volume >= thresholds.min_interval_volume_usd
            and self._can_fire(coin.symbol, "concentration_ignition")
        ):
            return AnomalyHit(
                rule_name="concentration_ignition",
                metric="oi_to_24h_vol_ratio",
                current_value=float(oi_vol),
                baseline_value=float(peak_oi_vol),
                threshold=2.0,
                severity="high",
                description=(
                    f"High-concentration coil igniting: OI/24hVol dropped from "
                    f"{float(peak_oi_vol):.2f}x -> {float(oi_vol):.2f}x on fresh turnover"
                ),
                metadata={
                    "peak_oi_to_24h_vol_ratio": float(peak_oi_vol),
                    "oi_to_24h_vol_ratio": float(oi_vol),
                },
            )

        # 2) Extreme positive funding (overcrowded longs)
        # Always alert at >= +0.08%; for +0.06%..+0.08% require real heat/crowding context
        # so sleepy sideways coins drifting at -2% with +0.0605% do not spam every 4 hours.
        fr = snapshot.funding_rate
        oi12_pos = ms.get("oi_change_12h_pct") if isinstance(ms, dict) else None
        mult_30d = (
            (snapshot.price / snapshot.low_30d)
            if (snapshot.low_30d is not None and snapshot.low_30d > 0)
            else None
        )
        adaptive = compute_adaptive_thresholds(snapshot, coin)
        pos_funding_hot_ctx = (
            (fr is not None and fr >= 0.0008)
            or (snapshot.price_change_pct_24h is not None and snapshot.price_change_pct_24h >= 8.0)
            or (mult_30d is not None and mult_30d >= 1.8)
            or (oi12_pos is not None and float(oi12_pos) >= 8.0)
            or (
                snapshot.smart_money_net_1h_usd is not None
                and snapshot.smart_money_net_1h_usd <= -(adaptive.sm_outflow_1h_usd * 0.5)
            )
        )
        if fr is not None and fr >= self.extreme_pos_funding and pos_funding_hot_ctx:
            if self._can_fire(coin.symbol, "funding_extreme_high"):
                fr_pct = fr * 100.0
                ann = fr_pct * 3 * 365
                return AnomalyHit(
                    rule_name="funding_extreme_high",
                    metric="funding_rate_pct",
                    current_value=round(fr_pct, 4),
                    baseline_value=0.01,
                    threshold=round(self.extreme_pos_funding * 100.0, 4),
                    severity="high" if fr >= 0.0010 else "medium",
                    description=(
                        f"Extreme positive funding {fr_pct:+.4f}% (ann. {ann:+.1f}%)"
                        + (f" with OI/24hVol {oi_vol:.2f}x" if oi_vol is not None else "")
                    ),
                    metadata={
                        "funding_rate_pct": round(fr_pct, 4),
                        "funding_annualized_pct": round(ann, 1),
                        "oi_to_24h_vol_ratio": oi_vol,
                    },
                )

        # 3) Extreme negative funding with real capital spark (short-squeeze fuel)
        # Guards: suppress when external spot is dumping well below Binance perp,
        # OR when negative funding is static with tiny inflow and flat OI.
        cx = snapshot.extra_signals.get("cross_exchange_spot")
        external_spot_dumping = (
            isinstance(cx, dict)
            and float(cx.get("effective_premium_pct") or 0.0) >= 4.0
        )
        oi12 = ms.get("oi_change_12h_pct") if isinstance(ms, dict) else None
        regime_4h = str(ms.get("regime_4h") or "unknown") if isinstance(ms, dict) else "unknown"
        has_spark = (
            (fr is not None and fr <= -0.0010)
            or (oi12 is not None and float(oi12) >= 5.0)
            or (
                snapshot.smart_money_net_1h_usd is not None
                and snapshot.smart_money_net_1h_usd >= adaptive.sm_inflow_1h_usd
            )
            or (
                snapshot.smart_money_net_24h_usd is not None
                and snapshot.smart_money_net_24h_usd >= adaptive.sm_inflow_1h_usd
            )
        )
        if (
            fr is not None
            and fr <= self.extreme_neg_funding
            and regime_4h != "bearish"
            and not external_spot_dumping
            and has_spark
            and (snapshot.smart_money_net_24h_usd is None or snapshot.smart_money_net_24h_usd >= 0)
        ):
            if self._can_fire(coin.symbol, "funding_squeeze_fuel"):
                fr_pct = fr * 100.0
                ann = fr_pct * 3 * 365
                return AnomalyHit(
                    rule_name="funding_squeeze_fuel",
                    metric="funding_rate_pct",
                    current_value=round(fr_pct, 4),
                    baseline_value=0.0,
                    threshold=round(self.extreme_neg_funding * 100.0, 4),
                    severity="high" if fr <= -0.0005 else "medium",
                    description=(
                        f"Extreme negative funding {fr_pct:+.4f}% (ann. {ann:+.1f}%) — short-squeeze fuel"
                    ),
                    metadata={
                        "funding_rate_pct": round(fr_pct, 4),
                        "funding_annualized_pct": round(ann, 1),
                        "oi_to_24h_vol_ratio": oi_vol,
                    },
                )

        return None


class ShortCostBreakoutRule(AnomalyRule):
    """Detects fresh upward breakout above Smart Money short whales' average entry price.

    When meaningful short-whale positions get pushed underwater simultaneously
    with supportive funding, net inflows, or aggressive buying, forced short
    covering often accelerates the launch leg.
    """

    def __init__(
        self,
        *,
        min_short_whales: int = 10,
        min_short_notional_usd: float = 150_000.0,
        cooldown_seconds: float = 4 * 3600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.min_short_whales = min_short_whales
        self.min_short_notional_usd = min_short_notional_usd
        self.cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._last_fired: dict[str, float] = {}

    @property
    def name(self) -> str:
        return "short_cost_breakout"

    def evaluate(
        self,
        snapshot: MarketSnapshot,
        history: Sequence[MarketSnapshot],
        thresholds: Layer1Thresholds,
        coin: CoinConfig,
    ) -> AnomalyHit | None:
        if not history:
            return None
        s_avg = snapshot.whale_short_avg_price
        if s_avg is None or s_avg <= 0 or snapshot.price <= 0:
            return None
        prev = history[-1]
        # Require a fresh upward crossing from <= short avg cost to > short avg cost
        if not (prev.price <= s_avg < snapshot.price):
            return None

        adaptive = compute_adaptive_thresholds(snapshot, coin)
        if (snapshot.whale_short_count or 0) < self.min_short_whales:
            return None
        short_notional = (snapshot.whale_short_qty or 0.0) * snapshot.price
        eff_min_short_notional = (
            adaptive.min_short_notional_usd if adaptive.oi_usd > 0 else self.min_short_notional_usd
        )
        if short_notional < eff_min_short_notional:
            return None

        # Confirmation: at least one supportive tailwind (low/neg funding, SM inflow, or taker buy)
        confirmed = (
            (snapshot.funding_rate is not None and snapshot.funding_rate <= 0.0001)
            or (snapshot.smart_money_net_1h_usd is not None and snapshot.smart_money_net_1h_usd > 0)
            or (snapshot.smart_money_net_24h_usd is not None and snapshot.smart_money_net_24h_usd > 0)
            or (snapshot.taker_buy_sell_ratio is not None and snapshot.taker_buy_sell_ratio >= 1.15)
        )
        if not confirmed:
            return None

        now = self._clock()
        last = self._last_fired.get(coin.symbol)
        if last is not None and (now - last) < self.cooldown_seconds:
            return None
        self._last_fired[coin.symbol] = now

        above_pct = (snapshot.price / s_avg - 1.0) * 100.0
        return AnomalyHit(
            rule_name="short_cost_breakout",
            metric="price_vs_whale_short_avg",
            current_value=round(above_pct, 2),
            baseline_value=s_avg,
            threshold=0.0,
            severity="high",
            description=(
                f"Price broke above Smart Money short-whale avg entry {s_avg:.6g} "
                f"({prev.price:.6g} -> {snapshot.price:.6g}, {snapshot.whale_short_count} shorts "
                f"~${short_notional / 1e4:.1f}w pushed underwater)"
            ),
            metadata={
                "whale_short_avg_price": s_avg,
                "whale_short_count": snapshot.whale_short_count,
                "short_notional_usd": round(short_notional, 2),
                "above_pct": round(above_pct, 2),
            },
        )
