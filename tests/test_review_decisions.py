"""Unit tests for scripts/review_decisions.py retrospective grading."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts.review_decisions import (
    evaluate_decisions,
    load_decision_records,
    render_compact_markdown,
    render_imessage_scorecard,
)


def _record(
    event_id: str,
    symbol: str,
    decided_at: datetime,
    price: float,
    *,
    passed: bool,
    sentiment: str,
    reason: str,
    status: str = "sent",
) -> dict:
    return {
        "decision": {
            "event_id": event_id,
            "symbol": symbol,
            "status": status,
            "decided_at": decided_at.isoformat(),
        },
        "trigger": {
            "symbol": symbol,
            "binance_symbol": f"{symbol}USDT",
            "snapshot": {"price": price},
            "anomalies": [{"rule_name": "volume_spike"}],
        },
        "judgment": {
            "passed": passed,
            "sentiment": sentiment,
            "confidence": 0.85 if passed else 0.40,
            "reason": reason,
        },
    }


def _make_klines(t0: datetime, closes: list[tuple[float, float, float]]) -> list[dict[str, float]]:
    """Build 15m synthetic klines starting at t0: tuples of (high, low, close)."""
    out = []
    for i, (h, l, c) in enumerate(closes):
        open_ms = int((t0 + timedelta(minutes=15 * i)).timestamp() * 1000)
        out.append(
            {
                "open_ms": float(open_ms),
                "close_ms": float(open_ms + 15 * 60_000),
                "high": h,
                "low": l,
                "close": c,
            }
        )
    return out


class TestReviewDecisions(unittest.TestCase):
    def test_grades_tp_fp_fn_tn_and_renders_compact_report(self) -> None:
        now = datetime(2026, 12, 25, 18, 0, tzinfo=timezone.utc)
        t_old = now - timedelta(hours=6)

        records = [
            # 1) TP: bullish passed -> rallied +6%
            _record("e1", "CATI", t_old, 1.0, passed=True, sentiment="bullish", reason="买盘放量看涨"),
            # 2) FP: bullish passed -> stayed flat (+0.5%)
            _record("e2", "LAB", t_old, 1.0, passed=True, sentiment="bullish", reason="假突破"),
            # 3) FN: rejected -> dumped -7%
            _record("e3", "IDOL", t_old, 1.0, passed=False, sentiment="neutral", reason="误以为噪声"),
            # 4) TN: rejected -> stayed flat (+1%)
            _record("e4", "4", t_old, 1.0, passed=False, sentiment="neutral", reason="正确拦截"),
        ]

        kline_db = {
            "CATIUSDT": _make_klines(t_old, [(1.06, 0.99, 1.05)] * 16),
            "LABUSDT": _make_klines(t_old, [(1.005, 0.995, 1.002)] * 16),
            "IDOLUSDT": _make_klines(t_old, [(1.00, 0.93, 0.94)] * 16),
            "4USDT": _make_klines(t_old, [(1.01, 0.99, 1.005)] * 16),
        }

        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "decisions.jsonl"
            log_file.write_text(
                "\n".join(json.dumps(r) for r in records) + "\n",
                encoding="utf-8",
            )
            loaded, skips = load_decision_records(log_file, days=7, now=now)
            self.assertEqual(len(loaded), 4)
            self.assertEqual(skips, 0)

            graded = evaluate_decisions(
                loaded,
                hit_pct=3.0,
                miss_pct=5.0,
                now=now,
                kline_fetcher=lambda sym, lo, hi: kline_db[sym],
            )
            by_id = {g.event_id: g for g in graded}
            self.assertEqual(by_id["e1"].grade, "TP")
            self.assertEqual(by_id["e2"].grade, "FP")
            self.assertEqual(by_id["e3"].grade, "FN")
            self.assertEqual(by_id["e4"].grade, "TN")

            md = render_compact_markdown(graded, days=7, cooldown_skips=2, hit_pct=3.0, miss_pct=5.0)
            self.assertLessEqual(len(md.splitlines()), 80)
            self.assertIn("Pass Precision", md)
            self.assertIn("Top 5 False Positives", md)
            self.assertIn("Top 5 False Negatives", md)

            sms = render_imessage_scorecard(graded, days=7, output_path=Path("logs/weekly_review.md"))
            self.assertIn("【本地模型复盘·近7天】", sms)
            self.assertIn("胜率 50.0%", sms)


if __name__ == "__main__":
    unittest.main()
