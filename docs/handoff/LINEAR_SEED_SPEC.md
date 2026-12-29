# Linear Project & Issue Seed Specification (`Altbot / ALT`)

> **Team**: `Altbot` (`key: ALT`, `id: 17235d7e-1b6f-41d1-9040-957b37f29237`)
> **Lead**: `Sebastian Law` (`id: 6f23659a-bcf5-4ece-b254-584e3421e51f`)
> **Naming Policy**: Strictly neutral quantitative terminology only. Preserve existing `ALT-1` and `ALT-2` untouched.

---

## Project 1: `Altcoin Monitor (Live 3-Layer System)`
- **Priority**: High (`2`)
- **Summary**: `3-layer pure-Python Binance USDT-M perp monitor, local Ollama L2 verifier, Telegram Retina card bot, on-chain 2-hop tracker, and 1x perp paper trader.`
- **Milestones**:
  1. `M1: Core Pipeline & Adaptive Baseline`
  2. `M2: Live Reliability & Exit Precision`
  3. `M3: Unlock Calendar & Slow-Grind Recall`

### Project 1 Issues
1. **[Done | High | M1] `Layer 1 Adaptive Scaling, On-Chain 2-Hop Tracking & TON CEX Tagging`**
   - Shipped baseline verified at 90/90 unit & contract tests across 14 watchlist coins (`config/coins.json`).
   - Includes `layer1/adaptive.py` continuous clamped scaler (`FDV`, `OI_USD`, clamped median `ATR_4H`), `layer1/rules.py` adaptive floors, `layer1/onchain.py` 72h 2-hop dynamic child-wallet tracking + retail DEX swap exclusion + 9 verified TON CEX custody/hot wallet labels, and `layer1/holder_clusters.py` + `scripts/analyze_clusters.py` local Bubblemaps-style cluster analyzer.
2. **[In Progress | High | M2] `Live 1x-Perp Paper-Trading Experiment Audit & Exit Controls`**
   - Ongoing 14-coin 1x-perpetual live simulation (`layer3/paper_trader.py`, `data/paper_portfolio.json`, `logs/paper_trades.jsonl`).
   - Periodic audits of fill quality, `trend_supported` mid-wave washout dampening, 4h non-hard P0 cooldown + sub-`$2,500` dust cleanup, and realized vs. unrealized drawdown metrics.
3. **[Todo | High | M3] `Integrate Scheduled Token Unlock Calendar (Cliff Risk Factor)`**
   - Add proactive 7-day / 24-hour cliff unlock risk factor (`>= 2%` circulating supply) into Layer 1 `RiskScorer` and alert cards using zero-cost/reliable public schedule data.
4. **[Todo | Medium | M3] `Improve LaunchScorer Recall on Slow Low-Volume Grinds`**
   - Evaluate multi-day structural breakout detection (e.g., 3 consecutive 4H closes above 14d high + rising OI + supportive funding) for steady low-volume advances without degrading `-98%` sideways false-alarm suppression. Requires two-sided backtest audit.
5. **[Todo | Medium | M2] `Add Watch-Only / Wait-For-Entry Mode for Newly Added Watchlist Coins`**
   - Support a per-coin flag in `config/coins.json` so newly added coins can be monitored immediately without forcing `PaperTradingSimulator` to market-buy `$50k` during intraday spikes.
6. **[Todo | Low | M2] `Clean Up Telegram Long-Polling Transient Socket Warnings & Modularize Large Files`**
   - Downgrade routine Windows `[WinError 10054]` idle socket resets in `layer3/telegram_bot.py` to `DEBUG` (warn only after 3 consecutive failures) and optionally split `layer1/onchain.py` & `layer3/alert_manager.py`.

---

## Project 2: `Altcoin Quantitative Forensics (Research)`
- **Priority**: High (`2`)
- **Summary**: `Standalone pure data-analysis project for historical altcoin microstructure forensics, wave fingerprinting, washout-vs-top modeling, and live stage matching.`
- **Milestones**:
  1. `R1: Historical Data Lake & Cache`
  2. `R2: Cohort Fingerprints & Classifier`
  3. `R3: Live Stage Matcher & Reports`

### Project 2 Issues
7. **[Todo | Urgent | R1] `R1: Build Local Historical Data Fetcher & Disk Cache (OHLCV, Funding, Spot Basis, On-Chain)`**
   - Paginated cached fetchers for full Binance Futures OHLCV + Funding Rate, 30-day OI/L-S/Taker ratios + daily local snapshot archiver, Gate/Bitget historical spot basis, and Alchemy EVM / GoPlus / TonAPI top-holder transfers (excluding unwatched retail DEX swaps).
8. **[Todo | High | R2] `R2: Extract Multi-Wave Cohort Fingerprints & Build Washout-vs-Top Classifier`**
   - Segment historical waves across reference cohorts (`EVAA`, `LAB`, `SKYAI`, `AKE`, `RAVE`, `TRB`), compute repeatable microstructure signatures, and train/evaluate an objective `MID_WAVE_WASHOUT` vs. `TERMINAL_TOP` classifier.
9. **[Todo | High | R3] `R3: Build Live-State Cohort Stage Matcher for Priority Watchlist Targets`**
   - Match active watchlist symbols (`GWEI`, `SKYAI`, `IDOL`, `牛来`, `CATI`, `STAR`, `NOT`) against historical cohort analogs with forward-return distributions (3d/7d/14d/30d) and 1x-spot staged entry/exit zones.
