# Altcoin Monitor (3-Layer Binance Perpetual Futures Monitor + Historical Research)

Zero-dependency (Python 3.11+ stdlib) 3-layer altcoin perpetual futures monitoring system for Binance, plus an isolated `research/` toolkit for studying historical market microstructure patterns across coin cohorts.

> **For AI coding agents onboarding to this repo**: read [`AGENTS.md`](AGENTS.md), [`SPEC.md`](SPEC.md), and [`Project_baseline.md`](Project_baseline.md) first to get full constraints, architecture decisions, and current live status.

---

## Architecture

```
config/coins.json + .env
        │
        ▼
Layer 1 (Pure Python, 60s poll, 0 LLM)
  - Binance USDT-M Futures: price, 1m volume, OI, global/top L/S, taker ratio, funding, 30d daily range
  - Binance Smart Money public API: whale headcount, profitable ratio, qty, avg entry, 1h/24h net flows
  - Binance WebSocket (!forceOrder@arr): rolling 5m long/short forced liquidations
  - Throttled 5m on-chain monitor (Alchemy EVM + GoPlus / tonapi.io TON): CEX inflows/outflows, splits, large transfers
  - Dynamic 3-factor volume floor + delta/crossing anomaly rules + 5-factor pure-Python RiskScorer (P0/P1/P2)
  - Extension hooks: SignalProvider + custom AnomalyRule
        │ TriggerEvent (priority = P0 | P1 | P2)
        ▼
Layer 2 (Local Ollama, triggered only by Layer 1; bypassed on P0 fast-path)
  - Parallel 2h context fetch: crypto news RSS/CryptoPanic, Reddit, Binance announcements/Square, optional X
  - Local Ollama structured JSON judgment (bullish & bearish bidirectional setups)
  - Extension hooks: TriggerEnricher + ContextSource
        │ Layer2Judgment
        ▼
Layer 3 (Priority-aware gate, per-tier cooldown & Beijing quiet hours)
  - P2 (Normal): 30m cooldown, requires L1+L2 pass, suppressed 00:00-09:00 UTC+8
  - P1 (Pivot Warning, risk score 3-4): 15m cooldown (penetrates P2), runs L2, suppressed 00:00-09:00 UTC+8
  - P0 (Critical Distribution Risk, score >=5 & >=2 factors): 10m cooldown (penetrates P1/P2), L2 fast-path, 24/7 push
  - Tailscale -> Mac Mini iMessage (multi-recipient HTTP webhook bridge or SSH osascript)
  - Full audit trail in logs/decisions.jsonl + zero-token review via scripts/review_decisions.py
```

---

## Directory Layout

- `config/`: Config-driven coin watchlist (`coins.json`, `watchlist.py`) and typed `.env` settings (`settings.py`).
- `layer1/`: Pure-Python Binance futures poller, Smart Money client, liquidation WS stream, on-chain monitor, 5-factor `RiskScorer`, anomaly rules, detector, and Layer 1 extension hooks.
- `layer2/`: Trigger handler interface, parallel 2h news/social fetchers, local Ollama JSON client, and Layer 2 hooks.
- `layer3/`: Per-tier cooldown tracker (`P0`/`P1`/`P2`), Beijing quiet hours gate, Tailscale Mac Mini iMessage transports, and alert manager.
- `utils/`: Shared dataclasses, stdlib `.env` loader, logging setup, pipeline orchestrator, `ExtensionHookBundle`, and `onchain_hooks.py`.
- `research/`: Isolated historical cohort research module (historical Binance fetcher with disk cache + microstructure fingerprint extractor + Markdown/JSON report generator).
- `scripts/`: `verify_live.py` (Binance + Ollama check), `review_decisions.py` (zero-token retrospective decision audit), and `mac_mini_imessage_bridge.py` (Mac Mini HTTP bridge).
- `docs/extension_hooks.md`: Guide for plugging custom signal modules into Layer 1 & Layer 2 without editing core code.
- `tests/`: Unit & integration test suite.

---

## Quick Start

1. **Configure `.env`**:
   ```powershell
   Copy-Item .env.example .env
   # Edit .env: set OLLAMA_MODEL, IMESSAGE_WEBHOOK_URL / IMESSAGE_API_TOKEN / IMESSAGE_RECIPIENT
   ```
2. **Run tests**:
   ```powershell
   python -m unittest discover -s tests -v
   ```
3. **Verify Binance symbols & local Ollama**:
   ```powershell
   python scripts/verify_live.py
   ```
4. **Run monitor**:
   ```powershell
   # Dry-run (logs real Layer 1 + Layer 2 decisions without sending iMessage)
   python main.py --dry-run

   # Live production mode (set DRY_RUN=false and IMESSAGE_ENABLED=true in .env)
   python main.py

   # Manage dynamic watchlist
   python main.py --list-coins
   python main.py --add-coin SOL
   python main.py --remove-coin SOL
   ```

---

## Historical Cohort Research (`research/`)

1. Copy `research/cases.example.json` to `research/cases.local.json` (git-ignored) and define cohort IDs (`COHORT_A`, `COHORT_B`, ...) with their historical coins and event time windows.
2. Run a study:
   ```powershell
   # Offline mock check
   python -m research.run_study --mock

   # Live Binance historical fetch (cached in research/output/cache/)
   python -m research.run_study --cases research/cases.local.json --interval 1h
   ```
3. Outputs Markdown + JSON reports to `research/output/report.md` and `research/output/report.json`.
4. Once a repeatable pattern is validated, package it as an `ExtensionHookBundle` (see [`docs/extension_hooks.md`](docs/extension_hooks.md)) and register it into Layer 1 / Layer 2.
