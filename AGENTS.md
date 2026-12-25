# Project Rules for Antigravity

## Goal
Build a 3-layer altcoin monitoring system for Binance perpetual futures.

- Layer 1: Pure Python (zero LLM cost). Poll every 60s: Open Interest, volume, long/short ratio, price change, basic smart-money signals. Detect anomalies.
- Layer 2: Only triggered by Layer 1. Use local Ollama to clean/summarize news + social sentiment (X, Binance Square, Reddit) from last 2 hours.
- Layer 3: High-value alert (iMessage) only when both Layer 1 anomaly + Layer 2 positive judgment. 30-minute cooldown per coin.

## Constraints
- Coins are dynamic: start with a small watchlist, must be easy to add/remove many coins later.
- Future expansion: custom microstructure and signal research modules. Design for new signals/info to be injected easily.
- Layer 1 must stay pure Python, no LLM calls.
- Prefer modular, readable code. Use .env for keys and thresholds.
- Windows + local Ollama (5080) + Tailscale to Mac Mini for iMessage.

## Coding Standards
- Python 3.11+
- Type hints where useful
- Clear function/class names
- Config-driven (thresholds, coins, intervals in config or .env)
- Git-friendly: small commits, clear messages
- Always write/update simple tests or verification scripts when adding logic

## Current Priority
1. Solid Layer 1 skeleton that is easy to expand
2. Clean trigger interface to Layer 2
3. Alert + cooldown system
4. Later: custom microstructure & signal extension modules

## Do Not
- Hard-code coin lists deep in logic
- Put LLM calls in Layer 1
- Make giant monolithic files
- Use non-neutral naming in commits, docs, or tracked files (keep all identifiers strictly neutral quantitative terms)
