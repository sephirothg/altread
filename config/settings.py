"""Typed application settings loaded from .env and environment variables."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from utils.env import get_bool, get_float, get_int, get_str, load_dotenv


def _split_csv(raw: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    if not raw.strip():
        return default
    parts = tuple(item.strip() for item in raw.split(",") if item.strip())
    return parts or default


@dataclass(slots=True)
class BinanceConfig:
    base_url: str = "https://fapi.binance.com"
    api_key: str = ""
    timeout_seconds: float = 5.0
    request_delay_ms: int = 0
    ls_ratio_period: str = "5m"


@dataclass(slots=True)
class Layer1Thresholds:
    price_change_pct: float = 3.0
    volume_spike_multiplier: float = 3.0
    min_interval_volume_usd: float = 50000.0
    min_volume_oi_pct: float = 0.5
    min_volume_24h_avg_multiplier: float = 2.5
    oi_change_pct: float = 5.0
    ls_ratio_change_pct: float = 15.0
    ls_ratio_extreme_high: float = 2.5
    ls_ratio_extreme_low: float = 0.5
    smart_money_divergence_pct: float = 15.0
    taker_buy_sell_high: float = 1.6
    taker_buy_sell_low: float = 0.6

    def with_overrides(self, overrides: dict[str, float]) -> Layer1Thresholds:
        """Return a copy with per-coin threshold overrides applied."""
        if not overrides:
            return self
        return Layer1Thresholds(
            price_change_pct=float(overrides.get("price_change_pct", self.price_change_pct)),
            volume_spike_multiplier=float(
                overrides.get("volume_spike_multiplier", self.volume_spike_multiplier)
            ),
            min_interval_volume_usd=float(
                overrides.get("min_interval_volume_usd", self.min_interval_volume_usd)
            ),
            min_volume_oi_pct=float(
                overrides.get("min_volume_oi_pct", self.min_volume_oi_pct)
            ),
            min_volume_24h_avg_multiplier=float(
                overrides.get("min_volume_24h_avg_multiplier", self.min_volume_24h_avg_multiplier)
            ),
            oi_change_pct=float(overrides.get("oi_change_pct", self.oi_change_pct)),
            ls_ratio_change_pct=float(
                overrides.get("ls_ratio_change_pct", self.ls_ratio_change_pct)
            ),
            ls_ratio_extreme_high=float(
                overrides.get("ls_ratio_extreme_high", self.ls_ratio_extreme_high)
            ),
            ls_ratio_extreme_low=float(
                overrides.get("ls_ratio_extreme_low", self.ls_ratio_extreme_low)
            ),
            smart_money_divergence_pct=float(
                overrides.get("smart_money_divergence_pct", self.smart_money_divergence_pct)
            ),
            taker_buy_sell_high=float(
                overrides.get("taker_buy_sell_high", self.taker_buy_sell_high)
            ),
            taker_buy_sell_low=float(
                overrides.get("taker_buy_sell_low", self.taker_buy_sell_low)
            ),
        )


@dataclass(slots=True)
class Layer1Config:
    poll_interval_seconds: int = 60
    history_window_size: int = 30
    min_anomalies_to_trigger: int = 1
    thresholds: Layer1Thresholds = field(default_factory=Layer1Thresholds)


@dataclass(slots=True)
class Layer2Config:
    enabled: bool = True
    live_sources_enabled: bool = True
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "qwen3.5:9b"
    ollama_timeout_seconds: float = 45.0
    ollama_disable_thinking: bool = True
    lookback_hours: int = 2
    min_confidence: float = 0.60
    source_timeout_seconds: float = 6.0
    binance_square_search_url: str = ""


@dataclass(slots=True)
class Layer3Config:
    enabled: bool = True
    cooldown_minutes: int = 30
    p1_cooldown_minutes: int = 120
    p0_cooldown_minutes: int = 240
    p0_price_step_breakthrough_pct: float = 20.0
    p0_bypass_layer2: bool = True
    quiet_hours_enabled: bool = True
    quiet_hours_start_bj: int = 0
    quiet_hours_end_bj: int = 9
    cooldown_state_path: Path = Path("data/cooldown_state.json")
    decision_log_path: Path = Path("logs/decisions.jsonl")
    cards_mode: str = "priority"  # "priority" (P0/launch/manual) | "all" | "off"
    cards_keep_latest: int = 15
    cards_max_age_hours: float = 24.0
    paper_trading_enabled: bool = True
    p2_noise_filter_enabled: bool = True
    p2_min_risk_score: int = 2
    p2_min_launch_confidence: int = 50
    telegram_enabled: bool = False
    telegram_bot_token: str = ""
    telegram_chat_ids: tuple[str, ...] = ()
    telegram_allowed_chat_ids: tuple[str, ...] = ()
    telegram_polling_enabled: bool = True
    telegram_auto_subscribe: bool = True
    telegram_subscribers_path: Path = Path("data/telegram_chats.json")
    telegram_timeout_seconds: float = 15.0


@dataclass(slots=True)
class OnChainConfig:
    enabled: bool = True
    poll_interval_seconds: int = 300
    lookback_minutes: int = 60
    top_holders_limit: int = 8
    large_transfer_supply_pct: float = 0.25
    large_transfer_usd_floor: float = 50000.0
    cex_flow_supply_pct: float = 0.20
    split_min_recipients: int = 3
    timeout_seconds: float = 12.0
    alchemy_api_key: str = ""
    ledger_state_path: Path | None = Path("data/onchain_ledger.json")


@dataclass(slots=True)
class CrossExchangeConfig:
    enabled: bool = True
    warn_premium_pct: float = 4.0
    critical_premium_pct: float = 8.0
    min_venue_vol_usd: float = 250000.0
    min_dex_vol_usd: float = 100000.0
    cache_ttl_seconds: float = 120.0
    timeout_seconds: float = 8.0
    include_dex: bool = True


@dataclass(slots=True)
class LoggingConfig:
    level: str = "INFO"
    log_file: Path = Path("logs/monitor.log")


@dataclass(slots=True)
class AppConfig:
    app_env: str = "development"
    dry_run: bool = True
    watchlist_path: Path = Path("config/coins.json")
    binance: BinanceConfig = field(default_factory=BinanceConfig)
    layer1: Layer1Config = field(default_factory=Layer1Config)
    layer2: Layer2Config = field(default_factory=Layer2Config)
    layer3: Layer3Config = field(default_factory=Layer3Config)
    onchain: OnChainConfig = field(default_factory=OnChainConfig)
    cross_exchange: CrossExchangeConfig = field(default_factory=CrossExchangeConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)


def load_config(env_path: str | Path = ".env") -> AppConfig:
    """Load full application configuration from .env + process environment."""
    load_dotenv(env_path, override=False)

    thresholds = Layer1Thresholds(
        price_change_pct=get_float("PRICE_CHANGE_PCT_THRESHOLD", 3.0),
        volume_spike_multiplier=get_float("VOLUME_SPIKE_MULTIPLIER", 3.0),
        min_interval_volume_usd=get_float("MIN_INTERVAL_VOLUME_USD", 50000.0),
        min_volume_oi_pct=get_float("MIN_VOLUME_OI_PCT", 0.5),
        min_volume_24h_avg_multiplier=get_float("MIN_VOLUME_24H_AVG_MULTIPLIER", 2.5),
        oi_change_pct=get_float("OI_CHANGE_PCT_THRESHOLD", 5.0),
        ls_ratio_change_pct=get_float("LS_RATIO_CHANGE_PCT_THRESHOLD", 15.0),
        ls_ratio_extreme_high=get_float("LS_RATIO_EXTREME_HIGH", 2.5),
        ls_ratio_extreme_low=get_float("LS_RATIO_EXTREME_LOW", 0.5),
        smart_money_divergence_pct=get_float("SMART_MONEY_DIVERGENCE_PCT_THRESHOLD", 15.0),
        taker_buy_sell_high=get_float("TAKER_BUY_SELL_HIGH_THRESHOLD", 1.6),
        taker_buy_sell_low=get_float("TAKER_BUY_SELL_LOW_THRESHOLD", 0.6),
    )

    return AppConfig(
        app_env=get_str("APP_ENV", "development"),
        dry_run=get_bool("DRY_RUN", True),
        watchlist_path=Path(get_str("WATCHLIST_PATH", "config/coins.json")),
        binance=BinanceConfig(
            base_url=get_str("BINANCE_FUTURES_BASE_URL", "https://fapi.binance.com").rstrip("/"),
            api_key=get_str("BINANCE_API_KEY", ""),
            timeout_seconds=get_float("BINANCE_TIMEOUT_SECONDS", 5.0),
            request_delay_ms=get_int("BINANCE_REQUEST_DELAY_MS", 0),
            ls_ratio_period=get_str("BINANCE_LS_RATIO_PERIOD", "5m"),
        ),
        layer1=Layer1Config(
            poll_interval_seconds=get_int("POLL_INTERVAL_SECONDS", 60),
            history_window_size=get_int("HISTORY_WINDOW_SIZE", 30),
            min_anomalies_to_trigger=get_int("MIN_ANOMALIES_TO_TRIGGER", 1),
            thresholds=thresholds,
        ),
        layer2=Layer2Config(
            enabled=get_bool("LAYER2_ENABLED", True),
            live_sources_enabled=get_bool("LAYER2_LIVE_SOURCES_ENABLED", True),
            ollama_base_url=get_str("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/"),
            ollama_model=get_str("OLLAMA_MODEL", "qwen3.5:9b"),
            ollama_timeout_seconds=get_float("OLLAMA_TIMEOUT_SECONDS", 45.0),
            ollama_disable_thinking=get_bool("OLLAMA_DISABLE_THINKING", True),
            lookback_hours=get_int("LAYER2_LOOKBACK_HOURS", 2),
            min_confidence=get_float("LAYER2_MIN_CONFIDENCE", 0.60),
            source_timeout_seconds=get_float("LAYER2_SOURCE_TIMEOUT_SECONDS", 6.0),
            binance_square_search_url=get_str("BINANCE_SQUARE_SEARCH_URL", ""),
        ),
        layer3=Layer3Config(
            enabled=get_bool("LAYER3_ENABLED", True),
            cooldown_minutes=get_int("ALERT_COOLDOWN_MINUTES", 30),
            p1_cooldown_minutes=get_int("P1_COOLDOWN_MINUTES", 120),
            p0_cooldown_minutes=get_int("P0_COOLDOWN_MINUTES", 240),
            p0_price_step_breakthrough_pct=get_float("P0_PRICE_STEP_BREAKTHROUGH_PCT", 20.0),
            p0_bypass_layer2=get_bool("P0_BYPASS_LAYER2", True),
            quiet_hours_enabled=get_bool("QUIET_HOURS_ENABLED", True),
            quiet_hours_start_bj=get_int("QUIET_HOURS_START_BJ", 0),
            quiet_hours_end_bj=get_int("QUIET_HOURS_END_BJ", 9),
            cooldown_state_path=Path(get_str("COOLDOWN_STATE_PATH", "data/cooldown_state.json")),
            decision_log_path=Path(get_str("DECISION_LOG_PATH", "logs/decisions.jsonl")),
            cards_mode=(
                get_str("CARDS_MODE", "priority").strip().lower()
                if get_str("CARDS_MODE", "priority").strip().lower() in {"priority", "all", "off"}
                else "priority"
            ),
            cards_keep_latest=get_int("CARDS_KEEP_LATEST", 15),
            cards_max_age_hours=get_float("CARDS_MAX_AGE_HOURS", 24.0),
            paper_trading_enabled=get_bool("PAPER_TRADING_ENABLED", True),
            p2_noise_filter_enabled=get_bool("P2_NOISE_FILTER_ENABLED", True),
            p2_min_risk_score=get_int("P2_MIN_RISK_SCORE", 2),
            p2_min_launch_confidence=get_int("P2_MIN_LAUNCH_CONFIDENCE", 50),
            telegram_enabled=get_bool("TELEGRAM_ENABLED", False),
            telegram_bot_token=get_str("TELEGRAM_BOT_TOKEN", ""),
            telegram_chat_ids=_split_csv(get_str("TELEGRAM_CHAT_IDS", ""), ()),
            telegram_allowed_chat_ids=_split_csv(get_str("TELEGRAM_ALLOWED_CHAT_IDS", ""), ()),
            telegram_polling_enabled=get_bool("TELEGRAM_POLLING_ENABLED", True),
            telegram_auto_subscribe=get_bool("TELEGRAM_AUTO_SUBSCRIBE", True),
            telegram_subscribers_path=Path(
                get_str("TELEGRAM_SUBSCRIBERS_PATH", "data/telegram_chats.json")
            ),
            telegram_timeout_seconds=get_float("TELEGRAM_TIMEOUT_SECONDS", 15.0),
        ),
        onchain=OnChainConfig(
            enabled=get_bool("ONCHAIN_ENABLED", True),
            poll_interval_seconds=get_int("ONCHAIN_POLL_INTERVAL_SECONDS", 300),
            lookback_minutes=get_int("ONCHAIN_LOOKBACK_MINUTES", 60),
            top_holders_limit=get_int("ONCHAIN_TOP_HOLDERS_LIMIT", 8),
            large_transfer_supply_pct=get_float("ONCHAIN_LARGE_TRANSFER_PCT", 0.25),
            large_transfer_usd_floor=get_float("ONCHAIN_LARGE_TRANSFER_USD", 50000.0),
            cex_flow_supply_pct=get_float("ONCHAIN_CEX_FLOW_PCT", 0.20),
            split_min_recipients=get_int("ONCHAIN_SPLIT_MIN_RECIPIENTS", 3),
            timeout_seconds=get_float("ONCHAIN_TIMEOUT_SECONDS", 12.0),
            alchemy_api_key=get_str("ALCHEMY_API_KEY", ""),
            ledger_state_path=Path(
                get_str("ONCHAIN_LEDGER_STATE_PATH", "data/onchain_ledger.json")
            ),
        ),
        cross_exchange=CrossExchangeConfig(
            enabled=get_bool("CROSS_EXCHANGE_ENABLED", True),
            warn_premium_pct=get_float("CROSS_EXCHANGE_WARN_PREMIUM_PCT", 4.0),
            critical_premium_pct=get_float("CROSS_EXCHANGE_CRITICAL_PREMIUM_PCT", 8.0),
            min_venue_vol_usd=get_float("CROSS_EXCHANGE_MIN_VENUE_VOL_USD", 250000.0),
            min_dex_vol_usd=get_float("CROSS_EXCHANGE_MIN_DEX_VOL_USD", 100000.0),
            cache_ttl_seconds=get_float("CROSS_EXCHANGE_CACHE_TTL_SECONDS", 120.0),
            timeout_seconds=get_float("CROSS_EXCHANGE_TIMEOUT_SECONDS", 8.0),
            include_dex=get_bool("CROSS_EXCHANGE_INCLUDE_DEX", True),
        ),
        logging=LoggingConfig(
            level=get_str("LOG_LEVEL", "INFO"),
            log_file=Path(get_str("LOG_FILE", "logs/monitor.log")),
        ),
    )
