"""Unit tests for continuous 1x perpetual futures paper-trading simulator."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config.watchlist import CoinConfig
from layer3.paper_trader import PaperTradingSimulator
from utils.models import AnomalyHit, MarketSnapshot, TriggerEvent

T0 = datetime(2026, 12, 26, 7, 55, 0, tzinfo=timezone.utc)


def _snap(
    symbol: str,
    price: float,
    *,
    ts: datetime = T0,
    funding_rate: float | None = 0.0001,
    extra: dict | None = None,
) -> MarketSnapshot:
    return MarketSnapshot(
        symbol=symbol,
        binance_symbol=f"{symbol}USDT",
        timestamp=ts,
        price=price,
        volume_24h=1_000_000.0,
        quote_volume_24h=1_000_000.0 * price,
        open_interest=5_000_000.0,
        open_interest_value=5_000_000.0 * price,
        funding_rate=funding_rate,
        extra_signals=dict(extra or {}),
    )


class TestPaperTradingSimulator(unittest.TestCase):
    def test_seed_funding_pullback_fill_p0_escape_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "paper_portfolio.json"
            trade_log = Path(tmp) / "paper_trades.jsonl"
            sim = PaperTradingSimulator(
                initial_per_coin_usd=50_000.0,
                initial_cash_usd=600_000.0,
                state_path=state_path,
                trade_log_path=trade_log,
            )
            coin = CoinConfig(symbol="CATI", binance_symbol="CATIUSDT")

            # 1) First tick seeds $50,000 1x long @ $0.050 + $600k cash => $650k NAV
            tr0 = sim.on_snapshot(coin, _snap("CATI", 0.050, ts=T0, funding_rate=0.0006))
            self.assertEqual(len(tr0), 1)
            self.assertEqual(tr0[0].action, "SEED_OPEN")
            self.assertAlmostEqual(sim.total_equity_usd(), 650_000.0, places=1)
            self.assertAlmostEqual(sim.cash_usd, 600_000.0, places=1)

            # 2) Crossing 08:00 UTC accrues 8h funding carry: positive FR +0.06% deducts $30
            t_fund = T0 + timedelta(minutes=10)  # 08:05 UTC
            sim.on_snapshot(coin, _snap("CATI", 0.050, ts=t_fund, funding_rate=0.0006))
            self.assertAlmostEqual(sim.positions["CATI"].funding_pnl_usd, -30.0, places=1)

            # 3) PRE_LIFTOFF fires -> $20k market probe + resting maker pullback ladder
            launch_ctx = {
                "stage": "PRE_LIFTOFF",
                "confidence_pct": 80,
                "should_alert": True,
                "entry_plan": {
                    "buy_zone_high": 0.054,
                    "buy_zone_low": 0.051,
                    "deep_retest_price": 0.048,
                    "invalidation_price": 0.044,
                },
            }
            s_break = _snap("CATI", 0.056, ts=t_fund + timedelta(minutes=30), extra={"launch_assessment": launch_ctx})
            ev_break = TriggerEvent(
                "CATI",
                "CATIUSDT",
                s_break,
                [AnomalyHit("launch_pre_liftoff", "launch_confidence_pct", 80.0, 0.0, 70.0, "high", "wakeup")],
                priority="P1",
                extra_context={"launch_assessment": launch_ctx, "risk_assessment": {"tier": "P2", "score": 0}},
            )
            tr_add = sim.on_snapshot(coin, s_break, ev_break)
            self.assertEqual(len(tr_add), 1)
            self.assertEqual(tr_add[0].action, "ADD_MARKET")
            self.assertAlmostEqual(tr_add[0].notional_usd, 20_000.0, places=1)
            self.assertEqual(len(sim.open_orders), 3)

            # 4) Price pulls back to $0.0535 -> fills the $35k pullback_high limit bid at $0.054!
            tr_lim = sim.on_snapshot(coin, _snap("CATI", 0.0535, ts=t_fund + timedelta(hours=1)))
            self.assertEqual(len(tr_lim), 1)
            self.assertEqual(tr_lim[0].action, "ADD_LIMIT")
            self.assertAlmostEqual(tr_lim[0].price, 0.054, places=5)
            self.assertAlmostEqual(tr_lim[0].notional_usd, 35_000.0, places=1)
            self.assertEqual(len(sim.open_orders), 2)

            # 5) Coin moons to $0.110 (+108%!), then P0 cross-exchange spot dump fires -> cancels remaining bids & exits 100%!
            s_p0 = _snap(
                "CATI",
                0.110,
                ts=t_fund + timedelta(hours=4),
                extra={
                    "cross_exchange_spot": {
                        "status": "critical",
                        "effective_premium_pct": 12.0,
                        "lead_venue": "Gate",
                    }
                },
            )
            ev_p0 = TriggerEvent(
                "CATI",
                "CATIUSDT",
                s_p0,
                [
                    AnomalyHit("cross_exchange_spot_dump", "effective_premium_pct", 12.0, 0.0, 8.0, "high", "dump"),
                    AnomalyHit("risk_critical", "composite_risk_score", 9.0, 0.0, 6.0, "high", "P0"),
                ],
                priority="P0",
                extra_context={"risk_assessment": {"tier": "P0", "score": 9, "summary_zh": "外所砸盘"}},
            )
            tr_exit = sim.on_snapshot(coin, s_p0, ev_p0)
            self.assertEqual(len(tr_exit), 1)
            self.assertEqual(tr_exit[0].action, "EXIT")
            self.assertEqual(len(sim.open_orders), 0)
            self.assertEqual(sim.positions["CATI"].qty, 0.0)
            self.assertGreater(sim.positions["CATI"].realized_pnl_usd, 100_000.0)

            # 6) Reload from disk -> state & NAV fully preserved across restarts
            reloaded = PaperTradingSimulator(state_path=state_path, trade_log_path=trade_log)
            self.assertAlmostEqual(reloaded.total_equity_usd(), sim.total_equity_usd(), places=1)
            self.assertIn("1x 永续模拟实盘账本", reloaded.format_telegram_report())
            self.assertTrue(trade_log.exists())

    def test_trailing_high_water_mark_locks_profit_without_p0(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sim = PaperTradingSimulator(
                initial_per_coin_usd=50_000.0,
                initial_cash_usd=600_000.0,
                state_path=Path(tmp) / "p.json",
                trade_log_path=None,
            )
            coin = CoinConfig(symbol="SKYAI", binance_symbol="SKYAIUSDT")
            sim.on_snapshot(coin, _snap("SKYAI", 0.050, ts=T0))
            # Rally to +150% ($0.125)
            sim.on_snapshot(coin, _snap("SKYAI", 0.125, ts=T0 + timedelta(hours=2)))
            self.assertAlmostEqual(sim.positions["SKYAI"].peak_gain_pct, 150.0, places=1)
            # Draw down -30% from peak ($0.0875) -> triggers Tier 2 trailing profit lock (80% exit)
            tr = sim.on_snapshot(coin, _snap("SKYAI", 0.0875, ts=T0 + timedelta(hours=4)))
            self.assertEqual(len(tr), 1)
            self.assertEqual(tr[0].action, "EXIT")
            self.assertIn("移动止盈二档保护", tr[0].reason_zh)
            self.assertGreater(tr[0].realized_pnl_usd, 25_000.0)

    def test_star_14k_onchain_not_p0_and_p0_dedup_prevents_repeated_halving(self) -> None:
        from config.settings import Layer1Config
        from layer1.detector import AnomalyDetector
        from layer1.risk_scorer import RiskScorer

        # 1) Exact STAR 06:41 scenario: 0.22% supply but only $15,000 (< $50k floor) -> MUST NOT get +3 / P0!
        s_star = _snap(
            "STAR",
            0.036,
            ts=T0,
            funding_rate=0.00059,
            extra={
                "onchain_flow": {
                    "chain": "bsc",
                    "realized_1h_pct": 0.22,
                    "realized_1h_usd": 15_000.0,
                    "cex_inflow_pct": 0.22,
                    "cex_inflow_usd": 15_000.0,
                }
            },
        )
        s_star.low_30d = 0.015  # 2.4x zone (+1) + +0.059% FR (+1) = 2 pts (P2, NOT P0!)
        risk = RiskScorer().evaluate(s_star, (), Layer1Config().thresholds)
        self.assertEqual(risk.tier, "P2")
        self.assertLess(risk.score, 3)

        # 2) Unchanged 3D-resonance P0 rolling window must be deduped for 4h in AnomalyDetector
        # and MUST NOT re-fire after brief P0->P1 oscillation!
        det = AnomalyDetector(Layer1Config(), rules=[])
        coin = CoinConfig(symbol="STAR", binance_symbol="STARUSDT")
        s_p0 = _snap(
            "STAR",
            0.036,
            ts=T0,
            funding_rate=0.0006,
            extra={
                "microstructure": {
                    "regime_4h": "bearish",
                    "two_4h_below_ema20": True,
                    "ls_change_48h_pct": 32.0,
                },
                "onchain_flow": {
                    "chain": "bsc",
                    "realized_1h_pct": 0.40,
                    "realized_1h_usd": 180_000.0,
                },
            },
        )
        s_p0.low_30d = 0.015
        ev1 = det.evaluate(coin, s_p0)
        self.assertIsNotNone(ev1)
        assert ev1 is not None
        self.assertEqual(ev1.priority, "P0")
        # 15 minutes later with exact same rolling window -> deduped!
        s_p0_repeat = _snap(
            "STAR",
            0.0361,
            ts=T0 + timedelta(minutes=15),
            funding_rate=0.0006,
            extra=dict(s_p0.extra_signals),
        )
        s_p0_repeat.low_30d = 0.015
        self.assertIsNone(det.evaluate(coin, s_p0_repeat))

        # 3) Defensive 50% P0 trim enforces 4h cooldown so paper trader never halves 6x in a row
        with tempfile.TemporaryDirectory() as tmp:
            sim = PaperTradingSimulator(
                initial_per_coin_usd=50_000.0,
                initial_cash_usd=600_000.0,
                state_path=Path(tmp) / "p.json",
                trade_log_path=None,
            )
            sim.on_snapshot(coin, _snap("STAR", 0.036, ts=T0))
            ev_p0 = TriggerEvent(
                "STAR",
                "STARUSDT",
                s_p0,
                [AnomalyHit("risk_critical", "composite_risk_score", 5.0, 0.0, 5.0, "high", "P0")],
                priority="P0",
                extra_context={"risk_assessment": {"tier": "P0", "score": 5, "summary_zh": "test"}},
            )
            tr1 = sim.on_snapshot(coin, _snap("STAR", 0.036, ts=T0 + timedelta(minutes=10)), ev_p0)
            self.assertEqual(len(tr1), 1)
            # 30 minutes later -> still inside 4h defensive trim cooldown -> NO second halving!
            tr2 = sim.on_snapshot(coin, _snap("STAR", 0.036, ts=T0 + timedelta(minutes=40)), ev_p0)
            self.assertEqual(len(tr2), 0)

    def test_short_cost_breakout_does_not_add_on_falling_knife(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sim = PaperTradingSimulator(
                initial_per_coin_usd=50_000.0,
                initial_cash_usd=600_000.0,
                state_path=Path(tmp) / "p.json",
                trade_log_path=None,
            )
            coin = CoinConfig(symbol="CATI", binance_symbol="CATIUSDT")
            sim.on_snapshot(coin, _snap("CATI", 0.0475, ts=T0))
            s_fall = _snap(
                "CATI",
                0.04745,
                ts=T0 + timedelta(minutes=5),
                extra={
                    "microstructure": {"regime_4h": "bearish", "bar4h_change_pct": -7.0},
                    "launch_assessment": {"stage": "NONE", "confidence_pct": 0},
                },
            )
            ev_sc = TriggerEvent(
                "CATI",
                "CATIUSDT",
                s_fall,
                [AnomalyHit("short_cost_breakout", "price", 0.04745, 0.0473, 0.0473, "high", "sc")],
                priority="P2",
                extra_context={"risk_assessment": {"tier": "P2", "score": 0}},
            )
            self.assertEqual(sim.on_snapshot(coin, s_fall, ev_sc), [])

    def test_profitable_non_hard_p0_enforces_4h_cooldown_and_cleans_dust(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sim = PaperTradingSimulator(
                initial_per_coin_usd=50_000.0,
                initial_cash_usd=600_000.0,
                state_path=Path(tmp) / "p.json",
                trade_log_path=None,
            )
            coin = CoinConfig(symbol="MEME", binance_symbol="MEMEUSDT")
            sim.on_snapshot(coin, _snap("MEME", 0.010, ts=T0))

            # Price up +15% -> profitable non-hard P0 trims 85% (leaving ~$8,625)
            s_hi = _snap("MEME", 0.0115, ts=T0 + timedelta(minutes=20))
            ev_p0 = TriggerEvent(
                "MEME",
                "MEMEUSDT",
                s_hi,
                [AnomalyHit("risk_critical", "composite_risk_score", 5.0, 0.0, 5.0, "high", "P0")],
                priority="P0",
                extra_context={"risk_assessment": {"tier": "P0", "score": 5, "summary_zh": "test"}},
            )
            tr1 = sim.on_snapshot(coin, s_hi, ev_p0)
            self.assertEqual(len(tr1), 1)
            self.assertEqual(tr1[0].action, "EXIT")
            self.assertGreater(sim.positions["MEME"].notional_usd, 7_000.0)

            # 15 minutes later -> inside 4h cooldown -> MUST NOT triple-cut 85% again!
            s_rep = _snap("MEME", 0.0114, ts=T0 + timedelta(minutes=35))
            self.assertEqual(sim.on_snapshot(coin, s_rep, ev_p0), [])

            # 5 hours later -> eligible again; 85% of ~$8,550 leaves ~$1,280 (< $2,500 dust floor) -> clean 100% close!
            s_later = _snap("MEME", 0.0114, ts=T0 + timedelta(hours=5))
            tr2 = sim.on_snapshot(coin, s_later, ev_p0)
            self.assertEqual(len(tr2), 1)
            self.assertEqual(sim.positions["MEME"].qty, 0.0)


if __name__ == "__main__":
    unittest.main()
