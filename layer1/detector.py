"""Stateful Layer 1 anomaly detector maintaining rolling per-coin history."""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Sequence

from config.settings import Layer1Config
from config.watchlist import CoinConfig
from layer1.adaptive import compute_adaptive_thresholds
from layer1.extensions import AnomalyRule
from layer1.launch_scorer import LaunchScorer
from layer1.profiles import ProfileResolver
from layer1.risk_scorer import RiskScorer
from layer1.rules import build_default_rules
from utils.models import AnomalyHit, MarketSnapshot, TriggerEvent

logger = logging.getLogger(__name__)


class AnomalyDetector:
    """Evaluates snapshots against built-in and injected rules (pure Python)."""

    def __init__(
        self,
        config: Layer1Config,
        *,
        rules: Sequence[AnomalyRule] | None = None,
        risk_scorer: RiskScorer | None = None,
        launch_scorer: LaunchScorer | None = None,
        profile_resolver: ProfileResolver | None = None,
    ) -> None:
        self.config = config
        self._rules: list[AnomalyRule] = (
            list(rules) if rules is not None else build_default_rules()
        )
        self.risk_scorer = risk_scorer or RiskScorer()
        self.launch_scorer = launch_scorer or LaunchScorer()
        self.profile_resolver = profile_resolver or ProfileResolver()
        self._history: dict[str, deque[MarketSnapshot]] = {}
        # Tracks last emitted P0 and P1 event-merge state per symbol so an active wave
        # does not oscillate P0<->P1 and re-broadcast repeatedly.
        # symbol -> (score, resonance_dims, hard_exit, ref_price, timestamp_sec)
        self._last_p0_state: dict[str, tuple[int, int, bool, float, float]] = {}
        self._last_p1_state: dict[str, tuple[int, int, float, float]] = {}
        # Tracks last emitted launch wave per symbol:
        # symbol -> (stage, score, timestamp_sec, ref_price, retested_ema20)
        self._last_launch_state: dict[str, tuple[str, int, float, float, bool]] = {}
        # Tracks anti-chase suppression window per symbol (populated only when active profile
        # sets chase_suppression_cooldown_hours > 0 and LaunchScorer flags overextended_watch):
        # symbol -> suppress_until_timestamp_sec
        self._chase_suppressed_until: dict[str, float] = {}

    @property
    def rules(self) -> tuple[AnomalyRule, ...]:
        return tuple(self._rules)

    def add_rule(self, rule: AnomalyRule) -> None:
        """Dynamically add a custom rule (e.g., future microstructure rule)."""
        self._rules.append(rule)

    def get_history(self, symbol: str) -> tuple[MarketSnapshot, ...]:
        bucket = self._history.get(symbol)
        return tuple(bucket) if bucket else ()

    def evaluate(self, coin: CoinConfig, snapshot: MarketSnapshot) -> TriggerEvent | None:
        """Evaluate all rules for ``snapshot``, update history, and emit a TriggerEvent."""
        history = self._history.setdefault(
            coin.symbol,
            deque(maxlen=max(2, self.config.history_window_size)),
        )
        prior_snapshots = tuple(history)
        effective_thresholds = self.config.thresholds.with_overrides(coin.threshold_overrides)

        anomalies: list[AnomalyHit] = []
        for rule in self._rules:
            try:
                hit = rule.evaluate(snapshot, prior_snapshots, effective_thresholds, coin)
            except Exception:
                logger.exception(
                    "Layer 1 rule '%s' failed for %s", rule.name, coin.symbol
                )
                continue
            if hit is not None:
                anomalies.append(hit)

        adaptive = compute_adaptive_thresholds(snapshot, coin)
        profile = self.profile_resolver.resolve(coin, as_of=snapshot.timestamp)
        risk = self.risk_scorer.evaluate(
            snapshot,
            prior_snapshots,
            effective_thresholds,
            coin=coin,
            adaptive=adaptive,
            profile=profile,
        )
        risk_dict = risk.to_dict()
        now_s = snapshot.timestamp.timestamp()
        is_hard_exit = bool(risk_dict.get("hard_exit"))
        ms_sig = snapshot.extra_signals.get("microstructure")
        regime_4h = str(ms_sig.get("regime_4h") or "unknown") if isinstance(ms_sig, dict) else "unknown"

        if risk.tier == "P0":
            prev_p0 = self._last_p0_state.get(coin.symbol)
            # Event-level 12h merge window:
            # - Inside 12h: re-fire ONLY on fresh hard_exit escalation or -20% price step
            # - After 12h: on the same bearish wave without recovery, require a fresh lower leg (-10%)
            #   or >= 48h elapsed so flat sideways chop does not re-fire P0 every 12h.
            price_step_break = bool(
                prev_p0 is not None
                and prev_p0[3] > 0
                and snapshot.price > 0
                and snapshot.price <= prev_p0[3] * 0.80
            )
            fresh_lower_leg = bool(
                prev_p0 is not None
                and prev_p0[3] > 0
                and snapshot.price > 0
                and snapshot.price <= prev_p0[3] * 0.90
            )
            fresh_hard_escalation = bool(prev_p0 is not None and is_hard_exit and not prev_p0[2])
            elapsed_p0 = (now_s - prev_p0[4]) if prev_p0 is not None else 1e9
            is_fresh_p0 = (
                prev_p0 is None
                or price_step_break
                or fresh_hard_escalation
                or (elapsed_p0 >= 12 * 3600.0 and (fresh_lower_leg or elapsed_p0 >= 48 * 3600.0))
            )
            if is_fresh_p0:
                self._last_p0_state[coin.symbol] = (
                    risk.score,
                    risk.resonance_dims,
                    is_hard_exit,
                    snapshot.price,
                    now_s,
                )
                anomalies.append(
                    AnomalyHit(
                        rule_name="risk_critical",
                        metric="composite_risk_score",
                        current_value=float(risk.score),
                        baseline_value=0.0,
                        threshold=float(self.risk_scorer.p0_score_threshold),
                        severity="high",
                        description=f"P0 risk score {risk.score} ({risk.resonance_dims}/3 dims): {risk.summary_zh}",
                        metadata=risk_dict,
                    )
                )
        elif risk.tier == "P1":
            # Do NOT clear _last_p0_state on P0->P1 oscillation; prevents rapid P0/P1 ping-pong spam!
            prev_p0 = self._last_p0_state.get(coin.symbol)
            suppressed_by_recent_p0 = prev_p0 is not None and (now_s - prev_p0[4]) < 12 * 3600.0
            prev_p1 = self._last_p1_state.get(coin.symbol)
            p1_price_step = bool(
                prev_p1 is not None
                and prev_p1[2] > 0
                and snapshot.price > 0
                and snapshot.price <= prev_p1[2] * 0.85
            )
            p1_lower_leg = bool(
                prev_p1 is not None
                and prev_p1[2] > 0
                and snapshot.price > 0
                and snapshot.price <= prev_p1[2] * 0.92
            )
            elapsed_p1 = (now_s - prev_p1[3]) if prev_p1 is not None else 1e9
            is_fresh_p1 = (
                not suppressed_by_recent_p0
                and (
                    prev_p1 is None
                    or risk.resonance_dims > prev_p1[1]
                    or p1_price_step
                    or (elapsed_p1 >= 12 * 3600.0 and (p1_lower_leg or elapsed_p1 >= 48 * 3600.0))
                )
            )
            if is_fresh_p1:
                self._last_p1_state[coin.symbol] = (
                    risk.score,
                    risk.resonance_dims,
                    snapshot.price,
                    now_s,
                )
                anomalies.append(
                    AnomalyHit(
                        rule_name="risk_pivot_warning",
                        metric="composite_risk_score",
                        current_value=float(risk.score),
                        baseline_value=0.0,
                        threshold=float(self.risk_scorer.p1_score_threshold),
                        severity="medium",
                        description=f"P1 risk score {risk.score} ({risk.resonance_dims}/3 dims): {risk.summary_zh}",
                        metadata=risk_dict,
                    )
                )
        else:
            # Clear P0/P1 dedup state only once structure recovers to bullish OR 48h wave window elapses
            prev_p0 = self._last_p0_state.get(coin.symbol)
            if prev_p0 is not None and (regime_4h == "bullish" or (now_s - prev_p0[4]) >= 48 * 3600.0):
                self._last_p0_state.pop(coin.symbol, None)
            prev_p1 = self._last_p1_state.get(coin.symbol)
            if prev_p1 is not None and (regime_4h == "bullish" or (now_s - prev_p1[3]) >= 48 * 3600.0):
                self._last_p1_state.pop(coin.symbol, None)

        snapshot.extra_signals["risk_assessment"] = risk_dict
        launch = self.launch_scorer.evaluate(
            snapshot,
            prior_snapshots,
            risk_assessment=risk_dict,
            coin=coin,
            adaptive=adaptive,
            profile=profile,
        )
        launch_dict = launch.to_dict()
        snapshot.extra_signals["launch_assessment"] = launch_dict

        # Track whether price has pulled back to 4H EMA20 since last Launch wave alert
        prev_l = self._last_launch_state.get(coin.symbol)
        ema20_4h = (
            float(ms_sig["ema20_4h"])
            if isinstance(ms_sig, dict) and ms_sig.get("ema20_4h") is not None
            else None
        )
        bar4h_low = (
            float(ms_sig["bar4h_low"])
            if isinstance(ms_sig, dict) and ms_sig.get("bar4h_low") is not None
            else None
        )
        if prev_l is not None:
            retested = prev_l[4]
            if not retested and ema20_4h is not None and ema20_4h > 0:
                if (snapshot.price > 0 and snapshot.price <= ema20_4h * 1.01) or (
                    bar4h_low is not None and bar4h_low > 0 and bar4h_low <= ema20_4h * 1.01
                ):
                    retested = True
                    self._last_launch_state[coin.symbol] = (
                        prev_l[0],
                        prev_l[1],
                        prev_l[2],
                        prev_l[3],
                        True,
                    )
                    prev_l = self._last_launch_state[coin.symbol]

        # Profile-gated anti-chase cooldown: when a chase spike is downgraded to overextended_watch
        # under a pullback-preferred profile, suppress immediate next-bar follow-on chase alerts
        # until either the cooldown expires OR price genuinely pulls back to 4H EMA20.
        if profile.chase_suppression_cooldown_hours > 0.0:
            ema20_retested_now = bool(
                ema20_4h is not None
                and ema20_4h > 0
                and (
                    (snapshot.price > 0 and snapshot.price <= ema20_4h * 1.01)
                    or (bar4h_low is not None and bar4h_low > 0 and bar4h_low <= ema20_4h * 1.01)
                )
            )
            if launch.overextended_watch:
                until_ts = now_s + profile.chase_suppression_cooldown_hours * 3600.0
                prev_until = self._chase_suppressed_until.get(coin.symbol, 0.0)
                self._chase_suppressed_until[coin.symbol] = max(prev_until, until_ts)
            elif ema20_retested_now and coin.symbol in self._chase_suppressed_until:
                self._chase_suppressed_until.pop(coin.symbol, None)
            elif now_s >= self._chase_suppressed_until.get(coin.symbol, 0.0):
                self._chase_suppressed_until.pop(coin.symbol, None)

        chase_suppressed_now = bool(
            profile.chase_suppression_cooldown_hours > 0.0
            and now_s < self._chase_suppressed_until.get(coin.symbol, 0.0)
        )
        if chase_suppressed_now and launch.should_alert:
            launch_dict["should_alert"] = False
            launch_dict["overextended_watch"] = True
            launch_dict["chase_cooldown_suppressed"] = True

        # Same-wave 24h Launch cooldown: do NOT re-emit a chasing Launch alert inside 24h,
        # and after 24h require either a pullback to EMA20 (retested=True) or >= 72h elapsed.
        if launch.should_alert and launch.stage in {"PRE_LIFTOFF", "IGNITION"} and not chase_suppressed_now:
            elapsed_l = (now_s - prev_l[2]) if prev_l is not None else 1e9
            is_fresh_launch = (
                prev_l is None
                or (elapsed_l >= 24 * 3600.0 and (prev_l[4] or elapsed_l >= 72 * 3600.0))
            )
            if is_fresh_launch:
                self._last_launch_state[coin.symbol] = (
                    launch.stage,
                    launch.confidence_pct,
                    now_s,
                    snapshot.price,
                    False,
                )
                if launch.stage == "IGNITION":
                    r_name, r_thr = "launch_ignition", float(self.launch_scorer.ignition_confidence)
                else:
                    r_name, r_thr = "launch_pre_liftoff", float(self.launch_scorer.pre_liftoff_confidence)
                anomalies.append(
                    AnomalyHit(
                        rule_name=r_name,
                        metric="launch_confidence_pct",
                        current_value=float(launch.confidence_pct),
                        baseline_value=0.0,
                        threshold=r_thr,
                        severity="high",
                        description=f"{launch.stage_label_zh}: {launch.summary_zh}",
                        metadata=launch_dict,
                    )
                )
        elif prev_l is not None and (now_s - prev_l[2]) >= 72 * 3600.0:
            self._last_launch_state.pop(coin.symbol, None)

        history.append(snapshot)

        if len(anomalies) < self.config.min_anomalies_to_trigger:
            return None

        prev = prior_snapshots[-1] if prior_snapshots else None
        oldest = prior_snapshots[0] if prior_snapshots else None
        oi_window_change_pct: float | None = None
        oi_window_minutes: int | None = None
        if oldest is not None and oldest.open_interest > 0:
            oi_window_change_pct = round(
                (snapshot.open_interest - oldest.open_interest) / oldest.open_interest * 100.0, 2
            )
            elapsed_m = max(1, round((snapshot.timestamp - oldest.timestamp).total_seconds() / 60.0))
            oi_window_minutes = elapsed_m

        metrics_delta = {
            "prev_whale_long_qty": prev.whale_long_qty if prev is not None else None,
            "prev_whale_short_qty": prev.whale_short_qty if prev is not None else None,
            "prev_smart_money_ls": prev.smart_money_ls_ratio if prev is not None else None,
            "prev_top_trader_ls": prev.top_trader_long_short_ratio if prev is not None else None,
            "prev_price": prev.price if prev is not None else None,
            "oi_window_change_pct": oi_window_change_pct,
            "oi_window_minutes": oi_window_minutes,
        }

        # Deterministic Python pre-diagnosis so Layer 2 local LLM never miscalculates ratios/PnL.
        sm_diag: dict[str, object] = {}
        if snapshot.whale_long_count is not None and snapshot.whale_long_count > 0:
            l_win = (
                round(snapshot.whale_long_profit_count / snapshot.whale_long_count * 100.0, 1)
                if snapshot.whale_long_profit_count is not None
                else None
            )
            l_pnl = (
                round((snapshot.price / snapshot.whale_long_avg_price - 1.0) * 100.0, 1)
                if snapshot.whale_long_avg_price and snapshot.whale_long_avg_price > 0
                else None
            )
            s_pnl = (
                round((1.0 - snapshot.price / snapshot.whale_short_avg_price) * 100.0, 1)
                if snapshot.whale_short_avg_price and snapshot.whale_short_avg_price > 0
                else None
            )
            flags: list[str] = []
            if l_pnl is not None and l_pnl <= -20.0 and (l_win is None or l_win < 45.0):
                flags.append("trapped_long_whales_not_bullish_support")
            if s_pnl is not None and s_pnl <= -15.0 and (l_win is None or l_win >= 65.0):
                flags.append("short_squeeze_fuel")
            if snapshot.whale_long_oi_share_pct is not None and snapshot.whale_long_oi_share_pct >= 25.0:
                flags.append("high_long_whale_oi_concentration")
            sm_diag = {
                "long_win_rate_pct": l_win,
                "long_unrealized_pnl_pct": l_pnl,
                "short_unrealized_pnl_pct": s_pnl,
                "long_oi_share_pct": snapshot.whale_long_oi_share_pct,
                "net_flow_1h_usd": snapshot.smart_money_net_1h_usd,
                "net_flow_24h_usd": snapshot.smart_money_net_24h_usd,
                "flags": flags,
            }

        effective_priority = risk.tier
        if effective_priority == "P2" and launch.should_alert and any(
            h.rule_name in {"launch_pre_liftoff", "launch_ignition"} for h in anomalies
        ):
            effective_priority = "P1"

        adaptive_dict = adaptive.to_dict()
        extra_context = {
            "tags": list(coin.tags),
            "custom_metadata": dict(coin.custom_metadata),
            "metrics_delta": metrics_delta,
            "smart_money_diagnosis": sm_diag,
            "risk_assessment": risk_dict,
            "launch_assessment": launch_dict,
            "adaptive_thresholds": adaptive_dict,
            "microstructure_profile": profile.name,
        }
        return TriggerEvent(
            symbol=coin.symbol,
            binance_symbol=coin.binance_symbol,
            snapshot=snapshot,
            anomalies=anomalies,
            priority=effective_priority,
            extra_context=extra_context,
        )
