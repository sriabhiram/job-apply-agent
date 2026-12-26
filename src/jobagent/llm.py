"""Every Gemini call goes through here: pinned model chain, backoff, per-run budget, call log."""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, ValidationError

from jobagent.settings import Settings

RETRYABLE_CODES = {429, 500, 502, 503, 504}
REQUEST_TIMEOUT_MS = 60_000  # types.HttpOptions.timeout is in milliseconds
# Why one model gave no answer to one prompt.
_NOT_FOUND = object()  # 404: unknown or retired model
_UNAVAILABLE = object()  # every backoff is spent
_INVALID = object()  # never returned a valid object

Generate = Callable[[str, str, type[BaseModel]], Any]  # (model, prompt, schema) -> parsed


class LLMUnavailable(Exception):
    """Every model in the chain failed, or the per-run call budget is spent."""


class LLMModelNotFound(Exception):
    """Every model in the chain returned 404: a configuration error, not a temporary one."""


class LLMInvalidOutput(Exception):
    """Every model that exists returned invalid output for this prompt."""


@dataclass(frozen=True)
class CallRecord:
    step: str
    model: str
    status: str  # ok | retry | unavailable | invalid | error
    duration_ms: int


def _gemini_generate(api_key: str | None) -> Generate:
    client = genai.Client(
        api_key=api_key, http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS)
    )

    def generate(model: str, prompt: str, schema: type[BaseModel]):
        response = client.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json", response_schema=schema
            ),
        )
        return response.parsed

    return generate


class LLMClient:
    def __init__(
        self,
        settings: Settings,
        *,
        generate: Generate | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        recorder: Callable[[CallRecord], None] | None = None,
    ):
        self.models = settings.model_chain
        self.backoffs = settings.backoffs
        self.budget = settings.llm_budget_per_run
        self.min_interval = settings.gemini_min_interval_seconds
        self.calls = 0
        self._generate = generate or _gemini_generate(settings.google_api_key)
        self._sleep = sleep
        self._clock = clock
        self._recorder = recorder
        self._last_call: float | None = None
        self._missing: set[str] = set()  # models that returned 404
        self._cooling: set[str] = set()  # models that used up their backoffs

    def ask(self, prompt: str, schema: type[BaseModel], step: str) -> BaseModel:
        """Return a validated `schema` object.

        Raises LLMModelNotFound if no model exists, LLMInvalidOutput if every model that exists
        returned invalid output, and LLMUnavailable otherwise. Models that returned 404 or used up
        their backoffs are skipped on later calls.
        """
        failures = []
        for model in self.models:
            if model in self._missing:
                result = _NOT_FOUND
            elif model in self._cooling:
                result = _UNAVAILABLE
            else:
                result = self._try_model(model, prompt, schema, step)
            if result is _NOT_FOUND:
                self._missing.add(model)
            elif result is _UNAVAILABLE:
                self._cooling.add(model)
            elif result is not _INVALID:
                return result
            failures.append(result)
        names = ", ".join(self.models)
        if all(failure is _NOT_FOUND for failure in failures):
            raise LLMModelNotFound(f"no model found: {names}. Check JOBAGENT_GEMINI_MODELS.")
        if all(failure in (_INVALID, _NOT_FOUND) for failure in failures):
            raise LLMInvalidOutput(f"no valid output from: {names}")
        raise LLMUnavailable(f"every model failed: {names}")

    def _try_model(self, model: str, prompt: str, schema: type[BaseModel], step: str):
        waits = iter(self.backoffs)
        invalid_retries_left = 1
        while True:
            self._spend_budget()
            self._pace()
            started = self._clock()
            try:
                parsed = self._generate(model, prompt, schema)
                if not isinstance(parsed, schema):
                    raise ValueError("response did not match the schema")
            # httpx.TransportError: timeouts and connection failures, treated like a 503.
            except (errors.APIError, httpx.TransportError) as exc:
                if isinstance(exc, httpx.TransportError) or exc.code in RETRYABLE_CODES:
                    delay = next(waits, None)
                    status = "retry" if delay is not None else "unavailable"
                    self._record(step, model, status, started)
                    if delay is None:
                        return _UNAVAILABLE
                    self._check_budget()  # don't wait for a retry that can't happen
                    self._sleep(delay)
                    continue
                self._record(step, model, "error", started)
                if exc.code == 404:  # unknown or retired model: try the next one
                    return _NOT_FOUND
                raise
            except (ValidationError, ValueError):
                self._record(step, model, "invalid", started)
                if invalid_retries_left:
                    invalid_retries_left -= 1
                    continue
                return _INVALID
            self._record(step, model, "ok", started)
            return parsed

    def _check_budget(self) -> None:
        if self.calls >= self.budget:
            raise LLMUnavailable(f"per-run budget of {self.budget} Gemini calls is spent")

    def _spend_budget(self) -> None:
        self._check_budget()
        self.calls += 1

    def _pace(self) -> None:
        if self._last_call is not None:
            wait = self.min_interval - (self._clock() - self._last_call)
            if wait > 0:
                self._sleep(wait)

    def _record(self, step: str, model: str, status: str, started: float) -> None:
        self._last_call = self._clock()
        if self._recorder is None:
            return
        record = CallRecord(step, model, status, int((self._last_call - started) * 1000))
        try:
            self._recorder(record)
        except Exception:  # noqa: BLE001 - call logging must never break a run
            logging.getLogger(__name__).warning("llm call log failed", exc_info=True)
