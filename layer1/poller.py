"""Layer 1 polling loop: pure Python, zero LLM, config-driven watchlist."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from config.settings import Layer1Config
from config.watchlist import CoinConfig, load_watchlist
from layer1.binance_client import MarketDataClient, MarketDataError
from layer1.detector import AnomalyDetector
from layer1.extensions import Layer1HookRegistry
from utils.models import TriggerEvent

logger = logging.getLogger(__name__)

TriggerCallback = Callable[[TriggerEvent], Any]
SnapshotCallback = Callable[[CoinConfig, Any, TriggerEvent | None], Any]
WatchlistLoader = Callable[[], list[CoinConfig]]


class Layer1Poller:
    """Polls Binance perpetual futures every N seconds and emits TriggerEvents.

    Layer 1 has zero LLM dependencies. It delegates any detected anomaly to a
    downstream callback (typically Layer 2 -> Layer 3) via ``TriggerEvent``.
    """

    def __init__(
        self,
        config: Layer1Config,
        market_client: MarketDataClient,
        *,
        watchlist_path: str | Path | None = None,
        watchlist_loader: WatchlistLoader | None = None,
        detector: AnomalyDetector | None = None,
        hooks: Layer1HookRegistry | None = None,
        on_trigger: TriggerCallback | None = None,
        on_snapshot: SnapshotCallback | None = None,
        dry_run: bool = False,
    ) -> None:
        if watchlist_loader is None and watchlist_path is None:
            raise ValueError("Either watchlist_path or watchlist_loader must be provided")

        self.config = config
        self.market_client = market_client
        self._watchlist_loader: WatchlistLoader = (
            watchlist_loader
            if watchlist_loader is not None
            else (lambda: load_watchlist(watchlist_path))  # type: ignore[arg-type]
        )
        self.hooks = hooks or Layer1HookRegistry()
        self.detector = detector or AnomalyDetector(config)
        for custom_rule in self.hooks.custom_rules:
            if custom_rule not in self.detector.rules:
                self.detector.add_rule(custom_rule)
        self.on_trigger = on_trigger
        self.on_snapshot = on_snapshot
        self.dry_run = dry_run

    def _run_signal_providers(self, coin: CoinConfig, snapshot: Any) -> None:
        history = self.detector.get_history(coin.symbol)
        for provider in self.hooks.signal_providers:
            try:
                signals = provider.collect(coin, snapshot, history)
            except Exception:
                logger.exception(
                    "Layer 1 signal provider '%s' failed for %s", provider.name, coin.symbol
                )
                continue
            if signals:
                snapshot.extra_signals[provider.name] = signals

    def poll_once(self) -> list[TriggerEvent]:
        """Run one complete polling pass over all enabled coins."""
        coins = self._watchlist_loader()
        if not coins:
            logger.warning("Layer 1 watchlist is empty; nothing to poll")
            return []

        logger.info(
            "Layer 1 poll cycle starting (%d coin(s)%s)",
            len(coins),
            ", DRY-RUN" if self.dry_run else "",
        )
        # Allow providers to batch-prefetch shared tables (e.g. CEX spot & DexScreener) once per cycle
        for provider in self.hooks.signal_providers:
            prepare_fn = getattr(provider, "prepare_cycle", None)
            if callable(prepare_fn):
                try:
                    prepare_fn(coins)
                except Exception:
                    logger.debug("Signal provider '%s' prepare_cycle failed", provider.name, exc_info=True)
        triggers: list[TriggerEvent] = []

        def _fetch_coin(coin: CoinConfig) -> tuple[CoinConfig, Any | None]:
            try:
                snap = self.market_client.fetch_snapshot(coin)
            except MarketDataError as exc:
                logger.warning("Skipping %s (%s): %s", coin.symbol, coin.binance_symbol, exc)
                return coin, None
            except Exception:
                logger.exception("Unexpected error fetching %s", coin.symbol)
                return coin, None
            self._run_signal_providers(coin, snap)
            return coin, snap

        if len(coins) > 1:
            with ThreadPoolExecutor(max_workers=min(3, len(coins))) as pool:
                fetched_pairs = list(pool.map(_fetch_coin, coins))
        else:
            fetched_pairs = [_fetch_coin(c) for c in coins]

        for coin, snapshot in fetched_pairs:
            if snapshot is None:
                continue

            logger.info(
                "L1 %s | price=%.6g | ivol=%s | oi=%.2f | ls=%s | top_ls=%s | taker=%s",
                coin.symbol,
                snapshot.price,
                f"{snapshot.interval_volume:,.0f}" if snapshot.interval_volume is not None else "n/a",
                snapshot.open_interest,
                f"{snapshot.long_short_ratio:.3f}" if snapshot.long_short_ratio is not None else "n/a",
                (
                    f"{snapshot.top_trader_long_short_ratio:.3f}"
                    if snapshot.top_trader_long_short_ratio is not None
                    else "n/a"
                ),
                f"{snapshot.taker_buy_sell_ratio:.3f}" if snapshot.taker_buy_sell_ratio is not None else "n/a",
            )

            event = self.detector.evaluate(coin, snapshot)
            if self.on_snapshot is not None:
                try:
                    self.on_snapshot(coin, snapshot, event)
                except Exception:
                    logger.exception(
                        "Snapshot callback failed for %s",
                        coin.symbol,
                    )
            if event is None:
                continue

            triggers.append(event)
            logger.warning(
                "L1 TRIGGER [%s] %s (%d anomalies): %s",
                event.event_id,
                event.symbol,
                len(event.anomalies),
                " ; ".join(event.reasons),
            )

            if self.on_trigger is not None:
                try:
                    self.on_trigger(event)
                except Exception:
                    logger.exception(
                        "Downstream trigger handler failed for event %s (%s)",
                        event.event_id,
                        event.symbol,
                    )

        return triggers

    def run_forever(self, *, max_cycles: int | None = None) -> None:
        """Continuously poll every ``poll_interval_seconds`` until interrupted."""
        cycle = 0
        logger.info(
            "Starting Layer 1 poller (interval=%ds, dry_run=%s)",
            self.config.poll_interval_seconds,
            self.dry_run,
        )
        try:
            while max_cycles is None or cycle < max_cycles:
                cycle += 1
                started = time.monotonic()
                self.poll_once()
                if max_cycles is not None and cycle >= max_cycles:
                    break
                elapsed = time.monotonic() - started
                sleep_for = max(0.0, self.config.poll_interval_seconds - elapsed)
                if sleep_for > 0:
                    time.sleep(sleep_for)
        except KeyboardInterrupt:
            logger.info("Layer 1 poller stopped by user")
        finally:
            self.flush_providers()

    def flush_providers(self) -> None:
        """Flush any deferred provider persistence (e.g. throttled on-chain ledger)."""
        for provider in self.hooks.signal_providers:
            flush_fn = getattr(provider, "flush_ledger", None)
            if callable(flush_fn):
                try:
                    flush_fn()
                except Exception:
                    logger.debug("Failed to flush provider '%s'", provider.name, exc_info=True)
