"""Pure-Python on-chain large-holder & exchange-flow monitoring extension (0 LLM cost).

Plugs into the 3-layer monitor via ``ExtensionHookBundle``:
- Layer 1 ``OnChainSignalProvider``: throttled (default every 5m) EVM (Alchemy)
  and TON (tonapi.io) transfer monitor with automatic top-holder discovery and
  startup warmup deduplication.
- Layer 1 ``OnChainAnomalyRule``: detects CEX inflows, CEX outflows, 1-to-many
  fan-out splits, and large non-exchange transfers/unlocks.
- Layer 2 ``OnChainContextSource``: forwards structured on-chain event summaries
  to local Ollama so it can weigh routine unlocks vs. directional flows alongside
  recent 2-hour news and announcements.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from config.settings import Layer1Thresholds, OnChainConfig
from config.watchlist import CoinConfig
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

# Common public CEX hot/custody addresses (lowercase) for flow direction tagging.
DEFAULT_EXCHANGE_ADDRESSES: dict[str, str] = {
    "0xc882b111a75c0c657fc507c04fbfcd2cc984f071": "CEX_Hot_1",
    "0x73d8bd54f7cf5fab43fe4ef40a62d390644946db": "CEX_Custody_2",
    "0x0d0707963952f2fba59dd06f2b425ace40b492fe": "Gate_Hot",
    "0x8894e0a0c962cb723c1976a4421c95949be2d4e3": "Binance_Hot_6",
    "0xe2fc31f816a9b94326492132018c3aecc4a93ae1": "Binance_Hot_7",
    "0xf977814e90da44bfa03b6295a0616a897441acec": "Binance_Hot_8",
    "0x28c6c06298d514db089934071355e5743bf21d60": "Binance_Hot_14",
}

_CEX_NAME_KEYWORDS = ("binance", "okx", "bybit", "gate", "bitget", "kucoin", "mexc", "htx", "coinbase")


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


class OnChainClient(ABC):
    """Abstract client for fetching top holders and recent token transfers."""

    @abstractmethod
    def discover_top_holders(self, chain: str, contract: str, *, limit: int = 8) -> list[str]:
        """Return top holder addresses for a token contract."""

    @abstractmethod
    def fetch_recent_transfers(
        self,
        chain: str,
        contract: str,
        watched_addresses: Sequence[str],
        *,
        limit_per_address: int = 15,
    ) -> list[OnChainTransfer]:
        """Return recent transfers involving ``watched_addresses``."""


class LiveOnChainClient(OnChainClient):
    """Pure-Python stdlib client supporting EVM (Alchemy + GoPlus) and TON (tonapi.io)."""

    def __init__(self, *, alchemy_api_key: str = "", timeout_seconds: float = 12.0) -> None:
        self.alchemy_api_key = alchemy_api_key.strip()
        self.timeout_seconds = timeout_seconds

    def _get_json(self, url: str) -> Any:
        req = urllib.request.Request(url, headers={"User-Agent": "altcoin-monitor-onchain/0.1"})
        with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _post_json(self, url: str, payload: dict[str, Any]) -> Any:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "altcoin-monitor-onchain/0.1"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def discover_top_holders(self, chain: str, contract: str, *, limit: int = 8) -> list[str]:
        c = chain.strip().lower()
        if c == "ton":
            try:
                data = self._get_json(f"https://tonapi.io/v2/jettons/{contract}/holders?limit={limit}")
                out: list[str] = []
                for item in data.get("addresses", [])[:limit]:
                    owner = item.get("owner", {}).get("address")
                    if owner:
                        out.append(str(owner))
                return out
            except Exception as exc:
                logger.debug("TON top-holder discovery failed for %s: %s", contract, exc)
                return []

        chain_id = _GOPLUS_CHAIN_IDS.get(c)
        if not chain_id:
            return []
        try:
            url = f"https://api.gopluslabs.io/api/v1/token_security/{chain_id}?contract_addresses={contract}"
            data = self._get_json(url)
            info = data.get("result", {}).get(contract.lower(), {})
            holders = info.get("holders", [])
            return [str(h["address"]).lower() for h in holders[:limit] if h.get("address")]
        except Exception as exc:
            logger.debug("GoPlus top-holder discovery failed for %s (%s): %s", contract, c, exc)
            return []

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

        dedup: dict[str, OnChainTransfer] = {}
        for addr in watched_addresses:
            for direction_key in ("fromAddress", "toAddress"):
                payload = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "alchemy_getAssetTransfers",
                    "params": [
                        {
                            "fromBlock": "0x0",
                            "toBlock": "latest",
                            "contractAddresses": [contract],
                            direction_key: addr,
                            "category": ["erc20"],
                            "withMetadata": True,
                            "maxCount": hex(max(1, min(50, limit_per_address))),
                            "order": "desc",
                        }
                    ],
                }
                try:
                    res = self._post_json(endpoint, payload)
                except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                    logger.debug("Alchemy transfer query failed (%s %s): %s", chain, addr[:10], exc)
                    continue
                if "error" in res:
                    logger.debug("Alchemy RPC error (%s): %s", chain, res["error"])
                    continue

                for tx in res.get("result", {}).get("transfers", []):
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
                time.sleep(0.08)
        return list(dedup.values())

    def _fetch_ton_transfers(
        self,
        contract: str,
        watched_addresses: Sequence[str],
        limit_per_address: int,
    ) -> list[OnChainTransfer]:
        dedup: dict[str, OnChainTransfer] = {}
        for addr in watched_addresses:
            url = (
                f"https://tonapi.io/v2/accounts/{addr}/jettons/{contract}/history"
                f"?limit={max(1, min(30, limit_per_address))}"
            )
            try:
                data = self._get_json(url)
            except Exception as exc:
                logger.debug("TON transfer query failed (%s): %s", addr[:14], exc)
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
            time.sleep(0.35)
        return list(dedup.values())

    def fetch_recent_transfers(
        self,
        chain: str,
        contract: str,
        watched_addresses: Sequence[str],
        *,
        limit_per_address: int = 15,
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


class OnChainSignalProvider(SignalProvider):
    """Throttled Layer 1 SignalProvider tracking large holder & exchange transfers."""

    def __init__(
        self,
        config: OnChainConfig,
        *,
        client: OnChainClient | None = None,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.client = client or LiveOnChainClient(
            alchemy_api_key=config.alchemy_api_key,
            timeout_seconds=config.timeout_seconds,
        )
        self._now_fn = now_fn
        self._last_poll_at: dict[str, float] = {}
        self._holder_cache: dict[str, tuple[float, list[str]]] = {}
        self._seen_txs: dict[str, set[str]] = {}

    @property
    def name(self) -> str:
        return "onchain_flow"

    def _get_watched_addresses(self, symbol: str, onchain_meta: dict[str, Any], now: float) -> list[str]:
        explicit = [str(a) for a in onchain_meta.get("watched_addresses", []) if str(a).strip()]
        cached = self._holder_cache.get(symbol)
        discovered: list[str] = []
        if cached is not None and (now - cached[0]) < 6 * 3600:
            discovered = cached[1]
        else:
            chain = str(onchain_meta.get("chain", ""))
            contract = str(onchain_meta.get("contract", ""))
            discovered = self.client.discover_top_holders(
                chain, contract, limit=self.config.top_holders_limit
            )
            self._holder_cache[symbol] = (now, discovered)

        merged: list[str] = []
        seen_lower: set[str] = set()
        for addr in explicit + discovered:
            key = addr.lower()
            if key and key not in seen_lower:
                seen_lower.add(key)
                merged.append(addr)
        return merged[: max(len(explicit), self.config.top_holders_limit)]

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
        last_poll = self._last_poll_at.get(coin.symbol)
        if last_poll is not None and (now - last_poll) < self.config.poll_interval_seconds:
            return {}
        self._last_poll_at[coin.symbol] = now

        watched = self._get_watched_addresses(coin.symbol, onchain_meta, now)
        if not watched:
            return {}

        transfers = self.client.fetch_recent_transfers(
            chain,
            contract,
            watched,
            limit_per_address=15,
        )

        # Warmup on first observation for a coin: record existing tx IDs without triggering
        # stale historical transfers on process startup.
        if coin.symbol not in self._seen_txs:
            self._seen_txs[coin.symbol] = {tx.tx_id for tx in transfers}
            logger.info(
                "OnChain warmup %s (%s): watching %d address(es), seeded %d historical tx(s)",
                coin.symbol,
                chain,
                len(watched),
                len(transfers),
            )
            return {}

        seen = self._seen_txs[coin.symbol]
        cutoff = now - self.config.lookback_minutes * 60
        new_transfers: list[OnChainTransfer] = []
        for tx in transfers:
            if tx.tx_id in seen:
                continue
            seen.add(tx.tx_id)
            if tx.timestamp_sec >= cutoff:
                new_transfers.append(tx)

        # Keep memory bounded
        if len(seen) > 2000:
            self._seen_txs[coin.symbol] = set(list(seen)[-1000:])

        if not new_transfers:
            return {}

        extra_cex = {str(a).lower() for a in onchain_meta.get("exchange_addresses", [])}
        price = snapshot.price if snapshot.price > 0 else 0.0

        cex_inflow_tokens = 0.0
        cex_outflow_tokens = 0.0
        large_transfers: list[dict[str, Any]] = []
        fanout_recipients: dict[str, set[str]] = defaultdict(set)
        fanout_tokens: dict[str, float] = defaultdict(float)

        for tx in new_transfers:
            pct = (tx.amount_tokens / total_supply * 100.0) if total_supply > 0 else 0.0
            usd = tx.amount_tokens * price
            from_cex = _is_exchange(tx.from_addr, tx.from_label, extra_cex)
            to_cex = _is_exchange(tx.to_addr, tx.to_label, extra_cex)

            if to_cex and not from_cex:
                cex_inflow_tokens += tx.amount_tokens
            elif from_cex and not to_cex:
                cex_outflow_tokens += tx.amount_tokens

            if not from_cex:
                fanout_recipients[tx.from_addr.lower()].add(tx.to_addr.lower())
                fanout_tokens[tx.from_addr.lower()] += tx.amount_tokens

            if (
                pct >= self.config.large_transfer_supply_pct
                or usd >= self.config.large_transfer_usd_floor
            ):
                large_transfers.append(
                    {
                        "tx_id": tx.tx_id,
                        "timestamp": datetime.fromtimestamp(
                            tx.timestamp_sec, tz=timezone.utc
                        ).isoformat(),
                        "from": tx.from_label or tx.from_addr[:12],
                        "to": tx.to_label or tx.to_addr[:12],
                        "amount_tokens": round(tx.amount_tokens, 2),
                        "supply_pct": round(pct, 3),
                        "est_usd": round(usd, 2),
                        "direction": (
                            "to_cex" if (to_cex and not from_cex)
                            else "from_cex" if (from_cex and not to_cex)
                            else "wallet_to_wallet"
                        ),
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

        cex_inflow_pct = (cex_inflow_tokens / total_supply * 100.0) if total_supply > 0 else 0.0
        cex_outflow_pct = (cex_outflow_tokens / total_supply * 100.0) if total_supply > 0 else 0.0
        split_pct = (max_split_tokens / total_supply * 100.0) if total_supply > 0 else 0.0

        return {
            "chain": chain,
            "new_tx_count": len(new_transfers),
            "cex_inflow_tokens": round(cex_inflow_tokens, 2),
            "cex_inflow_pct": round(cex_inflow_pct, 3),
            "cex_inflow_usd": round(cex_inflow_tokens * price, 2),
            "cex_outflow_tokens": round(cex_outflow_tokens, 2),
            "cex_outflow_pct": round(cex_outflow_pct, 3),
            "cex_outflow_usd": round(cex_outflow_tokens * price, 2),
            "max_split_sender": max_split_sender[:12] if max_split_sender else "",
            "max_split_recipients": max_split_count,
            "max_split_tokens": round(max_split_tokens, 2),
            "max_split_pct": round(split_pct, 3),
            "max_split_usd": round(max_split_tokens * price, 2),
            "large_transfers": large_transfers[:10],
        }


class OnChainAnomalyRule(AnomalyRule):
    """Detects significant on-chain CEX flows, fan-out splits, and large transfers."""

    def __init__(self, config: OnChainConfig) -> None:
        self.config = config

    @property
    def name(self) -> str:
        return "onchain_flow"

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

        chain = str(sig.get("chain", "")).upper()

        # Priority 1: Exchange deposit (potential sell pressure / distribution)
        in_pct = float(sig.get("cex_inflow_pct") or 0.0)
        in_usd = float(sig.get("cex_inflow_usd") or 0.0)
        if in_pct >= self.config.cex_flow_supply_pct or in_usd >= self.config.large_transfer_usd_floor:
            return AnomalyHit(
                rule_name="onchain_cex_inflow",
                metric="onchain_cex_inflow_usd",
                current_value=round(in_usd, 2),
                baseline_value=self.config.large_transfer_usd_floor,
                threshold=self.config.cex_flow_supply_pct,
                severity="high",
                description=(
                    f"On-chain ({chain}): large deposit to exchange "
                    f"({in_pct:.2f}% supply, ~${in_usd:,.0f})"
                ),
                metadata={"event_type": "cex_inflow", "chain": chain, "supply_pct": in_pct, "usd": in_usd},
            )

        # Priority 2: Exchange withdrawal (potential accumulation)
        out_pct = float(sig.get("cex_outflow_pct") or 0.0)
        out_usd = float(sig.get("cex_outflow_usd") or 0.0)
        if out_pct >= self.config.cex_flow_supply_pct or out_usd >= self.config.large_transfer_usd_floor:
            return AnomalyHit(
                rule_name="onchain_cex_outflow",
                metric="onchain_cex_outflow_usd",
                current_value=round(out_usd, 2),
                baseline_value=self.config.large_transfer_usd_floor,
                threshold=self.config.cex_flow_supply_pct,
                severity="high",
                description=(
                    f"On-chain ({chain}): large withdrawal from exchange "
                    f"({out_pct:.2f}% supply, ~${out_usd:,.0f})"
                ),
                metadata={"event_type": "cex_outflow", "chain": chain, "supply_pct": out_pct, "usd": out_usd},
            )

        # Priority 3: 1-to-many fan-out split to multiple addresses
        split_n = int(sig.get("max_split_recipients") or 0)
        split_pct = float(sig.get("max_split_pct") or 0.0)
        split_usd = float(sig.get("max_split_usd") or 0.0)
        if split_n >= self.config.split_min_recipients and (
            split_pct >= self.config.large_transfer_supply_pct
            or split_usd >= self.config.large_transfer_usd_floor
        ):
            return AnomalyHit(
                rule_name="onchain_split",
                metric="onchain_split_recipients",
                current_value=float(split_n),
                baseline_value=float(self.config.split_min_recipients),
                threshold=float(self.config.split_min_recipients),
                severity="high",
                description=(
                    f"On-chain ({chain}): single wallet split tokens to {split_n} addresses "
                    f"({split_pct:.2f}% supply, ~${split_usd:,.0f})"
                ),
                metadata={
                    "event_type": "fan_out_split",
                    "chain": chain,
                    "recipients": split_n,
                    "supply_pct": split_pct,
                    "usd": split_usd,
                },
            )

        # Priority 4: Large wallet-to-wallet transfer / unlock / consolidation
        large = sig.get("large_transfers") or []
        if large:
            top = max(large, key=lambda item: float(item.get("est_usd") or 0.0))
            pct = float(top.get("supply_pct") or 0.0)
            usd = float(top.get("est_usd") or 0.0)
            return AnomalyHit(
                rule_name="onchain_large_transfer",
                metric="onchain_large_transfer_usd",
                current_value=round(usd, 2),
                baseline_value=self.config.large_transfer_usd_floor,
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

