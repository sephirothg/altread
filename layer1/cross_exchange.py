"""Pure-Python cross-exchange spot & perp-spot basis divergence monitor (0 LLM cost).

Tracks active external spot venues (Gate.io, Bitget, MEXC, KuCoin, plus optional
DEX pools via DexScreener and Binance Spot availability) alongside Binance USDT-M
Perpetual Futures so perp-only tokens cannot hide off-Binance spot distribution
behind a self-referential futures index or synthetic negative funding.

Design principles:
- Batch-fetches each exchange's full spot ticker table at most once per cache TTL
  (45s default), so monitoring dozens of coins costs only a handful of lightweight
  public REST calls per cycle.
- Filters out illiquid or suspended-deposit venues via minimum 24h volume and
  major-venue share checks (prevents thin zombie markets from causing false P0s).
- Computes volume-weighted external spot VWAP, top-volume lead spot price, worst
  major-venue discount, and rolling 1h spot-vs-perp velocity divergence.
- Uses step-watermarked alerts so escalating divergence fires promptly without
  repeating identically every minute, while keeping snapshot signals continuously
  updated for RiskScorer and cycle-stage classification.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from statistics import median
from typing import Any

from config.settings import CrossExchangeConfig, Layer1Thresholds
from config.watchlist import CoinConfig
from layer1.extensions import AnomalyRule, SignalProvider
from utils.models import AnomalyHit, MarketSnapshot

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class SpotVenueQuote:
    """Normalized spot price and 24h USD turnover for one venue."""

    venue: str
    price: float
    quote_volume_24h: float
    change_24h_pct: float | None = None
    is_binance: bool = False
    is_dex: bool = False
    liquidity_usd: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class CrossExchangeSpotClient(ABC):
    """Abstract client supplying spot quotes across external CEX & DEX venues."""

    @abstractmethod
    def fetch_spot_quotes(self, coin: CoinConfig) -> list[SpotVenueQuote]:
        """Return spot quotes for ``coin`` across available venues."""


class LiveCrossExchangeSpotClient(CrossExchangeSpotClient):
    """Pure-Python stdlib batch spot ticker client for Gate, Bitget, MEXC, KuCoin, Binance & DEX."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 8.0,
        cache_ttl_seconds: float = 120.0,
        dex_cache_ttl_seconds: float = 180.0,
        include_dex: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.cache_ttl_seconds = cache_ttl_seconds
        self.dex_cache_ttl_seconds = dex_cache_ttl_seconds
        self.include_dex = include_dex
        self._clock = clock
        self._batch_lock = threading.Lock()
        self._dex_batch_lock = threading.Lock()
        # venue_key -> (fetched_monotonic, {UPPER_SYMBOL: SpotVenueQuote})
        self._batch_cache: dict[str, tuple[float, dict[str, SpotVenueQuote]]] = {}
        # contract_lower -> (fetched_monotonic, SpotVenueQuote | None)
        self._dex_cache: dict[str, tuple[float, SpotVenueQuote | None]] = {}

    def _get_json(self, url: str) -> Any:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "altcoin-monitor-spot/0.1", "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def _load_gate(self) -> dict[str, SpotVenueQuote]:
        rows = self._get_json("https://api.gateio.ws/api/v4/spot/tickers")
        out: dict[str, SpotVenueQuote] = {}
        if not isinstance(rows, list):
            return out
        for row in rows:
            pair = str(row.get("currency_pair") or "").upper()
            if not pair.endswith("_USDT"):
                continue
            sym = pair[:-5]
            try:
                px = float(row.get("last") or 0.0)
                qv = float(row.get("quote_volume") or 0.0)
                chg = float(row["change_percentage"]) if row.get("change_percentage") not in (None, "") else None
            except (TypeError, ValueError):
                continue
            if px > 0:
                out[sym] = SpotVenueQuote(venue="Gate", price=px, quote_volume_24h=qv, change_24h_pct=chg)
        return out

    def _load_bitget(self) -> dict[str, SpotVenueQuote]:
        resp = self._get_json("https://api.bitget.com/api/v2/spot/market/tickers")
        rows = resp.get("data") if isinstance(resp, dict) else None
        out: dict[str, SpotVenueQuote] = {}
        if not isinstance(rows, list):
            return out
        for row in rows:
            pair = str(row.get("symbol") or "").upper()
            if not pair.endswith("USDT"):
                continue
            sym = pair[:-4]
            try:
                px = float(row.get("lastPr") or 0.0)
                qv = float(row.get("usdtVolume") or row.get("quoteVolume") or 0.0)
                chg_raw = row.get("change24h")
                chg = float(chg_raw) * 100.0 if chg_raw not in (None, "") else None
            except (TypeError, ValueError):
                continue
            if px > 0:
                out[sym] = SpotVenueQuote(venue="Bitget", price=px, quote_volume_24h=qv, change_24h_pct=chg)
        return out

    def _load_mexc(self) -> dict[str, SpotVenueQuote]:
        rows = self._get_json("https://api.mexc.com/api/v3/ticker/24hr")
        out: dict[str, SpotVenueQuote] = {}
        if not isinstance(rows, list):
            return out
        for row in rows:
            pair = str(row.get("symbol") or "").upper()
            if not pair.endswith("USDT"):
                continue
            sym = pair[:-4]
            try:
                px = float(row.get("lastPrice") or 0.0)
                qv = float(row.get("quoteVolume") or 0.0)
                chg_raw = row.get("priceChangePercent")
                chg = float(chg_raw) * 100.0 if chg_raw not in (None, "") else None
            except (TypeError, ValueError):
                continue
            if px > 0:
                out[sym] = SpotVenueQuote(venue="MEXC", price=px, quote_volume_24h=qv, change_24h_pct=chg)
        return out

    def _load_kucoin(self) -> dict[str, SpotVenueQuote]:
        resp = self._get_json("https://api.kucoin.com/api/v1/market/allTickers")
        rows = (resp.get("data") or {}).get("ticker") if isinstance(resp, dict) else None
        out: dict[str, SpotVenueQuote] = {}
        if not isinstance(rows, list):
            return out
        for row in rows:
            pair = str(row.get("symbol") or "").upper()
            if not pair.endswith("-USDT"):
                continue
            sym = pair[:-5]
            try:
                px = float(row.get("last") or 0.0)
                qv = float(row.get("volValue") or 0.0)
                chg_raw = row.get("changeRate")
                chg = float(chg_raw) * 100.0 if chg_raw not in (None, "") else None
            except (TypeError, ValueError):
                continue
            if px > 0:
                out[sym] = SpotVenueQuote(venue="KuCoin", price=px, quote_volume_24h=qv, change_24h_pct=chg)
        return out

    def _load_binance_spot(self) -> dict[str, SpotVenueQuote]:
        rows = self._get_json("https://api.binance.com/api/v3/ticker/24hr")
        out: dict[str, SpotVenueQuote] = {}
        if not isinstance(rows, list):
            return out
        for row in rows:
            pair = str(row.get("symbol") or "").upper()
            if not pair.endswith("USDT"):
                continue
            sym = pair[:-4]
            try:
                px = float(row.get("lastPrice") or 0.0)
                qv = float(row.get("quoteVolume") or 0.0)
                chg_raw = row.get("priceChangePercent")
                chg = float(chg_raw) if chg_raw not in (None, "") else None
            except (TypeError, ValueError):
                continue
            if px > 0:
                out[sym] = SpotVenueQuote(
                    venue="BinanceSpot",
                    price=px,
                    quote_volume_24h=qv,
                    change_24h_pct=chg,
                    is_binance=True,
                )
        return out

    @staticmethod
    def _select_best_dex_pair(pairs: Sequence[dict[str, Any]], chain: str) -> SpotVenueQuote | None:
        best: tuple[float, SpotVenueQuote] | None = None
        chain_norm = "bsc" if chain.lower() in {"bsc", "bnb"} else chain.lower()
        for p in pairs:
            if not isinstance(p, dict):
                continue
            p_chain = str(p.get("chainId") or "").lower()
            if chain_norm and p_chain and p_chain != chain_norm:
                continue
            px = float(p.get("priceUsd") or 0.0)
            vol24 = float((p.get("volume") or {}).get("h24") or 0.0)
            liq = float((p.get("liquidity") or {}).get("usd") or 0.0)
            if px <= 0 or liq < 30_000.0 or vol24 < 50_000.0:
                continue
            dex_id = str(p.get("dexId") or "DEX")
            label = f"{dex_id.capitalize()}({p_chain.upper()})"
            chg_h24 = (p.get("priceChange") or {}).get("h24")
            cand = SpotVenueQuote(
                venue=label,
                price=px,
                quote_volume_24h=vol24,
                change_24h_pct=float(chg_h24) if chg_h24 is not None else None,
                is_dex=True,
                liquidity_usd=liq,
            )
            if best is None or vol24 > best[0]:
                best = (vol24, cand)
        return best[1] if best is not None else None

    def prefetch_dex_quotes(self, coins: Sequence[CoinConfig]) -> None:
        """Batch-fetch stale DexScreener quotes (up to 30 contracts/request) with graceful fallback."""
        if not self.include_dex:
            return
        with self._dex_batch_lock:
            now = self._clock()
            stale_items: list[tuple[str, str, str]] = []  # (cache_key, chain, contract)
            seen_contracts: set[str] = set()
            for coin in coins:
                onchain_meta = coin.custom_metadata.get("onchain")
                if not isinstance(onchain_meta, dict):
                    continue
                chain = str(onchain_meta.get("chain") or "").strip().lower()
                contract = str(onchain_meta.get("contract") or "").strip()
                if not chain or not contract:
                    continue
                key = f"{chain}:{contract.lower()}"
                cached = self._dex_cache.get(key)
                if cached is not None and (now - cached[0]) < self.dex_cache_ttl_seconds:
                    continue
                if contract.lower() in seen_contracts:
                    continue
                seen_contracts.add(contract.lower())
                stale_items.append((key, chain, contract))

            if not stale_items:
                return

            # DexScreener accepts up to 30 comma-separated token addresses per call
            chunk_size = 30
            for idx in range(0, len(stale_items), chunk_size):
                chunk = stale_items[idx : idx + chunk_size]
                joined = ",".join(urllib.parse.quote(c) for _, _, c in chunk)
                try:
                    url = f"https://api.dexscreener.com/latest/dex/tokens/{joined}"
                    resp = self._get_json(url)
                    pairs = resp.get("pairs") if isinstance(resp, dict) else None
                    if not isinstance(pairs, list):
                        continue
                    by_token: dict[str, list[dict[str, Any]]] = {}
                    for p in pairs:
                        if not isinstance(p, dict):
                            continue
                        base_addr = str((p.get("baseToken") or {}).get("address") or "").strip().lower()
                        if base_addr:
                            by_token.setdefault(base_addr, []).append(p)
                    for key, chain, contract in chunk:
                        tok_pairs = by_token.get(contract.lower(), [])
                        self._dex_cache[key] = (now, self._select_best_dex_pair(tok_pairs, chain))
                except Exception as exc:
                    logger.debug("DexScreener batch fetch failed (falling back per-coin): %s", exc)

    def _fetch_dex_quote(self, chain: str, contract: str) -> SpotVenueQuote | None:
        key = f"{chain.lower()}:{contract.lower()}"
        now = self._clock()
        with self._dex_batch_lock:
            cached = self._dex_cache.get(key)
            if cached is not None and (now - cached[0]) < self.dex_cache_ttl_seconds:
                return cached[1]
        quote: SpotVenueQuote | None = None
        try:
            url = f"https://api.dexscreener.com/latest/dex/tokens/{urllib.parse.quote(contract)}"
            resp = self._get_json(url)
            pairs = resp.get("pairs") if isinstance(resp, dict) else None
            if isinstance(pairs, list):
                quote = self._select_best_dex_pair(pairs, chain)
        except Exception as exc:
            logger.debug("DexScreener spot quote failed for %s: %s", contract, exc)
            if cached is not None:
                return cached[1]
        with self._dex_batch_lock:
            self._dex_cache[key] = (now, quote)
        return quote

    def _ensure_batches_fresh(self) -> None:
        """Refresh any stale CEX batch tables in parallel (once per cache TTL across all coins)."""
        loaders = (
            ("binance_spot", self._load_binance_spot),
            ("gate", self._load_gate),
            ("bitget", self._load_bitget),
            ("mexc", self._load_mexc),
            ("kucoin", self._load_kucoin),
        )
        with self._batch_lock:
            now = self._clock()
            stale = [
                (k, fn)
                for k, fn in loaders
                if k not in self._batch_cache or (now - self._batch_cache[k][0]) >= self.cache_ttl_seconds
            ]
            if not stale:
                return

            def _fetch_one(item: tuple[str, Callable[[], dict[str, SpotVenueQuote]]]) -> tuple[str, dict[str, SpotVenueQuote] | None]:
                k, fn = item
                try:
                    return k, fn()
                except Exception as exc:
                    logger.debug("Cross-exchange batch fetch failed for %s: %s", k, exc)
                    return k, None

            with ThreadPoolExecutor(max_workers=len(stale)) as pool:
                for k, fresh in pool.map(_fetch_one, stale):
                    if fresh is not None:
                        self._batch_cache[k] = (now, fresh)
                    elif k not in self._batch_cache:
                        self._batch_cache[k] = (now, {})

    def fetch_spot_quotes(self, coin: CoinConfig) -> list[SpotVenueQuote]:
        sym = coin.symbol.strip().upper()
        quotes: list[SpotVenueQuote] = []
        self._ensure_batches_fresh()
        for key in ("binance_spot", "gate", "bitget", "mexc", "kucoin"):
            cached = self._batch_cache.get(key)
            if cached is not None:
                q = cached[1].get(sym)
                if q is not None:
                    quotes.append(q)

        if self.include_dex:
            onchain_meta = coin.custom_metadata.get("onchain")
            if isinstance(onchain_meta, dict):
                chain = str(onchain_meta.get("chain") or "").strip().lower()
                contract = str(onchain_meta.get("contract") or "").strip()
                if chain and contract:
                    dq = self._fetch_dex_quote(chain, contract)
                    if dq is not None:
                        quotes.append(dq)

        return quotes


def evaluate_cross_exchange_quotes(
    perp_price: float,
    quotes: Sequence[SpotVenueQuote],
    *,
    min_venue_vol_usd: float = 250_000.0,
    min_dex_vol_usd: float = 100_000.0,
    warn_premium_pct: float = 4.0,
    critical_premium_pct: float = 8.0,
    major_venue_min_share_pct: float = 15.0,
    major_venue_abs_vol_usd: float = 1_000_000.0,
) -> dict[str, Any]:
    """Pure function computing volume-filtered perp-vs-external-spot basis metrics."""
    if perp_price <= 0:
        return {"status": "unavailable"}

    bn_quote: SpotVenueQuote | None = None
    ext_active: list[SpotVenueQuote] = []
    for q in quotes:
        if q.price <= 0:
            continue
        if q.is_binance:
            bn_quote = q
            continue
        floor = min_dex_vol_usd if q.is_dex else min_venue_vol_usd
        if q.quote_volume_24h >= floor:
            ext_active.append(q)

    has_bn_spot = bn_quote is not None and bn_quote.quote_volume_24h >= 50_000.0
    bn_spot_px = bn_quote.price if bn_quote else None
    bn_spot_prem = round((perp_price / bn_spot_px - 1.0) * 100.0, 2) if (bn_spot_px and bn_spot_px > 0) else None

    if not ext_active:
        return {
            "status": "unavailable",
            "has_binance_spot": has_bn_spot,
            "binance_spot_price": bn_spot_px,
            "binance_spot_premium_pct": bn_spot_prem,
            "active_venues": [],
            "external_spot_vol_24h_usd": 0.0,
            "effective_premium_pct": 0.0,
        }

    ext_active.sort(key=lambda x: x.quote_volume_24h, reverse=True)
    total_ext_vol = sum(q.quote_volume_24h for q in ext_active)
    vwap_price = sum(q.price * q.quote_volume_24h for q in ext_active) / total_ext_vol
    vwap_prem = (perp_price / vwap_price - 1.0) * 100.0

    lead = ext_active[0]
    lead_share_pct = (lead.quote_volume_24h / total_ext_vol * 100.0) if total_ext_vol > 0 else 0.0
    lead_prem = (perp_price / lead.price - 1.0) * 100.0

    # Major venues exclude tiny frozen-deposit / zombie venues from distorting worst discount
    major_venues = [
        q
        for q in ext_active
        if (q.quote_volume_24h / total_ext_vol * 100.0) >= major_venue_min_share_pct
        or q.quote_volume_24h >= major_venue_abs_vol_usd
    ]
    if not major_venues:
        major_venues = [lead]

    worst_major = max(major_venues, key=lambda q: (perp_price / q.price - 1.0))
    worst_major_prem = (perp_price / worst_major.price - 1.0) * 100.0

    # Effective premium: if the #1 liquid lead venue accounts for >=40% of external spot
    # and >=$500k daily volume, take max(vwap, lead); otherwise stick to VWAP so one minor
    # exchange cannot trigger false alarms.
    if lead_share_pct >= 40.0 and lead.quote_volume_24h >= 500_000.0:
        effective_prem = max(vwap_prem, lead_prem)
    else:
        effective_prem = vwap_prem

    # If Binance Spot itself exists and is tightly aligned (<1.5% spread with high volume),
    # damp spurious noise from a thin external CEX unless external VWAP is deeply detached.
    if (
        has_bn_spot
        and bn_quote is not None
        and bn_quote.quote_volume_24h >= total_ext_vol * 2.0
        and bn_spot_prem is not None
        and abs(bn_spot_prem) < 1.5
        and effective_prem < critical_premium_pct
    ):
        effective_prem = bn_spot_prem

    if effective_prem >= critical_premium_pct or worst_major_prem >= max(critical_premium_pct * 1.5, 12.0):
        status = "critical"
    elif effective_prem >= warn_premium_pct:
        status = "warning"
    else:
        status = "normal"

    venues_payload = [
        {
            "venue": q.venue,
            "price": round(q.price, 8),
            "quote_vol_24h": round(q.quote_volume_24h, 2),
            "premium_pct": round((perp_price / q.price - 1.0) * 100.0, 2),
            "share_pct": round(q.quote_volume_24h / total_ext_vol * 100.0, 1),
            "is_dex": q.is_dex,
        }
        for q in ext_active[:5]
    ]

    return {
        "status": status,
        "has_binance_spot": has_bn_spot,
        "binance_spot_price": round(bn_spot_px, 8) if bn_spot_px else None,
        "binance_spot_premium_pct": bn_spot_prem,
        "active_venues": venues_payload,
        "external_spot_vol_24h_usd": round(total_ext_vol, 2),
        "lead_venue": lead.venue,
        "lead_price": round(lead.price, 8),
        "lead_premium_pct": round(lead_prem, 2),
        "lead_share_pct": round(lead_share_pct, 1),
        "vwap_price": round(vwap_price, 8),
        "vwap_premium_pct": round(vwap_prem, 2),
        "worst_major_venue": worst_major.venue,
        "worst_major_price": round(worst_major.price, 8),
        "worst_major_premium_pct": round(worst_major_prem, 2),
        "effective_premium_pct": round(effective_prem, 2),
    }


class CrossExchangeSignalProvider(SignalProvider):
    """Layer 1 SignalProvider injecting ``cross_exchange_spot`` into ``snapshot.extra_signals``."""

    def __init__(
        self,
        config: CrossExchangeConfig,
        client: CrossExchangeSpotClient | None = None,
        *,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.client = client or LiveCrossExchangeSpotClient(
            timeout_seconds=config.timeout_seconds,
            cache_ttl_seconds=config.cache_ttl_seconds,
            include_dex=config.include_dex,
        )
        self._now_fn = now_fn
        # symbol -> deque of (ts_sec, perp_price, ref_spot_price) over last ~75 min
        self._price_history: dict[str, deque[tuple[float, float, float]]] = {}
        # Shadow 14-day observation buffers (never directly trigger P0):
        # symbol -> deque of (ts_sec, spot_to_perp_vol_ratio) downsampled every 5m up to 7d
        self._shadow_vol_ratios: dict[str, deque[tuple[float, float]]] = {}
        # symbol -> deque of (ts_sec, effective_premium_pct) over last 65m
        self._shadow_discount_hist: dict[str, deque[tuple[float, float]]] = {}

    @property
    def name(self) -> str:
        return "cross_exchange_spot"

    def prepare_cycle(self, coins: Sequence[CoinConfig]) -> None:
        """Warm CEX batch caches and DexScreener multi-contract batch before per-coin polling."""
        if not self.config.enabled:
            return
        if isinstance(self.client, LiveCrossExchangeSpotClient):
            self.client._ensure_batches_fresh()
            self.client.prefetch_dex_quotes(coins)

    def collect(
        self,
        coin: CoinConfig,
        snapshot: MarketSnapshot,
        history: Sequence[MarketSnapshot],
    ) -> dict[str, Any]:
        if not self.config.enabled or snapshot.price <= 0:
            return {}

        quotes = self.client.fetch_spot_quotes(coin)
        payload = evaluate_cross_exchange_quotes(
            snapshot.price,
            quotes,
            min_venue_vol_usd=self.config.min_venue_vol_usd,
            min_dex_vol_usd=self.config.min_dex_vol_usd,
            warn_premium_pct=self.config.warn_premium_pct,
            critical_premium_pct=self.config.critical_premium_pct,
        )

        # Shadow 14-day observation telemetry (logged only; does NOT alter status or trigger P0)
        now_s = snapshot.timestamp.timestamp() if snapshot.timestamp else self._now_fn()
        ext_vol = float(payload.get("external_spot_vol_24h_usd") or 0.0)
        perp_vol = float(snapshot.quote_volume_24h or 0.0)
        eff_prem_now = float(payload.get("effective_premium_pct") or 0.0)

        vol_ratio: float | None = None
        vol_baseline: float | None = None
        vol_mult: float | None = None
        if ext_vol > 0 and perp_vol > 0:
            vol_ratio = round(ext_vol / perp_vol, 4)
            vbuf = self._shadow_vol_ratios.setdefault(coin.symbol, deque(maxlen=2016))
            if not vbuf or (now_s - vbuf[-1][0]) >= 300.0:
                vbuf.append((now_s, vol_ratio))
            cutoff_7d = now_s - 7 * 86400.0
            while len(vbuf) > 2 and vbuf[0][0] < cutoff_7d:
                vbuf.popleft()
            if vbuf:
                vol_baseline = round(float(median(item[1] for item in vbuf)), 4)
                if vol_baseline > 0:
                    vol_mult = round(vol_ratio / vol_baseline, 2)

        # Rolling 60m count of minutes with effective_premium_pct >= 5.0%
        dbuf = self._shadow_discount_hist.setdefault(coin.symbol, deque(maxlen=120))
        dbuf.append((now_s, eff_prem_now))
        cutoff_60m = now_s - 3600.0
        while len(dbuf) > 2 and dbuf[0][0] < cutoff_60m - 300.0:
            dbuf.popleft()
        ge5_minutes = 0.0
        in_win = [(ts, prem) for ts, prem in dbuf if ts >= cutoff_60m]
        if len(in_win) == 1:
            if in_win[0][1] >= 5.0:
                ge5_minutes = 1.0
        elif len(in_win) >= 2:
            for idx in range(1, len(in_win)):
                dt_min = max(0.0, min(10.0, (in_win[idx][0] - in_win[idx - 1][0]) / 60.0))
                if in_win[idx][1] >= 5.0 and in_win[idx - 1][1] >= 5.0:
                    ge5_minutes += dt_min
                elif in_win[idx][1] >= 5.0:
                    ge5_minutes += min(1.0, dt_min)
        ge5_minutes = round(min(60.0, ge5_minutes), 1)

        payload["shadow_signals"] = {
            "spot_to_perp_vol_ratio": vol_ratio,
            "spot_to_perp_vol_ratio_baseline": vol_baseline,
            "spot_to_perp_vol_mult": vol_mult,
            "spot_vol_surge_2x_shadow": bool(vol_mult is not None and vol_mult >= 2.0),
            "discount_ge5_minutes_60m": ge5_minutes,
            "sustained_discount_45m_60m_shadow": ge5_minutes >= 45.0,
        }

        # Rolling 1h velocity divergence (external spot dropping while Binance perp holds up)
        ref_spot = payload.get("vwap_price")
        if ref_spot and float(ref_spot) > 0:
            buf = self._price_history.setdefault(coin.symbol, deque(maxlen=90))
            buf.append((now_s, snapshot.price, float(ref_spot)))
            cutoff_old = now_s - 4500.0
            while len(buf) > 2 and buf[0][0] < cutoff_old:
                buf.popleft()

            # Pick oldest sample within 15..75 minutes ago (prefer ~60m)
            ref_sample: tuple[float, float, float] | None = None
            target_ts = now_s - 3600.0
            for item in buf:
                if (now_s - item[0]) >= 900.0:
                    if ref_sample is None or abs(item[0] - target_ts) < abs(ref_sample[0] - target_ts):
                        ref_sample = item
            if ref_sample is not None and ref_sample[1] > 0 and ref_sample[2] > 0:
                perp_chg = (snapshot.price / ref_sample[1] - 1.0) * 100.0
                spot_chg = (float(ref_spot) / ref_sample[2] - 1.0) * 100.0
                div_pct = perp_chg - spot_chg
                payload["perp_chg_1h_pct"] = round(perp_chg, 2)
                payload["spot_chg_1h_pct"] = round(spot_chg, 2)
                payload["spot_perp_1h_divergence_pct"] = round(div_pct, 2)
                if spot_chg <= -6.0 and div_pct >= 5.0:
                    payload["status"] = "critical"

        return payload


class CrossExchangeSpotDivergenceRule(AnomalyRule):
    """Detects external-spot distribution diverging below Binance perp price."""

    def __init__(
        self,
        config: CrossExchangeConfig,
        *,
        step_pct: float = 4.0,
    ) -> None:
        self.config = config
        self.step_pct = step_pct
        self._last_alerted_prem: dict[tuple[str, str], float] = {}

    @property
    def name(self) -> str:
        return "cross_exchange_spot_divergence"

    def _crossed_step(self, symbol: str, level: str, current_val: float, floor_val: float) -> bool:
        prev = self._last_alerted_prem.get((symbol, level), 0.0)
        if current_val < floor_val * 0.6:
            self._last_alerted_prem[(symbol, level)] = 0.0
            return False
        if prev == 0.0 or (current_val - prev) >= self.step_pct:
            self._last_alerted_prem[(symbol, level)] = current_val
            return True
        return False

    def evaluate(
        self,
        snapshot: MarketSnapshot,
        history: Sequence[MarketSnapshot],
        thresholds: Layer1Thresholds,
        coin: CoinConfig,
    ) -> AnomalyHit | None:
        cx = snapshot.extra_signals.get("cross_exchange_spot")
        if not isinstance(cx, dict) or cx.get("status") == "unavailable":
            return None

        eff_prem = float(cx.get("effective_premium_pct") or 0.0)
        worst_prem = float(cx.get("worst_major_premium_pct") or 0.0)
        lead_venue = str(cx.get("lead_venue") or "ExternalSpot")
        lead_px = float(cx.get("lead_price") or 0.0)
        worst_venue = str(cx.get("worst_major_venue") or lead_venue)
        worst_px = float(cx.get("worst_major_price") or lead_px)
        spot_1h = cx.get("spot_chg_1h_pct")
        div_1h = cx.get("spot_perp_1h_divergence_pct")
        ext_vol = float(cx.get("external_spot_vol_24h_usd") or 0.0)

        crit_floor = self.config.critical_premium_pct
        warn_floor = self.config.warn_premium_pct

        # Priority 1: Critical external-spot selloff / severe perp premium
        velocity_dump = (
            spot_1h is not None
            and div_1h is not None
            and float(spot_1h) <= -6.0
            and float(div_1h) >= 5.0
        )
        major_detached = worst_prem >= max(crit_floor * 1.5, 12.0)
        if eff_prem >= crit_floor or major_detached or velocity_dump:
            metric_val = max(eff_prem, worst_prem if major_detached else 0.0, float(div_1h or 0.0) if velocity_dump else 0.0)
            if self._crossed_step(coin.symbol, "critical", metric_val, crit_floor):
                ref_venue = worst_venue if (major_detached and worst_prem > eff_prem) else lead_venue
                ref_px = worst_px if (major_detached and worst_prem > eff_prem) else lead_px
                return AnomalyHit(
                    rule_name="cross_exchange_spot_dump",
                    metric="perp_vs_external_spot_premium_pct",
                    current_value=round(metric_val, 2),
                    baseline_value=0.0,
                    threshold=crit_floor,
                    severity="high",
                    description=(
                        f"Cross-exchange spot dump: Binance perp ${snapshot.price:.6g} trades "
                        f"+{eff_prem:.1f}% above external spot VWAP "
                        f"({ref_venue} ${ref_px:.6g}, ext 24h vol ~${ext_vol / 1e6:.2f}M)"
                    ),
                    metadata={
                        "effective_premium_pct": eff_prem,
                        "lead_venue": lead_venue,
                        "lead_price": lead_px,
                        "worst_major_venue": worst_venue,
                        "worst_major_price": worst_px,
                        "worst_major_premium_pct": worst_prem,
                        "external_spot_vol_24h_usd": ext_vol,
                        "spot_chg_1h_pct": spot_1h,
                        "spot_perp_1h_divergence_pct": div_1h,
                        "has_binance_spot": bool(cx.get("has_binance_spot")),
                    },
                )
            return None

        # Priority 2: Early warning basis divergence
        if eff_prem >= warn_floor and self._crossed_step(coin.symbol, "warning", eff_prem, warn_floor):
            return AnomalyHit(
                rule_name="cross_exchange_spot_divergence",
                metric="perp_vs_external_spot_premium_pct",
                current_value=round(eff_prem, 2),
                baseline_value=0.0,
                threshold=warn_floor,
                severity="medium",
                description=(
                    f"Cross-exchange basis divergence: Binance perp ${snapshot.price:.6g} is "
                    f"+{eff_prem:.1f}% above external spot ({lead_venue} ${lead_px:.6g})"
                ),
                metadata={
                    "effective_premium_pct": eff_prem,
                    "lead_venue": lead_venue,
                    "lead_price": lead_px,
                    "external_spot_vol_24h_usd": ext_vol,
                    "has_binance_spot": bool(cx.get("has_binance_spot")),
                },
            )

        return None
