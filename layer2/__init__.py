"""Layer 2: Trigger-only local Ollama text cleaning and structured judgment."""

from layer2.analyzer import Layer2Analyzer
from layer2.extensions import ContextSource, Layer2HookRegistry, TriggerEnricher
from layer2.interface import TriggerHandler
from layer2.news_source import CryptoNewsSource
from layer2.ollama_client import DryRunOllamaClient, LLMClient, OllamaClient, OllamaError
from layer2.social_sources import BinanceSquareSource, RedditSocialSource, XSocialSource
from layer2.sources import (
    NewsPlaceholderSource,
    SocialPlaceholderSource,
    build_default_sources,
    build_live_sources,
    build_placeholder_sources,
)

__all__ = [
    "BinanceSquareSource",
    "ContextSource",
    "CryptoNewsSource",
    "DryRunOllamaClient",
    "LLMClient",
    "Layer2Analyzer",
    "Layer2HookRegistry",
    "NewsPlaceholderSource",
    "OllamaClient",
    "OllamaError",
    "RedditSocialSource",
    "SocialPlaceholderSource",
    "TriggerEnricher",
    "TriggerHandler",
    "XSocialSource",
    "build_default_sources",
    "build_live_sources",
    "build_placeholder_sources",
]
