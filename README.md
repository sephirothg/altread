# Altcoin Monitor (3-Layer Binance Perpetual Futures Monitor + Historical Research)

Zero-dependency (Python 3.11+ stdlib) 3-layer altcoin perpetual futures monitoring system for Binance, plus an isolated `research/` toolkit for studying historical market microstructure patterns across coin cohorts.

> **For AI coding agents onboarding to this repo**: read [`AGENTS.md`](AGENTS.md), [`docs/handoff/HANDOFF.md`](docs/handoff/HANDOFF.md), and [`docs/handoff/ARCHITECTURE_AND_CONTRACTS.md`](docs/handoff/ARCHITECTURE_AND_CONTRACTS.md) first to get full constraints, contracts, and current status.

---

## Architecture

```
config/coins.json (14 coins) + .env
        │
        ▼
Layer 1 (Pure Python, 60s poll, 0 LLM)
  - Binance USDT-M Futures: price, 1m volume, OI, global/top L/S, taker ratio, funding, shared 90d/30d daily range
  - Binance Smart Money public API: whale headcount, profitable ratio, qty, avg entry, 1h/24h net flows
  - Binance WebSocket (!forceOrder@arr): rolling 5m long/short forced liquidations
  - Staggered 5m on-chain monitor (Alchemy EVM + GoPlus / tonapi.io TON): 4-bucket flow separation, 2-hop child tracking, rolling 24h ledger
  - Cross-exchange spot divergence (Binance Spot, Gate, Bitget, MEXC, KuCoin + DexScreener DEX pools)
  - Multi-timeframe microstructure (4H EMA20/50, median 4H ATR%, 15m shakeout/breakdown, 12h OI compression, 24h futures taker sell)
  - Continuous clamped adaptive thresholds (layer1/adaptive.py), 7-factor RiskScorer (P0/P1/P2), 0-100% LaunchScorer
        │ TriggerEvent (priority = P0 | P1 | P2)
        ▼
Layer 2 (Local Ollama qwen3.5:9b, triggered only by Layer 1; bypassed on P0 fast-path)
  - Binance official announcements (BinanceSquareSource) + structured Layer 1 summaries
  - Local Ollama structured Chinese JSON judgment + deterministic sentiment consistency & neutral-noise guards
        │ Layer2Judgment
        ▼
Layer 3 (Priority-aware gate, per-tier cooldown, quiet hours, Telegram Bot & 1x Paper Trader)
  - P2 (Normal): 30m cooldown, requires L1+L2 pass, suppressed 00:00-09:00 UTC+8
  - P1 (Pivot Warning / Launch): 15m cooldown (penetrates P2), suppressed 00:00-09:00 UTC+8
  - P0 (Critical Distribution Risk): 10m cooldown (penetrates P1/P2), L2 fast-path, 24/7 push
  - Telegram Bot delivery (plain-Chinese alerts + 2x Retina HTML-to-PNG cards + interactive /list /risk /onchain /sim /<symbol>)
  - Rotating audit trail in logs/decisions.jsonl + zero-token review via scripts/review_decisions.py
```

---

## Directory Layout

- `config/`: Config-driven coin watchlist (`coins.json`, `watchlist.py`) and typed `.env` settings (`settings.py`).
- `layer1/`: Pure-Python Binance futures poller, Smart Money client, liquidation WS stream, on-chain monitor, cross-exchange spot monitor, microstructure & cycle-stage modules, adaptive scaler, 7-factor `RiskScorer`, 0–100% `LaunchScorer`, holder cluster analyzer, and Layer 1 extension hooks.
- `layer2/`: Trigger handler interface, Binance announcements source, local Ollama JSON client, and Layer 2 hooks.
- `layer3/`: Per-tier cooldown tracker (`P0`/`P1`/`P2`), Beijing quiet hours gate, Telegram Bot transport & on-demand command listener, 2x Retina HTML-to-PNG card renderer, 1x perpetual paper-trading simulator, and alert manager.
- `utils/`: Shared dataclasses, stdlib `.env` loader, logging setup, pipeline orchestrator, and `*_hooks.py` wiring bundles.
- `research/`: Isolated historical cohort research module (historical Binance fetcher with disk cache + microstructure fingerprint extractor + Markdown/JSON report generator).
- `scripts/`: `verify_live.py` (Binance + Ollama check), `review_decisions.py` (zero-token retrospective decision audit), and `analyze_clusters.py` (Bubblemaps-style holder cluster graph generator).
- `watchdog.py`: Windows anti-sleep, single-instance guard, and auto-restart daemon launcher for `main.py`.
- `docs/`: `extension_hooks.md` and `docs/handoff/` technical references.
- `tests/`: Unit & end-to-end contract test suite.

---

## Quick Start

1. **Configure `.env`**:
   ```powershell
   Copy-Item .env.example .env
   # Edit .env: set OLLAMA_MODEL, ALCHEMY_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_IDS
   ```
2. **Run tests**:
   ```powershell
   python -m unittest discover -s tests -q
   ```
3. **Verify Binance symbols & local Ollama**:
   ```powershell
   python scripts/verify_live.py
   ```
4. **Run monitor**:
   ```powershell
   # Dry-run / deterministic mock check
   python main.py --mock --once

   # Live production mode (via auto-restart watchdog on Windows)
   python watchdog.py

   # Manage dynamic watchlist
   python main.py --list-coins
   python main.py --add-coin SOL
   python main.py --remove-coin SOL
   ```
