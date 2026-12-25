"""CLI runner for historical cohort microstructure studies.

Usage:
    python -m research.run_study
    python -m research.run_study --cases research/cases.local.json --interval 1h
    python -m research.run_study --mock
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

from research.fingerprint import (
    CohortSummary,
    extract_case_fingerprint,
    render_markdown_report,
    summarize_cohort,
)
from research.history_fetcher import (
    BinanceHistoryFetcher,
    CaseSpec,
    HistoricalSeries,
    load_cohort_cases,
)


def build_mock_series(case: CaseSpec, interval: str = "1h") -> HistoricalSeries:
    """Deterministic synthetic historical series for offline verification."""
    start_ms = int(case.event_window_start.timestamp() * 1000)
    end_ms = int(case.event_window_end.timestamp() * 1000)
    step_ms = 3600_000
    klines: list[dict[str, float]] = []
    oi: list[dict[str, float]] = []
    funding: list[dict[str, float]] = []
    gls: list[dict[str, float]] = []
    tls: list[dict[str, float]] = []

    price = 1.0
    for i in range(48):
        ts = float(start_ms + i * step_ms)
        if i < 24:
            open_p = price
            close_p = price * (1.0 + 0.004 * math.sin(i))
            low_p = min(open_p, close_p) * (0.96 if i in (10, 18) else 0.992)
            high_p = max(open_p, close_p) * 1.008
            qvol = 40_000.0
        elif i < 36:
            open_p = price
            close_p = price * 1.035
            low_p = open_p * 0.99
            high_p = close_p * 1.01
            qvol = 260_000.0 if i == 30 else 140_000.0
        else:
            open_p = price
            close_p = price * 0.985
            low_p = close_p * 0.99
            high_p = open_p * 1.01
            qvol = 90_000.0

        price = close_p
        klines.append(
            {
                "timestamp_ms": ts,
                "open": round(open_p, 6),
                "high": round(high_p, 6),
                "low": round(low_p, 6),
                "close": round(close_p, 6),
                "volume": round(qvol / max(close_p, 1e-6), 2),
                "quote_volume": qvol,
                "trades": 500.0,
                "taker_buy_quote_volume": qvol * (0.58 if i < 36 else 0.44),
            }
        )
        oi_val = 2_000_000.0 * (1.0 + (0.025 * i if i < 35 else 0.85 - 0.03 * (i - 35)))
        oi.append({"timestamp_ms": ts, "value": round(oi_val, 2)})
        gls.append({"timestamp_ms": ts, "value": round(1.1 + 0.03 * i, 3)})
        tls.append({"timestamp_ms": ts, "value": round(1.5 - 0.01 * max(0, i - 30), 3)})
        if i % 8 == 0:
            funding.append({"timestamp_ms": ts, "funding_rate": -0.0002 if i < 24 else 0.00015})

    return HistoricalSeries(
        symbol=case.symbol,
        binance_symbol=case.binance_symbol,
        interval=interval,
        start_ms=start_ms,
        end_ms=end_ms,
        klines=klines,
        funding_rates=funding,
        open_interest=oi,
        global_ls=gls,
        top_trader_ls=tls,
    )


def default_cases_path() -> Path:
    local = Path("research/cases.local.json")
    return local if local.is_file() else Path("research/cases.example.json")


def run_study(
    *,
    cases_path: Path,
    cohort_filter: str | None = None,
    interval: str = "1h",
    output_md: Path = Path("research/output/report.md"),
    output_json: Path = Path("research/output/report.json"),
    use_mock: bool = False,
    force_refresh: bool = False,
) -> list[CohortSummary]:
    cohorts = load_cohort_cases(cases_path)
    fetcher = None if use_mock else BinanceHistoryFetcher()

    summaries: list[CohortSummary] = []
    for cohort_id, cases in cohorts.items():
        if cohort_filter and cohort_id.upper() != cohort_filter.upper():
            continue
        fingerprints = []
        for case in cases:
            series = (
                build_mock_series(case, interval=interval)
                if use_mock or fetcher is None
                else fetcher.fetch_case(case, interval=interval, force_refresh=force_refresh)
            )
            fingerprints.append(extract_case_fingerprint(case, series))
        summaries.append(summarize_cohort(cohort_id, fingerprints))

    output_md.parent.mkdir(parents=True, exist_ok=True)
    output_md.write_text(render_markdown_report(summaries), encoding="utf-8")
    output_json.write_text(
        json.dumps([s.to_dict() for s in summaries], indent=2) + "\n",
        encoding="utf-8",
    )
    return summaries


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Analyze historical Binance perpetual futures fingerprints by cohort"
    )
    parser.add_argument(
        "--cases",
        type=Path,
        default=default_cases_path(),
        help="Path to cases JSON (defaults to research/cases.local.json if present)",
    )
    parser.add_argument("--cohort", default=None, help="Only analyze one cohort ID")
    parser.add_argument("--interval", default="1h", help="Binance kline interval (default: 1h)")
    parser.add_argument(
        "--output-md",
        type=Path,
        default=Path("research/output/report.md"),
        help="Markdown report destination",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        default=Path("research/output/report.json"),
        help="JSON summary destination",
    )
    parser.add_argument("--mock", action="store_true", help="Use synthetic offline data")
    parser.add_argument(
        "--refresh", action="store_true", help="Bypass disk cache and re-download from Binance"
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    summaries = run_study(
        cases_path=args.cases,
        cohort_filter=args.cohort,
        interval=args.interval,
        output_md=args.output_md,
        output_json=args.output_json,
        use_mock=args.mock,
        force_refresh=args.refresh,
    )
    print(render_markdown_report(summaries))
    print(f"Saved report to {args.output_md} and {args.output_json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
