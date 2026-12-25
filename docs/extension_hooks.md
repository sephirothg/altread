# Custom Signal Extension Hooks (Architecture & Design)

This document defines the clean extension points built into the 3-layer altcoin monitoring system so future **microstructure and custom signal modules** (order-book imbalance, spot/perp basis spreads, on-chain flow metrics, cohort profiles, etc.) can be injected **without rewriting core Layer 1, Layer 2, or Layer 3 code**.

---

## Core Design Principle

Keep **Layer 1** pure Python and fast (zero LLM cost, runs every 60s across a growing coin list), and run heavier or qualitative context **only after a Layer 1 trigger fires** in **Layer 2**.

```
config/coins.json (custom_metadata per coin)
        │
        ▼
┌──────────────────────────────────────────────────────────┐
│ LAYER 1 (Pure Python, 60s poll, zero LLM)                │
│  1. BinanceFuturesClient -> MarketSnapshot               │
│  2. [HOOK A] SignalProvider.collect()                    │
│       -> merges quantitative signals into                │
│          snapshot.extra_signals                          │
│  3. [HOOK B] AnomalyRule.evaluate()                      │
│       -> evaluates core + custom rules                   │
│       -> emits TriggerEvent (includes custom_metadata +  │
│          extra_signals)                                  │
└──────────────────────────────────────────────────────────┘
        │  TriggerEvent (only on anomaly)
        ▼
┌──────────────────────────────────────────────────────────┐
│ LAYER 2 (Trigger-only, local Ollama)                     │
│  4. [HOOK C] TriggerEnricher.enrich()                    │
│       -> runs ONLY on anomaly (e.g. deep order-book      │
│          snapshot or on-chain flow lookup)               │
│  5. [HOOK D] ContextSource.fetch()                       │
│       -> 2h news + social + custom research context      │
│  6. Local Ollama -> Layer2Judgment (pass/fail + reason)  │
└──────────────────────────────────────────────────────────┘
        │  TriggerEvent + Layer2Judgment
        ▼
┌──────────────────────────────────────────────────────────┐
│ LAYER 3 (Dual-layer gate + 30m per-coin cooldown)        │
│  Only Layer 1 PASS + Layer 2 PASS -> iMessage alert      │
└──────────────────────────────────────────────────────────┘
```

---

## Five Clean Injection Points

### 1. Per-Coin Static Metadata (`config/coins.json`)
Every coin entry in `config/coins.json` supports an optional `custom_metadata` dictionary:

```json
{
  "symbol": "LAB",
  "binance_symbol": "LABUSDT",
  "enabled": true,
  "tags": ["watchlist", "cohort-a"],
  "threshold_overrides": {
    "oi_change_pct": 4.0
  },
  "custom_metadata": {
    "cohort_labels": ["COHORT_A"],
    "aliases": ["LabProtocol"],
    "research_notes": "Historically builds OI ahead of low-liquidity Asia open moves."
  }
}
```

- Automatically copied into `TriggerEvent.extra_context["custom_metadata"]`.
- Read cleanly via `CustomSignalMetadata.from_dict(...)` in `utils/extension_hooks.py`.
- Automatically surfaced to Layer 2 when `CoinMetadataContextHook` is registered (produces zero output when `custom_metadata` is empty).

### 2. Layer 1 `SignalProvider` Hook (`layer1/extensions.py`)
Use this for **lightweight, pure-Python quantitative signals** that should run during the 60-second poll cycle:

- **Interface**: `SignalProvider.collect(coin, snapshot, history) -> dict[str, Any]`
- **Output location**: `snapshot.extra_signals[provider.name]`
- **Good fits**:
  - Order-book bid/ask imbalance ratio
  - Spot vs. perp basis / funding-rate anomaly
  - Cached exchange flow delta
- **Constraint**: Must remain pure Python with zero LLM calls and fast latency.

### 3. Layer 1 `AnomalyRule` Hook (`layer1/extensions.py`)
Use this to trigger anomalies directly from injected `snapshot.extra_signals` or `coin.custom_metadata`:

- **Interface**: `AnomalyRule.evaluate(snapshot, history, thresholds, coin) -> AnomalyHit | None`
- **Registration**: `layer1_hooks.register_rule(MyCustomRule())` — `Layer1Poller` automatically registers custom rules into `AnomalyDetector`.

### 4. Post-Trigger `TriggerEnricher` Hook (`layer2/extensions.py`)
Use this for **expensive or rate-limited lookups** that should **NOT** run every 60s for every coin, but **SHOULD** run immediately after a Layer 1 anomaly fires and before Ollama evaluates the event:

- **Interface**: `TriggerEnricher.enrich(event) -> dict[str, Any]`
- **Output location**: `event.extra_context["enrichments"][enricher.name]`
- **Good fits**:
  - Pulling deep L2 order-book snapshot or liquidation cluster data at trigger time
  - Querying a local research SQLite/JSON dataset

### 5. Layer 2 `ContextSource` Hook (`layer2/extensions.py`)
Use this to feed **qualitative or summarized research notes** into Ollama's prompt alongside the last 2 hours of news and social posts:

- **Interface**: `ContextSource.fetch(event, lookback_hours) -> list[Layer2ContextItem]`

---

## Bundling a Custom Signal Module (`ExtensionHookBundle`)

Place future custom modules under a dedicated package (for example, `custom_modules/orderflow.py`) and expose an `ExtensionHookBundle`:

```python
from utils.extension_hooks import ExtensionHookBundle

def build_signal_bundle() -> ExtensionHookBundle:
    return ExtensionHookBundle(
        name="microstructure_v1",
        layer1_signal_providers=[OrderFlowSignalProvider()],
        layer1_rules=[OrderBookImbalanceRule()],
        layer2_trigger_enrichers=[DeepBookEnricher()],
        layer2_context_sources=[CohortContextSource()],
    )
```

Register it once at startup (e.g., in `main.py`):

```python
build_signal_bundle().register_into(layer1_hooks, layer2_hooks)
```

No files inside `layer1/poller.py`, `layer1/detector.py`, `layer2/analyzer.py`, or `layer3/alert_manager.py` need to be edited.
