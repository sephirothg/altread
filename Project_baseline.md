# Current Project State

## Status
- [x] Project skeleton & modular structure (`config/`, `layer1/`, `layer2/`, `layer3/`, `utils/`, `scripts/`, `docs/`, `tests/`)
- [x] Config system for coins & thresholds (`.env.example`, `.env`, `config/coins.json`, `config/settings.py`, `config/watchlist.py`)
- [x] Layer 1 core (pure-Python 60s Binance futures polling + configurable dynamic anomaly rules + dry-run/mock mode, zero LLM) — **verified live on Binance USDT-M Futures**
- [x] Layer 1 → Layer 2 trigger interface (`TriggerEvent`, `TriggerHandler`, `MonitorPipeline`)
- [x] Layer 2 live 2-hour fetchers + local Ollama client (`CryptoNewsSource` RSS/CryptoPanic, `RedditSocialSource`, `BinanceSquareSource`, `XSocialSource`, `OllamaClient`)
- [x] Layer 3 alerting & cooldown (strict L1+L2 dual gate + per-tier cooldown + Telegram Bot push & on-demand `/cati` `/list` `/risk` interactive queries + Tailscale → Mac Mini iMessage + JSONL audit log)
- [x] Custom signal extension hooks designed & documented (`layer1/extensions.py`, `layer2/extensions.py`, `utils/extension_hooks.py`, `docs/extension_hooks.md`)
- [x] Pure-Python on-chain flow monitoring extension (`layer1/onchain.py`, `utils/onchain_hooks.py` — EVM via Alchemy + GoPlus auto CEX/DEX LP discovery + expanded Binance/Gate/Bitget/MEXC/Bybit/OKX/KuCoin/HTX hot wallet dictionary, TON via tonapi.io, 0 LLM cost, rolling 1h+24h ledger, 4-bucket separation: realized / redistributed / external inflow / internal shuffle, ant-moving cumulative triggers, Telegram `/onchain` command)
- [x] Pure-Python cross-exchange spot & perp-spot basis divergence monitor (`layer1/cross_exchange.py`, `utils/cross_exchange_hooks.py` — batch Gate/Bitget/MEXC/KuCoin/Binance Spot + DexScreener DEX pools, liquidity-filtered VWAP & lead-venue basis, rolling 1h spot-vs-perp velocity divergence, negative-funding trap suppression, fused into `RiskScorer`, `cycle_stage.py`, Layer 2 context, and PNG cards, 0 LLM cost)
- [x] Binance real-time forced liquidation WebSocket (`layer1/liquidation_stream.py`) + Binance Smart Money whale metrics (headcount, win ratio, avg entry, 1h/24h net flows) + structured Chinese iMessage alert format
- [x] Pure-Python multi-factor risk scorer (`layer1/risk_scorer.py`) + 3-tier priority routing (`P0` Critical Distribution/Dump Risk fast-path, `P1` Pivot Warning, `P2` Normal) with per-tier cooldown penetration (`10m`/`15m`/`30m`) & Beijing quiet hours (`00:00–09:00` UTC+8: `P0` only)
- [x] Pure-Python microstructure & universal cycle-stage bundle (`layer1/microstructure.py`, `layer1/cycle_stage.py`, `utils/microstructure_hooks.py`): 4H regime-gated 15m shakeout V-recovery vs. solid breakdown, short-cost breakout launch trigger, 12h stealth OI compression, `OI/24hVol` concentration & funding extremes, 7-stage universal cycle classifier (`当前阶段 + 大资金动向 + 大概率剧本`), and dynamic 90d-high / 3x-5x-8x-10x milestone triggers (0 LLM cost)
- [x] Zero-token retrospective review pipeline (`scripts/review_decisions.py`) grading `logs/decisions.jsonl` against subsequent Binance 15m klines into compact `logs/weekly_review.md`
- [x] Isolated historical cohort research scaffold (`research/history_fetcher.py`, `research/fingerprint.py`, `research/run_study.py`, `research/cases.example.json`) + `README.md`

## Watchlist
Verified live on Binance USDT-M Futures (`status=TRADING`) + on-chain contract configured (12 coins):
- `LAB` → `LABUSDT` (BSC)
- `4` → `4USDT` (BSC)
- `FOLKS` → `FOLKSUSDT` (BSC)
- `ZEST` → `ZESTUSDT` (BSC)
- `CATI` → `CATIUSDT` (TON)
- `IDOL` → `IDOLUSDT` (BSC)
- `STAR` → `STARUSDT` (BSC)
- `NOT` → `NOTUSDT` (TON)
- `牛来` → `牛来USDT` (BSC)
- `龙虾` → `龙虾USDT` (BSC)
- `我踏马来了` → `我踏马来了USDT` (BSC)
- `HMSTR` → `HMSTRUSDT` (TON)

Managed in `config/coins.json`; supports shorthand strings, per-coin `threshold_overrides`, and `custom_metadata`, plus CLI `--add-coin` / `--remove-coin` / `--list-coins`.

## What Was Created
- `config/`: `coins.json`, `watchlist.py`, `settings.py`
- `layer1/`: `binance_client.py` (live Binance USDT-M perp client + Smart Money API + 30d daily context + `MockMarketDataClient`), `rules.py` (price, volume spike with dynamic 3-factor USD floor, OI spike, delta/crossing L/S ratio, delta smart-money proxies), `risk_scorer.py` (multi-factor pure-Python P0/P1/P2 risk scorer), `microstructure.py` (4H regime-gated 15m shakeout/breakdown, 12h stealth OI build, `OI/24hVol` concentration & funding extremes), `onchain.py`, `liquidation_stream.py`, `detector.py`, `poller.py`, `extensions.py`
- `layer2/`: `interface.py`, `http_utils.py` (numeric-ticker-safe symbol matching), `news_source.py` (RSS + optional CryptoPanic), `social_sources.py` (Reddit JSON, Binance Announcements/Square, X API v2 / RSS bridge), `sources.py`, `ollama_client.py`, `analyzer.py`, `extensions.py`
- `layer3/`: `cooldown.py` (per-tier cooldown with JSON persistence: `P0` 10m / `P1` 15m / `P2` 30m), `card_renderer.py` (HTML->2x Retina PNG dashboard card via local Chrome/Edge), `telegram.py` (stdlib Telegram Bot text/photo transport, subscriber store & `CompositeAlertChannel`), `telegram_bot.py` (pure-Python long-polling on-demand `/cati` `/list` `/risk` `/subscribe` bot returning 2-part text+PNG), `imessage.py` (`IMessageWebhookChannel`, `IMessageSSHChannel`, `IMessageChannel`), `alert_manager.py` (dual-layer gate, P0 fast-path, Beijing `00:00-09:00` quiet hours, 2-part plain-Chinese caption + PNG card, JSONL audit log)
- `research/`: `history_fetcher.py`, `fingerprint.py`, `run_study.py`, `cases.example.json` (isolated historical microstructure cohort analysis)
- `scripts/`: `verify_live.py` (live Binance & Ollama health check), `review_decisions.py` (zero-token retrospective decision audit), `mac_mini_imessage_bridge.py` (optional stdlib HTTP bridge for Mac Mini over Tailscale)
- `utils/`: `env.py`, `logging_config.py`, `models.py`, `pipeline.py`, `extension_hooks.py`, `onchain_hooks.py`, `microstructure_hooks.py`
- `docs/extension_hooks.md`: Architecture and registration guide for custom signal modules
- `main.py`: CLI entrypoint (`--dry-run`, `--mock`, `--simulate-spike`, `--once`, `--cycles`, `--list-coins`, `--add-coin`, `--remove-coin`)
- `tests/`: 48 unit & integration tests across config, Layer 1, Layer 2, Layer 3 (including Telegram Bot), microstructure signals, on-chain, risk scoring, quiet hours, retrospective review, extension hooks, and `research/`

## Key Decisions
- Zero mandatory third-party Python packages (uses Python 3.11+ stdlib only) so it runs cleanly on Windows out of the box.
- Poll interval: 60 seconds (configurable via `POLL_INTERVAL_SECONDS`).
- Cooldown: 30 minutes per coin after alert (configurable via `ALERT_COOLDOWN_MINUTES`), persisted to `data/cooldown_state.json`.
- Layer 1 stays strictly pure Python with zero LLM calls; Layer 2 runs ONLY on Layer 1 `TriggerEvent` when not in cooldown.
- Layer 3 sends alerts ONLY when both Layer 1 anomaly AND Layer 2 `passed=True` succeed.
- Numeric/short tickers like `4` require explicit crypto markers (`$4`, `#4`, `4USDT`, `4/USDT`, `4 token/coin/perp`) in Layer 2 news/social matching to avoid false positives.
- Custom signals/context plug into `Layer1HookRegistry`, `Layer2HookRegistry`, `coin.custom_metadata`, and `ExtensionHookBundle` without modifying core logic.

## Next Immediate Task
1. Live monitoring is active (`DRY_RUN=false`, `IMESSAGE_ENABLED=true`) — monitor real alerts via iMessage and review `logs/decisions.jsonl` over time to fine-tune per-coin `threshold_overrides` in `config/coins.json`.
2. Optional: add `X_BEARER_TOKEN` (or `X_RSS_BRIDGE_URLS`) and `CRYPTOPANIC_API_TOKEN` in `.env` to enrich Layer 2 coverage.
3. Build custom microstructure signal modules via `ExtensionHookBundle` (see `docs/extension_hooks.md`) from validated `research/` findings.

## Notes for next session
- All 66 unit & integration tests pass on Python 3.14.7 (`C:\Users\Sephi\AppData\Local\Python\bin\python.exe -m unittest discover -s tests -v`).
- Layer 2 external sources streamlined (`LAYER2_NEWS_RSS_ENABLED=false`, `LAYER2_REDDIT_ENABLED=false`, `BinanceSquareSource` ON for official announcements); Layer 2 prompt uses `worth_alerting` semantics + bearish-warning rescue net + Chinese-only fallback (~2.0s per eval, 6/6 live benchmark pass).
- Layer 1 rules use delta/crossing L/S & smart-money triggers + dynamic 3-factor volume floor (`max($50k, 0.5% * OI_USD, 2.5x * 24h_vol/1440)`) + 5-factor pure-Python `RiskScorer`.
- Priority tiers & quiet hours:
  - `P2` (Normal): 30m cooldown, requires Layer 2 pass, suppressed during Beijing `00:00–09:00`.
  - `P1` (Pivot Warning, score `3–4`): 15m cooldown (penetrates `P2`), runs through Layer 2, suppressed during Beijing `00:00–09:00`.
  - `P0` (Critical Distribution/Dump Risk, score `>=5` & `>=2` factors): 10m cooldown (penetrates `P1`/`P2`), fast-path bypasses Layer 2 (`P0_BYPASS_LAYER2=true`), **pushes 24/7 including `00:00–09:00` Beijing Time**.
- Tailscale → Mac Mini iMessage HTTP bridge verified end-to-end (`HTTP 200`, multi-recipient). `.env` is set to `APP_ENV=production`, `DRY_RUN=false`, `IMESSAGE_ENABLED=true`.
