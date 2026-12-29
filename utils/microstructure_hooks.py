"""ExtensionHookBundle wiring pure-Python Layer 1 microstructure signals with Layer 2 context."""

from __future__ import annotations

from pathlib import Path

from layer1.cycle_stage import (
    CycleDataClient,
    CycleMilestoneRule,
    CycleStageSignalProvider,
    LiveCycleDataClient,
)
from layer1.microstructure import (
    ConcentrationFundingRule,
    LiveMicrostructureClient,
    MicrostructureDataClient,
    MicrostructureSignalProvider,
    ShakeoutVsBreakdownRule,
    ShortCostBreakoutRule,
    StealthOICompressionRule,
)
from layer2.extensions import ContextSource
from utils.extension_hooks import ExtensionHookBundle
from utils.models import Layer2ContextItem, TriggerEvent


class MicrostructureContextSource(ContextSource):
    """Forwards Layer 1 microstructure metrics (4H regime, 15m bar, 12h OI build, OI/Vol) to Layer 2."""

    @property
    def name(self) -> str:
        return "microstructure_context"

    def fetch(self, event: TriggerEvent, lookback_hours: int) -> list[Layer2ContextItem]:
        ms = event.snapshot.extra_signals.get("microstructure")
        if not isinstance(ms, dict) or not ms:
            return []

        parts: list[str] = []
        regime = ms.get("regime_4h")
        if regime and regime != "unknown":
            parts.append(f"4H trend regime: {regime}")
        oi_vol = ms.get("oi_to_24h_vol_ratio")
        if oi_vol is not None:
            parts.append(f"OI/24hVol concentration: {oi_vol}x ({ms.get('concentration_tier', 'normal')})")
        bar_cls = ms.get("bar15m_classification")
        if bar_cls and bar_cls != "none":
            parts.append(
                f"Latest closed 15m bar: {bar_cls} "
                f"(drop {ms.get('bar15m_drop_from_open_pct')}%, recovery {round(float(ms.get('bar15m_recovery_ratio') or 0) * 100)}%)"
            )
        if ms.get("oi_change_12h_pct") is not None and ms.get("px_change_12h_pct") is not None:
            parts.append(
                f"12h price {ms['px_change_12h_pct']:+.1f}% vs 12h OI {ms['oi_change_12h_pct']:+.1f}%"
            )
        cs = event.snapshot.extra_signals.get("cycle_stage")
        if isinstance(cs, dict) and cs.get("stage_label_zh"):
            parts.append(
                f"Cycle stage: {cs['stage_label_zh']} "
                f"(90d low mult={cs.get('mult_90d')}x, defense={cs.get('defense_price')}, "
                f"next_target={cs.get('next_milestone_price')})"
            )
        if not parts:
            return []

        return [
            Layer2ContextItem(
                source="microstructure",
                title=f"Multi-timeframe microstructure & cycle stage for {event.symbol}",
                summary=" | ".join(parts),
                metadata={
                    "regime_4h": regime,
                    "oi_to_24h_vol_ratio": oi_vol,
                    "bar15m_classification": bar_cls,
                    "oi_change_12h_pct": ms.get("oi_change_12h_pct"),
                    "taker_sell_24h_usd": ms.get("taker_sell_24h_usd"),
                    "cycle_stage": cs.get("stage_code") if isinstance(cs, dict) else None,
                },
            )
        ]


def build_microstructure_hook_bundle(
    *,
    binance_base_url: str = "https://fapi.binance.com",
    timeout_seconds: float = 10.0,
    client: MicrostructureDataClient | None = None,
    cycle_client: CycleDataClient | None = None,
) -> ExtensionHookBundle:
    """Build an ExtensionHookBundle plugging microstructure signals, universal cycle stage, and milestones."""
    ms_client = client or LiveMicrostructureClient(
        base_url=binance_base_url,
        timeout_seconds=timeout_seconds,
    )
    cyc_client = cycle_client or LiveCycleDataClient(
        base_url=binance_base_url,
        timeout_seconds=timeout_seconds,
    )
    return ExtensionHookBundle(
        name="microstructure_signals",
        layer1_signal_providers=[
            MicrostructureSignalProvider(ms_client),
            CycleStageSignalProvider(cyc_client),
        ],
        layer1_rules=[
            ShakeoutVsBreakdownRule(),
            ShortCostBreakoutRule(),
            StealthOICompressionRule(),
            ConcentrationFundingRule(state_path=Path("data/microstructure_cooldown.json")),
            CycleMilestoneRule(),
        ],
        layer2_context_sources=[MicrostructureContextSource()],
    )
