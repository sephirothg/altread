"""Unit tests for Layer 2 live 2-hour news & social fetchers (offline mocked HTTP)."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from layer2.http_utils import symbol_matches_text
from layer2.news_source import CryptoNewsSource
from layer2.social_sources import BinanceSquareSource, RedditSocialSource, XSocialSource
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

    def test_crypto_news_source_filters_rss_to_last_2_hours(self) -> None:
        recent_rss = (NOW - timedelta(minutes=30)).strftime("%a, %d %b %Y %H:%M:%S +0000")
        stale_rss = (NOW - timedelta(hours=5)).strftime("%a, %d %b %Y %H:%M:%S +0000")
        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
            <item>
                <title>LAB protocol announces major Binance futures campaign</title>
                <description>&lt;p&gt;Volume surges on LABUSDT.&lt;/p&gt;</description>
                <link>https://news.example/lab-recent</link>
                <pubDate>{recent_rss}</pubDate>
            </item>
            <item>
                <title>LAB older update from 5 hours ago</title>
                <description>Should be filtered out.</description>
                <link>https://news.example/lab-stale</link>
                <pubDate>{stale_rss}</pubDate>
            </item>
            <item>
                <title>Unrelated BTC news</title>
                <description>No mention of target coin.</description>
                <link>https://news.example/btc</link>
                <pubDate>{recent_rss}</pubDate>
            </item>
        </channel></rss>"""

        source = CryptoNewsSource(
            rss_urls=("https://news.example/rss",),
            now_fn=lambda: NOW,
            text_fetcher=lambda url, t: xml,
        )
        items = source.fetch(_event("LAB"), lookback_hours=2)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].source, "news:rss")
        self.assertIn("LAB protocol", items[0].title)
        self.assertEqual(items[0].summary, "Volume surges on LABUSDT.")

    def test_reddit_source_parses_and_filters_by_lookback(self) -> None:
        recent_ts = (NOW - timedelta(minutes=45)).timestamp()
        old_ts = (NOW - timedelta(hours=4)).timestamp()
        payload = {
            "data": {
                "children": [
                    {
                        "data": {
                            "title": "Why is $4 / 4USDT spiking right now?",
                            "selftext": "Open interest jumped sharply on Binance.",
                            "created_utc": recent_ts,
                            "subreddit": "CryptoMarkets",
                            "permalink": "/r/CryptoMarkets/comments/abc/4usdt/",
                            "score": 42,
                            "num_comments": 11,
                        }
                    },
                    {
                        "data": {
                            "title": "Old $4 thread",
                            "selftext": "Stale post",
                            "created_utc": old_ts,
                            "subreddit": "CryptoMarkets",
                            "permalink": "/r/CryptoMarkets/comments/old/",
                        }
                    },
                ]
            }
        }
        source = RedditSocialSource(
            now_fn=lambda: NOW,
            json_fetcher=lambda url, headers, t: payload,
        )
        items = source.fetch(_event("4"), lookback_hours=2)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].source, "reddit")
        self.assertIn("4USDT", items[0].title)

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

    def test_x_social_source_skips_when_unconfigured_and_parses_v2_when_configured(self) -> None:
        unconfigured = XSocialSource(now_fn=lambda: NOW)
        self.assertEqual(unconfigured.fetch(_event("ZEST"), lookback_hours=2), [])

        recent_iso = (NOW - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
        v2_payload = {
            "data": [
                {
                    "id": "190001",
                    "text": "$ZEST breaking out with massive perp OI!",
                    "created_at": recent_iso,
                    "public_metrics": {"like_count": 88},
                }
            ]
        }
        configured = XSocialSource(
            bearer_token="test-token",
            now_fn=lambda: NOW,
            json_fetcher=lambda url, headers, t: v2_payload,
        )
        items = configured.fetch(_event("ZEST"), lookback_hours=2)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].source, "x")
        self.assertEqual(items[0].url, "https://x.com/i/web/status/190001")


if __name__ == "__main__":
    unittest.main()
