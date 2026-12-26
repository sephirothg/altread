"""Layer 1: Pure-Python Binance futures polling and anomaly detection (zero LLM)."""

from layer1.binance_client import (
    BinanceFuturesClient,
    MarketDataClient,
    MarketDataError,
    MockMarketDataClient,
)
from layer1.detector import AnomalyDetector
from layer1.extensions import AnomalyRule, Layer1HookRegistry, SignalProvider
from layer1.launch_scorer import EntryPlan, LaunchAssessment, LaunchFactor, LaunchScorer
from layer1.liquidation_stream import LiquidationStream, LiquidationSummary
from layer1.poller import Layer1Poller
from layer1.risk_scorer import RiskAssessment, RiskFactorHit, RiskScorer
from layer1.rules import (
    LongShortRatioRule,
    OpenInterestSpikeRule,
    PriceChangeRule,
    SmartMoneyProxyRule,
    VolumeSpikeRule,
    build_default_rules,
)

__all__ = [
    "AnomalyDetector",
    "AnomalyRule",
    "BinanceFuturesClient",
    "EntryPlan",
    "LaunchAssessment",
    "LaunchFactor",
    "LaunchScorer",
    "Layer1HookRegistry",
    "Layer1Poller",
    "LongShortRatioRule",
    "MarketDataClient",
    "MarketDataError",
    "MockMarketDataClient",
    "OpenInterestSpikeRule",
    "PriceChangeRule",
    "RiskAssessment",
    "RiskFactorHit",
    "RiskScorer",
    "SignalProvider",
    "SmartMoneyProxyRule",
    "VolumeSpikeRule",
    "build_default_rules",
]
