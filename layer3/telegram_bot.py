"""Pure-Python Telegram Bot interactive listener for on-demand coin status queries.

Runs in a daemon background thread alongside Layer 1 polling with zero LLM cost.
Supports:
- /start, /help        -> welcome, Chat ID, auto-subscribe (if enabled), command guide
- /subscribe           -> subscribe current private chat or group to live alerts
- /unsubscribe         -> unsubscribe current chat from push alerts (queries still work)
- /myid                -> display current Telegram chat ID
- /list                -> summary of all watchlist coins (latest price, 24h%, SM L/S, tier)
- /risk                -> live 7-factor risk score overview across watchlist coins
- /s <SYM> | /<SYM>    -> fetch live snapshot for ANY Binance USDT-M perp using the
                          exact same Chinese template as live alerts
"""

from __future__ import annotations

import logging
import re
import threading
import time
from pathlib import Path
from typing import Any

from config.settings import Layer3Config
from config.watchlist import CoinConfig
from layer1.cycle_stage import LiveCycleDataClient, classify_cycle_stage
from layer1.poller import Layer1Poller
from layer3.alert_manager import Layer3AlertManager
from layer3.card_renderer import build_alert_card_html, prune_old_cards, render_html_to_png
from layer3.telegram import TelegramAlertChannel
from utils.models import MarketSnapshot

logger = logging.getLogger(__name__)

_SYMBOL_RE = re.compile(r"^[\w\u4e00-\u9fff]{1,16}$")

_BOT_COMMANDS: tuple[tuple[str, str], ...] = (
    ("s", "查询任意币种实时数据，例如 /s cati 或 /cati"),
    ("list", "查看当前观察名单全部币种概况"),
    ("onchain", "查看全部观察币 1h/24h 链上分列总览(已变现/换地址/吸筹)"),
    ("risk", "扫描观察名单的七维风险评分(P0/P1/P2)"),
    ("sim", "查看 1x 永续模拟实盘账本/仓位/盈亏/调仓记录"),
    ("subscribe", "订阅本对话/群组接收实时异动警报"),
    ("unsubscribe", "取消本对话/群组的实时警报推送"),
    ("myid", "查看当前对话或群组的 Chat ID"),
    ("help", "查看命令说明"),
)


class TelegramOnDemandBot:
    """Long-polling Telegram command handler sharing live Layer 1 + Layer 3 components."""

    def __init__(
        self,
        config: Layer3Config,
        channel: TelegramAlertChannel,
        poller: Layer1Poller,
        alert_manager: Layer3AlertManager,
        *,
        paper_trader: Any | None = None,
        cycle_client: LiveCycleDataClient | None = None,
    ) -> None:
        self.config = config
        self.channel = channel
        self.poller = poller
        self.alert_manager = alert_manager
        self.paper_trader = paper_trader
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._offset: int | None = None
        self._cycle_client = cycle_client or LiveCycleDataClient()

    def _is_allowed(self, chat_id: str) -> bool:
        allowed = {str(x).strip() for x in self.config.telegram_allowed_chat_ids if str(x).strip()}
        if not allowed:
            return True
        return str(chat_id).strip() in allowed

    def _find_watchlist_coin(self, symbol: str) -> CoinConfig | None:
        sym = symbol.upper()
        try:
            coins = self.poller._watchlist_loader()
        except Exception:
            return None
        for coin in coins:
            if coin.symbol.upper() == sym or coin.binance_symbol.upper() == sym:
                return coin
        return None

    def _build_delta_from_history(
        self,
        symbol: str,
        snapshot: MarketSnapshot,
    ) -> tuple[dict[str, Any], tuple[MarketSnapshot, ...]]:
        history = self.poller.detector.get_history(symbol)
        if not history:
            return {}, ()
        prev = history[-1]
        oldest = history[0]
        # Carry forward cached on-chain, microstructure, and cycle signals
        if "onchain_flow" not in snapshot.extra_signals and "onchain_flow" in prev.extra_signals:
            snapshot.extra_signals["onchain_flow"] = prev.extra_signals["onchain_flow"]
        if "onchain_flow" not in snapshot.extra_signals:
            for p in self.poller.hooks.signal_providers:
                if p.name == "onchain_flow" and hasattr(p, "get_cached_summary"):
                    cached_oc = p.get_cached_summary(symbol)
                    if cached_oc:
                        snapshot.extra_signals["onchain_flow"] = cached_oc
                    break
        if "microstructure" not in snapshot.extra_signals and "microstructure" in prev.extra_signals:
            snapshot.extra_signals["microstructure"] = prev.extra_signals["microstructure"]
        if "cycle_stage" not in snapshot.extra_signals and "cycle_stage" in prev.extra_signals:
            snapshot.extra_signals["cycle_stage"] = prev.extra_signals["cycle_stage"]

        oi_window_change_pct: float | None = None
        oi_window_minutes: int | None = None
        if oldest.open_interest > 0:
            oi_window_change_pct = round(
                (snapshot.open_interest - oldest.open_interest) / oldest.open_interest * 100.0,
                2,
            )
            elapsed_m = max(1, round((snapshot.timestamp - oldest.timestamp).total_seconds() / 60.0))
            oi_window_minutes = elapsed_m

        delta = {
            "prev_whale_long_qty": prev.whale_long_qty,
            "prev_whale_short_qty": prev.whale_short_qty,
            "prev_smart_money_ls": prev.smart_money_ls_ratio,
            "prev_top_trader_ls": prev.top_trader_long_short_ratio,
            "prev_price": prev.price,
            "oi_window_change_pct": oi_window_change_pct,
            "oi_window_minutes": oi_window_minutes,
        }
        return delta, history

    def _cmd_help(self, chat_id: str, subscribed: bool) -> str:
        try:
            coins = [c.symbol for c in self.poller._watchlist_loader()]
        except Exception:
            coins = []
        watch_str = " / ".join(coins) if coins else "暂无"
        sub_tag = "已订阅实时警报 ✅" if subscribed else "未订阅（发 /subscribe 开启）"
        return (
            "🤖 Altcoin Monitor Bot 已就绪\n"
            f"当前 Chat ID：`{chat_id}`\n"
            f"推送状态：{sub_tag}\n"
            f"观察名单：{watch_str}\n\n"
            "常用命令（0 LLM 延迟，1-2秒出数据）：\n"
            "• `/cati` 或 `/s cati` — 查任意币种实时同模板数据（支持全币安永续合约）\n"
            "• `/list` — 查看观察名单最新价格与多空概览\n"
            "• `/onchain` — 查看全部观察币 1h/24h 链上分列总览（已变现/换地址/吸筹/内部搬家）\n"
            "• `/risk` — 扫描观察名单七维风险评分（P0/P1/P2）\n"
            "• `/subscribe` / `/unsubscribe` — 开启或关闭实时警报推送\n"
            "• `/myid` — 查看本对话/群组 Chat ID\n\n"
            f"⏰ 静默规则：北京时间 {self.config.quiet_hours_start_bj:02d}:00-"
            f"{self.config.quiet_hours_end_bj:02d}:00 仅推送 P0 高危警报；随时可手动查询。"
        )

    def _cmd_list(self) -> str:
        try:
            coins = self.poller._watchlist_loader()
        except Exception as exc:
            return f"读取观察名单失败：{exc}"
        if not coins:
            return "当前观察名单为空。"

        oc_provider = None
        for p in self.poller.hooks.signal_providers:
            if p.name == "onchain_flow":
                oc_provider = p
                break

        lines = ["📋 观察名单实时概览（发 /币名 查详情）："]
        for coin in coins:
            hist = self.poller.detector.get_history(coin.symbol)
            if not hist:
                lines.append(f"• {coin.symbol}：等待首轮抓取…")
                continue
            snap = hist[-1]
            chg = (
                f"{snap.price_change_pct_24h:+.1f}%"
                if snap.price_change_pct_24h is not None
                else "n/a"
            )
            sm_ls = (
                f"巨鲸L/S {snap.smart_money_ls_ratio:.2f}"
                if snap.smart_money_ls_ratio is not None
                else (
                    f"大户L/S {snap.top_trader_long_short_ratio:.2f}"
                    if snap.top_trader_long_short_ratio is not None
                    else "L/S n/a"
                )
            )
            risk_cached = snap.extra_signals.get("risk_assessment")
            if isinstance(risk_cached, dict) and "tier" in risk_cached and "score" in risk_cached:
                risk_tier = str(risk_cached["tier"]).upper()
                risk_score = int(risk_cached["score"])
                risk_dict = risk_cached
            else:
                risk_obj = self.poller.detector.risk_scorer.evaluate(
                    snap,
                    hist[:-1],
                    self.poller.config.thresholds.with_overrides(coin.threshold_overrides),
                    coin=coin,
                )
                risk_tier = risk_obj.tier
                risk_score = risk_obj.score
                risk_dict = risk_obj.to_dict()

            launch_cached = snap.extra_signals.get("launch_assessment")
            if isinstance(launch_cached, dict) and "stage" in launch_cached:
                l_stage = str(launch_cached["stage"])
                l_conf = int(launch_cached.get("confidence_pct", launch_cached.get("score") or 0))
            else:
                launch_obj = self.poller.detector.launch_scorer.evaluate(
                    snap,
                    hist[:-1],
                    risk_assessment=risk_dict,
                    coin=coin,
                )
                l_stage = launch_obj.stage
                l_conf = launch_obj.confidence_pct

            tier_badge = "🚨P0" if risk_tier == "P0" else ("⚠️P1" if risk_tier == "P1" else "P2")
            launch_tag = (
                f"｜🚀起飞{l_conf}%" if l_stage == "IGNITION" else (
                    f"｜⚡首枪{l_conf}%" if l_stage == "PRE_LIFTOFF" else (
                        "｜🧲蓄筹" if l_stage == "BASE_WATCH" else ""
                    )
                )
            )
            cmd_hint = (
                f"/{coin.symbol.lower()}"
                if coin.symbol.isascii()
                else f"/s {coin.symbol}"
            )
            oi_usd = snap.open_interest_value or (
                snap.open_interest * snap.price if snap.price > 0 else 0.0
            )
            oi_vol_s = ""
            if oi_usd > 0 and snap.quote_volume_24h > 0:
                ratio = oi_usd / snap.quote_volume_24h
                fire = "🔥" if ratio >= 2.0 else ""
                oi_vol_s = f"｜控盘{ratio:.1f}x{fire}"
            oc_sig = (
                oc_provider.get_cached_summary(coin.symbol)
                if oc_provider is not None and hasattr(oc_provider, "get_cached_summary")
                else None
            ) or snap.extra_signals.get("onchain_flow")
            outflow_tag = ""
            if isinstance(oc_sig, dict):
                w24 = oc_sig.get("window_24h") if isinstance(oc_sig.get("window_24h"), dict) else {}
                r24 = float(w24.get("realized_usd") or oc_sig.get("realized_24h_live_usd") or 0.0)
                if r24 >= 50_000.0:
                    outflow_tag = f"｜🔴24h出货{r24 / 10_000.0:.1f}万U"
            lines.append(
                f"• {cmd_hint}  {snap.price:.6g} ({chg})｜{sm_ls}{oi_vol_s}｜{tier_badge}({risk_score}分){launch_tag}{outflow_tag}"
            )
        return "\n".join(lines)

    def _cmd_onchain(self) -> str:
        """Render a 1h + 24h bucketed on-chain overview across all watchlist coins."""
        try:
            coins = self.poller._watchlist_loader()
        except Exception as exc:
            return f"读取观察名单失败：{exc}"
        if not coins:
            return "当前观察名单为空。"

        # Look up the live OnChainSignalProvider from Layer 1 hooks so even warmup 24h data is visible!
        oc_provider = None
        for p in self.poller.hooks.signal_providers:
            if p.name == "onchain_flow":
                oc_provider = p
                break

        def _u(val: float) -> str:
            if val >= 1_000_000:
                return f"${val / 1e6:.2f}M"
            if val >= 1_000:
                return f"${val / 1e3:.1f}K"
            return f"${val:,.0f}"

        sec_1h = ["⛓️ 近 1h 链上速览："]
        sec_24h = ["\n📦 24h 链上分列（已变现 / 换地址 / 外部吸筹 / 内部搬家，不混成净额）："]
        active_24h = 0

        for coin in coins:
            sig = None
            if oc_provider is not None and hasattr(oc_provider, "get_cached_summary"):
                sig = oc_provider.get_cached_summary(coin.symbol)
            if sig is None:
                hist = self.poller.detector.get_history(coin.symbol)
                if hist:
                    sig = hist[-1].extra_signals.get("onchain_flow")

            if not isinstance(sig, dict) or not sig:
                sec_1h.append(f"• {coin.symbol} [待预热] 尚未完成首轮链上拉取")
                continue

            st = sig.get("status_1h", "平静")
            badge = "🔴" if "变现" in st else ("🟠" if "换地址" in st else ("🟢" if "吸筹" in st else "⚪"))
            sec_1h.append(f"• {badge} {coin.symbol} [{st}] {sig.get('note_1h', '')}")

            w24 = sig.get("window_24h") if isinstance(sig.get("window_24h"), dict) else {}
            r24 = float(w24.get("realized_usd") or 0)
            r24_tok = float(w24.get("realized_tokens") or 0)
            r24_pct = float(w24.get("realized_pct") or 0)
            hop2_24 = float(w24.get("hop2_realized_usd") or 0)
            d24 = float(w24.get("redistributed_usd") or 0)
            e24 = float(w24.get("external_inflow_usd") or 0)
            s24 = float(w24.get("internal_shuffle_usd") or 0)
            if any(v >= 5_000.0 for v in (r24, d24, e24, s24)):
                active_24h += 1
                p_avg = w24.get("dist_avg_price")
                p_note = w24.get("dist_price_note") or ""
                p_tail = f"｜派发均价 ${float(p_avg):.6g}({p_note})" if (p_avg and p_note) else ""
                if r24 > 0 and r24_tok > 0:
                    tok_s = self.alert_manager._fmt_coins_compact(r24_tok)
                    pct_s = f",{r24_pct:.2f}%供应" if r24_pct > 0 else ""
                    hop2_s = f",含2跳{_u(hop2_24)}" if hop2_24 >= 5_000.0 else ""
                    r24_str = f"{_u(r24)}({tok_s}{pct_s}{hop2_s})"
                else:
                    r24_str = _u(r24)
                sec_24h.append(
                    f"• {coin.symbol} ({str(sig.get('chain','')).upper()}): "
                    f"已变现 {r24_str}｜换地址(未变现) {_u(d24)}｜外部收 {_u(e24)}｜内部搬家 {_u(s24)}{p_tail}"
                )

        if active_24h == 0:
            sec_24h.append("（近 24h 观察地址暂无 >=$5K 的显著转账汇总）")
        return "\n".join(sec_1h + sec_24h)

    def _cmd_risk(self) -> str:
        try:
            coins = self.poller._watchlist_loader()
        except Exception as exc:
            return f"读取观察名单失败：{exc}"
        if not coins:
            return "当前观察名单为空。"

        lines = ["🛡️ 七维风险评分实时扫描（0-2分正常｜3-4分P1警惕｜≥5分且≥2因子P0高危）："]
        for coin in coins:
            hist = self.poller.detector.get_history(coin.symbol)
            if not hist:
                lines.append(f"• {coin.symbol}：尚未完成首轮抓取")
                continue
            snap = hist[-1]
            risk_cached = snap.extra_signals.get("risk_assessment")
            if isinstance(risk_cached, dict) and "tier" in risk_cached and "score" in risk_cached:
                r_tier = str(risk_cached["tier"]).upper()
                r_score = int(risk_cached["score"])
                r_detail = str(risk_cached.get("summary_zh") or "") or "无显著派发/砸盘风险因子"
            else:
                risk = self.poller.detector.risk_scorer.evaluate(
                    snap,
                    hist[:-1],
                    self.poller.config.thresholds.with_overrides(coin.threshold_overrides),
                    coin=coin,
                )
                r_tier = risk.tier
                r_score = risk.score
                r_detail = risk.summary_zh if risk.factors else "无显著派发/砸盘风险因子"
            badge = "🚨P0" if r_tier == "P0" else ("⚠️P1" if r_tier == "P1" else "✅P2")
            lines.append(f"• {coin.symbol} [{badge} · {r_score}分]：{r_detail}")
        return "\n".join(lines)

    def _cmd_query_symbol_rich(self, raw_symbol: str) -> tuple[str, Path | None]:
        """Fetch live snapshot and return (plain_caption_or_text, optional_png_card_path)."""
        sym = raw_symbol.strip().upper().lstrip("$")
        if sym.endswith("USDT") and len(sym) > 4:
            sym = sym[:-4]
        if not _SYMBOL_RE.match(sym):
            return f"币种格式无效：{raw_symbol}（示例：/cati 或 /s SOL）", None

        coin = self._find_watchlist_coin(sym) or CoinConfig(
            symbol=sym,
            binance_symbol=f"{sym}USDT",
        )
        try:
            snapshot = self.poller.market_client.fetch_snapshot(coin)
        except Exception as exc:
            return (
                f"查询 {sym}（{coin.binance_symbol}）失败：{exc}\n请确认该币种在币安 U 本位永续合约已上线。",
                None,
            )

        delta, history = self._build_delta_from_history(coin.symbol, snapshot)
        # Ensure microstructure signal provider populates 4H/15m/OI/L-S context for on-demand queries
        if not self.alert_manager.dry_run and "microstructure" not in snapshot.extra_signals:
            for provider in self.poller.hooks.signal_providers:
                if provider.name in {"microstructure", "cross_exchange_spot"}:
                    try:
                        sig = provider.collect(coin, snapshot, history)
                        if sig:
                            snapshot.extra_signals[provider.name] = sig
                    except Exception:
                        pass

        effective_thresholds = self.poller.config.thresholds.with_overrides(coin.threshold_overrides)
        risk = self.poller.detector.risk_scorer.evaluate(
            snapshot, history, effective_thresholds, coin=coin
        )
        launch = self.poller.detector.launch_scorer.evaluate(
            snapshot,
            history,
            risk_assessment=risk.to_dict(),
            coin=coin,
        )
        launch_dict = launch.to_dict()
        snapshot.extra_signals["launch_assessment"] = launch_dict

        # Ensure universal cycle_stage is always fresh (including for ad-hoc non-watchlist queries)
        if not self.alert_manager.dry_run:
            ctx = self._cycle_client.fetch_cycle_context(coin.binance_symbol)
            cs_dict = classify_cycle_stage(
                snapshot,
                ctx,
                microstructure=snapshot.extra_signals.get("microstructure"),
                risk=risk.to_dict(),
                coin=coin,
            ).to_dict()
            snapshot.extra_signals["cycle_stage"] = cs_dict
        else:
            cs_dict = snapshot.extra_signals.get("cycle_stage") or {}

        mult_note = ""
        if snapshot.low_30d and snapshot.low_30d > 0:
            mult_note = f"｜距30日低点 {snapshot.price / snapshot.low_30d:.2f}x"
        if risk.tier == "P0":
            title = f"【🚨 {coin.symbol} 实时查询·P0高危】"
        elif risk.tier == "P1":
            title = f"【⚠️ {coin.symbol} 实时查询·P1警惕】"
        else:
            title = f"【📊 {coin.symbol} 实时状态】"

        watch_points = self.alert_manager.build_plain_watch_points(
            snapshot,
            risk=risk.to_dict(),
        )
        wp_block = "\n".join(f"{idx}. {pt}" for idx, pt in enumerate(watch_points[:2], 1))
        verdict = (
            f"当前风险评级 {risk.tier}（{risk.score}分）{mult_note}。"
            + (f"命中因子：{risk.summary_zh}" if risk.summary_zh else "暂未命中高危派发因子。")
        )
        stage_block = ""
        if isinstance(cs_dict, dict) and cs_dict.get("stage_label_zh"):
            stage_block = (
                f"\n📍 当前阶段：{cs_dict['stage_label_zh']}\n"
                f"🧭 大资金动向：{cs_dict.get('capital_action_zh', '')}\n"
                f"🔮 接下来大概率：{cs_dict.get('next_playbook_zh', '')}\n"
            )
        launch_block = self.alert_manager.format_launch_entry_block(launch_dict, show_base_watch=True)
        has_onchain_cfg = bool(coin.custom_metadata.get("onchain"))
        outflow_line = self.alert_manager.format_24h_outflow_line(
            snapshot,
            has_onchain_config=has_onchain_cfg,
        )
        caption = self.alert_manager._fit_telegram_caption(
            [title, outflow_line, f"🧠 概览：{verdict}"],
            [stage_block, launch_block, f"👀 重点关注：\n{wp_block}" if wp_block else ""],
            limit=1024,
        )

        text_fallback = self.alert_manager.format_snapshot_report(
            coin.symbol,
            snapshot,
            delta=delta,
            risk=risk.to_dict(),
            tier=risk.tier,
            title=title,
            summary_line=(
                f"状态：风险评分 {risk.score} 分（{risk.tier}）{mult_note}"
                if risk.score > 0 or mult_note
                else "状态：常规区间（无高危风险共振）"
            ),
            has_onchain_config=has_onchain_cfg,
        )

        # Render 2x Retina PNG card when not in dry_run mock mode and cards_mode != "off"
        png_path: Path | None = None
        if not self.alert_manager.dry_run and (self.config.cards_mode or "priority").lower() != "off":
            try:
                html_str, est_h = build_alert_card_html(
                    coin.symbol,
                    snapshot,
                    delta=delta,
                    risk=risk.to_dict(),
                    tier=risk.tier,
                    verdict_text=verdict,
                    trigger_tags=[f"手动实时查询 · 风险分 {risk.score}"],
                    sentiment="bearish" if risk.tier in {"P0", "P1"} else "neutral",
                )
                safe_sym = "".join(ch if ch.isalnum() else "_" for ch in coin.symbol)
                cards_dir = Path("data/cards")
                out_path = cards_dir / f"query_{safe_sym}.png"
                png_path = render_html_to_png(html_str, out_path, width=860, height=est_h)
                prune_old_cards(
                    cards_dir,
                    keep_latest=self.config.cards_keep_latest,
                    max_age_hours=self.config.cards_max_age_hours,
                )
            except Exception as exc:
                logger.debug("On-demand PNG render failed for %s: %s", coin.symbol, exc)

        return (caption if png_path is not None else text_fallback), png_path

    def _cmd_query_symbol(self, raw_symbol: str) -> str:
        text, _ = self._cmd_query_symbol_rich(raw_symbol)
        return text

    @staticmethod
    def _normalize_command_text(raw: str) -> str | None:
        """Accept both `/cmd ...` and `@botname <symbol|cmd>` mentions in group chats."""
        text = (raw or "").strip()
        if not text:
            return None
        if text.startswith("/"):
            return text
        if text.startswith("@"):
            parts = text.split(None, 1)
            if len(parts) < 2:
                return "/help"
            rest = parts[1].strip()
            if not rest:
                return "/help"
            return rest if rest.startswith("/") else f"/{rest}"
        return None

    @staticmethod
    def _parse_command(raw_text: str) -> tuple[str, list[str]] | None:
        normalized = TelegramOnDemandBot._normalize_command_text(raw_text)
        if not normalized:
            return None
        parts = normalized.split()
        cmd_token = parts[0][1:]
        if "@" in cmd_token:
            cmd_token = cmd_token.split("@", 1)[0]
        return cmd_token.strip().lower(), parts[1:]

    def _dispatch_with_media(
        self,
        chat_id: str | int,
        text: str,
        *,
        chat_title: str = "",
        chat_type: str = "private",
    ) -> tuple[str | None, Path | None]:
        """Process one incoming command, returning (reply_text, optional_png_card)."""
        cid = str(chat_id).strip()
        parsed = self._parse_command(text)
        if parsed is None:
            return None, None
        cmd, args = parsed

        if cmd == "myid":
            return f"当前 Chat ID：`{cid}`", None

        if not self._is_allowed(cid):
            logger.warning("Blocked unauthorized Telegram chat_id=%s cmd=/%s", cid, cmd)
            return f"该对话未在白名单中（Chat ID: `{cid}`），请联系管理员添加。", None

        if cmd in {"start", "help"}:
            if self.config.telegram_auto_subscribe and not self.channel.subscribers.is_subscribed(
                cid, self.config.telegram_chat_ids
            ):
                self.channel.subscribers.subscribe(cid, label=chat_title, chat_type=chat_type)
                logger.info("Auto-subscribed Telegram chat %s (%s)", cid, chat_title or chat_type)
            subscribed = self.channel.subscribers.is_subscribed(cid, self.config.telegram_chat_ids)
            return self._cmd_help(cid, subscribed), None

        if cmd == "subscribe":
            added = self.channel.subscribers.subscribe(cid, label=chat_title, chat_type=chat_type)
            return (
                (
                    f"✅ 已订阅实时警报推送（Chat ID: `{cid}`）。\n"
                    "现在你会实时收到 altcoin 异动与 P0/P1 风险警报，随时可发 /cati 或 /list 查询。"
                    if added
                    else f"本对话（`{cid}`）已在推送订阅列表中。"
                ),
                None,
            )

        if cmd == "unsubscribe":
            removed = self.channel.subscribers.unsubscribe(cid)
            return (
                (
                    f"🔕 已取消实时警报推送（Chat ID: `{cid}`）。你仍可随时使用 /s <币名> 手动查询。"
                    if removed
                    else f"本对话（`{cid}`）不在动态订阅列表中（若在 .env 的 TELEGRAM_CHAT_IDS 中请手动移除）。"
                ),
                None,
            )

        if cmd in {"list", "watch", "watchlist"}:
            return self._cmd_list(), None

        if cmd == "risk":
            return self._cmd_risk(), None

        if cmd in {"onchain", "chain", "oc"}:
            return self._cmd_onchain(), None

        if cmd in {"sim", "portfolio", "pnl"}:
            if self.paper_trader is None:
                return "当前未启用 1x 永续模拟实盘模块。", None
            return self.paper_trader.format_telegram_report(), None

        if cmd in {"s", "status", "check", "q"}:
            if not args:
                return "请指定币种，例如：`/s cati` 或直接发 `/cati`", None
            return self._cmd_query_symbol_rich(args[0])

        if _SYMBOL_RE.match(cmd):
            return self._cmd_query_symbol_rich(cmd)

        return "未识别的命令。发 `/help` 查看用法，或直接发 `/币名`（如 `/cati`）查询实时状态。", None

    def handle_message(
        self,
        chat_id: str | int,
        text: str,
        *,
        chat_title: str = "",
        chat_type: str = "private",
    ) -> str | None:
        """Process one incoming Telegram text message and return reply text (or None)."""
        reply_text, _ = self._dispatch_with_media(
            chat_id,
            text,
            chat_title=chat_title,
            chat_type=chat_type,
        )
        return reply_text

    def _poll_loop(self) -> None:
        logger.info("Telegram on-demand bot listener started (long-polling)")
        self.channel.set_my_commands(_BOT_COMMANDS)
        consecutive_errors = 0

        while not self._stop_event.is_set():
            try:
                updates = self.channel.get_updates(offset=self._offset, timeout_seconds=25)
                consecutive_errors = 0
            except Exception as exc:
                consecutive_errors += 1
                if consecutive_errors >= 3:
                    logger.warning(
                        "Telegram getUpdates error #%d (retrying in 5s): %s",
                        consecutive_errors,
                        exc,
                    )
                else:
                    logger.debug(
                        "Transient Telegram getUpdates error #%d (retrying in 5s): %s",
                        consecutive_errors,
                        exc,
                    )
                self._stop_event.wait(5.0)
                continue

            for upd in updates:
                upd_id = upd.get("update_id")
                if isinstance(upd_id, int):
                    self._offset = upd_id + 1
                msg = upd.get("message")
                if not isinstance(msg, dict):
                    continue
                text = msg.get("text")
                chat = msg.get("chat") or {}
                chat_id = chat.get("id")
                if chat_id is None or not isinstance(text, str):
                    continue
                chat_type = str(chat.get("type") or "")
                chat_title = str(
                    chat.get("title")
                    or chat.get("username")
                    or f"{chat.get('first_name', '')} {chat.get('last_name', '')}".strip()
                )
                try:
                    reply_text, reply_img = self._dispatch_with_media(
                        chat_id,
                        text,
                        chat_title=chat_title,
                        chat_type=chat_type,
                    )
                    if reply_img is not None and reply_img.is_file():
                        ok, detail = self.channel.send_photo_to_chat(
                            chat_id, reply_img, caption=reply_text or ""
                        )
                        if not ok and reply_text:
                            ok, detail = self.channel.send_to_chat(chat_id, reply_text)
                        if not ok:
                            logger.warning("Failed to reply photo to Telegram chat %s: %s", chat_id, detail)
                    elif reply_text:
                        ok, detail = self.channel.send_to_chat(chat_id, reply_text)
                        if not ok:
                            logger.warning("Failed to reply to Telegram chat %s: %s", chat_id, detail)
                except Exception:
                    logger.exception("Error handling Telegram message from %s", chat_id)

            if not updates:
                time.sleep(0.2)

        logger.info("Telegram on-demand bot listener stopped")

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._poll_loop,
            name="telegram-on-demand-bot",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
