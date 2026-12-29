"""Pure-Python on-chain large-holder & exchange-flow monitoring extension (0 LLM cost).

Architecture principles (zero-miss + zero false-positive internal-shuffle noise):
- Maintains a rolling 24-hour transfer ledger per coin (populated silently on
  startup warmup and retained across throttled intervals so downstream risk
  scoring never has blind minutes between 5m on-chain polls).
- Strictly separates flows into 4 mutually exclusive buckets (never collapsed
  into a misleading single net figure):
    1. ``realized``          — Outgoing to CEX hot/custody wallets OR DEX LP pools
                               (true sell / cash-out pressure).
    2. ``redistributed``     — Outgoing to external non-watched wallets (address
                               rotation / fan-out prep, NOT yet sold on CEX/DEX).
    3. ``external_inflow``   — Incoming to watched holders from outside the
                               watched set (incl. CEX withdrawals — true inflow).
    4. ``internal_shuffle``  — Transfers where BOTH sender & recipient belong to
                               the watched set (left-hand-to-right-hand moves,
                               strictly isolated so they never trigger false alerts).
- Evaluates BOTH rolling 1h AND rolling 24h cumulative totals so slow "ant-moving"
  splits (e.g., 10 x $20k over several hours) cannot slip beneath single-tx floors.
- Computes weighted average distribution price vs. current spot price.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
import zlib
from abc import ABC, abstractmethod
from collections import defaultdict
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config.settings import Layer1Thresholds, OnChainConfig
from config.watchlist import CoinConfig
from layer1.adaptive import compute_adaptive_thresholds
from layer1.extensions import AnomalyRule, SignalProvider
from utils.models import AnomalyHit, MarketSnapshot

logger = logging.getLogger(__name__)

_ALCHEMY_NETWORK_HOSTS: dict[str, str] = {
    "eth": "eth-mainnet.g.alchemy.com",
    "ethereum": "eth-mainnet.g.alchemy.com",
    "bsc": "bnb-mainnet.g.alchemy.com",
    "bnb": "bnb-mainnet.g.alchemy.com",
    "base": "base-mainnet.g.alchemy.com",
    "arb": "arb-mainnet.g.alchemy.com",
    "arbitrum": "arb-mainnet.g.alchemy.com",
}

_GOPLUS_CHAIN_IDS: dict[str, str] = {
    "eth": "1",
    "ethereum": "1",
    "bsc": "56",
    "bnb": "56",
    "base": "8453",
    "arb": "42161",
    "arbitrum": "42161",
}

# Common public CEX hot/custody addresses (lowercase) across Binance, Gate, Bitget,
# MEXC, Bybit, OKX, KuCoin, and HTX for EVM (BSC/ETH/ARB/Base) flow tagging.
DEFAULT_EXCHANGE_ADDRESSES: dict[str, str] = {
    # Binance & Custody
    "0xc882b111a75c0c657fc507c04fbfcd2cc984f071": "CEX_Hot_1",
    "0x73d8bd54f7cf5fab43fe4ef40a62d390644946db": "CEX_Custody_2",
    "0x8894e0a0c962cb723c1976a4421c95949be2d4e3": "Binance_Hot_6",
    "0xe2fc31f816a9b94326492132018c3aecc4a93ae1": "Binance_Hot_7",
    "0xf977814e90da44bfa03b6295a0616a897441acec": "Binance_Hot_8",
    "0x28c6c06298d514db089934071355e5743bf21d60": "Binance_Hot_14",
    "0x21a31ee1afc51d94c2efccaa2092ad1028285549": "Binance_Hot_15",
    "0xdfd5293d8e347dfe59e90efd55b2956a1343963d": "Binance_Hot_16",
    "0x5a52e96bacdabb82fd05763e25335261b270efcb": "Binance_Hot_20",
    "0x3c783c21a0383057d128bae431894a5c19f9cf06": "Binance_Hot_21",
    "0xa180fe01b906a1be37be6c534a3300785b20d947": "Binance_Hot_22",
    # Gate.io
    "0x0d0707963952f2fba59dd06f2b425ace40b492fe": "Gate_Hot_1",
    "0x1c4b70a3968436b9a0a9cf5205c787eb81bb558c": "Gate_Hot_2",
    "0xd793281182a0e3e023116004778f45c29fc14f19": "Gate_Hot_3",
    # Bitget
    "0x97b9d2102a9a65a26e1ee82d59e42d1b73b68689": "Bitget_Hot_1",
    "0x5bdf85216ec1e38d6458c870992a69e38e03f7ef": "Bitget_Hot_2",
    "0x1ab4973a48dc892cd9971ece8e01dcc7688f8f23": "Bitget_Hot_3",
    "0x0639556f03714a74a5feeaf5736a4a64ff70d206": "Bitget_Hot_4",
    # MEXC
    "0x75e89d5979e4f6fba9f97c104c2f0afb3f1dcb88": "MEXC_Hot_1",
    "0x3cc936b795a188f0e246cbb2d74c5bd190aecf18": "MEXC_Hot_2",
    "0x4982085c9e2f89f2ecb8131eca71afad896e89cb": "MEXC_Hot_3",
    # Bybit
    "0xf89d7b9c864f589bbf53a82105107622b35eaa40": "Bybit_Hot_1",
    "0x1db92e2eebc8e0c075a02bea49a2935bcd2dfcf4": "Bybit_Hot_2",
    "0xa7efae728d2936e78bda97dc267687568dd593f3": "Bybit_Hot_3",
    # OKX
    "0x6cc5f688a315f3dc28a7781717a9a798a59fda7b": "OKX_Hot_1",
    "0x236f9f97e0e62388479bf9e5ba4889e46b0273c3": "OKX_Hot_2",
    "0x98ec059dc3adfbdd63429454aeb0c990fba4a128": "OKX_Hot_3",
    "0xa7eec00a08415a0c3f34848c196e52b17f4830b6": "OKX_Hot_4",
    # KuCoin
    "0xd6216fc19db775df9774a6e33526131da7d19a2c": "KuCoin_Hot_1",
    "0xf16e9b0d03470827a95cdfd0cb8a8a3b46969b91": "KuCoin_Hot_2",
    "0xeb2629a2734e272bcc07bda959863f316f4bd4cf": "KuCoin_Hot_3",
    "0x1692e170361cefd1eb7240ec13d048fd9af6d667": "KuCoin_Hot_4",
    # HTX
    "0xab5c66752a9e8167967685f1450532fb96d5d24f": "HTX_Hot_1",
    "0x6748f50f686bfbca6fe8ad62b22228b87f31ff2b": "HTX_Hot_2",
    # TON CEX hot & mega-custody wallets (verified via TonAPI across NOT/HMSTR/CATI)
    "0:aff83b4b03bdc45352cee2e228d24155071a9409c2d8bdeb1f6a7f7383dfa2a3": "TON_CEX_Custody_1",
    "0:f8b8635d0786b77f9da660e65fd31d670a675dd4302facba692f46b571eb5360": "TON_CEX_Custody_2",
    "0:d8e3e2ad5716b0654fd5bdaeca4ce865871f07a348c8d1a87279b613e58b8991": "TON_CEX_Custody_3",
    "0:fa23c4ec38d7220168911cd89849f64cce105346b6cae235b512673752a8d685": "TON_CEX_Hot_4",
    "0:42c723528c499ebc9dc0c3d97784137f760398bec02ca53e25ce23f75ee0521a": "TON_CEX_Cold_5",
    "0:6ce8da34fc8f0ac49da75bd8486a04248d149a1822129d2ea7b220b02069bdcd": "TON_CEX_Hot_6",
    "0:66a1e72196d64d6faf48fa4b2ea861f67b0484d2d14a59caf701d8c286ce44e5": "OKX_TON_11",
    "0:d887d0e2d1c4fc4126e71c970d33ab1896940000eae703bb1ab6cecc830777e3": "MEXC_TON_3",
    "0:c9959a997e1d4e4383d8db37b86d2101ce78dcf1f1b3904d9888fe572ef0efd4": "Bitget_TON_12",
}

DEFAULT_DEX_POOL_ADDRESSES: set[str] = {
    "0x10ed43c718714eb63d5aa57b78b54704e256024e",  # PancakeSwap v2 router
    "0x13f4ea83d0bd40e75c8222255bc855a974568dd4",  # PancakeSwap v3 router
    "0x1b81d678ffb9c0263b24a97847620c99d213eb14",  # PancakeSwap v3 swap router
    "0x1111111254eeb25477b68fb85ed929f73a960582",  # 1inch v5 router
    "0x111111125421ca6dc452d289314280a0f8842a65",  # 1inch v6 router
    "0xb300000b72deaeb607a12d5f54773d1c19c7028d",  # BSC DEX aggregator
    "0x6131b5fae19ea4f9d964eac0408e4408b66337b5",  # KyberSwap router
    "0xb971ef87ede563556b2ed4b1c0b0019111dd85d2",  # Uniswap v3 BSC router
}

_DEAD_ADDRESSES: set[str] = {
    "0x0000000000000000000000000000000000000000",
    "0x000000000000000000000000000000000000dead",
    "0x0000000000000000000000000000000000000001",
}

_CEX_NAME_KEYWORDS = (
    "binance", "okx", "bybit", "gate", "bitget", "kucoin", "mexc", "htx",
    "coinbase", "upbit", "bithumb", "crypto.com", "kraken", "bingx", "bitmart",
)
_DEX_NAME_KEYWORDS = (
    "pancake", "uniswap", "sushiswap", "biswap", "thena", "pool", "pair",
    "lp ", " lp", "router", "ston.fi", "dedust", "amm", "swap", "liquidity",
)


@dataclass(slots=True)
class OnChainTransfer:
    """Normalized ERC-20 or TON Jetton transfer."""

    tx_id: str
    timestamp_sec: float
    from_addr: str
    to_addr: str
    amount_tokens: float
    from_label: str = ""
    to_label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class _LedgerRecord:
    """Timestamped transfer stored in the rolling 24h ledger with observation price."""

    tx: OnChainTransfer
    seen_price: float
    is_warmup: bool = False


@dataclass(slots=True)
class _Hop2WatchEntry:
    """Dynamically tracked 2-hop recipient wallet funded by a top holder."""

    address: str
    parent_addr: str
    funded_usd: float
    expires_at: float


@dataclass(slots=True)
class HolderDiscoveryResult:
    """Auto-discovered watched holders alongside identified CEX and DEX pool addresses."""

    watched_holders: list[str]
    cex_addresses: set[str]
    dex_pool_addresses: set[str]


class OnChainClient(ABC):
    """Abstract client for fetching top holders and recent token transfers."""

    @abstractmethod
    def discover_top_holders(self, chain: str, contract: str, *, limit: int = 8) -> list[str]:
        """Return top holder addresses for a token contract."""

    def discover_address_labels(
        self,
        chain: str,
        contract: str,
        *,
        limit: int = 10,
    ) -> HolderDiscoveryResult:
        """Return watched holders plus auto-tagged CEX and DEX pool addresses."""
        holders = self.discover_top_holders(chain, contract, limit=limit)
        return HolderDiscoveryResult(
            watched_holders=holders,
            cex_addresses=set(),
            dex_pool_addresses=set(),
        )

    @abstractmethod
    def fetch_recent_transfers(
        self,
        chain: str,
        contract: str,
        watched_addresses: Sequence[str],
        *,
        limit_per_address: int = 30,
    ) -> list[OnChainTransfer]:
        """Return recent transfers involving ``watched_addresses``."""


class LiveOnChainClient(OnChainClient):
    """Pure-Python stdlib client supporting EVM (Alchemy + GoPlus) and TON (tonapi.io)."""

    def __init__(self, *, alchemy_api_key: str = "", timeout_seconds: float = 12.0) -> None:
        self.alchemy_api_key = alchemy_api_key.strip()
        self.timeout_seconds = timeout_seconds
        self._cursor_lock = threading.Lock()
        # (chain_lower, contract_lower, scope_key) -> highest observed block number
        self._block_cursors: dict[tuple[str, str, str], int] = {}

    @staticmethod
    def _parse_block_num(raw: Any) -> int | None:
        if raw is None or raw == "":
            return None
        if isinstance(raw, int):
            return raw if raw >= 0 else None
        s = str(raw).strip()
        if not s:
            return None
        try:
            return int(s, 16) if s.lower().startswith("0x") else int(s)
        except ValueError:
            return None

    def _from_block_for_scope(self, chain: str, contract_lower: str, scope: str, overlap: int = 20) -> str:
        with self._cursor_lock:
            last_blk = self._block_cursors.get((chain, contract_lower, scope))
        if last_blk is None or last_blk <= 0:
            return "0x0"
        return hex(max(0, last_blk - overlap))

    def _advance_cursor(self, chain: str, contract_lower: str, scope: str, block_num: int | None) -> None:
        if block_num is None or block_num <= 0:
            return
        key = (chain, contract_lower, scope)
        with self._cursor_lock:
            prev = self._block_cursors.get(key)
            if prev is None or block_num > prev:
                self._block_cursors[key] = block_num

    def _get_json(self, url: str) -> Any:
        req = urllib.request.Request(url, headers={"User-Agent": "altcoin-monitor-onchain/0.2"})
        with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _post_json(self, url: str, payload: dict[str, Any]) -> Any:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "altcoin-monitor-onchain/0.2"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def discover_top_holders(self, chain: str, contract: str, *, limit: int = 10) -> list[str]:
        return self.discover_address_labels(chain, contract, limit=limit).watched_holders

    def discover_address_labels(
        self,
        chain: str,
        contract: str,
        *,
        limit: int = 10,
    ) -> HolderDiscoveryResult:
        c = chain.strip().lower()
        cex_addrs: set[str] = set()
        dex_addrs: set[str] = set()
        watched: list[str] = []

        if c == "ton":
            try:
                data = self._get_json(
                    f"https://tonapi.io/v2/jettons/{contract}/holders?limit={max(limit + 12, 24)}"
                )
                for item in data.get("addresses", []):
                    owner = item.get("owner") or {}
                    addr = str(owner.get("address") or "")
                    low_addr = addr.lower()
                    name = str(owner.get("name") or "").lower()
                    if not addr:
                        continue
                    if any(k in name for k in _DEX_NAME_KEYWORDS):
                        dex_addrs.add(low_addr)
                        continue
                    if low_addr in DEFAULT_EXCHANGE_ADDRESSES or any(k in name for k in _CEX_NAME_KEYWORDS):
                        cex_addrs.add(low_addr)
                        continue
                    if len(watched) < limit:
                        watched.append(addr)
            except Exception as exc:
                logger.debug("TON holder discovery failed for %s: %s", contract, exc)
            return HolderDiscoveryResult(watched, cex_addrs, dex_addrs)

        chain_id = _GOPLUS_CHAIN_IDS.get(c)
        if not chain_id:
            return HolderDiscoveryResult([], cex_addrs, dex_addrs)

        try:
            url = f"https://api.gopluslabs.io/api/v1/token_security/{chain_id}?contract_addresses={contract}"
            data = self._get_json(url)
            info = data.get("result", {}).get(contract.lower(), {})

            # 1) Auto-register DEX liquidity pool addresses reported by GoPlus
            for dex_entry in info.get("dex", []) or []:
                pair_addr = str(dex_entry.get("pair") or "").lower()
                if pair_addr:
                    dex_addrs.add(pair_addr)

            # 2) Classify top holders into CEX / DEX pool / watched whales
            for h in info.get("holders", []) or []:
                addr = str(h.get("address") or "").lower()
                tag = str(h.get("tag") or "").lower()
                if not addr or addr in _DEAD_ADDRESSES:
                    continue
                if addr in dex_addrs or any(k in tag for k in _DEX_NAME_KEYWORDS):
                    dex_addrs.add(addr)
                    continue
                if addr in DEFAULT_EXCHANGE_ADDRESSES or any(k in tag for k in _CEX_NAME_KEYWORDS):
                    cex_addrs.add(addr)
                    continue
                if len(watched) < limit:
                    watched.append(addr)
        except Exception as exc:
            logger.debug("GoPlus holder discovery failed for %s (%s): %s", contract, c, exc)

        return HolderDiscoveryResult(watched, cex_addrs, dex_addrs)

    def _fetch_evm_transfers(
        self,
        chain: str,
        contract: str,
        watched_addresses: Sequence[str],
        limit_per_address: int,
    ) -> list[OnChainTransfer]:
        if not self.alchemy_api_key:
            return []
        host = _ALCHEMY_NETWORK_HOSTS.get(chain.strip().lower())
        if not host:
            return []
        endpoint = f"https://{host}/v2/{self.alchemy_api_key}"

        c_lower = chain.strip().lower()
        contract_lower = contract.strip().lower()
        dedup: dict[str, OnChainTransfer] = {}

        def _ingest_transfers(res: dict[str, Any]) -> int | None:
            max_blk: int | None = None
            for tx in res.get("result", {}).get("transfers", []):
                blk = self._parse_block_num(tx.get("blockNum"))
                if blk is not None and (max_blk is None or blk > max_blk):
                    max_blk = blk
                val = tx.get("value")
                ts_iso = tx.get("metadata", {}).get("blockTimestamp")
                if val is None or not ts_iso:
                    continue
                try:
                    ts_sec = datetime.fromisoformat(ts_iso.replace("Z", "+00:00")).timestamp()
                    amt = float(val)
                except (TypeError, ValueError):
                    continue
                frm = str(tx.get("from") or "").lower()
                to = str(tx.get("to") or "").lower()
                tx_hash = str(tx.get("uniqueId") or tx.get("hash") or f"{frm}:{to}:{ts_sec}")
                dedup[tx_hash] = OnChainTransfer(
                    tx_id=tx_hash,
                    timestamp_sec=ts_sec,
                    from_addr=frm,
                    to_addr=to,
                    amount_tokens=amt,
                )
            return max_blk

        # 1) Contract-wide sweep + 2) Targeted per-holder history fetched concurrently (6 workers)
        # Uses per-scope incremental block cursor (with 20-block safety overlap) after first warmup.
        max_cnt_hex = hex(max(1, min(60, limit_per_address)))
        queries: list[tuple[str, dict[str, Any]]] = [
            (
                "*contract*",
                {
                    "fromBlock": self._from_block_for_scope(c_lower, contract_lower, "*contract*"),
                    "toBlock": "latest",
                    "contractAddresses": [contract],
                    "category": ["erc20"],
                    "withMetadata": True,
                    "maxCount": "0x64",
                    "order": "desc",
                },
            )
        ]
        for addr in watched_addresses:
            scope_base = addr.lower()
            for direction_key in ("fromAddress", "toAddress"):
                scope = f"{scope_base}:{direction_key}"
                queries.append(
                    (
                        scope,
                        {
                            "fromBlock": self._from_block_for_scope(c_lower, contract_lower, scope),
                            "toBlock": "latest",
                            "contractAddresses": [contract],
                            direction_key: addr,
                            "category": ["erc20"],
                            "withMetadata": True,
                            "maxCount": max_cnt_hex,
                            "order": "desc",
                        },
                    )
                )

        def _run_rpc(item: tuple[str, dict[str, Any]]) -> tuple[str, dict[str, Any] | None]:
            scope, param_obj = item
            try:
                res = self._post_json(
                    endpoint,
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "alchemy_getAssetTransfers",
                        "params": [param_obj],
                    },
                )
                return scope, (None if "error" in res else res)
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                logger.debug("Alchemy transfer query failed (%s): %s", chain, exc)
                return scope, None

        overall_max_blk: int | None = None
        seen_scopes: list[str] = []
        with ThreadPoolExecutor(max_workers=min(6, len(queries))) as pool:
            for scope, res in pool.map(_run_rpc, queries):
                if res is not None:
                    seen_scopes.append(scope)
                    scope_blk = _ingest_transfers(res)
                    if scope_blk is not None:
                        self._advance_cursor(c_lower, contract_lower, scope, scope_blk)
                        if overall_max_blk is None or scope_blk > overall_max_blk:
                            overall_max_blk = scope_blk
        # Advance quiet scopes to overall_max_blk so idle watched wallets stop re-scanning from 0x0
        if overall_max_blk is not None:
            for scope in seen_scopes:
                self._advance_cursor(c_lower, contract_lower, scope, overall_max_blk)
        return list(dedup.values())

    def _fetch_ton_transfers(
        self,
        contract: str,
        watched_addresses: Sequence[str],
        limit_per_address: int,
    ) -> list[OnChainTransfer]:
        dedup: dict[str, OnChainTransfer] = {}
        lim = max(1, min(35, limit_per_address))

        def _fetch_one_ton(addr: str) -> dict[str, Any] | None:
            url = f"https://tonapi.io/v2/accounts/{addr}/jettons/{contract}/history?limit={lim}"
            try:
                return self._get_json(url)
            except Exception as exc:
                logger.debug("TON transfer query failed (%s): %s", addr[:14], exc)
                return None

        if not watched_addresses:
            return []
        with ThreadPoolExecutor(max_workers=min(4, len(watched_addresses))) as pool:
            results = list(pool.map(_fetch_one_ton, watched_addresses))

        for data in results:
            if not isinstance(data, dict):
                continue

            for ev in data.get("events", []):
                eid = str(ev.get("event_id") or "")
                ts_sec = float(ev.get("timestamp") or 0)
                for idx, act in enumerate(ev.get("actions", [])):
                    if act.get("type") != "JettonTransfer":
                        continue
                    jt = act.get("JettonTransfer", {})
                    decimals = int(jt.get("jetton", {}).get("decimals", 9))
                    try:
                        amt = int(jt.get("amount", "0")) / (10**decimals)
                    except (TypeError, ValueError):
                        continue
                    sender = jt.get("sender") or {}
                    recipient = jt.get("recipient") or {}
                    frm = str(sender.get("address") or "")
                    to = str(recipient.get("address") or "")
                    tx_id = f"{eid}:{idx}:{frm[:12]}:{to[:12]}"
                    dedup[tx_id] = OnChainTransfer(
                        tx_id=tx_id,
                        timestamp_sec=ts_sec,
                        from_addr=frm,
                        to_addr=to,
                        amount_tokens=amt,
                        from_label=str(sender.get("name") or ""),
                        to_label=str(recipient.get("name") or ""),
                    )
        return list(dedup.values())

    def fetch_recent_transfers(
        self,
        chain: str,
        contract: str,
        watched_addresses: Sequence[str],
        *,
        limit_per_address: int = 30,
    ) -> list[OnChainTransfer]:
        c = chain.strip().lower()
        if c == "ton":
            return self._fetch_ton_transfers(contract, watched_addresses, limit_per_address)
        return self._fetch_evm_transfers(c, contract, watched_addresses, limit_per_address)


def _is_exchange(addr: str, label: str, extra_cex: set[str]) -> bool:
    low_addr = addr.lower()
    if low_addr in DEFAULT_EXCHANGE_ADDRESSES or low_addr in extra_cex:
        return True
    low_lbl = label.lower()
    return any(kw in low_lbl for kw in _CEX_NAME_KEYWORDS)


def _is_dex_pool(addr: str, label: str, extra_dex: set[str]) -> bool:
    low_addr = addr.lower()
    if low_addr in DEFAULT_DEX_POOL_ADDRESSES or low_addr in extra_dex:
        return True
    low_lbl = label.lower()
    return any(kw in low_lbl for kw in _DEX_NAME_KEYWORDS)


def _summarize_window(
    records: Sequence[_LedgerRecord],
    *,
    cutoff_sec: float,
    price_now: float,
    total_supply: float,
    watched_core: set[str],
    cex_set: set[str],
    dex_set: set[str],
    large_pct_floor: float,
    large_usd_floor: float,
    exclude_warmup: bool = False,
    hop2_set: set[str] | None = None,
) -> dict[str, Any]:
    """Classify transfers in ``[cutoff_sec, now]`` into 4 non-overlapping buckets."""
    hop2_active = hop2_set or set()
    realized_tokens = 0.0
    realized_txs = 0
    realized_senders: set[str] = set()
    hop2_realized_tokens = 0.0

    cex_inflow_tokens = 0.0
    dex_sell_tokens = 0.0

    redist_tokens = 0.0
    redist_txs = 0
    redist_recips: set[str] = set()

    ext_in_tokens = 0.0
    ext_in_txs = 0
    cex_outflow_tokens = 0.0

    internal_tokens = 0.0
    internal_txs = 0

    fanout_recipients: dict[str, set[str]] = defaultdict(set)
    fanout_tokens: dict[str, float] = defaultdict(float)

    dist_px_num = 0.0
    dist_px_den = 0.0

    large_transfers: list[dict[str, Any]] = []

    for rec in records:
        if exclude_warmup and rec.is_warmup:
            continue
        tx = rec.tx
        if tx.timestamp_sec < cutoff_sec or tx.amount_tokens <= 0:
            continue

        frm = tx.from_addr.lower()
        to = tx.to_addr.lower()
        if frm == to or frm in _DEAD_ADDRESSES or to in _DEAD_ADDRESSES:
            continue

        from_cex = _is_exchange(frm, tx.from_label, cex_set)
        to_cex = _is_exchange(to, tx.to_label, cex_set)
        from_dex = _is_dex_pool(frm, tx.from_label, dex_set)
        to_dex = _is_dex_pool(to, tx.to_label, dex_set)
        from_core = frm in watched_core
        to_core = to in watched_core
        from_hop2 = frm in hop2_active

        eff_price = rec.seen_price if rec.seen_price > 0 else price_now
        usd = tx.amount_tokens * price_now
        pct = (tx.amount_tokens / total_supply * 100.0) if total_supply > 0 else 0.0
        # For watched top holders (from_core / to_core) and dynamically enrolled 2-hop child
        # wallets (from_hop2), track ALL outgoing realized cash-outs including small cumulative
        # ant-moving drips. For unwatched addresses from the contract-wide sweep, NEVER accumulate
        # routine retail DEX swaps (to_dex) or sub-floor retail transfers into top-holder metrics.
        is_single_whale_tx = (
            usd >= large_usd_floor if price_now > 0 else (pct >= large_pct_floor)
        )

        # Strictly mutually exclusive 4-bucket classification
        direction = "other"
        if (
            (from_core or from_hop2)
            and to_core
            and not to_cex
            and not to_dex
            and not from_cex
            and not from_dex
        ):
            # Bucket 4: Internal wallet-to-wallet shuffle (or child returning funds to core holder)
            internal_tokens += tx.amount_tokens
            internal_txs += 1
            direction = "internal_shuffle"
        elif (to_cex or to_dex) and not (from_cex or from_dex):
            # Bucket 1: Realized outflow to CEX or DEX LP pool
            # - Watched top holders & active 2-hop child wallets: count both CEX deposits and DEX LP sells
            # - Unwatched senders: ignore retail/aggregator DEX LP churn; count only whale-sized CEX deposits
            if from_core or from_hop2 or (to_cex and is_single_whale_tx):
                realized_tokens += tx.amount_tokens
                realized_txs += 1
                realized_senders.add(frm)
                if from_hop2 and not from_core:
                    hop2_realized_tokens += tx.amount_tokens
                if to_cex:
                    cex_inflow_tokens += tx.amount_tokens
                    direction = "hop2_to_cex" if (from_hop2 and not from_core) else "to_cex"
                else:
                    dex_sell_tokens += tx.amount_tokens
                    direction = "hop2_to_dex_pool" if (from_hop2 and not from_core) else "to_dex_pool"
                if eff_price > 0:
                    dist_px_num += tx.amount_tokens * eff_price
                    dist_px_den += tx.amount_tokens
        elif (from_cex and not to_cex) or (to_core and not from_core):
            # Bucket 3: External inflow to watched holders or whale-sized CEX withdrawal
            if to_core or (from_cex and not to_cex and is_single_whale_tx):
                ext_in_tokens += tx.amount_tokens
                ext_in_txs += 1
                if from_cex and not to_cex:
                    cex_outflow_tokens += tx.amount_tokens
                    direction = "from_cex"
                else:
                    direction = "external_inflow"
        elif not from_cex and not from_dex and not to_cex and not to_dex:
            # Bucket 2: Redistribution / address rotation to external non-watched wallet
            # Require either a watched top-holder sender OR a single whale-sized transfer
            if from_core or is_single_whale_tx:
                redist_tokens += tx.amount_tokens
                redist_txs += 1
                redist_recips.add(to)
                fanout_recipients[frm].add(to)
                fanout_tokens[frm] += tx.amount_tokens
                direction = "redistribute_new_wallet"
                if eff_price > 0:
                    dist_px_num += tx.amount_tokens * eff_price
                    dist_px_den += tx.amount_tokens

        if direction not in ("internal_shuffle", "other") and is_single_whale_tx:
            large_transfers.append(
                {
                    "tx_id": tx.tx_id,
                    "timestamp": datetime.fromtimestamp(tx.timestamp_sec, tz=timezone.utc).isoformat(),
                    "from": tx.from_label or tx.from_addr[:12],
                    "to": tx.to_label or tx.to_addr[:12],
                    "amount_tokens": round(tx.amount_tokens, 2),
                    "supply_pct": round(pct, 3),
                    "est_usd": round(usd, 2),
                    "direction": direction,
                }
            )

    max_split_sender = ""
    max_split_count = 0
    max_split_tokens = 0.0
    for sender, recips in fanout_recipients.items():
        if len(recips) > max_split_count:
            max_split_count = len(recips)
            max_split_sender = sender
            max_split_tokens = fanout_tokens[sender]

    dist_avg_price = (dist_px_num / dist_px_den) if dist_px_den > 0 else None
    price_note = ""
    if dist_avg_price and price_now > 0:
        diff_pct = (dist_avg_price / price_now - 1.0) * 100.0
        if diff_pct <= -3.0:
            price_note = f"折价出货({diff_pct:+.1f}%)"
        elif diff_pct <= -1.0:
            price_note = f"略有折价({diff_pct:+.1f}%)"
        elif diff_pct >= 1.5:
            price_note = f"逢高溢价出({diff_pct:+.1f}%)"
        else:
            price_note = "按市价在出，未打折砸"

    def _pct(tok: float) -> float:
        return round((tok / total_supply * 100.0) if total_supply > 0 else 0.0, 3)

    large_transfers.sort(key=lambda x: float(x.get("est_usd") or 0.0), reverse=True)
    return {
        "realized_tokens": round(realized_tokens, 2),
        "realized_pct": _pct(realized_tokens),
        "realized_usd": round(realized_tokens * price_now, 2),
        "hop2_realized_usd": round(hop2_realized_tokens * price_now, 2),
        "realized_tx_count": realized_txs,
        "realized_sender_count": len(realized_senders),
        "cex_inflow_tokens": round(cex_inflow_tokens, 2),
        "cex_inflow_pct": _pct(cex_inflow_tokens),
        "cex_inflow_usd": round(cex_inflow_tokens * price_now, 2),
        "dex_sell_usd": round(dex_sell_tokens * price_now, 2),
        "redistributed_tokens": round(redist_tokens, 2),
        "redistributed_pct": _pct(redist_tokens),
        "redistributed_usd": round(redist_tokens * price_now, 2),
        "redistributed_tx_count": redist_txs,
        "redistributed_recipient_count": len(redist_recips),
        "external_inflow_tokens": round(ext_in_tokens, 2),
        "external_inflow_pct": _pct(ext_in_tokens),
        "external_inflow_usd": round(ext_in_tokens * price_now, 2),
        "external_inflow_tx_count": ext_in_txs,
        "cex_outflow_tokens": round(cex_outflow_tokens, 2),
        "cex_outflow_pct": _pct(cex_outflow_tokens),
        "cex_outflow_usd": round(cex_outflow_tokens * price_now, 2),
        "internal_shuffle_tokens": round(internal_tokens, 2),
        "internal_shuffle_usd": round(internal_tokens * price_now, 2),
        "internal_shuffle_tx_count": internal_txs,
        "max_split_sender": max_split_sender[:12] if max_split_sender else "",
        "max_split_recipients": max_split_count,
        "max_split_tokens": round(max_split_tokens, 2),
        "max_split_pct": _pct(max_split_tokens),
        "max_split_usd": round(max_split_tokens * price_now, 2),
        "dist_avg_price": round(dist_avg_price, 8) if dist_avg_price else None,
        "dist_price_note": price_note,
        "large_transfers": large_transfers[:10],
    }


class OnChainSignalProvider(SignalProvider):
    """Throttled Layer 1 SignalProvider with rolling 1h + 24h bucketed ledger."""

    def __init__(
        self,
        config: OnChainConfig,
        *,
        client: OnChainClient | None = None,
        now_fn: Callable[[], float] = time.time,
        state_path: Path | None = None,
        unwatched_dust_usd_floor: float = 5_000.0,
        save_interval_seconds: float = 300.0,
    ) -> None:
        self.config = config
        self.client = client or LiveOnChainClient(
            alchemy_api_key=config.alchemy_api_key,
            timeout_seconds=config.timeout_seconds,
        )
        self._now_fn = now_fn
        self.state_path: Path | None = Path(state_path) if state_path is not None else None
        self._unwatched_dust_usd_floor: float = max(0.0, float(unwatched_dust_usd_floor))
        self._save_interval_seconds: float = max(0.0, float(save_interval_seconds))
        self._state_lock = threading.Lock()
        self._last_poll_at: dict[str, float] = {}
        self._discovery_cache: dict[str, tuple[float, HolderDiscoveryResult]] = {}
        self._ledger: dict[str, dict[str, _LedgerRecord]] = {}
        self._warmed_up: set[str] = set()
        self._last_summary: dict[str, dict[str, Any]] = {}
        self._ledger_dirty: bool = False
        self._last_save_at: float = 0.0
        # Dynamic 2-hop child wallet watch table: symbol -> {lower_addr: _Hop2WatchEntry}
        self._hop2_watched: dict[str, dict[str, _Hop2WatchEntry]] = {}
        self._hop2_ttl_seconds: float = 72 * 3600.0
        self._hop2_max_per_coin: int = 8
        self._load_ledger()

    def _load_ledger(self) -> None:
        """Restore persisted rolling 24h transfer records (all marked warmup to prevent stale re-alerts)."""
        if self.state_path is None or not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            symbols_raw = raw.get("symbols")
            if not isinstance(symbols_raw, dict):
                return
            cutoff_24h = self._now_fn() - 24 * 3600.0
            loaded_total = 0
            for sym, rows in symbols_raw.items():
                if not isinstance(rows, list):
                    continue
                bucket: dict[str, _LedgerRecord] = {}
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    try:
                        ts_sec = float(row["ts"])
                        if ts_sec < cutoff_24h:
                            continue
                        tx_id = str(row["tx_id"])
                        amt = float(row["amt"])
                        if not tx_id or amt <= 0:
                            continue
                        tx = OnChainTransfer(
                            tx_id=tx_id,
                            timestamp_sec=ts_sec,
                            from_addr=str(row.get("frm") or ""),
                            to_addr=str(row.get("to") or ""),
                            amount_tokens=amt,
                            from_label=str(row.get("fl") or ""),
                            to_label=str(row.get("tl") or ""),
                        )
                        seen_px = float(row.get("px") or 0.0)
                        bucket[tx_id] = _LedgerRecord(tx=tx, seen_price=seen_px, is_warmup=True)
                    except (KeyError, TypeError, ValueError):
                        continue
                if bucket:
                    self._ledger[str(sym)] = bucket
                    loaded_total += len(bucket)
            if loaded_total > 0:
                self._last_save_at = self._now_fn()
                logger.info(
                    "Loaded %d persisted 24h on-chain transfer(s) across %d symbol(s) from %s",
                    loaded_total,
                    len(self._ledger),
                    self.state_path,
                )
        except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
            logger.warning("Failed to load on-chain ledger from %s: %s", self.state_path, exc)

    def _is_eligible_for_ledger(
        self,
        tx: OnChainTransfer,
        *,
        watched_core: set[str],
        hop2_set: set[str],
        price_now: float,
        total_supply: float,
    ) -> bool:
        """Keep ALL transfers touching watched top-holders or 2-hop children (even tiny drips),
        while filtering out pure unwatched retail dust (< $5,000) from contract-wide sweeps."""
        if tx.amount_tokens <= 0:
            return False
        frm = tx.from_addr.lower()
        to = tx.to_addr.lower()
        if frm == to or frm in _DEAD_ADDRESSES or to in _DEAD_ADDRESSES:
            return False
        if frm in watched_core or to in watched_core or frm in hop2_set or to in hop2_set:
            return True
        if self._unwatched_dust_usd_floor <= 0.0:
            return True
        if price_now > 0:
            return (tx.amount_tokens * price_now) >= self._unwatched_dust_usd_floor
        if total_supply > 0:
            return (tx.amount_tokens / total_supply * 100.0) >= self.config.large_transfer_supply_pct
        return True

    def flush_ledger(self, *, now: float | None = None) -> None:
        """Persist any pending dirty ledger updates immediately (called on graceful shutdown)."""
        if self._ledger_dirty:
            self._save_ledger(now if now is not None else self._now_fn(), force=True)

    def _save_ledger(self, now: float, *, force: bool = False) -> None:
        """Atomically persist pruned 24h transfer ledger with throttling (OneDrive-safe replace)."""
        if self.state_path is None:
            return
        with self._state_lock:
            self._ledger_dirty = True
            if (
                not force
                and self._save_interval_seconds > 0
                and self._last_save_at > 0.0
                and (now - self._last_save_at) < self._save_interval_seconds
            ):
                return
            cutoff_24h = now - 24 * 3600.0
            symbols_payload: dict[str, list[dict[str, Any]]] = {}
            for sym, bucket in self._ledger.items():
                rows: list[dict[str, Any]] = []
                for rec in bucket.values():
                    if rec.tx.timestamp_sec < cutoff_24h or rec.tx.amount_tokens <= 0:
                        continue
                    rows.append(
                        {
                            "tx_id": rec.tx.tx_id,
                            "ts": round(rec.tx.timestamp_sec, 3),
                            "frm": rec.tx.from_addr,
                            "to": rec.tx.to_addr,
                            "amt": rec.tx.amount_tokens,
                            "fl": rec.tx.from_label,
                            "tl": rec.tx.to_label,
                            "px": rec.seen_price,
                        }
                    )
                if rows:
                    rows.sort(key=lambda r: float(r["ts"]))
                    symbols_payload[sym] = rows

            payload = {
                "version": 1,
                "updated_at": round(now, 3),
                "symbols": symbols_payload,
            }
            raw_text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            try:
                self.state_path.parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                logger.warning("Failed to create directory for on-chain ledger %s: %s", self.state_path, exc)
                return

            tmp = self.state_path.with_suffix(".tmp")
            for attempt in range(3):
                try:
                    tmp.write_text(raw_text, encoding="utf-8")
                    tmp.replace(self.state_path)
                    self._last_save_at = now
                    self._ledger_dirty = False
                    return
                except PermissionError:
                    if attempt < 2:
                        time.sleep(0.05 * (attempt + 1))
                    else:
                        try:
                            self.state_path.write_text(raw_text, encoding="utf-8")
                            self._last_save_at = now
                            self._ledger_dirty = False
                            return
                        except OSError as exc:
                            logger.warning("Failed to persist on-chain ledger %s: %s", self.state_path, exc)
                except OSError as exc:
                    logger.warning("Failed to persist on-chain ledger %s: %s", self.state_path, exc)
                    return

    @property
    def name(self) -> str:
        return "onchain_flow"

    def get_cached_summary(self, symbol: str) -> dict[str, Any] | None:
        """Return the latest 1h+24h summary for a symbol (used by Telegram /onchain)."""
        return self._last_summary.get(symbol)

    def _get_discovery(
        self,
        symbol: str,
        onchain_meta: dict[str, Any],
        now: float,
    ) -> tuple[list[str], set[str], set[str]]:
        explicit = [str(a) for a in onchain_meta.get("watched_addresses", []) if str(a).strip()]
        cached = self._discovery_cache.get(symbol)
        if cached is not None and (now - cached[0]) < 6 * 3600:
            disc = cached[1]
        else:
            chain = str(onchain_meta.get("chain", ""))
            contract = str(onchain_meta.get("contract", ""))
            disc = self.client.discover_address_labels(
                chain, contract, limit=max(self.config.top_holders_limit, 10)
            )
            self._discovery_cache[symbol] = (now, disc)

        merged: list[str] = []
        seen_lower: set[str] = set()
        for addr in explicit + disc.watched_holders:
            key = addr.lower()
            if key and key not in seen_lower:
                seen_lower.add(key)
                merged.append(addr)

        extra_cex = {str(a).lower() for a in onchain_meta.get("exchange_addresses", [])} | disc.cex_addresses
        extra_dex = {str(a).lower() for a in onchain_meta.get("dex_pool_addresses", [])} | disc.dex_pool_addresses
        limit = max(len(explicit), self.config.top_holders_limit)
        return merged[:limit], extra_cex, extra_dex

    def _active_hop2(self, symbol: str, now: float) -> dict[str, _Hop2WatchEntry]:
        """Return non-expired 2-hop child wallets for ``symbol`` (pruning expired entries)."""
        bucket = self._hop2_watched.get(symbol)
        if not bucket:
            return {}
        active = {k: v for k, v in bucket.items() if v.expires_at > now}
        self._hop2_watched[symbol] = active
        return active

    def _enroll_hop2_children(
        self,
        *,
        symbol: str,
        records: Sequence[_LedgerRecord],
        watched_core: set[str],
        cex_set: set[str],
        dex_set: set[str],
        price_now: float,
        total_supply: float,
        now: float,
    ) -> dict[str, _Hop2WatchEntry]:
        """Auto-enroll external non-CEX/non-DEX recipients funded by watched top holders for 72h."""
        active = self._active_hop2(symbol, now)
        cutoff_24h = now - 24 * 3600.0
        child_tokens: dict[str, float] = defaultdict(float)
        child_parent: dict[str, str] = {}
        child_orig_addr: dict[str, str] = {}
        child_latest_ts: dict[str, float] = {}

        for rec in records:
            tx = rec.tx
            if tx.timestamp_sec < cutoff_24h or tx.amount_tokens <= 0:
                continue
            frm = tx.from_addr.lower()
            to = tx.to_addr.lower()
            if frm not in watched_core or to in watched_core or frm == to:
                continue
            if to in _DEAD_ADDRESSES or _is_exchange(to, tx.to_label, cex_set) or _is_dex_pool(to, tx.to_label, dex_set):
                continue
            child_tokens[to] += tx.amount_tokens
            child_parent[to] = frm
            child_orig_addr[to] = tx.to_addr
            if tx.timestamp_sec > child_latest_ts.get(to, 0.0):
                child_latest_ts[to] = tx.timestamp_sec

        floor_usd = self.config.large_transfer_usd_floor
        floor_pct = self.config.large_transfer_supply_pct
        for to_low, tok in child_tokens.items():
            usd = tok * price_now if price_now > 0 else 0.0
            pct = (tok / total_supply * 100.0) if total_supply > 0 else 0.0
            qualified = (usd >= floor_usd) if price_now > 0 else (pct >= floor_pct)
            if not qualified:
                continue
            expires = child_latest_ts.get(to_low, now) + self._hop2_ttl_seconds
            if expires <= now:
                continue
            prev = active.get(to_low)
            if prev is None or usd > prev.funded_usd or expires > prev.expires_at:
                active[to_low] = _Hop2WatchEntry(
                    address=child_orig_addr.get(to_low, to_low),
                    parent_addr=child_parent[to_low],
                    funded_usd=round(max(usd, prev.funded_usd if prev else 0.0), 2),
                    expires_at=max(expires, prev.expires_at if prev else 0.0),
                )

        if len(active) > self._hop2_max_per_coin:
            ranked = sorted(active.items(), key=lambda kv: (kv[1].funded_usd, kv[1].expires_at), reverse=True)
            active = dict(ranked[: self._hop2_max_per_coin])
        self._hop2_watched[symbol] = active
        return active

    def _build_payload(
        self,
        *,
        chain: str,
        symbol: str,
        now: float,
        price: float,
        total_supply: float,
        watched: Sequence[str],
        cex_set: set[str],
        dex_set: set[str],
        new_tx_count: int,
        is_fresh_poll: bool,
    ) -> dict[str, Any]:
        records = list(self._ledger.get(symbol, {}).values())
        watched_core = {
            a.lower() for a in watched
            if a.lower() not in cex_set
            and a.lower() not in DEFAULT_EXCHANGE_ADDRESSES
            and a.lower() not in dex_set
            and a.lower() not in DEFAULT_DEX_POOL_ADDRESSES
        }
        active_hop2 = self._enroll_hop2_children(
            symbol=symbol,
            records=records,
            watched_core=watched_core,
            cex_set=cex_set,
            dex_set=dex_set,
            price_now=price,
            total_supply=total_supply,
            now=now,
        )
        hop2_set = set(active_hop2.keys())

        # Alert-eligible 1h rolling window (excludes stale pre-startup warmup txs)
        win_1h_live = _summarize_window(
            records,
            cutoff_sec=now - max(self.config.lookback_minutes, 60) * 60,
            price_now=price,
            total_supply=total_supply,
            watched_core=watched_core,
            cex_set=cex_set,
            dex_set=dex_set,
            large_pct_floor=self.config.large_transfer_supply_pct,
            large_usd_floor=self.config.large_transfer_usd_floor,
            exclude_warmup=True,
            hop2_set=hop2_set,
        )
        # Complete 1h & 24h display/cumulative summaries (include warmup history for full context)
        win_1h_all = _summarize_window(
            records,
            cutoff_sec=now - 3600,
            price_now=price,
            total_supply=total_supply,
            watched_core=watched_core,
            cex_set=cex_set,
            dex_set=dex_set,
            large_pct_floor=self.config.large_transfer_supply_pct,
            large_usd_floor=self.config.large_transfer_usd_floor,
            exclude_warmup=False,
            hop2_set=hop2_set,
        )
        win_24h = _summarize_window(
            records,
            cutoff_sec=now - 24 * 3600,
            price_now=price,
            total_supply=total_supply,
            watched_core=watched_core,
            cex_set=cex_set,
            dex_set=dex_set,
            large_pct_floor=self.config.large_transfer_supply_pct,
            large_usd_floor=self.config.large_transfer_usd_floor,
            exclude_warmup=False,
            hop2_set=hop2_set,
        )
        win_24h_live = _summarize_window(
            records,
            cutoff_sec=now - 24 * 3600,
            price_now=price,
            total_supply=total_supply,
            watched_core=watched_core,
            cex_set=cex_set,
            dex_set=dex_set,
            large_pct_floor=self.config.large_transfer_supply_pct,
            large_usd_floor=self.config.large_transfer_usd_floor,
            exclude_warmup=True,
            hop2_set=hop2_set,
        )

        # Plain-Chinese 1h status badge & takeaway
        r1 = float(win_1h_all["realized_usd"])
        d1 = float(win_1h_all["redistributed_usd"])
        i1 = float(win_1h_all["external_inflow_usd"])
        if r1 >= 20_000.0:
            status_1h = "出货(已变现)"
            note_1h = f"近1h进所/卖池 ${r1/1e3:.1f}K（真变现抛压）"
        elif d1 >= 20_000.0:
            status_1h = "换地址"
            note_1h = f"近1h换地址 ${d1/1e3:.1f}K（转新钱包为主，尚未见进所/卖池）"
        elif i1 >= 20_000.0:
            status_1h = "吸筹"
            note_1h = f"近1h外部来源流入 ${i1/1e3:.1f}K（疑似买入/提币）"
        else:
            status_1h = "平静"
            note_1h = (
                f"近1h无大额转账｜24h已变现 ${win_24h['realized_usd']/1e3:.1f}K · "
                f"换地址 ${win_24h['redistributed_usd']/1e3:.1f}K"
            )

        # Preserve all top-level backward-compatible keys (populated from live 1h window!)
        fdv_usd = round(total_supply * price, 2) if (total_supply > 0 and price > 0) else 0.0
        payload: dict[str, Any] = {
            "chain": chain,
            "updated_at": now,
            "is_fresh_poll": is_fresh_poll,
            "new_tx_count": new_tx_count,
            "watched_count": len(watched),
            "hop2_watched_count": len(hop2_set),
            "total_supply": total_supply,
            "fdv_usd": fdv_usd,
            "status_1h": status_1h,
            "note_1h": note_1h,
            # Realized (CEX + DEX LP) — backwards compatible keys + new realized_* keys
            "realized_1h_usd": win_1h_live["realized_usd"],
            "realized_1h_pct": win_1h_live["realized_pct"],
            "hop2_realized_1h_usd": win_1h_live["hop2_realized_usd"],
            "cex_inflow_tokens": win_1h_live["realized_tokens"],
            "cex_inflow_pct": win_1h_live["realized_pct"],
            "cex_inflow_usd": win_1h_live["realized_usd"],
            "dex_sell_1h_usd": win_1h_live["dex_sell_usd"],
            # Redistributed (wallet rotation, NOT yet cashed out)
            "redistributed_1h_usd": win_1h_live["redistributed_usd"],
            "redistributed_1h_pct": win_1h_live["redistributed_pct"],
            "redistributed_1h_txs": win_1h_live["redistributed_tx_count"],
            "redistributed_1h_recipients": win_1h_live["redistributed_recipient_count"],
            # External inflow / CEX withdrawal
            "external_inflow_1h_usd": win_1h_live["external_inflow_usd"],
            "cex_outflow_tokens": win_1h_live["cex_outflow_tokens"],
            "cex_outflow_pct": win_1h_live["cex_outflow_pct"],
            "cex_outflow_usd": win_1h_live["cex_outflow_usd"],
            # Internal shuffle (strictly isolated)
            "internal_shuffle_1h_usd": win_1h_live["internal_shuffle_usd"],
            # Fan-out split
            "max_split_sender": win_1h_live["max_split_sender"],
            "max_split_recipients": win_1h_live["max_split_recipients"],
            "max_split_tokens": win_1h_live["max_split_tokens"],
            "max_split_pct": win_1h_live["max_split_pct"],
            "max_split_usd": win_1h_live["max_split_usd"],
            "large_transfers": win_1h_live["large_transfers"],
            # Rolling 24h cumulative (ant-moving protection + dashboard display)
            "realized_24h_live_usd": win_24h_live["realized_usd"],
            "realized_24h_live_pct": win_24h_live["realized_pct"],
            "hop2_realized_24h_live_usd": win_24h_live["hop2_realized_usd"],
            "redistributed_24h_live_usd": win_24h_live["redistributed_usd"],
            "external_inflow_24h_live_usd": win_24h_live["external_inflow_usd"],
            "window_1h": win_1h_all,
            "window_24h": win_24h,
        }
        return payload

    def collect(
        self,
        coin: CoinConfig,
        snapshot: MarketSnapshot,
        history: Sequence[MarketSnapshot],
    ) -> dict[str, Any]:
        if not self.config.enabled:
            return {}

        onchain_meta = coin.custom_metadata.get("onchain")
        if not isinstance(onchain_meta, dict):
            return {}
        chain = str(onchain_meta.get("chain", "")).strip().lower()
        contract = str(onchain_meta.get("contract", "")).strip()
        total_supply = float(onchain_meta.get("total_supply") or 0.0)
        if not chain or not contract:
            return {}

        now = self._now_fn()
        price = snapshot.price if snapshot.price > 0 else 0.0
        last_poll = self._last_poll_at.get(coin.symbol)

        # Between 5m polls: return the cached rolling summary (including warmup 24h display
        # context) so cards/alerts never have a 5m blind window, while is_fresh_poll=False
        # and new_tx_count=0 strictly prevent duplicate or warmup alert firing.
        if last_poll is not None and (now - last_poll) < self.config.poll_interval_seconds:
            cached_summary = self._last_summary.get(coin.symbol)
            if cached_summary:
                out = dict(cached_summary)
                out["is_fresh_poll"] = False
                out["new_tx_count"] = 0
                return out
            return {}

        self._last_poll_at[coin.symbol] = now
        watched, cex_set, dex_set = self._get_discovery(coin.symbol, onchain_meta, now)
        if not watched:
            return {}

        # Include active 2-hop dynamically enrolled child wallets in the RPC sweep
        active_hop2 = self._active_hop2(coin.symbol, now)
        query_addrs = list(watched)
        seen_q = {a.lower() for a in query_addrs}
        for entry in active_hop2.values():
            low = entry.address.lower()
            if low not in seen_q:
                seen_q.add(low)
                query_addrs.append(entry.address)

        transfers = self.client.fetch_recent_transfers(
            chain,
            contract,
            query_addrs,
            limit_per_address=30,
        )

        cutoff_24h = now - 24 * 3600
        watched_core = {
            a.lower()
            for a in watched
            if a.lower() not in cex_set
            and a.lower() not in DEFAULT_EXCHANGE_ADDRESSES
            and a.lower() not in dex_set
            and a.lower() not in DEFAULT_DEX_POOL_ADDRESSES
        }
        hop2_set = set(active_hop2.keys())

        # Warmup on first observation: merge persisted + fetched 24h ledger silently,
        # expose window_24h display context immediately (is_fresh_poll=False, new_tx_count=0)
        # while strictly preventing stale startup alerts (live 1h/24h stay 0).
        if coin.symbol not in self._warmed_up:
            ledger = self._ledger.setdefault(coin.symbol, {})
            for tx in transfers:
                if (
                    tx.timestamp_sec >= cutoff_24h
                    and tx.tx_id not in ledger
                    and self._is_eligible_for_ledger(
                        tx,
                        watched_core=watched_core,
                        hop2_set=hop2_set,
                        price_now=price,
                        total_supply=total_supply,
                    )
                ):
                    ledger[tx.tx_id] = _LedgerRecord(tx=tx, seen_price=price, is_warmup=True)
            stale_ids = [
                tid
                for tid, rec in ledger.items()
                if rec.tx.timestamp_sec < cutoff_24h
                or not self._is_eligible_for_ledger(
                    rec.tx,
                    watched_core=watched_core,
                    hop2_set=hop2_set,
                    price_now=price if price > 0 else rec.seen_price,
                    total_supply=total_supply,
                )
            ]
            for tid in stale_ids:
                del ledger[tid]
            self._warmed_up.add(coin.symbol)
            summary = self._build_payload(
                chain=chain,
                symbol=coin.symbol,
                now=now,
                price=price,
                total_supply=total_supply,
                watched=watched,
                cex_set=cex_set,
                dex_set=dex_set,
                new_tx_count=0,
                is_fresh_poll=False,
            )
            summary["is_warmup"] = True
            summary["_post_warmup"] = False
            self._last_summary[coin.symbol] = summary
            self._save_ledger(now, force=False)
            # Stagger each coin's post-warmup refresh across deterministic 60s buckets
            # so all watchlist coins do not hit EVM/TON RPCs in the exact same cycle.
            if self.config.poll_interval_seconds >= 120:
                slots = max(2, min(5, int(self.config.poll_interval_seconds // 60)))
                step = self.config.poll_interval_seconds / float(slots)
                slot_idx = zlib.crc32(coin.symbol.upper().encode("utf-8")) % slots
                self._last_poll_at[coin.symbol] = now - (slot_idx * step)
            logger.info(
                "OnChain warmup %s (%s): watching %d address(es) (cex=%d, dex=%d), seeded %d 24h tx(s)",
                coin.symbol,
                chain,
                len(watched),
                len(cex_set),
                len(dex_set),
                len(ledger),
            )
            return dict(summary)

        ledger = self._ledger.setdefault(coin.symbol, {})
        new_count = 0
        has_material_live_tx = False
        for tx in transfers:
            if (
                tx.tx_id not in ledger
                and tx.timestamp_sec >= cutoff_24h
                and self._is_eligible_for_ledger(
                    tx,
                    watched_core=watched_core,
                    hop2_set=hop2_set,
                    price_now=price,
                    total_supply=total_supply,
                )
            ):
                ledger[tx.tx_id] = _LedgerRecord(tx=tx, seen_price=price, is_warmup=False)
                new_count += 1
                if price > 0 and (tx.amount_tokens * price) >= self.config.large_transfer_usd_floor:
                    has_material_live_tx = True

        # Prune entries strictly older than 24h (never drops recent watched/material entries)
        stale_ids = [tid for tid, rec in ledger.items() if rec.tx.timestamp_sec < cutoff_24h]
        for tid in stale_ids:
            del ledger[tid]

        summary = self._build_payload(
            chain=chain,
            symbol=coin.symbol,
            now=now,
            price=price,
            total_supply=total_supply,
            watched=watched,
            cex_set=cex_set,
            dex_set=dex_set,
            new_tx_count=new_count,
            is_fresh_poll=True,
        )
        summary["is_warmup"] = False
        summary["_post_warmup"] = True
        self._last_summary[coin.symbol] = summary
        if new_count > 0 or stale_ids or self._ledger_dirty:
            self._save_ledger(now, force=has_material_live_tx)
        return summary


class OnChainAnomalyRule(AnomalyRule):
    """Zero-miss on-chain detector covering 1h bursts AND 24h cumulative ant-moving flows.

    Strictly ignores internal wallet-to-wallet shuffles inside the watched set,
    distinguishes realized cash-outs (CEX/DEX) from un-realized wallet rotations,
    and uses watermarked step thresholds so repeated drips cannot slip under the radar
    without spamming every minute.
    """

    def __init__(self, config: OnChainConfig) -> None:
        self.config = config
        self._last_alerted_usd: dict[tuple[str, str], float] = {}

    @property
    def name(self) -> str:
        return "onchain_flow"

    def _crossed_new_step(self, symbol: str, key: str, current_usd: float, step_usd: float) -> bool:
        prev_usd = self._last_alerted_usd.get((symbol, key), 0.0)
        # Reset watermark when rolling window cools back below half step
        if current_usd < step_usd * 0.5:
            self._last_alerted_usd[(symbol, key)] = 0.0
            return False
        if prev_usd == 0.0 or (current_usd - prev_usd) >= step_usd:
            self._last_alerted_usd[(symbol, key)] = current_usd
            return True
        return False

    def evaluate(
        self,
        snapshot: MarketSnapshot,
        history: Sequence[MarketSnapshot],
        thresholds: Layer1Thresholds,
        coin: CoinConfig,
    ) -> AnomalyHit | None:
        sig = snapshot.extra_signals.get("onchain_flow")
        if not isinstance(sig, dict) or not sig:
            return None
        # Only trigger new alerts on fresh polls that observed new txs (or legacy mock payloads)
        if sig.get("is_fresh_poll") is False:
            return None
        if "new_tx_count" in sig and int(sig.get("new_tx_count") or 0) <= 0:
            return None

        chain = str(sig.get("chain", "")).upper()
        adaptive = compute_adaptive_thresholds(
            snapshot,
            coin,
            onchain_usd_floor=self.config.large_transfer_usd_floor,
        )
        usd_floor = adaptive.onchain_1h_early_usd

        # Priority 1A: 1h Realized cash-out to CEX or DEX LP pool (hard USD floor prevents micro-cap dust noise)
        in_pct = float(sig.get("realized_1h_pct", sig.get("cex_inflow_pct") or 0.0))
        in_usd = float(sig.get("realized_1h_usd", sig.get("cex_inflow_usd") or 0.0))
        if in_usd >= usd_floor and self._crossed_new_step(
            coin.symbol, "realized_1h", in_usd, usd_floor
        ):
            dex_usd = float(sig.get("dex_sell_1h_usd") or 0.0)
            venue = "交易所/卖池" if dex_usd > 0 else "交易所"
            return AnomalyHit(
                rule_name="onchain_cex_inflow",
                metric="onchain_realized_1h_usd",
                current_value=round(in_usd, 2),
                baseline_value=usd_floor,
                threshold=self.config.cex_flow_supply_pct,
                severity="high",
                description=(
                    f"On-chain ({chain}): realized outflow to {venue} "
                    f"({in_pct:.2f}% supply, ~${in_usd:,.0f})"
                ),
                metadata={
                    "event_type": "realized_outflow",
                    "chain": chain,
                    "supply_pct": in_pct,
                    "usd": in_usd,
                    "dex_sell_usd": dex_usd,
                },
            )

        # Priority 1B: 24h Cumulative ant-moving realized cash-out (FDV-adaptive & capped)
        r24_usd = float(sig.get("realized_24h_live_usd") or 0.0)
        r24_pct = float(sig.get("realized_24h_live_pct") or 0.0)
        r24_floor = adaptive.onchain_24h_usd
        if (
            r24_usd >= r24_floor
            or (r24_pct >= self.config.cex_flow_supply_pct * 2.5 and r24_usd >= usd_floor)
        ) and self._crossed_new_step(coin.symbol, "realized_24h", r24_usd, r24_floor):
            return AnomalyHit(
                rule_name="onchain_cex_inflow",
                metric="onchain_realized_24h_usd",
                current_value=round(r24_usd, 2),
                baseline_value=r24_floor,
                threshold=r24_floor,
                severity="high",
                description=(
                    f"On-chain ({chain}): 24h cumulative ant-moving outflow to CEX/DEX "
                    f"({r24_pct:.2f}% supply, ~${r24_usd:,.0f})"
                ),
                metadata={
                    "event_type": "realized_24h_cumulative",
                    "chain": chain,
                    "supply_pct": r24_pct,
                    "usd": r24_usd,
                },
            )

        # Priority 2: 1-to-many fan-out split to multiple external wallets (respects $50k floor when USD known)
        split_n = int(sig.get("max_split_recipients") or 0)
        split_pct = float(sig.get("max_split_pct") or 0.0)
        split_usd = float(sig.get("max_split_usd") or 0.0)
        if (
            split_n >= self.config.split_min_recipients
            and (split_usd >= usd_floor or (split_pct >= self.config.large_transfer_supply_pct and (split_usd == 0.0 or split_usd >= usd_floor)))
            and self._crossed_new_step(coin.symbol, "split_1h", max(split_usd, usd_floor), usd_floor)
        ):
            return AnomalyHit(
                rule_name="onchain_split",
                metric="onchain_split_recipients",
                current_value=float(split_n),
                baseline_value=float(self.config.split_min_recipients),
                threshold=float(self.config.split_min_recipients),
                severity="high",
                description=(
                    f"On-chain ({chain}): single wallet split tokens to {split_n} new addresses "
                    f"({split_pct:.2f}% supply, ~${split_usd:,.0f}, not yet sent to CEX/DEX)"
                ),
                metadata={
                    "event_type": "fan_out_split",
                    "chain": chain,
                    "recipients": split_n,
                    "supply_pct": split_pct,
                    "usd": split_usd,
                },
            )

        # Priority 3: Exchange withdrawal / external accumulation (respects $50k floor when USD known)
        out_pct = float(sig.get("cex_outflow_pct") or 0.0)
        out_usd = float(sig.get("cex_outflow_usd") or 0.0)
        if (
            out_usd >= usd_floor
            or (out_pct >= self.config.cex_flow_supply_pct and (out_usd == 0.0 or out_usd >= usd_floor))
        ) and self._crossed_new_step(coin.symbol, "cex_outflow_1h", max(out_usd, usd_floor), usd_floor):
            return AnomalyHit(
                rule_name="onchain_cex_outflow",
                metric="onchain_cex_outflow_usd",
                current_value=round(out_usd, 2),
                baseline_value=usd_floor,
                threshold=self.config.cex_flow_supply_pct,
                severity="high",
                description=(
                    f"On-chain ({chain}): large withdrawal from exchange "
                    f"({out_pct:.2f}% supply, ~${out_usd:,.0f})"
                ),
                metadata={"event_type": "cex_outflow", "chain": chain, "supply_pct": out_pct, "usd": out_usd},
            )

        # Priority 4: High-volume address rotation / redistribution (NOT yet sold on CEX/DEX)
        red1_usd = float(sig.get("redistributed_1h_usd") or 0.0)
        red24_usd = float(sig.get("redistributed_24h_live_usd") or 0.0)
        red1_floor = max(usd_floor * 1.6, 80_000.0)
        red24_floor = max(usd_floor * 4.0, 200_000.0)
        if red1_usd >= red1_floor and self._crossed_new_step(coin.symbol, "redist_1h", red1_usd, red1_floor):
            recips = int(sig.get("redistributed_1h_recipients") or 0)
            return AnomalyHit(
                rule_name="onchain_redistribute",
                metric="onchain_redistributed_1h_usd",
                current_value=round(red1_usd, 2),
                baseline_value=red1_floor,
                threshold=red1_floor,
                severity="medium",
                description=(
                    f"On-chain ({chain}): holder rotated ~${red1_usd:,.0f} to {recips} external wallet(s) "
                    "(not yet sent to CEX/DEX)"
                ),
                metadata={"event_type": "redistribute_1h", "chain": chain, "usd": red1_usd, "recipients": recips},
            )
        if red24_usd >= red24_floor and self._crossed_new_step(coin.symbol, "redist_24h", red24_usd, red24_floor):
            return AnomalyHit(
                rule_name="onchain_redistribute",
                metric="onchain_redistributed_24h_usd",
                current_value=round(red24_usd, 2),
                baseline_value=red24_floor,
                threshold=red24_floor,
                severity="medium",
                description=(
                    f"On-chain ({chain}): 24h cumulative holder rotation ~${red24_usd:,.0f} to external wallets "
                    "(not yet sent to CEX/DEX)"
                ),
                metadata={"event_type": "redistribute_24h", "chain": chain, "usd": red24_usd},
            )

        # Priority 5: Large single non-internal transfer (strictly excludes internal_shuffle)
        large = [
            item for item in (sig.get("large_transfers") or [])
            if item.get("direction") != "internal_shuffle"
        ]
        if large:
            top = max(large, key=lambda item: float(item.get("est_usd") or 0.0))
            pct = float(top.get("supply_pct") or 0.0)
            usd = float(top.get("est_usd") or 0.0)
            if self._crossed_new_step(coin.symbol, "large_1h", max(usd, usd_floor), usd_floor):
                return AnomalyHit(
                    rule_name="onchain_large_transfer",
                    metric="onchain_large_transfer_usd",
                    current_value=round(usd, 2),
                    baseline_value=usd_floor,
                    threshold=self.config.large_transfer_supply_pct,
                    severity="medium",
                    description=(
                        f"On-chain ({chain}): large holder transfer "
                        f"{top.get('from')} -> {top.get('to')} ({pct:.2f}% supply, ~${usd:,.0f})"
                    ),
                    metadata={
                        "event_type": "large_transfer",
                        "chain": chain,
                        "supply_pct": pct,
                        "usd": usd,
                        "from": top.get("from"),
                        "to": top.get("to"),
                    },
                )

        return None
