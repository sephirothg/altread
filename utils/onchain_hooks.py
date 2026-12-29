"""Cross-layer wiring for the on-chain flow monitoring extension bundle."""

from __future__ import annotations

from pathlib import Path

from config.settings import OnChainConfig
from layer1.onchain import OnChainAnomalyRule, OnChainClient, OnChainSignalProvider
from layer2.extensions import ContextSource
from utils.extension_hooks import ExtensionHookBundle
from utils.models import Layer2ContextItem, TriggerEvent, utc_now

_UNSET = object()


class OnChainContextSource(ContextSource):
    """Supplies Layer 1 on-chain flow findings directly to Layer 2 local Ollama."""

    @property
    def name(self) -> str:
        return "onchain_flow_context"

    def fetch(self, event: TriggerEvent, lookback_hours: int) -> list[Layer2ContextItem]:
        sig = event.snapshot.extra_signals.get("onchain_flow")
        if not isinstance(sig, dict) or not sig:
            return []

        parts = [f"Chain={sig.get('chain', '').upper()}", f"1h_status={sig.get('status_1h', 'n/a')}"]
        if float(sig.get("cex_inflow_usd") or 0) > 0:
            parts.append(
                f"CEX/DEX realized(1h)={sig.get('cex_inflow_pct')}% (~${sig.get('cex_inflow_usd'):,.0f}, CEX inflow)"
            )
        if float(sig.get("redistributed_1h_usd") or 0) > 0:
            parts.append(
                f"Redistributed to new wallets(1h, NOT sold)=~${sig.get('redistributed_1h_usd'):,.0f}"
            )
        if float(sig.get("cex_outflow_usd") or 0) > 0:
            parts.append(
                f"CEX outflow(1h)={sig.get('cex_outflow_pct')}% (~${sig.get('cex_outflow_usd'):,.0f})"
            )
        if float(sig.get("internal_shuffle_1h_usd") or 0) > 0:
            parts.append(
                f"Internal shuffle(ignored)=~${sig.get('internal_shuffle_1h_usd'):,.0f}"
            )
        if int(sig.get("max_split_recipients") or 0) >= 3:
            parts.append(
                f"Fan-out split={sig.get('max_split_recipients')} addresses "
                f"({sig.get('max_split_pct')}%, ~${sig.get('max_split_usd'):,.0f})"
            )
        w24 = sig.get("window_24h")
        if isinstance(w24, dict):
            parts.append(
                f"24h buckets: realized=${w24.get('realized_usd', 0):,.0f}, "
                f"redistributed=${w24.get('redistributed_usd', 0):,.0f}, "
                f"external_in=${w24.get('external_inflow_usd', 0):,.0f}"
            )

        compact_meta = {
            "chain": sig.get("chain"),
            "status_1h": sig.get("status_1h"),
            "realized_1h_usd": sig.get("realized_1h_usd", sig.get("cex_inflow_usd")),
            "redistributed_1h_usd": sig.get("redistributed_1h_usd"),
            "realized_24h_usd": (w24.get("realized_usd") if isinstance(w24, dict) else sig.get("realized_24h_live_usd")),
            "max_split_recipients": sig.get("max_split_recipients"),
        }
        return [
            Layer2ContextItem(
                source="onchain",
                title=f"Live on-chain flow alert for {event.symbol}",
                summary="; ".join(parts),
                published_at=utc_now(),
                metadata=compact_meta,
            )
        ]


def build_onchain_hook_bundle(
    config: OnChainConfig,
    *,
    client: OnChainClient | None = None,
    state_path: Path | None | object = _UNSET,
) -> ExtensionHookBundle:
    """Create the complete Layer 1 + Layer 2 on-chain monitoring extension bundle."""
    resolved_state_path = config.ledger_state_path if state_path is _UNSET else state_path
    return ExtensionHookBundle(
        name="onchain_flow_monitor",
        layer1_signal_providers=[
            OnChainSignalProvider(
                config,
                client=client,
                state_path=resolved_state_path,  # type: ignore[arg-type]
            )
        ],
        layer1_rules=[OnChainAnomalyRule(config)],
        layer2_context_sources=[OnChainContextSource()],
    )
