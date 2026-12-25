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
  - Binance USDT-M Futures: price, 1m volume, OI, global L/S, top-trader L/S, taker ratio, funding
  - Dynamic delta/crossing anomaly rules + minimum USD volume floor
  - Extension hooks: SignalProvider + custom AnomalyRule
        │ TriggerEvent (only on real anomaly & not in cooldown)
        ▼
Layer 2 (Local Ollama, triggered only by Layer 1)
  - Parallel 2h context fetch: crypto news RSS/CryptoPanic, Reddit, Binance announcements/Square, optional X
  - Local Ollama structured JSON judgment (bullish & bearish bidirectional setups)
  - Extension hooks: TriggerEnricher + ContextSource
        │ Layer2Judgment
        ▼
Layer 3 (Dual-layer gate + 30m per-coin cooldown)
  - Sends ONLY when Layer 1 PASS + Layer 2 PASS + not in cooldown
  - Tailscale -> Mac Mini iMessage (HTTP webhook bridge or SSH osascript)
  - Full audit trail in logs/decisions.jsonl
```

---

## Directory Layout

- `config/`: Config-driven coin watchlist (`coins.json`, `watchlist.py`) and typed `.env` settings (`settings.py`).
- `layer1/`: Pure-Python Binance futures poller, anomaly rules, detector, and Layer 1 extension hooks.
- `layer2/`: Trigger handler interface, parallel 2h news/social fetchers, local Ollama JSON client, and Layer 2 hooks.
- `layer3/`: 30-min per-coin cooldown tracker, Tailscale Mac Mini iMessage transports, and dual-layer alert manager.
- `utils/`: Shared dataclasses, stdlib `.env` loader, logging setup, pipeline orchestrator, and `ExtensionHookBundle`.
- `research/`: Isolated historical cohort research module (historical Binance fetcher with disk cache + microstructure fingerprint extractor + Markdown/JSON report generator).
- `scripts/`: `verify_live.py` (Binance + Ollama check) and `mac_mini_imessage_bridge.py` (Mac Mini HTTP bridge).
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
