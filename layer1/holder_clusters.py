"""Pure-Python on-chain holder cluster graph analyzer & interactive bubble viewer (0 LLM).

Discovers linked non-exchange top-holder wallet clusters for any EVM (BSC/ETH/ARB/Base)
or TON token configured in ``config/coins.json``:
1. Fetches top holders + share percentages via GoPlus (EVM) or TonAPI (TON), cleanly
   separating known CEX wallets, DEX liquidity pools, burn addresses, and active holders.
2. Fetches historical token transfer history for the top active holders via Alchemy / TonAPI.
3. Links wallets into connected clusters via Union-Find when they share:
   - Direct peer-to-peer token transfers between two top holders (high confidence), OR
   - A common non-CEX, non-DEX, non-burn funding distributor (excluding mass airdrop/claim
     distributors touching >12 top holders).
4. Produces structured JSON, concise Markdown summaries, and a self-contained dark-mode
   interactive HTML/SVG bubble-cluster map (zero external CDN dependencies).
"""

from __future__ import annotations

import html
import json
import logging
import math
import urllib.request
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from config.watchlist import CoinConfig
from layer1.onchain import (
    DEFAULT_DEX_POOL_ADDRESSES,
    DEFAULT_EXCHANGE_ADDRESSES,
    LiveOnChainClient,
    OnChainTransfer,
    _CEX_NAME_KEYWORDS,
    _DEAD_ADDRESSES,
    _DEX_NAME_KEYWORDS,
    _GOPLUS_CHAIN_IDS,
    _is_dex_pool,
    _is_exchange,
)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class HolderNode:
    """Single top token holder with supply share and classification."""

    address: str
    supply_pct: float
    est_usd: float
    role: str  # "holder" | "cex" | "dex_lp" | "dead"
    is_contract: bool = False
    is_locked: bool = False
    tag: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ClusterEdge:
    """Relationship edge connecting two top holders."""

    source: str
    target: str
    kind: str  # "direct_transfer" | "common_funder"
    tx_count: int = 1
    total_tokens: float = 0.0
    total_usd: float = 0.0
    via_address: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class HolderCluster:
    """Connected component of linked top-holder wallets."""

    cluster_id: int
    members: list[HolderNode]
    combined_supply_pct: float
    combined_usd: float
    direct_edge_count: int
    common_funders: list[str] = field(default_factory=list)
    confidence: str = "high"  # "high" (direct links) | "medium" (common funder only)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "member_count": len(self.members),
            "members": [m.to_dict() for m in self.members],
            "combined_supply_pct": self.combined_supply_pct,
            "combined_usd": self.combined_usd,
            "direct_edge_count": self.direct_edge_count,
            "common_funders": list(self.common_funders),
            "confidence": self.confidence,
        }


@dataclass(slots=True)
class ClusterReport:
    """Complete holder concentration and linked-cluster diagnostic for one token."""

    symbol: str
    chain: str
    contract: str
    generated_at_iso: str
    price_usd: float
    total_supply: float
    fdv_usd: float
    top_holders_fetched: int
    active_holders_analyzed: int
    transfers_scanned: int
    cex_supply_pct: float
    dex_supply_pct: float
    dead_supply_pct: float
    active_top_supply_pct: float
    clustered_supply_pct: float
    largest_cluster_pct: float
    clusters: list[HolderCluster] = field(default_factory=list)
    unclustered_holders: list[HolderNode] = field(default_factory=list)
    edges: list[ClusterEdge] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "chain": self.chain,
            "contract": self.contract,
            "generated_at_iso": self.generated_at_iso,
            "price_usd": self.price_usd,
            "total_supply": self.total_supply,
            "fdv_usd": self.fdv_usd,
            "top_holders_fetched": self.top_holders_fetched,
            "active_holders_analyzed": self.active_holders_analyzed,
            "transfers_scanned": self.transfers_scanned,
            "cex_supply_pct": self.cex_supply_pct,
            "dex_supply_pct": self.dex_supply_pct,
            "dead_supply_pct": self.dead_supply_pct,
            "active_top_supply_pct": self.active_top_supply_pct,
            "clustered_supply_pct": self.clustered_supply_pct,
            "largest_cluster_pct": self.largest_cluster_pct,
            "clusters": [c.to_dict() for c in self.clusters],
            "unclustered_holders": [u.to_dict() for u in self.unclustered_holders],
            "edges": [e.to_dict() for e in self.edges],
        }


class _UnionFind:
    def __init__(self, items: Sequence[str]) -> None:
        self.parent = {x: x for x in items}

    def find(self, x: str) -> str:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def build_holder_clusters(
    *,
    symbol: str,
    chain: str,
    contract: str,
    price_usd: float,
    total_supply: float,
    all_holders: Sequence[HolderNode],
    transfers: Sequence[OnChainTransfer],
    cex_set: set[str] | None = None,
    dex_set: set[str] | None = None,
    max_common_funder_fanout: int = 12,
) -> ClusterReport:
    """Deterministically cluster active top holders from transfer graph & common funders."""
    cex_all = {a.lower() for a in (cex_set or set())} | set(DEFAULT_EXCHANGE_ADDRESSES.keys())
    dex_all = {a.lower() for a in (dex_set or set())} | set(DEFAULT_DEX_POOL_ADDRESSES)

    active_nodes: list[HolderNode] = []
    cex_pct = 0.0
    dex_pct = 0.0
    dead_pct = 0.0
    for h in all_holders:
        if h.role == "cex":
            cex_pct += h.supply_pct
            cex_all.add(h.address.lower())
        elif h.role == "dex_lp":
            dex_pct += h.supply_pct
            dex_all.add(h.address.lower())
        elif h.role == "dead":
            dead_pct += h.supply_pct
        else:
            active_nodes.append(h)

    by_addr: dict[str, HolderNode] = {h.address.lower(): h for h in active_nodes}
    uf = _UnionFind(list(by_addr.keys()))

    # 1) Direct peer-to-peer transfers between active top holders
    direct_agg: dict[tuple[str, str], list[float]] = {}  # (a, b) -> [tx_count, tokens]
    # 2) Non-CEX, non-DEX external distributors funding multiple active top holders
    funder_to_holders: dict[str, set[str]] = defaultdict(set)
    funder_tokens: dict[tuple[str, str], float] = defaultdict(float)

    for tx in transfers:
        if tx.amount_tokens <= 0:
            continue
        frm = tx.from_addr.lower()
        to = tx.to_addr.lower()
        if frm == to or frm in _DEAD_ADDRESSES or to in _DEAD_ADDRESSES:
            continue
        if _is_exchange(frm, tx.from_label, cex_all) or _is_exchange(to, tx.to_label, cex_all):
            continue
        if _is_dex_pool(frm, tx.from_label, dex_all) or _is_dex_pool(to, tx.to_label, dex_all):
            continue

        if frm in by_addr and to in by_addr:
            key = (frm, to) if frm < to else (to, frm)
            entry = direct_agg.setdefault(key, [0.0, 0.0])
            entry[0] += 1.0
            entry[1] += tx.amount_tokens
            uf.union(frm, to)
        elif to in by_addr and frm not in by_addr:
            funder_to_holders[frm].add(to)
            funder_tokens[(frm, to)] += tx.amount_tokens

    edges: list[ClusterEdge] = []
    direct_edge_pairs: set[tuple[str, str]] = set()
    for (a, b), (cnt, toks) in direct_agg.items():
        direct_edge_pairs.add((a, b))
        edges.append(
            ClusterEdge(
                source=a,
                target=b,
                kind="direct_transfer",
                tx_count=int(cnt),
                total_tokens=round(toks, 2),
                total_usd=round(toks * price_usd, 2),
            )
        )

    # Link holders sharing a private distributor (cap fanout to avoid mass airdrop/claim contracts)
    cluster_funders: dict[tuple[str, str], list[str]] = defaultdict(list)
    for funder, recipients in funder_to_holders.items():
        if 2 <= len(recipients) <= max_common_funder_fanout:
            ordered = sorted(recipients)
            hub = ordered[0]
            for other in ordered[1:]:
                uf.union(hub, other)
                pair = (hub, other) if hub < other else (other, hub)
                cluster_funders[pair].append(funder)
                if pair not in direct_edge_pairs:
                    toks = funder_tokens[(funder, hub)] + funder_tokens[(funder, other)]
                    edges.append(
                        ClusterEdge(
                            source=hub,
                            target=other,
                            kind="common_funder",
                            tx_count=2,
                            total_tokens=round(toks, 2),
                            total_usd=round(toks * price_usd, 2),
                            via_address=funder,
                        )
                    )

    # Group connected components
    comp_members: dict[str, list[HolderNode]] = defaultdict(list)
    for addr, node in by_addr.items():
        comp_members[uf.find(addr)].append(node)

    clusters: list[HolderCluster] = []
    unclustered: list[HolderNode] = []
    for root, members in comp_members.items():
        members.sort(key=lambda m: m.supply_pct, reverse=True)
        if len(members) < 2:
            unclustered.extend(members)
            continue
        m_set = {m.address.lower() for m in members}
        c_direct = sum(1 for e in edges if e.kind == "direct_transfer" and e.source in m_set and e.target in m_set)
        c_funders = sorted(
            {
                e.via_address
                for e in edges
                if e.kind == "common_funder" and e.via_address and e.source in m_set and e.target in m_set
            }
        )
        comb_pct = round(sum(m.supply_pct for m in members), 2)
        comb_usd = round(sum(m.est_usd for m in members), 2)
        clusters.append(
            HolderCluster(
                cluster_id=0,
                members=members,
                combined_supply_pct=comb_pct,
                combined_usd=comb_usd,
                direct_edge_count=c_direct,
                common_funders=c_funders,
                confidence="high" if c_direct > 0 else "medium",
            )
        )

    clusters.sort(key=lambda c: c.combined_supply_pct, reverse=True)
    for idx, cl in enumerate(clusters, start=1):
        cl.cluster_id = idx
    unclustered.sort(key=lambda u: u.supply_pct, reverse=True)

    fdv_usd = round(total_supply * price_usd, 2) if (total_supply > 0 and price_usd > 0) else 0.0
    active_pct = round(sum(h.supply_pct for h in active_nodes), 2)
    clustered_pct = round(sum(c.combined_supply_pct for c in clusters), 2)
    largest_pct = clusters[0].combined_supply_pct if clusters else 0.0

    return ClusterReport(
        symbol=symbol,
        chain=chain,
        contract=contract,
        generated_at_iso=datetime.now(timezone.utc).isoformat(),
        price_usd=price_usd,
        total_supply=total_supply,
        fdv_usd=fdv_usd,
        top_holders_fetched=len(all_holders),
        active_holders_analyzed=len(active_nodes),
        transfers_scanned=len(transfers),
        cex_supply_pct=round(cex_pct, 2),
        dex_supply_pct=round(dex_pct, 2),
        dead_supply_pct=round(dead_pct, 2),
        active_top_supply_pct=active_pct,
        clustered_supply_pct=clustered_pct,
        largest_cluster_pct=largest_pct,
        clusters=clusters,
        unclustered_holders=unclustered,
        edges=edges,
    )


def fetch_top_holder_nodes(
    *,
    chain: str,
    contract: str,
    total_supply: float,
    price_usd: float,
    limit: int = 25,
    timeout_seconds: float = 12.0,
) -> tuple[list[HolderNode], set[str], set[str]]:
    """Fetch top holders with supply % from GoPlus (EVM) or TonAPI (TON)."""
    c = chain.strip().lower()
    fdv = total_supply * price_usd if (total_supply > 0 and price_usd > 0) else 0.0
    cex_addrs: set[str] = set()
    dex_addrs: set[str] = set()
    nodes: list[HolderNode] = []

    def _get(url: str) -> Any:
        req = urllib.request.Request(url, headers={"User-Agent": "altcoin-monitor-cluster/0.1"})
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            return json.loads(resp.read().decode("utf-8"))

    if c == "ton":
        data = _get(f"https://tonapi.io/v2/jettons/{contract}/holders?limit={max(limit, 25)}")
        for item in data.get("addresses", [])[:limit]:
            owner = item.get("owner") or {}
            addr = str(owner.get("address") or "")
            name = str(owner.get("name") or "")
            low_name = name.lower()
            if not addr:
                continue
            try:
                bal_raw = float(item.get("balance") or 0.0)
                bal_tokens = bal_raw / 1e9
            except (TypeError, ValueError):
                bal_tokens = 0.0
            pct = (bal_tokens / total_supply * 100.0) if total_supply > 0 else 0.0
            usd = bal_tokens * price_usd if price_usd > 0 else 0.0
            if any(k in low_name for k in _DEX_NAME_KEYWORDS):
                role = "dex_lp"
                dex_addrs.add(addr.lower())
            elif addr.lower() in DEFAULT_EXCHANGE_ADDRESSES or any(k in low_name for k in _CEX_NAME_KEYWORDS):
                role = "cex"
                cex_addrs.add(addr.lower())
            else:
                role = "holder"
            nodes.append(
                HolderNode(
                    address=addr,
                    supply_pct=round(pct, 3),
                    est_usd=round(usd, 2),
                    role=role,
                    tag=name or DEFAULT_EXCHANGE_ADDRESSES.get(addr.lower(), ""),
                )
            )
        return nodes, cex_addrs, dex_addrs

    chain_id = _GOPLUS_CHAIN_IDS.get(c)
    if not chain_id:
        return [], cex_addrs, dex_addrs

    data = _get(f"https://api.gopluslabs.io/api/v1/token_security/{chain_id}?contract_addresses={contract}")
    info = data.get("result", {}).get(contract.lower(), {})
    for dex_entry in info.get("dex", []) or []:
        pair_addr = str(dex_entry.get("pair") or "").lower()
        if pair_addr:
            dex_addrs.add(pair_addr)

    for h in (info.get("holders") or [])[:limit]:
        addr = str(h.get("address") or "").lower()
        tag = str(h.get("tag") or "")
        low_tag = tag.lower()
        if not addr:
            continue
        try:
            pct = float(h.get("percent") or 0.0) * 100.0
        except (TypeError, ValueError):
            pct = 0.0
        usd = (fdv * pct / 100.0) if fdv > 0 else 0.0
        is_contract = str(h.get("is_contract") or "0") == "1"
        is_locked = str(h.get("is_locked") or "0") == "1"
        if addr in _DEAD_ADDRESSES:
            role = "dead"
        elif addr in dex_addrs or any(k in low_tag for k in _DEX_NAME_KEYWORDS):
            role = "dex_lp"
            dex_addrs.add(addr)
        elif addr in DEFAULT_EXCHANGE_ADDRESSES or any(k in low_tag for k in _CEX_NAME_KEYWORDS):
            role = "cex"
            cex_addrs.add(addr)
        else:
            role = "holder"
        nodes.append(
            HolderNode(
                address=addr,
                supply_pct=round(pct, 3),
                est_usd=round(usd, 2),
                role=role,
                is_contract=is_contract,
                is_locked=is_locked,
                tag=tag or DEFAULT_EXCHANGE_ADDRESSES.get(addr, ""),
            )
        )
    return nodes, cex_addrs, dex_addrs


def analyze_coin_clusters(
    coin: CoinConfig,
    *,
    price_usd: float,
    alchemy_api_key: str = "",
    holder_limit: int = 25,
    transfer_holders_limit: int = 15,
    transfers_per_holder: int = 50,
) -> ClusterReport:
    """End-to-end live holder-cluster analysis for one CoinConfig."""
    oc_meta = coin.custom_metadata.get("onchain") or {}
    chain = str(oc_meta.get("chain") or "").strip().lower()
    contract = str(oc_meta.get("contract") or "").strip()
    total_supply = float(oc_meta.get("total_supply") or 0.0)
    if not chain or not contract:
        raise ValueError(f"{coin.symbol} has no on-chain metadata configured")

    nodes, cex_set, dex_set = fetch_top_holder_nodes(
        chain=chain,
        contract=contract,
        total_supply=total_supply,
        price_usd=price_usd,
        limit=holder_limit,
    )
    active_addrs = [n.address for n in nodes if n.role == "holder"][:transfer_holders_limit]
    client = LiveOnChainClient(alchemy_api_key=alchemy_api_key, timeout_seconds=15.0)
    transfers = (
        client.fetch_recent_transfers(
            chain,
            contract,
            active_addrs,
            limit_per_address=transfers_per_holder,
        )
        if active_addrs
        else []
    )
    return build_holder_clusters(
        symbol=coin.symbol,
        chain=chain,
        contract=contract,
        price_usd=price_usd,
        total_supply=total_supply,
        all_holders=nodes,
        transfers=transfers,
        cex_set=cex_set,
        dex_set=dex_set,
    )


def render_cluster_markdown(report: ClusterReport) -> str:
    """Render concise plain-Chinese/English summary of holder clusters."""
    lines = [
        f"## {report.symbol} ({report.chain.upper()}) 链上筹码与关联集群分析",
        f"- 现价: `${report.price_usd:.6g}` | FDV: `${report.fdv_usd / 1e6:.2f}M` | 扫描前 `{report.top_holders_fetched}` 大持仓（非交易所活跃大户 `{report.active_holders_analyzed}` 个，转账 `{report.transfers_scanned}` 笔）",
        f"- 筹码分布: 非交易所前排大户 **`{report.active_top_supply_pct:.2f}%`** | CEX已知热钱包 `{report.cex_supply_pct:.2f}%` | DEX池 `{report.dex_supply_pct:.2f}%` | 黑洞 `{report.dead_supply_pct:.2f}%`",
        f"- 关联集群汇总: 共发现 **`{len(report.clusters)}`** 个关联集群，合计占总供应量 **`{report.clustered_supply_pct:.2f}%`**（最大单一集群 **`{report.largest_cluster_pct:.2f}%`**）",
        "",
    ]
    for cl in report.clusters:
        conf_zh = "高置信(直接互转)" if cl.confidence == "high" else "中置信(同源分发)"
        lines.append(
            f"### 集群 #{cl.cluster_id} — `{len(cl.members)}` 个钱包合计 **`{cl.combined_supply_pct:.2f}%`** (~`${cl.combined_usd / 1e6:.2f}M`) [{conf_zh}]"
        )
        for m in cl.members:
            flags = []
            if m.is_contract:
                flags.append("合约")
            if m.is_locked:
                flags.append("锁仓")
            if m.tag:
                flags.append(m.tag)
            ftxt = f" ({', '.join(flags)})" if flags else ""
            lines.append(f"  - `{m.address}` — `{m.supply_pct:.2f}%` (~`${m.est_usd / 1e6:.2f}M`){ftxt}")
        if cl.common_funders:
            f_preview = ", ".join(f"`{a[:12]}..`" for a in cl.common_funders[:4])
            lines.append(f"  - 共同上游分发源: {f_preview}")
        lines.append("")

    if report.unclustered_holders:
        lines.append("### 暂未发现互转关联的独立大户（Top 8）")
        for u in report.unclustered_holders[:8]:
            ftxt = " [合约]" if u.is_contract else ""
            lines.append(f"- `{u.address}` — `{u.supply_pct:.2f}%` (~`${u.est_usd / 1e6:.2f}M`){ftxt}")
    return "\n".join(lines)


def render_cluster_html(report: ClusterReport) -> str:
    """Generate a standalone dark-mode Bubblemaps-style interactive HTML/SVG report."""
    palette = ["#38bdf8", "#f472b6", "#a78bfa", "#34d399", "#fbbf24", "#fb7185", "#2dd4bf"]
    width, height = 960, 560
    cx, cy = width / 2.0, height / 2.0

    # Place clusters in radial pockets and unclustered nodes along the outer ring
    positions: dict[str, tuple[float, float, float, str, HolderNode]] = {}
    groups: list[tuple[str, list[HolderNode]]] = [
        (palette[(cl.cluster_id - 1) % len(palette)], cl.members) for cl in report.clusters
    ]

    if groups:
        ring_r = 165.0 if len(groups) > 1 else 0.0
        for g_idx, (color, members) in enumerate(groups):
            g_ang = (2.0 * math.pi * g_idx / max(1, len(groups))) - math.pi / 2.0
            gx = cx + ring_r * math.cos(g_ang)
            gy = cy + ring_r * math.sin(g_ang)
            sub_r = 56.0 + min(40.0, len(members) * 6.0)
            for m_idx, node in enumerate(members):
                m_ang = 2.0 * math.pi * m_idx / max(1, len(members))
                x = gx + (sub_r * math.cos(m_ang) if len(members) > 1 else 0.0)
                y = gy + (sub_r * math.sin(m_ang) if len(members) > 1 else 0.0)
                rad = max(14.0, min(46.0, 10.0 + math.sqrt(max(node.supply_pct, 0.2)) * 9.5))
                positions[node.address.lower()] = (x, y, rad, color, node)

    outer_r = 240.0
    n_unc = len(report.unclustered_holders)
    for idx, node in enumerate(report.unclustered_holders):
        ang = (2.0 * math.pi * idx / max(1, n_unc)) - math.pi / 2.0
        x = cx + outer_r * math.cos(ang) * 1.35
        y = cy + outer_r * math.sin(ang) * 0.92
        rad = max(11.0, min(38.0, 9.0 + math.sqrt(max(node.supply_pct, 0.2)) * 8.5))
        positions[node.address.lower()] = (x, y, rad, "#64748b", node)

    svg_edges: list[str] = []
    for e in report.edges:
        p1 = positions.get(e.source.lower())
        p2 = positions.get(e.target.lower())
        if not p1 or not p2:
            continue
        stroke = "#f8fafc" if e.kind == "direct_transfer" else "#94a3b8"
        dash = "" if e.kind == "direct_transfer" else ' stroke-dasharray="5,5"'
        svg_edges.append(
            f'<line x1="{p1[0]:.1f}" y1="{p1[1]:.1f}" x2="{p2[0]:.1f}" y2="{p2[1]:.1f}" '
            f'stroke="{stroke}" stroke-opacity="0.55" stroke-width="2"{dash}>'
            f"<title>{html.escape(e.kind)}: {e.tx_count} tx(s), ~${e.total_usd:,.0f}</title></line>"
        )

    svg_nodes: list[str] = []
    for addr_low, (x, y, rad, color, node) in positions.items():
        short = f"{node.address[:6]}..{node.address[-4:]}"
        tip = (
            f"{node.address} | {node.supply_pct:.2f}% (~${node.est_usd:,.0f})"
            + (" | Contract" if node.is_contract else "")
            + (f" | {node.tag}" if node.tag else "")
        )
        svg_nodes.append(
            f'<g class="node">'
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{rad:.1f}" fill="{color}" fill-opacity="0.82" '
            f'stroke="#e2e8f0" stroke-width="1.5"><title>{html.escape(tip)}</title></circle>'
            f'<text x="{x:.1f}" y="{y + 4:.1f}" text-anchor="middle" fill="#0f172a" '
            f'font-size="11" font-weight="700">{node.supply_pct:.1f}%</text>'
            f'<text x="{x:.1f}" y="{y + rad + 13:.1f}" text-anchor="middle" fill="#cbd5e1" '
            f'font-size="10">{html.escape(short)}</text></g>'
        )

    cluster_cards: list[str] = []
    for cl in report.clusters:
        color = palette[(cl.cluster_id - 1) % len(palette)]
        m_rows = "".join(
            f"<li><code>{html.escape(m.address)}</code> — <b>{m.supply_pct:.2f}%</b> (~${m.est_usd/1e6:.2f}M)"
            + (" <span class='tag'>合约</span>" if m.is_contract else "")
            + "</li>"
            for m in cl.members
        )
        cluster_cards.append(
            f"<div class='card' style='border-left:4px solid {color}'>"
            f"<h3>集群 #{cl.cluster_id} · {len(cl.members)} 个关联钱包 · 合计 {cl.combined_supply_pct:.2f}% (~${cl.combined_usd/1e6:.2f}M)</h3>"
            f"<ul>{m_rows}</ul></div>"
        )
    if not cluster_cards:
        cluster_cards.append("<div class='card'>暂未在最近转账历史中发现前排活跃大户之间的直接互转或同源分发集群。</div>")

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"/>
<title>{html.escape(report.symbol)} On-Chain Holder Clusters</title>
<style>
body{{background:#0b1120;color:#e2e8f0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;margin:0;padding:24px}}
.wrap{{max-width:1040px;margin:0 auto}}
.hdr{{display:flex;justify-content:space-between;align-items:baseline;border-bottom:1px solid #1e293b;padding-bottom:12px;margin-bottom:16px}}
.stats{{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:18px}}
.stat{{background:#111827;border:1px solid #1e293b;border-radius:10px;padding:12px}}
.stat .k{{font-size:12px;color:#94a3b8}}.stat .v{{font-size:20px;font-weight:700;color:#f8fafc;margin-top:4px}}
svg{{width:100%;height:auto;background:#0f172a;border:1px solid #1e293b;border-radius:12px;margin-bottom:18px}}
.card{{background:#111827;border:1px solid #1e293b;border-radius:10px;padding:14px 16px;margin-bottom:12px}}
.card h3{{margin:0 0 8px 0;font-size:15px}}.card ul{{margin:0;padding-left:18px;font-size:13px;line-height:1.7}}
code{{color:#7dd3fc;font-size:12px}}.tag{{background:#334155;color:#e2e8f0;padding:1px 6px;border-radius:4px;font-size:11px}}
</style></head><body><div class="wrap">
<div class="hdr"><h1>🫧 {html.escape(report.symbol)} ({html.escape(report.chain.upper())}) 链上大户关联集群图</h1>
<div>FDV ${report.fdv_usd/1e6:.2f}M · 现价 ${report.price_usd:.6g}</div></div>
<div class="stats">
  <div class="stat"><div class="k">非交易所前排大户合计</div><div class="v">{report.active_top_supply_pct:.2f}%</div></div>
  <div class="stat"><div class="k">已识别关联集群合计</div><div class="v">{report.clustered_supply_pct:.2f}%</div></div>
  <div class="stat"><div class="k">最大单一集群</div><div class="v">{report.largest_cluster_pct:.2f}%</div></div>
  <div class="stat"><div class="k">已知 CEX / DEX 池</div><div class="v">{report.cex_supply_pct:.1f}% / {report.dex_supply_pct:.1f}%</div></div>
</div>
<svg viewBox="0 0 {width} {height}">{''.join(svg_edges)}{''.join(svg_nodes)}</svg>
{''.join(cluster_cards)}
</div></body></html>"""
