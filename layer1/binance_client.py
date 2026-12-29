"""Pure-Python Binance USDT-M Perpetual Futures client and mock client."""

from __future__ import annotations

import json
import logging
import math
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from config.settings import BinanceConfig
from config.watchlist import CoinConfig
from layer1.liquidation_stream import LiquidationStream
from utils.models import MarketSnapshot, utc_now

logger = logging.getLogger(__name__)


class MarketDataError(RuntimeError):
    """Raised when market data for a symbol cannot be retrieved."""


class MarketDataClient(ABC):
    """Abstract client interface for fetching Layer 1 market snapshots."""

    @abstractmethod
    def fetch_snapshot(self, coin: CoinConfig) -> MarketSnapshot:
        """Fetch the latest metrics snapshot for a single coin."""


class BinanceFuturesClient(MarketDataClient):
    """Pure-Python REST client for Binance USDT-M perpetual futures public APIs."""

    def __init__(
        self,
        config: BinanceConfig,
        *,
        liquidation_stream: LiquidationStream | None = None,
        daily_context_provider: Any | None = None,
    ) -> None:
        self.config = config
        self._base_url = config.base_url.rstrip("/")
        self._liquidation_stream = liquidation_stream
        self._daily_context_provider = daily_context_provider
        # symbol -> (fetched_at_epoch, low_30d, high_30d, daily_upper_wick_pct)
        self._cache_lock = threading.Lock()
        self._daily_ctx_cache: dict[str, tuple[float, float | None, float | None, float | None]] = {}
        # Batch caches for all-symbol Binance endpoints (cuts 24 calls/min -> 2 calls/min to prevent HTTP 429)
        self._batch_lock = threading.Lock()
        self._all_tickers_cache: tuple[float, dict[str, dict[str, Any]]] | None = None
        self._all_premium_cache: tuple[float, dict[str, dict[str, Any]]] | None = None
        # 5m ratio & smart-money TTL cache (120s with per-symbol jitter — 5m ratios only update every 300s)
        self._ratio_cache: dict[tuple[str, str], tuple[float, Any]] = {}
        self._optional_timeout = min(float(config.timeout_seconds), 5.0)
        self._fetch_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="binance-opt")

    def _safe_daily_context(self, symbol: str) -> tuple[float | None, float | None, float | None]:
        """Fetch 30-day low/high and current daily upper-wick %, reusing shared 90d cycle cache if wired."""
        if self._daily_context_provider is not None:
            try:
                ctx = self._daily_context_provider.fetch_cycle_context(symbol)
                if ctx is not None:
                    return ctx.low_30d, ctx.high_30d, ctx.daily_upper_wick_pct
            except Exception:
                pass

        now = time.time()
        with self._cache_lock:
            cached = self._daily_ctx_cache.get(symbol)
            if cached is not None and (now - cached[0]) < 1800:
                return cached[1], cached[2], cached[3]

        klines = self._safe_optional(
            "/fapi/v1/klines",
            {"symbol": symbol, "interval": "1d", "limit": 30},
            "klines_30d",
        )
        if not isinstance(klines, list) or not klines:
            return (cached[1], cached[2], cached[3]) if cached else (None, None, None)

        lows = [self._to_float(k[3]) for k in klines if isinstance(k, list) and len(k) > 4]
        highs = [self._to_float(k[2]) for k in klines if isinstance(k, list) and len(k) > 4]
        valid_lows = [x for x in lows if x is not None and x > 0]
        valid_highs = [x for x in highs if x is not None and x > 0]
        low_30d = min(valid_lows) if valid_lows else None
        high_30d = max(valid_highs) if valid_highs else None

        upper_wick_pct: float | None = None
        last_bar = klines[-1]
        if isinstance(last_bar, list) and len(last_bar) > 4:
            o = self._to_float(last_bar[1])
            h = self._to_float(last_bar[2])
            c = self._to_float(last_bar[4])
            if o and h and c and c > 0:
                body_top = max(o, c)
                upper_wick_pct = round(max(0.0, (h - body_top) / body_top * 100.0), 2)

        with self._cache_lock:
            self._daily_ctx_cache[symbol] = (now, low_30d, high_30d, upper_wick_pct)
        return low_30d, high_30d, upper_wick_pct

    def _get_json(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        url = f"{self._base_url}{path}{query}"
        headers = {"User-Agent": "altcoin-monitor/0.1"}
        if self.config.api_key:
            headers["X-MBX-APIKEY"] = self.config.api_key

        request = urllib.request.Request(url, headers=headers, method="GET")
        req_timeout = self.config.timeout_seconds if timeout is None else timeout
        try:
            with urllib.request.urlopen(request, timeout=req_timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:300]
            raise MarketDataError(
                f"Binance HTTP {exc.code} for {path} ({params}): {body}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise MarketDataError(f"Binance request failed for {path} ({params}): {exc}") from exc

    def _get_batch_ticker(self, symbol: str) -> dict[str, Any]:
        """Return 24h ticker from a 30s-cached all-symbols batch fetch (fallback to single symbol)."""
        now = time.monotonic()
        with self._batch_lock:
            if self._all_tickers_cache is None or (now - self._all_tickers_cache[0]) >= 30.0:
                try:
                    raw = self._get_json("/fapi/v1/ticker/24hr")
                    if isinstance(raw, list):
                        by_sym = {
                            str(item.get("symbol", "")).upper(): item
                            for item in raw
                            if isinstance(item, dict) and item.get("symbol")
                        }
                        if by_sym:
                            self._all_tickers_cache = (now, by_sym)
                except MarketDataError:
                    pass
            cached = self._all_tickers_cache
        if cached is not None and symbol.upper() in cached[1]:
            return cached[1][symbol.upper()]
        return self._get_json("/fapi/v1/ticker/24hr", {"symbol": symbol})

    def _get_batch_premium(self, symbol: str) -> dict[str, Any] | None:
        """Return premiumIndex from a 30s-cached all-symbols batch fetch."""
        now = time.monotonic()
        with self._batch_lock:
            if self._all_premium_cache is None or (now - self._all_premium_cache[0]) >= 30.0:
                try:
                    raw = self._get_json("/fapi/v1/premiumIndex", timeout=self._optional_timeout)
                    if isinstance(raw, list):
                        by_sym = {
                            str(item.get("symbol", "")).upper(): item
                            for item in raw
                            if isinstance(item, dict) and item.get("symbol")
                        }
                        if by_sym:
                            self._all_premium_cache = (now, by_sym)
                except MarketDataError:
                    pass
            cached = self._all_premium_cache
        if cached is not None and symbol.upper() in cached[1]:
            return cached[1][symbol.upper()]
        return self._safe_optional("/fapi/v1/premiumIndex", {"symbol": symbol}, "premium_index")

    def _cached_optional(
        self,
        cache_key: tuple[str, str],
        ttl_seconds: float,
        fetcher: Any,
    ) -> Any:
        now = time.monotonic()
        # Deterministic per-key jitter (+/-12%) prevents 14-coin thundering herd on TTL expiry
        jitter_pct = ((zlib.crc32(f"{cache_key[0]}:{cache_key[1]}".encode("utf-8")) % 25) - 12) * 0.01
        eff_ttl = max(10.0, ttl_seconds * (1.0 + jitter_pct))
        with self._cache_lock:
            cached = self._ratio_cache.get(cache_key)
            if cached is not None and (now - cached[0]) < eff_ttl:
                return cached[1]
        val = fetcher()
        if val is not None:
            with self._cache_lock:
                self._ratio_cache[cache_key] = (now, val)
            return val
        return cached[1] if cached is not None else None

    def _safe_optional(self, path: str, params: dict[str, Any], label: str) -> Any | None:
        try:
            return self._get_json(path, params, timeout=self._optional_timeout)
        except MarketDataError as exc:
            logger.debug("Optional Binance metric '%s' unavailable: %s", label, exc)
            return None

    def _safe_smart_money_stats(self, symbol: str, time_range: str) -> float | None:
        """Fetch net whale inflow (longWhalePositions - shortWhalePositions) in USD."""
        url = (
            "https://www.binance.com/bapi/futures/v1/public/future/smart-money/signal/details/stats"
            f"?symbol={urllib.parse.quote(symbol)}&timeRange={urllib.parse.quote(time_range)}"
        )
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Accept": "application/json",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=self._optional_timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                data = payload.get("data") if isinstance(payload, dict) else None
                if not isinstance(data, dict):
                    return None
                lw = self._to_float(data.get("longWhalePositions"))
                sw = self._to_float(data.get("shortWhalePositions"))
                if lw is None or sw is None:
                    return None
                return round(lw - sw, 2)
        except Exception as exc:
            logger.debug("Smart Money %s stats unavailable for %s: %s", time_range, symbol, exc)
            return None

    def _safe_smart_money(self, symbol: str) -> dict[str, Any] | None:
        url = (
            "https://www.binance.com/bapi/futures/v1/public/future/smart-money/signal/overview"
            f"?symbol={urllib.parse.quote(symbol)}"
        )
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Accept": "application/json",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=self._optional_timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                data = payload.get("data") if isinstance(payload, dict) else None
                return data if isinstance(data, dict) else None
        except Exception as exc:
            logger.debug("Optional Binance Smart Money unavailable for %s: %s", symbol, exc)
            return None

    @staticmethod
    def _to_float(value: Any, default: float | None = None) -> float | None:
        if value is None or value == "":
            return default
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    def fetch_snapshot(self, coin: CoinConfig) -> MarketSnapshot:
        symbol = coin.binance_symbol
        period = self.config.ls_ratio_period

        ticker = self._get_batch_ticker(symbol)
        oi_data = self._get_json("/fapi/v1/openInterest", {"symbol": symbol})
        premium = self._get_batch_premium(symbol)

        # Optional 5m ratio & smart-money metrics cached for 120s to avoid Binance HTTP 429 bursts.
        f_klines = self._fetch_pool.submit(
            self._safe_optional,
            "/fapi/v1/klines",
            {"symbol": symbol, "interval": "1m", "limit": 2},
            "klines_1m",
        )
        f_gls = self._fetch_pool.submit(
            self._cached_optional,
            (symbol, "gls"),
            120.0,
            lambda: self._safe_optional(
                "/futures/data/globalLongShortAccountRatio",
                {"symbol": symbol, "period": period, "limit": 1},
                "global_ls_ratio",
            ),
        )
        f_tls = self._fetch_pool.submit(
            self._cached_optional,
            (symbol, "tls"),
            120.0,
            lambda: self._safe_optional(
                "/futures/data/topLongShortPositionRatio",
                {"symbol": symbol, "period": period, "limit": 1},
                "top_trader_ls_ratio",
            ),
        )
        f_tkr = self._fetch_pool.submit(
            self._cached_optional,
            (symbol, "tkr"),
            120.0,
            lambda: self._safe_optional(
                "/futures/data/takerlongshortRatio",
                {"symbol": symbol, "period": period, "limit": 1},
                "taker_buy_sell_ratio",
            ),
        )
        f_sm = self._fetch_pool.submit(
            self._cached_optional, (symbol, "sm"), 120.0, lambda: self._safe_smart_money(symbol)
        )
        f_sm1h = self._fetch_pool.submit(
            self._cached_optional, (symbol, "sm1h"), 120.0, lambda: self._safe_smart_money_stats(symbol, "1h")
        )
        f_sm24h = self._fetch_pool.submit(
            self._cached_optional, (symbol, "sm24h"), 180.0, lambda: self._safe_smart_money_stats(symbol, "24h")
        )
        f_daily = self._fetch_pool.submit(self._safe_daily_context, symbol)

        klines = f_klines.result()
        global_ls = f_gls.result()
        top_ls = f_tls.result()
        taker_ls = f_tkr.result()
        smart_money = f_sm.result()
        sm_net_1h = f_sm1h.result()
        sm_net_24h = f_sm24h.result()
        low_30d, high_30d, daily_upper_wick_pct = f_daily.result()

        price = self._to_float(ticker.get("lastPrice"), 0.0) or 0.0
        price_change_pct_24h = self._to_float(ticker.get("priceChangePercent"))
        volume_24h = self._to_float(ticker.get("volume"), 0.0) or 0.0
        quote_volume_24h = self._to_float(ticker.get("quoteVolume"), 0.0) or 0.0
        open_interest = self._to_float(oi_data.get("openInterest"), 0.0) or 0.0
        open_interest_value = open_interest * price if price > 0 else None

        interval_volume: float | None = None
        ref_minute_price: float | None = None
        ref_minute_ts_ms: int | None = None
        if isinstance(klines, list) and klines:
            # Prefer the most recent completed 1m candle when two candles are returned.
            candle = klines[-2] if len(klines) >= 2 else klines[-1]
            if isinstance(candle, list) and len(candle) > 7:
                ref_minute_ts_ms = int(candle[0])
                ref_minute_price = self._to_float(candle[4])
                interval_volume = self._to_float(candle[7])  # quote asset volume

        long_short_ratio: float | None = None
        global_ls_ts_ms: int | None = None
        if isinstance(global_ls, list) and global_ls:
            long_short_ratio = self._to_float(global_ls[-1].get("longShortRatio"))
            if global_ls[-1].get("timestamp") is not None:
                global_ls_ts_ms = int(global_ls[-1]["timestamp"])

        top_trader_ls: float | None = None
        top_pos_long_pct: float | None = None
        top_pos_short_pct: float | None = None
        top_pos_ts_ms: int | None = None
        if isinstance(top_ls, list) and top_ls:
            top_trader_ls = self._to_float(top_ls[-1].get("longShortRatio"))
            top_pos_long_pct = self._to_float(top_ls[-1].get("longAccount"))
            top_pos_short_pct = self._to_float(top_ls[-1].get("shortAccount"))
            if top_ls[-1].get("timestamp") is not None:
                top_pos_ts_ms = int(top_ls[-1]["timestamp"])

        top_acct_ratio: float | None = None

        taker_buy_sell: float | None = None
        if isinstance(taker_ls, list) and taker_ls:
            taker_buy_sell = self._to_float(taker_ls[-1].get("buySellRatio"))

        funding_rate: float | None = None
        mark_price: float | None = None
        next_funding_time_ms: int | None = None
        if isinstance(premium, dict):
            funding_rate = self._to_float(premium.get("lastFundingRate"))
            mark_price = self._to_float(premium.get("markPrice"))
            if premium.get("nextFundingTime") is not None:
                next_funding_time_ms = int(premium["nextFundingTime"])

        # Prefer real Binance Smart Money whale sample; fall back to OI * top-position estimate.
        whale_long_qty: float | None = None
        whale_short_qty: float | None = None
        whale_long_count: int | None = None
        whale_short_count: int | None = None
        whale_long_avg_price: float | None = None
        whale_short_avg_price: float | None = None
        whale_long_profit_count: int | None = None
        whale_short_profit_count: int | None = None
        smart_money_ls_ratio: float | None = None
        smart_money_update_ts_ms: int | None = None
        whale_sample_mode = "binance_top_pos_oi_est"

        if isinstance(smart_money, dict) and smart_money.get("longWhalesQty") is not None:
            whale_long_qty = self._to_float(smart_money.get("longWhalesQty"))
            whale_short_qty = self._to_float(smart_money.get("shortWhalesQty"))
            whale_long_avg_price = self._to_float(smart_money.get("longWhalesAvgEntryPrice"))
            whale_short_avg_price = self._to_float(smart_money.get("shortWhalesAvgEntryPrice"))
            smart_money_ls_ratio = self._to_float(smart_money.get("longShortRatio"))
            try:
                whale_long_count = int(smart_money["longWhales"]) if smart_money.get("longWhales") is not None else None
                whale_short_count = int(smart_money["shortWhales"]) if smart_money.get("shortWhales") is not None else None
                whale_long_profit_count = (
                    int(smart_money["longProfitWhales"])
                    if smart_money.get("longProfitWhales") is not None
                    else None
                )
                whale_short_profit_count = (
                    int(smart_money["shortProfitWhales"])
                    if smart_money.get("shortProfitWhales") is not None
                    else None
                )
                smart_money_update_ts_ms = (
                    int(smart_money["updateTime"])
                    if smart_money.get("updateTime") is not None
                    else None
                )
            except (TypeError, ValueError):
                pass
            whale_sample_mode = "binance_smart_money"
        else:
            whale_long_qty = (
                open_interest * top_pos_long_pct
                if open_interest > 0 and top_pos_long_pct is not None
                else None
            )
            whale_short_qty = (
                open_interest * top_pos_short_pct
                if open_interest > 0 and top_pos_short_pct is not None
                else None
            )

        whale_long_oi_share_pct = (
            round(whale_long_qty / open_interest * 100.0, 2)
            if whale_long_qty is not None and open_interest > 0
            else None
        )

        liq_window = 5
        liq_covered: int | None = None
        liq_long_usd: float | None = None
        liq_short_usd: float | None = None
        if self._liquidation_stream is not None:
            liq = self._liquidation_stream.get_summary(symbol)
            liq_window = liq.window_minutes
            liq_covered = liq.covered_minutes
            liq_long_usd = liq.long_liq_usd
            liq_short_usd = liq.short_liq_usd

        if self.config.request_delay_ms > 0 and self._all_tickers_cache is None:
            time.sleep(self.config.request_delay_ms / 1000.0)

        return MarketSnapshot(
            symbol=coin.symbol,
            binance_symbol=symbol,
            timestamp=utc_now(),
            price=price,
            price_change_pct_24h=price_change_pct_24h,
            volume_24h=volume_24h,
            quote_volume_24h=quote_volume_24h,
            interval_volume=interval_volume,
            open_interest=open_interest,
            open_interest_value=open_interest_value,
            long_short_ratio=long_short_ratio,
            top_trader_long_short_ratio=top_trader_ls,
            taker_buy_sell_ratio=taker_buy_sell,
            funding_rate=funding_rate,
            mark_price=mark_price,
            next_funding_time_ms=next_funding_time_ms,
            ref_minute_price=ref_minute_price,
            ref_minute_ts_ms=ref_minute_ts_ms,
            top_position_long_pct=top_pos_long_pct,
            top_position_short_pct=top_pos_short_pct,
            top_position_ts_ms=top_pos_ts_ms,
            top_account_long_short_ratio=top_acct_ratio,
            global_ls_ts_ms=global_ls_ts_ms,
            whale_long_qty=whale_long_qty,
            whale_short_qty=whale_short_qty,
            whale_long_count=whale_long_count,
            whale_short_count=whale_short_count,
            whale_long_avg_price=whale_long_avg_price,
            whale_short_avg_price=whale_short_avg_price,
            whale_long_profit_count=whale_long_profit_count,
            whale_short_profit_count=whale_short_profit_count,
            smart_money_ls_ratio=smart_money_ls_ratio,
            smart_money_update_ts_ms=smart_money_update_ts_ms,
            smart_money_net_1h_usd=sm_net_1h,
            smart_money_net_24h_usd=sm_net_24h,
            whale_long_oi_share_pct=whale_long_oi_share_pct,
            whale_sample_mode=whale_sample_mode,
            liq_window_minutes=liq_window,
            liq_covered_minutes=liq_covered,
            liq_long_usd=liq_long_usd,
            liq_short_usd=liq_short_usd,
            low_30d=low_30d,
            high_30d=high_30d,
            daily_upper_wick_pct=daily_upper_wick_pct,
        )


class MockMarketDataClient(MarketDataClient):
    """Deterministic mock market data client for dry-run and local verification."""

    def __init__(self, *, spike_symbol: str | None = None, spike_on_cycle: int = 2) -> None:
        self._spike_symbol = spike_symbol.upper() if spike_symbol else None
        self._spike_on_cycle = spike_on_cycle
        self._call_counts: dict[str, int] = {}

    def fetch_snapshot(self, coin: CoinConfig) -> MarketSnapshot:
        count = self._call_counts.get(coin.symbol, 0) + 1
        self._call_counts[coin.symbol] = count

        seed = sum(ord(ch) for ch in coin.symbol)
        base_price = 0.25 + (seed % 50) * 0.05
        drift = 1.0 + 0.002 * math.sin(count + seed)

        price = base_price * drift
        interval_volume = 120_000.0 * (1.0 + 0.05 * math.cos(count))
        open_interest = 5_000_000.0 * (1.0 + 0.005 * math.sin(count))
        ls_ratio = 1.05 + 0.02 * math.sin(count)
        top_ls_ratio = 1.10 + 0.02 * math.cos(count)
        taker_ratio = 1.02

        if self._spike_symbol == coin.symbol and count >= self._spike_on_cycle:
            price = base_price * 1.085  # +8.5% price spike
            interval_volume = 480_000.0  # 4x volume spike
            open_interest = 5_900_000.0  # +18% OI jump
            ls_ratio = 1.35
            top_ls_ratio = 1.95
            taker_ratio = 1.85

        return MarketSnapshot(
            symbol=coin.symbol,
            binance_symbol=coin.binance_symbol,
            timestamp=utc_now(),
            price=round(price, 6),
            price_change_pct_24h=round((price / base_price - 1.0) * 100.0, 2),
            volume_24h=round(interval_volume * 200 / max(price, 1e-6), 2),
            quote_volume_24h=round(interval_volume * 200, 2),
            interval_volume=round(interval_volume, 2),
            open_interest=round(open_interest, 2),
            open_interest_value=round(open_interest * price, 2),
            long_short_ratio=round(ls_ratio, 4),
            top_trader_long_short_ratio=round(top_ls_ratio, 4),
            taker_buy_sell_ratio=round(taker_ratio, 4),
            funding_rate=0.0001,
        )
