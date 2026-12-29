"""Layer 3 alert manager: dual-layer gate, 30-min cooldown, audit logging."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_TZ_BEIJING = timezone(timedelta(hours=8))

from config.settings import Layer3Config
from layer3.card_renderer import build_alert_card_html, prune_old_cards, render_html_to_png
from layer3.channels import AlertChannel, PlaceholderAlertChannel
from layer3.cooldown import CooldownManager
from layer3.telegram import TelegramAlertChannel
from utils.models import AlertDecision, Layer2Judgment, MarketSnapshot, TriggerEvent, utc_now

logger = logging.getLogger(__name__)


_ISOLATED_1M_BASIC_RULES: frozenset[str] = frozenset(
    {
        "price_change",
        "volume_spike",
        "open_interest_spike",
        "long_short_ratio",
        "smart_money_proxy",
    }
)
_CARD_PRIORITY_RULES: frozenset[str] = frozenset({"launch_pre_liftoff", "launch_ignition"})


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
        self.telegram_channel: TelegramAlertChannel | None = None
        if channel is not None:
            self.channel = channel
            if isinstance(channel, TelegramAlertChannel):
                self.telegram_channel = channel
        else:
            self.channel = self._build_default_channel(config)
        self.decision_log_path: Path | None = config.decision_log_path
        self.decision_log_max_bytes: int = 5 * 1024 * 1024
        self.decision_log_backup_count: int = 3
        self._log_lock = threading.Lock()

    def _build_default_channel(self, config: Layer3Config) -> AlertChannel:
        """Select Telegram delivery when configured, otherwise placeholder logging."""
        if config.telegram_enabled and config.telegram_bot_token.strip():
            tg = TelegramAlertChannel(config)
            self.telegram_channel = tg
            return tg
        return PlaceholderAlertChannel(config)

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

    def event_bucket(self, event: TriggerEvent) -> tuple[str, int]:
        key, minutes = self.cooldown_key_and_minutes(event.symbol, event.priority)
        risk = event.extra_context.get("risk_assessment") or {}
        if event.priority.upper() == "P0" and risk.get("hard_exit"):
            key += ":HARD"
        return key, minutes

    def _record_event(self, key: str, *, price: float | None = None) -> None:
        self.cooldown.record_alert(key, price=price)
        base_sym = key.split(":", 1)[0]
        if key.endswith(":P0:HARD"):
            self.cooldown.record_alert(f"{base_sym}:P0", price=price)
            # High-priority P0 suppresses immediate P1/P2 follow-up spam on the same coin
            self.cooldown.record_alert(f"{base_sym}:P1", price=price)
            self.cooldown.record_alert(base_sym, price=price)
        elif key.endswith(":P0"):
            self.cooldown.record_alert(f"{base_sym}:P1", price=price)
            self.cooldown.record_alert(base_sym, price=price)
        elif key.endswith(":P1"):
            self.cooldown.record_alert(base_sym, price=price)

    def _is_p0_breakthrough(self, event: TriggerEvent, key: str) -> bool:
        """Allow an active-wave P0 breakthrough if price drops another >=20% step."""
        if (event.priority or "P2").upper() != "P0":
            return False
        step_pct = float(getattr(self.config, "p0_price_step_breakthrough_pct", 20.0) or 0.0)
        if step_pct <= 0.0:
            return False
        snap_px = float(event.snapshot.price or 0.0)
        if snap_px <= 0.0:
            return False
        base_p0_key = f"{event.symbol.upper()}:P0"
        last_px = self.cooldown.last_alert_price(key) or self.cooldown.last_alert_price(base_p0_key)
        if last_px is None or last_px <= 0.0:
            return False
        drop_pct = (1.0 - snap_px / last_px) * 100.0
        return drop_pct >= step_pct

    def is_in_cooldown_for_event(self, event: TriggerEvent) -> tuple[bool, float, int]:
        """Check whether the event's tier bucket is currently in cooldown."""
        key, cd_min = self.event_bucket(event)
        remaining = self.cooldown.remaining_seconds(key, cooldown_minutes=cd_min)
        if remaining > 0.0 and self._is_p0_breakthrough(event, key):
            return False, 0.0, cd_min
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

    def should_render_card(self, event: TriggerEvent) -> bool:
        """Decide whether to spend headless Chrome time rendering a 2x Retina PNG card.

        - ``off``: never render PNG cards (all alerts use instant compact text).
        - ``all``: render PNG cards for all live alerts.
        - ``priority`` (default): render PNG cards ONLY for P0 escape alerts and
          high-confidence launch alerts (PRE_LIFTOFF / IGNITION); routine P1/P2
          push instantly as structured compact Chinese text.
        """
        mode = (self.config.cards_mode or "priority").strip().lower()
        if mode == "off":
            return False
        if mode == "all":
            return True
        if (event.priority or "P2").upper() == "P0":
            return True
        hit_rules = {h.rule_name for h in event.anomalies}
        return bool(hit_rules & _CARD_PRIORITY_RULES)

    def is_suppressed_p2_noise(self, event: TriggerEvent) -> tuple[bool, str]:
        """Tighten isolated 1-minute basic P2 pulses before Layer 2 Ollama to cut GPU waste.

        NEVER suppresses:
        - Any P0 or P1 event
        - Any high-value structural / on-chain / cross-exchange / launch / funding / custom rule
        - Multi-rule resonance (>= 2 simultaneous anomalies) or high-severity spikes
        - Isolated P2 backed by Risk >= p2_min_risk_score, Launch >= p2_min_launch_confidence,
          or active 1h on-chain realized selling >= $25k.
        """
        if not self.config.p2_noise_filter_enabled:
            return False, ""
        if (event.priority or "P2").upper() != "P2":
            return False, ""
        if len(event.anomalies) != 1:
            return False, ""
        hit = event.anomalies[0]
        if hit.rule_name not in _ISOLATED_1M_BASIC_RULES:
            return False, ""
        if (hit.severity or "").lower() == "high":
            return False, ""

        risk = event.extra_context.get("risk_assessment") or event.snapshot.extra_signals.get("risk_assessment")
        launch = event.extra_context.get("launch_assessment") or event.snapshot.extra_signals.get("launch_assessment")
        # Require scorer context to be present so isolated synthetic unit tests without scorers stay predictable
        if not isinstance(risk, dict) and not isinstance(launch, dict):
            return False, ""

        risk_score = int(risk.get("score") or 0) if isinstance(risk, dict) else 0
        launch_conf = int(launch.get("confidence_pct", launch.get("score") or 0)) if isinstance(launch, dict) else 0
        oc = event.snapshot.extra_signals.get("onchain_flow")
        oc_r1 = (
            float(oc.get("realized_1h_usd", oc.get("cex_inflow_usd") or 0.0))
            if isinstance(oc, dict)
            else 0.0
        )
        if (
            risk_score >= self.config.p2_min_risk_score
            or launch_conf >= self.config.p2_min_launch_confidence
            or oc_r1 >= 25_000.0
        ):
            return False, ""

        reason = (
            f"Isolated P2 1m rule '{hit.rule_name}' suppressed before Layer 2 "
            f"(risk={risk_score}<{self.config.p2_min_risk_score}, "
            f"launch={launch_conf}%<{self.config.p2_min_launch_confidence}%, "
            f"onchain_1h=${oc_r1:,.0f})."
        )
        return True, reason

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
            return f"链上大户打散转出到{n}个地址({pct:.2f}%，尚未进所)"
        if rule == "onchain_redistribute":
            usd = meta.get("usd", 0.0)
            return f"链上换地址转新钱包(约{Layer3AlertManager._fmt_usd(usd)}，尚未进所/卖池)"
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
        if rule == "shakeout_recovery":
            drop = abs(float(meta.get("drop_from_open_pct") or 0.0))
            rec = round(float(meta.get("recovery_ratio") or 0.0) * 100.0)
            return f"15m急砸-{drop:.1f}%后V反收回{rec}%(疑似洗盘)"
        if rule == "solid_breakdown":
            body = float(meta.get("body_pct") or 0.0)
            return f"15m实心破位{body:+.1f}%(无明显下影收回)"
        if rule == "stealth_oi_compression":
            oi12 = float(meta.get("oi_change_12h_pct") or 0.0)
            px12 = float(meta.get("px_change_12h_pct") or 0.0)
            return f"12h横盘({px12:+.1f}%)静默堆OI({oi12:+.1f}%)"
        if rule == "concentration_ignition":
            pk = float(meta.get("peak_oi_to_24h_vol_ratio") or 0.0)
            cur = float(meta.get("oi_to_24h_vol_ratio") or 0.0)
            return f"高控盘火药桶放量点火(OI/Vol {pk:.1f}x→{cur:.1f}x)"
        if rule == "funding_extreme_high":
            fr = float(meta.get("funding_rate_pct") or 0.0)
            return f"资金费率极端偏高({fr:+.3f}%，警惕洗多)"
        if rule == "funding_squeeze_fuel":
            fr = float(meta.get("funding_rate_pct") or 0.0)
            return f"极端负资费({fr:+.3f}%，空头付高费具逼空燃料)"
        if rule == "short_cost_breakout":
            s_avg = float(meta.get("whale_short_avg_price") or 0.0)
            cnt = int(meta.get("whale_short_count") or 0)
            return f"放量打穿空头巨鲸均价(${s_avg:.6g}，{cnt}空头转水下)"
        if rule == "milestone_cycle_multiple":
            lbl = str(meta.get("milestone_label_zh") or "阶段翻倍目标")
            mult = float(meta.get("curr_mult") or 0.0)
            return f"触达{lbl}(较90日低点已涨{mult:.1f}x)"
        if rule == "milestone_90d_high":
            hi = float(meta.get("high_90d") or 0.0)
            return f"触达90日前高目标区(${hi:.6g}附近，关注突破或止盈)"
        if rule == "cross_exchange_spot_dump":
            venue = str(meta.get("lead_venue") or "外所现货")
            prem = float(meta.get("effective_premium_pct") or 0.0)
            return f"外所现货砸盘折价({venue}较合约低{prem:.1f}%，严防合约补跌)"
        if rule == "cross_exchange_spot_divergence":
            venue = str(meta.get("lead_venue") or "外所现货")
            prem = float(meta.get("effective_premium_pct") or 0.0)
            return f"跨所现货折价预警({venue}较合约低{prem:.1f}%)"
        if rule == "launch_ignition":
            conf = meta.get("confidence_pct", meta.get("score", "?"))
            return f"主升确认·逼空点火(置信度{conf}%)"
        if rule == "launch_pre_liftoff":
            conf = meta.get("confidence_pct", meta.get("score", "?"))
            return f"即将起飞·首枪突破(置信度{conf}%)"
        return "出现异常波动"

    @staticmethod
    def _fmt_wan_coins(qty: float | None) -> str:
        if qty is None:
            return "不可用"
        return f"{qty / 10_000.0:,.2f}万枚"

    @staticmethod
    def _fmt_coins_compact(qty: float | None) -> str:
        if qty is None:
            return "NA"
        abs_q = abs(qty)
        if abs_q >= 100_000_000.0:
            return f"{qty / 100_000_000.0:,.2f}亿枚"
        if abs_q >= 10_000_000.0:
            return f"{qty / 10_000.0:,.0f}万枚"
        if abs_q >= 10_000.0:
            return f"{qty / 10_000.0:,.2f}万枚"
        return f"{qty:,.0f}枚"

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
    def _fmt_usd_compact(usd: float | None, *, signed: bool = False) -> str:
        if usd is None:
            return "NA"
        abs_u = abs(usd)
        sign = "-" if usd < 0 else ("+" if signed and usd > 0 else "")
        if abs_u >= 100_000_000.0:
            return f"{sign}{abs_u / 100_000_000.0:,.2f}亿U"
        if abs_u >= 1_000_000.0:
            return f"{sign}{abs_u / 10_000.0:,.0f}万U"
        if abs_u >= 10_000.0:
            return f"{sign}{abs_u / 10_000.0:,.2f}万U"
        return f"{sign}{abs_u:,.0f}U"

    def format_24h_outflow_line(
        self,
        snap: MarketSnapshot,
        *,
        has_onchain_config: bool | None = None,
    ) -> str:
        """Build unified dual-track 24h distribution line (on-chain realized + futures taker sell).

        Strictly separates:
        - On-chain 24h realized outflow (CEX + DEX LP + 2-hop) vs un-realized wallet rotation
          (redistributed), never mixing internal shuffles or wallet rotation into realized outflow.
        - Missing data (`NA` / `预热中`) vs verified zero outflow (`0U(平静)`).
        """
        onchain_sig = snap.extra_signals.get("onchain_flow")
        if isinstance(onchain_sig, dict) and onchain_sig:
            w24 = onchain_sig.get("window_24h") if isinstance(onchain_sig.get("window_24h"), dict) else None
            if w24 is not None and "realized_usd" in w24:
                r24_usd = float(w24.get("realized_usd") or 0.0)
                r24_tok = float(w24.get("realized_tokens") or 0.0)
                r24_pct = float(w24.get("realized_pct") or 0.0)
                d24_usd = float(w24.get("redistributed_usd") or 0.0)
                hop2_usd = float(w24.get("hop2_realized_usd") or 0.0)
                has_24h = True
            elif "realized_24h_live_usd" in onchain_sig:
                r24_usd = float(onchain_sig.get("realized_24h_live_usd") or 0.0)
                r24_tok = 0.0
                r24_pct = float(onchain_sig.get("realized_24h_live_pct") or 0.0)
                d24_usd = float(onchain_sig.get("redistributed_24h_live_usd") or 0.0)
                hop2_usd = float(onchain_sig.get("hop2_realized_24h_live_usd") or 0.0)
                has_24h = True
            else:
                r24_usd = r24_tok = r24_pct = d24_usd = hop2_usd = 0.0
                has_24h = False

            if has_24h:
                if r24_usd > 0:
                    tok_part = f" / {self._fmt_coins_compact(r24_tok)}" if r24_tok > 0 else ""
                    pct_part = f"({r24_pct:.2f}%供应)" if r24_pct > 0 else ""
                    hop2_part = (
                        f"[含2跳{self._fmt_usd_compact(hop2_usd)}]"
                        if hop2_usd >= 1_000.0
                        else ""
                    )
                    oc_main = f"链上已变现 {self._fmt_usd_compact(r24_usd)}{tok_part}{pct_part}{hop2_part}"
                else:
                    oc_main = "链上已变现 0U(平静)"
                red_part = (
                    f"换地址(未变现) {self._fmt_usd_compact(d24_usd)}"
                    if d24_usd > 0
                    else "换地址 0U"
                )
                oc_seg = f"{oc_main}｜{red_part}"
            else:
                oc_seg = "链上 预热中" if has_onchain_config else "链上 NA(无24h账本)"
        elif has_onchain_config is True:
            oc_seg = "链上 预热中"
        else:
            oc_seg = "链上 NA(未配链上)"

        ms_sig = snap.extra_signals.get("microstructure")
        if isinstance(ms_sig, dict) and ms_sig.get("taker_sell_24h_usd") is not None:
            sell_usd = float(ms_sig["taker_sell_24h_usd"])
            net_raw = ms_sig.get("taker_net_24h_usd")
            net_part = (
                f"(净{self._fmt_usd_compact(float(net_raw), signed=True)})"
                if net_raw is not None
                else ""
            )
            fut_seg = f"合约主卖 {self._fmt_usd_compact(sell_usd)}{net_part}"
        else:
            fut_seg = "合约主卖 NA"

        return f"📦 24h总出货：{oc_seg}｜{fut_seg}"

    @staticmethod
    def _fit_telegram_caption(
        core_lines: list[str],
        optional_blocks: list[str],
        *,
        limit: int = 1024,
    ) -> str:
        """Assemble a Telegram sendPhoto caption guaranteed <= ``limit`` without cutting core lines."""
        base = "\n".join(line for line in core_lines if line)
        if len(base) >= limit:
            return base[: max(0, limit - 1)] + "…"

        parts = [base]
        used = len(base)
        for raw_block in optional_blocks:
            block = raw_block.strip("\n")
            if not block:
                continue
            addition = "\n" + block
            if used + len(addition) <= limit:
                parts.append(block)
                used += len(addition)
                continue

            # Fit as many complete lines as possible, trimming the last line if room permits
            remaining = limit - used - 1  # reserve leading newline
            if remaining <= 12:
                break
            kept_lines: list[str] = []
            acc = 0
            for ln in block.splitlines():
                sep = 1 if kept_lines else 0
                if acc + sep + len(ln) <= remaining:
                    kept_lines.append(ln)
                    acc += sep + len(ln)
                else:
                    avail = remaining - acc - sep
                    if avail >= 10:
                        kept_lines.append(ln[: avail - 1].rstrip() + "…")
                    break
            if kept_lines:
                fitted = "\n".join(kept_lines)
                parts.append(fitted)
                used += 1 + len(fitted)
            break

        return "\n".join(parts)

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

    def format_snapshot_report(
        self,
        symbol: str,
        snap: MarketSnapshot,
        *,
        delta: dict | None = None,
        risk: dict | None = None,
        tier: str = "P2",
        title: str | None = None,
        summary_line: str | None = None,
        trigger_line: str | None = None,
        has_onchain_config: bool | None = None,
    ) -> str:
        """Build the structured Chinese report shared by live alerts and on-demand queries."""
        delta = delta or {}
        risk = risk or {}
        tier_u = (tier or "P2").upper()
        fetch_bj = snap.timestamp.astimezone(_TZ_BEIJING)
        fetch_str = fetch_bj.strftime("%m-%d %H:%M:%S")
        ref_price = snap.ref_minute_price or snap.price
        chg24 = (
            f"（24h {snap.price_change_pct_24h:+.1f}%）"
            if snap.price_change_pct_24h is not None
            else ""
        )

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

        # Funding rate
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

        # Optional on-chain flow summary line (strictly separating realized vs redistributed vs internal;
        # always preserve 24h summary even when 1h buckets are active)
        onchain_sig = snap.extra_signals.get("onchain_flow")
        onchain_line: str | None = None
        if isinstance(onchain_sig, dict) and onchain_sig:
            w24 = onchain_sig.get("window_24h") if isinstance(onchain_sig.get("window_24h"), dict) else {}
            oc_parts: list[str] = []
            r1 = float(onchain_sig.get("realized_1h_usd", onchain_sig.get("cex_inflow_usd") or 0))
            d1 = float(onchain_sig.get("redistributed_1h_usd") or 0)
            e1 = float(onchain_sig.get("external_inflow_1h_usd", onchain_sig.get("cex_outflow_usd") or 0))
            sh1 = float(onchain_sig.get("internal_shuffle_1h_usd") or 0)
            if r1 > 0:
                oc_parts.append(f"近1h已变现(进所/卖池) 约{self._fmt_usd(r1)}")
            if d1 > 0:
                oc_parts.append(f"近1h换地址(未变现) 约{self._fmt_usd(d1)}")
            if e1 > 0:
                oc_parts.append(f"近1h外部吸筹/提所 约{self._fmt_usd(e1)}")
            if sh1 > 0:
                oc_parts.append(f"近1h内部搬家 {self._fmt_usd(sh1)}(已过滤)")
            if int(onchain_sig.get("max_split_recipients") or 0) >= 3:
                oc_parts.append(f"打散至{onchain_sig.get('max_split_recipients')}地址")
            if w24 and "realized_usd" in w24:
                r24 = float(w24.get("realized_usd") or 0.0)
                r24_tok = float(w24.get("realized_tokens") or 0.0)
                r24_pct = float(w24.get("realized_pct") or 0.0)
                d24 = float(w24.get("redistributed_usd") or 0.0)
                e24 = float(w24.get("external_inflow_usd") or 0.0)
                if r24 > 0:
                    r24_detail = f"{self._fmt_usd(r24)}({self._fmt_coins_compact(r24_tok)},{r24_pct:.2f}%)" if r24_tok > 0 else self._fmt_usd(r24)
                else:
                    r24_detail = "0U(平静)"
                oc_parts.append(
                    f"24h已变现 {r24_detail}｜24h换地址 {self._fmt_usd(d24)}｜24h外部收 {self._fmt_usd(e24)}"
                )
            if oc_parts:
                onchain_line = f"▸ 链上资金({str(onchain_sig.get('chain','')).upper()})：" + "｜".join(oc_parts)

        outflow_24h_line = self.format_24h_outflow_line(snap, has_onchain_config=has_onchain_config)

        # Optional microstructure line (4H regime, OI/24hVol concentration, 12h OI compression)
        ms_sig = snap.extra_signals.get("microstructure")
        ms_line: str | None = None
        oi_vol_ratio_live = (
            round(oi_usd / snap.quote_volume_24h, 2)
            if oi_usd and snap.quote_volume_24h > 0
            else None
        )
        ms_parts: list[str] = []
        if isinstance(ms_sig, dict) and ms_sig:
            reg_map = {"bullish": "4H多头", "bearish": "4H空头", "neutral": "4H震荡"}
            reg_lbl = reg_map.get(str(ms_sig.get("regime_4h") or ""), "")
            if reg_lbl:
                ms_parts.append(reg_lbl)
            ratio_v = ms_sig.get("oi_to_24h_vol_ratio")
            if ratio_v is None:
                ratio_v = oi_vol_ratio_live
            if ratio_v is not None:
                r_f = float(ratio_v)
                c_tag = "🔥高控盘" if r_f >= 2.0 else ("偏高" if r_f >= 1.2 else "正常")
                ms_parts.append(f"控盘度(OI/24h成交) {r_f:.2f}x·{c_tag}")
            if ms_sig.get("oi_change_12h_pct") is not None and ms_sig.get("px_change_12h_pct") is not None:
                ms_parts.append(
                    f"12h 价{float(ms_sig['px_change_12h_pct']):+.1f}%/OI{float(ms_sig['oi_change_12h_pct']):+.1f}%"
                )
        elif oi_vol_ratio_live is not None:
            c_tag = "🔥高控盘" if oi_vol_ratio_live >= 2.0 else ("偏高" if oi_vol_ratio_live >= 1.2 else "正常")
            ms_parts.append(f"控盘度(OI/24h成交) {oi_vol_ratio_live:.2f}x·{c_tag}")
        if ms_parts:
            ms_line = "▸ 结构/控盘：" + "｜".join(ms_parts)

        # Optional cross-exchange external spot reference line
        cx_sig = snap.extra_signals.get("cross_exchange_spot")
        cx_line: str | None = None
        if isinstance(cx_sig, dict) and cx_sig.get("status") not in (None, "unavailable"):
            lead_v = str(cx_sig.get("lead_venue") or "外所")
            lead_p = cx_sig.get("lead_price")
            lead_text = f"${float(lead_p):.6g}" if lead_p is not None else "报价缺失"
            eff_p = float(cx_sig.get("effective_premium_pct") or 0.0)
            ext_v = float(cx_sig.get("external_spot_vol_24h_usd") or 0.0)
            bn_tag = "有币安现货" if cx_sig.get("has_binance_spot") else "无币安现货"
            flag = "🚨严重折价" if eff_p >= 8.0 else ("⚠️折价预警" if eff_p >= 4.0 else "基差正常")
            cx_line = (
                f"▸ 外所现货({bn_tag})：{lead_v} {lead_text}"
                f"｜合约溢价 {eff_p:+.1f}%（{flag}）｜外所24h量 {self._fmt_usd(ext_v)}"
            )

        header = title or f"【📊 {symbol} 实时状态】"
        lines = [
            header,
            f"最新价：{snap.price:.6g}{chg24}｜抓取：{fetch_str}",
        ]
        if (tier_u in {"P0", "P1"} or int(risk.get("score") or 0) > 0) and risk.get("score") is not None:
            lines.append(f"▸ 风险等级：{tier_u}（综合风险分 {risk.get('score')}）")
            risk_summary = str(risk.get("summary_zh") or "").strip()
            if risk_summary:
                lines.append(f"▸ 风险证据：{risk_summary}")
        if summary_line:
            lines.append(summary_line)
        if trigger_line:
            lines.append(trigger_line)
        lines.append(outflow_24h_line)
        lines.extend(
            [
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
        if ms_line:
            lines.append(ms_line)
        if cx_line:
            lines.append(cx_line)
        if onchain_line:
            lines.append(onchain_line)
        lines.append(footnote)
        return "\n".join(lines)

    def format_alert_message(self, event: TriggerEvent, judgment: Layer2Judgment) -> str:
        """Build a structured, easy-to-scan Chinese alert covering whale sample,
        liquidations, funding, OI reference, plain-language summary, and data notes."""
        sentiment_map = {
            "bullish": "偏涨",
            "bearish": "偏跌",
            "neutral": "震荡",
            "unknown": "关注",
        }
        direction = sentiment_map.get(judgment.sentiment, "关注")
        changes: list[str] = []
        for hit in event.anomalies:
            text = self._plain_chinese_anomaly(hit)
            if text not in changes:
                changes.append(text)
        change_str = "，".join(changes) if changes else "出现异动"
        reason = judgment.reason.strip()
        if len(reason) > 60:
            reason = reason[:57].rstrip() + "..."

        tier = (event.priority or "P2").upper()
        hit_rules = {h.rule_name for h in event.anomalies}
        if tier == "P0":
            header = f"【🚨 {event.symbol} 高危·疑似派发砸盘】"
        elif "launch_ignition" in hit_rules:
            header = f"【🚀 {event.symbol} 主升确认·高置信起飞买点】"
        elif "launch_pre_liftoff" in hit_rules:
            header = f"【⚡ {event.symbol} 即将起飞·首枪埋伏买点】"
        elif tier == "P1":
            header = f"【⚠️ {event.symbol} 拐点警惕·{direction}】"
        elif "short_cost_breakout" in hit_rules:
            header = f"【🚀 {event.symbol} 启动点火·打穿空头成本线】"
        elif "milestone_cycle_multiple" in hit_rules or "milestone_90d_high" in hit_rules:
            header = f"【🎯 {event.symbol} 触达阶段目标区】"
        elif "shakeout_recovery" in hit_rules:
            header = f"【⚡ {event.symbol} 疑似插针洗盘·V反收回】"
        elif "stealth_oi_compression" in hit_rules:
            header = f"【🔋 {event.symbol} 静默蓄力·大变盘前夕】"
        else:
            header = f"【{event.symbol} 异动·{direction}】"

        custom_meta = event.extra_context.get("custom_metadata")
        has_oc_cfg = bool(custom_meta.get("onchain")) if isinstance(custom_meta, dict) else None
        return self.format_snapshot_report(
            event.symbol,
            event.snapshot,
            delta=event.extra_context.get("metrics_delta") or {},
            risk=event.extra_context.get("risk_assessment") or {},
            tier=tier,
            title=header,
            summary_line=f"一句话：{reason}",
            trigger_line=f"触发：{change_str}",
            has_onchain_config=has_oc_cfg,
        )

    def build_plain_watch_points(
        self,
        snap: MarketSnapshot,
        *,
        risk: dict | None = None,
        anomalies: list | None = None,
    ) -> list[str]:
        """Generate 2-3 concise, jargon-free Chinese watch points from live numbers."""
        points: list[str] = []
        risk = risk or {}
        anomalies = anomalies or []

        if int(risk.get("score") or 0) >= 3 and risk.get("summary_zh"):
            points.append(f"风险警示：{risk['summary_zh']}（注意高位回调/减仓风控）。")

        if snap.whale_short_avg_price and snap.whale_short_avg_price > 0:
            s_pnl = (1.0 - snap.price / snap.whale_short_avg_price) * 100.0
            if -5.0 <= s_pnl <= 3.0:
                points.append(
                    f"空头成本线：${snap.whale_short_avg_price:.6g} 附近"
                    f"（{snap.whale_short_count or '?'}名大空头已贴近/跌入水下，站稳上方易加速逼空）。"
                )

        if snap.whale_long_avg_price and snap.whale_long_avg_price > 0:
            l_pnl = (snap.price / snap.whale_long_avg_price - 1.0) * 100.0
            if l_pnl <= -10.0:
                points.append(
                    f"上方套牢压制：${snap.whale_long_avg_price:.6g} 附近"
                    f"（多头大户当前浮亏 {l_pnl:.1f}%，拉到附近留意解套抛压）。"
                )
            elif 0.0 <= l_pnl <= 8.0 and (snap.whale_long_oi_share_pct or 0) >= 15.0:
                points.append(
                    f"多头成本防守：${snap.whale_long_avg_price:.6g}"
                    f"（大户持仓占全市场 {snap.whale_long_oi_share_pct:.1f}%，跌穿需立刻警惕）。"
                )

        cx = snap.extra_signals.get("cross_exchange_spot")
        cx_prem = (
            float(cx.get("effective_premium_pct") or 0.0)
            if isinstance(cx, dict) and cx.get("status") not in (None, "unavailable")
            else 0.0
        )
        if cx_prem >= 3.5:
            lead_v = str(cx.get("lead_venue") or "外所现货")
            lead_p = cx.get("lead_price")
            points.append(
                f"跨所现货背离：{lead_v} 现价 ${float(lead_p):.6g}（比币安合约低 {cx_prem:.1f}%），"
                "警惕外所现货先行砸盘后币安合约加速补跌。"
            )

        if snap.funding_rate is not None:
            fr_pct = snap.funding_rate * 100.0
            if fr_pct <= -0.03 and cx_prem < 4.0:
                points.append(f"极端负费率（{fr_pct:+.3f}%）：空头正在支付高额费用，具备逼空燃料。")
            elif fr_pct <= -0.03 and cx_prem >= 4.0:
                points.append(
                    f"负费率陷阱警示（{fr_pct:+.3f}%）：外所现货已明显低于合约，此负费率并非安全逼空信号，切勿盲目抄底。"
                )
            elif fr_pct >= 0.05:
                points.append(f"多头费率偏热（{fr_pct:+.3f}%）：追高成本高，警惕冲高洗多。")

        if snap.low_30d and snap.low_30d > 0:
            mult = snap.price / snap.low_30d
            if mult >= 2.5:
                points.append(f"周期位置偏高：已较 30 日低点上涨 {mult:.2f}x，切忌盲目重仓追高。")

        if not points:
            points.append("结合下方高亮卡片重点核对聪明钱 1h/24h 净流与关键成本线得失。")
        return points[:3]

    @staticmethod
    def format_trigger_basis_list(
        anomalies: list,
        snap: MarketSnapshot,
    ) -> list[str]:
        """Return explicit, value-backed Chinese trigger explanations (metric + live value vs threshold)."""
        lines: list[str] = []
        for hit in anomalies:
            rule = hit.rule_name
            val = hit.current_value
            thr = hit.threshold
            meta = hit.metadata or {}

            if rule == "funding_extreme_high":
                fr_pct = float(meta.get("funding_rate_pct") or val or 0.0)
                ann = float(meta.get("funding_annualized_pct") or (fr_pct * 3 * 365))
                item = f"资金费率 {fr_pct:+.4f}%（≥ 阈值 +{thr:.3f}%，年化 {ann:+.1f}%）"
            elif rule == "funding_squeeze_fuel":
                fr_pct = float(meta.get("funding_rate_pct") or val or 0.0)
                ann = float(meta.get("funding_annualized_pct") or (fr_pct * 3 * 365))
                item = f"负资金费率 {fr_pct:+.4f}%（≤ 阈值 {thr:+.3f}%，年化 {ann:+.1f}%）"
            elif rule == "price_change":
                word = "急涨" if val >= 0 else "急跌"
                item = f"1m价格{word} {val:+.2f}%（阈值 ±{thr:.1f}%，现价 ${snap.price:.6g}）"
            elif rule == "volume_spike":
                ivol = snap.interval_volume
                ivol_s = Layer3AlertManager._fmt_usd(ivol) if ivol is not None else "n/a"
                item = f"1m合约成交 {ivol_s}（为均量 {val:.2f}倍 ≥ 阈值 {thr:.1f}倍）"
            elif rule == "open_interest_spike":
                item = f"合约持仓(OI)变动 {val:+.2f}%（阈值 ±{thr:.1f}%）"
            elif rule == "long_short_ratio":
                cond = str(meta.get("condition") or "")
                if cond == "crossed_extreme_high":
                    item = f"散户多空比 {val:.2f}（≥ 极高阈值 {thr:.2f}）"
                elif cond == "crossed_extreme_low":
                    item = f"散户多空比 {val:.2f}（≤ 极低阈值 {thr:.2f}）"
                else:
                    item = f"散户多空比骤变 {val:+.1f}%（阈值 ±{thr:.1f}%）"
            elif rule == "smart_money_proxy":
                proxy = str(meta.get("proxy") or "")
                if proxy == "taker_imbalance":
                    side = "大额买盘" if meta.get("side") == "buy" else "大额卖盘"
                    ivol_s = Layer3AlertManager._fmt_usd(snap.interval_volume) if snap.interval_volume else "n/a"
                    item = f"主动买卖比(Taker) {val:.2f}（{side}，1m成交 {ivol_s}）"
                else:
                    item = f"大户vs散户多空背离变动 {val:+.1f}pp（阈值 ±{thr:.1f}pp）"
            elif rule == "short_cost_breakout":
                s_avg = float(meta.get("whale_short_avg_price") or 0.0)
                cnt = int(meta.get("whale_short_count") or 0)
                item = f"现价 ${snap.price:.6g} 向上打穿巨鲸空头均价 ${s_avg:.6g}（{cnt}空头转水下）"
            elif rule == "shakeout_recovery":
                drop = abs(float(meta.get("drop_from_open_pct") or 0.0))
                rec = round(float(meta.get("recovery_ratio") or 0.0) * 100.0)
                item = f"15m K线急砸 -{drop:.1f}% 后V反收回 {rec}%"
            elif rule == "solid_breakdown":
                body = float(meta.get("body_pct") or 0.0)
                item = f"15m K线实心破位 {body:+.1f}%（无有效下影收回）"
            elif rule == "stealth_oi_compression":
                px12 = float(meta.get("px_change_12h_pct") or 0.0)
                oi12 = float(meta.get("oi_change_12h_pct") or 0.0)
                item = f"12h价格横盘 {px12:+.1f}% 但OI静默增 +{oi12:.1f}%（≥ +{thr:.0f}%）"
            elif rule == "concentration_ignition":
                pk = float(meta.get("peak_oi_to_24h_vol_ratio") or 0.0)
                cur = float(meta.get("oi_to_24h_vol_ratio") or 0.0)
                item = f"控盘度(OI/24h成交)由 {pk:.2f}x 放量降至 {cur:.2f}x（高控盘点火）"
            elif rule in {"onchain_cex_inflow", "onchain_cex_outflow", "onchain_split", "onchain_redistribute", "onchain_large_transfer"}:
                usd = float(meta.get("usd") or val or 0.0)
                pct = float(meta.get("supply_pct") or 0.0)
                lbl = Layer3AlertManager._plain_chinese_anomaly(hit)
                item = f"{lbl}（金额约{Layer3AlertManager._fmt_usd(usd)} / 占比{pct:.2f}%）"
            elif rule in {"cross_exchange_spot_dump", "cross_exchange_spot_divergence"}:
                venue = str(meta.get("lead_venue") or "外所现货")
                prem = float(meta.get("effective_premium_pct") or val or 0.0)
                item = f"{venue}现货较币安合约折价 {prem:.1f}%（≥ 阈值 {thr:.1f}%）"
            elif rule in {"risk_critical", "risk_pivot_warning"}:
                tier_lbl = "P0逃顶高危" if rule == "risk_critical" else "P1拐点风险"
                sc = int(meta.get("score") or val or 0)
                summ = str(meta.get("summary_zh") or "")
                item = f"{tier_lbl} {sc}分（≥ {int(thr)}分：{summ}）"
            elif rule in {"launch_ignition", "launch_pre_liftoff"}:
                conf = int(meta.get("confidence_pct") or val or 0)
                summ = str(meta.get("summary_zh") or "")
                item = f"起飞置信度 {conf}%（≥ {int(thr)}%：{summ}）"
            elif rule in {"milestone_cycle_multiple", "milestone_90d_high"}:
                item = Layer3AlertManager._plain_chinese_anomaly(hit)
            else:
                item = f"{Layer3AlertManager._plain_chinese_anomaly(hit)}（当前值 {val:.4g} / 阈值 {thr:.4g}）"

            if item not in lines:
                lines.append(item)
        return lines

    def format_text_alert(self, event: TriggerEvent, judgment: Layer2Judgment) -> str:
        """Compact, mobile-friendly Chinese text-only alert for instant routine P1/P2 delivery.

        Zero Chrome rendering latency while preserving trigger basis, dual-track 24h outflow,
        risk/launch scores, key derivatives/spot/onchain snapshot, cycle stage, and watch points.
        """
        sentiment_map = {"bullish": "偏多", "bearish": "偏空", "neutral": "震荡", "unknown": "关注"}
        direction = sentiment_map.get(judgment.sentiment, "关注")
        tier = (event.priority or "P2").upper()
        hit_rules = {h.rule_name for h in event.anomalies}
        if tier == "P0":
            header = f"【🚨 {event.symbol} 高危·疑似派发砸盘】"
        elif "launch_ignition" in hit_rules:
            header = f"【🚀 {event.symbol} 主升确认·高置信起飞买点】"
        elif "launch_pre_liftoff" in hit_rules:
            header = f"【⚡ {event.symbol} 即将起飞·首枪埋伏买点】"
        elif tier == "P1":
            header = f"【⚠️ {event.symbol} 拐点警惕·{direction}】"
        elif "short_cost_breakout" in hit_rules:
            header = f"【🚀 {event.symbol} 启动点火·打穿空头成本线】"
        elif "milestone_cycle_multiple" in hit_rules or "milestone_90d_high" in hit_rules:
            header = f"【🎯 {event.symbol} 触达阶段目标区】"
        elif "shakeout_recovery" in hit_rules:
            header = f"【⚡ {event.symbol} 疑似插针洗盘·V反收回】"
        elif "stealth_oi_compression" in hit_rules:
            header = f"【🔋 {event.symbol} 静默蓄力·大变盘前夕】"
        else:
            icon = "📈" if judgment.sentiment == "bullish" else ("📉" if judgment.sentiment == "bearish" else "🔔")
            header = f"【{icon} {event.symbol} 异动·{direction}】"

        snap = event.snapshot
        delta = event.extra_context.get("metrics_delta") or {}
        risk = event.extra_context.get("risk_assessment") or snap.extra_signals.get("risk_assessment") or {}
        launch = event.extra_context.get("launch_assessment") or snap.extra_signals.get("launch_assessment") or {}
        custom_meta = event.extra_context.get("custom_metadata")
        has_oc_cfg = bool(custom_meta.get("onchain")) if isinstance(custom_meta, dict) else None

        fetch_bj = snap.timestamp.astimezone(_TZ_BEIJING).strftime("%m-%d %H:%M BJ")
        chg24 = f"（24h {snap.price_change_pct_24h:+.1f}%）" if snap.price_change_pct_24h is not None else ""
        trigger_basis = self.format_trigger_basis_list(event.anomalies, snap)
        trigger_line = f"⚡ 触发数值：{'；'.join(trigger_basis[:3])}" if trigger_basis else ""
        outflow_line = self.format_24h_outflow_line(snap, has_onchain_config=has_oc_cfg)

        lines: list[str] = [
            header,
            f"💰 现价：${snap.price:.6g}{chg24}｜{fetch_bj}",
        ]
        if trigger_line:
            lines.append(trigger_line)
        lines.append(outflow_line)
        lines.append(f"🧠 结论：{judgment.reason.strip()}")

        # Risk & launch telemetry
        r_score = risk.get("score") if isinstance(risk, dict) else None
        if r_score is not None and (tier in {"P0", "P1"} or int(r_score or 0) > 0):
            r_sum = str(risk.get("summary_zh") or "").strip()
            tail = f"：{r_sum}" if r_sum else ""
            lines.append(f"▸ 风险等级：{tier}（综合风险分 {r_score}）{tail}")
        launch_block = self.format_launch_entry_block(launch, show_base_watch=False).strip()
        if launch_block:
            lines.append(launch_block)

        # Compact core derivatives / spot / on-chain summary
        ref_px = snap.ref_minute_price or snap.price
        oi_usd = snap.open_interest_value or (snap.open_interest * ref_px if ref_px > 0 else None)
        oi_win = delta.get("oi_window_change_pct")
        oi_win_m = delta.get("oi_window_minutes")
        oi_delta_s = f"（{oi_win_m}m {oi_win:+.1f}%）" if (oi_win is not None and oi_win_m is not None) else ""
        fr_s = f"{snap.funding_rate * 100.0:+.4f}%" if snap.funding_rate is not None else "n/a"
        whale_ls = snap.smart_money_ls_ratio if snap.smart_money_ls_ratio is not None else snap.top_trader_long_short_ratio
        w_ls_s = f"{whale_ls:.2f}" if whale_ls is not None else "n/a"
        r_ls_s = f"{snap.long_short_ratio:.2f}" if snap.long_short_ratio is not None else "n/a"
        tkr_s = f"{snap.taker_buy_sell_ratio:.2f}" if snap.taker_buy_sell_ratio is not None else "n/a"
        sm1 = self._fmt_usd_compact(snap.smart_money_net_1h_usd, signed=True)
        sm24 = self._fmt_usd_compact(snap.smart_money_net_24h_usd, signed=True)

        lines.append("")
        lines.append(f"📊 核心盘口：OI {self._fmt_usd_compact(oi_usd)}{oi_delta_s}｜费率 {fr_s}")
        lines.append(f"• 多空/资金：巨鲸L/S {w_ls_s}｜散户 {r_ls_s}｜买卖比 {tkr_s}｜聪明钱 1h {sm1} / 24h {sm24}")

        extra_bits: list[str] = []
        ms = snap.extra_signals.get("microstructure")
        if isinstance(ms, dict) and ms:
            reg_map = {"bullish": "4H多头", "bearish": "4H空头", "neutral": "4H震荡"}
            reg = reg_map.get(str(ms.get("regime_4h") or ""), "")
            oi_v = ms.get("oi_to_24h_vol_ratio")
            if reg:
                extra_bits.append(reg)
            if oi_v is not None:
                extra_bits.append(f"控盘 {float(oi_v):.2f}x")
            if ms.get("oi_change_12h_pct") is not None:
                extra_bits.append(f"12h OI {float(ms['oi_change_12h_pct']):+.1f}%")
        cx = snap.extra_signals.get("cross_exchange_spot")
        if isinstance(cx, dict) and cx.get("status") not in (None, "unavailable"):
            lead_v = str(cx.get("lead_venue") or "外所")
            eff_p = float(cx.get("effective_premium_pct") or 0.0)
            extra_bits.append(f"外所({lead_v})溢价 {eff_p:+.1f}%")
        oc = snap.extra_signals.get("onchain_flow")
        if isinstance(oc, dict) and oc:
            r1 = float(oc.get("realized_1h_usd", oc.get("cex_inflow_usd") or 0.0))
            if r1 > 0:
                extra_bits.append(f"链上1h进所 {self._fmt_usd_compact(r1)}")
        if extra_bits:
            lines.append("• 结构/跨所：" + "｜".join(extra_bits))

        cs = snap.extra_signals.get("cycle_stage")
        if isinstance(cs, dict) and cs.get("stage_label_zh"):
            lines.append(f"📍 阶段：{cs['stage_label_zh']}")
            if cs.get("next_playbook_zh"):
                lines.append(f"🔮 剧本：{cs['next_playbook_zh']}")

        watch_points = self.build_plain_watch_points(snap, risk=risk, anomalies=event.anomalies)
        if watch_points:
            lines.append("👀 重点关注：")
            for idx, pt in enumerate(watch_points[:2], 1):
                lines.append(f"{idx}. {pt}")

        return "\n".join(lines)

    def format_plain_caption(
        self,
        event: TriggerEvent,
        judgment: Layer2Judgment,
    ) -> tuple[str, list[str]]:
        """Build Part 1 (plain-Chinese verdict + watch points) and trigger pills for Part 2 card."""
        sentiment_map = {"bullish": "偏多", "bearish": "偏空", "neutral": "震荡", "unknown": "关注"}
        direction = sentiment_map.get(judgment.sentiment, "关注")
        tier = (event.priority or "P2").upper()
        hit_rules = {h.rule_name for h in event.anomalies}
        if tier == "P0":
            header = f"【🚨 {event.symbol} 高危·疑似派发砸盘】"
        elif "launch_ignition" in hit_rules:
            header = f"【🚀 {event.symbol} 主升确认·高置信起飞买点】"
        elif "launch_pre_liftoff" in hit_rules:
            header = f"【⚡ {event.symbol} 即将起飞·首枪埋伏买点】"
        elif tier == "P1":
            header = f"【⚠️ {event.symbol} 拐点警惕·{direction}】"
        elif "short_cost_breakout" in hit_rules:
            header = f"【🚀 {event.symbol} 启动点火·打穿空头成本线】"
        elif "milestone_cycle_multiple" in hit_rules or "milestone_90d_high" in hit_rules:
            header = f"【🎯 {event.symbol} 触达阶段目标区】"
        elif "shakeout_recovery" in hit_rules:
            header = f"【⚡ {event.symbol} 疑似插针洗盘·V反收回】"
        elif "stealth_oi_compression" in hit_rules:
            header = f"【🔋 {event.symbol} 静默蓄力·大变盘前夕】"
        else:
            header = f"【📈 {event.symbol} 异动·{direction}】" if judgment.sentiment == "bullish" else f"【📉 {event.symbol} 异动·{direction}】"

        tags: list[str] = []
        for hit in event.anomalies:
            t = self._plain_chinese_anomaly(hit)
            if t not in tags:
                tags.append(t)

        risk = event.extra_context.get("risk_assessment") or {}
        watch_points = self.build_plain_watch_points(
            event.snapshot,
            risk=risk,
            anomalies=event.anomalies,
        )
        wp_block = "\n".join(f"{idx}. {pt}" for idx, pt in enumerate(watch_points[:2], 1))
        cs = event.snapshot.extra_signals.get("cycle_stage")
        stage_block = ""
        if isinstance(cs, dict) and cs.get("stage_label_zh"):
            stage_block = (
                f"\n📍 当前阶段：{cs['stage_label_zh']}\n"
                f"🧭 大资金动向：{cs.get('capital_action_zh', '')}\n"
                f"🔮 接下来大概率：{cs.get('next_playbook_zh', '')}\n"
            )
        launch = event.extra_context.get("launch_assessment") or event.snapshot.extra_signals.get("launch_assessment") or {}
        launch_block = self.format_launch_entry_block(launch)
        trigger_basis = self.format_trigger_basis_list(event.anomalies, event.snapshot)
        trigger_line = f"⚡ 触发数值：{'；'.join(trigger_basis[:3])}" if trigger_basis else ""
        custom_meta = event.extra_context.get("custom_metadata")
        has_oc_cfg = bool(custom_meta.get("onchain")) if isinstance(custom_meta, dict) else None
        outflow_line = self.format_24h_outflow_line(event.snapshot, has_onchain_config=has_oc_cfg)
        core_lines = [
            header,
            trigger_line,
            outflow_line,
            f"🧠 结论：{judgment.reason.strip()}",
        ]
        optional_blocks = [
            stage_block,
            launch_block,
            f"👀 重点关注：\n{wp_block}" if wp_block else "",
        ]
        caption = self._fit_telegram_caption(core_lines, optional_blocks, limit=1024)
        return caption, tags

    @staticmethod
    def format_launch_entry_block(
        launch: dict[str, object] | None,
        *,
        show_base_watch: bool = False,
    ) -> str:
        """Format plain-Chinese liftoff confidence + 1x-spot buy zone & stop-loss block."""
        if not isinstance(launch, dict):
            return ""
        if launch.get("fake_breakout_trap"):
            return f"\n⚠️ 诱多/拥挤拦截：{launch.get('trap_reason_zh', '疑似诱多拉升，勿追高')}\n"
        stage = str(launch.get("stage") or "NONE")
        if stage == "NONE":
            return ""
        if stage == "BASE_WATCH" and not show_base_watch:
            return ""
        conf = launch.get("confidence_pct", launch.get("score", 0))
        if stage == "BASE_WATCH":
            return f"\n🧲 蓄筹底座（置信度 {conf}%｜静默跟踪不报警）：{launch.get('summary_zh', '')}\n"
        ep = launch.get("entry_plan")
        if not isinstance(ep, dict):
            return ""
        z_lo = ep.get("buy_zone_low")
        z_hi = ep.get("buy_zone_high")
        deep = ep.get("deep_retest_price")
        inv = ep.get("invalidation_price")
        sl_pct = ep.get("stop_loss_pct")
        zone_str = (
            f"${float(z_lo):.6g} ~ ${float(z_hi):.6g}"
            if (z_lo and z_hi)
            else "等待回踩确认"
        )
        deep_str = f"｜深洗补仓 ${float(deep):.6g}" if deep else ""
        sl_tag = f"（预计止损 {float(sl_pct):+.1f}%）" if sl_pct is not None else ""
        inv_str = f"${float(inv):.6g}{sl_tag}" if inv else "跌破结构低点"
        return (
            f"\n🎯 起飞与现货买点 [{launch.get('stage_label_zh', '')}]：\n"
            f"• 无杠杆买点区间：{zone_str}{deep_str}\n"
            f"• 分批策略：{ep.get('position_sizing_zh', '')}\n"
            f"• 结构失效线：{inv_str}（{ep.get('abort_conditions_zh', '')}）\n"
        )

    def render_event_card(
        self,
        event: TriggerEvent,
        judgment: Layer2Judgment,
        trigger_tags: list[str],
    ) -> Path | None:
        """Render the 2x Retina PNG dashboard card for a live alert (best-effort)."""
        try:
            html_str, est_h = build_alert_card_html(
                event.symbol,
                event.snapshot,
                anomalies=event.anomalies,
                delta=event.extra_context.get("metrics_delta") or {},
                risk=event.extra_context.get("risk_assessment") or {},
                tier=event.priority,
                verdict_text=judgment.reason.strip(),
                trigger_tags=trigger_tags,
                sentiment=judgment.sentiment,
            )
            safe_sym = "".join(ch if ch.isalnum() else "_" for ch in event.symbol)
            cards_dir = Path("data/cards")
            out_path = cards_dir / f"{safe_sym}_{event.event_id}.png"
            rendered = render_html_to_png(html_str, out_path, width=860, height=est_h)
            prune_old_cards(
                cards_dir,
                keep_latest=self.config.cards_keep_latest,
                max_age_hours=self.config.cards_max_age_hours,
            )
            return rendered
        except Exception as exc:
            logger.warning("Alert card PNG rendering failed for %s: %s", event.symbol, exc)
            return None

    @staticmethod
    def _compact_extra_signals(extra_signals: dict[str, Any]) -> dict[str, Any]:
        """Retain core research/audit telemetry while stripping heavy raw sub-arrays."""
        out: dict[str, Any] = {}
        oc = extra_signals.get("onchain_flow")
        if isinstance(oc, dict) and oc:
            w24 = oc.get("window_24h") if isinstance(oc.get("window_24h"), dict) else {}
            out["onchain_flow"] = {
                "chain": oc.get("chain"),
                "status_1h": oc.get("status_1h"),
                "realized_1h_usd": oc.get("realized_1h_usd", oc.get("cex_inflow_usd")),
                "redistributed_1h_usd": oc.get("redistributed_1h_usd"),
                "realized_24h_live_usd": oc.get("realized_24h_live_usd"),
                "window_24h": {
                    "realized_usd": w24.get("realized_usd"),
                    "realized_tokens": w24.get("realized_tokens"),
                    "realized_pct": w24.get("realized_pct"),
                    "hop2_realized_usd": w24.get("hop2_realized_usd"),
                    "redistributed_usd": w24.get("redistributed_usd"),
                    "external_inflow_usd": w24.get("external_inflow_usd"),
                } if w24 else {},
            }
        ms = extra_signals.get("microstructure")
        if isinstance(ms, dict) and ms:
            out["microstructure"] = {
                "regime_4h": ms.get("regime_4h"),
                "two_4h_below_ema20": ms.get("two_4h_below_ema20"),
                "two_4h_below_ema50": ms.get("two_4h_below_ema50"),
                "oi_to_24h_vol_ratio": ms.get("oi_to_24h_vol_ratio"),
                "atr_4h_pct": ms.get("atr_4h_pct"),
                "bar15m_classification": ms.get("bar15m_classification"),
                "oi_change_12h_pct": ms.get("oi_change_12h_pct"),
                "oi_change_24h_pct": ms.get("oi_change_24h_pct"),
                "oi_change_48h_pct": ms.get("oi_change_48h_pct"),
                "oi_change_unit": ms.get("oi_change_unit"),
                "ls_change_24h_pct": ms.get("ls_change_24h_pct"),
                "ls_change_48h_pct": ms.get("ls_change_48h_pct"),
                "px_change_12h_pct": ms.get("px_change_12h_pct"),
                "taker_sell_24h_usd": ms.get("taker_sell_24h_usd"),
                "taker_net_24h_usd": ms.get("taker_net_24h_usd"),
                "taker_sell_share_24h_pct": ms.get("taker_sell_share_24h_pct"),
            }
        cx = extra_signals.get("cross_exchange_spot")
        if isinstance(cx, dict) and cx:
            cx_compact: dict[str, Any] = {
                "status": cx.get("status"),
                "lead_venue": cx.get("lead_venue"),
                "lead_price": cx.get("lead_price"),
                "effective_premium_pct": cx.get("effective_premium_pct"),
                "worst_major_premium_pct": cx.get("worst_major_premium_pct"),
                "spot_chg_1h_pct": cx.get("spot_chg_1h_pct"),
                "has_binance_spot": cx.get("has_binance_spot"),
            }
            if isinstance(cx.get("shadow_signals"), dict) and cx["shadow_signals"]:
                cx_compact["shadow_signals"] = dict(cx["shadow_signals"])
                out["shadow_signals"] = dict(cx["shadow_signals"])
            out["cross_exchange_spot"] = cx_compact
        cs = extra_signals.get("cycle_stage")
        if isinstance(cs, dict) and cs:
            out["cycle_stage"] = {
                "stage_code": cs.get("stage_code"),
                "stage_label_zh": cs.get("stage_label_zh"),
                "mult_90d": cs.get("mult_90d"),
                "defense_price": cs.get("defense_price"),
                "next_milestone_price": cs.get("next_milestone_price"),
            }
        risk = extra_signals.get("risk_assessment")
        if isinstance(risk, dict) and risk:
            out["risk_assessment"] = {
                "score": risk.get("score"),
                "tier": risk.get("tier"),
                "resonance_dims": risk.get("resonance_dims"),
                "resonance_labels": risk.get("resonance_labels"),
                "high_zone": risk.get("high_zone"),
                "hard_exit": risk.get("hard_exit"),
                "summary_zh": risk.get("summary_zh"),
                "factors": [
                    {"code": f.get("code"), "points": f.get("points")}
                    for f in (risk.get("factors") or [])
                    if isinstance(f, dict)
                ],
            }
        launch = extra_signals.get("launch_assessment")
        if isinstance(launch, dict) and launch:
            out["launch_assessment"] = {
                "stage": launch.get("stage"),
                "confidence_pct": launch.get("confidence_pct"),
                "should_alert": launch.get("should_alert"),
                "vetoed": launch.get("vetoed"),
                "fake_breakout_trap": launch.get("fake_breakout_trap"),
            }
        return out

    def _build_audit_record(
        self,
        event: TriggerEvent,
        judgment: Layer2Judgment | None,
        decision: AlertDecision,
    ) -> dict[str, Any]:
        """Build a compact, non-duplicated audit record compatible with review_decisions & auditors."""
        snap = event.snapshot
        is_suppressed = decision.status in {"suppressed_cooldown", "suppressed_quiet_hours"}
        compact_signals = self._compact_extra_signals(snap.extra_signals)

        snap_payload: dict[str, Any] = {
            "symbol": snap.symbol,
            "binance_symbol": snap.binance_symbol,
            "timestamp": snap.timestamp.isoformat(),
            "price": snap.price,
            "price_change_pct_24h": snap.price_change_pct_24h,
            "quote_volume_24h": snap.quote_volume_24h,
            "interval_volume": snap.interval_volume,
            "open_interest": snap.open_interest,
            "open_interest_value": snap.open_interest_value,
            "long_short_ratio": snap.long_short_ratio,
            "top_trader_long_short_ratio": snap.top_trader_long_short_ratio,
            "taker_buy_sell_ratio": snap.taker_buy_sell_ratio,
            "funding_rate": snap.funding_rate,
            "smart_money_net_1h_usd": snap.smart_money_net_1h_usd,
            "smart_money_net_24h_usd": snap.smart_money_net_24h_usd,
            "extra_signals": compact_signals,
        }
        if not is_suppressed:
            snap_payload.update(
                {
                    "whale_long_qty": snap.whale_long_qty,
                    "whale_short_qty": snap.whale_short_qty,
                    "whale_long_avg_price": snap.whale_long_avg_price,
                    "whale_short_avg_price": snap.whale_short_avg_price,
                    "smart_money_ls_ratio": snap.smart_money_ls_ratio,
                    "liq_long_usd": snap.liq_long_usd,
                    "liq_short_usd": snap.liq_short_usd,
                    "low_30d": snap.low_30d,
                    "high_30d": snap.high_30d,
                }
            )

        anomalies_payload = [
            {
                "rule_name": hit.rule_name,
                "metric": hit.metric,
                "current_value": hit.current_value,
                "threshold": hit.threshold,
                "severity": hit.severity,
                "description": hit.description,
            }
            for hit in event.anomalies
        ]
        trigger_payload: dict[str, Any] = {
            "event_id": event.event_id,
            "symbol": event.symbol,
            "binance_symbol": event.binance_symbol,
            "priority": event.priority,
            "triggered_at": event.triggered_at.isoformat(),
            "reasons": event.reasons,
            "anomalies": anomalies_payload,
            "snapshot": snap_payload,
        }
        if not is_suppressed:
            trigger_payload["extra_context"] = {
                "metrics_delta": event.extra_context.get("metrics_delta") or {},
                "smart_money_diagnosis": event.extra_context.get("smart_money_diagnosis") or {},
                "risk_assessment": compact_signals.get("risk_assessment") or event.extra_context.get("risk_assessment"),
                "launch_assessment": compact_signals.get("launch_assessment") or event.extra_context.get("launch_assessment"),
            }

        judgment_payload: dict[str, Any] | None = None
        if judgment is not None:
            judgment_payload = {
                "event_id": judgment.event_id,
                "symbol": judgment.symbol,
                "passed": judgment.passed,
                "reason": judgment.reason,
                "sentiment": judgment.sentiment,
                "confidence": judgment.confidence,
                "summary": judgment.summary,
                "sources_checked": judgment.sources_checked,
                "model": judgment.model,
                "evaluated_at": judgment.evaluated_at.isoformat(),
            }

        dec_dict = decision.to_dict()
        return {
            "timestamp": dec_dict["decided_at"],
            "symbol": decision.symbol,
            "priority": decision.priority,
            "action": decision.status,
            "reason": decision.reason,
            "decision": dec_dict,
            "trigger": trigger_payload,
            "judgment": judgment_payload,
        }

    def _rotate_decision_log_if_needed(self) -> None:
        """Rotate decisions.jsonl when size exceeds ``decision_log_max_bytes`` (keep N backups)."""
        if self.decision_log_path is None or self.decision_log_max_bytes <= 0:
            return
        try:
            if not self.decision_log_path.is_file():
                return
            if self.decision_log_path.stat().st_size < self.decision_log_max_bytes:
                return
            backups = max(1, self.decision_log_backup_count)
            for idx in range(backups, 0, -1):
                src = (
                    self.decision_log_path
                    if idx == 1
                    else self.decision_log_path.with_name(f"{self.decision_log_path.name}.{idx - 1}")
                )
                dst = self.decision_log_path.with_name(f"{self.decision_log_path.name}.{idx}")
                if src.exists():
                    if dst.exists():
                        dst.unlink(missing_ok=True)
                    src.replace(dst)
        except OSError as exc:
            logger.warning("Failed to rotate decision log %s: %s", self.decision_log_path, exc)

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
        record = self._build_audit_record(event, judgment, decision)
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        try:
            with self._log_lock:
                self.decision_log_path.parent.mkdir(parents=True, exist_ok=True)
                self._rotate_decision_log_if_needed()
                with self.decision_log_path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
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

    def skip_p2_noise(self, event: TriggerEvent, reason: str) -> AlertDecision:
        """Record an isolated P2 1m noise suppression decision without calling Layer 2."""
        decision = AlertDecision(
            event_id=event.event_id,
            symbol=event.symbol,
            layer1_passed=event.has_anomalies,
            layer2_passed=False,
            cooldown_active=False,
            cooldown_remaining_seconds=0.0,
            alert_sent=False,
            status="suppressed_p2_noise",
            reason=reason,
            priority=(event.priority or "P2").upper(),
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
        cd_key, cd_min = self.event_bucket(event)
        cooldown_active, remaining, cd_min = self.is_in_cooldown_for_event(event)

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

        use_card = self.should_render_card(event)
        message = (
            self.format_alert_message(event, judgment)
            if use_card
            else self.format_text_alert(event, judgment)
        )

        if self.dry_run:
            if self.record_cooldown_in_dry_run:
                self._record_event(cd_key, price=event.snapshot.price)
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

        send_meta: dict[str, object] = {
            "event_id": event.event_id,
            "sentiment": judgment.sentiment,
            "priority": tier,
            "delivery_mode": "card" if use_card else "text_only",
        }
        if use_card:
            caption, trig_tags = self.format_plain_caption(event, judgment)
            card_png = (
                self.render_event_card(event, judgment, trig_tags)
                if self.telegram_channel is not None
                else None
            )
            send_meta["card_caption"] = caption
            if card_png is not None:
                send_meta["card_image_path"] = str(card_png)

        result = self.channel.send(
            event.symbol,
            message,
            metadata=send_meta,
        )
        if result.delivered:
            self._record_event(cd_key, price=event.snapshot.price)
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
