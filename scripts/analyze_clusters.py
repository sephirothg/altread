"""CLI tool to run local Bubblemaps-style holder cluster analysis on watchlist coins."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.settings import load_config
from config.watchlist import load_watchlist
from layer1.binance_client import BinanceFuturesClient
from layer1.holder_clusters import (
    analyze_coin_clusters,
    render_cluster_html,
    render_cluster_markdown,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Analyze linked on-chain top-holder clusters.")
    parser.add_argument("symbols", nargs="+", help="Coin symbols from config/coins.json (e.g. GWEI SKYAI IDOL)")
    parser.add_argument("--out-dir", default="data/clusters", help="Output directory for HTML/JSON reports")
    parser.add_argument("--holders", type=int, default=25, help="Top holders to fetch per coin")
    args = parser.parse_args()

    cfg = load_config(".env")
    coins = {c.symbol.upper(): c for c in load_watchlist("config/coins.json")}
    bc = BinanceFuturesClient(cfg.binance)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    for raw_sym in args.symbols:
        sym = raw_sym.strip().upper()
        coin = coins.get(sym)
        if coin is None:
            print(f"[SKIP] {sym} not found in config/coins.json")
            continue
        snap = bc.fetch_snapshot(coin)
        report = analyze_coin_clusters(
            coin,
            price_usd=snap.price,
            alchemy_api_key=cfg.onchain.alchemy_api_key,
            holder_limit=args.holders,
        )
        md = render_cluster_markdown(report)
        print(md)
        print()
        html_path = out_dir / f"{sym}_clusters.html"
        json_path = out_dir / f"{sym}_clusters.json"
        html_path.write_text(render_cluster_html(report), encoding="utf-8")
        json_path.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Saved: {html_path} & {json_path}\n" + "=" * 72)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
