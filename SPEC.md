# 3-Layer Altcoin Monitor Spec

> Canonical up-to-date technical contracts live in [`docs/handoff/ARCHITECTURE_AND_CONTRACTS.md`](docs/handoff/ARCHITECTURE_AND_CONTRACTS.md) and [`AGENTS.md`](AGENTS.md).

## Layer 1 – Hard Metrics & Quantitative Scoring (Pure Python, 0 LLM)
- Poll Binance USDT-M Perpetual Futures every 60s across dynamic `config/coins.json` watchlist
- Collect price, 1m volume, OI, global/top L/S, taker ratio, funding, Smart Money whale samples, 5m forced liquidations WS, staggered on-chain flows (EVM/TON with 4-bucket separation & 2-hop child tracking), cross-exchange spot divergence, 4H/15m/12h microstructure, and universal 90d cycle stage
- Continuous clamped adaptive thresholds (`layer1/adaptive.py`), 7-factor exit-risk scorer (`P0/P1/P2`), and 0–100% launch confidence scorer (`BASE_WATCH` silent; `PRE_LIFTOFF`/`IGNITION` push)

## Layer 2 – Local LLM Verification & Translation
- Triggered only by Layer 1 (async non-blocking; `P0` critical risk fast-paths directly)
- Local Ollama (`qwen3.5:9b`) + Binance official announcements verify signals and output plain-Chinese structured JSON with sentiment consistency and neutral-noise guards

## Layer 3 – Priority-Aware Telegram Alerts & Verification
- Telegram Bot alerts (tiered 2x Retina PNG cards for high-priority/launch/on-demand queries + fast text alerts for routine tiers)
- Per-tier cooldowns (`P0 10m / P1 15m / P2 30m`) and Beijing quiet hours (`00:00–09:00 UTC+8`: P0 only)
- Rotating `logs/decisions.jsonl` audit trail + zero-token `scripts/review_decisions.py` retrospective grading + optional 1x perpetual paper-trading simulator (`/sim`)
