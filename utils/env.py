"""Lightweight stdlib .env loader and typed environment helpers."""

from __future__ import annotations

import os
from pathlib import Path


def load_dotenv(env_path: str | Path = ".env", *, override: bool = False) -> dict[str, str]:
    """Load key=value pairs from a .env file into os.environ.

    Uses pure Python stdlib so the project has zero mandatory third-party
    dependencies. Existing process environment variables are preserved unless
    ``override=True``.
    """
    path = Path(env_path)
    loaded: dict[str, str] = {}
    if not path.is_file():
        return loaded

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue

        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].strip()

        loaded[key] = value
        if override or key not in os.environ:
            os.environ[key] = value

    return loaded


def get_str(key: str, default: str = "") -> str:
    value = os.environ.get(key)
    return default if value is None else value.strip()


def get_bool(key: str, default: bool = False) -> bool:
    value = os.environ.get(key)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def get_int(key: str, default: int) -> int:
    value = os.environ.get(key)
    if value is None or value.strip() == "":
        return default
    return int(value.strip())


def get_float(key: str, default: float) -> float:
    value = os.environ.get(key)
    if value is None or value.strip() == "":
        return default
    return float(value.strip())
