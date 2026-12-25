"""Read-only live environment verification for Binance futures symbols and local Ollama."""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.settings import load_config
from config.watchlist import load_watchlist
from layer1.binance_client import BinanceFuturesClient, MarketDataError


def check_binance_exchange_info(base_url: str, watchlist_symbols: list[tuple[str, str]]) -> None:
    print(f"\n[1/3] Checking Binance USDT-M Futures contracts at {base_url} ...")
    url = f"{base_url.rstrip('/')}/fapi/v1/exchangeInfo"
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            info = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        print(f"  ERROR: Could not fetch exchangeInfo: {exc}")
        return

    all_symbols = {
        s["symbol"]: s.get("status", "UNKNOWN")
        for s in info.get("symbols", [])
        if isinstance(s, dict) and "symbol" in s
    }
    print(f"  Loaded {len(all_symbols)} Binance futures symbols.")

    for sym, binance_sym in watchlist_symbols:
        status = all_symbols.get(binance_sym)
        if status:
            print(f"  OK   {sym:<8} -> {binance_sym:<14} (status={status})")
        else:
            candidates = [
                k for k in sorted(all_symbols) if sym in k and k.endswith("USDT")
            ][:6]
            print(
                f"  MISS {sym:<8} -> {binance_sym:<14} NOT FOUND | "
                f"similar USDT contracts: {candidates or 'none'}"
            )


def check_live_snapshot(config, coins) -> None:
    print("\n[2/3] Running single live Layer 1 snapshot fetch (read-only) ...")
    client = BinanceFuturesClient(config.binance)
    for coin in coins:
        try:
            snap = client.fetch_snapshot(coin)
            print(
                f"  OK   {coin.symbol:<8} ({coin.binance_symbol}) | "
                f"price={snap.price:.6g} | oi={snap.open_interest:,.2f} | "
                f"ivol={snap.interval_volume} | ls={snap.long_short_ratio} | "
                f"top_ls={snap.top_trader_long_short_ratio} | taker={snap.taker_buy_sell_ratio}"
            )
        except MarketDataError as exc:
            print(f"  WARN {coin.symbol:<8} ({coin.binance_symbol}) | {exc}")


def check_ollama(base_url: str, configured_model: str) -> None:
    print(f"\n[3/3] Checking local Ollama at {base_url} ...")
    url = f"{base_url.rstrip('/')}/api/tags"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        models = [m.get("name", "") for m in payload.get("models", []) if isinstance(m, dict)]
        print(f"  OK   Ollama reachable. Installed models ({len(models)}): {models}")
        if configured_model in models:
            print(f"  OK   Configured OLLAMA_MODEL='{configured_model}' is installed.")
        else:
            print(
                f"  WARN Configured OLLAMA_MODEL='{configured_model}' not found in installed list. "
                "Update OLLAMA_MODEL in .env or run `ollama pull`."
            )
    except Exception as exc:
        print(f"  WARN Ollama not reachable at {url}: {exc}")


def main() -> int:
    config = load_config(".env")
    coins = load_watchlist(config.watchlist_path)
    check_binance_exchange_info(
        config.binance.base_url,
        [(c.symbol, c.binance_symbol) for c in coins],
    )
    check_live_snapshot(config, coins)
    check_ollama(config.layer2.ollama_base_url, config.layer2.ollama_model)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
