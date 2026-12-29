---
name: altcoin-live-ops
description: >-
  Operational runbook for managing the live altcoin_monitor daemon, auditing
  logs/monitor.log and paper-trading journals, safely adding/removing coins in
  config/coins.json, and restoring paper portfolio state without race conditions.
  Use when checking live health, inspecting trade logs, or restarting main.py.
---

# Live Operations & Trade Audit Runbook (`altcoin-live-ops`)

## 1. Fast Health Check (Zero Token Bloat)

Never open `logs/monitor.log` or `logs/decisions.jsonl` with `read_file`. Run a targeted Python snippet to inspect:
- Latest 30 lines of `logs/monitor.log` (confirm 60s cadence, 0 `HTTP 429`, clean on-chain warmup, zero tracebacks).
- `data/paper_portfolio.json` top-level `total_equity_usd`, `cash_usd`, per-coin unrealized/realized/funding PnL, and `open_orders`.
- Non-`SEED_OPEN` rows of `logs/paper_trades.jsonl`.

## 2. Adding or Removing Watchlist Coins (`config/coins.json`)

1. Verify Binance USDT-M perp availability via `/fapi/v1/exchangeInfo`.
2. Resolve the official on-chain contract, chain (`bsc` / `eth` / `ton` / `arb` / `base`), and `total_supply` using `altcoin-onchain-clusters` rules (Gate.io currency API + active DEX pool sanity check — never trust raw DexScreener symbol search liquidity).
3. Update `config/coins.json` with strictly neutral tags/metadata.
4. `Layer1Poller` hot-reloads `config/coins.json` on the next 60s cycle automatically; verify `OnChain warmup <SYMBOL>` and `L1 <SYMBOL>` in `logs/monitor.log`.

## 3. Safe Daemon Restart & State Restoration Protocol

1. **Before mutating `data/paper_portfolio.json`**: ALWAYS stop the running `main.py` daemon first so its 60s save timer cannot overwrite your edits.
2. When reversing bug-affected simulated fills, adjust `qty`, `avg_entry_price`, `realized_pnl_usd`, `fees_paid_usd`, `cash_usd`, and `total_equity_usd` atomically, and append a `BUG_RESTORE` audit record to `logs/paper_trades.jsonl`.
3. Restart `main.py` outside sandbox (`& "C:\Users\Sephi\AppData\Local\Python\bin\python.exe" main.py`).
4. Wait for one full poll cycle (~30–60s) and verify `logs/monitor.log` confirms:
   - Restored portfolio loaded cleanly;
   - All enabled coins complete on-chain warmup;
   - Zero unexpected `WARNING`/`ERROR` or `HTTP 429` lines.
