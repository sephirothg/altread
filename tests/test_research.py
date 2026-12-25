"""Unit tests for the isolated research/ historical cohort module."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from research.fingerprint import extract_case_fingerprint, render_markdown_report, summarize_cohort
from research.history_fetcher import load_cohort_cases
from research.run_study import build_mock_series, run_study


class TestResearchModule(unittest.TestCase):
    def test_load_example_cases(self) -> None:
        cohorts = load_cohort_cases(Path("research/cases.example.json"))
        self.assertIn("COHORT_EXAMPLE", cohorts)
        self.assertEqual([c.symbol for c in cohorts["COHORT_EXAMPLE"]], ["LAB", "4"])

    def test_fingerprint_extracts_shakeouts_runup_oi_and_funding(self) -> None:
        cases = load_cohort_cases(Path("research/cases.example.json"))["COHORT_EXAMPLE"]
        series = build_mock_series(cases[0])
        fp = extract_case_fingerprint(cases[0], series)

        self.assertEqual(fp.candles, 48)
        self.assertGreater(fp.max_runup_pct, 30.0)
        self.assertLess(fp.max_drawdown_from_peak_pct, 0.0)
        self.assertGreaterEqual(fp.shakeout_lower_wick_count, 2)
        self.assertGreater(fp.peak_to_median_volume_ratio, 3.0)
        self.assertGreater(fp.negative_funding_count, 0)
        self.assertIsNotNone(fp.oi_change_pre_peak_pct)
        assert fp.oi_change_pre_peak_pct is not None
        self.assertGreater(fp.oi_change_pre_peak_pct, 50.0)

        summary = summarize_cohort("COHORT_EXAMPLE", [fp])
        md = render_markdown_report([summary])
        self.assertIn("COHORT_EXAMPLE", md)
        self.assertIn("LABUSDT", md)

    def test_run_study_mock_writes_markdown_and_json_reports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_md = Path(tmp) / "report.md"
            out_json = Path(tmp) / "report.json"
            summaries = run_study(
                cases_path=Path("research/cases.example.json"),
                output_md=out_md,
                output_json=out_json,
                use_mock=True,
            )
            self.assertEqual(len(summaries), 1)
            self.assertEqual(summaries[0].case_count, 2)
            self.assertTrue(out_md.is_file())
            self.assertTrue(out_json.is_file())


if __name__ == "__main__":
    unittest.main()
