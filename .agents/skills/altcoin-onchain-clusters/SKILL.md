---
name: altcoin-onchain-clusters
description: >-
  On-chain holder verification, 2-hop dynamic child-wallet monitoring, and local
  Bubblemaps-style holder cluster graph generation for EVM (BSC/ETH/ARB/Base) and TON
  tokens. Use when verifying token contracts, auditing on-chain sell pressure, or
  generating interactive HTML holder-cluster maps.
---

# On-Chain 2-Hop & Holder Cluster Runbook (`altcoin-onchain-clusters`)

## 1. Official Contract & Supply Verification (Avoid Scam Pools)

Never select a contract from DexScreener symbol search sorted by liquidity alone (scam pools spoof `$1B+` liquidity with `$0.01` volume).
1. Query `https://api.gateio.ws/api/v4/spot/currencies/{SYMBOL}` for official chain, deposit contract address, and `total_supply`.
2. Cross-check active DEX pools via DexScreener filtered to `vol24h >= $5,000` and `price` within `±30%` of Binance Futures price.

## 2. Running Local Holder Cluster Analysis

Generate Markdown, JSON, and interactive dark-mode Bubblemaps-style SVG/HTML reports (saved to git-ignored `data/clusters/`):

```powershell
& "C:\Users\Sephi\AppData\Local\Python\bin\python.exe" scripts\analyze_clusters.py GWEI SKYAI IDOL
```

- Outputs: `data/clusters/<SYMBOL>_clusters.html` and `data/clusters/<SYMBOL>_clusters.json`.
- Interpretation:
  - `active_top_supply_pct`: Combined share of non-CEX, non-DEX top holders.
  - `clustered_supply_pct`: Combined share of top holders linked by direct peer transfers (`high` confidence) or shared private upstream distributors (`medium` confidence, excluding known CEX/DEX/burn addresses and mass distributors >12 recipients).

## 3. Mandatory On-Chain Flow Classification Invariants (`layer1/onchain.py`)

When auditing or modifying `layer1/onchain.py`, strictly enforce:
1. **4 Mutually Exclusive Buckets**: `realized` (CEX/DEX sell), `redistributed` (wallet rotation, not yet sold), `external_inflow`, and `internal_shuffle` (isolated, never triggers alerts).
2. **Retail DEX Exclusion**: For unwatched addresses from contract-wide sweeps, **NEVER** count `to_dex` swaps or sub-floor (`< $50k`) transfers into `realized` or `redistributed`. Only watched top holders (`from_core`), dynamically enrolled 72h 2-hop child wallets (`from_hop2`), and single whale-sized (`>= $50k`) CEX deposits count as `realized`.
3. **Fixed Sensitivity Floor**: Keep the `$50k` hard USD floor on on-chain triggers; never tie the on-chain floor to futures 24h volume.
4. **TON CEX Labels**: Maintain verified TON CEX custody/hot wallet addresses in `DEFAULT_EXCHANGE_ADDRESSES` so TON CEX wallets are excluded from watched holder slots and recognized on `to_cex` deposits.
