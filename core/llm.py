"""Resilient single-key Gemini client with 3 increasing-delay retries and backup failover."""

from __future__ import annotations

import time
from collections.abc import Callable

from google import genai
from google.genai import types as genai_types
from pydantic import BaseModel

from core.config import Settings
from core.schemas import LLMResponse

GenerateFn = Callable[[str, str, str | None, type[BaseModel] | None], str]
SleepFn = Callable[[float], None]


class GeminiClientError(RuntimeError):
    """Sanitized error raised when Gemini primary and backup models fail."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class GeminiRateLimitError(GeminiClientError):
    """Clean HTTP 429 error raised when Gemini quota is exhausted."""

    def __init__(self, message: str, *, status_code: int = 429) -> None:
        super().__init__(message, status_code=status_code)


def _status_code(exc: BaseException | None) -> int | None:
    if exc is None:
        return None
    for attr in ("status_code", "code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int):
            return val
    return 429 if "429" in str(exc) else None


class GuardedGeminiClient:
    """Single-.env-key Gemini wrapper with 3 primary retries and backup model fallback."""

    def __init__(
        self, settings: Settings, *, generate_fn: GenerateFn | None = None,
        sleep_fn: SleepFn = time.sleep, retry_delays: tuple[float, float, float] = (1.0, 2.0, 4.0),
    ) -> None:
        if len(retry_delays) != 3 or not (0 < retry_delays[0] < retry_delays[1] < retry_delays[2]):
            raise ValueError("retry_delays must contain 3 strictly increasing positive delays")
        self._api_key = settings.gemini_api_key.get_secret_value()
        self._primary, self._backup = settings.primary_model, settings.backup_model
        self._generate_fn, self._sleep_fn, self._retry_delays = generate_fn, sleep_fn, retry_delays
        self._sdk_client: genai.Client | None = None

    def generate_text(
        self, prompt: str, *, system_instruction: str | None = None,
        response_schema: type[BaseModel] | None = None,
    ) -> LLMResponse:
        """Try primary model 3 times with increasing backoff before falling back to backup."""
        if not prompt.strip():
            raise ValueError("Prompt must not be empty")
        last_exc: BaseException | None = None
        for attempt, delay in enumerate(self._retry_delays, start=1):
            try:
                text = self._invoke(self._primary, prompt, system_instruction, response_schema)
                return LLMResponse(
                    text=text, model_used=self._primary, used_backup=False,
                    primary_attempts=attempt, total_attempts=attempt,
                )
            except Exception as exc:
                last_exc = exc
                self._sleep_fn(delay)
        try:
            text = self._invoke(self._backup, prompt, system_instruction, response_schema)
            return LLMResponse(
                text=text, model_used=self._backup, used_backup=True,
                primary_attempts=3, total_attempts=4,
            )
        except Exception as exc:
            code = _status_code(exc) or _status_code(last_exc)
            safe_msg = str(exc).replace(self._api_key, "[REDACTED]")
            if code == 429:
                raise GeminiRateLimitError(f"Gemini rate limit (429): {safe_msg}") from exc
            raise GeminiClientError(f"Gemini failed: {safe_msg}", status_code=code) from exc

    def _invoke(
        self, model: str, prompt: str,
        system_instruction: str | None, response_schema: type[BaseModel] | None,
    ) -> str:
        if self._generate_fn is not None:
            return self._generate_fn(model, prompt, system_instruction, response_schema)
        if self._sdk_client is None:
            self._sdk_client = genai.Client(api_key=self._api_key)
        config: genai_types.GenerateContentConfig | None = None
        if system_instruction is not None or response_schema is not None:
            config = genai_types.GenerateContentConfig(
                system_instruction=system_instruction,
                response_mime_type="application/json" if response_schema is not None else None,
                response_json_schema=(
                    response_schema.model_json_schema() if response_schema is not None else None
                ),
            )
        resp = self._sdk_client.models.generate_content(model=model, contents=prompt, config=config)
        if resp.text is None:
            raise GeminiClientError("Empty response body from Gemini")
        return resp.text
