"""HTML-to-PNG financial card renderer for Layer 3 alerts (pure Python stdlib + local Chrome/Edge).

Renders structured market metrics into a crisp 2x Retina dark-mode dashboard PNG
with automatic visual highlighting on every metric group that triggered an anomaly.
Zero third-party Python dependencies and zero LLM image-generation artifacts.
"""

from __future__ import annotations

import html
import logging
import shutil
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from utils.models import AnomalyHit, MarketSnapshot

logger = logging.getLogger(__name__)

_TZ_BEIJING = timezone(timedelta(hours=8))

_BROWSER_CANDIDATES: tuple[str, ...] = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)


def find_headless_browser() -> str | None:
    """Locate a local Chromium/Chrome/Edge executable for headless HTML->PNG capture."""
    for candidate in _BROWSER_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    for name in ("chrome", "google-chrome", "chromium", "msedge"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _fmt_wan(qty: float | None) -> str:
    if qty is None:
        return "不可用"
    if abs(qty) >= 100_000_000.0:
        return f"{qty / 100_000_000.0:,.2f}亿枚"
    return f"{qty / 10_000.0:,.2f}万枚"


def _fmt_usd(usd: float | None, *, signed: bool = False) -> str:
    if usd is None:
        return "不可用"
    abs_u = abs(usd)
    sign = "-" if usd < 0 else ("+" if signed and usd > 0 else "")
    if abs_u >= 100_000_000.0:
        return f"{sign}${abs_u / 100_000_000.0:,.2f}亿"
    if abs_u >= 10_000.0:
        return f"{sign}${abs_u / 10_000.0:,.2f}万"
    return f"{sign}${abs_u:,.0f}"


def _fmt_ts_bj(ts_ms: int | None) -> str:
    if ts_ms is None:
        return "不可用"
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).astimezone(_TZ_BEIJING)
    return dt.strftime("%H:%M")


def _detect_highlights(
    anomalies: list[AnomalyHit],
    snap: MarketSnapshot,
    risk: dict[str, Any],
) -> set[str]:
    """Determine which dashboard cards should be visually highlighted.

    Strict rule for live alerts (when ``anomalies`` is non-empty):
    ONLY highlight the card(s) directly responsible for the active trigger(s) or
    active P0/P1 risk factors (risk.score >= 3). Never light up unrelated cards
    (e.g., low-volume Taker noise or static underwater shorts with zero change).

    For manual on-demand queries (``anomalies`` is empty), highlight only genuine
    high-signal extremes so the snapshot stays easy to scan.
    """
    hl: set[str] = set()
    rules = {h.rule_name for h in anomalies}

    if rules & {"price_change", "shakeout_recovery", "solid_breakdown"}:
        hl.add("header")
    if rules & {"volume_spike", "open_interest_spike", "stealth_oi_compression"}:
        hl.add("oi")
    if rules & {"long_short_ratio", "smart_money_proxy"}:
        hl.add("sentiment")
    if rules & {
        "funding_extreme_high",
        "funding_squeeze_fuel",
        "concentration_ignition",
        "milestone_cycle_multiple",
        "milestone_90d_high",
    }:
        hl.add("funding")
    if rules & {"short_cost_breakout"}:
        hl.add("whale_short")
    if rules & {
        "onchain_cex_inflow",
        "onchain_cex_outflow",
        "onchain_split",
        "onchain_redistribute",
        "onchain_large_transfer",
    }:
        hl.add("onchain")
    if rules & {"cross_exchange_spot_dump", "cross_exchange_spot_divergence"}:
        hl.add("cross_exchange")
    if rules & {"launch_pre_liftoff", "launch_ignition"}:
        hl.add("launch")
    if rules & {"risk_critical", "risk_pivot_warning"} or int(risk.get("score") or 0) >= 3:
        hl.add("risk")
        risk_codes = {
            str(f.get("code") or "")
            for f in (risk.get("factors") or [])
            if isinstance(f, dict)
        }
        if risk_codes & {"whale_cost_breakdown", "whale_long_reduction"}:
            hl.add("whale_long")
        if risk_codes & {"oi_unwind_drop"}:
            hl.add("oi")
        if risk_codes & {"smart_money_exit_retail_crowd", "aggressive_sell_dump"}:
            hl.add("sentiment")
        if risk_codes & {"extreme_positive_funding", "elevated_positive_funding"}:
            hl.add("funding")
        if risk_codes & {"onchain_cex_inflow", "onchain_cex_inflow_early", "onchain_realized_24h", "onchain_split"}:
            hl.add("onchain")
        if risk_codes & {"cross_exchange_spot_dump_extreme", "cross_exchange_spot_dump", "cross_exchange_spot_divergence"}:
            hl.add("cross_exchange")

    # Conservative contextual auto-highlights ONLY for manual on-demand queries (no active trigger)
    if not anomalies:
        if snap.funding_rate is not None and (snap.funding_rate <= -0.0003 or snap.funding_rate >= 0.0006):
            hl.add("funding")
        if snap.smart_money_net_1h_usd is not None and abs(snap.smart_money_net_1h_usd) >= 50_000.0:
            hl.add("sentiment")
        if snap.liq_covered_minutes and ((snap.liq_long_usd or 0) >= 50_000 or (snap.liq_short_usd or 0) >= 50_000):
            hl.add("liq")
        if snap.whale_long_avg_price and snap.whale_long_avg_price > 0:
            l_pnl = (snap.price / snap.whale_long_avg_price - 1.0) * 100.0
            if l_pnl <= -20.0:
                hl.add("whale_long")

    return hl


def _detect_trigger_rows(anomalies: list[AnomalyHit], risk: dict[str, Any]) -> set[str]:
    """Identify the exact metric row(s) inside cards that triggered the alert."""
    rows: set[str] = set()
    for hit in anomalies:
        r = hit.rule_name
        meta = hit.metadata or {}
        if r in {"funding_extreme_high", "funding_squeeze_fuel"}:
            rows.add("funding_rate")
        elif r == "concentration_ignition":
            rows.add("concentration")
        elif r in {"milestone_cycle_multiple", "milestone_90d_high"}:
            rows.add("cycle_pos")
        elif r == "short_cost_breakout":
            rows.add("short_cost")
        elif r == "volume_spike":
            rows.add("vol_1m")
        elif r == "open_interest_spike":
            rows.add("oi_chg")
        elif r == "stealth_oi_compression":
            rows.add("stealth_12h")
        elif r == "long_short_ratio":
            rows.add("ls_ratio")
        elif r == "smart_money_proxy":
            if meta.get("proxy") == "taker_imbalance":
                rows.add("taker")
            else:
                rows.add("ls_ratio")
    if int(risk.get("score") or 0) >= 3:
        rc = {str(f.get("code") or "") for f in (risk.get("factors") or []) if isinstance(f, dict)}
        if rc & {"extreme_positive_funding", "elevated_positive_funding"}:
            rows.add("funding_rate")
        if rc & {"whale_cost_breakdown"}:
            rows.add("long_cost")
        if rc & {"oi_unwind_drop"}:
            rows.add("oi_chg")
        if rc & {"smart_money_exit_retail_crowd"}:
            rows.add("sm_1h")
        if rc & {"aggressive_sell_dump"}:
            rows.add("taker")
    return rows


def _format_card_trigger_reasons(anomalies: list[AnomalyHit], snap: MarketSnapshot) -> list[str]:
    """Build crisp value-backed trigger lines for the top banner of the PNG card."""
    out: list[str] = []
    for hit in anomalies[:3]:
        r = hit.rule_name
        val = hit.current_value
        thr = hit.threshold
        meta = hit.metadata or {}
        if r == "funding_extreme_high":
            fr_p = float(meta.get("funding_rate_pct") or val or 0.0)
            out.append(f"当前资金费率 {fr_p:+.4f}% ≥ 阈值 +{thr:.3f}%")
        elif r == "funding_squeeze_fuel":
            fr_p = float(meta.get("funding_rate_pct") or val or 0.0)
            out.append(f"负资金费率 {fr_p:+.4f}% ≤ 阈值 {thr:+.3f}%")
        elif r == "volume_spike":
            out.append(f"1m成交 {_fmt_usd(snap.interval_volume)}（达均量 {val:.2f}倍 ≥ {thr:.1f}倍）")
        elif r == "price_change":
            out.append(f"1m价格异动 {val:+.2f}%（阈值 ±{thr:.1f}%）")
        elif r == "open_interest_spike":
            out.append(f"持仓 OI 变动 {val:+.2f}%（阈值 ±{thr:.1f}%）")
        elif r == "long_short_ratio":
            out.append(f"散户多空比异动 {val:.2f}（阈值 {thr:.2f}）")
        elif r == "smart_money_proxy":
            if meta.get("proxy") == "taker_imbalance":
                out.append(f"主动买卖比(Taker) {val:.2f}（1m成交 {_fmt_usd(snap.interval_volume)}）")
            else:
                out.append(f"大户多空背离变动 {val:+.1f}pp（阈值 ±{thr:.1f}pp）")
        elif r == "short_cost_breakout":
            s_avg = float(meta.get("whale_short_avg_price") or 0.0)
            out.append(f"现价 ${snap.price:.6g} 打穿空头均价 ${s_avg:.6g}")
        elif r in {"launch_ignition", "launch_pre_liftoff"}:
            conf = int(meta.get("confidence_pct") or val or 0)
            out.append(f"起飞置信度 {conf}%（≥ 推送阈值 {int(thr)}%）")
        elif r in {"risk_critical", "risk_pivot_warning"}:
            sc = int(meta.get("score") or val or 0)
            out.append(f"逃顶风险分 {sc}分（≥ {int(thr)}分：{meta.get('summary_zh', '')}）")
        elif r in {"cross_exchange_spot_dump", "cross_exchange_spot_divergence"}:
            venue = str(meta.get("lead_venue") or "外所现货")
            prem = float(meta.get("effective_premium_pct") or val or 0.0)
            out.append(f"{venue}现货折价 {prem:.1f}%（≥ 阈值 {thr:.1f}%）")
        elif r.startswith("onchain_"):
            usd = float(meta.get("usd") or val or 0.0)
            pct = float(meta.get("supply_pct") or 0.0)
            out.append(f"链上异动 {r}（约{_fmt_usd(usd)} / 占比{pct:.2f}%）")
        else:
            out.append(hit.description[:80])
    return out


def build_alert_card_html(
    symbol: str,
    snap: MarketSnapshot,
    *,
    anomalies: list[AnomalyHit] | None = None,
    delta: dict[str, Any] | None = None,
    risk: dict[str, Any] | None = None,
    tier: str = "P2",
    headline: str = "",
    verdict_text: str = "",
    trigger_tags: list[str] | None = None,
    sentiment: str = "neutral",
) -> tuple[str, int]:
    """Generate a self-contained HTML financial card and estimated pixel height."""
    anomalies = anomalies or []
    delta = delta or {}
    risk = risk or {}
    tier_u = (tier or "P2").upper()
    hl = _detect_highlights(anomalies, snap, risk)
    hit_rows = _detect_trigger_rows(anomalies, risk)
    rules_set = {h.rule_name for h in anomalies}

    fetch_bj = snap.timestamp.astimezone(_TZ_BEIJING)
    fetch_str = fetch_bj.strftime("%m-%d %H:%M:%S")
    ref_price = snap.ref_minute_price or snap.price
    chg24 = snap.price_change_pct_24h
    chg24_str = f"{chg24:+.2f}%" if chg24 is not None else "n/a"
    chg24_cls = "pos" if (chg24 or 0) >= 0 else "neg"

    # Theme accent by priority / sentiment
    if tier_u == "P0":
        badge_text, badge_cls = "🚨 P0 高危·疑似派发砸盘", "badge-red"
    elif "launch_ignition" in rules_set:
        badge_text, badge_cls = "🚀 主升确认·高置信起飞", "badge-green"
    elif "launch_pre_liftoff" in rules_set:
        badge_text, badge_cls = "⚡ 即将起飞·首枪埋伏", "badge-green"
    elif tier_u == "P1":
        badge_text, badge_cls = "⚠️ P1 拐点警惕", "badge-amber"
    elif "shakeout_recovery" in rules_set:
        badge_text, badge_cls = "⚡ 疑似插针洗盘·V反", "badge-cyan"
    elif "stealth_oi_compression" in rules_set:
        badge_text, badge_cls = "🔋 静默蓄力·变盘前夕", "badge-purple"
    elif sentiment == "bullish":
        badge_text, badge_cls = "📈 异动·偏多关注", "badge-green"
    elif sentiment == "bearish":
        badge_text, badge_cls = "📉 异动·偏空警惕", "badge-red"
    else:
        badge_text, badge_cls = "📊 异动监控看板", "badge-blue"

    # Whale long & short calculations
    def _side_metrics(qty, prev_qty, cnt, win_cnt, avg_px, is_long: bool):
        notional = (qty * ref_price) if (qty is not None and ref_price > 0) else None
        if qty is not None and prev_qty is not None and prev_qty > 0:
            dq = qty - prev_qty
            dpct = dq / prev_qty * 100.0
            dusd = dq * ref_price if ref_price > 0 else None
            delta_str = f"{dq / 10_000.0:+,.2f}万枚 ({dpct:+.2f}%, {_fmt_usd(dusd, signed=True)})"
            delta_cls = "pos" if dq >= 0 else "neg"
        else:
            delta_str = "较上轮 暂无基线"
            delta_cls = "muted"
        win_pct = round(win_cnt / cnt * 100.0) if (cnt and cnt > 0 and win_cnt is not None) else None
        if avg_px and avg_px > 0:
            pnl = ((snap.price / avg_px - 1.0) if is_long else (1.0 - snap.price / avg_px)) * 100.0
            avg_str = f"{avg_px:.6g}"
            pnl_str = f"{pnl:+.1f}%"
            pnl_cls = "pos" if pnl >= 0 else "neg"
        else:
            avg_str, pnl_str, pnl_cls = "不可用", "", "muted"
        return notional, delta_str, delta_cls, win_pct, avg_str, pnl_str, pnl_cls

    l_not, l_dstr, l_dcls, l_wpct, l_avg, l_pnl, l_pcls = _side_metrics(
        snap.whale_long_qty, delta.get("prev_whale_long_qty"),
        snap.whale_long_count, snap.whale_long_profit_count, snap.whale_long_avg_price, True
    )
    s_not, s_dstr, s_dcls, s_wpct, s_avg, s_pnl, s_pcls = _side_metrics(
        snap.whale_short_qty, delta.get("prev_whale_short_qty"),
        snap.whale_short_count, snap.whale_short_profit_count, snap.whale_short_avg_price, False
    )

    # Sentiment & Smart Money flows
    curr_wls = snap.smart_money_ls_ratio if snap.smart_money_ls_ratio is not None else snap.top_trader_long_short_ratio
    prev_wls = delta.get("prev_smart_money_ls") if snap.smart_money_ls_ratio is not None else delta.get("prev_top_trader_ls")
    wls_str = (
        f"{prev_wls:.2f} → {curr_wls:.2f}"
        if (curr_wls is not None and prev_wls is not None)
        else (f"{curr_wls:.2f}" if curr_wls is not None else "不可用")
    )
    retail_str = f"{snap.long_short_ratio:.2f}" if snap.long_short_ratio is not None else "不可用"
    top_pos_str = f"{snap.top_trader_long_short_ratio:.2f}" if snap.top_trader_long_short_ratio is not None else "不可用"
    taker_str = f"{snap.taker_buy_sell_ratio:.2f}" if snap.taker_buy_sell_ratio is not None else "不可用"
    taker_cls = "pos" if (snap.taker_buy_sell_ratio or 1.0) >= 1.3 else ("neg" if (snap.taker_buy_sell_ratio or 1.0) <= 0.7 else "")

    n1h_cls = "pos" if (snap.smart_money_net_1h_usd or 0) >= 0 else "neg"
    n24_cls = "pos" if (snap.smart_money_net_24h_usd or 0) >= 0 else "neg"
    oi_share_str = f"{snap.whale_long_oi_share_pct:.1f}%" if snap.whale_long_oi_share_pct is not None else "不可用"

    # Funding & Concentration
    if snap.funding_rate is not None:
        fr_pct = snap.funding_rate * 100.0
        fr_ann = fr_pct * 3 * 365
        fr_str = f"{fr_pct:+.4f}%"
        fr_ann_str = f"年化 {fr_ann:+.1f}%"
        fr_cls = "neg" if fr_pct <= -0.02 else ("amber" if fr_pct >= 0.05 else "")
    else:
        fr_str, fr_ann_str, fr_cls = "不可用", "", "muted"

    oi_usd = snap.open_interest_value or (snap.open_interest * ref_price if ref_price > 0 else None)
    oi_vol_ratio = (round(oi_usd / snap.quote_volume_24h, 2) if (oi_usd and snap.quote_volume_24h > 0) else None)
    ms = snap.extra_signals.get("microstructure") or {}
    ts24_raw = ms.get("taker_sell_24h_usd") if isinstance(ms, dict) else None
    tn24_raw = ms.get("taker_net_24h_usd") if isinstance(ms, dict) else None
    ts24_share = ms.get("taker_sell_share_24h_pct") if isinstance(ms, dict) else None
    if ts24_raw is not None:
        share_s = f" ({float(ts24_share):.1f}%)" if ts24_share is not None else ""
        ts24_str = f"{_fmt_usd(float(ts24_raw))}{share_s}"
    else:
        ts24_str = "NA"
    if tn24_raw is not None:
        tn24_val = float(tn24_raw)
        tn24_str = _fmt_usd(tn24_val, signed=True)
        tn24_cls = "pos" if tn24_val >= 0 else "neg"
    else:
        tn24_str = "NA"
        tn24_cls = "muted"
    if ms.get("oi_to_24h_vol_ratio") is not None:
        oi_vol_ratio = float(ms["oi_to_24h_vol_ratio"])
    if oi_vol_ratio is not None:
        conc_tag = "🔥超高控盘" if oi_vol_ratio >= 2.0 else ("⚠️偏高控盘" if oi_vol_ratio >= 1.2 else "常规换手")
        conc_str = f"{oi_vol_ratio:.2f}x"
        conc_cls = "amber" if oi_vol_ratio >= 2.0 else ""
    else:
        conc_tag, conc_str, conc_cls = "", "不可用", "muted"

    reg_map = {"bullish": ("4H 多头排列", "pos"), "bearish": ("4H 空头排列", "neg"), "neutral": ("4H 区间震荡", "amber")}
    reg_lbl, reg_cls = reg_map.get(str(ms.get("regime_4h") or ""), ("4H 趋势待更新", "muted"))

    # OI & 30d Position & Liquidations
    oi_win_chg = delta.get("oi_window_change_pct")
    oi_win_m = delta.get("oi_window_minutes")
    oi_chg_str = f"较{oi_win_m}m前 {oi_win_chg:+.2f}%" if (oi_win_chg is not None and oi_win_m is not None) else "窗口变化待累积"
    low30_mult = (snap.price / snap.low_30d) if (snap.low_30d and snap.low_30d > 0) else None
    low30_str = f"距30日低点 {low30_mult:.2f}x" if low30_mult is not None else "30日位置待更新"
    s12_str = (
        f"12h 价{float(ms['px_change_12h_pct']):+.1f}% / OI{float(ms['oi_change_12h_pct']):+.1f}%"
        if (ms.get("px_change_12h_pct") is not None and ms.get("oi_change_12h_pct") is not None)
        else ""
    )

    cov = snap.liq_covered_minutes or 0
    win_m = snap.liq_window_minutes
    liq_l_str = _fmt_usd(snap.liq_long_usd) if (cov > 0 and snap.liq_long_usd is not None) else "0 / 暂无"
    liq_s_str = _fmt_usd(snap.liq_short_usd) if (cov > 0 and snap.liq_short_usd is not None) else "0 / 暂无"

    # Trigger pills HTML
    pills_html = ""
    if trigger_tags:
        pills_html = "".join(
            f'<span class="trig-pill">⚡ {html.escape(t)}</span>' for t in trigger_tags[:4]
        )

    # Optional risk / onchain alert strip (never show low-score risk banner on Launch cards!)
    risk_score = int(risk.get("score") or 0)
    risk_summary = str(risk.get("summary_zh") or "").strip()
    is_launch_card = bool(rules_set & {"launch_pre_liftoff", "launch_ignition"}) and tier_u != "P0"
    risk_banner_html = ""
    extra_height = 0
    if risk_score > 0 and risk_summary and not (is_launch_card and risk_score < 3):
        rb_cls = "banner-red" if tier_u == "P0" else "banner-amber"
        res_dims = risk.get("resonance_dims")
        dim_tag = f"{res_dims}/3 维共振 · " if isinstance(res_dims, int) and res_dims > 0 else ""
        risk_banner_html = f"""
        <div class="alert-banner {rb_cls}">
          <div class="banner-title">🛡️ 多维风险评估：{html.escape(tier_u)}（{html.escape(dim_tag)}综合风险分 {risk_score}）</div>
          <div class="banner-body">{html.escape(risk_summary)}</div>
        </div>
        """
        extra_height += 76

    cx_sig = snap.extra_signals.get("cross_exchange_spot")
    cx_banner_html = ""
    if isinstance(cx_sig, dict) and cx_sig.get("status") not in (None, "unavailable"):
        eff_p = float(cx_sig.get("effective_premium_pct") or 0.0)
        lead_v = html.escape(str(cx_sig.get("lead_venue") or "外所"))
        lead_px = float(cx_sig.get("lead_price") or 0.0)
        vwap_px = float(cx_sig.get("vwap_price") or lead_px)
        ext_vol = float(cx_sig.get("external_spot_vol_24h_usd") or 0.0)
        bn_spot_tag = "含币安现货" if cx_sig.get("has_binance_spot") else "无币安现货(纯合约)"
        if eff_p >= 8.0 or cx_sig.get("status") == "critical":
            cx_cls, cx_state = "banner-red", f"🚨 外所大幅折价砸盘 ({eff_p:+.1f}%)"
        elif eff_p >= 4.0 or cx_sig.get("status") == "warning":
            cx_cls, cx_state = "banner-amber", f"⚠️ 外所折价预警 ({eff_p:+.1f}%)"
        else:
            cx_cls, cx_state = "banner-purple", f"基差正常 ({eff_p:+.1f}%)"
        venues_bits = [
            f"{html.escape(str(v.get('venue', '')))} ${float(v.get('price') or 0):.6g}({_fmt_usd(v.get('quote_vol_24h'))})"
            for v in (cx_sig.get("active_venues") or [])[:3]
        ]
        venues_str = " ｜ ".join(venues_bits) if venues_bits else f"{lead_v} ${lead_px:.6g}"
        cx_banner_html = f"""
        <div class="alert-banner {cx_cls}">
          <div class="banner-title">🌐 跨所现货参照 ({bn_spot_tag} · {cx_state})</div>
          <div class="banner-body">主现货 {lead_v} ${lead_px:.6g} ｜ 外所均价 ${vwap_px:.6g} ｜ 外所24h量 {_fmt_usd(ext_vol)}<br/>{venues_str}</div>
        </div>
        """
        extra_height += 86

    onchain_sig = snap.extra_signals.get("onchain_flow")
    onchain_banner_html = ""
    if isinstance(onchain_sig, dict) and onchain_sig:
        w24 = onchain_sig.get("window_24h") if isinstance(onchain_sig.get("window_24h"), dict) else {}
        has_w24 = "realized_usd" in w24
        if has_w24:
            r24 = float(w24.get("realized_usd") or 0.0)
            r24_tok = float(w24.get("realized_tokens") or 0.0)
            r24_pct = float(w24.get("realized_pct") or 0.0)
            cex24 = float(w24.get("cex_inflow_usd") or 0.0)
            dex24 = float(w24.get("dex_sell_usd") or 0.0)
            hop2_24 = float(w24.get("hop2_realized_usd") or 0.0)
            d24 = float(w24.get("redistributed_usd") or 0.0)
            e24 = float(w24.get("external_inflow_usd") or 0.0)
            s24 = float(w24.get("internal_shuffle_usd") or 0.0)
        else:
            r24 = float(onchain_sig.get("realized_24h_live_usd") or onchain_sig.get("realized_1h_usd", onchain_sig.get("cex_inflow_usd") or 0.0))
            r24_tok = float(onchain_sig.get("cex_inflow_tokens") or 0.0)
            r24_pct = float(onchain_sig.get("realized_24h_live_pct") or onchain_sig.get("realized_1h_pct", onchain_sig.get("cex_inflow_pct") or 0.0))
            cex24 = r24
            dex24 = float(onchain_sig.get("dex_sell_1h_usd") or 0.0)
            hop2_24 = float(onchain_sig.get("hop2_realized_24h_live_usd") or onchain_sig.get("hop2_realized_1h_usd") or 0.0)
            d24 = float(onchain_sig.get("redistributed_24h_live_usd") or onchain_sig.get("redistributed_1h_usd") or 0.0)
            e24 = float(onchain_sig.get("external_inflow_24h_live_usd") or onchain_sig.get("external_inflow_1h_usd", onchain_sig.get("cex_outflow_usd") or 0.0))
            s24 = float(onchain_sig.get("internal_shuffle_1h_usd") or 0.0)
        split_n = int(onchain_sig.get("max_split_recipients") or 0)
        chain_u = html.escape(str(onchain_sig.get("chain", "")).upper() or "ONCHAIN")
        st_1h = html.escape(str(onchain_sig.get("status_1h") or "平静"))
        note_1h = html.escape(str(onchain_sig.get("note_1h") or "近24h观察大户无显著进所/卖池出货"))
        p_note = html.escape(str(w24.get("dist_price_note") or ""))
        p_avg = w24.get("dist_avg_price")
        p_line = f"派发均价 ${float(p_avg):.6g} → {p_note}" if (p_avg and p_note) else p_note
        split_tag = f" ｜ 打散至 {split_n} 地址" if split_n >= 3 else ""
        oc_cls = "banner-red" if r24 >= 50_000 else "banner-purple"
        if r24 > 0:
            tok_sub = f"{_fmt_wan(r24_tok)} · {r24_pct:.2f}%供应" if r24_tok > 0 else (f"{r24_pct:.2f}%供应" if r24_pct > 0 else "")
            r24_sub_html = f'<div class="oc-sub">{html.escape(tok_sub)}</div>' if tok_sub else ""
            breakdown_line = (
                f"24h变现拆解：CEX充所 {_fmt_usd(cex24)} ｜ DEX卖池 {_fmt_usd(dex24)} ｜ 2-hop子钱包 {_fmt_usd(hop2_24)}"
            )
        else:
            r24_sub_html = '<div class="oc-sub">平静（无大户进所/卖池）</div>'
            breakdown_line = ""
        detail_bits = [bit for bit in (breakdown_line, note_1h, p_line) if bit]
        detail_html = "<br/>".join(detail_bits)
        onchain_banner_html = f"""
        <div class="alert-banner {oc_cls}">
          <div class="banner-title">⛓️ 24h 链上总出货与资金分列 ({chain_u} · 近1h:{st_1h}{split_tag})</div>
          <div class="oc-grid">
            <div><div class="oc-k">24h 已变现(进所/卖池)</div><div class="oc-v {'neg' if r24 > 0 else 'muted'}">{_fmt_usd(r24)}</div>{r24_sub_html}</div>
            <div><div class="oc-k">24h 换地址(未变现)</div><div class="oc-v {'amber' if d24 > 0 else 'muted'}">{_fmt_usd(d24)}</div></div>
            <div><div class="oc-k">24h 外部来源(真吸筹)</div><div class="oc-v {'pos' if e24 > 0 else 'muted'}">{_fmt_usd(e24)}</div></div>
            <div><div class="oc-k">24h 内部搬家(已过滤)</div><div class="oc-v muted">{_fmt_usd(s24)}</div></div>
          </div>
          <div class="banner-body" style="margin-top:6px;color:#cbd5e1;">{detail_html}</div>
        </div>
        """
        extra_height += 142

    trigger_reasons = _format_card_trigger_reasons(anomalies, snap)
    trigger_box_html = ""
    if trigger_reasons:
        trigger_box_html = f"""
        <div class="trigger-box">
          <span class="trigger-lbl">⚡ 触发数值</span>
          <span class="verdict-txt">{html.escape(' ｜ '.join(trigger_reasons))}</span>
        </div>
        """
        extra_height += 48

    verdict_html = ""
    if verdict_text:
        verdict_html = f"""
        <div class="verdict-box">
          <span class="verdict-lbl">核心解读</span>
          <span class="verdict-txt">{html.escape(verdict_text)}</span>
        </div>
        """
        extra_height += 54

    cs = snap.extra_signals.get("cycle_stage")
    cycle_strip_html = ""
    if isinstance(cs, dict) and cs.get("stage_label_zh"):
        m90 = f"90日底 {float(cs['mult_90d']):.2f}x" if cs.get("mult_90d") is not None else "90日倍数待更新"
        def_s = f"防守 ${float(cs['defense_price']):.6g}" if cs.get("defense_price") else "防守 待定"
        tgt_s = (
            f"下一目标 ${float(cs['next_milestone_price']):.6g}"
            if cs.get("next_milestone_price")
            else "高位拓展区"
        )
        cycle_strip_html = f"""
        <div class="cycle-strip">
          <div class="cycle-top">
            <span class="cycle-stage">📍 阶段定位：{html.escape(str(cs['stage_label_zh']))}</span>
            <span class="cycle-meta">{html.escape(m90)} ｜ {html.escape(def_s)} ｜ {html.escape(tgt_s)}</span>
          </div>
          <div class="cycle-sub"><strong>大资金动向：</strong>{html.escape(str(cs.get('capital_action_zh', '')))}</div>
          <div class="cycle-sub"><strong>大概率剧本：</strong>{html.escape(str(cs.get('next_playbook_zh', '')))}</div>
        </div>
        """
        extra_height += 98

    launch = snap.extra_signals.get("launch_assessment")
    launch_banner_html = ""
    if isinstance(launch, dict):
        if launch.get("fake_breakout_trap"):
            launch_banner_html = f"""
            <div class="alert-banner banner-amber">
              <div class="banner-title">⚠️ 疑似诱多假突破拦截（勿追高）</div>
              <div class="banner-body">{html.escape(str(launch.get('trap_reason_zh', '')))}</div>
            </div>
            """
            extra_height += 76
        elif str(launch.get("stage") or "NONE") in {"PRE_LIFTOFF", "IGNITION"}:
            l_label = html.escape(str(launch.get("stage_label_zh") or ""))
            l_conf = int(launch.get("confidence_pct", launch.get("score") or 0))
            l_sum = html.escape(str(launch.get("summary_zh") or ""))
            ep = launch.get("entry_plan") if isinstance(launch.get("entry_plan"), dict) else {}
            z_lo, z_hi = ep.get("buy_zone_low"), ep.get("buy_zone_high")
            deep, inv = ep.get("deep_retest_price"), ep.get("invalidation_price")
            sl_pct = ep.get("stop_loss_pct")
            z_str = f"${float(z_lo):.6g} ~ ${float(z_hi):.6g}" if (z_lo and z_hi) else "待确认"
            d_str = f"${float(deep):.6g}" if deep else "—"
            sl_sfx = f" ({float(sl_pct):+.1f}%)" if sl_pct is not None else ""
            i_str = f"${float(inv):.6g}{sl_sfx}" if inv else "—"
            l_strat = html.escape(str(ep.get("position_sizing_zh") or ep.get("strategy_zh") or ""))
            icon = "🚀" if launch.get("stage") == "IGNITION" else "⚡"
            launch_banner_html = f"""
            <div class="alert-banner banner-green">
              <div class="banner-title">{icon} 起飞与无杠杆现货买点 · {l_label}</div>
              <div class="oc-grid" style="grid-template-columns: repeat(3, 1fr);">
                <div><div class="oc-k">无杠杆现货买点区间</div><div class="oc-v pos">{html.escape(z_str)}</div></div>
                <div><div class="oc-k">深洗二踩补仓位</div><div class="oc-v amber">{html.escape(d_str)}</div></div>
                <div><div class="oc-k">结构失效防守线</div><div class="oc-v neg">{html.escape(i_str)}</div></div>
              </div>
              <div class="banner-body" style="margin-top:6px;"><strong>分批策略：</strong>{l_strat}</div>
              <div class="banner-body" style="margin-top:2px;color:#cbd5e1;"><strong>置信度依据({l_conf}%)：</strong>{l_sum}</div>
            </div>
            """
            extra_height += 136
        elif str(launch.get("stage") or "NONE") == "BASE_WATCH":
            l_conf = int(launch.get("confidence_pct", launch.get("score") or 0))
            l_sum = html.escape(str(launch.get("summary_zh") or ""))
            launch_banner_html = f"""
            <div class="alert-banner banner-purple">
              <div class="banner-title">🧲 静默蓄筹底座（起飞置信度 {l_conf}% · 未达70%不推送）</div>
              <div class="banner-body">{l_sum}</div>
            </div>
            """
            extra_height += 76

    def _card_cls(key: str, accent: str = "hl-amber") -> str:
        return f"card {accent}" if key in hl else "card"

    def _row_cls(row_key: str) -> str:
        return "kv-row kv-hit" if row_key in hit_rows else "kv-row"

    def _row_mark(row_key: str) -> str:
        return "⚡ " if row_key in hit_rows else ""

    if snap.smart_money_net_1h_usd is not None and snap.smart_money_net_1h_usd <= -50_000:
        sent_accent, sent_badge = "hl-red", "资金净流出"
    elif "taker" in hit_rows:
        is_sell = (snap.taker_buy_sell_ratio or 1.0) <= 0.75
        sent_accent = "hl-red" if is_sell else "hl-green"
        sent_badge = "大额砸盘" if is_sell else "大额买盘"
    elif "long_short_ratio" in rules_set:
        sent_accent, sent_badge = "hl-amber", "多空比异动"
    elif "smart_money_proxy" in rules_set:
        sent_accent, sent_badge = "hl-amber", "大户方向异动"
    elif snap.smart_money_net_1h_usd is not None and snap.smart_money_net_1h_usd >= 50_000:
        sent_accent, sent_badge = "hl-green", "资金净流入"
    else:
        sent_accent, sent_badge = "hl-amber", "盘口异动"

    if "funding_extreme_high" in rules_set:
        funding_badge = "正资费触发"
    elif "funding_squeeze_fuel" in rules_set:
        funding_badge = "负资费触发"
    elif "concentration_ignition" in rules_set:
        funding_badge = "高控盘点火"
    elif rules_set & {"milestone_cycle_multiple", "milestone_90d_high"}:
        funding_badge = "阶段目标触发"
    else:
        funding_badge = "资费/控盘异动"

    short_badge = "打穿空头成本线" if "short_cost_breakout" in rules_set else "空头异动"
    oi_badge = "1m成交放量" if "volume_spike" in rules_set else ("12h静默堆OI" if "stealth_oi_compression" in rules_set else "OI异动")
    oi_accent = "hl-red" if (delta.get("oi_window_change_pct") or 0) <= -4.0 else "hl-amber"

    def _hl_tag(key: str, text: str = "异动高亮") -> str:
        return f'<span class="hl-badge">{html.escape(text)}</span>' if key in hl else ""

    ts_1m = _fmt_ts_bj(snap.ref_minute_ts_ms)
    ts_whale = _fmt_ts_bj(snap.smart_money_update_ts_ms or snap.top_position_ts_ms)
    bj_hour = fetch_bj.hour
    session_tag = "高活跃时段(16-24点)" if 16 <= bj_hour < 24 else "常规时段"

    base_height = 860 + extra_height

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: 860px;
    background: #090e1a;
    color: #e6edf7;
    font-family: "Microsoft YaHei", "Segoe UI", "PingFang SC", sans-serif;
    padding: 20px;
    font-variant-numeric: tabular-nums;
  }}
  .shell {{
    background: linear-gradient(180deg, #0f172a 0%, #0b1222 100%);
    border: 1px solid #1e2d4a;
    border-radius: 16px;
    padding: 20px 22px 16px 22px;
    box-shadow: 0 12px 32px rgba(0,0,0,0.45);
  }}
  .header {{
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    border-bottom: 1px solid #1e2d4a;
    padding-bottom: 14px;
    margin-bottom: 14px;
  }}
  .sym-row {{ display: flex; align-items: center; gap: 10px; }}
  .sym {{ font-size: 30px; font-weight: 800; letter-spacing: 0.5px; color: #ffffff; }}
  .pair {{ font-size: 13px; color: #7e92b5; background: #162238; padding: 3px 8px; border-radius: 6px; }}
  .badge {{
    font-size: 13px; font-weight: 700; padding: 4px 10px; border-radius: 999px; display: inline-block;
  }}
  .badge-red {{ background: rgba(239,68,68,0.18); color: #f87171; border: 1px solid rgba(239,68,68,0.5); }}
  .badge-amber {{ background: rgba(245,158,11,0.18); color: #fbbf24; border: 1px solid rgba(245,158,11,0.5); }}
  .badge-green {{ background: rgba(16,185,129,0.18); color: #34d399; border: 1px solid rgba(16,185,129,0.5); }}
  .badge-cyan {{ background: rgba(6,182,212,0.18); color: #22d3ee; border: 1px solid rgba(6,182,212,0.5); }}
  .badge-purple {{ background: rgba(168,85,247,0.18); color: #c084fc; border: 1px solid rgba(168,85,247,0.5); }}
  .badge-blue {{ background: rgba(59,130,246,0.18); color: #60a5fa; border: 1px solid rgba(59,130,246,0.5); }}
  .price-box {{ text-align: right; flex-shrink: 0; }}
  .price {{ font-size: 30px; font-weight: 800; color: #ffffff; }}
  .price-sub {{ font-size: 13px; margin-top: 2px; color: #94a3b8; white-space: nowrap; }}
  .trig-row {{ display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }}
  .trig-pill {{
    background: rgba(251,191,36,0.16);
    color: #fde68a;
    border: 1px solid rgba(251,191,36,0.55);
    padding: 4px 10px;
    border-radius: 8px;
    font-size: 12.5px;
    font-weight: 700;
  }}
  .verdict-box {{
    background: rgba(30,58,138,0.22);
    border-left: 4px solid #38bdf8;
    border-radius: 8px;
    padding: 10px 14px;
    margin-bottom: 14px;
    font-size: 14px;
    line-height: 1.5;
  }}
  .verdict-lbl {{
    display: inline-block; background: #0284c7; color: #fff; font-size: 11.5px;
    font-weight: 700; padding: 2px 7px; border-radius: 5px; margin-right: 8px;
  }}
  .verdict-txt {{ color: #e2e8f0; font-weight: 500; }}
  .cycle-strip {{
    background: rgba(15,23,42,0.85);
    border: 1px solid #2a3f66;
    border-left: 4px solid #818cf8;
    border-radius: 10px;
    padding: 10px 14px;
    margin-bottom: 12px;
  }}
  .cycle-top {{
    display: flex; justify-content: space-between; align-items: baseline; gap: 10px;
    margin-bottom: 5px;
  }}
  .cycle-stage {{ font-size: 13.5px; font-weight: 800; color: #c7d2fe; }}
  .cycle-meta {{ font-size: 12px; color: #94a3b8; white-space: nowrap; }}
  .cycle-sub {{ font-size: 12.5px; color: #cbd5e1; line-height: 1.45; margin-top: 2px; }}
  .alert-banner {{
    border-radius: 10px; padding: 10px 14px; margin-bottom: 12px;
  }}
  .banner-red {{ background: rgba(239,68,68,0.14); border: 1px solid rgba(239,68,68,0.65); }}
  .banner-amber {{ background: rgba(245,158,11,0.14); border: 1px solid rgba(245,158,11,0.65); }}
  .banner-purple {{ background: rgba(168,85,247,0.14); border: 1px solid rgba(168,85,247,0.65); }}
  .banner-green {{ background: rgba(16,185,129,0.14); border: 1px solid rgba(16,185,129,0.65); }}
  .banner-title {{ font-size: 13px; font-weight: 800; color: #fff; margin-bottom: 3px; }}
  .banner-body {{ font-size: 12.5px; color: #f1f5f9; }}
  .oc-grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin-top: 6px; }}
  .oc-k {{ font-size: 11px; color: #94a3b8; }}
  .oc-v {{ font-size: 14px; font-weight: 800; margin-top: 2px; }}
  .oc-sub {{ font-size: 11px; color: #94a3b8; margin-top: 2px; }}

  .grid-2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-bottom: 12px; }}
  .card {{
    background: #131d33;
    border: 1px solid #223354;
    border-radius: 12px;
    padding: 13px 15px;
  }}
  .card.hl-amber {{
    background: linear-gradient(135deg, rgba(245,158,11,0.14), #131d33 70%);
    border: 1.5px solid #f59e0b;
    box-shadow: 0 0 14px rgba(245,158,11,0.18);
  }}
  .card.hl-red {{
    background: linear-gradient(135deg, rgba(239,68,68,0.16), #131d33 70%);
    border: 1.5px solid #ef4444;
    box-shadow: 0 0 14px rgba(239,68,68,0.22);
  }}
  .card.hl-green {{
    background: linear-gradient(135deg, rgba(16,185,129,0.14), #131d33 70%);
    border: 1.5px solid #10b981;
    box-shadow: 0 0 14px rgba(16,185,129,0.18);
  }}
  .card-head {{
    display: flex; justify-content: space-between; align-items: center;
    margin-bottom: 8px;
  }}
  .card-title {{ font-size: 13px; font-weight: 700; color: #94a3b8; }}
  .hl-badge {{
    font-size: 11px; font-weight: 800; padding: 2px 7px; border-radius: 999px;
    background: #f59e0b; color: #0b1120;
  }}
  .big-val {{ font-size: 21px; font-weight: 800; color: #f8fafc; }}
  .sub-val {{ font-size: 12.5px; color: #94a3b8; margin-top: 3px; }}
  .kv-row {{
    display: flex; justify-content: space-between; align-items: baseline; gap: 10px;
    font-size: 13px; padding: 4px 0; border-bottom: 1px dashed rgba(148,163,184,0.14);
  }}
  .kv-row.kv-hit {{
    background: rgba(245,158,11,0.16);
    border-left: 3px solid #f59e0b;
    border-radius: 6px;
    padding: 4px 8px;
    margin: 2px -8px;
    border-bottom: none;
  }}
  .trigger-box {{
    background: rgba(245,158,11,0.12);
    border: 1px solid rgba(245,158,11,0.55);
    border-left: 4px solid #f59e0b;
    border-radius: 10px;
    padding: 9px 14px;
    margin-bottom: 10px;
    display: flex;
    align-items: center;
    gap: 10px;
  }}
  .trigger-lbl {{
    font-size: 11px;
    font-weight: 800;
    color: #0b1120;
    background: #fbbf24;
    padding: 2px 8px;
    border-radius: 6px;
    white-space: nowrap;
  }}
  .kv-row:last-child {{ border-bottom: none; }}
  .kv-compact {{ gap: 6px; }}
  .kv-compact .k {{ font-size: 12px; }}
  .kv-compact .v {{ font-size: 12px; white-space: nowrap; }}
  .k {{ color: #8da2c4; white-space: nowrap; flex-shrink: 0; }}
  .v {{ color: #f1f5f9; font-weight: 700; text-align: right; }}
  .v-nowrap {{ white-space: nowrap; }}
  .pos {{ color: #34d399 !important; }}
  .neg {{ color: #f87171 !important; }}
  .amber {{ color: #fbbf24 !important; }}
  .muted {{ color: #64748b !important; }}

  .bar-bg {{
    height: 7px; background: #1e293b; border-radius: 999px; overflow: hidden; margin-top: 6px;
  }}
  .bar-fill-green {{ height: 100%; background: linear-gradient(90deg, #10b981, #34d399); }}
  .bar-fill-red {{ height: 100%; background: linear-gradient(90deg, #ef4444, #f87171); }}

  .footer {{
    margin-top: 8px;
    padding-top: 10px;
    border-top: 1px solid #1e2d4a;
    display: flex;
    justify-content: space-between;
    font-size: 11px;
    color: #64748b;
  }}
</style>
</head>
<body>
<div class="shell">
  <div class="header">
    <div>
      <div class="sym-row">
        <span class="sym">{html.escape(symbol)}</span>
        <span class="pair">{html.escape(snap.binance_symbol)} 永续</span>
        <span class="badge {badge_cls}">{html.escape(badge_text)}</span>
      </div>
      <div class="trig-row">{pills_html}</div>
    </div>
    <div class="price-box">
      <div class="price">${snap.price:.6g}</div>
      <div class="price-sub">24h <span class="{chg24_cls}"><strong>{chg24_str}</strong></span> ｜ {fetch_str} (BJ)</div>
    </div>
  </div>

  {trigger_box_html}
  {verdict_html}
  {cycle_strip_html}
  {launch_banner_html}
  {risk_banner_html}
  {cx_banner_html}
  {onchain_banner_html}

  <div class="grid-2">
    <div class="{_card_cls('whale_long', 'hl-red')}">
      <div class="card-head">
        <span class="card-title">🐋 聪明钱巨鲸 · 多侧样本</span>
        {_hl_tag('whale_long', '成本承压')}
      </div>
      <div class="big-val">{_fmt_wan(snap.whale_long_qty)} <span class="sub-val">({_fmt_usd(l_not)})</span></div>
      <div class="sub-val {l_dcls}">较上轮：{html.escape(l_dstr)}</div>
      <div style="margin-top:8px;">
        <div class="kv-row"><span class="k">持仓人数 / 盈利</span><span class="v">{snap.whale_long_count if snap.whale_long_count is not None else 'n/a'}人（{snap.whale_long_profit_count if snap.whale_long_profit_count is not None else 'n/a'}盈 · {f'{l_wpct}%' if l_wpct is not None else 'n/a'}）</span></div>
        <div class="{_row_cls('long_cost')}"><span class="k">{_row_mark('long_cost')}平均成本 / 浮盈亏</span><span class="v">{l_avg} <span class="{l_pcls}">({l_pnl})</span></span></div>
        <div class="kv-row"><span class="k">多头占全市场 OI</span><span class="v">{oi_share_str}</span></div>
      </div>
      <div class="bar-bg"><div class="bar-fill-green" style="width:{l_wpct or 0}%;"></div></div>
    </div>

    <div class="{_card_cls('whale_short', 'hl-amber')}">
      <div class="card-head">
        <span class="card-title">🐻 聪明钱巨鲸 · 空侧样本</span>
        {_hl_tag('whale_short', short_badge)}
      </div>
      <div class="big-val">{_fmt_wan(snap.whale_short_qty)} <span class="sub-val">({_fmt_usd(s_not)})</span></div>
      <div class="sub-val {s_dcls}">较上轮：{html.escape(s_dstr)}</div>
      <div style="margin-top:8px;">
        <div class="kv-row"><span class="k">持仓人数 / 盈利</span><span class="v">{snap.whale_short_count if snap.whale_short_count is not None else 'n/a'}人（{snap.whale_short_profit_count if snap.whale_short_profit_count is not None else 'n/a'}盈 · {f'{s_wpct}%' if s_wpct is not None else 'n/a'}）</span></div>
        <div class="{_row_cls('short_cost')}"><span class="k">{_row_mark('short_cost')}平均成本 / 浮盈亏</span><span class="v">{s_avg} <span class="{s_pcls}">({s_pnl})</span></span></div>
        <div class="kv-row"><span class="k">巨鲸多空比</span><span class="v">{wls_str}</span></div>
      </div>
      <div class="bar-bg"><div class="bar-fill-red" style="width:{s_wpct or 0}%;"></div></div>
    </div>
  </div>

  <div class="grid-2">
    <div class="{_card_cls('sentiment', sent_accent)}">
      <div class="card-head">
        <span class="card-title">💰 资金流向 & 盘口情绪</span>
        {_hl_tag('sentiment', sent_badge)}
      </div>
      <div class="{_row_cls('sm_1h')}"><span class="k">{_row_mark('sm_1h')}聪明钱 1h 净流</span><span class="v {n1h_cls}">{_fmt_usd(snap.smart_money_net_1h_usd, signed=True)}</span></div>
      <div class="kv-row"><span class="k">聪明钱 24h 净流</span><span class="v {n24_cls}">{_fmt_usd(snap.smart_money_net_24h_usd, signed=True)}</span></div>
      <div class="kv-row kv-compact"><span class="k">合约 24h 主卖 / 净流</span><span class="v v-nowrap">{ts24_str} ｜ <span class="{tn24_cls}">{tn24_str}</span></span></div>
      <div class="{_row_cls('taker')}"><span class="k">{_row_mark('taker')}主动买卖比 (Taker)</span><span class="v {taker_cls}">{taker_str}</span></div>
      <div class="{_row_cls('ls_ratio')}"><span class="k">{_row_mark('ls_ratio')}大户持仓比 vs 散户比</span><span class="v">{top_pos_str} vs {retail_str}</span></div>
    </div>

    <div class="{_card_cls('funding', 'hl-amber')}">
      <div class="card-head">
        <span class="card-title">🔥 资金费率 & 控盘结构</span>
        {_hl_tag('funding', funding_badge)}
      </div>
      <div class="{_row_cls('funding_rate')}"><span class="k">{_row_mark('funding_rate')}当前资金费率</span><span class="v {fr_cls}">{fr_str} ({fr_ann_str})</span></div>
      <div class="{_row_cls('concentration')}"><span class="k">{_row_mark('concentration')}控盘度 (OI / 24h成交)</span><span class="v {conc_cls}">{conc_str} {conc_tag}</span></div>
      <div class="kv-row"><span class="k">4H 均线趋势</span><span class="v {reg_cls}">{reg_lbl}</span></div>
      <div class="{_row_cls('cycle_pos')}"><span class="k">{_row_mark('cycle_pos')}大周期位置</span><span class="v">{low30_str}</span></div>
    </div>
  </div>

  <div class="grid-2" style="margin-bottom:0;">
    <div class="{_card_cls('oi', oi_accent)}">
      <div class="card-head">
        <span class="card-title">📊 持仓量 (OI) & 成交参照</span>
        {_hl_tag('oi', oi_badge)}
      </div>
      <div class="kv-row"><span class="k">总持仓 OI</span><span class="v">{_fmt_wan(snap.open_interest)} ({_fmt_usd(oi_usd)})</span></div>
      <div class="{_row_cls('oi_chg')}"><span class="k">{_row_mark('oi_chg')}OI 变化</span><span class="v">{html.escape(oi_chg_str)}</span></div>
      <div class="{_row_cls('stealth_12h')}"><span class="k">{_row_mark('stealth_12h')}12h 价/OI 蓄力</span><span class="v">{html.escape(s12_str) if s12_str else '待更新'}</span></div>
      <div class="{_row_cls('vol_1m')}"><span class="k">{_row_mark('vol_1m')}24h / 1m 成交</span><span class="v">{_fmt_usd(snap.quote_volume_24h)} ｜ {_fmt_usd(snap.interval_volume)}</span></div>
    </div>

    <div class="{_card_cls('liq', 'hl-red')}">
      <div class="card-head">
        <span class="card-title">💥 同窗爆仓 ({win_m}m WS 实时)</span>
        {_hl_tag('liq', '爆仓异动')}
      </div>
      <div class="kv-row"><span class="k">多头强平</span><span class="v neg">{liq_l_str}</span></div>
      <div class="kv-row"><span class="k">空头强平</span><span class="v pos">{liq_s_str}</span></div>
      <div class="kv-row"><span class="k">WS 有效覆盖</span><span class="v muted">{cov}/{win_m} 分钟（部分覆盖）</span></div>
      <div class="kv-row"><span class="k">活跃时段</span><span class="v muted">{session_tag}</span></div>
    </div>
  </div>

  <div class="footer">
    <span>口径：Qty按枚数假设（币安聪明钱巨鲸样本）｜ 接口 1m={ts_1m} / 聪明钱={ts_whale}</span>
    <span>{session_tag}</span>
  </div>
</div>
</body>
</html>
"""
    return doc, base_height


def render_html_to_png(
    html_content: str,
    output_path: Path,
    *,
    width: int = 860,
    height: int = 860,
    browser_path: str | None = None,
    timeout_seconds: float = 20.0,
) -> Path | None:
    """Render an HTML string to a 2x Retina PNG using local headless Chrome/Edge."""
    exe = browser_path or find_headless_browser()
    if not exe:
        logger.warning("No local Chrome/Edge found for HTML->PNG card rendering.")
        return None

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="alert_card_") as tmp:
        html_file = Path(tmp) / "card.html"
        profile_dir = Path(tmp) / "profile"
        html_file.write_text(html_content, encoding="utf-8")

        cmd = [
            exe,
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--hide-scrollbars",
            "--force-device-scale-factor=2",
            f"--window-size={width},{height}",
            f"--user-data-dir={profile_dir}",
            f"--screenshot={output_path.resolve()}",
            html_file.resolve().as_uri(),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
            if proc.returncode == 0 and output_path.is_file() and output_path.stat().st_size > 1000:
                return output_path
            logger.warning(
                "Headless browser screenshot failed (code=%s): %s",
                proc.returncode,
                (proc.stderr or "")[:200],
            )
            return None
        except (subprocess.TimeoutExpired, OSError) as exc:
            logger.warning("Headless browser render error: %s", exc)
            return None


def prune_old_cards(
    cards_dir: Path = Path("data/cards"),
    *,
    keep_latest: int = 15,
    max_age_hours: float = 24.0,
) -> int:
    """Remove stale alert/status PNG cards so disk usage stays bounded.

    Keeps at most ``keep_latest`` newest PNG files and removes any PNG older
    than ``max_age_hours`` (when ``max_age_hours > 0``). Returns removed count.
    """
    if not cards_dir.is_dir():
        return 0
    try:
        pngs = sorted(
            (p for p in cards_dir.glob("*.png") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return 0

    now_ts = datetime.now(tz=timezone.utc).timestamp()
    cutoff_ts = now_ts - max(0.0, max_age_hours) * 3600.0 if max_age_hours > 0 else 0.0
    removed = 0
    for idx, path in enumerate(pngs):
        try:
            too_many = keep_latest >= 0 and idx >= keep_latest
            too_old = cutoff_ts > 0.0 and path.stat().st_mtime < cutoff_ts
            if too_many or too_old:
                path.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed
