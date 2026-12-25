"""Pure-Python Binance USDT-M Perpetual Futures client and mock client."""

from __future__ import annotations

import json
import logging
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from typing import Any

from config.settings import BinanceConfig
from config.watchlist import CoinConfig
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

    def __init__(self, config: BinanceConfig) -> None:
        self.config = config
        self._base_url = config.base_url.rstrip("/")

    def _get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        url = f"{self._base_url}{path}{query}"
        headers = {"User-Agent": "altcoin-monitor/0.1"}
        if self.config.api_key:
            headers["X-MBX-APIKEY"] = self.config.api_key

        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=self.config.timeout_seconds) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:300]
            raise MarketDataError(
                f"Binance HTTP {exc.code} for {path} ({params}): {body}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise MarketDataError(f"Binance request failed for {path} ({params}): {exc}") from exc

    def _safe_optional(self, path: str, params: dict[str, Any], label: str) -> Any | None:
        try:
            return self._get_json(path, params)
        except MarketDataError as exc:
            logger.debug("Optional Binance metric '%s' unavailable: %s", label, exc)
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

        ticker = self._get_json("/fapi/v1/ticker/24hr", {"symbol": symbol})
        oi_data = self._get_json("/fapi/v1/openInterest", {"symbol": symbol})

        # Optional metrics: missing data on newer/thin pairs should not break polling.
        klines = self._safe_optional(
            "/fapi/v1/klines",
            {"symbol": symbol, "interval": "1m", "limit": 2},
            "klines_1m",
        )
        global_ls = self._safe_optional(
            "/futures/data/globalLongShortAccountRatio",
            {"symbol": symbol, "period": period, "limit": 1},
            "global_ls_ratio",
        )
        top_ls = self._safe_optional(
            "/futures/data/topLongShortPositionRatio",
            {"symbol": symbol, "period": period, "limit": 1},
            "top_trader_ls_ratio",
        )
        taker_ls = self._safe_optional(
            "/futures/data/takerlongshortRatio",
            {"symbol": symbol, "period": period, "limit": 1},
            "taker_buy_sell_ratio",
        )
        premium = self._safe_optional(
            "/fapi/v1/premiumIndex",
            {"symbol": symbol},
            "premium_index",
        )

        price = self._to_float(ticker.get("lastPrice"), 0.0) or 0.0
        price_change_pct_24h = self._to_float(ticker.get("priceChangePercent"))
        volume_24h = self._to_float(ticker.get("volume"), 0.0) or 0.0
        quote_volume_24h = self._to_float(ticker.get("quoteVolume"), 0.0) or 0.0
        open_interest = self._to_float(oi_data.get("openInterest"), 0.0) or 0.0
        open_interest_value = open_interest * price if price > 0 else None

        interval_volume: float | None = None
        if isinstance(klines, list) and klines:
            # Prefer the most recent completed 1m candle when two candles are returned.
            candle = klines[-2] if len(klines) >= 2 else klines[-1]
            if isinstance(candle, list) and len(candle) > 7:
                interval_volume = self._to_float(candle[7])  # quote asset volume

        long_short_ratio: float | None = None
        if isinstance(global_ls, list) and global_ls:
            long_short_ratio = self._to_float(global_ls[-1].get("longShortRatio"))

        top_trader_ls: float | None = None
        if isinstance(top_ls, list) and top_ls:
            top_trader_ls = self._to_float(top_ls[-1].get("longShortRatio"))

        taker_buy_sell: float | None = None
        if isinstance(taker_ls, list) and taker_ls:
            taker_buy_sell = self._to_float(taker_ls[-1].get("buySellRatio"))

        funding_rate: float | None = None
        if isinstance(premium, dict):
            funding_rate = self._to_float(premium.get("lastFundingRate"))

        if self.config.request_delay_ms > 0:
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
