"""Local Ollama HTTP client skeleton (pure stdlib) and dry-run stub."""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from abc import ABC, abstractmethod

from config.settings import Layer2Config

logger = logging.getLogger(__name__)


class OllamaError(RuntimeError):
    """Raised when a local Ollama request fails."""


class LLMClient(ABC):
    """Abstract client interface for Layer 2 LLM inference."""

    @property
    @abstractmethod
    def model_name(self) -> str:
        """Model identifier used for inference."""

    @abstractmethod
    def generate_json(self, system_prompt: str, user_prompt: str) -> str:
        """Return raw JSON string produced by the LLM."""


class OllamaClient(LLMClient):
    """Minimal REST client for a local Ollama server (e.g., Windows 5080 host)."""

    def __init__(self, config: Layer2Config) -> None:
        self.config = config
        self._endpoint = f"{config.ollama_base_url.rstrip('/')}/api/generate"

    @property
    def model_name(self) -> str:
        return self.config.ollama_model

    def generate_json(self, system_prompt: str, user_prompt: str) -> str:
        payload: dict[str, object] = {
            "model": self.config.ollama_model,
            "system": system_prompt,
            "prompt": user_prompt,
            "format": "json",
            "stream": False,
            "options": {"temperature": 0.1},
        }
        if self.config.ollama_disable_thinking:
            payload["think"] = False
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            self._endpoint,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.config.ollama_timeout_seconds) as resp:
                raw_body = resp.read().decode("utf-8")
                parsed = json.loads(raw_body)
                return str(parsed.get("response", "")).strip()
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:300]
            raise OllamaError(f"Ollama HTTP {exc.code} at {self._endpoint}: {body}") from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise OllamaError(f"Ollama request failed at {self._endpoint}: {exc}") from exc


class DryRunOllamaClient(LLMClient):
    """Deterministic stub client used when running in dry-run / offline tests."""

    def __init__(
        self,
        *,
        model: str = "dry-run-stub",
        default_pass: bool = True,
        default_confidence: float = 0.78,
        default_sentiment: str = "bullish",
        default_reason: str = "Dry-run stub: anomaly aligns with simulated positive catalyst.",
    ) -> None:
        self._model = model
        self._default_pass = default_pass
        self._default_confidence = default_confidence
        self._default_sentiment = default_sentiment
        self._default_reason = default_reason

    @property
    def model_name(self) -> str:
        return self._model

    def generate_json(self, system_prompt: str, user_prompt: str) -> str:
        return json.dumps(
            {
                "passed": self._default_pass,
                "sentiment": self._default_sentiment,
                "confidence": self._default_confidence,
                "reason": self._default_reason,
                "summary": "Dry-run simulated Layer 2 summary (Ollama not invoked).",
            }
        )
