"""Quantitative microstructure fingerprint extractor for historical coin cohorts."""

from __future__ import annotations

import statistics
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from research.history_fetcher import CaseSpec, HistoricalSeries


@dataclass(slots=True)
class CaseFingerprint:
    """Observable market-microstructure metrics for one historical coin window."""

    cohort_id: str
    symbol: str
    binance_symbol: str
    phase_label: str
    candles: int
    total_return_pct: float
    max_runup_pct: float
    max_drawdown_from_peak_pct: float
    median_bar_quote_volume: float
    peak_to_median_volume_ratio: float
    shakeout_lower_wick_count: int
    dominant_session_utc: str
    session_volume_share_pct: dict[str, float]
    avg_taker_buy_share_pct: float
    funding_samples: int
    funding_mean_pct: float | None = None
    funding_min_pct: float | None = None
    funding_max_pct: float | None = None
    negative_funding_count: int = 0
    oi_change_pre_peak_pct: float | None = None
    oi_change_post_peak_pct: float | None = None
    max_retail_crowding_ls: float | None = None
    min_top_vs_global_divergence_pct: float | None = None
    max_top_vs_global_divergence_pct: float | None = None
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class CohortSummary:
    """Cross-case pattern summary for one study cohort."""

    cohort_id: str
    case_count: int
    avg_max_runup_pct: float
    avg_peak_to_median_volume_ratio: float
    avg_shakeout_wicks: float
    most_common_session_utc: str
    cases_with_negative_funding: int
    cases_with_pre_peak_oi_build: int
    case_fingerprints: list[CaseFingerprint] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cohort_id": self.cohort_id,
            "case_count": self.case_count,
            "avg_max_runup_pct": self.avg_max_runup_pct,
            "avg_peak_to_median_volume_ratio": self.avg_peak_to_median_volume_ratio,
            "avg_shakeout_wicks": self.avg_shakeout_wicks,
            "most_common_session_utc": self.most_common_session_utc,
            "cases_with_negative_funding": self.cases_with_negative_funding,
            "cases_with_pre_peak_oi_build": self.cases_with_pre_peak_oi_build,
            "case_fingerprints": [c.to_dict() for c in self.case_fingerprints],
        }


def _utc_session(timestamp_ms: float) -> str:
    hour = datetime.fromtimestamp(timestamp_ms / 1000.0, tz=timezone.utc).hour
    if 0 <= hour < 8:
        return "Asia (00-08 UTC)"
    if 8 <= hour < 16:
        return "Europe (08-16 UTC)"
    return "US (16-24 UTC)"


def extract_case_fingerprint(case: CaseSpec, series: HistoricalSeries) -> CaseFingerprint:
    """Compute quantitative microstructure fingerprints from historical series."""
    klines = series.klines
    if not klines:
        return CaseFingerprint(
            cohort_id=case.cohort_id,
            symbol=case.symbol,
            binance_symbol=case.binance_symbol,
            phase_label=case.phase_label,
            candles=0,
            total_return_pct=0.0,
            max_runup_pct=0.0,
            max_drawdown_from_peak_pct=0.0,
            median_bar_quote_volume=0.0,
            peak_to_median_volume_ratio=0.0,
            shakeout_lower_wick_count=0,
            dominant_session_utc="n/a",
            session_volume_share_pct={},
            avg_taker_buy_share_pct=0.0,
            funding_samples=0,
            warnings=list(series.warnings) + ["No kline candles returned for window."],
        )

    first_open = klines[0]["open"]
    last_close = klines[-1]["close"]
    total_return_pct = ((last_close - first_open) / first_open * 100.0) if first_open > 0 else 0.0

    peak_idx = max(range(len(klines)), key=lambda i: klines[i]["high"])
    peak_high = klines[peak_idx]["high"]
    peak_ts = klines[peak_idx]["timestamp_ms"]
    min_before_peak = min(k["low"] for k in klines[: peak_idx + 1])
    max_runup_pct = (
        ((peak_high - min_before_peak) / min_before_peak * 100.0) if min_before_peak > 0 else 0.0
    )

    post_lows = [k["low"] for k in klines[peak_idx:]]
    min_after_peak = min(post_lows) if post_lows else peak_high
    max_dd_pct = ((min_after_peak - peak_high) / peak_high * 100.0) if peak_high > 0 else 0.0

    quote_vols = [k["quote_volume"] for k in klines if k["quote_volume"] > 0]
    median_vol = statistics.median(quote_vols) if quote_vols else 0.0
    max_vol = max(quote_vols) if quote_vols else 0.0
    peak_vol_ratio = (max_vol / median_vol) if median_vol > 0 else 0.0

    session_totals = {
        "Asia (00-08 UTC)": 0.0,
        "Europe (08-16 UTC)": 0.0,
        "US (16-24 UTC)": 0.0,
    }
    taker_shares: list[float] = []
    shakeout_wicks = 0
    for idx, k in enumerate(klines):
        session_totals[_utc_session(k["timestamp_ms"])] += k["quote_volume"]
        if k["quote_volume"] > 0:
            taker_shares.append(k["taker_buy_quote_volume"] / k["quote_volume"] * 100.0)
        if idx <= peak_idx and k["low"] > 0:
            body_low = min(k["open"], k["close"])
            lower_wick_pct = (body_low - k["low"]) / k["low"] * 100.0
            if lower_wick_pct >= 2.5:
                shakeout_wicks += 1

    total_vol = sum(session_totals.values())
    session_share = {
        name: round((val / total_vol * 100.0) if total_vol > 0 else 0.0, 1)
        for name, val in session_totals.items()
    }
    dominant_session = max(session_share, key=lambda name: session_share[name])
    avg_taker_buy_share = round(statistics.mean(taker_shares), 2) if taker_shares else 0.0

    fr_vals = [f["funding_rate"] * 100.0 for f in series.funding_rates]
    funding_mean = round(statistics.mean(fr_vals), 4) if fr_vals else None
    funding_min = round(min(fr_vals), 4) if fr_vals else None
    funding_max = round(max(fr_vals), 4) if fr_vals else None
    neg_funding_count = sum(1 for v in fr_vals if v < 0)

    oi_pre_pct: float | None = None
    oi_post_pct: float | None = None
    if len(series.open_interest) >= 2:
        first_oi = series.open_interest[0]["value"]
        last_oi = series.open_interest[-1]["value"]
        closest_peak_oi = min(
            series.open_interest,
            key=lambda row: abs(row["timestamp_ms"] - peak_ts),
        )["value"]
        if first_oi > 0:
            oi_pre_pct = round((closest_peak_oi - first_oi) / first_oi * 100.0, 2)
        if closest_peak_oi > 0:
            oi_post_pct = round((last_oi - closest_peak_oi) / closest_peak_oi * 100.0, 2)

    max_retail_ls = (
        round(max(row["value"] for row in series.global_ls), 3) if series.global_ls else None
    )
    min_div: float | None = None
    max_div: float | None = None
    if series.global_ls and series.top_trader_ls:
        global_by_ts = {int(r["timestamp_ms"]): r["value"] for r in series.global_ls}
        divs = []
        for row in series.top_trader_ls:
            g_val = global_by_ts.get(int(row["timestamp_ms"]))
            if g_val and g_val > 0:
                divs.append((row["value"] - g_val) / g_val * 100.0)
        if divs:
            min_div = round(min(divs), 2)
            max_div = round(max(divs), 2)

    return CaseFingerprint(
        cohort_id=case.cohort_id,
        symbol=case.symbol,
        binance_symbol=case.binance_symbol,
        phase_label=case.phase_label,
        candles=len(klines),
        total_return_pct=round(total_return_pct, 2),
        max_runup_pct=round(max_runup_pct, 2),
        max_drawdown_from_peak_pct=round(max_dd_pct, 2),
        median_bar_quote_volume=round(median_vol, 2),
        peak_to_median_volume_ratio=round(peak_vol_ratio, 2),
        shakeout_lower_wick_count=shakeout_wicks,
        dominant_session_utc=dominant_session,
        session_volume_share_pct=session_share,
        avg_taker_buy_share_pct=avg_taker_buy_share,
        funding_samples=len(fr_vals),
        funding_mean_pct=funding_mean,
        funding_min_pct=funding_min,
        funding_max_pct=funding_max,
        negative_funding_count=neg_funding_count,
        oi_change_pre_peak_pct=oi_pre_pct,
        oi_change_post_peak_pct=oi_post_pct,
        max_retail_crowding_ls=max_retail_ls,
        min_top_vs_global_divergence_pct=min_div,
        max_top_vs_global_divergence_pct=max_div,
        warnings=list(series.warnings),
    )


def summarize_cohort(
    cohort_id: str,
    fingerprints: list[CaseFingerprint],
) -> CohortSummary:
    """Aggregate case fingerprints to spot repeated microstructure patterns."""
    if not fingerprints:
        return CohortSummary(
            cohort_id=cohort_id,
            case_count=0,
            avg_max_runup_pct=0.0,
            avg_peak_to_median_volume_ratio=0.0,
            avg_shakeout_wicks=0.0,
            most_common_session_utc="n/a",
            cases_with_negative_funding=0,
            cases_with_pre_peak_oi_build=0,
            case_fingerprints=[],
        )

    session_counts: dict[str, int] = {}
    for fp in fingerprints:
        session_counts[fp.dominant_session_utc] = session_counts.get(fp.dominant_session_utc, 0) + 1
    top_session = max(session_counts, key=lambda k: session_counts[k])

    return CohortSummary(
        cohort_id=cohort_id,
        case_count=len(fingerprints),
        avg_max_runup_pct=round(statistics.mean(f.max_runup_pct for f in fingerprints), 2),
        avg_peak_to_median_volume_ratio=round(
            statistics.mean(f.peak_to_median_volume_ratio for f in fingerprints), 2
        ),
        avg_shakeout_wicks=round(
            statistics.mean(f.shakeout_lower_wick_count for f in fingerprints), 2
        ),
        most_common_session_utc=top_session,
        cases_with_negative_funding=sum(1 for f in fingerprints if f.negative_funding_count > 0),
        cases_with_pre_peak_oi_build=sum(
            1
            for f in fingerprints
            if f.oi_change_pre_peak_pct is not None and f.oi_change_pre_peak_pct >= 15.0
        ),
        case_fingerprints=fingerprints,
    )


def render_markdown_report(summaries: list[CohortSummary]) -> str:
    """Format cross-case research results as a readable Markdown report."""
    lines = ["# Historical Microstructure Cohort Report", ""]
    for summary in summaries:
        lines.extend(
            [
                f"## Cohort: `{summary.cohort_id}` ({summary.case_count} case(s))",
                "",
                f"- **Avg Max Run-up**: `{summary.avg_max_runup_pct:+.2f}%`",
                f"- **Avg Peak/Median Volume Spike**: `{summary.avg_peak_to_median_volume_ratio:.2f}x`",
                f"- **Avg Pre-Peak Shakeout Lower Wicks (>=2.5%)**: `{summary.avg_shakeout_wicks:.1f}`",
                f"- **Most Active UTC Session**: `{summary.most_common_session_utc}`",
                f"- **Cases with Negative Funding**: `{summary.cases_with_negative_funding}/{summary.case_count}`",
                f"- **Cases with Pre-Peak OI Build (>=+15%)**: `{summary.cases_with_pre_peak_oi_build}/{summary.case_count}`",
                "",
                "| Coin | Phase | Return | Max Run-up | Peak DD | Peak Vol | Shakeout Wicks | Session | OI Pre-Peak | Min Funding |",
                "|---|---|---:|---:|---:|---:|---:|---|---:|---:|",
            ]
        )
        for fp in summary.case_fingerprints:
            oi_str = f"{fp.oi_change_pre_peak_pct:+.1f}%" if fp.oi_change_pre_peak_pct is not None else "n/a"
            fr_str = f"{fp.funding_min_pct:+.4f}%" if fp.funding_min_pct is not None else "n/a"
            lines.append(
                f"| {fp.symbol} ({fp.binance_symbol}) | {fp.phase_label or '-'} "
                f"| {fp.total_return_pct:+.1f}% | {fp.max_runup_pct:+.1f}% "
                f"| {fp.max_drawdown_from_peak_pct:+.1f}% | {fp.peak_to_median_volume_ratio:.1f}x "
                f"| {fp.shakeout_lower_wick_count} | {fp.dominant_session_utc} | {oi_str} | {fr_str} |"
            )
        lines.append("")
    return "\n".join(lines)
