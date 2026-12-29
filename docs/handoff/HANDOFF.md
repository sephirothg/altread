# Project Handoff Guide (`altcoin_monitor`)

> **Date**: 2026-12-27 (UTC+8)
> **Repository**: `https://github.com/sephirothg/altread.git` (branch `main`)
> **Pre-Simulation Clean Revert Checkpoint**: Commit `070c5b0` (`Checkpoint: Telegram cards, cross-exchange spot, on-chain staggering, and 0-100% launch scorer`)

---

## 1. System Overview & Current Status

`altcoin_monitor` is a 3-layer quantitative monitoring and 1x-perpetual paper-trading system for Binance USDT-M Perpetual Futures, built on **pure Python 3.11+ stdlib** (zero third-party heavy dependencies, zero cloud LLM token cost).

* **Layer 1 (`layer1/`)**: 100% pure Python stdlib (zero LLM/`layer2` imports). Polls 14 watchlist coins every 60s (`median = 60.0s` live cadence), collecting:
  * Batch-cached Binance 24h tickers & funding/mark prices, 1m klines, Open Interest, 120s-cached 5m Global/Top/Taker ratios & Binance Smart Money whale samples, plus a live 5m Liquidation WebSocket stream;
  * Staggered 5-bucket on-chain transfer tracking (`onchain_flow`, BSC via Alchemy RPC + TON via TonAPI, 4-bucket flow separation: `realized` / `redistributed` / `external_inflow` / `internal_shuffle`, `$50k` hard USD floor, live `fdv_usd`);
  * Cross-exchange spot divergence (`cross_exchange_spot`: Binance Spot, Gate, Bitget, MEXC, KuCoin + DexScreener DEX pools, 90s cache, illiquid venue filtering);
  * Multi-timeframe microstructure (`microstructure`: 4H EMA20/EMA50 regime & ribbon coil gap, median 14-bar 4H ATR% clamped `[2.5%, 12.0%]`, 7-day volume wakeup & range breakout, 72h washout low, 15m shakeout V-recovery vs solid breakdown, 4h/12h OI & Global L/S shift);
  * Continuous clamped adaptive threshold scaler (`layer1/adaptive.py`: scales USD & move thresholds smoothly by live `FDV`, `OI_USD`, and clamped median `ATR_4H` with both lower floors and hard upper caps — zero static market-cap tier tags, auto-upgrades if a micro-cap pumps 10x–50x into a mid-cap);
  * Universal cycle stage & multi-wave milestone tracking (`cycle_stage`);
  * Composite 7-factor exit-risk scoring (`RiskScorer`: `P2 / P1 / P0`) and 0–100% launch confidence + 1x-spot entry planning (`LaunchScorer`: silent `BASE_WATCH`, push `PRE_LIFTOFF 70–84%` & `IGNITION 85–100%`).
* **Layer 2 (`layer2/`)**: Triggered strictly on Layer 1 anomalies (offloaded to an async non-blocking background worker in live mode). Uses local Ollama (`qwen3.5:9b` on RTX 5080) + Binance official announcements (`BinanceSquareSource`). Enforces Chinese-only output, deterministic sentiment consistency guards, and neutral sideways noise suppression. `P0` critical risk bypasses Layer 2 via a deterministic fast-path.
* **Layer 3 (`layer3/`)**: Telegram Bot delivery (plain-Chinese verdict with explicit `⚡ 触发数值` trigger values + 2x Retina dark-mode HTML-to-PNG card rendered via local headless Chrome/Edge with automatic 15-card disk pruning), tiered cooldowns (`P0 10m / P1 15m / P2 30m`), Beijing quiet hours (`00:00–09:00 UTC+8`: P0 only), interactive on-demand commands (`/list`, `/risk`, `/onchain`, `/sim`, `/<symbol>`), and the live **1x Perpetual Paper-Trading Simulator** (`layer3/paper_trader.py`).

---

## 2. Active Watchlist (`config/coins.json`)

14 active USDT-M perpetual contracts (all 14 configured with on-chain contracts across BSC, ETH & TON):
`LAB`, `4`, `FOLKS`, `ZEST`, `CATI`, `IDOL`, `STAR`, `NOT`, `牛来`, `龙虾`, `我踏马来了`, `HMSTR`, `SKYAI`, `GWEI`.
*(Note: `EVAA` and `AKE` are historical backtest reference cohorts only and are intentionally NOT in the active watchlist.)*

---

## 3. Essential Commands & Runtime Paths

* **Python Interpreter (Windows)**: `C:\Users\Sephi\AppData\Local\Python\bin\python.exe` (Python 3.14.7)
* **Run Full Unit & Contract Test Suite (`python -m unittest discover -s tests -q`)**:
  ```powershell
  & "C:\Users\Sephi\AppData\Local\Python\bin\python.exe" -m unittest discover -s tests -q
  ```
* **Run Live Production Daemon (with Telegram Bot + Paper-Trading Sim)**:
  ```powershell
  & "C:\Users\Sephi\AppData\Local\Python\bin\python.exe" main.py
  ```
* **Run Single Dry-Run / Mock Check**:
  ```powershell
  & "C:\Users\Sephi\AppData\Local\Python\bin\python.exe" main.py --mock --once
  ```
* **Key Runtime Files (git-ignored under `data/` and `logs/`)**:
  * Live logs: `logs/monitor.log`
  * Structured alert audit log: `logs/decisions.jsonl`
  * Paper-trading live state: `data/paper_portfolio.json`
  * Paper-trading execution journal: `logs/paper_trades.jsonl`
  * Cooldown persistence: `data/cooldown_state.json`, `data/microstructure_cooldown.json`
  * Auto-pruned PNG cards (capped at 15 files): `data/cards/`

---

## 4. Mandatory Project Rules (`AGENTS.md`)

Read `AGENTS.md` in full before modifying any code. Non-negotiable invariants:
1. **Strict Neutral Quantitative Naming**: Never use non-neutral or sensitive terms in commits, code, comments, docs, or tracked files.
2. **Layer 1 Purity**: Pure Python stdlib only; zero LLM or `layer2` imports.
3. **Real Provider Key Contracts**: Verify every `extra_signals` key matches actual `.name` emitted by registered providers (`onchain_flow`, `cross_exchange_spot`, `microstructure`, `cycle_stage`).
4. **Isolated Test State**: Always pass temporary paths or `None` for `cooldown_state_path`, `decision_log_path`, `state_path`, and `trade_log_path` in tests.
5. **Two-Sided Backtest Audit**: Report both false-alarm suppression AND recall/earliness on optimal entry/exit points.
6. **Git Discipline**: Never commit or push unless explicitly requested by the user.

---

## 5. Companion Handoff Documents

Read these next in order:
1. [`docs/handoff/ARCHITECTURE_AND_CONTRACTS.md`](./ARCHITECTURE_AND_CONTRACTS.md) — Exact module map, signal schemas, and scorer rules.
2. [`docs/handoff/EXPERIMENT_SPEC.md`](./EXPERIMENT_SPEC.md) — Full specification of the live `$1.2M` 1x-perpetual paper-trading experiment.
3. [`docs/handoff/KNOWN_ISSUES.md`](./KNOWN_ISSUES.md) — Fixed overnight regressions + open logic/engineering items for the incoming agent to audit.
