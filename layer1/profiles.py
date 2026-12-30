"""Neutral quantitative microstructure profiles and local private mapping loader.

All built-in templates describe objective, general market microstructure regimes
(open-interest dynamics, volatility compression, positioning spread, and drawdown
structure). Symbol-to-profile assignments live exclusively in an untracked local
file (``config/profiles.local.json``); when absent or unmapped, every symbol falls
back cleanly to ``default`` (exact v2.2b baseline behavior).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from config.watchlist import CoinConfig

logger = logging.getLogger(__name__)

DEFAULT_LOCAL_PROFILES_PATH = Path("config/profiles.local.json")


@dataclass(frozen=True, slots=True)
class MicrostructureProfile:
    """Objective quantitative parameter template for Layer 1 risk & launch scorers."""

    name: str
    description: str

    # RiskScorer (exit engine) parameters
    enable_climax_drain_top: bool = False
    enable_guillotine_fast_track: bool = False
    guillotine_max_drawdown_72h_pct: float = -65.0
    guillotine_require_live_high_zone: bool = True
    enable_washout_immunity_shield: bool = False
    washout_max_oi_48h_drop_pct: float = -10.0
    enable_oi_72h_unwind: bool = False
    oi_72h_unwind_threshold_pct: float = -22.0

    # LaunchScorer (entry engine) parameters
    enable_whale_short_trap_veto: bool = False
    enable_retail_crowding_veto: bool = False
    enable_coiled_box_support: bool = False
    max_single_bar_chg_pct: float = 22.0
    climax_vol_chase_mult_7d: float | None = None
    climax_vol_chase_min_low_7d_mult: float = 1.12


DEFAULT_PROFILE = MicrostructureProfile(
    name="default",
    description="Baseline general perpetual futures regime (exact v2.2b default rules).",
)

BUILTIN_PROFILES: dict[str, MicrostructureProfile] = {
    "default": DEFAULT_PROFILE,
    "oi_expanding_breakout": MicrostructureProfile(
        name="oi_expanding_breakout",
        description=(
            "OI-expanding breakout regime: blocks net-short top-trader divergence traps, "
            "adds depth-guarded guillotine breakdown detection and strict whale-held washout shield."
        ),
        enable_guillotine_fast_track=True,
        enable_washout_immunity_shield=True,
        enable_whale_short_trap_veto=True,
    ),
    "pullback_no_chase": MicrostructureProfile(
        name="pullback_no_chase",
        description=(
            "Pullback-preferred regime: downgrades single-bar parabolic spikes and climax-volume "
            "chases away from 7d base to silent watch; keeps sharp exits without washout dampening."
        ),
        enable_climax_drain_top=True,
        enable_guillotine_fast_track=True,
        enable_washout_immunity_shield=False,
        enable_whale_short_trap_veto=True,
        max_single_bar_chg_pct=16.5,
        climax_vol_chase_mult_7d=15.0,
        climax_vol_chase_min_low_7d_mult=1.12,
    ),
    "high_control_box": MicrostructureProfile(
        name="high_control_box",
        description=(
            "High-concentration box regime: adds overheated retail crowding veto, coiled-box "
            "silent watch & breakout support, climax drain & depth-guarded guillotine exits, "
            "and strict non-null whale-held washout shield."
        ),
        enable_climax_drain_top=True,
        enable_guillotine_fast_track=True,
        enable_washout_immunity_shield=True,
        enable_whale_short_trap_veto=True,
        enable_retail_crowding_veto=True,
        enable_coiled_box_support=True,
    ),
    "wide_oi_washout": MicrostructureProfile(
        name="wide_oi_washout",
        description=(
            "Wide-OI washout regime: preserves high-baseline retail-ratio breakouts without "
            "crowding veto, adds 72h native OI unwind exit confirmation and strict washout shield."
        ),
        enable_washout_immunity_shield=True,
        enable_oi_72h_unwind=True,
        oi_72h_unwind_threshold_pct=-22.0,
    ),
}


def get_profile(name: str | None) -> MicrostructureProfile:
    """Return a built-in profile by name, falling back safely to ``default``."""
    if not name:
        return DEFAULT_PROFILE
    return BUILTIN_PROFILES.get(str(name).strip().lower(), DEFAULT_PROFILE)


class ProfileResolver:
    """Resolves per-symbol microstructure profiles from an optional untracked local JSON file."""

    def __init__(
        self,
        local_config_path: str | Path | None = DEFAULT_LOCAL_PROFILES_PATH,
        *,
        symbol_profiles: dict[str, str] | None = None,
        default_profile: str = "default",
    ) -> None:
        self.local_config_path = Path(local_config_path) if local_config_path is not None else None
        self._default_name = default_profile
        self._symbol_map: dict[str, str] = {}
        if symbol_profiles is not None:
            for k, v in symbol_profiles.items():
                key = str(k).strip().upper()
                if key:
                    self._symbol_map[key] = str(v).strip().lower()
        else:
            self._load_local_file()

    def _load_local_file(self) -> None:
        if self.local_config_path is None or not self.local_config_path.is_file():
            return
        try:
            raw = json.loads(self.local_config_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to parse local profile config %s: %s", self.local_config_path, exc)
            return
        if not isinstance(raw, dict):
            return
        if isinstance(raw.get("default_profile"), str):
            self._default_name = raw["default_profile"].strip().lower()
        mapping = raw.get("symbol_profiles")
        if isinstance(mapping, dict):
            for k, v in mapping.items():
                if isinstance(k, str) and isinstance(v, str) and k.strip():
                    self._symbol_map[k.strip().upper()] = v.strip().lower()

    def resolve(self, coin: CoinConfig | None, *, symbol: str | None = None) -> MicrostructureProfile:
        """Resolve the active profile for ``coin`` or ``symbol``, defaulting to ``default``."""
        candidates: list[str] = []
        if coin is not None:
            if coin.symbol:
                candidates.append(coin.symbol.strip().upper())
            if coin.binance_symbol:
                candidates.append(coin.binance_symbol.strip().upper())
        if symbol:
            candidates.append(symbol.strip().upper())

        for key in candidates:
            mapped = self._symbol_map.get(key)
            if mapped:
                return get_profile(mapped)

        if coin is not None and isinstance(coin.custom_metadata, dict):
            meta_prof = coin.custom_metadata.get("microstructure_profile")
            if isinstance(meta_prof, str) and meta_prof.strip():
                return get_profile(meta_prof)

        return get_profile(self._default_name)

    def snapshot_mapping(self) -> dict[str, Any]:
        return {
            "default_profile": get_profile(self._default_name).name,
            "mapped_count": len(self._symbol_map),
        }
