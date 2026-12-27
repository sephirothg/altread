# Known Issues, Fixed Regressions & Open Audit Items

> **Last Audited**: 2026-12-27 12:31 UTC+8 (after 11h overnight audit + adaptive threshold engine upgrade)
> **Test Suite Status**: 78/78 passing (`python -m unittest discover -s tests -q`)

---

## 1. Recently Fixed Production Bugs (Do NOT Regress)

| # | Bug Observed in Live Production | Root Cause | Fix & Regression Test |
| :--- | :--- | :--- | :--- |
| **1** | **`STAR` false P0 storm (`06:41–08:57 BJ`) + 6x position halving in sim** | `STAR` micro-cap meant `$14k` equaled `0.20%` supply; `RiskScorer` & `OnChainAnomalyRule` lacked a hard `$50k` USD minimum on `%`-based triggers, and `detector.py` lacked 60m P0 state deduplication. | Enforced `in_usd >= $50k` hard floor in `risk_scorer.py` & `onchain.py`; added 60m P0 state dedup in `detector.py`; increased defensive P0 trim cooldown to 4h in `paper_trader.py`. Covered by `test_star_14k_onchain_not_p0_and_p0_dedup_prevents_repeated_halving`. |
| **2** | **`CATI` falling-knife add (`$20k @ $0.04745`)** | `short_cost_breakout` fired on a tiny 1m bounce during a post-peak downtrend; `paper_trader.py` added without checking 4H trend or launch confidence. | Added constructive trend confirmation gate (`l_conf >= 50` or bullish 4H green bar + positive SM 1h) in `paper_trader.py`. Covered by `test_short_cost_breakout_does_not_add_on_falling_knife`. |
| **3** | **Binance `HTTP 429` rate limits (337 overnight skips on last 4 coins)** | 12 coins × 11 REST calls/min with `4×4` burst concurrency exceeded Binance IP rate limits; 5m ratios were polled every 60s redundantly. | Switched `ticker/24hr` & `premiumIndex` to 30s-cached all-symbol batch calls (24/min -> 2/min), added 120s TTL cache on 5m ratios & Smart Money, reduced pool concurrency to `3×2`, caught `OSError` in `_get_json()`. |
| **4** | **OneDrive `[WinError 5] Access is denied` (58x) on `paper_portfolio.json`** | `PaperTradingSimulator` rewrote JSON 12 times/min inside OneDrive Desktop. | Throttled routine mark-to-market disk saves to 60s (immediate on fills/funding) with 3-attempt backoff retry & direct-write fallback. |
| **5** | **Silent signal key mismatch (`cross_exchange` vs `cross_exchange_spot`)** | `launch_scorer.py` and `telegram_bot.py` initially read `"cross_exchange"` instead of provider's `"cross_exchange_spot"`. | Unified all consumers to `"cross_exchange_spot"` and added permanent contract test `test_provider_key_contract_end_to_end`. |
| **6** | **Card ghost highlights & missing trigger values (`FOLKS` screenshot)** | `_detect_highlights()` lit up `sentiment` (red) on low-volume Taker `0.39` and `whale_short` on static underwater shorts; caption omitted exact trigger numbers. | Made card highlights strictly trigger-driven, added row-level `⚡` (`kv-hit`) highlighting + top `⚡ 触发数值` strip in card and caption, tightened sleepy `+0.06%..+0.08%` positive funding noise. Covered by `test_folks_highlight_precision_trigger_basis_and_sleepy_funding_guard`. |
| **7** | **Unit test collision with live `data/cooldown_state.json`** | Test created `Layer3AlertManager(..., dry_run=False)` without overriding `cooldown_state_path`. | Isolated all tests using `tempfile.TemporaryDirectory()` and codified in `AGENTS.md`. |
| **8** | **Rigid fixed thresholds across 20x FDV / 14x OI watchlist spread & micro-cap -> mid-cap transition risk** | Fixed `$150k` short-notional / `$1.5M` stealth OI blindspotted micro-caps (`STAR`, `HMSTR`); `LaunchScorer` on-chain veto lacked `$50k` USD floor; static tier tags would break if a micro-cap pumped 10x–30x into a mid-cap. | Added `layer1/adaptive.py` continuous clamped scaler (`FDV`, `OI_USD`, clamped median `ATR_4H` in `[2.5%, 12.0%]`) with hard exit upper caps (`$150k` 1h/24h on-chain), fixed `$50k` floor, post-10x multi-wave targets in `cycle_stage.py`, and `>=25%` NAV concentration rebalance in `paper_trader.py`. Covered by `tests/test_adaptive_scaling.py` (6 tests). |

---

## 2. Open Issues & Priority Audit Areas for the Incoming Agent

### High Priority (Verify After Next 6–12h Live Run)
1. **Monitor Adaptive Threshold Behavior & Zero `HTTP 429` Continuity in `logs/monitor.log`**:
   * Post-fix live checks at `12:03–12:31 BJ` confirmed `0` `HTTP 429` errors across all 12 coins. Audit after a full 12–24h run with `layer1/adaptive.py` live to confirm micro-cap coins (`STAR`, `我踏马来了`, `4`, `HMSTR`) unlock stealth/breakout signals cleanly without false-alarm inflation, and mid-caps (`IDOL`, `FOLKS`, `ZEST`) keep crisp top-exit sensitivity.
2. **Integrate Scheduled Token Unlocks Calendar (Missing High-Value Factor)**:
   * All derivative, microstructure, cross-exchange spot, and reactive on-chain transfer factors are live, but **proactive scheduled cliff-unlock alerts** (e.g., upcoming 7-day / 24-hour team/investor unlock `>= 2%` circulating supply) are not yet integrated as a Layer 1 signal or risk factor. Evaluate clean zero-cost / reliable sources (e.g., DefiLlama unlocks API or curated per-coin metadata schedule).
3. **Audit `LaunchScorer` Recall on Slow Low-Volume Grinds**:
   * In the 8-coin 30-day backtest (`1,392` 4H bars), `LaunchScorer` reduced noise by `-98.2%` (`850 -> 15` alerts/month) and nailed `EVAA $2.09 (+894%)`, `SKYAI $0.0385 (+68%) & $0.0695 (+103%)`, `CATI $0.0387 (+70%)`, `IDOL $0.0205 (+38%) & $0.0278`, and `AKE W1/W2/W3`.
   * **Known Tradeoff**: Slow, low-volume grinds with every 4H bar `< 1.8x` 7-day volume (e.g., `NOT` Dec 10–17 `+101%`, `LAB` Dec 5–12 `+42%`) were intentionally skipped to avoid re-opening 6-month sideways false alerts. Evaluate whether a dedicated **multi-day structural breakout tracker** (e.g., 3 consecutive 4H closes above 14-day high + rising OI + negative funding) can capture slow grinds without hurting precision.
4. **Evaluate `PaperTradingSimulator` Exit Sensitivity on Mid-Trend Washouts**:
   * Observe how `PaperTradingSimulator` behaves on coins like `IDOL` that exhibit `-20%` overnight washouts alongside steady `$30k–$50k/h` on-chain selling (`$565k` 24h realized) while external spot stays aligned (`+0.10%`). Verify whether `24h realized >= adaptive.onchain_24h_usd` (+2 pts) + `elevated_zone` + `funding` could prematurely trigger `P0` during a healthy mid-wave washout, or if `P0` should require either higher 1h velocity (`>= $150k/h`), structural breakdown, or cross-exchange spot divergence.
5. **Funding-Bleed Management for 1x Perp Positions**:
   * `FOLKS` bled `-$81.69` in 16 hours (`~-$120/day`, ~`88%/yr` drag) while flat (`0.00%`). Currently `/sim` only displays a warning after `-$1,500`. Consider whether high-carry stagnant positions should dynamically trim or alert earlier.

### Medium Priority (Reliability & Maintainability)
6. **Telegram Long-Polling Transient Disconnects (`WinError 10054`)**:
   * Overnight log recorded `162` transient `Telegram getUpdates error: [WinError 10054]` warnings (expected under Windows proxy/VPN idle socket resets; bot auto-recovers cleanly). Consider downgrading routine transient socket resets in `layer3/telegram_bot.py` from `WARNING` to `DEBUG` (logging `WARNING` only after 3 consecutive failures) to keep `logs/monitor.log` clean.
7. **Upstream Binance Smart Money Timestamp Lag**:
   * Binance's public `smart-money/signal/overview` endpoint occasionally lags real-time minute candles (`smart_money_update_ts_ms` can trail by minutes or hours on thin pairs). Verify whether `SmartMoney` freshness checks should guard rules that depend on `whale_long_qty` deltas.
8. **Large-File Refactoring Candidates** (Non-urgent):
   * `layer1/onchain.py` (~1,200 lines) — could be split cleanly into `onchain_clients.py` (EVM/TON RPC) + `onchain_ledger.py` (4-bucket classification & rule).
   * `layer3/alert_manager.py` (~1,090 lines) — could extract text/caption formatters into `layer3/formatters.py`.
9. **Cross-Exchange Spot Fallback for Newly Listed/Meme Pairs**:
   * Check which of the 12 watchlist coins have active CEX/DEX spot liquidity coverage vs. Binance-perp-only (`牛来`, `龙虾`, `我踏马来了` rely primarily on BSC DEX pools via DexScreener). Verify DexScreener contract lookup coverage in live logs.
