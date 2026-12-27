# Live Paper-Trading Experiment Specification (`1x Perpetual Portfolio`)

> **Implementation**: `layer3/paper_trader.py` (`PaperTradingSimulator`)
> **Wiring**: `main.py` -> `Layer1Poller(on_snapshot=...)` & `TelegramOnDemandBot(/sim)`
> **Persisted State**: `data/paper_portfolio.json` (NAV & positions) + `logs/paper_trades.jsonl` (trade journal)
> **Unit Tests**: `tests/test_paper_trader.py`

---

## 1. Experiment Premise & Capital Structure

This continuous live simulation evaluates how well our 3-layer monitoring signals drive real-time position sizing, pullback execution, funding-carry management, and top-escape execution under an **event-driven asymmetric-catalyst thesis**:

* **Universe**: All 12 active coins in `config/coins.json`.
* **Instrument**: **1x unleveraged USDT-M Perpetual Long** (economically equivalent to spot without liquidation risk from normal flush wicks, while avoiding on-chain wallet visibility; incurs realistic Binance 8h funding carry and execution fees).
* **Initial Allocation (Restored Clean Baseline as of 2026-12-27 09:39 UTC+8)**:
  * **Seed Inventory**: `$50,000 USDT` 1x long per coin × 12 coins = **`$600,000` deployed** (seeded at 2026-12-26 21:56–21:58 UTC+8 live prices).
  * **Cash Reserve**: **`$600,000 USDT`** available to scale into high-conviction breakouts and pullback retests.
  * **Starting Equity (NAV)**: **`$1,200,000 USDT`**.
* **Position Risk Cap & Concentration Guard**:
  * Maximum `$180,000` cost basis per single coin (allows pressing 3–4 concurrent high-conviction trends without single-name concentration blowup).
  * **Single-Coin NAV Rebalance (`max_single_coin_nav_pct = 25.0%`)**: If a micro-cap surges 5x–20x into mid-cap territory so its live mark-to-market notional reaches `>= 25%` of total portfolio NAV with `>= +80%` unrealized gain, automatically harvests `25%` of the position back into cash (24h cooldown) to cap single-name concentration and 8h positive funding bleed.
* **Execution Friction Model**:
  * Market probe / urgent exit fee: `0.04%` (taker).
  * Resting pullback limit-order fill fee: `0.02%` (maker).
  * **8-Hour Funding Carry**: Accrues accurately at Binance funding slots (`00:00 / 08:00 / 16:00 UTC`): `cashflow = -(position_notional * funding_rate)`. Positive funding deducts cash; negative funding pays cash.

---

## 2. Core Trading Playbook

### A. Holding Discipline (Asymmetric Base Conviction)
* Do **NOT** panic-sell the `$50,000` base position during multi-week/multi-month quiet consolidation (`BASE_WATCH`) or routine `-10% ~ -25%` washouts when external spot is aligned and no distribution/P0 signal is present.

### B. Scale-In / Cash Deployment Rules (Blocked if `launch_vetoed` or `risk_tier == P0`)
1. **`PRE_LIFTOFF` (`launch_pre_liftoff`, confidence `70%–84%`)** — Optimal early wakeup out of tight 7-day base & 4H EMA20/50 coil (6h add cooldown):
   * Immediate **`$20,000` market probe** (prevents missing shallow-pullback fast trains).
   * Post 3 resting maker limit bids (24h expiry, auto-cancelled on P0 / spot dump / on-chain dump):
     * `$35,000` @ `entry_plan.buy_zone_high`
     * `$25,000` @ `entry_plan.buy_zone_low`
     * `$20,000` @ `entry_plan.deep_retest_price`
2. **`IGNITION` (`launch_ignition`, confidence `85%–100%`)** — High-conviction squeeze ignition (6h add cooldown):
   * Avoid chasing vertical spikes: modest `$15,000` market probe **only** if `price <= bar4h_open * 1.12` and `cost_basis <= $65,000`.
   * Post full pullback maker ladder: `$40,000` @ `buy_zone_high`, `$30,000` @ `buy_zone_low`, `$20,000` @ `deep_retest_price`.
3. **`short_cost_breakout`** (12h add cooldown, `risk_tier == P2`, `cost_basis < $150,000`):
   * Add **`$20,000`** ONLY with constructive trend confirmation (`launch.confidence_pct >= 50` OR (`regime_4h == "bullish"` AND `bar4h_change_pct > 0` AND `smart_money_net_1h_usd > 0`)). Strictly blocks falling-knife bounces.
4. **Post-Escape Wave-2 Reload** (4h add cooldown):
   * If a coin was previously exited down to `< $10,000` notional during a P0 crash and subsequently fires a fresh `PRE_LIFTOFF` or `IGNITION` (`>= 70%`) in clean conditions, reload `$50,000` base + pullback ladder.

### C. Exit, Profit-Harvesting & Trailing Protection Rules (Strict Precedence Over Adds)
1. **`P0` Critical Exit Risk**:
   * Immediately cancels all resting buy limit orders for the symbol.
   * **Hard Dump** (`cross_exchange_spot_dump` OR `risk.score >= 8` OR `effective_premium_pct >= 8%`): **100% `EXIT`** immediately (10m cooldown).
   * **Profitable P0** (`unrealized_pnl_pct >= +10%`): **85% `EXIT`** immediately (10m cooldown).
   * **Defensive P0** (flat/underwater, `score < 8`, no spot dump): **50% `TRIM`** with a **4-hour cooldown** (prevents repeated halving loops).
2. **`P1` Pivot Warning** (4h cooldown):
   * Cancels resting buy orders; trims **30%** if `unrealized_pnl_pct >= +25%` (or `>= +15%` with `realized_1h_usd >= adaptive.onchain_1h_severe_usd`).
3. **Cycle Milestones** (`milestone_cycle_multiple` / `milestone_90d_high`, 24h cooldown):
   * Harvests **20%** into liquidity when `unrealized_pnl_pct >= +50%`.
4. **Trailing High-Water-Mark Profit Lock** (protects multi-baggers even when Binance & external spot stay synced):
   * **Tier 1**: Peak gain `>= +60%` AND drawdown from peak `<= -22%` AND weakening tape (`risk.score >= 2` OR `regime_4h == "bearish"` OR `sm_1h <= -(adaptive.sm_outflow_1h_usd * 0.5)`) -> **50% `TRIM`**.
   * **Tier 2**: Peak gain `>= +120%` AND drawdown from peak `<= -28%` -> **80% `EXIT`**.
5. **Single-Coin Concentration Rebalance** (24h cooldown):
   * When a surging position reaches `>= 25%` of total portfolio NAV while `unrealized_pnl_pct >= +80%`, automatically trims **25%** into cash.
6. **Funding-Bleed Advisory**:
   * Surfaces a warning in `/sim` whenever a flat position (`abs(unrealized_pnl_pct) < 10%`) has accumulated `<= -$1,500` in positive funding drain.

---

## 3. Incoming Agent Review & Optimization Mandate

The incoming agent should periodically audit `data/paper_portfolio.json`, `logs/paper_trades.jsonl`, and `logs/decisions.jsonl` against realized market moves and evaluate:
1. **Signal Precision & Earliness**: Are `PRE_LIFTOFF` / `IGNITION` entries capturing real moves early without over-chasing?
2. **Pullback Limit Fill Rate**: Are `EntryPlan` limit bids (`buy_zone_high / low / deep_retest`) getting filled cleanly before continuations, or sitting too low/high?
3. **Exit Timeliness vs. Premature Shakeouts**: Do `P0` / `P1` / trailing stops protect peaks without getting shook out by normal mid-trend washouts (e.g., `-20%` leverage flushes like `IDOL 12-26 23:00`)?
4. **Funding Carry Efficiency**: Should persistently high positive-funding stagnant positions (e.g. `FOLKS` paying ~`+$80/16h`) dynamically reduce perp exposure or trigger a carry-rotation alert?
5. **Safe Iteration**: Test all logic adjustments with isolated unit tests + multi-coin historical backtests before touching live execution; remember commit `070c5b0` is the clean pre-simulation revert anchor.
