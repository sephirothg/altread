# Project Rules for Antigravity

## Goal
Build a 3-layer altcoin monitoring system for Binance USDT-M perpetual futures.

- Layer 1: Pure Python stdlib (zero LLM cost). Poll every 60s: price, volume, Open Interest, long/short ratio, smart-money whale metrics, staggered on-chain flows (BSC/TON), cross-exchange spot divergence, 4H/15m microstructure, composite exit-risk scoring (P0/P1/P2), and 0–100% launch confidence scoring.
- Layer 2: Triggered only by Layer 1 (async non-blocking in live mode). Local Ollama (`qwen3.5:9b`) verifies triggers with structured Chinese reasoning and Binance announcements context (P0 critical risk fast-paths directly).
- Layer 3: High-value Telegram Bot alerts (plain-Chinese summary + 2x Retina HTML-to-PNG card + on-demand `/list`, `/risk`, `/onchain`, `/<symbol>` queries). Tiered cooldowns (`P0 10m / P1 15m / P2 30m`) and Beijing quiet hours (`00:00–09:00 UTC+8`: P0 only).

## Constraints
- Coins are dynamic (`config/coins.json`): easy to add/remove coins and per-coin on-chain metadata.
- Layer 1 must stay pure Python stdlib with zero LLM/`layer2` imports.
- Prefer modular, readable code. Use `.env` for keys and thresholds.
- Runtime: Windows + local Ollama (RTX 5080) + Telegram Bot.
- Keep `data/cards/` bounded via automatic PNG pruning.
- On-chain alert sensitivity stays fixed (`$50k` / `0.20%` supply floor; do not tie to futures volume).
- Entry plans assume **1x unleveraged spot** staging (probe + primary pullback zone + deep retest + practical structural invalidation).
- Static multi-month accumulation (`BASE_WATCH`) stays silent (no push alerts); push launch alerts only on high-confidence (`>= 70%`) volume + structure wakeups.

## Verification & Backtest Discipline (Mandatory)
Before finishing any logic change, optimization, or backtest, verify end-to-end coherence across the full pipeline:
1. **Real Provider Key Contract**: Confirm every `extra_signals` key read by downstream scorers, Layer 2, alert formatters, cards, and Telegram commands matches the actual `.name` emitted by registered Layer 1 providers (`onchain_flow`, `cross_exchange_spot`, `microstructure`, `cycle_stage`).
2. **Full-Chain Logic Check**: Verify Layer 1 (`RiskScorer` P0/P1/P2 + `LaunchScorer` veto & trap filters) -> Layer 2 (sentiment consistency & neutral-noise filter) -> Layer 3 (tiered cooldowns, `00:00–09:00` BJ P0-only quiet hours, card render & cleanup) all work together with zero contradictions.
3. **Isolated State in Tests**: Always pass temporary paths (or `None`) for `cooldown_state_path` and `decision_log_path` in unit tests so tests never collide with live `data/` or `logs/` files.
4. **Two-Sided Backtest Audit**: When backtesting launch or risk rules, explicitly report **both** false-alarm suppression AND recall/earliness on optimal ambush/exit points (including any missed moves and why).
5. **Post-Restart Live Check**: After restarting the live daemon, inspect `logs/monitor.log` to confirm clean polling cadence, on-chain warmup, and zero unexpected warnings/errors.

## Coding Standards
- Python 3.11+ (stdlib-first)
- Type hints where useful
- Clear function/class names
- Config-driven (thresholds, coins, intervals in config or `.env`)
- Git-friendly: small commits, clear messages (never commit/push unless explicitly requested)
- Always write/update unit tests and end-to-end contract tests when adding logic

## Do Not
- Hard-code coin lists deep in logic
- Put LLM calls in Layer 1
- Make giant monolithic files
- Rely solely on mocked dict keys without verifying real provider wiring
- Use non-neutral naming in commits, docs, or tracked files (keep all identifiers strictly neutral quantitative terms)
