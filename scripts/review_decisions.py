"""Zero-token retrospective evaluator for Layer 2 local LLM decisions.

Reads ``logs/decisions.jsonl``, fetches realized Binance Futures 15m klines
after each trigger (+15m / +1h / +4h / +24h), grades every Layer 2 judgment
objectively (TP / FP / FN / TN / PENDING), and writes an ultra-compact
(<=80-line) Markdown report to ``logs/weekly_review.md`` so periodic reviews
consume minimal tokens.

Usage:
    python scripts/review_decisions.py --days 7
    python scripts/review_decisions.py --days 7 --send-imessage
    python scripts/review_decisions.py --mock
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.settings import load_config
from layer3.telegram import TelegramAlertChannel
from utils.models import utc_now

_TZ_BEIJING = timezone(timedelta(hours=8))


@dataclass(slots=True)
class GradedDecision:
    """Single Layer 2 decision paired with realized post-trigger price outcomes."""

    event_id: str
    symbol: str
    binance_symbol: str
    decided_at: datetime
    trigger_price: float
    rules: list[str]
    l2_passed: bool
    l2_sentiment: str
    l2_confidence: float
    l2_reason: str
    l3_status: str
    ret_15m_pct: float | None = None
    ret_1h_pct: float | None = None
    ret_4h_pct: float | None = None
    ret_24h_pct: float | None = None
    max_up_4h_pct: float | None = None
    max_down_4h_pct: float | None = None
    grade: str = "PENDING"  # TP | FP | FN | TN | PENDING
    score_metric_pct: float = 0.0


def fetch_binance_15m_klines(
    binance_symbol: str,
    start_ms: int,
    end_ms: int,
    *,
    base_url: str = "https://fapi.binance.com",
    timeout: float = 15.0,
) -> list[dict[str, float]]:
    """Fetch 15-minute Binance USDT-M Futures klines across [start_ms, end_ms]."""
    rows: list[dict[str, float]] = []
    cursor = start_ms
    while cursor < end_ms:
        qs = urllib.parse.urlencode(
            {
                "symbol": binance_symbol,
                "interval": "15m",
                "startTime": cursor,
                "endTime": end_ms,
                "limit": 1000,
            }
        )
        url = f"{base_url.rstrip('/')}/fapi/v1/klines?{qs}"
        req = urllib.request.Request(url, headers={"User-Agent": "altcoin-monitor-review/0.1"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            batch = json.loads(resp.read().decode("utf-8"))
        if not isinstance(batch, list) or not batch:
            break
        for k in batch:
            open_ms = int(k[0])
            if open_ms > end_ms:
                break
            rows.append(
                {
                    "open_ms": float(open_ms),
                    "close_ms": float(k[6]),
                    "high": float(k[2]),
                    "low": float(k[3]),
                    "close": float(k[4]),
                }
            )
        last_open = int(batch[-1][0])
        if last_open <= cursor or len(batch) < 1000:
            break
        cursor = last_open + 1
    return rows


def _parse_iso(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load_decision_records(
    log_path: Path,
    *,
    days: int = 7,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Load decision records within last ``days``; return (evaluated_records, cooldown_skips)."""
    if not log_path.is_file():
        return [], 0
    ref = now or utc_now()
    cutoff = ref - timedelta(days=max(1, days))

    evaluated: list[dict[str, Any]] = []
    cooldown_skips = 0
    for line in log_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        dec = rec.get("decision") or {}
        decided_raw = dec.get("decided_at")
        if not decided_raw:
            continue
        try:
            decided_at = _parse_iso(str(decided_raw))
        except ValueError:
            continue
        if decided_at < cutoff:
            continue
        if dec.get("status") == "suppressed_cooldown" and rec.get("judgment") is None:
            cooldown_skips += 1
            continue
        if rec.get("judgment") is None:
            continue
        evaluated.append(rec)
    return evaluated, cooldown_skips


def _horizon_return(
    klines: list[dict[str, float]],
    t0_ms: float,
    p0: float,
    minutes: int,
    now_ms: float,
) -> float | None:
    target_ms = t0_ms + minutes * 60_000
    if now_ms < target_ms:
        return None
    # Find the candle whose close_ms is nearest to or first >= target_ms
    candidates = [k for k in klines if k["close_ms"] >= target_ms]
    if not candidates:
        return None
    c = candidates[0]["close"]
    return round((c / p0 - 1.0) * 100.0, 2) if p0 > 0 else None


def _window_extrema(
    klines: list[dict[str, float]],
    t0_ms: float,
    p0: float,
    hours: int,
) -> tuple[float | None, float | None]:
    end_ms = t0_ms + hours * 3600_000
    window = [k for k in klines if k["close_ms"] > t0_ms and k["open_ms"] <= end_ms]
    if not window or p0 <= 0:
        return None, None
    max_h = max(k["high"] for k in window)
    min_l = min(k["low"] for k in window)
    return round((max_h / p0 - 1.0) * 100.0, 2), round((min_l / p0 - 1.0) * 100.0, 2)


def grade_decision(
    item: GradedDecision,
    *,
    hit_pct: float = 3.0,
    miss_pct: float = 5.0,
) -> None:
    """Assign objective retrospective grade (TP / FP / FN / TN / PENDING)."""
    # Need at least +1h realized price before grading; prefer 4h extrema when available.
    if item.ret_1h_pct is None:
        item.grade = "PENDING"
        return

    up = item.max_up_4h_pct if item.max_up_4h_pct is not None else max(0.0, item.ret_1h_pct)
    down = item.max_down_4h_pct if item.max_down_4h_pct is not None else min(0.0, item.ret_1h_pct)
    max_abs = max(abs(up), abs(down))

    if item.l2_passed:
        if item.l2_sentiment == "bullish":
            item.score_metric_pct = up
            item.grade = "TP" if up >= hit_pct else "FP"
        elif item.l2_sentiment == "bearish":
            item.score_metric_pct = -down  # positive magnitude for bearish hit
            item.grade = "TP" if abs(down) >= hit_pct and down <= -hit_pct else "FP"
        else:
            item.score_metric_pct = max_abs
            item.grade = "TP" if max_abs >= hit_pct else "FP"
    else:
        item.score_metric_pct = max_abs
        item.grade = "FN" if max_abs >= miss_pct else "TN"


def evaluate_decisions(
    records: list[dict[str, Any]],
    *,
    hit_pct: float = 3.0,
    miss_pct: float = 5.0,
    now: datetime | None = None,
    kline_fetcher: Callable[[str, int, int], list[dict[str, float]]] = fetch_binance_15m_klines,
) -> list[GradedDecision]:
    """Attach realized post-trigger returns and objective grades to each record."""
    if not records:
        return []
    ref = now or utc_now()
    now_ms = ref.timestamp() * 1000.0

    # Group time ranges by binance_symbol so each symbol is fetched only once.
    spans: dict[str, tuple[int, int]] = {}
    parsed_items: list[GradedDecision] = []
    for rec in records:
        dec = rec["decision"]
        trig = rec["trigger"]
        snap = trig["snapshot"]
        judg = rec["judgment"]
        decided_at = _parse_iso(str(dec["decided_at"]))
        bsym = str(trig["binance_symbol"])
        t0_ms = int(decided_at.timestamp() * 1000)
        end_ms = int(min(now_ms, t0_ms + 25 * 3600_000))
        if bsym not in spans:
            spans[bsym] = (t0_ms - 15 * 60_000, end_ms)
        else:
            lo, hi = spans[bsym]
            spans[bsym] = (min(lo, t0_ms - 15 * 60_000), max(hi, end_ms))

        parsed_items.append(
            GradedDecision(
                event_id=str(dec["event_id"]),
                symbol=str(dec["symbol"]),
                binance_symbol=bsym,
                decided_at=decided_at,
                trigger_price=float(snap["price"]),
                rules=[str(a.get("rule_name", "?")) for a in trig.get("anomalies", [])],
                l2_passed=bool(judg.get("passed", False)),
                l2_sentiment=str(judg.get("sentiment", "unknown")),
                l2_confidence=float(judg.get("confidence", 0.0)),
                l2_reason=str(judg.get("reason", "")).strip(),
                l3_status=str(dec.get("status", "")),
            )
        )

    kline_map: dict[str, list[dict[str, float]]] = {}
    for bsym, (lo, hi) in spans.items():
        if hi <= lo:
            kline_map[bsym] = []
            continue
        try:
            kline_map[bsym] = kline_fetcher(bsym, lo, hi)
        except Exception:
            kline_map[bsym] = []

    for item in parsed_items:
        klines = kline_map.get(item.binance_symbol, [])
        t0_ms = item.decided_at.timestamp() * 1000.0
        p0 = item.trigger_price
        item.ret_15m_pct = _horizon_return(klines, t0_ms, p0, 15, now_ms)
        item.ret_1h_pct = _horizon_return(klines, t0_ms, p0, 60, now_ms)
        item.ret_4h_pct = _horizon_return(klines, t0_ms, p0, 240, now_ms)
        item.ret_24h_pct = _horizon_return(klines, t0_ms, p0, 1440, now_ms)
        item.max_up_4h_pct, item.max_down_4h_pct = _window_extrema(klines, t0_ms, p0, 4)
        grade_decision(item, hit_pct=hit_pct, miss_pct=miss_pct)

    return parsed_items


def _fmt_pct(val: float | None) -> str:
    return f"{val:+.1f}%" if val is not None else "n/a"


def render_compact_markdown(
    graded: list[GradedDecision],
    *,
    days: int,
    cooldown_skips: int,
    hit_pct: float,
    miss_pct: float,
) -> str:
    """Render a token-minimal (<=80-line) Markdown audit digest."""
    counts = Counter(g.grade for g in graded)
    tp, fp, fn, tn, pending = (
        counts["TP"],
        counts["FP"],
        counts["FN"],
        counts["TN"],
        counts["PENDING"],
    )
    passed_graded = tp + fp
    rejected_graded = fn + tn
    precision = (tp / passed_graded * 100.0) if passed_graded > 0 else 0.0
    miss_rate = (fn / rejected_graded * 100.0) if rejected_graded > 0 else 0.0

    lines = [
        f"# Local Model Retrospective Review (Last {days}d)",
        "",
        f"- Criteria: Hit(TP) >= `{hit_pct:.1f}%` in predicted dir (4h) | Miss(FN) >= `{miss_pct:.1f}%` abs move (4h)",
        f"- Total L2 Evaluated: `{len(graded)}` | Cooldown Skipped: `{cooldown_skips}` | Pending(<1h): `{pending}`",
        f"- **Pass Precision**: `{tp}/{passed_graded}` (`{precision:.1f}%`) | **FP (Noise)**: `{fp}` | **FN (Missed)**: `{fn}/{rejected_graded}` (`{miss_rate:.1f}%`) | **TN**: `{tn}`",
        "",
        "## By Symbol",
        "| Symbol | Eval | Pass | TP | FP | FN | TN | Pending |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]

    by_sym: dict[str, list[GradedDecision]] = defaultdict(list)
    for g in graded:
        by_sym[g.symbol].append(g)
    for sym in sorted(by_sym):
        c = Counter(x.grade for x in by_sym[sym])
        p_cnt = sum(1 for x in by_sym[sym] if x.l2_passed)
        lines.append(
            f"| {sym} | {len(by_sym[sym])} | {p_cnt} | {c['TP']} | {c['FP']} | {c['FN']} | {c['TN']} | {c['PENDING']} |"
        )

    lines.extend(["", "## By Layer 1 Rule", "| Rule | Hits | TP | FP | FN | TN |", "|---|---:|---:|---:|---:|---:|"])
    by_rule: dict[str, Counter[str]] = defaultdict(Counter)
    for g in graded:
        for r in g.rules:
            by_rule[r][g.grade] += 1
    for rule in sorted(by_rule):
        c = by_rule[rule]
        tot = sum(c.values())
        lines.append(f"| {rule} | {tot} | {c['TP']} | {c['FP']} | {c['FN']} | {c['TN']} |")

    fps = sorted([g for g in graded if g.grade == "FP"], key=lambda x: x.score_metric_pct)[:5]
    lines.extend(["", "## Top 5 False Positives (Passed but No Follow-Through)"])
    if not fps:
        lines.append("- None")
    else:
        for g in fps:
            ts_bj = g.decided_at.astimezone(_TZ_BEIJING).strftime("%m-%d %H:%M")
            lines.append(
                f"- [{ts_bj}] **{g.symbol}** ({g.l2_sentiment}, conf={g.l2_confidence:.2f}, rules={','.join(g.rules)}): {g.l2_reason[:60]}"
            )
            lines.append(
                f"  - Outcome: +15m `{_fmt_pct(g.ret_15m_pct)}` | +1h `{_fmt_pct(g.ret_1h_pct)}` | +4h `{_fmt_pct(g.ret_4h_pct)}` (4h hi `{_fmt_pct(g.max_up_4h_pct)}` / lo `{_fmt_pct(g.max_down_4h_pct)}`)"
            )

    fns = sorted([g for g in graded if g.grade == "FN"], key=lambda x: x.score_metric_pct, reverse=True)[:5]
    lines.extend(["", "## Top 5 False Negatives (Rejected but Big Move Happened)"])
    if not fns:
        lines.append("- None")
    else:
        for g in fns:
            ts_bj = g.decided_at.astimezone(_TZ_BEIJING).strftime("%m-%d %H:%M")
            lines.append(
                f"- [{ts_bj}] **{g.symbol}** (rejected, rules={','.join(g.rules)}): {g.l2_reason[:60]}"
            )
            lines.append(
                f"  - Outcome: +15m `{_fmt_pct(g.ret_15m_pct)}` | +1h `{_fmt_pct(g.ret_1h_pct)}` | +4h `{_fmt_pct(g.ret_4h_pct)}` (4h hi `{_fmt_pct(g.max_up_4h_pct)}` / lo `{_fmt_pct(g.max_down_4h_pct)}`)"
            )

    lines.append("")
    return "\n".join(lines)


def render_imessage_scorecard(
    graded: list[GradedDecision],
    *,
    days: int,
    output_path: Path,
) -> str:
    """Build a crisp 5-line Chinese iMessage scorecard (0 cloud token)."""
    counts = Counter(g.grade for g in graded)
    tp, fp, fn, pending = counts["TP"], counts["FP"], counts["FN"], counts["PENDING"]
    passed = tp + fp
    precision_str = f"{tp / passed * 100.0:.1f}%" if passed > 0 else "暂无"

    fp_by_sym = Counter(g.symbol for g in graded if g.grade == "FP")
    tp_by_sym = Counter(g.symbol for g in graded if g.grade == "TP")
    best = f"{tp_by_sym.most_common(1)[0][0]}({tp_by_sym.most_common(1)[0][1]}次)" if tp_by_sym else "暂无"
    worst = f"{fp_by_sym.most_common(1)[0][0]}({fp_by_sym.most_common(1)[0][1]}次)" if fp_by_sym else "无"

    return (
        f"【本地模型复盘·近{days}天】\n"
        f"共评估 {len(graded)} 次｜放行 {passed} 次｜命中 {tp} 次（胜率 {precision_str}）\n"
        f"误报 {fp} 次｜漏报 {fn} 次｜待验证 {pending} 次\n"
        f"命中最多：{best}｜误报最多：{worst}\n"
        f"错题本已存：{output_path}"
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Retrospective evaluator for Layer 2 decisions")
    parser.add_argument("--log-path", type=Path, default=Path("logs/decisions.jsonl"))
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--hit-pct", type=float, default=3.0)
    parser.add_argument("--miss-pct", type=float, default=5.0)
    parser.add_argument("--output", type=Path, default=Path("logs/weekly_review.md"))
    parser.add_argument("--send-telegram", action="store_true", help="Push 5-line Chinese summary via Telegram")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    records, cooldown_skips = load_decision_records(args.log_path, days=args.days)
    graded = evaluate_decisions(records, hit_pct=args.hit_pct, miss_pct=args.miss_pct)
    md = render_compact_markdown(
        graded,
        days=args.days,
        cooldown_skips=cooldown_skips,
        hit_pct=args.hit_pct,
        miss_pct=args.miss_pct,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(md, encoding="utf-8")
    print(md)
    print(f"Saved compact review to {args.output}")

    if args.send_telegram:
        cfg = load_config(".env")
        summary_msg = render_imessage_scorecard(graded, days=args.days, output_path=args.output)
        res = TelegramAlertChannel(cfg.layer3).send("REVIEW", summary_msg)
        print(f"Telegram scorecard delivery: delivered={res.delivered} | {res.detail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
