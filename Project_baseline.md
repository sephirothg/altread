# Current Project State

> **Single Source of Truth**: For full architecture contracts, active watchlist, and open audit items, see [`docs/handoff/HANDOFF.md`](docs/handoff/HANDOFF.md), [`docs/handoff/ARCHITECTURE_AND_CONTRACTS.md`](docs/handoff/ARCHITECTURE_AND_CONTRACTS.md), and [`docs/handoff/KNOWN_ISSUES.md`](docs/handoff/KNOWN_ISSUES.md).

## Active Watchlist (`config/coins.json`, 14 coins)
- BSC (10): `LAB`, `4`, `FOLKS`, `ZEST`, `IDOL`, `STAR`, `牛来`, `龙虾`, `我踏马来了`, `SKYAI`
- ETH (1): `GWEI`
- TON (3): `CATI`, `NOT`, `HMSTR`

## Implemented Pipeline Summary
- **Layer 1 (Pure Python stdlib, 0 LLM)**: 60s Binance USDT-M Futures polling, Smart Money whale telemetry, 5m `!forceOrder@arr` WebSocket liquidations, staggered 5m on-chain 4-bucket & 2-hop flow monitor (EVM via Alchemy + GoPlus, TON via TonAPI, persisted rolling 24h ledger), cross-exchange spot divergence (Binance/Gate/Bitget/MEXC/KuCoin + DexScreener), 4H/15m/12h microstructure + 24h futures taker sell aggregation, universal 90d cycle-stage classifier, continuous clamped adaptive thresholds (`layer1/adaptive.py`), 7-factor `RiskScorer` (`P0/P1/P2`), and 0–100% `LaunchScorer` (`NONE/BASE_WATCH/PRE_LIFTOFF/IGNITION`).
- **Layer 2 (Local Ollama)**: Async non-blocking `qwen3.5:9b` verification with Binance official announcements (`BinanceSquareSource`), Chinese-only guard, sentiment consistency guard, and P2 neutral-noise suppression (`P0` bypasses Layer 2 via fast-path).
- **Layer 3 (Telegram Bot + Paper Trader + Watchdog)**: Telegram Bot alerts & on-demand queries (`/list`, `/risk`, `/onchain`, `/sim`, `/<symbol>`), tiered cooldowns (`P0 10m / P1 15m / P2 30m`), Beijing quiet hours (`00:00–09:00 UTC+8`: P0 only), 2x Retina HTML-to-PNG cards with auto-pruning (`data/cards/`), toggleable 1x perpetual paper-trading simulator (`layer3/paper_trader.py`), rotating `logs/decisions.jsonl`, and Windows anti-sleep / single-instance / auto-restart supervisor (`watchdog.py`).
- **Offline Verification & Research**: `scripts/review_decisions.py`, `scripts/analyze_clusters.py` (`layer1/holder_clusters.py`), `scripts/verify_live.py`, and isolated `research/` historical cohort scaffold.
