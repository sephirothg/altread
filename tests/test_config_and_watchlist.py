"""Unit tests for .env settings and config-driven watchlist management."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from config.settings import load_config
from config.watchlist import add_coin, load_watchlist, remove_coin


class TestConfigAndWatchlist(unittest.TestCase):
    def test_load_default_project_watchlist(self) -> None:
        coins = load_watchlist(Path("config/coins.json"))
        symbols = [c.symbol for c in coins]
        for core in ("LAB", "4", "FOLKS", "ZEST"):
            self.assertIn(core, symbols)
        by_sym = {c.symbol: c for c in coins}
        self.assertEqual(by_sym["LAB"].binance_symbol, "LABUSDT")
        self.assertEqual(by_sym["4"].binance_symbol, "4USDT")

    def test_watchlist_scales_and_supports_shorthand_and_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "coins.json"
            raw = {
                "default_quote": "USDT",
                "coins": [
                    "btc",
                    "ETHUSDT",
                    {
                        "symbol": "SOL",
                        "enabled": True,
                        "tags": ["largecap"],
                        "threshold_overrides": {"oi_change_pct": 3.5},
                        "custom_metadata": {"cohort_labels": ["COHORT_A"]},
                    },
                    {"symbol": "PAUSED", "enabled": False},
                ]
                + [f"ALT{i}" for i in range(40)],
            }
            path.write_text(json.dumps(raw), encoding="utf-8")

            enabled = load_watchlist(path, enabled_only=True)
            all_coins = load_watchlist(path, enabled_only=False)

            self.assertEqual(len(enabled), 43)
            self.assertEqual(len(all_coins), 44)
            by_sym = {c.symbol: c for c in enabled}
            self.assertEqual(by_sym["BTC"].binance_symbol, "BTCUSDT")
            self.assertEqual(by_sym["ETH"].binance_symbol, "ETHUSDT")
            self.assertEqual(by_sym["SOL"].threshold_overrides["oi_change_pct"], 3.5)
            self.assertEqual(by_sym["SOL"].custom_metadata["cohort_labels"], ["COHORT_A"])

    def test_add_and_remove_coin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "coins.json"
            added = add_coin(path, "PEPE", tags=["meme"], custom_metadata={"cohort_labels": ["C1"]})
            self.assertEqual(added.binance_symbol, "PEPEUSDT")
            self.assertEqual(len(load_watchlist(path)), 1)

            self.assertTrue(remove_coin(path, "pepe"))
            self.assertFalse(remove_coin(path, "pepe"))
            self.assertEqual(len(load_watchlist(path)), 0)

    def test_load_config_from_env_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "\n".join(
                    [
                        "POLL_INTERVAL_SECONDS=45",
                        "PRICE_CHANGE_PCT_THRESHOLD=4.5",
                        "OLLAMA_BASE_URL=http://127.0.0.1:11434/",
                        "ALERT_COOLDOWN_MINUTES=30",
                        "DRY_RUN=false",
                    ]
                ),
                encoding="utf-8",
            )
            keys = [
                "POLL_INTERVAL_SECONDS",
                "PRICE_CHANGE_PCT_THRESHOLD",
                "OLLAMA_BASE_URL",
                "ALERT_COOLDOWN_MINUTES",
                "DRY_RUN",
            ]
            saved = {k: os.environ.pop(k, None) for k in keys}
            try:
                cfg = load_config(env_file)
                self.assertEqual(cfg.layer1.poll_interval_seconds, 45)
                self.assertAlmostEqual(cfg.layer1.thresholds.price_change_pct, 4.5)
                self.assertEqual(cfg.layer2.ollama_base_url, "http://127.0.0.1:11434")
                self.assertEqual(cfg.layer3.cooldown_minutes, 30)
                self.assertFalse(cfg.dry_run)
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
