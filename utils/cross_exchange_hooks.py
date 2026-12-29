"""ExtensionHookBundle wiring pure-Python cross-exchange spot monitoring to Layer 1 & Layer 2."""

from __future__ import annotations

from config.settings import CrossExchangeConfig
from layer1.cross_exchange import (
    CrossExchangeSignalProvider,
    CrossExchangeSpotClient,
    CrossExchangeSpotDivergenceRule,
)
from layer2.extensions import ContextSource
from utils.extension_hooks import ExtensionHookBundle
from utils.models import Layer2ContextItem, TriggerEvent


class CrossExchangeContextSource(ContextSource):
    """Forwards Layer 1 cross-exchange spot vs. perp basis metrics to Layer 2."""

    @property
    def name(self) -> str:
        return "cross_exchange_spot_context"

    def fetch(self, event: TriggerEvent, lookback_hours: int) -> list[Layer2ContextItem]:
        cx = event.snapshot.extra_signals.get("cross_exchange_spot")
        if not isinstance(cx, dict) or cx.get("status") == "unavailable":
            return []

        eff = float(cx.get("effective_premium_pct") or 0.0)
        lead_v = cx.get("lead_venue") or "ExternalSpot"
        lead_p = cx.get("lead_price")
        ext_vol = float(cx.get("external_spot_vol_24h_usd") or 0.0)
        has_bn = bool(cx.get("has_binance_spot"))
        parts = [
            f"Binance Spot listed: {'yes' if has_bn else 'NO (perp-only on Binance)'}",
            f"Lead external spot: {lead_v} @ ${lead_p} (perp premium {eff:+.2f}%)",
            f"External spot 24h vol: ~${ext_vol / 1e6:.2f}M",
        ]
        if cx.get("spot_chg_1h_pct") is not None and cx.get("spot_perp_1h_divergence_pct") is not None:
            parts.append(
                f"1h spot {float(cx['spot_chg_1h_pct']):+.1f}% vs perp divergence {float(cx['spot_perp_1h_divergence_pct']):+.1f}%"
            )
        if cx.get("status") in {"warning", "critical"}:
            parts.append(
                f"ALERT status={cx['status']}: external spot is trading significantly below Binance perp (active spot distribution risk)"
            )

        return [
            Layer2ContextItem(
                source="cross_exchange_spot",
                title=f"Cross-exchange spot vs Binance perp basis for {event.symbol}",
                summary=" | ".join(parts),
                metadata={
                    "status": cx.get("status"),
                    "lead_venue": lead_v,
                    "lead_price": lead_p,
                    "effective_premium_pct": eff,
                    "spot_chg_1h_pct": cx.get("spot_chg_1h_pct"),
                    "has_binance_spot": has_bn,
                },
            )
        ]


def build_cross_exchange_hook_bundle(
    config: CrossExchangeConfig,
    *,
    client: CrossExchangeSpotClient | None = None,
) -> ExtensionHookBundle:
    """Build an ExtensionHookBundle plugging cross-exchange spot divergence into Layer 1 & 2."""
    return ExtensionHookBundle(
        name="cross_exchange_spot",
        layer1_signal_providers=[CrossExchangeSignalProvider(config, client=client)],
        layer1_rules=[CrossExchangeSpotDivergenceRule(config)],
        layer2_context_sources=[CrossExchangeContextSource()],
    )
