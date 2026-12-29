---
name: altcoin-backtest-verification
description: >-
  Mandatory end-to-end verification, provider key contract check, two-sided backtest
  audit, and neutral-naming gate for any logic, threshold, or scorer change in
  altcoin_monitor. Use before completing any PR, rule optimization, or Linear ticket.
---

# Verification & Two-Sided Backtest Gate (`altcoin-backtest-verification`)

Run every check below before marking any logic change or Linear issue complete.

## 1. End-to-End Coherence Checklist

1. **Real Provider Key Contract**:
   - Confirm every `extra_signals` read across `layer1/`, `layer2/`, `layer3/` matches the exact registered `.name`: `onchain_flow`, `cross_exchange_spot`, `microstructure`, `cycle_stage`.
   - Ensure `tests/test_launch_scorer.py::test_provider_key_contract_end_to_end` passes.
2. **Continuous Clamped Adaptive Scaling (`layer1/adaptive.py`)**:
   - Verify no static market-cap tier tags are introduced.
   - Confirm every dynamic threshold has both a lower floor (blocks micro-cap dust) and an upper cap (prevents 10x–30x runs from blinding top exits), and `ATR_4H` uses median clamped to `[2.5%, 12.0%]`.
3. **Full-Chain Consistency**:
   - Layer 1 (`RiskScorer` P0/P1/P2 + `LaunchScorer` veto & trap guards) -> Layer 2 (Chinese-only, sentiment consistency, neutral-noise filter) -> Layer 3 (tiered cooldowns `P0 10m / P1 15m / P2 30m`, Beijing `00:00–09:00` P0-only quiet hours, trigger-driven card highlights, 15-PNG pruning).
   - Confirm Layer 1 purity: `tests/test_layer1.py::test_layer1_contains_zero_llm_references` passes.

## 2. Automated Test & Neutral-Naming Gate

```powershell
& "C:\Users\Sephi\AppData\Local\Python\bin\python.exe" -m unittest discover -s tests -q
```

- All unit tests must use isolated temp directories or `None` for `cooldown_state_path`, `decision_log_path`, `state_path`, and `trade_log_path`.
- Run a neutral-naming grep across all modified/created tracked files and verify 0 sensitive hits.

## 3. Two-Sided Backtest Reporting Standard

Whenever backtesting launch, risk, or exit rules, explicitly report **both sides**:
1. **Precision / Noise Suppression**: False-alarm reduction (e.g., before vs. after alert count on sideways bases and washouts).
2. **Recall / Earliness**: Exact capture rate, entry price/timing, and max adverse excursion on optimal 1x-spot ambush & top-exit points — explicitly listing any missed moves and why.
