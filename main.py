"""CLI entrypoint wiring the 3-layer altcoin monitoring system."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

from config.settings import AppConfig, load_config
from config.watchlist import add_coin, load_watchlist, remove_coin
from layer1 import (
    BinanceFuturesClient,
    Layer1HookRegistry,
    Layer1Poller,
    LiquidationStream,
    MockMarketDataClient,
)
from layer1.cycle_stage import LiveCycleDataClient
from utils.cross_exchange_hooks import build_cross_exchange_hook_bundle
from utils.microstructure_hooks import build_microstructure_hook_bundle
from utils.onchain_hooks import build_onchain_hook_bundle
from layer2 import (
    DryRunOllamaClient,
    Layer2Analyzer,
    Layer2HookRegistry,
    OllamaClient,
    build_placeholder_sources,
)
from layer3 import Layer3AlertManager, PaperTradingSimulator, SimulatedTrade, TelegramOnDemandBot
from utils.logging_config import setup_logging
from utils.extension_hooks import CoinMetadataContextHook
from utils.pipeline import MonitorPipeline

logger = logging.getLogger(__name__)


def build_runtime(
    config: AppConfig,
    *,
    use_mock: bool = False,
    simulate_spike: str | None = None,
    layer1_hooks: Layer1HookRegistry | None = None,
    layer2_hooks: Layer2HookRegistry | None = None,
    async_dispatch: bool = False,
) -> tuple[Layer1Poller, MonitorPipeline]:
    """Construct Layer 1, Layer 2, Layer 3, and connect them via MonitorPipeline."""
    l1_hooks = layer1_hooks or Layer1HookRegistry()
    l2_hooks = layer2_hooks or Layer2HookRegistry()
    # Passive hook: surfaces per-coin custom_metadata to Layer 2 only if configured.
    l2_hooks.register_context_source(CoinMetadataContextHook())
    # Pure-Python on-chain, cross-exchange spot & microstructure signal extensions (0 cloud token, live mode only).
    shared_cycle_client: LiveCycleDataClient | None = None
    if not use_mock:
        shared_cycle_client = LiveCycleDataClient(
            base_url=config.binance.base_url,
            timeout_seconds=config.binance.timeout_seconds,
        )
        if config.onchain.enabled:
            build_onchain_hook_bundle(config.onchain).register_into(l1_hooks, l2_hooks)
        if config.cross_exchange.enabled:
            build_cross_exchange_hook_bundle(config.cross_exchange).register_into(l1_hooks, l2_hooks)
        build_microstructure_hook_bundle(
            binance_base_url=config.binance.base_url,
            timeout_seconds=config.binance.timeout_seconds,
            cycle_client=shared_cycle_client,
        ).register_into(l1_hooks, l2_hooks)

    liq_stream: LiquidationStream | None = None
    if not use_mock:
        liq_stream = LiquidationStream(window_minutes=5)
        liq_stream.start()

    market_client = (
        MockMarketDataClient(spike_symbol=simulate_spike)
        if use_mock
        else BinanceFuturesClient(
            config.binance,
            liquidation_stream=liq_stream,
            daily_context_provider=shared_cycle_client,
        )
    )
    llm_client = DryRunOllamaClient() if use_mock else OllamaClient(config.layer2)

    layer2 = Layer2Analyzer(
        config.layer2,
        llm_client=llm_client,
        sources=build_placeholder_sources() if use_mock else None,
        hooks=l2_hooks,
    )
    layer3 = Layer3AlertManager(
        config.layer3,
        dry_run=config.dry_run,
    )
    pipeline = MonitorPipeline(
        layer2_handler=layer2,
        layer3_manager=layer3,
        async_dispatch=async_dispatch,
    )

    paper_sim: PaperTradingSimulator | None = None
    if not use_mock and config.layer3.paper_trading_enabled:
        def _notify_paper_trade(trade: SimulatedTrade) -> None:
            if config.dry_run or layer3.telegram_channel is None:
                return
            # Respect Beijing quiet hours for non-urgent fills (always allow EXIT escapes)
            if trade.action != "EXIT" and layer3.is_quiet_hours():
                return
            icon = "🟢" if trade.action.startswith("ADD") else ("🚨" if trade.action == "EXIT" else "🟡")
            pnl_s = f"\n• 本笔实现盈亏：{trade.realized_pnl_usd:+,.0f}U" if trade.realized_pnl_usd else ""
            msg = (
                f"{icon} 【1x 模拟实盘 · {trade.symbol} {trade.action}】\n"
                f"• 成交：${trade.notional_usd:,.0f} @ ${trade.price:.6g}（手续费 ${trade.fee_usd:,.1f}）{pnl_s}\n"
                f"• 理由：{trade.reason_zh}\n"
                f"• 调仓后净值：${trade.nav_after_usd:,.0f} ｜ 可用现金：${trade.cash_after_usd:,.0f}（发 /sim 看完整账本）"
            )
            layer3.telegram_channel.send(trade.symbol, msg)

        paper_sim = PaperTradingSimulator(
            initial_per_coin_usd=50_000.0,
            initial_cash_usd=600_000.0,
            on_trade=_notify_paper_trade,
        )

    poller = Layer1Poller(
        config=config.layer1,
        market_client=market_client,
        watchlist_path=config.watchlist_path,
        hooks=l1_hooks,
        on_trigger=pipeline.handle_trigger,
        on_snapshot=paper_sim.on_snapshot if paper_sim is not None else None,
        dry_run=config.dry_run,
    )
    poller.paper_trader = paper_sim  # type: ignore[attr-defined]
    poller.cycle_client = shared_cycle_client  # type: ignore[attr-defined]
    return poller, pipeline


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="3-Layer Altcoin Perpetual Futures Monitor (Binance -> Ollama -> Telegram)"
    )
    parser.add_argument("--env", default=".env", help="Path to .env file (default: .env)")
    parser.add_argument("--watchlist", default=None, help="Override path to coins.json")
    parser.add_argument("--dry-run", action="store_true", help="Force dry-run mode (no live alerts)")
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Use deterministic mock market data and stub Ollama client",
    )
    parser.add_argument(
        "--simulate-spike",
        default=None,
        metavar="SYMBOL",
        help="In --mock mode, inject an anomaly spike for SYMBOL on cycle 2+",
    )
    parser.add_argument("--once", action="store_true", help="Run a single polling cycle and exit")
    parser.add_argument(
        "--cycles",
        type=int,
        default=None,
        help="Run a fixed number of polling cycles and exit",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=None,
        help="Override Layer 1 poll interval in seconds",
    )
    parser.add_argument("--list-coins", action="store_true", help="List enabled coins and exit")
    parser.add_argument("--add-coin", metavar="SYMBOL", help="Add a coin to watchlist and exit")
    parser.add_argument(
        "--remove-coin", metavar="SYMBOL", help="Remove a coin from watchlist and exit"
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    config = load_config(args.env)

    if args.watchlist:
        config.watchlist_path = Path(args.watchlist)
    if args.dry_run:
        config.dry_run = True
    if args.interval is not None:
        config.layer1.poll_interval_seconds = max(0, args.interval)

    if args.add_coin:
        coin = add_coin(config.watchlist_path, args.add_coin)
        print(f"Added coin: {coin.symbol} ({coin.binance_symbol}) -> {config.watchlist_path}")
        return 0

    if args.remove_coin:
        removed = remove_coin(config.watchlist_path, args.remove_coin)
        print(
            f"Removed coin: {args.remove_coin.upper()}"
            if removed
            else f"Coin not found: {args.remove_coin.upper()}"
        )
        return 0

    if args.list_coins:
        coins = load_watchlist(config.watchlist_path, enabled_only=False)
        for coin in coins:
            status = "enabled" if coin.enabled else "disabled"
            print(f"- {coin.symbol:<8} ({coin.binance_symbol:<12}) [{status}] tags={coin.tags}")
        return 0

    setup_logging(level=config.logging.level, log_file=config.logging.log_file)
    logger.info(
        "Initialized monitor | env=%s | dry_run=%s | mock=%s | watchlist=%s",
        config.app_env,
        config.dry_run,
        args.mock,
        config.watchlist_path,
    )

    use_async = (not args.mock) and (not args.once) and (args.cycles is None)
    poller, pipeline = build_runtime(
        config,
        use_mock=args.mock,
        simulate_spike=args.simulate_spike,
        async_dispatch=use_async,
    )

    tg_bot: TelegramOnDemandBot | None = None
    if (
        not args.mock
        and not args.once
        and config.layer3.telegram_enabled
        and config.layer3.telegram_polling_enabled
        and pipeline.layer3_manager.telegram_channel is not None
    ):
        tg_bot = TelegramOnDemandBot(
            config=config.layer3,
            channel=pipeline.layer3_manager.telegram_channel,
            poller=poller,
            alert_manager=pipeline.layer3_manager,
            paper_trader=getattr(poller, "paper_trader", None),
            cycle_client=getattr(poller, "cycle_client", None),
        )
        tg_bot.start()

    max_cycles = 1 if args.once else args.cycles
    try:
        poller.run_forever(max_cycles=max_cycles)
    finally:
        if tg_bot is not None:
            tg_bot.stop()
        poller.flush_providers()
        pipeline.close(wait=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
