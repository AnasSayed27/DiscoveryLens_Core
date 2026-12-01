"""Environment-backed configuration loader for DiscoveryLens Core."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

_TRACE_FILE_RE = re.compile(r'File\s+["\'][^"\']+["\'](?:,\s*line\s+\d+)?', re.IGNORECASE)
_TRACEBACK_RE = re.compile(r"traceback(?:\s*\(most recent call last\):?)?", re.IGNORECASE)


class Settings(BaseModel):
    """Immutable runtime settings loaded from environment / .env."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    gemini_api_key: SecretStr
    tavily_api_key: SecretStr
    discovery_api_key: SecretStr
    primary_model: str = Field(min_length=1)
    backup_model: str = Field(min_length=1)
    stage1_search_cap: int = Field(default=6, ge=1, le=6)
    stage2_search_cap: int = Field(default=4, ge=1, le=4)

    @field_validator("gemini_api_key", "tavily_api_key", "discovery_api_key")
    @classmethod
    def _require_non_blank_secret(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("API key secret must not be empty")
        return value


def load_settings(
    env: Mapping[str, str] | None = None,
    *,
    dotenv_path: str | Path | None = ".env",
) -> Settings:
    """Load and validate Settings from explicit mapping or .env + process environment."""
    source: dict[str, str] = {}
    if env is not None:
        source = dict(env)
    else:
        if dotenv_path is not None and Path(dotenv_path).is_file():
            for key, val in dotenv_values(dotenv_path).items():
                if val is not None:
                    source[key] = val
        source.update(os.environ)

    payload: dict[str, object] = {}
    key_map = {
        "GEMINI_API_KEY": "gemini_api_key",
        "TAVILY_API_KEY": "tavily_api_key",
        "DISCOVERY_API_KEY": "discovery_api_key",
        "AI_MODEL": "primary_model",
        "Backup_MODEL": "backup_model",
        "STAGE1_SEARCH_CAP": "stage1_search_cap",
        "STAGE2_SEARCH_CAP": "stage2_search_cap",
    }
    for env_key, field_name in key_map.items():
        raw_val = source.get(env_key)
        if raw_val is not None and raw_val.strip() != "":
            payload[field_name] = raw_val
    return Settings.model_validate(payload)


def sanitize_error(exc: Exception, settings: Settings) -> str:
    """Scrub configured secrets and traceback internals from client-facing errors."""
    msg = str(exc) or "Pipeline run failed"
    for sec in (settings.gemini_api_key, settings.tavily_api_key, settings.discovery_api_key):
        if val := sec.get_secret_value():
            msg = msg.replace(val, "[REDACTED]")
    msg = _TRACE_FILE_RE.sub("[internal]", _TRACEBACK_RE.sub("Internal error:", msg))
    return msg[:450].strip() or "Pipeline run failed"
