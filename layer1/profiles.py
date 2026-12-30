"""Neutral quantitative microstructure profiles and hardened local mapping resolver.

All built-in templates describe objective, general market microstructure regimes
(open-interest dynamics, volatility compression, positioning spread, and drawdown
structure). Symbol-to-profile assignments live exclusively in an untracked local
file (``<repo_root>/config/profiles.local.json``); when absent, invalid, or unmapped,
every symbol falls back atomically to ``default`` (100% exact v2.2b behavior).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config.watchlist import CoinConfig

logger = logging.getLogger(__name__)

# Anchored strictly to repository root so resolution never depends on process CWD.
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LOCAL_PROFILES_PATH = REPO_ROOT / "config" / "profiles.local.json"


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

    # LaunchScorer & Detector (entry engine) parameters
    enable_whale_short_trap_veto: bool = False
    enable_retail_crowding_veto: bool = False
    enable_coiled_box_support: bool = False
    max_single_bar_chg_pct: float = 22.0
    climax_vol_chase_mult_7d: float | None = None
    climax_vol_chase_min_low_7d_mult: float = 1.12
    chase_suppression_cooldown_hours: float = 0.0


@dataclass(frozen=True, slots=True)
class ScheduledProfileRule:
    """Causal time-effective profile rule for a single real symbol key."""

    default_profile: str
    transitions: tuple[tuple[datetime, str], ...] = ()

    def resolve_at(self, as_of: datetime | None) -> str:
        if not self.transitions:
            return self.default_profile
        ref_dt = as_of if as_of is not None else datetime.now(timezone.utc)
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=timezone.utc)
        else:
            ref_dt = ref_dt.astimezone(timezone.utc)
        chosen = self.default_profile
        for eff_dt, prof_name in self.transitions:
            if ref_dt >= eff_dt:
                chosen = prof_name
            else:
                break
        return chosen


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
            "chases away from 7d base to silent watch with 24h anti-chase cooldown; keeps sharp "
            "exits without washout dampening."
        ),
        enable_climax_drain_top=True,
        enable_guillotine_fast_track=True,
        enable_washout_immunity_shield=False,
        enable_whale_short_trap_veto=True,
        max_single_bar_chg_pct=16.5,
        climax_vol_chase_mult_7d=15.0,
        climax_vol_chase_min_low_7d_mult=1.12,
        chase_suppression_cooldown_hours=24.0,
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
            "crowding veto, adds fail-closed 72h native OI unwind exit confirmation and strict shield."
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


def _parse_utc_iso(raw: Any) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("effective_from must be a non-empty ISO-8601 UTC string")
    txt = raw.strip()
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    dt = datetime.fromisoformat(txt)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def _validate_profile_name(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("profile name must be a non-empty string")
    norm = raw.strip().lower()
    if norm not in BUILTIN_PROFILES:
        raise ValueError(f"unknown microstructure profile '{norm}'")
    return norm


_ALLOWED_TOP_LEVEL_KEYS = frozenset({"default_profile", "symbol_profiles", "_comment", "comment"})
_ALLOWED_SINGLE_RULE_KEYS = frozenset({"profile", "effective_from", "fallback"})
_ALLOWED_SCHEDULE_RULE_KEYS = frozenset({"schedule", "fallback"})
_ALLOWED_SCHEDULE_ITEM_KEYS = frozenset({"profile", "effective_from"})


def _check_allowed_keys(obj: dict[str, Any], allowed: frozenset[str], context: str) -> None:
    unknown = sorted(k for k in obj.keys() if k not in allowed)
    if unknown:
        raise ValueError(f"unknown {context} key(s): {unknown}")


def _parse_symbol_rule(raw: Any) -> ScheduledProfileRule:
    """Validate and compile either a static string or a causal time-scheduled rule."""
    if isinstance(raw, str):
        return ScheduledProfileRule(default_profile=_validate_profile_name(raw))

    if isinstance(raw, dict):
        if "schedule" in raw:
            _check_allowed_keys(raw, _ALLOWED_SCHEDULE_RULE_KEYS, "schedule rule")
            sched = raw.get("schedule")
            if not isinstance(sched, list) or not sched:
                raise ValueError("schedule must be a non-empty list")
            fb = _validate_profile_name(raw.get("fallback", "default"))
            parsed: list[tuple[datetime, str]] = []
            for item in sched:
                if not isinstance(item, dict):
                    raise ValueError("schedule items must be dicts")
                _check_allowed_keys(item, _ALLOWED_SCHEDULE_ITEM_KEYS, "schedule item")
                eff_dt = _parse_utc_iso(item.get("effective_from"))
                pname = _validate_profile_name(item.get("profile"))
                parsed.append((eff_dt, pname))
            parsed.sort(key=lambda x: x[0])
            return ScheduledProfileRule(default_profile=fb, transitions=tuple(parsed))

        _check_allowed_keys(raw, _ALLOWED_SINGLE_RULE_KEYS, "symbol rule")
        pname = _validate_profile_name(raw.get("profile"))
        if "effective_from" not in raw:
            if "fallback" in raw:
                raise ValueError("'fallback' requires 'effective_from'")
            return ScheduledProfileRule(default_profile=pname)
        eff_dt = _parse_utc_iso(raw.get("effective_from"))
        fb = _validate_profile_name(raw.get("fallback", "default"))
        return ScheduledProfileRule(default_profile=fb, transitions=((eff_dt, pname),))

    if isinstance(raw, list) and raw:
        parsed_list: list[tuple[datetime, str]] = []
        for item in raw:
            if not isinstance(item, dict):
                raise ValueError("schedule list entries must be dicts")
            _check_allowed_keys(item, _ALLOWED_SCHEDULE_ITEM_KEYS, "schedule item")
            eff_dt = _parse_utc_iso(item.get("effective_from"))
            pname = _validate_profile_name(item.get("profile"))
            parsed_list.append((eff_dt, pname))
        parsed_list.sort(key=lambda x: x[0])
        return ScheduledProfileRule(default_profile="default", transitions=tuple(parsed_list))

    raise ValueError(f"unsupported symbol profile rule type: {type(raw).__name__}")


class ProfileResolver:
    """Resolves per-symbol microstructure profiles from an optional untracked local JSON file.

    Security & safety invariants:
    - Anchored to ``<repo_root>/config/profiles.local.json`` by default (CWD-independent).
    - Atomic validation: any JSON parse error or schema error resets the ENTIRE resolver to
      global ``default`` (a broken mapping file can never activate a non-default fallback).
    - ``CoinConfig.custom_metadata`` can NEVER bypass or override the local profile configuration.
    """

    def __init__(
        self,
        local_config_path: str | Path | None = DEFAULT_LOCAL_PROFILES_PATH,
        *,
        symbol_profiles: dict[str, Any] | None = None,
        default_profile: str = "default",
    ) -> None:
        self.local_config_path = Path(local_config_path) if local_config_path is not None else None
        self._default_name: str = "default"
        self._symbol_rules: dict[str, ScheduledProfileRule] = {}
        self.config_valid: bool = True

        if symbol_profiles is not None:
            try:
                parsed_def = _validate_profile_name(default_profile)
                parsed_rules: dict[str, ScheduledProfileRule] = {}
                for k, v in symbol_profiles.items():
                    if not isinstance(k, str) or not k.strip():
                        raise ValueError("symbol key must be a non-empty string")
                    parsed_rules[k.strip().upper()] = _parse_symbol_rule(v)
                self._default_name = parsed_def
                self._symbol_rules = parsed_rules
            except Exception as exc:
                logger.warning("Invalid programmatic profile config; resetting to global default: %s", exc)
                self._default_name = "default"
                self._symbol_rules = {}
                self.config_valid = False
        else:
            self._load_local_file()

    def _load_local_file(self) -> None:
        if self.local_config_path is None or not self.local_config_path.is_file():
            return
        try:
            raw = json.loads(self.local_config_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("top-level local profile config must be a JSON object")
            _check_allowed_keys(raw, _ALLOWED_TOP_LEVEL_KEYS, "top-level config")

            parsed_def = (
                _validate_profile_name(raw["default_profile"])
                if "default_profile" in raw
                else "default"
            )
            mapping = raw.get("symbol_profiles", {})
            if not isinstance(mapping, dict):
                raise ValueError("'symbol_profiles' must be a JSON object")

            parsed_rules: dict[str, ScheduledProfileRule] = {}
            for k, v in mapping.items():
                if not isinstance(k, str) or not k.strip():
                    raise ValueError("symbol_profiles keys must be non-empty strings")
                parsed_rules[k.strip().upper()] = _parse_symbol_rule(v)

            self._default_name = parsed_def
            self._symbol_rules = parsed_rules
            self.config_valid = True
        except Exception as exc:
            logger.warning(
                "Invalid local profile config %s (%s); atomically falling back to global default",
                self.local_config_path,
                exc,
            )
            self._default_name = "default"
            self._symbol_rules = {}
            self.config_valid = False

    def resolve(
        self,
        coin: CoinConfig | None,
        *,
        symbol: str | None = None,
        as_of: datetime | None = None,
    ) -> MicrostructureProfile:
        """Resolve the active profile for ``coin`` or ``symbol`` at UTC timestamp ``as_of``."""
        candidates: list[str] = []
        if coin is not None:
            if coin.symbol:
                candidates.append(coin.symbol.strip().upper())
            if coin.binance_symbol:
                candidates.append(coin.binance_symbol.strip().upper())
        if symbol:
            candidates.append(symbol.strip().upper())

        for key in candidates:
            rule = self._symbol_rules.get(key)
            if rule is not None:
                return get_profile(rule.resolve_at(as_of))

        return get_profile(self._default_name)

    def snapshot_mapping(self) -> dict[str, Any]:
        return {
            "default_profile": get_profile(self._default_name).name,
            "mapped_count": len(self._symbol_rules),
            "config_valid": self.config_valid,
        }
