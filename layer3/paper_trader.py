"""Continuous 1x perpetual futures paper-trading simulator (pure Python, 0 LLM).

Simulates a prop-desk 1x unleveraged long perpetual portfolio across the active
watchlist with realistic execution fees, 8-hour Binance funding carry, staged
pullback limit orders tied to ``LaunchScorer.EntryPlan``, trailing high-water-mark
profit protection, and P0/P1/milestone exit execution.

State persists atomically to ``data/paper_portfolio.json`` and every executed
fill is journaled to ``logs/paper_trades.jsonl`` so restarts seamlessly continue
the live simulation.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from config.watchlist import CoinConfig
from layer1.adaptive import compute_adaptive_thresholds
from utils.models import MarketSnapshot, TriggerEvent, utc_now

logger = logging.getLogger(__name__)

_TZ_BEIJING = timezone(timedelta(hours=8))


@dataclass(slots=True)
class PerpPosition:
    """Single 1x long perpetual futures position."""

    symbol: str
    binance_symbol: str
    qty: float = 0.0
    avg_entry_price: float = 0.0
    last_price: float = 0.0
    peak_price: float = 0.0
    realized_pnl_usd: float = 0.0
    funding_pnl_usd: float = 0.0
    fees_paid_usd: float = 0.0
    last_funding_slot: int = 0  # floor(epoch_sec / (8*3600))
    last_add_ts: float = 0.0
    last_trim_ts: float = 0.0
    last_p0_ts: float = 0.0
    last_milestone_trim_ts: float = 0.0
    last_concentration_trim_ts: float = 0.0
    trail_t1_done: bool = False
    trail_t2_done: bool = False
    seeded: bool = False

    @property
    def cost_basis_usd(self) -> float:
        return self.qty * self.avg_entry_price

    @property
    def notional_usd(self) -> float:
        px = self.last_price if self.last_price > 0 else self.avg_entry_price
        return self.qty * px

    @property
    def unrealized_pnl_usd(self) -> float:
        if self.qty <= 0 or self.last_price <= 0 or self.avg_entry_price <= 0:
            return 0.0
        return self.qty * (self.last_price - self.avg_entry_price)

    @property
    def unrealized_pnl_pct(self) -> float:
        if self.avg_entry_price <= 0 or self.last_price <= 0:
            return 0.0
        return (self.last_price / self.avg_entry_price - 1.0) * 100.0

    @property
    def peak_gain_pct(self) -> float:
        if self.avg_entry_price <= 0 or self.peak_price <= 0:
            return 0.0
        return (self.peak_price / self.avg_entry_price - 1.0) * 100.0

    @property
    def drawdown_from_peak_pct(self) -> float:
        if self.peak_price <= 0 or self.last_price <= 0:
            return 0.0
        return (self.last_price / self.peak_price - 1.0) * 100.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PerpPosition:
        return cls(
            symbol=str(data["symbol"]),
            binance_symbol=str(data.get("binance_symbol", f"{data['symbol']}USDT")),
            qty=float(data.get("qty", 0.0)),
            avg_entry_price=float(data.get("avg_entry_price", 0.0)),
            last_price=float(data.get("last_price", 0.0)),
            peak_price=float(data.get("peak_price", 0.0)),
            realized_pnl_usd=float(data.get("realized_pnl_usd", 0.0)),
            funding_pnl_usd=float(data.get("funding_pnl_usd", 0.0)),
            fees_paid_usd=float(data.get("fees_paid_usd", 0.0)),
            last_funding_slot=int(data.get("last_funding_slot", 0)),
            last_add_ts=float(data.get("last_add_ts", 0.0)),
            last_p0_ts=float(data.get("last_p0_ts", data.get("last_trim_ts", 0.0))),
            last_trim_ts=float(data.get("last_trim_ts", 0.0)),
            last_milestone_trim_ts=float(data.get("last_milestone_trim_ts", 0.0)),
            last_concentration_trim_ts=float(data.get("last_concentration_trim_ts", 0.0)),
            trail_t1_done=bool(data.get("trail_t1_done", False)),
            trail_t2_done=bool(data.get("trail_t2_done", False)),
            seeded=bool(data.get("seeded", False)),
        )


@dataclass(slots=True)
class RestingLimitOrder:
    """Virtual resting buy limit order derived from LaunchScorer.EntryPlan."""

    order_id: str
    symbol: str
    limit_price: float
    notional_usd: float
    tag: str  # "pullback_high" | "pullback_low" | "deep_retest"
    created_ts: float
    expires_ts: float
    reason_zh: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RestingLimitOrder:
        return cls(
            order_id=str(data["order_id"]),
            symbol=str(data["symbol"]),
            limit_price=float(data["limit_price"]),
            notional_usd=float(data["notional_usd"]),
            tag=str(data.get("tag", "pullback")),
            created_ts=float(data.get("created_ts", 0.0)),
            expires_ts=float(data.get("expires_ts", 0.0)),
            reason_zh=str(data.get("reason_zh", "")),
        )


@dataclass(slots=True)
class SimulatedTrade:
    """Executed paper-trading fill record."""

    timestamp_iso: str
    symbol: str
    action: str  # "SEED_OPEN" | "ADD_MARKET" | "ADD_LIMIT" | "TRIM" | "EXIT"
    price: float
    qty: float
    notional_usd: float
    fee_usd: float
    realized_pnl_usd: float
    reason_zh: str
    nav_after_usd: float
    cash_after_usd: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class PaperTradingSimulator:
    """Stateful 1x-perp live paper trading desk driven by Layer 1 signals.

    Initializes each watchlist coin with ``initial_per_coin_usd`` ($50,000) in 1x
    long perpetual exposure plus ``initial_cash_usd`` ($600,000) reserve cash.
    """

    def __init__(
        self,
        *,
        initial_per_coin_usd: float = 50_000.0,
        initial_cash_usd: float = 600_000.0,
        max_cost_per_coin_usd: float = 180_000.0,
        max_single_coin_nav_pct: float = 25.0,
        max_trail_drawdown_pct: float = 35.0,
        taker_fee_rate: float = 0.0004,
        maker_fee_rate: float = 0.0002,
        state_path: Path | None = Path("data/paper_portfolio.json"),
        trade_log_path: Path | None = Path("logs/paper_trades.jsonl"),
        on_trade: Callable[[SimulatedTrade], Any] | None = None,
    ) -> None:
        self.initial_per_coin_usd = initial_per_coin_usd
        self.initial_cash_usd = initial_cash_usd
        self.max_cost_per_coin_usd = max_cost_per_coin_usd
        self.max_single_coin_nav_pct = max_single_coin_nav_pct
        if not 28 <= max_trail_drawdown_pct < 100:
            raise ValueError("Invalid trailing drawdown limit")
        self.max_trail_drawdown_pct = max_trail_drawdown_pct
        self.taker_fee_rate = taker_fee_rate
        self.maker_fee_rate = maker_fee_rate
        self.state_path = state_path
        self.trade_log_path = trade_log_path
        self.on_trade = on_trade

        self._lock = threading.Lock()
        self.started_at_iso: str = utc_now().isoformat()
        self.cash_usd: float = initial_cash_usd
        self.initial_equity_usd: float = initial_cash_usd  # grows by $50k as each coin seeds on tick 1
        self.positions: dict[str, PerpPosition] = {}
        self.open_orders: list[RestingLimitOrder] = []
        self.recent_trades: list[dict[str, Any]] = []
        self._order_seq: int = 0
        self._last_disk_save_mono: float = 0.0
        self._load_state()

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------
    def _load_state(self) -> None:
        if self.state_path is None or not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            self.started_at_iso = str(raw.get("started_at_iso", self.started_at_iso))
            self.cash_usd = float(raw.get("cash_usd", self.cash_usd))
            self.initial_equity_usd = float(raw.get("initial_equity_usd", self.initial_equity_usd))
            self._order_seq = int(raw.get("order_seq", 0))
            self.positions = {
                sym: PerpPosition.from_dict(pdata)
                for sym, pdata in (raw.get("positions") or {}).items()
                if isinstance(pdata, dict)
            }
            self.open_orders = [
                RestingLimitOrder.from_dict(o)
                for o in (raw.get("open_orders") or [])
                if isinstance(o, dict)
            ]
            self.recent_trades = list(raw.get("recent_trades") or [])[-50:]
            logger.info(
                "Loaded paper portfolio from %s | NAV=$%.2f | cash=$%.2f | positions=%d | orders=%d",
                self.state_path,
                self.total_equity_usd(),
                self.cash_usd,
                len(self.positions),
                len(self.open_orders),
            )
        except Exception as exc:
            logger.warning("Failed to load paper portfolio state from %s: %s", self.state_path, exc)

    def _save_state_locked(self, *, force: bool = False) -> None:
        if self.state_path is None:
            return
        now_m = time.monotonic()
        if not force and (now_m - self._last_disk_save_mono) < 60.0:
            return
        payload = {
            "started_at_iso": self.started_at_iso,
            "updated_at_iso": utc_now().isoformat(),
            "initial_equity_usd": round(self.initial_equity_usd, 2),
            "total_equity_usd": round(self.total_equity_usd(), 2),
            "cash_usd": round(self.cash_usd, 2),
            "order_seq": self._order_seq,
            "positions": {sym: pos.to_dict() for sym, pos in self.positions.items()},
            "open_orders": [o.to_dict() for o in self.open_orders],
            "recent_trades": self.recent_trades[-50:],
        }
        raw_text = json.dumps(payload, ensure_ascii=False, indent=2)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        for attempt in range(3):
            try:
                tmp.write_text(raw_text, encoding="utf-8")
                tmp.replace(self.state_path)
                self._last_disk_save_mono = now_m
                return
            except PermissionError:
                # Windows OneDrive sync may transiently lock the destination file
                if attempt < 2:
                    time.sleep(0.06 * (attempt + 1))
                else:
                    try:
                        self.state_path.write_text(raw_text, encoding="utf-8")
                        self._last_disk_save_mono = now_m
                        return
                    except OSError as exc:
                        logger.warning("Failed to persist paper portfolio state: %s", exc)
            except OSError as exc:
                logger.warning("Failed to persist paper portfolio state: %s", exc)
                return

    def _journal_trade_locked(self, trade: SimulatedTrade) -> None:
        rec = trade.to_dict()
        self.recent_trades.append(rec)
        if len(self.recent_trades) > 50:
            del self.recent_trades[:-50]
        if self.trade_log_path is None:
            return
        try:
            self.trade_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.trade_log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as exc:
            logger.warning("Failed to append paper trade journal: %s", exc)

    # ------------------------------------------------------------------
    # Valuation Helpers
    # ------------------------------------------------------------------
    def total_deployed_notional_usd(self) -> float:
        return sum(pos.notional_usd for pos in self.positions.values())

    def total_unrealized_pnl_usd(self) -> float:
        return sum(pos.unrealized_pnl_usd for pos in self.positions.values())

    def total_realized_pnl_usd(self) -> float:
        return sum(pos.realized_pnl_usd for pos in self.positions.values())

    def total_funding_pnl_usd(self) -> float:
        return sum(pos.funding_pnl_usd for pos in self.positions.values())

    def total_fees_usd(self) -> float:
        return sum(pos.fees_paid_usd for pos in self.positions.values())

    def total_equity_usd(self) -> float:
        # 1x unleveraged perp NAV = free cash + mark-to-market position value
        return self.cash_usd + self.total_deployed_notional_usd()

    # ------------------------------------------------------------------
    # Core Execution Primitives (caller holds self._lock)
    # ------------------------------------------------------------------
    def _ensure_seeded_locked(self, coin: CoinConfig, snapshot: MarketSnapshot, now_ts: float) -> SimulatedTrade | None:
        sym = coin.symbol.upper()
        if sym in self.positions:
            return None
        px = snapshot.price
        if px <= 0:
            return None
        notional = self.initial_per_coin_usd
        qty = notional / px
        slot = int(now_ts // (8 * 3600))
        pos = PerpPosition(
            symbol=sym,
            binance_symbol=coin.binance_symbol,
            qty=qty,
            avg_entry_price=px,
            last_price=px,
            peak_price=px,
            last_funding_slot=slot,
            seeded=True,
        )
        self.positions[sym] = pos
        self.initial_equity_usd += notional
        trade = SimulatedTrade(
            timestamp_iso=snapshot.timestamp.isoformat(),
            symbol=sym,
            action="SEED_OPEN",
            price=px,
            qty=qty,
            notional_usd=round(notional, 2),
            fee_usd=0.0,
            realized_pnl_usd=0.0,
            reason_zh=f"初始1x多单底仓建仓（${notional:,.0f}，与现货等价且链上不可见）",
            nav_after_usd=round(self.total_equity_usd(), 2),
            cash_after_usd=round(self.cash_usd, 2),
        )
        self._journal_trade_locked(trade)
        return trade

    def _accrue_funding_locked(self, pos: PerpPosition, snapshot: MarketSnapshot, now_ts: float) -> None:
        if pos.qty <= 0 or snapshot.funding_rate is None:
            return
        slot = int(now_ts // (8 * 3600))
        if pos.last_funding_slot == 0:
            pos.last_funding_slot = slot
            return
        if slot <= pos.last_funding_slot:
            return
        # Cap missed slots to 3 (24h) on long offline gaps so funding stays realistic
        intervals = min(3, slot - pos.last_funding_slot)
        pos.last_funding_slot = slot
        px = snapshot.price if snapshot.price > 0 else pos.last_price
        notional = pos.qty * px
        # Positive funding rate => longs pay; negative funding rate => longs receive
        cashflow = -(notional * snapshot.funding_rate * intervals)
        pos.funding_pnl_usd += cashflow
        self.cash_usd += cashflow

    def _execute_buy_locked(
        self,
        pos: PerpPosition,
        *,
        price: float,
        notional_usd: float,
        action: str,
        is_maker: bool,
        reason_zh: str,
        ts_iso: str,
        now_ts: float,
    ) -> SimulatedTrade | None:
        if price <= 0 or notional_usd < 1_000.0:
            return None
        room = max(0.0, self.max_cost_per_coin_usd - pos.cost_basis_usd)
        spend = min(notional_usd, room, self.cash_usd * 0.995)
        if spend < 1_000.0:
            return None

        fee_rate = self.maker_fee_rate if is_maker else self.taker_fee_rate
        fee = spend * fee_rate
        if spend + fee > self.cash_usd:
            spend = self.cash_usd / (1.0 + fee_rate)
            fee = spend * fee_rate
        add_qty = spend / price
        new_qty = pos.qty + add_qty
        if new_qty <= 0:
            return None

        pos.avg_entry_price = (pos.cost_basis_usd + spend) / new_qty
        pos.qty = new_qty
        pos.last_price = price
        if pos.peak_price <= 0 or price > pos.peak_price:
            pos.peak_price = price
        pos.fees_paid_usd += fee
        pos.last_add_ts = now_ts
        self.cash_usd -= (spend + fee)

        trade = SimulatedTrade(
            timestamp_iso=ts_iso,
            symbol=pos.symbol,
            action=action,
            price=price,
            qty=add_qty,
            notional_usd=round(spend, 2),
            fee_usd=round(fee, 2),
            realized_pnl_usd=0.0,
            reason_zh=reason_zh,
            nav_after_usd=round(self.total_equity_usd(), 2),
            cash_after_usd=round(self.cash_usd, 2),
        )
        self._journal_trade_locked(trade)
        return trade

    def _execute_sell_locked(
        self,
        pos: PerpPosition,
        *,
        price: float,
        fraction: float,
        action: str,
        reason_zh: str,
        ts_iso: str,
        now_ts: float,
    ) -> SimulatedTrade | None:
        if price <= 0 or pos.qty <= 0 or fraction <= 0:
            return None
        frac = min(1.0, max(0.0, fraction))
        sell_qty = pos.qty * frac
        remaining_notional = max(0.0, pos.qty - sell_qty) * price
        # Cleanly close residual dust stubs (< $2,500) rather than leaving zombie positions
        if frac < 1.0 and remaining_notional < 2_500.0:
            sell_qty = pos.qty
            frac = 1.0
        notional = sell_qty * price
        if notional < 500.0 and frac < 0.99:
            return None

        fee = notional * self.taker_fee_rate
        cost_closed = sell_qty * pos.avg_entry_price
        realized = notional - cost_closed - fee

        pos.qty = max(0.0, pos.qty - sell_qty)
        if pos.qty < 1e-12:
            pos.qty = 0.0
            pos.avg_entry_price = 0.0
            pos.peak_price = 0.0
            pos.trail_t1_done = False
            pos.trail_t2_done = False
        pos.last_price = price
        pos.realized_pnl_usd += realized
        pos.fees_paid_usd += fee
        pos.last_trim_ts = now_ts
        self.cash_usd += (notional - fee)

        trade = SimulatedTrade(
            timestamp_iso=ts_iso,
            symbol=pos.symbol,
            action=action,
            price=price,
            qty=sell_qty,
            notional_usd=round(notional, 2),
            fee_usd=round(fee, 2),
            realized_pnl_usd=round(realized, 2),
            reason_zh=reason_zh,
            nav_after_usd=round(self.total_equity_usd(), 2),
            cash_after_usd=round(self.cash_usd, 2),
        )
        self._journal_trade_locked(trade)
        return trade

    def _cancel_orders_for_symbol_locked(self, symbol: str) -> int:
        before = len(self.open_orders)
        self.open_orders = [o for o in self.open_orders if o.symbol != symbol]
        return before - len(self.open_orders)

    def _place_pullback_ladder_locked(
        self,
        pos: PerpPosition,
        *,
        entry_plan: dict[str, Any],
        stage: str,
        conf: int,
        now_ts: float,
    ) -> None:
        """Replace resting pullback maker bids for ``pos.symbol`` from EntryPlan."""
        self._cancel_orders_for_symbol_locked(pos.symbol)
        expires = now_ts + 24 * 3600.0
        z_hi = entry_plan.get("buy_zone_high")
        z_lo = entry_plan.get("buy_zone_low")
        deep = entry_plan.get("deep_retest_price")

        specs: list[tuple[str, float | None, float]] = (
            [
                ("pullback_high", z_hi, 35_000.0),
                ("pullback_low", z_lo, 25_000.0),
                ("deep_retest", deep, 20_000.0),
            ]
            if stage == "PRE_LIFTOFF"
            else [
                ("pullback_high", z_hi, 40_000.0),
                ("pullback_low", z_lo, 30_000.0),
                ("deep_retest", deep, 20_000.0),
            ]
        )
        for tag, px_raw, amt in specs:
            if px_raw is None:
                continue
            px = float(px_raw)
            if px <= 0 or (pos.last_price > 0 and px >= pos.last_price * 1.002):
                continue
            self._order_seq += 1
            self.open_orders.append(
                RestingLimitOrder(
                    order_id=f"SIM-{self._order_seq:04d}",
                    symbol=pos.symbol,
                    limit_price=px,
                    notional_usd=amt,
                    tag=tag,
                    created_ts=now_ts,
                    expires_ts=expires,
                    reason_zh=f"{stage}({conf}%)回踩挂单[{tag}]",
                )
            )

    def _process_resting_orders_locked(
        self,
        pos: PerpPosition,
        snapshot: MarketSnapshot,
        *,
        vetoed: bool,
        now_ts: float,
    ) -> list[SimulatedTrade]:
        if vetoed:
            self._cancel_orders_for_symbol_locked(pos.symbol)
            return []

        trades: list[SimulatedTrade] = []
        remaining: list[RestingLimitOrder] = []
        px = snapshot.price
        for order in self.open_orders:
            if order.symbol != pos.symbol:
                remaining.append(order)
                continue
            if now_ts >= order.expires_ts:
                continue
            if px > 0 and px <= order.limit_price:
                t = self._execute_buy_locked(
                    pos,
                    price=order.limit_price,
                    notional_usd=order.notional_usd,
                    action="ADD_LIMIT",
                    is_maker=True,
                    reason_zh=f"限价回踩成交：{order.reason_zh} @ ${order.limit_price:.6g}",
                    ts_iso=snapshot.timestamp.isoformat(),
                    now_ts=now_ts,
                )
                if t is not None:
                    trades.append(t)
                continue
            remaining.append(order)
        self.open_orders = remaining
        return trades

    # ------------------------------------------------------------------
    # Public Per-Tick Evaluation Entrypoint
    # ------------------------------------------------------------------
    def on_snapshot(
        self,
        coin: CoinConfig,
        snapshot: MarketSnapshot,
        event: TriggerEvent | None = None,
    ) -> list[SimulatedTrade]:
        """Process one 60s coin snapshot and optional TriggerEvent."""
        if snapshot.price <= 0:
            return []
        now_ts = snapshot.timestamp.timestamp()
        ts_iso = snapshot.timestamp.isoformat()
        emitted: list[SimulatedTrade] = []

        with self._lock:
            seed_trade = self._ensure_seeded_locked(coin, snapshot, now_ts)
            if seed_trade is not None:
                emitted.append(seed_trade)

            pos = self.positions[coin.symbol.upper()]
            pos.last_price = snapshot.price
            if pos.qty > 0 and snapshot.price > pos.peak_price:
                pos.peak_price = snapshot.price

            # 1) Settle 8-hour perpetual funding rate carry
            prev_funding = pos.funding_pnl_usd
            self._accrue_funding_locked(pos, snapshot, now_ts)
            funding_changed = pos.funding_pnl_usd != prev_funding

            # Extract Layer 1 risk, launch, cross-exchange, on-chain & microstructure signals
            risk = (
                (event.extra_context.get("risk_assessment") if event else None)
                or snapshot.extra_signals.get("risk_assessment")
                or {}
            )
            launch = (
                (event.extra_context.get("launch_assessment") if event else None)
                or snapshot.extra_signals.get("launch_assessment")
                or {}
            )
            cx = snapshot.extra_signals.get("cross_exchange_spot") or {}
            oc = snapshot.extra_signals.get("onchain_flow") or {}
            ms = snapshot.extra_signals.get("microstructure") or {}
            hit_rules = {h.rule_name for h in (event.anomalies if event else ())}

            adaptive = compute_adaptive_thresholds(snapshot, coin)
            risk_tier = str(risk.get("tier") or "P2").upper()
            risk_score = int(risk.get("score") or 0)
            cx_prem = float(cx.get("effective_premium_pct") or 0.0) if isinstance(cx, dict) else 0.0
            oc_r1_usd = float(oc.get("realized_1h_usd", oc.get("cex_inflow_usd") or 0.0)) if isinstance(oc, dict) else 0.0
            strong_outflow = (
                snapshot.smart_money_net_1h_usd is not None
                and snapshot.smart_money_net_1h_usd <= -adaptive.sm_outflow_1h_usd * 0.5
            )
            defer_trail = (
                risk.get("trend_supported") and not strong_outflow
                and pos.drawdown_from_peak_pct > -self.max_trail_drawdown_pct
            )
            trail_two = (
                pos.peak_gain_pct >= 120 and pos.drawdown_from_peak_pct <= -28
                and not pos.trail_t2_done and not defer_trail
            )
            trail_one = (
                pos.peak_gain_pct >= 60 and pos.drawdown_from_peak_pct <= -22
                and not pos.trail_t1_done and not pos.trail_t2_done and not defer_trail
                and (risk_score >= 2 or strong_outflow or ms.get("regime_4h") == "bearish"
                     or ms.get("bar15m_classification") == "solid_breakdown"
                     or pos.drawdown_from_peak_pct <= -self.max_trail_drawdown_pct)
            )
            launch_vetoed = bool(
                risk_tier in {"P0", "P1"} or trail_one or trail_two
                or launch.get("vetoed")
                or cx_prem >= 4.0
                or oc_r1_usd >= adaptive.onchain_1h_severe_usd
            )

            # 2) Fill or cancel resting pullback limit orders
            emitted.extend(
                self._process_resting_orders_locked(pos, snapshot, vetoed=launch_vetoed, now_ts=now_ts)
            )

            # --------------------------------------------------------------
            # 3) EXIT / PROFIT-PROTECTION LOGIC (Takes strict precedence!)
            # --------------------------------------------------------------
            if pos.qty > 0:
                # 3a) P0 Critical Exit Risk -> immediate escape on hard dump; 4h cooldown on defensive 50% trim
                if risk_tier == "P0":
                    is_hard_dump = (
                        risk.get("hard_exit")
                        or "cross_exchange_spot_dump" in hit_rules
                        or risk_score >= 8
                        or cx_prem >= 8.0
                    )
                    min_p0_cd = 600.0 if is_hard_dump else (4 * 3600.0)
                    if is_hard_dump or now_ts - pos.last_p0_ts >= min_p0_cd:
                        self._cancel_orders_for_symbol_locked(pos.symbol)
                        if is_hard_dump:
                            frac, act = 1.0, "EXIT"
                        elif pos.unrealized_pnl_pct >= 10.0:
                            frac, act = 0.85, "EXIT"
                        else:
                            frac, act = 0.50, "TRIM"
                        t = self._execute_sell_locked(
                            pos,
                            price=snapshot.price,
                            fraction=frac,
                            action=act,
                            reason_zh=f"P0逃顶高危({risk_score}分)：{risk.get('summary_zh', '多维高危信号共振')}",
                            ts_iso=ts_iso,
                            now_ts=now_ts,
                        )
                        if t is not None:
                            if trail_one or trail_two:
                                pos.trail_t1_done = True
                            if trail_two and frac >= 0.80:
                                pos.trail_t2_done = True
                            pos.last_p0_ts = now_ts
                            emitted.append(t)

                # 3b) Trailing High-Water-Mark Profit Lock (never round-trip a big winner!)
                elif trail_two:
                    self._cancel_orders_for_symbol_locked(pos.symbol)
                    t = self._execute_sell_locked(
                        pos,
                        price=snapshot.price,
                        fraction=0.80,
                        action="EXIT",
                        reason_zh=(
                            f"移动止盈二档保护：曾最高浮盈+{pos.peak_gain_pct:.0f}%，现自高点回撤"
                            f"{pos.drawdown_from_peak_pct:.1f}%，减仓80%"
                        ),
                        ts_iso=ts_iso,
                        now_ts=now_ts,
                    )
                    if t is not None:
                        pos.trail_t2_done = True
                        pos.trail_t1_done = True
                        emitted.append(t)
                elif trail_one:
                    self._cancel_orders_for_symbol_locked(pos.symbol)
                    t = self._execute_sell_locked(
                        pos,
                        price=snapshot.price,
                        fraction=0.50,
                        action="TRIM",
                        reason_zh=(
                            f"移动止盈一档保护：曾最高浮盈+{pos.peak_gain_pct:.0f}%，现回撤"
                            f"{pos.drawdown_from_peak_pct:.1f}%且盘面转弱，减仓50%"
                        ),
                        ts_iso=ts_iso,
                        now_ts=now_ts,
                    )
                    if t is not None:
                        pos.trail_t1_done = True
                        emitted.append(t)

                # 3c) P1 Pivot Warning while meaningfully in profit -> harvest 30%
                elif (
                    risk_tier == "P1"
                    and (now_ts - pos.last_trim_ts) >= 4 * 3600.0
                    and (
                        pos.unrealized_pnl_pct >= 25.0
                        or (pos.unrealized_pnl_pct >= 15.0 and oc_r1_usd >= adaptive.onchain_1h_severe_usd)
                    )
                ):
                    self._cancel_orders_for_symbol_locked(pos.symbol)
                    t = self._execute_sell_locked(
                        pos,
                        price=snapshot.price,
                        fraction=0.30,
                        action="TRIM",
                        reason_zh=f"P1拐点止盈30%（浮盈{pos.unrealized_pnl_pct:+.1f}%，风险{risk_score}分：{risk.get('summary_zh', '')}）",
                        ts_iso=ts_iso,
                        now_ts=now_ts,
                    )
                    if t is not None:
                        emitted.append(t)

                # 3d) Cycle Milestone Profit Harvesting (scale out 20% into liquidity at >= +50% gain)
                elif (
                    (hit_rules & {"milestone_cycle_multiple", "milestone_90d_high"})
                    and pos.unrealized_pnl_pct >= 50.0
                    and (now_ts - pos.last_milestone_trim_ts) >= 24 * 3600.0
                ):
                    pos.last_milestone_trim_ts = now_ts
                    t = self._execute_sell_locked(
                        pos,
                        price=snapshot.price,
                        fraction=0.20,
                        action="TRIM",
                        reason_zh=f"触达阶段里程碑，分批止盈20%（当前浮盈{pos.unrealized_pnl_pct:+.1f}%）",
                        ts_iso=ts_iso,
                        now_ts=now_ts,
                    )
                    if t is not None:
                        emitted.append(t)

                # 3e) Single-Coin Portfolio Concentration Rebalance (e.g. microcap 10x -> midcap)
                # Prevents one surging position from exceeding 25% of total NAV and compounding 8h funding bleed.
                elif self.max_single_coin_nav_pct > 0 and pos.unrealized_pnl_pct >= 80.0:
                    nav_now = self.total_equity_usd()
                    weight_pct = (pos.notional_usd / nav_now * 100.0) if nav_now > 0 else 0.0
                    if (
                        weight_pct >= self.max_single_coin_nav_pct
                        and (now_ts - pos.last_concentration_trim_ts) >= 24 * 3600.0
                    ):
                        pos.last_concentration_trim_ts = now_ts
                        t = self._execute_sell_locked(
                            pos,
                            price=snapshot.price,
                            fraction=0.25,
                            action="TRIM",
                            reason_zh=(
                                f"单币仓位占比达总净值{weight_pct:.1f}%（浮盈{pos.unrealized_pnl_pct:+.0f}%），"
                                "按风控上限自动止盈再平衡25%"
                            ),
                            ts_iso=ts_iso,
                            now_ts=now_ts,
                        )
                        if t is not None:
                            emitted.append(t)

            # --------------------------------------------------------------
            # 4) SCALE-IN / ADD LOGIC (Deploy $600k cash on high-conf liftoffs)
            # --------------------------------------------------------------
            if not launch_vetoed and not any(t.action in {"EXIT", "TRIM"} for t in emitted):
                l_stage = str(launch.get("stage") or "NONE")
                l_conf = int(launch.get("confidence_pct", launch.get("score") or 0))
                l_ep = launch.get("entry_plan") if isinstance(launch.get("entry_plan"), dict) else None

                # 4a) Reload base if previously escaped down to < $10k and a fresh Wave 2 liftoff starts!
                if (
                    pos.notional_usd < 10_000.0
                    and l_stage in {"PRE_LIFTOFF", "IGNITION"}
                    and l_conf >= 70
                    and (now_ts - pos.last_add_ts) >= 4 * 3600.0
                ):
                    t = self._execute_buy_locked(
                        pos,
                        price=snapshot.price,
                        notional_usd=self.initial_per_coin_usd,
                        action="ADD_MARKET",
                        is_maker=False,
                        reason_zh=f"二波重启回补底仓：{l_stage} 置信度{l_conf}%",
                        ts_iso=ts_iso,
                        now_ts=now_ts,
                    )
                    if t is not None:
                        emitted.append(t)
                    if l_ep:
                        self._place_pullback_ladder_locked(pos, entry_plan=l_ep, stage=l_stage, conf=l_conf, now_ts=now_ts)

                # 4b) PRE_LIFTOFF (70-84%): immediate $20k probe + resting pullback ladder
                elif (
                    "launch_pre_liftoff" in hit_rules
                    and l_stage == "PRE_LIFTOFF"
                    and (now_ts - pos.last_add_ts) >= 6 * 3600.0
                ):
                    t = self._execute_buy_locked(
                        pos,
                        price=snapshot.price,
                        notional_usd=20_000.0,
                        action="ADD_MARKET",
                        is_maker=False,
                        reason_zh=f"首枪突破试探加仓（置信度{l_conf}%，同步挂回踩主仓限价单）",
                        ts_iso=ts_iso,
                        now_ts=now_ts,
                    )
                    if t is not None:
                        emitted.append(t)
                    if l_ep:
                        self._place_pullback_ladder_locked(pos, entry_plan=l_ep, stage=l_stage, conf=l_conf, now_ts=now_ts)

                # 4c) IGNITION (85-100%): do NOT chase vertical spikes; modest probe only if <= +12% above bar4h_open + full pullback ladder
                elif (
                    "launch_ignition" in hit_rules
                    and l_stage == "IGNITION"
                    and (now_ts - pos.last_add_ts) >= 6 * 3600.0
                ):
                    bar_o = float(ms.get("bar4h_open") or 0.0) if isinstance(ms, dict) else 0.0
                    not_overextended = (bar_o <= 0) or (snapshot.price <= bar_o * 1.12)
                    if not_overextended and pos.cost_basis_usd <= self.initial_per_coin_usd * 1.3:
                        t = self._execute_buy_locked(
                            pos,
                            price=snapshot.price,
                            notional_usd=15_000.0,
                            action="ADD_MARKET",
                            is_maker=False,
                            reason_zh=f"主升点火轻仓跟进（置信度{l_conf}%，主仓挂回踩限价单不追高）",
                            ts_iso=ts_iso,
                            now_ts=now_ts,
                        )
                        if t is not None:
                            emitted.append(t)
                    if l_ep:
                        self._place_pullback_ladder_locked(pos, entry_plan=l_ep, stage=l_stage, conf=l_conf, now_ts=now_ts)

                # 4d) Short Cost Breakout (clean P2 + constructive trend confirmation — never catch falling knives)
                elif (
                    "short_cost_breakout" in hit_rules
                    and risk_tier == "P2"
                    and pos.cost_basis_usd < 150_000.0
                    and (now_ts - pos.last_add_ts) >= 12 * 3600.0
                    and (
                        l_conf >= 50
                        or (
                            str(ms.get("regime_4h") or "") == "bullish"
                            and float(ms.get("bar4h_change_pct") or 0.0) > 0.0
                            and (snapshot.smart_money_net_1h_usd is None or snapshot.smart_money_net_1h_usd > 0.0)
                        )
                    )
                ):
                    t = self._execute_buy_locked(
                        pos,
                        price=snapshot.price,
                        notional_usd=20_000.0,
                        action="ADD_MARKET",
                        is_maker=False,
                        reason_zh="放量打穿巨鲸空头均价线（顺势确认），右侧加仓$2万",
                        ts_iso=ts_iso,
                        now_ts=now_ts,
                    )
                    if t is not None:
                        emitted.append(t)

            self._save_state_locked(force=bool(emitted or funding_changed))

        # Invoke optional trade notification callback outside the state lock
        if self.on_trade is not None:
            for tr in emitted:
                if tr.action != "SEED_OPEN":
                    try:
                        self.on_trade(tr)
                    except Exception:
                        logger.exception("Paper trade callback failed for %s", tr.symbol)

        return emitted

    # ------------------------------------------------------------------
    # Human-Readable Telegram Portfolio Report (/sim)
    # ------------------------------------------------------------------
    def format_telegram_report(self) -> str:
        """Render a concise Chinese live report of the 1x-perp simulated book."""
        with self._lock:
            nav = self.total_equity_usd()
            init_eq = max(self.initial_equity_usd, 1.0)
            total_pnl = nav - init_eq
            total_pnl_pct = total_pnl / init_eq * 100.0
            deployed = self.total_deployed_notional_usd()
            unreal = self.total_unrealized_pnl_usd()
            realized = self.total_realized_pnl_usd()
            funding = self.total_funding_pnl_usd()
            fees = self.total_fees_usd()

            started_bj = datetime.fromisoformat(self.started_at_iso).astimezone(_TZ_BEIJING).strftime("%m-%d %H:%M")
            lines = [
                f"💼 【1x 永续模拟实盘账本】（起始 {started_bj} BJ）",
                f"• 总净值 (NAV)：${nav:,.0f}（{total_pnl:+,.0f}U / {total_pnl_pct:+.2f}%）",
                f"• 在仓市值：${deployed:,.0f} ｜ 可用现金：${self.cash_usd:,.0f}",
                f"• 浮盈亏：{unreal:+,.0f}U ｜ 已实现：{realized:+,.0f}U ｜ 资费净额：{funding:+,.0f}U ｜ 手续费：-${fees:,.0f}",
                "",
                "📊 各币种持仓（按浮盈%排序）：",
            ]

            sorted_pos = sorted(
                self.positions.values(),
                key=lambda p: p.unrealized_pnl_pct if p.qty > 0 else -9999.0,
                reverse=True,
            )
            bleed_warnings: list[str] = []
            for p in sorted_pos:
                if p.qty <= 0:
                    lines.append(
                        f"• {p.symbol}：已空仓（已实现 {p.realized_pnl_usd:+,.0f}U｜资费 {p.funding_pnl_usd:+,.0f}U）"
                    )
                    continue
                icon = "🟢" if p.unrealized_pnl_pct >= 5 else ("🔴" if p.unrealized_pnl_pct <= -5 else "⚪")
                f_tag = f"｜资费{p.funding_pnl_usd:+,.0f}U" if abs(p.funding_pnl_usd) >= 10 else ""
                pk_tag = f"｜高点+{p.peak_gain_pct:.0f}%" if p.peak_gain_pct >= 20 else ""
                lines.append(
                    f"• {icon} {p.symbol}：${p.notional_usd/1e4:.2f}万U（均价${p.avg_entry_price:.6g}→${p.last_price:.6g}，"
                    f"{p.unrealized_pnl_pct:+.1f}%/{p.unrealized_pnl_usd:+,.0f}U{f_tag}{pk_tag}）"
                )
                if p.funding_pnl_usd <= -1_500.0 and abs(p.unrealized_pnl_pct) < 10.0:
                    bleed_warnings.append(f"{p.symbol}(资费已扣{p.funding_pnl_usd:,.0f}U)")

            if bleed_warnings:
                lines.append(f"\n⚠️ 资费失血提示（横盘高正费）：{', '.join(bleed_warnings)}")

            if self.open_orders:
                lines.append(f"\n📌 当前挂单（回踩限价单 {len(self.open_orders)} 笔）：")
                for o in self.open_orders[:6]:
                    lines.append(f"• {o.symbol} 限价 ${o.limit_price:.6g} 买 ${o.notional_usd/1e4:.1f}万U（{o.reason_zh}）")

            real_trades = [t for t in self.recent_trades if t.get("action") != "SEED_OPEN"]
            if real_trades:
                lines.append("\n🧾 最近 5 笔调仓记录：")
                for t in real_trades[-5:][::-1]:
                    dt_bj = datetime.fromisoformat(t["timestamp_iso"]).astimezone(_TZ_BEIJING).strftime("%m-%d %H:%M")
                    pnl_s = f"｜实现{t['realized_pnl_usd']:+,.0f}U" if t.get("realized_pnl_usd") else ""
                    lines.append(
                        f"• [{dt_bj}] {t['symbol']} {t['action']} ${t['notional_usd']:,.0f} @ ${t['price']:.6g}{pnl_s} — {t['reason_zh']}"
                    )
            else:
                lines.append("\n🧾 调仓记录：已全部建立初始 $5万/币 1x 多单底仓，静待高置信起飞加仓或逃顶信号。")

            return "\n".join(lines)
