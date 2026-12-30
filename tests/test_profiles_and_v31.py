"""Unit tests for v3.1 neutral microstructure profiles, private local config fallback, and strict gating."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from config.settings import Layer1Config, Layer1Thresholds
from config.watchlist import CoinConfig
from layer1.detector import AnomalyDetector
from layer1.launch_scorer import LaunchScorer
from layer1.profiles import (
    BUILTIN_PROFILES,
    DEFAULT_PROFILE,
    ProfileResolver,
    get_profile,
)
from layer1.risk_scorer import RiskScorer
from utils.models import MarketSnapshot

NOW = datetime(2026, 12, 30, 0, 0, tzinfo=timezone.utc)


def _snap(
    symbol: str = "DEMO",
    *,
    price: float = 1.0,
    low_30d: float | None = 0.4,
    high_30d: float | None = 1.2,
    global_ls: float | None = 1.1,
    top_ls: float | None = 1.3,
    funding_rate: float | None = 0.00005,
    ms: dict | None = None,
    oc: dict | None = None,
) -> MarketSnapshot:
    extra: dict = {}
    if ms is not None:
        extra["microstructure"] = ms
    if oc is not None:
        extra["onchain_flow"] = oc
    return MarketSnapshot(
        symbol=symbol,
        binance_symbol=f"{symbol}USDT",
        timestamp=NOW,
        price=price,
        volume_24h=10_000_000.0,
        quote_volume_24h=10_000_000.0,
        open_interest=5_000_000.0,
        open_interest_value=5_000_000.0 * price,
        long_short_ratio=global_ls,
        top_trader_long_short_ratio=top_ls,
        funding_rate=funding_rate,
        low_30d=low_30d,
        high_30d=high_30d,
        extra_signals=extra,
    )


class TestNeutralProfileEngine(unittest.TestCase):
    def test_missing_or_corrupt_local_config_falls_back_to_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "profiles.local.json"
            resolver_missing = ProfileResolver(local_config_path=missing)
            coin = CoinConfig(symbol="UNMAPPED", binance_symbol="UNMAPPEDUSDT")
            self.assertEqual(resolver_missing.resolve(coin), DEFAULT_PROFILE)

            corrupt = Path(tmp) / "corrupt.json"
            corrupt.write_text("{not valid json", encoding="utf-8")
            resolver_corrupt = ProfileResolver(local_config_path=corrupt)
            self.assertEqual(resolver_corrupt.resolve(coin), DEFAULT_PROFILE)

            valid = Path(tmp) / "valid.json"
            valid.write_text(
                json.dumps(
                    {
                        "default_profile": "default",
                        "symbol_profiles": {
                            "ALPHA": "high_control_box",
                            "BETA": "unknown_profile_name",
                        },
                    }
                ),
                encoding="utf-8",
            )
            resolver_valid = ProfileResolver(local_config_path=valid)
            self.assertEqual(
                resolver_valid.resolve(CoinConfig(symbol="ALPHA", binance_symbol="ALPHAUSDT")).name,
                "high_control_box",
            )
            self.assertEqual(
                resolver_valid.resolve(CoinConfig(symbol="BETA", binance_symbol="BETAUSDT")),
                DEFAULT_PROFILE,
            )
            self.assertEqual(resolver_valid.resolve(coin), DEFAULT_PROFILE)

    def test_default_profile_matches_baseline_without_new_profile_side_effects(self) -> None:
        """Default profile must NOT activate profile-only climax/guillotine/shield/crowding rules."""
        risk_scorer = RiskScorer()
        launch_scorer = LaunchScorer()
        thresholds = Layer1Thresholds()

        # 1) Washout shield does NOT trigger on default (stays P0)
        washout = _snap(
            price=0.17,
            low_30d=0.08,
            high_30d=0.24,
            global_ls=1.07,
            top_ls=2.47,
            ms={
                "regime_4h": "bearish",
                "two_4h_below_ema20": True,
                "two_4h_below_ema50": True,
                "high_72h": 0.24,
                "bar4h_change_pct": -6.5,
                "oi_change_24h_pct": -13.5,
                "oi_change_48h_pct": -0.1,
                "ls_change_24h_pct": 35.0,
                "tls_change_24h_pct": 2.0,
                "tls_change_48h_pct": 4.0,
            },
        )
        r_none = risk_scorer.evaluate(washout, [], thresholds)
        r_def = risk_scorer.evaluate(washout, [], thresholds, profile=DEFAULT_PROFILE)
        self.assertEqual(r_none.tier, "P0")
        self.assertEqual(r_none.to_dict(), r_def.to_dict())

        # 2) Retail crowding veto does NOT trigger on default when strong OI >= 10%
        crowded = _snap(
            price=0.018,
            low_30d=0.0075,
            high_30d=0.019,
            global_ls=2.12,
            top_ls=1.33,
            ms={
                "regime_4h": "bullish",
                "ema_ribbon_gap_pct": 3.0,
                "broke_7d_high": True,
                "low_7d": 0.0145,
                "bar4h_open": 0.0166,
                "bar4h_close": 0.0180,
                "bar4h_change_pct": 8.4,
                "bar4h_vol_mult_7d": 4.2,
                "oi_change_4h_pct": 12.0,
                "oi_change_12h_pct": 14.0,
                "ls_change_4h_pct": -1.4,
            },
        )
        l_none = launch_scorer.evaluate(crowded)
        l_def = launch_scorer.evaluate(crowded, profile=DEFAULT_PROFILE)
        self.assertEqual(l_none.to_dict(), l_def.to_dict())
        self.assertFalse(l_def.fake_breakout_trap)

    def test_high_control_box_climax_depth_guarded_guillotine_crowding_and_coiled_box(self) -> None:
        prof = get_profile("high_control_box")
        risk_scorer = RiskScorer()
        launch_scorer = LaunchScorer()
        thresholds = Layer1Thresholds()

        # 1) Climax drain top -> P0 + hard_exit
        climax = _snap(
            price=15.4,
            low_30d=1.0,
            high_30d=22.2,
            global_ls=0.52,
            top_ls=1.07,
            funding_rate=-0.0114,
            ms={
                "regime_4h": "bullish",
                "ema20_4h": 13.0,
                "high_72h": 22.2,
                "bar4h_change_pct": -30.4,
                "oi_change_24h_pct": -24.6,
                "oi_change_48h_pct": -51.4,
                "ls_change_24h_pct": 25.0,
            },
        )
        r_climax = risk_scorer.evaluate(climax, [], thresholds, profile=prof)
        self.assertEqual(r_climax.tier, "P0")
        self.assertIn("struct_climax_drain_top", {f.code for f in r_climax.factors})
        self.assertTrue(r_climax.to_dict()["hard_exit"])

        # 2) Depth-guarded guillotine: fires at -40% high-zone drop, BLOCKED at -75% exhausted bottom!
        guil_fresh = _snap(
            price=6.7,
            low_30d=2.0,
            high_30d=11.5,
            global_ls=1.98,
            top_ls=0.90,
            ms={
                "regime_4h": "neutral",
                "ema20_4h": 9.5,
                "high_72h": 11.5,  # -41.7% > -65%, mult_30d=3.35 >= 1.8
                "bar4h_change_pct": -28.0,
                "oi_change_24h_pct": 38.0,
                "oi_change_48h_pct": 25.0,
                "ls_change_24h_pct": 120.0,
            },
        )
        r_gf = risk_scorer.evaluate(guil_fresh, [], thresholds, profile=prof)
        self.assertEqual(r_gf.tier, "P0")
        self.assertIn("struct_guillotine_oi_surge", {f.code for f in r_gf.factors})

        guil_bottom = _snap(
            price=0.22,
            low_30d=0.20,
            high_30d=1.20,
            global_ls=2.80,
            top_ls=1.25,
            ms={
                "regime_4h": "neutral",
                "ema20_4h": 0.45,
                "high_72h": 1.20,  # -81.7% <= -65% exhausted bottom!
                "bar4h_change_pct": -25.0,
                "oi_change_24h_pct": 63.0,
                "oi_change_48h_pct": 120.0,
            },
        )
        r_gb = risk_scorer.evaluate(guil_bottom, [], thresholds, profile=prof)
        self.assertNotIn("struct_guillotine_oi_surge", {f.code for f in r_gb.factors})

        # 3) Overheated retail crowding veto blocks bounce in high_control_box
        overheated = _snap(
            price=0.018,
            low_30d=0.0075,
            high_30d=0.019,
            global_ls=2.12,
            top_ls=1.33,
            ms={
                "regime_4h": "bullish",
                "ema_ribbon_gap_pct": 3.0,
                "broke_7d_high": True,
                "low_7d": 0.0145,
                "bar4h_open": 0.0166,
                "bar4h_close": 0.0180,
                "bar4h_change_pct": 8.4,
                "bar4h_vol_mult_7d": 4.2,
                "oi_change_4h_pct": 12.0,
                "oi_change_12h_pct": 14.0,
                "ls_change_4h_pct": -1.4,
            },
        )
        l_oh = launch_scorer.evaluate(overheated, profile=prof)
        self.assertFalse(l_oh.should_alert)
        self.assertTrue(l_oh.fake_breakout_trap)

        # 4) Coiled box silent BASE_WATCH and coiled box breakout IGNITION
        coiled_quiet = _snap(
            price=0.0329,
            low_30d=0.029,
            high_30d=0.038,
            global_ls=1.06,
            top_ls=4.20,
            ms={
                "oi_to_24h_vol_ratio": 1.95,
                "peak_oi_to_24h_vol_ratio": 2.10,
                "regime_4h": "bearish",
                "ema_ribbon_gap_pct": 2.4,
                "bar4h_change_pct": 0.2,
                "bar4h_vol_mult_7d": 0.25,
                "washout_low_72h": 0.0310,
            },
        )
        l_q = launch_scorer.evaluate(coiled_quiet, profile=prof)
        self.assertEqual(l_q.stage, "BASE_WATCH")
        self.assertFalse(l_q.should_alert)

        coiled_brk = _snap(
            price=0.0388,
            low_30d=0.029,
            high_30d=0.039,
            global_ls=0.92,
            top_ls=4.20,
            ms={
                "oi_to_24h_vol_ratio": 1.55,
                "peak_oi_to_24h_vol_ratio": 2.10,
                "regime_4h": "neutral",
                "ema20_4h": 0.0350,
                "ema50_4h": 0.0355,
                "ema_ribbon_gap_pct": 1.4,
                "high_7d": 0.0381,
                "low_7d": 0.0295,
                "broke_7d_high": True,
                "bar4h_open": 0.0345,
                "bar4h_close": 0.0388,
                "bar4h_change_pct": 12.5,
                "bar4h_vol_mult_7d": 5.2,
                "oi_change_4h_pct": 14.0,
                "oi_change_12h_pct": 15.0,
                "ls_change_4h_pct": -13.0,
                "washout_low_72h": 0.0320,
            },
        )
        l_b = launch_scorer.evaluate(coiled_brk, profile=prof)
        self.assertTrue(l_b.should_alert)
        self.assertEqual(l_b.stage, "IGNITION")

    def test_washout_shield_requires_strict_non_null_telemetry(self) -> None:
        """Missing OI or TLS telemetry must NEVER trigger washout dampening from P0."""
        prof = get_profile("oi_expanding_breakout")
        scorer = RiskScorer()
        thresholds = Layer1Thresholds()

        full_ms = {
            "regime_4h": "bearish",
            "two_4h_below_ema20": True,
            "two_4h_below_ema50": True,
            "high_72h": 0.24,
            "bar4h_change_pct": -6.5,
            "oi_change_24h_pct": -13.5,
            "oi_change_48h_pct": -0.1,
            "ls_change_24h_pct": 35.0,
            "tls_change_24h_pct": 2.0,
            "tls_change_48h_pct": 4.0,
        }
        snap_ok = _snap(price=0.17, low_30d=0.08, high_30d=0.24, global_ls=1.07, top_ls=2.47, ms=dict(full_ms))
        r_ok = scorer.evaluate(snap_ok, [], thresholds, profile=prof)
        self.assertEqual(r_ok.tier, "P1")
        self.assertTrue(r_ok.dampened_from_p0)

        # Missing tls_24h -> strict non-null check fails -> stays P0!
        ms_missing_tls = dict(full_ms)
        del ms_missing_tls["tls_change_24h_pct"]
        snap_missing = _snap(price=0.17, low_30d=0.08, high_30d=0.24, global_ls=1.07, top_ls=2.47, ms=ms_missing_tls)
        r_miss = scorer.evaluate(snap_missing, [], thresholds, profile=prof)
        self.assertEqual(r_miss.tier, "P0")
        self.assertFalse(r_miss.dampened_from_p0)

    def test_pullback_no_chase_and_wide_oi_washout_profiles(self) -> None:
        launch_scorer = LaunchScorer()
        risk_scorer = RiskScorer()
        thresholds = Layer1Thresholds()

        # pullback_no_chase: +18% single-bar spike -> silent overextended_watch; washout shield stays OFF
        pnc = get_profile("pullback_no_chase")
        spike = _snap(
            price=1.18,
            low_30d=0.90,
            high_30d=1.20,
            global_ls=1.20,
            top_ls=1.50,
            ms={
                "regime_4h": "bullish",
                "broke_7d_high": True,
                "low_7d": 0.95,
                "bar4h_open": 1.00,
                "bar4h_close": 1.18,
                "bar4h_change_pct": 18.0,
                "bar4h_vol_mult_7d": 12.0,
                "oi_change_4h_pct": 15.0,
                "oi_change_12h_pct": 18.0,
                "ls_change_4h_pct": -10.0,
            },
        )
        res_spike = launch_scorer.evaluate(spike, profile=pnc)
        self.assertFalse(res_spike.should_alert)
        self.assertTrue(res_spike.overextended_watch)

        # pullback_no_chase must NOT shield washout P0
        fast_top = _snap(
            price=0.17,
            low_30d=0.08,
            high_30d=0.24,
            global_ls=1.07,
            top_ls=2.47,
            ms={
                "regime_4h": "bearish",
                "two_4h_below_ema20": True,
                "two_4h_below_ema50": True,
                "high_72h": 0.24,
                "bar4h_change_pct": -6.5,
                "oi_change_24h_pct": -13.5,
                "oi_change_48h_pct": -0.1,
                "ls_change_24h_pct": 35.0,
                "tls_change_24h_pct": 2.0,
                "tls_change_48h_pct": 4.0,
            },
        )
        self.assertEqual(risk_scorer.evaluate(fast_top, [], thresholds, profile=pnc).tier, "P0")

        # wide_oi_washout: high-GLS breakout NOT vetoed; 72h OI unwind <= -22% triggers P0
        wow = get_profile("wide_oi_washout")
        high_gls = _snap(
            price=0.018,
            low_30d=0.009,
            high_30d=0.019,
            global_ls=3.20,
            top_ls=1.40,
            ms={
                "regime_4h": "bullish",
                "ema_ribbon_gap_pct": 2.0,
                "broke_7d_high": True,
                "low_7d": 0.015,
                "bar4h_open": 0.0165,
                "bar4h_close": 0.0180,
                "bar4h_change_pct": 9.1,
                "bar4h_vol_mult_7d": 5.0,
                "oi_change_4h_pct": 14.0,
                "oi_change_12h_pct": 16.0,
                "ls_change_4h_pct": -2.0,
            },
        )
        self.assertFalse(launch_scorer.evaluate(high_gls, profile=wow).fake_breakout_trap)

        oi72_exit = _snap(
            price=0.18,
            low_30d=0.08,
            high_30d=0.25,
            global_ls=1.80,
            top_ls=1.20,
            ms={
                "regime_4h": "bearish",
                "two_4h_below_ema20": True,
                "two_4h_below_ema50": True,
                "high_72h": 0.25,
                "bar4h_change_pct": -4.0,
                "oi_change_24h_pct": -8.0,
                "oi_change_48h_pct": -14.0,
                "oi_change_72h_pct": -24.5,
                "ls_change_24h_pct": 8.0,
                "tls_change_24h_pct": -5.0,
            },
        )
        r_72 = risk_scorer.evaluate(oi72_exit, [], thresholds, profile=wow)
        self.assertEqual(r_72.tier, "P0")
        self.assertIn("oi_native_72h_unwind", {f.code for f in r_72.factors})

    def test_detector_uses_isolated_temp_profile_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "profiles.local.json"
            cfg_path.write_text(
                json.dumps({"symbol_profiles": {"SYNTH": "pullback_no_chase"}}),
                encoding="utf-8",
            )
            det = AnomalyDetector(
                Layer1Config(),
                rules=[],
                profile_resolver=ProfileResolver(local_config_path=cfg_path),
            )
            coin = CoinConfig(symbol="SYNTH", binance_symbol="SYNTHUSDT")
            spike = _snap(
                "SYNTH",
                price=1.18,
                low_30d=0.90,
                high_30d=1.20,
                global_ls=1.20,
                top_ls=1.50,
                ms={
                    "regime_4h": "bullish",
                    "broke_7d_high": True,
                    "low_7d": 0.95,
                    "bar4h_open": 1.00,
                    "bar4h_close": 1.18,
                    "bar4h_change_pct": 18.0,
                    "bar4h_vol_mult_7d": 12.0,
                    "oi_change_4h_pct": 15.0,
                    "oi_change_12h_pct": 18.0,
                    "ls_change_4h_pct": -10.0,
                },
            )
            # Blocked as overextended_watch under pullback_no_chase -> no TriggerEvent
            self.assertIsNone(det.evaluate(coin, spike))
            self.assertTrue(spike.extra_signals["launch_assessment"]["overextended_watch"])
            self.assertEqual(len(BUILTIN_PROFILES), 5)


if __name__ == "__main__":
    unittest.main()
