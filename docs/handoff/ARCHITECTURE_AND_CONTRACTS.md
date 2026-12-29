# Architecture & Signal Contracts Reference

> **Purpose**: Single-page technical reference of module responsibilities, exact `extra_signals` dictionary contracts, scoring matrices, and layer boundaries.

---

## 1. Module Map

| Layer / Dir | Key Files | Responsibility |
| :--- | :--- | :--- |
| **Entrypoint** | `main.py` | Wires Layer 1 (`Layer1Poller`), Layer 2 (`Layer2Analyzer`), Layer 3 (`Layer3AlertManager`), `MonitorPipeline` (async worker in live mode), `PaperTradingSimulator`, and `TelegramOnDemandBot`. |
| **Config** | `config/settings.py`, `config/watchlist.py`, `config/coins.json` | Typed `.env` config dataclasses + dynamic watchlist with per-coin threshold overrides and on-chain metadata (`chain`, `contract`, `total_supply`, `watched_addresses`). |
| **Layer 1 Core** | `layer1/binance_client.py`, `layer1/liquidation_stream.py`, `layer1/poller.py`, `layer1/detector.py`, `layer1/rules.py` | Pure-Python stdlib Binance Futures client (batch 30s ticker/premium cache + 120s 5m ratio cache), 5m WebSocket liquidation stream, 3-worker concurrent poller, stateful detector with 60m P0/P1 dedup & 4h launch dedup. |
| **Layer 1 Signals** | `layer1/onchain.py`, `layer1/cross_exchange.py`, `layer1/microstructure.py`, `layer1/cycle_stage.py` | Four pluggable `SignalProvider` + `AnomalyRule` modules wired via `utils/*_hooks.py`. |
| **Layer 1 Scorers** | `layer1/adaptive.py`, `layer1/risk_scorer.py`, `layer1/launch_scorer.py` | Continuous clamped adaptive scaler (`FDV`, `OI_USD`, median `ATR_4H`), symmetric pure-Python 7-factor exit-risk (`P0/P1/P2`), and 0–100% launch confidence + 1x-spot `EntryPlan` (`NONE/BASE_WATCH/PRE_LIFTOFF/IGNITION`). |
| **Layer 2** | `layer2/analyzer.py`, `layer2/ollama_client.py`, `layer2/social_sources.py`, `layer2/sources.py` | Local Ollama (`qwen3.5:9b`) JSON verification + `BinanceSquareSource` official announcements, Chinese output guard, sentiment consistency guard, P2 neutral-noise suppression. |
| **Layer 3** | `layer3/alert_manager.py`, `layer3/card_renderer.py`, `layer3/telegram.py`, `layer3/telegram_bot.py`, `layer3/cooldown.py`, `layer3/channels.py`, `layer3/paper_trader.py` | Dual-layer gate, tiered cooldowns, Beijing quiet hours (`00:00–09:00`), trigger-driven HTML-to-PNG cards + pruning (`keep_latest=15`), interactive Telegram commands, and live 1x-perp paper-trading desk. |
| **Pipeline & Utils** | `utils/pipeline.py`, `utils/models.py`, `utils/extension_hooks.py`, `scripts/review_decisions.py` | Async dispatch worker with in-flight `(symbol, tier)` deduplication, shared dataclasses, retrospective decision grading CLI. |

---

## 2. Exact `snapshot.extra_signals` Provider Key Contract

Every downstream consumer (`risk_scorer.py`, `launch_scorer.py`, `detector.py`, `cycle_stage.py`, `analyzer.py`, `alert_manager.py`, `card_renderer.py`, `telegram_bot.py`, `paper_trader.py`) **MUST** read these exact keys (enforced by `tests/test_launch_scorer.py::test_provider_key_contract_end_to_end`):

1. **`"onchain_flow"`** (`OnChainSignalProvider.name`, persisted atomically to `data/onchain_ledger.json` in live mode):
   * `chain`, `is_fresh_poll`, `is_warmup`, `new_tx_count`, `watched_count`, `hop2_watched_count`, `total_supply`, `fdv_usd`, `status_1h`, `note_1h`
   * 1h metrics (alert-eligible, excludes warmup): `realized_1h_usd`, `realized_1h_pct`, `hop2_realized_1h_usd`, `cex_inflow_usd`, `cex_inflow_pct`, `dex_sell_1h_usd`, `redistributed_1h_usd`, `external_inflow_1h_usd`, `internal_shuffle_1h_usd`, `max_split_recipients`, `max_split_pct`, `max_split_usd`
   * 24h rolling ledger (exposed immediately after warmup with `is_fresh_poll=False` so alerts/cards have zero 5m blind window): `realized_24h_live_usd`, `realized_24h_live_pct`, `hop2_realized_24h_live_usd`, `redistributed_24h_live_usd`, `external_inflow_24h_live_usd`, `window_24h: {realized_usd, realized_tokens, realized_pct, cex_inflow_usd, cex_inflow_tokens, dex_sell_usd, hop2_realized_usd, redistributed_usd, redistributed_tokens, redistributed_pct, external_inflow_usd, internal_shuffle_usd, dist_avg_price, dist_price_note}`
2. **`"cross_exchange_spot"`** (`CrossExchangeSignalProvider.name`):
   * `status` (`"normal" | "warn" | "critical" | "unavailable"`), `has_binance_spot`, `active_venues`, `external_spot_vol_24h_usd`
   * `lead_venue`, `lead_price`, `lead_premium_pct`, `effective_premium_pct`, `worst_major_venue`, `worst_major_premium_pct`
   * Velocity dump fields: `spot_chg_1h_pct`, `spot_perp_1h_divergence_pct`
3. **`"microstructure"`** (`MicrostructureSignalProvider.name`):
   * Concentration: `oi_to_24h_vol_ratio`, `peak_oi_to_24h_vol_ratio`, `concentration_tier`
   * 4H regime, volatility & 7d breakout: `regime_4h` (`"bullish" | "neutral" | "bearish"`), `ema20_4h`, `ema50_4h`, `ema_ribbon_gap_pct`, `atr_4h_pct`, `atr_4h_clamped_pct`, `washout_low_72h`, `prior_24h_high`, `high_3d`, `high_7d`, `low_7d`, `bar4h_open/high/low/close/quote_vol/change_pct/vol_mult/vol_mult_7d`, `vol_24h_vs_7d_ratio`, `broke_3d_high`, `broke_7d_high`
   * 15m candle: `bar15m_classification` (`"none" | "shakeout_recovery" | "solid_breakdown"`), `bar15m_drop_from_open_pct`, `bar15m_body_pct`, `bar15m_lower_wick_pct`, `bar15m_recovery_ratio`
   * 4h/12h shifts & 24h futures taker sell (aggregated from 24 closed 1h klines, 0 extra API calls): `px_change_12h_pct`, `range_12h_pct`, `oi_change_4h_pct`, `oi_change_12h_pct`, `ls_change_4h_pct`, `ls_change_12h_pct`, `taker_sell_24h_usd`, `taker_sell_24h_tokens`, `taker_net_24h_usd`, `taker_sell_share_24h_pct`
4. **`"cycle_stage"`** (`CycleStageSignalProvider.name`):
   * `stage_code`, `stage_label_zh`, `mult_90d`, `defense_price`, `next_milestone_price`, `capital_action_zh`, `next_playbook_zh`
5. **Attached by `AnomalyDetector.evaluate()`**:
   * `snapshot.extra_signals["risk_assessment"]` & `event.extra_context["risk_assessment"]`
   * `snapshot.extra_signals["launch_assessment"]` & `event.extra_context["launch_assessment"]`
   * `event.extra_context["adaptive_thresholds"]` (continuous clamped anchors & active thresholds for telemetry/audits)

---

## 3. Scoring Matrices Summary

### Continuous Clamped Adaptive Thresholds (`layer1/adaptive.py`)
* Anchors: live `fdv_usd`, live `oi_usd`, and median 14-bar 4H True Range % clamped to `[2.5%, 12.0%]` (default `5.0%` when unavailable). No static market-cap tier tags.
* **On-Chain**: `1h_early = $50k` fixed floor; `1h_severe = clamp(FDV * 0.20%, $75k, $150k)`; `24h = clamp(FDV * 0.30%, $100k, $150k)` — prevents micro-cap dust noise AND prevents 20x pumps from blinding top exits.
* **Derivatives**: `liq_1pt = clamp(OI * 0.8%, $30k, $120k)`; `liq_2pt = clamp(OI * 2.5%, $100k, $350k)`; `sm_outflow_1h = clamp(OI * 1.5%, $40k, $200k)`; `sm_inflow_1h = clamp(OI * 0.5%, $30k, $100k)`; `min_short_notional = clamp(OI * 3.0%, $50k, $250k)`; `min_stealth_oi = clamp(FDV * 4.0%, $500k, $1.5M)`.
* **Volatility-Scaled Moves**: `bar4h_awake = clamp(ATR * 0.90, 3.5%, 9.0%)`; `bar15m_move = clamp(ATR * 0.60, 2.2%, 5.5%)`; `risk_1m_drop = clamp(ATR * 0.40, 1.5%, 4.0%)`.

### Exit-Risk Scorer (`layer1/risk_scorer.py`)
* **Tiers**: `P2` (`score < 3`), `P1` (`3 <= score < 5` or single strong factor), `P0` (`score >= 5` AND `>= 2` distinct factors, with main-wave short-squeeze dampening when retail `L/S < 0.70`, external spot aligned `< 3.5%`, no structural unwind, and 1h on-chain `< 0.50%` supply).
* **7 Factors**:
  1. On-chain realized cashout (`+3` for `>= adaptive.onchain_1h_severe_usd` or `>= 0.20% & >= $50k`; `+2` for `>= $50k` or 24h `>= adaptive.onchain_24h_usd` or split `>= 3` addrs & `>= $50k`)
  2. Elevated 30d price zone (`2.2x -> +1`, `3.0x -> +2`, upper wick `>= 8% -> +1`, max `+2`)
  3. Whale long cost breakdown / reduction (`+1..+2`)
  4. OI unwind drop (`<= -adaptive.risk_1m_drop_pct`) & Smart Money exit (`<= -adaptive.sm_outflow_1h_usd`) vs retail crowding (`+1..+2`)
  5. Long liquidation wave (`>= adaptive.liq_1pt_usd` / `liq_2pt_usd`) / aggressive taker sell dump (`+1..+2`)
  6. Positive funding overheating (`>= +0.05% -> +1`, `>= +0.10% -> +2`) & 15m solid breakdown (`+1`)
  7. Cross-exchange spot divergence (`>= 4% -> +2`, `>= 8%` or 1h velocity dump -> `+4`, `>= 15%` -> `+5` dual-factor P0)

### Launch Confidence Scorer (`layer1/launch_scorer.py`)
* **Hard Veto (`0%`)**: `risk.tier == P0` OR external spot `effective_premium_pct >= 4%` / velocity dump OR 1h on-chain realized `>= adaptive.onchain_1h_severe_usd` / (`>= 0.20%` AND `>= $50k`).
* **Trap Guards (`0%`)**: Crowded-long fake breakout (price surge + stagnant OI + retail `L/S >= 1.50` rising) OR retail-way-more-bullish (`L/S >= 1.80` & `>= 1.25x Top L/S`).
* **Wakeup Gate**: Requires 7-day volume wakeup (`>= 2.5x`, or `>= 1.8x` with exploding OI), price rise `>= adaptive.bar4h_awake_pct`, and constructive 4H structure (or deep-bottom reversal exception). Sleeping bases stay silent as `BASE_WATCH`.
* **0–100% Pillars**: 7d Volume+Breakout (`+30%`) + 4H EMA Ribbon Breakout (`+20%`) + Real OI Expansion (`+20%`) + Counter-Retail Squeeze / Whale Alignment (`+20%`) + Base Accumulation Ammo (`+15%`) minus penalties (overheated funding `-15%`, extended above 7d high `-10%`, pre-bar `>= 2.5x` 7d low `-25%`, retail crowding `-15%`).
* **Alert Thresholds**: `>= 70%` -> `PRE_LIFTOFF` (`P1`); `>= 85%` -> `IGNITION` (`P1`). Both respect `00:00–09:00` BJ P0-only quiet hours.
