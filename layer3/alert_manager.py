"""Layer 3 alert manager: dual-layer gate, 30-min cooldown, audit logging."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

_TZ_BEIJING = timezone(timedelta(hours=8))

from config.settings import Layer3Config
from layer3.cooldown import CooldownManager
from layer3.imessage import AlertChannel, IMessagePlaceholderChannel
from utils.models import AlertDecision, Layer2Judgment, TriggerEvent, utc_now

logger = logging.getLogger(__name__)


class Layer3AlertManager:
    """Evaluates final alert eligibility and dispatches high-value alerts.

    Strict invariant:
    An alert can ONLY be sent when BOTH:
      1. Layer 1 produced a valid anomaly ``TriggerEvent`` (``event.has_anomalies``)
      2. Layer 2 produced a positive ``Layer2Judgment`` (``judgment.passed``)
      3. The coin is NOT inside its per-coin cooldown window (default 30 min)
    """

    def __init__(
        self,
        config: Layer3Config,
        *,
        cooldown_manager: CooldownManager | None = None,
        channel: AlertChannel | None = None,
        dry_run: bool = False,
        record_cooldown_in_dry_run: bool = True,
        now_fn: Callable[[], datetime] = utc_now,
    ) -> None:
        self.config = config
        self.dry_run = dry_run
        self.record_cooldown_in_dry_run = record_cooldown_in_dry_run
        self._now_fn = now_fn
        self.cooldown = cooldown_manager or CooldownManager(
            cooldown_minutes=config.cooldown_minutes,
            state_path=None if dry_run else config.cooldown_state_path,
            now_fn=now_fn,
        )
        self.channel = channel or IMessagePlaceholderChannel(config)
        self.decision_log_path: Path | None = config.decision_log_path

    def cooldown_key_and_minutes(self, symbol: str, priority: str) -> tuple[str, int]:
        """Return the cooldown storage key and window (minutes) for a given tier.

        P0 and P1 use separate keys so high-urgency risk alerts penetrate an
        active P2 cooldown without losing per-tier anti-spam protection.
        """
        sym = symbol.upper()
        tier = (priority or "P2").upper()
        if tier == "P0":
            return f"{sym}:P0", self.config.p0_cooldown_minutes
        if tier == "P1":
            return f"{sym}:P1", self.config.p1_cooldown_minutes
        return sym, self.config.cooldown_minutes

    def is_in_cooldown_for_event(self, event: TriggerEvent) -> tuple[bool, float, int]:
        """Check whether the event's tier bucket is currently in cooldown."""
        key, cd_min = self.cooldown_key_and_minutes(event.symbol, event.priority)
        remaining = self.cooldown.remaining_seconds(key, cooldown_minutes=cd_min)
        return remaining > 0.0, remaining, cd_min

    def is_quiet_hours(self, now: datetime | None = None) -> bool:
        """Return True if Beijing Time (UTC+8) is inside the configured quiet window."""
        if not self.config.quiet_hours_enabled:
            return False
        bj_now = (now or self._now_fn()).astimezone(_TZ_BEIJING)
        hour = bj_now.hour
        start = self.config.quiet_hours_start_bj % 24
        end = self.config.quiet_hours_end_bj % 24
        if start == end:
            return False
        if start < end:
            return start <= hour < end
        return hour >= start or hour < end

    def is_blocked_by_quiet_hours(self, priority: str, now: datetime | None = None) -> bool:
        """During Beijing quiet hours (default 00:00-09:00), ONLY P0 alerts push."""
        if (priority or "P2").upper() == "P0":
            return False
        return self.is_quiet_hours(now=now)

    @staticmethod
    def _plain_chinese_anomaly(hit) -> str:
        """Translate a technical Layer 1 anomaly into short, jargon-free Chinese."""
        rule = hit.rule_name
        val = hit.current_value
        meta = hit.metadata or {}

        if rule == "price_change" and val is not None:
            word = "急涨" if val > 0 else "急跌"
            return f"1分钟{word}{abs(val):.1f}%"
        if rule == "volume_spike" and val is not None:
            return f"合约1m成交放大{val:.1f}倍"
        if rule == "open_interest_spike" and val is not None:
            word = "涌入" if val > 0 else "撤出"
            return f"大资金突然{word}{abs(val):.1f}%"
        if rule == "long_short_ratio":
            cond = meta.get("condition", "")
            if cond == "crossed_extreme_high":
                return "散户突然扎堆看涨"
            if cond == "crossed_extreme_low":
                return "散户突然扎堆看跌"
            return "市场押注方向骤变"
        if rule == "smart_money_proxy":
            proxy = meta.get("proxy", "")
            if proxy == "taker_imbalance":
                side = meta.get("side", "")
                return "大额买盘突然涌入" if side == "buy" else "大额抛盘突然砸出"
            if val is not None:
                return "大户动向突然转向看涨" if val > 0 else "大户动向突然转向看跌"
            return "大户动向明显异动"
        if rule == "onchain_cex_inflow":
            pct = meta.get("supply_pct", 0.0)
            usd = meta.get("usd", 0.0)
            return f"链上大额充进交易所({pct:.2f}%, 约{Layer3AlertManager._fmt_usd(usd)})"
        if rule == "onchain_cex_outflow":
            pct = meta.get("supply_pct", 0.0)
            usd = meta.get("usd", 0.0)
            return f"链上大额提离交易所({pct:.2f}%, 约{Layer3AlertManager._fmt_usd(usd)})"
        if rule == "onchain_split":
            n = int(meta.get("recipients", 0))
            pct = meta.get("supply_pct", 0.0)
            return f"链上大户打散转出到{n}个地址({pct:.2f}%)"
        if rule == "onchain_large_transfer":
            pct = meta.get("supply_pct", 0.0)
            usd = meta.get("usd", 0.0)
            return f"链上大额筹码异动({pct:.2f}%, 约{Layer3AlertManager._fmt_usd(usd)})"
        if rule == "risk_critical":
            score = meta.get("score", "?")
            return f"多维高危派发/砸盘信号共振(风险分{score})"
        if rule == "risk_pivot_warning":
            score = meta.get("score", "?")
            return f"潜在顶部拐点风险抬头(风险分{score})"
        return "出现异常波动"

    @staticmethod
    def _fmt_wan_coins(qty: float | None) -> str:
        if qty is None:
            return "不可用"
        return f"{qty / 10_000.0:,.2f}万枚"

    @staticmethod
    def _fmt_usd(usd: float | None) -> str:
        if usd is None:
            return "不可用"
        abs_u = abs(usd)
        sign = "-" if usd < 0 else ""
        if abs_u >= 10_000.0:
            return f"{sign}{abs_u / 10_000.0:,.2f}万U"
        return f"{sign}{abs_u:,.0f}U"

    @staticmethod
    def _fmt_side_line(
        label: str,
        qty: float | None,
        prev_qty: float | None,
        ref_price: float,
    ) -> str:
        if qty is None:
            return f"▸ {label}：不可用"
        notional = qty * ref_price if ref_price > 0 else None
        base = f"{Layer3AlertManager._fmt_wan_coins(qty)}（约{Layer3AlertManager._fmt_usd(notional)}）"
        if prev_qty is None or prev_qty <= 0:
            return f"▸ {label}：{base}｜较上轮 不可用"
        d_qty = qty - prev_qty
        d_pct = (d_qty / prev_qty) * 100.0
        d_usd = d_qty * ref_price if ref_price > 0 else None
        sign = "+" if d_qty >= 0 else ""
        d_usd_str = (
            f"{'+' if (d_usd or 0) >= 0 else ''}{Layer3AlertManager._fmt_usd(d_usd)}"
            if d_usd is not None
            else "不可用"
        )
        return (
            f"▸ {label}：{base}\n"
            f"  较上轮：{sign}{d_qty / 10_000.0:,.2f}万枚 ({d_pct:+.2f}%, 约{d_usd_str})"
        )

    @staticmethod
    def _fmt_ts_bj(ts_ms: int | None) -> str:
        if ts_ms is None:
            return "不可用"
        dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).astimezone(_TZ_BEIJING)
        return dt.strftime("%H:%M")

    def format_alert_message(self, event: TriggerEvent, judgment: Layer2Judgment) -> str:
        """Build a structured, easy-to-scan Chinese alert covering whale sample,
        liquidations, funding, OI reference, plain-language summary, and data notes."""
        snap = event.snapshot
        delta = event.extra_context.get("metrics_delta") or {}
        sentiment_map = {
            "bullish": "偏涨",
            "bearish": "偏跌",
            "neutral": "震荡",
            "unknown": "关注",
        }
        direction = sentiment_map.get(judgment.sentiment, "关注")
        fetch_bj = snap.timestamp.astimezone(_TZ_BEIJING)
        fetch_str = fetch_bj.strftime("%m-%d %H:%M:%S")
        ref_price = snap.ref_minute_price or snap.price

        # Plain-Chinese trigger summary + LLM verdict
        changes: list[str] = []
        for hit in event.anomalies:
            text = self._plain_chinese_anomaly(hit)
            if text not in changes:
                changes.append(text)
        change_str = "，".join(changes) if changes else "出现异动"
        chg24 = (
            f"（24h {snap.price_change_pct_24h:+.1f}%）"
            if snap.price_change_pct_24h is not None
            else ""
        )
        reason = judgment.reason.strip()
        if len(reason) > 60:
            reason = reason[:57].rstrip() + "..."

        # 2 & 3. Whale long/short sample
        long_line = self._fmt_side_line(
            "巨鲸多侧",
            snap.whale_long_qty,
            delta.get("prev_whale_long_qty"),
            ref_price,
        )
        short_line = self._fmt_side_line(
            "巨鲸空侧",
            snap.whale_short_qty,
            delta.get("prev_whale_short_qty"),
            ref_price,
        )

        # 4. Headcount, profitable whale share & avg entry price (+ unrealized PnL % vs current price)
        if snap.whale_long_count is not None:
            l_win_s = (
                f"({snap.whale_long_profit_count}/{snap.whale_long_count}盈)"
                if snap.whale_long_profit_count is not None
                else ""
            )
            l_cnt = f"{snap.whale_long_count}人{l_win_s}"
        else:
            l_cnt = "不可用"

        if snap.whale_short_count is not None:
            s_win_s = (
                f"({snap.whale_short_profit_count}/{snap.whale_short_count}盈)"
                if snap.whale_short_profit_count is not None
                else ""
            )
            s_cnt = f"{snap.whale_short_count}人{s_win_s}"
        else:
            s_cnt = "不可用"

        if snap.whale_long_avg_price is not None and snap.whale_long_avg_price > 0:
            l_pnl = (snap.price / snap.whale_long_avg_price - 1.0) * 100.0
            l_avg = f"{snap.whale_long_avg_price:.6g}({l_pnl:+.1f}%)"
        else:
            l_avg = "不可用"
        if snap.whale_short_avg_price is not None and snap.whale_short_avg_price > 0:
            s_pnl = (1.0 - snap.price / snap.whale_short_avg_price) * 100.0
            s_avg = f"{snap.whale_short_avg_price:.6g}({s_pnl:+.1f}%)"
        else:
            s_avg = "不可用"
        people_line = f"▸ 两侧人数/均价：多 {l_cnt}/{l_avg}｜空 {s_cnt}/{s_avg}"

        # 5. Whale L/S ratio + 1h / 24h Smart Money net flows + OI share
        if snap.smart_money_ls_ratio is not None:
            curr_whale_ls = snap.smart_money_ls_ratio
            prev_whale_ls = delta.get("prev_smart_money_ls")
        else:
            curr_whale_ls = snap.top_trader_long_short_ratio
            prev_whale_ls = delta.get("prev_top_trader_ls")

        if curr_whale_ls is not None and prev_whale_ls is not None:
            whale_ls_str = f"{prev_whale_ls:.3f} → {curr_whale_ls:.3f}"
        elif curr_whale_ls is not None:
            whale_ls_str = f"不可用 → {curr_whale_ls:.3f}"
        else:
            whale_ls_str = "不可用"
        retail_str = f"{snap.long_short_ratio:.2f}" if snap.long_short_ratio is not None else "不可用"
        taker_str = f"{snap.taker_buy_sell_ratio:.2f}" if snap.taker_buy_sell_ratio is not None else "不可用"
        ratio_line = f"▸ 巨鲸多空比：{whale_ls_str}（散户 {retail_str}｜买卖比 {taker_str}）"

        def _fmt_signed_usd(val: float | None) -> str:
            if val is None:
                return "不可用"
            prefix = "+" if val >= 0 else ""
            return f"{prefix}{self._fmt_usd(val)}"

        oi_share_note = (
            f"（多头占OI {snap.whale_long_oi_share_pct:.1f}%）"
            if snap.whale_long_oi_share_pct is not None
            else ""
        )
        sm_flow_line = (
            f"▸ 聪明钱净流：1h {_fmt_signed_usd(snap.smart_money_net_1h_usd)}｜"
            f"24h {_fmt_signed_usd(snap.smart_money_net_24h_usd)}{oi_share_note}"
        )

        # 6. Same-window liquidations (long/short USD + covered minutes)
        win_m = snap.liq_window_minutes
        cov = snap.liq_covered_minutes
        if cov is None or cov <= 0 or snap.liq_long_usd is None or snap.liq_short_usd is None:
            liq_line = f"▸ 同窗爆仓({win_m}m)：多头 不可用｜空头 不可用（有效数据 0/{win_m}分钟）"
        else:
            liq_line = (
                f"▸ 同窗爆仓({win_m}m)：多头 {self._fmt_usd(snap.liq_long_usd)}｜"
                f"空头 {self._fmt_usd(snap.liq_short_usd)}（有效 {cov}/{win_m}分钟）"
            )

        # Funding rate + active session context (16:00-24:00 Beijing = 08-16 UTC)
        if snap.funding_rate is not None:
            fr_pct = snap.funding_rate * 100.0
            fr_ann = fr_pct * 3 * 365
            next_str = ""
            if snap.next_funding_time_ms is not None:
                rem_min = max(
                    0,
                    int((snap.next_funding_time_ms / 1000.0 - snap.timestamp.timestamp()) // 60),
                )
                next_str = f"，距结算 {rem_min // 60}h{rem_min % 60:02d}m"
            funding_line = f"▸ 资金费率：{fr_pct:+.4f}%（年化 {fr_ann:+.1f}%{next_str}）"
        else:
            funding_line = "▸ 资金费率：不可用"

        # 7. Latest reference: ref 1m price, OI (coins + USD), OI fixed-window change %
        ref_px_str = f"{snap.ref_minute_price:.6g}" if snap.ref_minute_price is not None else "不可用"
        oi_usd = snap.open_interest_value or (snap.open_interest * ref_price if ref_price > 0 else None)
        oi_win_chg = delta.get("oi_window_change_pct")
        oi_win_m = delta.get("oi_window_minutes")
        oi_chg_str = (
            f"较{oi_win_m}m前 {oi_win_chg:+.2f}%"
            if oi_win_chg is not None and oi_win_m is not None
            else "较窗口前 不可用"
        )
        ref_line = (
            f"▸ 最新参照：参考1m价 {ref_px_str}｜OI {self._fmt_wan_coins(snap.open_interest)}"
            f"（约{self._fmt_usd(oi_usd)}，{oi_chg_str}）"
        )

        # Active session hint (based on historical session volume profile: 16:00-24:00 UTC+8)
        bj_hour = fetch_bj.hour
        session_tag = "高活跃时段(16-24点)" if 16 <= bj_hour < 24 else "常规时段"

        # 8. Methodology & interface time tags
        ts_1m = self._fmt_ts_bj(snap.ref_minute_ts_ms)
        ts_whale = self._fmt_ts_bj(snap.smart_money_update_ts_ms or snap.top_position_ts_ms)
        if snap.whale_sample_mode == "binance_smart_money":
            qty_note = "Qty按枚数假设(币安聪明钱巨鲸样本)"
            whale_ts_lbl = f"聪明钱={ts_whale}"
        else:
            qty_note = "Qty按枚数假设(大户持仓比×OI估算)"
            whale_ts_lbl = f"大户={ts_whale}"
        footnote = (
            f"※ 口径：{qty_note}｜接口标签 1m={ts_1m}/{whale_ts_lbl}｜"
            f"爆仓为WS部分覆盖｜{session_tag}"
        )

        # Optional on-chain flow summary line when present on the snapshot
        onchain_sig = snap.extra_signals.get("onchain_flow")
        onchain_line: str | None = None
        if isinstance(onchain_sig, dict) and onchain_sig:
            oc_parts: list[str] = []
            if float(onchain_sig.get("cex_inflow_usd") or 0) > 0:
                oc_parts.append(
                    f"充交易所 {onchain_sig.get('cex_inflow_pct')}% (约{self._fmt_usd(onchain_sig.get('cex_inflow_usd'))})"
                )
            if float(onchain_sig.get("cex_outflow_usd") or 0) > 0:
                oc_parts.append(
                    f"提交易所 {onchain_sig.get('cex_outflow_pct')}% (约{self._fmt_usd(onchain_sig.get('cex_outflow_usd'))})"
                )
            if int(onchain_sig.get("max_split_recipients") or 0) >= 3:
                oc_parts.append(f"打散至{onchain_sig.get('max_split_recipients')}地址")
            if not oc_parts and onchain_sig.get("large_transfers"):
                top = onchain_sig["large_transfers"][0]
                oc_parts.append(
                    f"大额转出 {top.get('supply_pct')}% (约{self._fmt_usd(top.get('est_usd'))})"
                )
            if oc_parts:
                onchain_line = f"▸ 链上资金({str(onchain_sig.get('chain','')).upper()})：" + "｜".join(oc_parts)

        tier = (event.priority or "P2").upper()
        risk = event.extra_context.get("risk_assessment") or {}
        if tier == "P0":
            header = f"【🚨 {event.symbol} 高危·疑似派发砸盘】"
        elif tier == "P1":
            header = f"【⚠️ {event.symbol} 拐点警惕·{direction}】"
        else:
            header = f"【{event.symbol} 异动·{direction}】"

        lines = [
            header,
            f"最新价：{snap.price:.6g}{chg24}｜抓取：{fetch_str}",
        ]
        if tier in {"P0", "P1"} and isinstance(risk, dict) and risk.get("score") is not None:
            lines.append(f"▸ 风险等级：{tier}（综合风险分 {risk.get('score')}）")
            risk_summary = str(risk.get("summary_zh") or "").strip()
            if risk_summary:
                lines.append(f"▸ 风险证据：{risk_summary}")
        lines.extend(
            [
                f"一句话：{reason}",
                f"触发：{change_str}",
                long_line,
                short_line,
                people_line,
                ratio_line,
                sm_flow_line,
                liq_line,
                funding_line,
                ref_line,
            ]
        )
        if onchain_line:
            lines.append(onchain_line)
        lines.append(footnote)
        return "\n".join(lines)

    def _log_decision(
        self,
        event: TriggerEvent,
        judgment: Layer2Judgment | None,
        decision: AlertDecision,
    ) -> None:
        logger.info(
            "L3 DECISION [%s] %s (%s) | status=%s | l1=%s | l2=%s | cooldown=%s (%.0fs) | sent=%s | %s",
            decision.event_id,
            decision.symbol,
            decision.priority,
            decision.status,
            decision.layer1_passed,
            decision.layer2_passed,
            decision.cooldown_active,
            decision.cooldown_remaining_seconds,
            decision.alert_sent,
            decision.reason,
        )

        if self.decision_log_path is None:
            return
        record = {
            "decision": decision.to_dict(),
            "trigger": event.to_dict(),
            "judgment": judgment.to_dict() if judgment is not None else None,
        }
        try:
            self.decision_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.decision_log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
        except OSError as exc:
            logger.warning("Failed to append Layer 3 audit log %s: %s", self.decision_log_path, exc)

    def skip_quiet_hours(self, event: TriggerEvent) -> AlertDecision:
        """Record a quiet-hours suppression decision without running Layer 2."""
        tier = (event.priority or "P2").upper()
        decision = AlertDecision(
            event_id=event.event_id,
            symbol=event.symbol,
            layer1_passed=event.has_anomalies,
            layer2_passed=False,
            cooldown_active=False,
            cooldown_remaining_seconds=0.0,
            alert_sent=False,
            status="suppressed_quiet_hours",
            reason=(
                f"Beijing quiet hours ({self.config.quiet_hours_start_bj:02d}:00-"
                f"{self.config.quiet_hours_end_bj:02d}:00): only P0 alerts push; "
                f"suppressed {tier}."
            ),
            priority=tier,
        )
        self._log_decision(event, None, decision)
        return decision

    def skip_in_cooldown(self, event: TriggerEvent) -> AlertDecision:
        """Record a cooldown suppression decision without running Layer 2."""
        tier = (event.priority or "P2").upper()
        _, remaining, cd_min = self.is_in_cooldown_for_event(event)
        decision = AlertDecision(
            event_id=event.event_id,
            symbol=event.symbol,
            layer1_passed=event.has_anomalies,
            layer2_passed=False,
            cooldown_active=remaining > 0.0,
            cooldown_remaining_seconds=remaining,
            alert_sent=False,
            status="suppressed_cooldown",
            reason=(
                f"Coin {event.symbol} ({tier}) is in {cd_min}m cooldown "
                f"({remaining / 60.0:.1f}m remaining); skipped Layer 2."
            ),
            priority=tier,
        )
        self._log_decision(event, None, decision)
        return decision

    def process(
        self,
        event: TriggerEvent,
        judgment: Layer2Judgment | None,
    ) -> AlertDecision:
        """Apply Layer 1 + Layer 2 gate, quiet-hours policy, and tier cooldown."""
        tier = (event.priority or "P2").upper()
        layer1_passed = event.has_anomalies
        layer2_passed = bool(judgment is not None and judgment.passed)
        cd_key, cd_min = self.cooldown_key_and_minutes(event.symbol, tier)
        remaining = self.cooldown.remaining_seconds(cd_key, cooldown_minutes=cd_min)
        cooldown_active = remaining > 0.0

        if not self.config.enabled:
            decision = AlertDecision(
                event_id=event.event_id,
                symbol=event.symbol,
                layer1_passed=layer1_passed,
                layer2_passed=layer2_passed,
                cooldown_active=cooldown_active,
                cooldown_remaining_seconds=remaining,
                alert_sent=False,
                status="disabled",
                reason="Layer 3 alerting is disabled in configuration.",
                priority=tier,
            )
            self._log_decision(event, judgment, decision)
            return decision

        if not layer1_passed:
            decision = AlertDecision(
                event_id=event.event_id,
                symbol=event.symbol,
                layer1_passed=False,
                layer2_passed=layer2_passed,
                cooldown_active=cooldown_active,
                cooldown_remaining_seconds=remaining,
                alert_sent=False,
                status="blocked_layer1",
                reason="Trigger event contained no Layer 1 anomalies.",
                priority=tier,
            )
            self._log_decision(event, judgment, decision)
            return decision

        if self.is_blocked_by_quiet_hours(tier):
            decision = AlertDecision(
                event_id=event.event_id,
                symbol=event.symbol,
                layer1_passed=True,
                layer2_passed=layer2_passed,
                cooldown_active=cooldown_active,
                cooldown_remaining_seconds=remaining,
                alert_sent=False,
                status="suppressed_quiet_hours",
                reason=(
                    f"Beijing quiet hours ({self.config.quiet_hours_start_bj:02d}:00-"
                    f"{self.config.quiet_hours_end_bj:02d}:00): only P0 alerts push; "
                    f"suppressed {tier}."
                ),
                priority=tier,
            )
            self._log_decision(event, judgment, decision)
            return decision

        if not layer2_passed or judgment is None:
            reason = (
                f"Layer 2 rejected trigger: {judgment.reason}"
                if judgment is not None
                else "Layer 2 judgment missing."
            )
            decision = AlertDecision(
                event_id=event.event_id,
                symbol=event.symbol,
                layer1_passed=True,
                layer2_passed=False,
                cooldown_active=cooldown_active,
                cooldown_remaining_seconds=remaining,
                alert_sent=False,
                status="blocked_layer2",
                reason=reason,
                priority=tier,
            )
            self._log_decision(event, judgment, decision)
            return decision

        if cooldown_active:
            decision = AlertDecision(
                event_id=event.event_id,
                symbol=event.symbol,
                layer1_passed=True,
                layer2_passed=True,
                cooldown_active=True,
                cooldown_remaining_seconds=remaining,
                alert_sent=False,
                status="suppressed_cooldown",
                reason=(
                    f"Coin {event.symbol} ({tier}) is in {cd_min}m cooldown "
                    f"({remaining / 60.0:.1f}m remaining)."
                ),
                priority=tier,
            )
            self._log_decision(event, judgment, decision)
            return decision

        message = self.format_alert_message(event, judgment)

        if self.dry_run:
            if self.record_cooldown_in_dry_run:
                self.cooldown.record_alert(cd_key)
            decision = AlertDecision(
                event_id=event.event_id,
                symbol=event.symbol,
                layer1_passed=True,
                layer2_passed=True,
                cooldown_active=False,
                cooldown_remaining_seconds=0.0,
                alert_sent=False,
                status="dry_run",
                reason="Both Layer 1 and Layer 2 passed (dry-run: delivery skipped).",
                message_preview=message,
                priority=tier,
            )
            self._log_decision(event, judgment, decision)
            return decision

        result = self.channel.send(
            event.symbol,
            message,
            metadata={
                "event_id": event.event_id,
                "sentiment": judgment.sentiment,
                "priority": tier,
            },
        )
        if result.delivered:
            self.cooldown.record_alert(cd_key)
            decision = AlertDecision(
                event_id=event.event_id,
                symbol=event.symbol,
                layer1_passed=True,
                layer2_passed=True,
                cooldown_active=False,
                cooldown_remaining_seconds=0.0,
                alert_sent=True,
                status="sent",
                reason=f"Delivered via {result.channel}: {result.detail}",
                message_preview=message,
                priority=tier,
            )
        else:
            decision = AlertDecision(
                event_id=event.event_id,
                symbol=event.symbol,
                layer1_passed=True,
                layer2_passed=True,
                cooldown_active=False,
                cooldown_remaining_seconds=0.0,
                alert_sent=False,
                status="delivery_failed",
                reason=f"Delivery failed via {result.channel}: {result.detail}",
                message_preview=message,
                priority=tier,
            )

        self._log_decision(event, judgment, decision)
        return decision
