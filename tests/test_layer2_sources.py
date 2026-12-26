"""Unit tests for Layer 2 live 2-hour Binance announcements fetcher (offline mocked HTTP)."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from layer2.http_utils import symbol_matches_text
from layer2.social_sources import BinanceSquareSource
from utils.models import AnomalyHit, MarketSnapshot, TriggerEvent

NOW = datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)


def _event(symbol: str = "LAB") -> TriggerEvent:
    snap = MarketSnapshot(
        symbol=symbol,
        binance_symbol=f"{symbol}USDT",
        timestamp=NOW,
        price=1.0,
        volume_24h=1_000_000.0,
        quote_volume_24h=1_000_000.0,
        open_interest=2_000_000.0,
    )
    return TriggerEvent(
        symbol=symbol,
        binance_symbol=f"{symbol}USDT",
        snapshot=snap,
        anomalies=[
            AnomalyHit(
                rule_name="oi_spike",
                metric="oi_change_pct",
                current_value=12.0,
                baseline_value=1_785_000.0,
                threshold=5.0,
                severity="high",
                description="OI surge +12%",
            )
        ],
    )


class TestLayer2LiveSources(unittest.TestCase):
    def test_symbol_matching_avoids_false_positives_for_numeric_ticker(self) -> None:
        self.assertFalse(symbol_matches_text("4", "Top 4 altcoins rose in the last 4 hours"))
        self.assertTrue(symbol_matches_text("4", "Traders pile into $4 perpetuals"))
        self.assertTrue(symbol_matches_text("4", "Binance lists 4USDT perp contract"))
        self.assertTrue(symbol_matches_text("4", "Breaking: 4 token liquidity jumps"))
        self.assertTrue(symbol_matches_text("LAB", "LAB surges 15% after partnership"))
        self.assertFalse(symbol_matches_text("LAB", "Collaborate on labware standards"))

    def test_binance_square_announcements_source(self) -> None:
        recent_ms = int((NOW - timedelta(minutes=20)).timestamp() * 1000)
        payload = {
            "data": {
                "catalogs": [
                    {
                        "catalogName": "New Listings",
                        "articles": [
                            {
                                "code": "abc123",
                                "title": "Binance Futures Will Update FOLKSUSDT Leverage Tiers",
                                "releaseDate": recent_ms,
                            }
                        ],
                    }
                ]
            }
        }
        source = BinanceSquareSource(
            now_fn=lambda: NOW,
            json_fetcher=lambda url, headers, t: payload,
        )
        items = source.fetch(_event("FOLKS"), lookback_hours=2)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].source, "binance_announcement")
        self.assertIn("abc123", items[0].url or "")


if __name__ == "__main__":
    unittest.main()
