---
name: altcoin-quant-research
description: >-
  Quantitative forensics and cross-project research workflow for historical wave
  segmentation, cohort fingerprinting, mid-wave washout vs. terminal distribution
  modeling, and Codex worker handoff. Use when running offline historical studies
  or synchronizing research findings with the standalone Codex analytics project.
---

# Quantitative Forensics & Research Workflow (`altcoin-quant-research`)

## 1. Handoff Context & Reusable Modules

- Local standalone research specification & handoff kit (git-ignored):
  `data/codex_research_handoff/` (`01_PROJECT_CHARTER.md` through `04_DATA_SOURCES_AND_PITFALLS.md`, `CODEX_PROMPT.md`).
- Reusable local modules in this repo:
  - `research/history_fetcher.py` (paginated Binance Futures history + disk cache)
  - `research/fingerprint.py` & `research/run_study.py`
  - `layer1/onchain.py` & `layer1/holder_clusters.py`
  - `layer1/cross_exchange.py` & `layer1/adaptive.py`

## 2. Hard Data Constraints (Avoid Known Pitfalls)

1. **Binance 30-Day Cutoff**: `openInterestHist`, `globalLongShortAccountRatio`, `topLongShortPositionRatio`, and `takerlongshortRatio` return only ~30 days. For older historical waves (>30d), rely on:
   - Full-history `/fapi/v1/klines` (including taker buy share `k[10]/k[7]`) & `/fapi/v1/fundingRate`;
   - Gate.io / Bitget historical spot candles for spot-vs-perp basis reconstruction;
   - Full-history Alchemy `alchemy_getAssetTransfers` for EVM holder flows;
   - A lightweight local daily snapshot archiver to build >30d OI/L-S/SmartMoney history forward.
2. **Cache Everything Locally**: Persist fetched series to disk (Parquet/JSON/SQLite) with `120–250ms` inter-request delays to avoid `HTTP 429`. Store large caches outside OneDrive sync or write atomically to prevent Windows `[WinError 5]` locks.
3. **Strict On-Chain Hygiene**: Never count unwatched retail DEX swaps (`to_dex`) as top-holder selling; isolate `internal_shuffle`.
4. **Windows Network Proxy**: Local system proxy is `http://127.0.0.1:7890` when running `git` or non-IE HTTP clients.

## 3. Research Deliverable Standard

Every historical cohort study or live-coin diagnosis must output:
1. Normalized multi-wave fingerprint metrics (base duration, Wave 1 multiple, mid-wave washout depth & duration, Wave 2/3 expansion, volume ramp ratio, UTC active session, funding & spot-basis lead-lag).
2. Objective `Mid-Wave Washout` vs. `Terminal Distribution` scorecard.
3. Actionable 1x-unleveraged spot/perp staged entry zones, structural invalidation level, and terminal exit triggers — plus any calibrated threshold updates to port back into `altcoin_monitor` via a linked Linear issue.
