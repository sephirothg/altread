"""Typed application settings loaded from .env and environment variables."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from utils.env import get_bool, get_float, get_int, get_str, load_dotenv

DEFAULT_NEWS_RSS_URLS: tuple[str, ...] = (
    "https://cointelegraph.com/rss",
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://decrypt.co/feed",
)
DEFAULT_REDDIT_SUBREDDITS: tuple[str, ...] = (
    "CryptoCurrency",
    "CryptoMarkets",
    "altcoin",
    "binance",
)


def _split_csv(raw: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    if not raw.strip():
        return default
    parts = tuple(item.strip() for item in raw.split(",") if item.strip())
    return parts or default


@dataclass(slots=True)
class BinanceConfig:
    base_url: str = "https://fapi.binance.com"
    api_key: str = ""
    api_secret: str = ""
    timeout_seconds: float = 10.0
    request_delay_ms: int = 100
    ls_ratio_period: str = "5m"


@dataclass(slots=True)
class Layer1Thresholds:
    price_change_pct: float = 3.0
    volume_spike_multiplier: float = 2.5
    min_interval_volume_usd: float = 15000.0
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
    source_timeout_seconds: float = 10.0
    news_rss_urls: tuple[str, ...] = DEFAULT_NEWS_RSS_URLS
    cryptopanic_api_token: str = ""
    reddit_subreddits: tuple[str, ...] = DEFAULT_REDDIT_SUBREDDITS
    reddit_user_agent: str = "windows:altcoin-monitor:v0.2 (by /u/local_monitor)"
    binance_square_search_url: str = ""
    x_bearer_token: str = ""
    x_rss_bridge_urls: tuple[str, ...] = ()


@dataclass(slots=True)
class Layer3Config:
    enabled: bool = True
    cooldown_minutes: int = 30
    cooldown_state_path: Path = Path("data/cooldown_state.json")
    decision_log_path: Path = Path("logs/decisions.jsonl")
    imessage_enabled: bool = False
    imessage_transport: str = "auto"  # auto | webhook | ssh
    imessage_timeout_seconds: float = 15.0
    mac_mini_tailscale_host: str = ""
    mac_mini_ssh_port: int = 22
    mac_mini_ssh_user: str = ""
    mac_mini_ssh_key_path: str = ""
    imessage_recipient: str = ""
    imessage_webhook_url: str = ""
    imessage_api_token: str = ""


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
    logging: LoggingConfig = field(default_factory=LoggingConfig)


def load_config(env_path: str | Path = ".env") -> AppConfig:
    """Load full application configuration from .env + process environment."""
    load_dotenv(env_path, override=False)

    thresholds = Layer1Thresholds(
        price_change_pct=get_float("PRICE_CHANGE_PCT_THRESHOLD", 3.0),
        volume_spike_multiplier=get_float("VOLUME_SPIKE_MULTIPLIER", 2.5),
        min_interval_volume_usd=get_float("MIN_INTERVAL_VOLUME_USD", 15000.0),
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
            api_secret=get_str("BINANCE_API_SECRET", ""),
            timeout_seconds=get_float("BINANCE_TIMEOUT_SECONDS", 10.0),
            request_delay_ms=get_int("BINANCE_REQUEST_DELAY_MS", 100),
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
            source_timeout_seconds=get_float("LAYER2_SOURCE_TIMEOUT_SECONDS", 10.0),
            news_rss_urls=_split_csv(get_str("LAYER2_NEWS_RSS_URLS", ""), DEFAULT_NEWS_RSS_URLS),
            cryptopanic_api_token=get_str("CRYPTOPANIC_API_TOKEN", ""),
            reddit_subreddits=_split_csv(get_str("REDDIT_SUBREDDITS", ""), DEFAULT_REDDIT_SUBREDDITS),
            reddit_user_agent=get_str(
                "REDDIT_USER_AGENT",
                "windows:altcoin-monitor:v0.2 (by /u/local_monitor)",
            ),
            binance_square_search_url=get_str("BINANCE_SQUARE_SEARCH_URL", ""),
            x_bearer_token=get_str("X_BEARER_TOKEN", ""),
            x_rss_bridge_urls=_split_csv(get_str("X_RSS_BRIDGE_URLS", ""), ()),
        ),
        layer3=Layer3Config(
            enabled=get_bool("LAYER3_ENABLED", True),
            cooldown_minutes=get_int("ALERT_COOLDOWN_MINUTES", 30),
            cooldown_state_path=Path(get_str("COOLDOWN_STATE_PATH", "data/cooldown_state.json")),
            decision_log_path=Path(get_str("DECISION_LOG_PATH", "logs/decisions.jsonl")),
            imessage_enabled=get_bool("IMESSAGE_ENABLED", False),
            imessage_transport=get_str("IMESSAGE_TRANSPORT", "auto").lower(),
            imessage_timeout_seconds=get_float("IMESSAGE_TIMEOUT_SECONDS", 15.0),
            mac_mini_tailscale_host=get_str("MAC_MINI_TAILSCALE_HOST", ""),
            mac_mini_ssh_port=get_int("MAC_MINI_SSH_PORT", 22),
            mac_mini_ssh_user=get_str("MAC_MINI_SSH_USER", ""),
            mac_mini_ssh_key_path=get_str("MAC_MINI_SSH_KEY_PATH", ""),
            imessage_recipient=get_str("IMESSAGE_RECIPIENT", ""),
            imessage_webhook_url=get_str("IMESSAGE_WEBHOOK_URL", ""),
            imessage_api_token=get_str("IMESSAGE_API_TOKEN", ""),
        ),
        logging=LoggingConfig(
            level=get_str("LOG_LEVEL", "INFO"),
            log_file=Path(get_str("LOG_FILE", "logs/monitor.log")),
        ),
    )
