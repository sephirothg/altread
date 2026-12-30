"""Unit tests for v3.1 neutral microstructure profiles, private local config fallback, and strict gating."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config.settings import Layer1Config, Layer1Thresholds
from config.watchlist import CoinConfig
from layer1.detector import AnomalyDetector
from layer1.launch_scorer import LaunchScorer
from layer1.profiles import (
    BUILTIN_PROFILES,
    DEFAULT_LOCAL_PROFILES_PATH,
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
    timestamp: datetime = NOW,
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
        timestamp=timestamp,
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
    def test_missing_or_corrupt_local_config_atomically_resets_to_global_default(self) -> None:
        # Repo-root anchored path check (must be absolute, not CWD-relative)
        self.assertTrue(DEFAULT_LOCAL_PROFILES_PATH.is_absolute())
        self.assertEqual(DEFAULT_LOCAL_PROFILES_PATH.name, "profiles.local.json")
        self.assertEqual(DEFAULT_LOCAL_PROFILES_PATH.parent.name, "config")

        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "profiles.local.json"
            resolver_missing = ProfileResolver(local_config_path=missing)
            coin = CoinConfig(symbol="UNMAPPED", binance_symbol="UNMAPPEDUSDT")
            self.assertEqual(resolver_missing.resolve(coin), DEFAULT_PROFILE)
            self.assertTrue(resolver_missing.config_valid)

            corrupt = Path(tmp) / "corrupt.json"
            corrupt.write_text("{not valid json", encoding="utf-8")
            resolver_corrupt = ProfileResolver(local_config_path=corrupt)
            self.assertEqual(resolver_corrupt.resolve(coin), DEFAULT_PROFILE)
            self.assertFalse(resolver_corrupt.config_valid)

            # Corrupt mapping with non-default default_profile -> ENTIRE config MUST reset to global default!
            broken_schema = Path(tmp) / "broken_schema.json"
            broken_schema.write_text(
                json.dumps(
                    {
                        "default_profile": "high_control_box",
                        "symbol_profiles": {
                            "ALPHA": "high_control_box",
                            "BETA": "unknown_profile_name",
                        },
                    }
                ),
                encoding="utf-8",
            )
            resolver_broken = ProfileResolver(local_config_path=broken_schema)
            self.assertFalse(resolver_broken.config_valid)
            self.assertEqual(resolver_broken.resolve(CoinConfig(symbol="ALPHA", binance_symbol="ALPHAUSDT")), DEFAULT_PROFILE)
            self.assertEqual(resolver_broken.resolve(coin), DEFAULT_PROFILE)

            # Valid config resolves mapped coins cleanly and ignores custom_metadata override attempts
            valid = Path(tmp) / "valid.json"
            valid.write_text(
                json.dumps(
                    {
                        "default_profile": "default",
                        "symbol_profiles": {
                            "ALPHA": "high_control_box",
                        },
                    }
                ),
                encoding="utf-8",
            )
            resolver_valid = ProfileResolver(local_config_path=valid)
            self.assertTrue(resolver_valid.config_valid)
            self.assertEqual(
                resolver_valid.resolve(CoinConfig(symbol="ALPHA", binance_symbol="ALPHAUSDT")).name,
                "high_control_box",
            )
            coin_bypass = CoinConfig(
                symbol="UNMAPPED",
                binance_symbol="UNMAPPEDUSDT",
                custom_metadata={"profile": "high_control_box"},
            )
            self.assertEqual(resolver_valid.resolve(coin_bypass), DEFAULT_PROFILE)

    def test_unknown_config_keys_reject_and_atomically_fallback_to_default(self) -> None:
        """Unknown keys at top-level, symbol rule, or schedule item must fail closed to global default."""
        with tempfile.TemporaryDirectory() as tmp:
            # 1) Misspelled 'effective_form' (2099 rule must NEVER activate early; config_valid=False)
            typo_eff = Path(tmp) / "typo_effective_form.json"
            typo_eff.write_text(
                json.dumps(
                    {
                        "default_profile": "default",
                        "symbol_profiles": {
                            "SYNTH_FUTURE": {
                                "profile": "high_control_box",
                                "effective_form": "2099-01-01T00:00:00Z",
                                "fallback": "default",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            r_typo_eff = ProfileResolver(local_config_path=typo_eff)
            self.assertFalse(r_typo_eff.config_valid)
            self.assertEqual(
                r_typo_eff.resolve(CoinConfig(symbol="SYNTH_FUTURE", binance_symbol="SYNTH_FUTUREUSDT"), as_of=NOW),
                DEFAULT_PROFILE,
            )

            # 2) Misspelled top-level 'symbol_profile' (missing 's') with non-default default_profile ->
            #    ENTIRE resolver must atomically fall back to global default!
            typo_top = Path(tmp) / "typo_top_level.json"
            typo_top.write_text(
                json.dumps(
                    {
                        "default_profile": "high_control_box",
                        "symbol_profile": {"SYNTH_A": "pullback_no_chase"},
                    }
                ),
                encoding="utf-8",
            )
            r_typo_top = ProfileResolver(local_config_path=typo_top)
            self.assertFalse(r_typo_top.config_valid)
            self.assertEqual(
                r_typo_top.resolve(CoinConfig(symbol="SYNTH_A", binance_symbol="SYNTH_AUSDT"), as_of=NOW),
                DEFAULT_PROFILE,
            )
            self.assertEqual(
                r_typo_top.resolve(CoinConfig(symbol="ANY_OTHER", binance_symbol="ANY_OTHERUSDT"), as_of=NOW),
                DEFAULT_PROFILE,
            )

            # 3) Unknown key inside a schedule item -> atomic fallback to global default
            typo_sched = Path(tmp) / "typo_sched_item.json"
            typo_sched.write_text(
                json.dumps(
                    {
                        "default_profile": "pullback_no_chase",
                        "symbol_profiles": {
                            "SYNTH_S": {
                                "fallback": "default",
                                "schedule": [
                                    {
                                        "effective_from": "2026-12-01T00:00:00Z",
                                        "profile": "high_control_box",
                                        "extra_unknown": True,
                                    }
                                ],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            r_typo_sched = ProfileResolver(local_config_path=typo_sched)
            self.assertFalse(r_typo_sched.config_valid)
            self.assertEqual(
                r_typo_sched.resolve(CoinConfig(symbol="SYNTH_S", binance_symbol="SYNTH_SUSDT"), as_of=NOW),
                DEFAULT_PROFILE,
            )

            # 4) Whitelisted '_comment' top-level metadata key remains valid
            commented = Path(tmp) / "commented.json"
            commented.write_text(
                json.dumps(
                    {
                        "_comment": "Neutral local profile mapping",
                        "default_profile": "default",
                        "symbol_profiles": {"SYNTH_OK": "oi_expanding_breakout"},
                    }
                ),
                encoding="utf-8",
            )
            r_ok = ProfileResolver(local_config_path=commented)
            self.assertTrue(r_ok.config_valid)
            self.assertEqual(
                r_ok.resolve(CoinConfig(symbol="SYNTH_OK", binance_symbol="SYNTH_OKUSDT"), as_of=NOW).name,
                "oi_expanding_breakout",
            )

    def test_real_symbol_causal_effective_from_schedule(self) -> None:
        """Real symbol key supports causal effective_from switching without fake aliases."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "scheduled.json"
            cfg.write_text(
                json.dumps(
                    {
                        "default_profile": "default",
                        "symbol_profiles": {
                            "SYNTH_SCHED": {
                                "profile": "high_control_box",
                                "effective_from": "2026-12-01T00:00:00Z",
                                "fallback": "pullback_no_chase",
                            },
                            "SYNTH_LIST": [
                                {"effective_from": "2026-06-01T00:00:00Z", "profile": "oi_expanding_breakout"},
                                {"effective_from": "2026-10-01T00:00:00Z", "profile": "wide_oi_washout"},
                            ],
                        },
                    }
                ),
                encoding="utf-8",
            )
            resolver = ProfileResolver(local_config_path=cfg)
            self.assertTrue(resolver.config_valid)
            c1 = CoinConfig(symbol="SYNTH_SCHED", binance_symbol="SYNTH_SCHEDUSDT")
            c2 = CoinConfig(symbol="SYNTH_LIST", binance_symbol="SYNTH_LISTUSDT")

            t_before = datetime(2026, 8, 21, 12, 0, tzinfo=timezone.utc)
            t_exact = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
            t_after = datetime(2026, 12, 27, 4, 0, tzinfo=timezone.utc)

            self.assertEqual(resolver.resolve(c1, as_of=t_before).name, "pullback_no_chase")
            self.assertEqual(resolver.resolve(c1, as_of=t_exact).name, "high_control_box")
            self.assertEqual(resolver.resolve(c1, as_of=t_after).name, "high_control_box")

            self.assertEqual(resolver.resolve(c2, as_of=datetime(2026, 5, 1, tzinfo=timezone.utc)).name, "default")
            self.assertEqual(resolver.resolve(c2, as_of=datetime(2026, 7, 1, tzinfo=timezone.utc)).name, "oi_expanding_breakout")
            self.assertEqual(resolver.resolve(c2, as_of=datetime(2026, 11, 1, tzinfo=timezone.utc)).name, "wide_oi_washout")

    def test_default_profile_strict_isolation_with_missing_top_ls_and_backfill_present(self) -> None:
        """Default profile must NOT backfill top_ls from ms['tls_now'] or read new aligned/native fields."""
        launch_scorer = LaunchScorer()
        risk_scorer = RiskScorer()
        thresholds = Layer1Thresholds()

        # Adversarial case: top_trader_long_short_ratio=None, ms['tls_now']=0.65 (which would trigger
        # whale-net-short veto under non-default backfill). Default must stay IGNITION!
        snap_missing_tls = _snap(
            symbol="SYNTH_DEF",
            price=0.055,
            low_30d=0.045,
            high_30d=0.056,
            global_ls=1.40,
            top_ls=None,
            funding_rate=-0.0005,
            ms={
                "oi_to_24h_vol_ratio": 1.60,
                "peak_oi_to_24h_vol_ratio": 2.20,
                "regime_4h": "bullish",
                "ema20_4h": 0.049,
                "ema50_4h": 0.047,
                "ema_ribbon_gap_pct": 1.5,
                "high_7d": 0.052,
                "low_7d": 0.046,
                "broke_7d_high": True,
                "bar4h_open": 0.049,
                "bar4h_close": 0.055,
                "bar4h_change_pct": 12.2,
                "bar4h_vol_mult_7d": 7.5,
                "oi_change_4h_pct": 16.0,
                "oi_change_12h_pct": 22.0,
                "ls_change_4h_pct": -14.0,
                "tls_now": 0.65,
            },
        )
        res_def = launch_scorer.evaluate(snap_missing_tls, profile=DEFAULT_PROFILE)
        self.assertEqual(res_def.stage, "IGNITION")
        self.assertTrue(res_def.should_alert)
        self.assertGreaterEqual(res_def.confidence_pct, 85)

        # Under oi_expanding_breakout, tls_now backfill IS allowed and triggers whale-net-short veto
        res_oie = launch_scorer.evaluate(snap_missing_tls, profile=get_profile("oi_expanding_breakout"))
        self.assertFalse(res_oie.should_alert)

        # Default RiskScorer must ignore new aligned/native fields
        snap_risk = _snap(
            price=0.18,
            low_30d=0.08,
            high_30d=0.25,
            global_ls=1.80,
            top_ls=None,
            ms={
                "regime_4h": "bearish",
                "two_4h_below_ema20": True,
                "two_4h_below_ema50": True,
                "high_72h": 0.25,
                "bar4h_change_pct": -4.0,
                "oi_change_24h_pct": -4.0,
                "oi_change_48h_pct": -4.0,
                "oi_change_24h_native_pct": -10.0,
                "oi_change_72h_native_pct": -30.0,
                "tls_now": 0.70,
                "tls_change_24h_aligned_pct": -30.0,
            },
        )
        r_none = risk_scorer.evaluate(snap_risk, [], thresholds)
        r_def = risk_scorer.evaluate(snap_risk, [], thresholds, profile=DEFAULT_PROFILE)
        self.assertEqual(r_none.to_dict(), r_def.to_dict())
        self.assertNotIn("oi_native_72h_unwind", {f.code for f in r_def.factors})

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

        # 1) Climax drain top -> P0 + hard_exit (strictly requires native timestamp-aligned OI)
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
                "oi_change_24h_native_pct": -24.6,
                "oi_change_48h_native_pct": -51.4,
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
                "oi_change_24h_native_pct": 38.0,
                "oi_change_48h_native_pct": 25.0,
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
                "oi_change_24h_native_pct": 63.0,
                "oi_change_48h_native_pct": 120.0,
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
        """Washout shield & v3.1 risk branches must require native/aligned telemetry and reject legacy/USD fallbacks."""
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
            "oi_change_24h_native_pct": -13.5,
            "oi_change_48h_native_pct": -0.1,
            "ls_change_24h_pct": 35.0,
            "tls_change_24h_pct": 2.0,
            "tls_change_48h_pct": 4.0,
            "tls_change_24h_aligned_pct": 2.0,
            "tls_change_48h_aligned_pct": 4.0,
        }
        snap_ok = _snap(price=0.17, low_30d=0.08, high_30d=0.24, global_ls=1.07, top_ls=2.47, ms=dict(full_ms))
        r_ok = scorer.evaluate(snap_ok, [], thresholds, profile=prof)
        self.assertEqual(r_ok.tier, "P1")
        self.assertTrue(r_ok.dampened_from_p0)

        # Fault-injection 1: aligned TLS + native 24h/48h OI are None, while legacy USD OI & legacy TLS (+2%/+4%) exist ->
        # MUST stay P0 and NEVER downgrade to P1!
        ms_legacy_usd_only = {
            "regime_4h": "bearish",
            "two_4h_below_ema20": True,
            "two_4h_below_ema50": True,
            "high_72h": 0.24,
            "bar4h_change_pct": -6.5,
            "oi_change_unit": "usd_notional_fallback",
            "oi_change_24h_pct": -13.5,
            "oi_change_48h_pct": -0.1,
            "oi_change_24h_native_pct": None,
            "oi_change_48h_native_pct": None,
            "ls_change_24h_pct": 35.0,
            "tls_change_24h_pct": 2.0,
            "tls_change_48h_pct": 4.0,
            "tls_change_24h_aligned_pct": None,
            "tls_change_48h_aligned_pct": None,
        }
        r_legacy = scorer.evaluate(
            _snap(price=0.17, low_30d=0.08, high_30d=0.24, global_ls=1.07, top_ls=2.47, ms=ms_legacy_usd_only),
            [],
            thresholds,
            profile=prof,
        )
        self.assertEqual(r_legacy.tier, "P0")
        self.assertFalse(r_legacy.dampened_from_p0)

        # Fault-injection 2: native OI present, but aligned TLS missing (legacy TLS still +2%/+4%) -> MUST stay P0!
        ms_missing_aligned_tls = dict(full_ms)
        ms_missing_aligned_tls["tls_change_24h_aligned_pct"] = None
        r_miss_tls = scorer.evaluate(
            _snap(price=0.17, low_30d=0.08, high_30d=0.24, global_ls=1.07, top_ls=2.47, ms=ms_missing_aligned_tls),
            [],
            thresholds,
            profile=prof,
        )
        self.assertEqual(r_miss_tls.tier, "P0")
        self.assertFalse(r_miss_tls.dampened_from_p0)

        # Fault-injection 3: aligned TLS present, but native 48h OI missing -> MUST stay P0!
        ms_missing_nat_oi = dict(full_ms)
        ms_missing_nat_oi["oi_change_48h_native_pct"] = None
        r_miss_oi = scorer.evaluate(
            _snap(price=0.17, low_30d=0.08, high_30d=0.24, global_ls=1.07, top_ls=2.47, ms=ms_missing_nat_oi),
            [],
            thresholds,
            profile=prof,
        )
        self.assertEqual(r_miss_oi.tier, "P0")
        self.assertFalse(r_miss_oi.dampened_from_p0)

        # Fault-injection 4: climax_drain_top & guillotine reject USD/legacy-only OI when native fields are None
        box_prof = get_profile("high_control_box")
        climax_no_native = _snap(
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
                "oi_change_unit": "usd_notional_fallback",
                "oi_change_24h_pct": -24.6,
                "oi_change_48h_pct": -51.4,
                "oi_change_24h_native_pct": None,
                "oi_change_48h_native_pct": None,
            },
        )
        self.assertNotIn(
            "struct_climax_drain_top",
            {f.code for f in scorer.evaluate(climax_no_native, [], thresholds, profile=box_prof).factors},
        )

        guil_no_native = _snap(
            price=6.7,
            low_30d=2.0,
            high_30d=11.5,
            global_ls=1.98,
            top_ls=0.90,
            ms={
                "regime_4h": "neutral",
                "ema20_4h": 9.5,
                "high_72h": 11.5,
                "bar4h_change_pct": -28.0,
                "oi_change_unit": "usd_notional_fallback",
                "oi_change_24h_pct": 38.0,
                "oi_change_24h_native_pct": None,
                "ls_change_24h_pct": 120.0,
            },
        )
        self.assertNotIn(
            "struct_guillotine_oi_surge",
            {f.code for f in scorer.evaluate(guil_no_native, [], thresholds, profile=box_prof).factors},
        )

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
                "oi_change_24h_native_pct": -8.0,
                "oi_change_72h_native_pct": -24.5,
                "ls_change_24h_pct": 8.0,
                "tls_change_24h_pct": -5.0,
            },
        )
        r_72 = risk_scorer.evaluate(oi72_exit, [], thresholds, profile=wow)
        self.assertEqual(r_72.tier, "P0")
        self.assertIn("oi_native_72h_unwind", {f.code for f in r_72.factors})

    def test_fail_closed_missing_telemetry_guards_for_guillotine_and_72h_unwind(self) -> None:
        """Missing TLS must never trigger guillotine; missing native 24h/72h OI must never trigger 72h unwind."""
        risk_scorer = RiskScorer()
        thresholds = Layer1Thresholds()

        # 1) Guillotine fail-closed when TLS is None (never assume whales not defending)
        guil_no_tls = _snap(
            price=6.7,
            low_30d=2.0,
            high_30d=11.5,
            global_ls=1.98,
            top_ls=None,
            ms={
                "regime_4h": "neutral",
                "ema20_4h": 9.5,
                "high_72h": 11.5,
                "bar4h_change_pct": -28.0,
                "oi_change_24h_pct": 38.0,
                "oi_change_48h_pct": 25.0,
                "ls_change_24h_pct": 120.0,
            },
        )
        r_guil = risk_scorer.evaluate(guil_no_tls, [], thresholds, profile=get_profile("high_control_box"))
        self.assertNotIn("struct_guillotine_oi_surge", {f.code for f in r_guil.factors})

        # 2) wide_oi_washout 72h unwind fail-closed: missing native 24h OI or non-native 72h OI must NOT fire
        wow = get_profile("wide_oi_washout")
        base_ms = {
            "regime_4h": "bearish",
            "two_4h_below_ema20": True,
            "two_4h_below_ema50": True,
            "high_72h": 0.25,
            "bar4h_change_pct": -4.0,
            "oi_change_24h_pct": -8.0,
            "oi_change_48h_pct": -14.0,
            "ls_change_24h_pct": 8.0,
            "tls_change_24h_pct": -5.0,
        }
        # Missing oi_change_24h_native_pct -> blocked!
        ms_no_24h = dict(base_ms, oi_change_72h_native_pct=-26.0)
        r_no24 = risk_scorer.evaluate(
            _snap(price=0.18, low_30d=0.08, high_30d=0.25, global_ls=1.80, top_ls=1.20, ms=ms_no_24h),
            [],
            thresholds,
            profile=wow,
        )
        self.assertNotIn("oi_native_72h_unwind", {f.code for f in r_no24.factors})

        # Only legacy/USD oi_change_72h_pct set without oi_change_72h_native_pct -> blocked!
        ms_usd_only = dict(base_ms, oi_change_72h_pct=-30.0, oi_change_24h_native_pct=-8.0)
        r_usd = risk_scorer.evaluate(
            _snap(price=0.18, low_30d=0.08, high_30d=0.25, global_ls=1.80, top_ls=1.20, ms=ms_usd_only),
            [],
            thresholds,
            profile=wow,
        )
        self.assertNotIn("oi_native_72h_unwind", {f.code for f in r_usd.factors})

    def test_detector_pullback_no_chase_anti_chase_cooldown_and_ema20_reset(self) -> None:
        """Overextended chase suppression activates 24h anti-chase cooldown until EMA20 pullback or expiry."""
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
            t0 = datetime(2026, 6, 22, 4, 0, tzinfo=timezone.utc)

            # Bar 1 (t0): +18% overextended spike -> suppressed & arms 24h anti-chase cooldown
            spike = _snap(
                "SYNTH",
                timestamp=t0,
                price=1.18,
                low_30d=0.90,
                high_30d=1.20,
                global_ls=1.20,
                top_ls=1.50,
                ms={
                    "regime_4h": "bullish",
                    "ema20_4h": 1.00,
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
            self.assertIsNone(det.evaluate(coin, spike))
            self.assertTrue(spike.extra_signals["launch_assessment"]["overextended_watch"])

            # Bar 2 (t0 + 4h): follow-up chase bar (+8% far above EMA20=1.02) -> STILL suppressed by anti-chase cooldown!
            followup = _snap(
                "SYNTH",
                timestamp=t0 + timedelta(hours=4),
                price=1.27,
                low_30d=0.90,
                high_30d=1.28,
                global_ls=1.10,
                top_ls=1.55,
                ms={
                    "regime_4h": "bullish",
                    "ema20_4h": 1.02,
                    "broke_7d_high": True,
                    "low_7d": 0.95,
                    "bar4h_open": 1.175,
                    "bar4h_close": 1.27,
                    "bar4h_change_pct": 8.1,
                    "bar4h_vol_mult_7d": 6.0,
                    "oi_change_4h_pct": 12.0,
                    "oi_change_12h_pct": 16.0,
                    "ls_change_4h_pct": -8.0,
                },
            )
            self.assertIsNone(det.evaluate(coin, followup))
            self.assertFalse(followup.extra_signals["launch_assessment"]["should_alert"])
            self.assertTrue(followup.extra_signals["launch_assessment"]["overextended_watch"])

            # Bar 3 (t0 + 8h): genuine pullback to EMA20 (1.03 <= 1.03 * 1.01) clears cooldown
            pullback = _snap(
                "SYNTH",
                timestamp=t0 + timedelta(hours=8),
                price=1.03,
                low_30d=0.90,
                high_30d=1.28,
                global_ls=1.10,
                top_ls=1.55,
                ms={"regime_4h": "bullish", "ema20_4h": 1.03, "bar4h_change_pct": -4.0},
            )
            self.assertIsNone(det.evaluate(coin, pullback))

            # Bar 4 (t0 + 12h): clean breakout after pullback -> allowed to fire!
            rebreak = _snap(
                "SYNTH",
                timestamp=t0 + timedelta(hours=12),
                price=1.15,
                low_30d=0.90,
                high_30d=1.28,
                global_ls=1.05,
                top_ls=1.60,
                ms={
                    "regime_4h": "bullish",
                    "ema20_4h": 1.04,
                    "broke_7d_high": True,
                    "low_7d": 0.95,
                    "bar4h_open": 1.05,
                    "bar4h_close": 1.15,
                    "bar4h_change_pct": 9.5,
                    "bar4h_vol_mult_7d": 6.0,
                    "oi_change_4h_pct": 13.0,
                    "oi_change_12h_pct": 16.0,
                    "ls_change_4h_pct": -9.0,
                },
            )
            ev = det.evaluate(coin, rebreak)
            self.assertIsNotNone(ev)
            self.assertTrue(rebreak.extra_signals["launch_assessment"]["should_alert"])
            self.assertEqual(len(BUILTIN_PROFILES), 5)


if __name__ == "__main__":
    unittest.main()
