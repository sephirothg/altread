"""Config-driven watchlist loader and management helpers.

Designed to scale cleanly from a handful of coins to dozens or hundreds
without changing any detection logic.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class CoinConfig:
    """Configuration for a single monitored perpetual futures coin."""

    symbol: str
    binance_symbol: str
    enabled: bool = True
    tags: list[str] = field(default_factory=list)
    threshold_overrides: dict[str, float] = field(default_factory=dict)
    custom_metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "binance_symbol": self.binance_symbol,
            "enabled": self.enabled,
            "tags": list(self.tags),
            "threshold_overrides": dict(self.threshold_overrides),
            "custom_metadata": dict(self.custom_metadata),
        }


def normalize_coin_entry(entry: str | dict[str, Any], default_quote: str = "USDT") -> CoinConfig:
    """Normalize either a shorthand symbol string or a full coin dict."""
    quote = default_quote.upper()
    if isinstance(entry, str):
        clean_symbol = entry.strip().upper()
        if not clean_symbol:
            raise ValueError("Coin symbol cannot be empty")
        binance_symbol = (
            clean_symbol if clean_symbol.endswith(quote) else f"{clean_symbol}{quote}"
        )
        base_symbol = (
            clean_symbol[: -len(quote)]
            if clean_symbol.endswith(quote) and len(clean_symbol) > len(quote)
            else clean_symbol
        )
        return CoinConfig(symbol=base_symbol, binance_symbol=binance_symbol)

    if not isinstance(entry, dict):
        raise TypeError(f"Unsupported coin config entry type: {type(entry).__name__}")

    raw_symbol = str(entry.get("symbol", "")).strip().upper()
    if not raw_symbol:
        raise ValueError("Coin config dict must include a non-empty 'symbol'")

    raw_binance = str(entry.get("binance_symbol", "")).strip().upper()
    binance_symbol = raw_binance or (
        raw_symbol if raw_symbol.endswith(quote) else f"{raw_symbol}{quote}"
    )

    overrides_raw = entry.get("threshold_overrides") or {}
    threshold_overrides = {str(k): float(v) for k, v in overrides_raw.items()}

    return CoinConfig(
        symbol=raw_symbol,
        binance_symbol=binance_symbol,
        enabled=bool(entry.get("enabled", True)),
        tags=[str(tag) for tag in entry.get("tags", [])],
        threshold_overrides=threshold_overrides,
        custom_metadata=dict(entry.get("custom_metadata") or {}),
    )


def load_watchlist(
    watchlist_path: str | Path,
    *,
    enabled_only: bool = True,
) -> list[CoinConfig]:
    """Load coin configurations from a JSON watchlist file."""
    path = Path(watchlist_path)
    if not path.is_file():
        raise FileNotFoundError(f"Watchlist file not found: {path}")

    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, list):
        default_quote = "USDT"
        raw_coins = payload
    elif isinstance(payload, dict):
        default_quote = str(payload.get("default_quote", "USDT")).upper()
        raw_coins = payload.get("coins", [])
    else:
        raise ValueError("Watchlist JSON must be an object with 'coins' or a list of coins")

    seen: set[str] = set()
    coins: list[CoinConfig] = []
    for entry in raw_coins:
        coin = normalize_coin_entry(entry, default_quote=default_quote)
        if coin.symbol in seen:
            continue
        seen.add(coin.symbol)
        if enabled_only and not coin.enabled:
            continue
        coins.append(coin)
    return coins


def save_watchlist(
    watchlist_path: str | Path,
    coins: list[CoinConfig],
    *,
    default_quote: str = "USDT",
) -> None:
    """Persist coin configurations back to disk in canonical JSON format."""
    path = Path(watchlist_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "default_quote": default_quote.upper(),
        "coins": [coin.to_dict() for coin in coins],
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def add_coin(
    watchlist_path: str | Path,
    symbol: str,
    *,
    binance_symbol: str | None = None,
    tags: list[str] | None = None,
    threshold_overrides: dict[str, float] | None = None,
    custom_metadata: dict[str, Any] | None = None,
) -> CoinConfig:
    """Add or re-enable a coin in the watchlist file."""
    path = Path(watchlist_path)
    existing = load_watchlist(path, enabled_only=False) if path.is_file() else []
    new_coin = normalize_coin_entry(
        {
            "symbol": symbol,
            "binance_symbol": binance_symbol or "",
            "enabled": True,
            "tags": tags or [],
            "threshold_overrides": threshold_overrides or {},
            "custom_metadata": custom_metadata or {},
        }
    )

    updated: list[CoinConfig] = []
    replaced = False
    for coin in existing:
        if coin.symbol == new_coin.symbol:
            updated.append(new_coin)
            replaced = True
        else:
            updated.append(coin)
    if not replaced:
        updated.append(new_coin)

    save_watchlist(path, updated)
    return new_coin


def remove_coin(watchlist_path: str | Path, symbol: str) -> bool:
    """Remove a coin by symbol from the watchlist file."""
    path = Path(watchlist_path)
    if not path.is_file():
        return False

    target = symbol.strip().upper()
    existing = load_watchlist(path, enabled_only=False)
    remaining = [coin for coin in existing if coin.symbol != target]
    if len(remaining) == len(existing):
        return False

    save_watchlist(path, remaining)
    return True
