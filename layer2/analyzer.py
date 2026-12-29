"""Layer 2 analyzer: triggered only by Layer 1, calls local Ollama for judgment."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from config.settings import Layer2Config
from layer2.extensions import ContextSource, Layer2HookRegistry
from layer2.interface import TriggerHandler
from layer2.ollama_client import LLMClient, OllamaClient, OllamaError
from layer2.sources import build_default_sources
from utils.models import Layer2ContextItem, Layer2Judgment, TriggerEvent

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "你是三层加密货币永续合约监控系统的第 2 层（微结构信号复核与大白话翻译助手）。\n"
    "【强制语言规范】reason 和 summary 字段必须 100% 使用自然、通俗、大白话的简体中文，"
    "严禁输出英文句子，严禁出现 OI、L/S、taker、divergence、short squeeze 等英文缩写或专业术语！\n"
    "【核心职责（极其重要！）】\n"
    "1. 你判断的是「这条异动是否值得推送提醒用户（worth_alerting）」，而不是「是否建议做多买入」！\n"
    "   - 看涨机会（突破点火、打穿空头成本线、多头趋势中洗盘收回、负费率逼空、大资金净流入）→ worth_alerting=true, sentiment=\"bullish\"\n"
    "   - 看跌/避险警告（高位正资费过热、聪明钱流出、诱多陷阱、破位砸盘、随时可能强平大跌、派发风险）→ 同样极有提醒价值！必须输出 worth_alerting=true, sentiment=\"bearish\"！绝不能因为“看跌/别追/有风险”就填 false！\n"
    "   - 只有孤立微弱波动、横盘观望（sentiment=\"neutral\"，结论只是「观望/别追也不恐慌」）、无大资金配合或置信度低（<0.60）的噪声，必须填 worth_alerting=false！\n"
    "2. 严禁因为“没有搜到新闻报道”而拦截盘面或链上异动！小市值合约异动本来就极少有媒体新闻，只有命中币安官方公告时才作为额外加分/黑天鹅参考。\n"
    "3. 充分信任 Python 预计算的 smart_money_diagnosis、capital_flow_summary、microstructure（4H趋势/15m洗盘破位/12h蓄力/控盘度）、cross_exchange_spot（跨所现货基差）和 cycle_stage（周期阶段）：\n"
    "   - 【严禁方向自相矛盾】正资金费率过高（funding_extreme_high，如 >=+0.06%）代表多头拥挤与洗多/砸盘风险，绝不是逼空，sentiment 只能是 bearish 或 neutral，绝不能填 bullish！\n"
    "   - 【严禁虚报建仓】提到大资金时必须写清楚是「币安合约多单/空单」还是「链上/外所现货」以及大概多少万U；若 24h 聪明钱净流入 <10万U 或多头巨鲸仍浮亏被套，严禁说「大资金已完成建仓/随时拉升」，只能客观表述为试盘/观望！\n"
    "   - 【严禁文案与 sentiment 打架】如果 reason 里写的是出货、砸盘、回调风险、别追、避险，sentiment 必须填 bearish！\n"
    "   - 若出现 trapped_long_whales_not_bullish_support，绝不能把高位套牢多头当看涨支撑。\n"
    "   - 若为 P1 预警，重点核对 risk_assessment 的拐点/派发风险因子。\n"
    "请严格只输出一个 JSON 对象，包含字段：\n"
    '- "worth_alerting": boolean（是否值得推送提醒；看涨机会与看跌风险警告均为 true，仅纯噪声为 false）\n'
    '- "passed": boolean（与 worth_alerting 保持一致）\n'
    '- "sentiment": "bullish" | "bearish" | "neutral" | "unknown"\n'
    '- "confidence": float (0.0 到 1.0)\n'
    '- "reason": 一句极简大白话简体中文结论（<= 45 个汉字，普通人一眼看懂现在发生了什么和该买/该避险，严禁英文）\n'
    '- "summary": 一句简短中文操作/关注提示（<= 55 个汉字，严禁英文）'
)

_BEARISH_WARNING_RE = re.compile(
    r"砸盘|强平|诱多|出货|派发|暴跌|大跌|回调风险|下跌风险|别追|避险|警惕|撤退|破位"
)


class Layer2Analyzer(TriggerHandler):
    """Consumes Layer 1 TriggerEvents and produces structured Layer2Judgments."""

    def __init__(
        self,
        config: Layer2Config,
        *,
        llm_client: LLMClient | None = None,
        sources: Sequence[ContextSource] | None = None,
        hooks: Layer2HookRegistry | None = None,
    ) -> None:
        self.config = config
        self.llm_client = llm_client or OllamaClient(config)
        self.hooks = hooks or Layer2HookRegistry()
        self._sources: list[ContextSource] = (
            list(sources) if sources is not None else build_default_sources(config)
        )
        for ext_source in self.hooks.context_sources:
            if ext_source not in self._sources:
                self._sources.append(ext_source)

    def _run_enrichers(self, event: TriggerEvent) -> None:
        for enricher in self.hooks.trigger_enrichers:
            try:
                enrichment = enricher.enrich(event)
            except Exception:
                logger.exception(
                    "Layer 2 trigger enricher '%s' failed for %s", enricher.name, event.symbol
                )
                continue
            if enrichment:
                event.extra_context.setdefault("enrichments", {})[enricher.name] = enrichment

    def _collect_context(self, event: TriggerEvent) -> tuple[list[Layer2ContextItem], list[str]]:
        sources_checked = [source.name for source in self._sources]
        if not self._sources:
            return [], sources_checked

        def _fetch_one(source: ContextSource) -> list[Layer2ContextItem]:
            try:
                return source.fetch(event, self.config.lookback_hours)
            except Exception:
                logger.exception(
                    "Layer 2 context source '%s' failed for %s", source.name, event.symbol
                )
                return []

        items: list[Layer2ContextItem] = []
        max_workers = min(8, len(self._sources))
        if max_workers <= 1:
            for source in self._sources:
                items.extend(_fetch_one(source))
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                for fetched in pool.map(_fetch_one, self._sources):
                    items.extend(fetched)
        return items, sources_checked

    def _build_user_prompt(
        self,
        event: TriggerEvent,
        context_items: Sequence[Layer2ContextItem],
    ) -> str:
        snap = event.snapshot
        ref_px = snap.ref_minute_price or snap.price
        long_notional = round(snap.whale_long_qty * ref_px, 2) if (snap.whale_long_qty and ref_px > 0) else None
        short_notional = round(snap.whale_short_qty * ref_px, 2) if (snap.whale_short_qty and ref_px > 0) else None
        capital_flow_summary = {
            "venue": "Binance USDT-M Futures Smart Money",
            "whale_long_count": snap.whale_long_count,
            "whale_long_notional_usd": long_notional,
            "whale_long_avg_price": snap.whale_long_avg_price,
            "whale_long_pnl_pct": (
                round((snap.price / snap.whale_long_avg_price - 1.0) * 100.0, 2)
                if (snap.whale_long_avg_price and snap.whale_long_avg_price > 0)
                else None
            ),
            "whale_short_count": snap.whale_short_count,
            "whale_short_notional_usd": short_notional,
            "whale_short_avg_price": snap.whale_short_avg_price,
            "whale_short_pnl_pct": (
                round((1.0 - snap.price / snap.whale_short_avg_price) * 100.0, 2)
                if (snap.whale_short_avg_price and snap.whale_short_avg_price > 0)
                else None
            ),
            "dominant_whale_side": (
                "long"
                if (long_notional and short_notional and long_notional > short_notional * 1.15)
                else (
                    "short"
                    if (long_notional and short_notional and short_notional > long_notional * 1.15)
                    else "balanced"
                )
            ),
            "smart_money_net_1h_usd": snap.smart_money_net_1h_usd,
            "smart_money_net_24h_usd": snap.smart_money_net_24h_usd,
        }
        snap_compact = {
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
            "liq_long_usd": snap.liq_long_usd,
            "liq_short_usd": snap.liq_short_usd,
            "low_30d": snap.low_30d,
            "high_30d": snap.high_30d,
            "daily_upper_wick_pct": snap.daily_upper_wick_pct,
        }
        anomalies_compact = [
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
        risk_ctx = event.extra_context.get("risk_assessment") or snap.extra_signals.get("risk_assessment")
        launch_ctx = event.extra_context.get("launch_assessment") or snap.extra_signals.get("launch_assessment")
        cs_raw = snap.extra_signals.get("cycle_stage")
        cs_compact = (
            {
                "stage_code": cs_raw.get("stage_code"),
                "stage_label_zh": cs_raw.get("stage_label_zh"),
                "mult_90d": cs_raw.get("mult_90d"),
                "defense_price": cs_raw.get("defense_price"),
                "next_milestone_price": cs_raw.get("next_milestone_price"),
            }
            if isinstance(cs_raw, dict)
            else None
        )
        payload = {
            "symbol": event.symbol,
            "binance_symbol": event.binance_symbol,
            "priority": event.priority,
            "triggered_at": event.triggered_at.isoformat(),
            "layer1_anomalies": anomalies_compact,
            "capital_flow_summary": capital_flow_summary,
            "metrics_snapshot": snap_compact,
            "metrics_delta": event.extra_context.get("metrics_delta") or {},
            "smart_money_diagnosis": event.extra_context.get("smart_money_diagnosis") or {},
            "risk_assessment": risk_ctx,
            "launch_assessment": launch_ctx,
            "cycle_stage": cs_compact,
            "recent_context_items": [
                {
                    "source": item.source,
                    "title": item.title,
                    "summary": item.summary,
                    "metadata": item.metadata,
                }
                for item in context_items
            ],
        }
        return (
            "请评估以下第 1 层异动事件，并严格用简体中文返回 JSON（reason 与 summary 必须是通俗中文，禁止英文）：\n"
            + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        )

    @staticmethod
    def _parse_confidence(raw: Any) -> float:
        if isinstance(raw, (int, float)):
            val = float(raw)
            if val > 1.0 and val <= 100.0:
                val /= 100.0
            return max(0.0, min(1.0, val))
        if isinstance(raw, str):
            text = raw.strip().lower()
            word_map = {"high": 0.85, "medium": 0.60, "moderate": 0.60, "low": 0.30}
            if text in word_map:
                return word_map[text]
            if text.endswith("%"):
                try:
                    return max(0.0, min(1.0, float(text[:-1].strip()) / 100.0))
                except ValueError:
                    return 0.0
            try:
                val = float(text)
                if val > 1.0 and val <= 100.0:
                    val /= 100.0
                return max(0.0, min(1.0, val))
            except ValueError:
                return 0.0
        return 0.0

    def _parse_judgment(
        self,
        event: TriggerEvent,
        raw_response: str,
        sources_checked: list[str],
    ) -> Layer2Judgment:
        try:
            data: dict[str, Any] = json.loads(raw_response)
        except json.JSONDecodeError as exc:
            return Layer2Judgment(
                event_id=event.event_id,
                symbol=event.symbol,
                passed=False,
                reason=f"Failed to parse Ollama JSON output: {exc}",
                sentiment="unknown",
                confidence=0.0,
                summary="",
                sources_checked=sources_checked,
                model=self.llm_client.model_name,
                raw_response=raw_response,
            )

        raw_passed = bool(
            data.get("worth_alerting")
            if "worth_alerting" in data
            else data.get("passed", False)
        )
        confidence = self._parse_confidence(data.get("confidence", 0.0))

        sentiment_raw = str(data.get("sentiment", "unknown")).strip().lower()
        sentiment_aliases = {
            "positive": "bullish",
            "long": "bullish",
            "negative": "bearish",
            "short": "bearish",
            "mixed": "neutral",
        }
        sentiment = sentiment_aliases.get(sentiment_raw, sentiment_raw)
        if sentiment not in {"bullish", "bearish", "neutral", "unknown"}:
            sentiment = "unknown"

        reason = str(data.get("reason", "")).strip() or "检测到有效盘面异动，建议重点关注。"
        summary = str(data.get("summary", "")).strip()

        # Hard Chinese-language guard: if local LLM drifts into English, replace with
        # a deterministic plain-Chinese sentence so English never leaks to Telegram.
        if not re.search(r"[\u4e00-\u9fff]", reason):
            dir_zh = {
                "bullish": "偏多发力，短线有向上突破或逼空迹象",
                "bearish": "偏空承压，短线需防范回撤或砸盘风险",
                "neutral": "多空博弈加剧，大波动临近",
            }.get(sentiment, "出现明显资金与盘口异动")
            reason = f"{event.symbol} 触发关键异动，整体{dir_zh}，请结合下方看板核对关键价位。"
        if summary and not re.search(r"[\u4e00-\u9fff]", summary):
            summary = reason

        # Deterministic sentiment consistency guard:
        # 1) Never allow sentiment="bullish" when the LLM's own Chinese reason warns of dump/distribution.
        hit_rules = {h.rule_name for h in event.anomalies}
        if sentiment == "bullish" and _BEARISH_WARNING_RE.search(reason) and not re.search(
            r"看涨|看多|做多|突破|逼空|主升|吸筹|拉升|延续上涨|趋势向上|持续买入|仍偏多|健康",
            reason,
        ):
            logger.info(
                "L2 sentiment guard flipped contradictory bullish->bearish for %s: %s",
                event.symbol,
                reason,
            )
            sentiment = "bearish"
        # 2) Extreme positive funding alone with non-positive Smart Money / selling pressure is never bullish.
        if (
            sentiment == "bullish"
            and hit_rules == {"funding_extreme_high"}
            and (
                (event.snapshot.smart_money_net_1h_usd is not None and event.snapshot.smart_money_net_1h_usd <= 0)
                or (event.snapshot.taker_buy_sell_ratio is not None and event.snapshot.taker_buy_sell_ratio <= 0.75)
            )
        ):
            logger.info(
                "L2 sentiment guard clamped funding_extreme_high bullish->bearish for %s",
                event.symbol,
            )
            sentiment = "bearish"
        # 3) External spot dump divergence is strictly bearish.
        if sentiment == "bullish" and ("cross_exchange_spot_dump" in hit_rules):
            sentiment = "bearish"
        # 4) Suppress pure neutral sideways "wait and see" noise on P2 unless it's an explicit coil/milestone/launch.
        _NEUTRAL_ALLOWED_RULES = {
            "stealth_oi_compression",
            "concentration_ignition",
            "milestone_cycle_multiple",
            "milestone_90d_high",
            "launch_pre_liftoff",
            "launch_ignition",
        }
        if (
            raw_passed
            and sentiment == "neutral"
            and (event.priority or "P2").upper() == "P2"
            and not (hit_rules & _NEUTRAL_ALLOWED_RULES)
        ):
            logger.info(
                "L2 neutral-noise filter suppressed P2 sideways watch for %s (rules=%s): %s",
                event.symbol,
                sorted(hit_rules),
                reason,
            )
            raw_passed = False

        # Safety net: prevent local 9B LLM from swallowing high-conviction bearish/risk
        # warnings by confusing "do not buy" with "worth_alerting=False".
        if (
            not raw_passed
            and sentiment == "bearish"
            and confidence >= max(0.70, self.config.min_confidence)
            and _BEARISH_WARNING_RE.search(reason)
        ):
            logger.info(
                "L2 safety-net rescued high-confidence bearish warning for %s (conf=%.2f): %s",
                event.symbol,
                confidence,
                reason,
            )
            raw_passed = True

        passed = raw_passed and confidence >= self.config.min_confidence
        if raw_passed and not passed:
            reason = (
                f"{reason} (Rejected: confidence {confidence:.2f} "
                f"< min {self.config.min_confidence:.2f})"
            )

        return Layer2Judgment(
            event_id=event.event_id,
            symbol=event.symbol,
            passed=passed,
            reason=reason,
            sentiment=sentiment,
            confidence=confidence,
            summary=summary,
            sources_checked=sources_checked,
            model=self.llm_client.model_name,
            raw_response=raw_response,
        )

    def handle_trigger(self, event: TriggerEvent) -> Layer2Judgment:
        if not self.config.enabled:
            return Layer2Judgment(
                event_id=event.event_id,
                symbol=event.symbol,
                passed=False,
                reason="Layer 2 is disabled in configuration.",
                model=self.llm_client.model_name,
            )

        self._run_enrichers(event)
        context_items, sources_checked = self._collect_context(event)
        user_prompt = self._build_user_prompt(event, context_items)

        try:
            raw_response = self.llm_client.generate_json(SYSTEM_PROMPT, user_prompt)
        except OllamaError as exc:
            logger.warning("Layer 2 Ollama call failed for %s: %s", event.symbol, exc)
            return Layer2Judgment(
                event_id=event.event_id,
                symbol=event.symbol,
                passed=False,
                reason=f"Ollama unavailable: {exc}",
                sentiment="unknown",
                confidence=0.0,
                sources_checked=sources_checked,
                model=self.llm_client.model_name,
            )

        judgment = self._parse_judgment(event, raw_response, sources_checked)
        logger.info(
            "L2 JUDGMENT [%s] %s | passed=%s | sentiment=%s | conf=%.2f | reason=%s",
            event.event_id,
            event.symbol,
            judgment.passed,
            judgment.sentiment,
            judgment.confidence,
            judgment.reason,
        )
        return judgment
