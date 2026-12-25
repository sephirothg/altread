# Current Project State

## Status
- [x] Project skeleton & modular structure (`config/`, `layer1/`, `layer2/`, `layer3/`, `utils/`, `scripts/`, `docs/`, `tests/`)
- [x] Config system for coins & thresholds (`.env.example`, `.env`, `config/coins.json`, `config/settings.py`, `config/watchlist.py`)
- [x] Layer 1 core (pure-Python 60s Binance futures polling + configurable dynamic anomaly rules + dry-run/mock mode, zero LLM) — **verified live on Binance USDT-M Futures**
- [x] Layer 1 → Layer 2 trigger interface (`TriggerEvent`, `TriggerHandler`, `MonitorPipeline`)
- [x] Layer 2 live 2-hour fetchers + local Ollama client (`CryptoNewsSource` RSS/CryptoPanic, `RedditSocialSource`, `BinanceSquareSource`, `XSocialSource`, `OllamaClient`)
- [x] Layer 3 alerting & cooldown (strict L1+L2 dual gate + 30-min per-coin cooldown + Tailscale → Mac Mini iMessage via HTTP webhook — **verified live HTTP 200 delivery** + JSONL audit log)
- [x] Custom signal extension hooks designed & documented (`layer1/extensions.py`, `layer2/extensions.py`, `utils/extension_hooks.py`, `docs/extension_hooks.md`)
- [x] Isolated historical cohort research scaffold (`research/history_fetcher.py`, `research/fingerprint.py`, `research/run_study.py`, `research/cases.example.json`) + `README.md`

## Watchlist
Verified live on Binance USDT-M Futures (`status=TRADING`):
- `LAB` → `LABUSDT`
- `4` → `4USDT`
- `FOLKS` → `FOLKSUSDT`
- `ZEST` → `ZESTUSDT`

Managed in `config/coins.json`; supports shorthand strings, per-coin `threshold_overrides`, and `custom_metadata`, plus CLI `--add-coin` / `--remove-coin` / `--list-coins`.

## What Was Created
- `config/`: `coins.json`, `watchlist.py`, `settings.py`
- `layer1/`: `binance_client.py` (live Binance USDT-M perp client + `MockMarketDataClient`), `rules.py` (price, volume spike with USD floor, OI spike, delta/crossing L/S ratio, delta smart-money proxies), `detector.py`, `poller.py`, `extensions.py`
- `layer2/`: `interface.py`, `http_utils.py` (numeric-ticker-safe symbol matching), `news_source.py` (RSS + optional CryptoPanic), `social_sources.py` (Reddit JSON, Binance Announcements/Square, X API v2 / RSS bridge), `sources.py`, `ollama_client.py`, `analyzer.py`, `extensions.py`
- `layer3/`: `cooldown.py` (30-min per-coin cooldown with JSON persistence), `imessage.py` (`IMessageWebhookChannel`, `IMessageSSHChannel`, `IMessageChannel` router), `alert_manager.py` (dual-layer gate + JSONL audit log)
- `research/`: `history_fetcher.py`, `fingerprint.py`, `run_study.py`, `cases.example.json` (isolated historical microstructure cohort analysis)
- `scripts/`: `verify_live.py` (live Binance & Ollama health check), `mac_mini_imessage_bridge.py` (optional stdlib HTTP bridge for Mac Mini over Tailscale)
- `utils/`: `env.py`, `logging_config.py`, `models.py`, `pipeline.py`, `extension_hooks.py`
- `docs/extension_hooks.md`: Architecture and registration guide for custom signal modules
- `main.py`: CLI entrypoint (`--dry-run`, `--mock`, `--simulate-spike`, `--once`, `--cycles`, `--list-coins`, `--add-coin`, `--remove-coin`)
- `tests/`: 31 unit & integration tests across config, Layer 1, Layer 2, Layer 3, extension hooks, and `research/`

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
- All 31 unit & integration tests pass on Python 3.14.7 (`C:\Users\Sephi\AppData\Local\Python\bin\python.exe -m unittest discover -s tests -v`).
- Layer 1 rules use delta/crossing L/S & smart-money triggers + `MIN_INTERVAL_VOLUME_USD=15000` floor; `MonitorPipeline` skips Layer 2 when a coin is already in its 30-min cooldown; Layer 2 prompt supports both bullish & bearish setups.
- Post-optimization 10-min live dry-run (40 polls across `LAB`, `4`, `FOLKS`, `ZEST`): 1 genuine trigger (`LAB` 12.56x volume spike `$23,885` vs `$1,901` avg -> L2 `passed=True`, `bullish`, `conf=0.85` in ~7s), 0 static false positives.
- Tailscale → Mac Mini iMessage HTTP bridge verified end-to-end (`HTTP 200`). `.env` is set to `APP_ENV=production`, `DRY_RUN=false`, `IMESSAGE_ENABLED=true`.
