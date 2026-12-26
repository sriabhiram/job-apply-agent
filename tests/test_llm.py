import logging

import httpx
import pytest
from google.genai import errors
from pydantic import BaseModel

from jobagent.llm import (
    CallRecord,
    LLMClient,
    LLMInvalidOutput,
    LLMModelNotFound,
    LLMUnavailable,
)


class Out(BaseModel):
    answer: str


def _err(code: int) -> Exception:
    if code >= 500:
        return errors.ServerError(code, {"error": {}})
    return errors.ClientError(code, {"error": {}})


def _client(make_settings, outcomes, models="m1,m2", **overrides):
    """outcomes are consumed one per generate() call: an Out, None (invalid) or an Exception."""
    seen, sleeps, records = [], [], []
    queue = iter(outcomes)

    def generate(model, prompt, schema):
        seen.append(model)
        item = next(queue)
        if isinstance(item, Exception):
            raise item
        return item

    settings = make_settings(gemini_models=models, llm_backoff_seconds="1,2", **overrides)
    client = LLMClient(settings, generate=generate, sleep=sleeps.append, recorder=records.append)
    return client, seen, sleeps, records


def _statuses(records):
    return [r.status for r in records]


def test_success_on_first_model(make_settings):
    client, seen, sleeps, records = _client(make_settings, [Out(answer="hi")])
    assert client.ask("p", Out, "score") == Out(answer="hi")
    assert seen == ["m1"] and sleeps == [] and client.calls == 1
    assert len(records) == 1
    assert (records[0].step, records[0].model, records[0].status) == ("score", "m1", "ok")
    assert isinstance(records[0], CallRecord)


def test_retries_same_model_with_backoff_on_503(make_settings):
    client, seen, sleeps, records = _client(make_settings, [_err(503), Out(answer="ok")])
    assert client.ask("p", Out, "score").answer == "ok"
    assert seen == ["m1", "m1"] and sleeps == [1.0]
    assert _statuses(records) == ["retry", "ok"]


def test_falls_through_to_next_model_after_backoffs_are_spent(make_settings):
    client, seen, sleeps, records = _client(
        make_settings, [_err(503), _err(429), _err(503), Out(answer="ok")]
    )
    assert client.ask("p", Out, "score").answer == "ok"
    assert seen == ["m1", "m1", "m1", "m2"] and sleeps == [1.0, 2.0]
    assert _statuses(records) == ["retry", "retry", "unavailable", "ok"]


def test_raises_llm_unavailable_when_every_model_fails(make_settings):
    client, seen, _, _ = _client(make_settings, [_err(503)] * 6)
    with pytest.raises(LLMUnavailable):
        client.ask("p", Out, "score")
    assert len(seen) == 6


def test_invalid_output_is_retried_once_then_next_model(make_settings):
    client, seen, _, records = _client(make_settings, [None, None, Out(answer="ok")])
    assert client.ask("p", Out, "score").answer == "ok"
    assert seen == ["m1", "m1", "m2"]
    assert _statuses(records) == ["invalid", "invalid", "ok"]


def test_budget_stops_the_run(make_settings):
    client, seen, _, _ = _client(make_settings, [_err(503)] * 5, llm_budget_per_run=2)
    with pytest.raises(LLMUnavailable, match="budget"):
        client.ask("p", Out, "score")
    assert len(seen) == 2


def test_budget_is_shared_across_asks(make_settings):
    client, _, _, _ = _client(
        make_settings, [Out(answer="a"), Out(answer="b")], llm_budget_per_run=1
    )
    client.ask("p", Out, "score")
    with pytest.raises(LLMUnavailable, match="budget"):
        client.ask("p", Out, "score")


def test_non_retryable_client_error_propagates(make_settings):
    client, seen, _, records = _client(make_settings, [_err(400)])
    with pytest.raises(errors.ClientError):
        client.ask("p", Out, "score")
    assert seen == ["m1"] and _statuses(records) == ["error"]


def test_unknown_model_404_moves_to_next_model(make_settings):
    client, seen, _, records = _client(make_settings, [_err(404), Out(answer="ok")])
    assert client.ask("p", Out, "score").answer == "ok"
    assert seen == ["m1", "m2"]
    assert _statuses(records) == ["error", "ok"]


def test_a_failing_recorder_never_breaks_a_call(make_settings, caplog):
    def boom(_record):
        raise RuntimeError("db down")

    settings = make_settings(gemini_models="m1")
    client = LLMClient(settings, generate=lambda m, p, s: Out(answer="ok"), recorder=boom)
    with caplog.at_level(logging.WARNING, logger="jobagent.llm"):
        assert client.ask("p", Out, "score").answer == "ok"
    [log] = [r for r in caplog.records if r.name == "jobagent.llm"]
    assert log.levelno == logging.WARNING
    assert log.getMessage() == "llm call log failed"
    assert log.exc_info[0] is RuntimeError


def test_calls_are_spaced_by_the_minimum_interval(make_settings):
    now, sleeps = [100.0], []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    settings = make_settings(gemini_models="m1", gemini_min_interval_seconds=5)
    client = LLMClient(
        settings, generate=lambda m, p, s: Out(answer="x"), sleep=sleep, clock=lambda: now[0]
    )
    client.ask("p", Out, "t")
    client.ask("p", Out, "t")
    assert sleeps == [5.0]


def test_db_recorder_writes_llm_calls_rows():
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session
    from sqlalchemy.pool import StaticPool

    from jobagent.db.tables import Base, LlmCallRow
    from jobagent.llm_log import db_recorder

    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db_recorder(engine)(CallRecord(step="score", model="m1", status="ok", duration_ms=12))
    with Session(engine) as session:
        row = session.scalars(select(LlmCallRow)).one()
    assert (row.step, row.model, row.status, row.duration_ms) == ("score", "m1", "ok", 12)


@pytest.mark.parametrize("code", [500, 502, 504])
def test_server_errors_are_retried(make_settings, code):
    client, seen, sleeps, records = _client(make_settings, [_err(code), Out(answer="ok")])
    assert client.ask("p", Out, "score").answer == "ok"
    assert seen == ["m1", "m1"] and sleeps == [1.0]
    assert _statuses(records) == ["retry", "ok"]


@pytest.mark.parametrize("exc_class", [httpx.ConnectError, httpx.ReadTimeout, httpx.ReadError])
def test_transport_errors_back_off_then_fall_through(make_settings, exc_class):
    failures = [exc_class("boom") for _ in range(3)]
    client, seen, sleeps, records = _client(make_settings, [*failures, Out(answer="ok")])
    assert client.ask("p", Out, "score").answer == "ok"
    assert seen == ["m1", "m1", "m1", "m2"] and sleeps == [1.0, 2.0]
    assert _statuses(records) == ["retry", "retry", "unavailable", "ok"]


def test_transport_errors_on_every_model_raise_llm_unavailable(make_settings):
    client, seen, _, _ = _client(make_settings, [httpx.ConnectError("down")] * 6)
    with pytest.raises(LLMUnavailable):
        client.ask("p", Out, "score")
    assert len(seen) == 6


def test_a_transport_error_counts_for_pacing(make_settings):
    now, sleeps = [100.0], []
    queue = iter([httpx.ReadTimeout("slow"), Out(answer="ok")])

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    def generate(model, prompt, schema):
        item = next(queue)
        if isinstance(item, Exception):
            raise item
        return item

    settings = make_settings(
        gemini_models="m1", llm_backoff_seconds="1", gemini_min_interval_seconds=5
    )
    client = LLMClient(settings, generate=generate, sleep=sleep, clock=lambda: now[0])
    client.ask("p", Out, "t")
    assert sleeps == [1.0, 4.0]


def test_no_backoff_sleep_once_the_budget_is_spent(make_settings):
    client, seen, sleeps, records = _client(make_settings, [_err(503)], llm_budget_per_run=1)
    with pytest.raises(LLMUnavailable, match="budget"):
        client.ask("p", Out, "score")
    assert len(seen) == 1 and sleeps == []
    assert _statuses(records) == ["retry"]


def test_budget_spent_during_the_invalid_output_retry(make_settings):
    client, seen, _, records = _client(make_settings, [None], llm_budget_per_run=1)
    with pytest.raises(LLMUnavailable, match="budget"):
        client.ask("p", Out, "score")
    assert len(seen) == 1 and _statuses(records) == ["invalid"]


def test_gemini_client_has_a_request_timeout(make_settings, monkeypatch):
    captured = {}
    monkeypatch.setattr("jobagent.llm.genai.Client", lambda **kwargs: captured.update(kwargs))
    LLMClient(make_settings())
    assert captured["http_options"].timeout == 60_000


def test_404_on_every_model_is_a_configuration_error(make_settings):
    client, seen, _, _ = _client(make_settings, [_err(404), _err(404)])
    with pytest.raises(LLMModelNotFound, match="m1, m2.*JOBAGENT_GEMINI_MODELS"):
        client.ask("p", Out, "score")
    assert not issubclass(LLMModelNotFound, LLMUnavailable)
    # later calls skip the missing models: same error, no budget spent
    with pytest.raises(LLMModelNotFound):
        client.ask("p", Out, "score")
    assert seen == ["m1", "m2"] and client.calls == 2


def test_invalid_output_from_every_model_is_a_per_prompt_error(make_settings):
    client, seen, _, _ = _client(make_settings, [None] * 4 + [Out(answer="ok")])
    with pytest.raises(LLMInvalidOutput, match="m1, m2"):
        client.ask("p", Out, "score")
    assert not issubclass(LLMInvalidOutput, LLMUnavailable)
    # invalid output does not put a model out of use
    assert client.ask("p2", Out, "score").answer == "ok"
    assert seen == ["m1", "m1", "m2", "m2", "m1"]


@pytest.mark.parametrize(
    "outcomes",
    [
        [_err(404), _err(503), _err(503), _err(503)],
        [None, None, _err(503), _err(503), _err(503)],
    ],
    ids=["404+unavailable", "invalid+unavailable"],
)
def test_mixed_failures_stay_llm_unavailable(make_settings, outcomes):
    client, seen, _, _ = _client(make_settings, outcomes)
    with pytest.raises(LLMUnavailable):
        client.ask("p", Out, "score")
    assert len(seen) == len(outcomes)


def test_a_404_model_is_skipped_on_later_calls(make_settings):
    client, seen, _, _ = _client(make_settings, [_err(404), Out(answer="a"), Out(answer="b")])
    client.ask("p", Out, "score")
    client.ask("p", Out, "score")
    assert seen == ["m1", "m2", "m2"]


def test_an_exhausted_model_is_skipped_for_the_rest_of_the_run(make_settings):
    client, seen, sleeps, _ = _client(
        make_settings, [_err(503)] * 3 + [Out(answer="a"), Out(answer="b")]
    )
    client.ask("p", Out, "score")
    assert client.ask("p", Out, "score").answer == "b"
    assert seen == ["m1", "m1", "m1", "m2", "m2"] and sleeps == [1.0, 2.0]


def test_when_every_model_is_cooling_no_budget_is_spent(make_settings):
    client, seen, _, _ = _client(make_settings, [_err(503)] * 6)
    with pytest.raises(LLMUnavailable):
        client.ask("p", Out, "score")
    with pytest.raises(LLMUnavailable):
        client.ask("p", Out, "score")
    assert len(seen) == 6 and client.calls == 6


def test_404_plus_invalid_output_is_a_per_prompt_error(make_settings):
    client, seen, _, _ = _client(make_settings, [_err(404), None, None])
    with pytest.raises(LLMInvalidOutput):
        client.ask("p", Out, "score")
    assert seen == ["m1", "m2", "m2"]


def test_a_skipped_404_model_still_leaves_invalid_output_per_prompt(make_settings):
    client, seen, _, _ = _client(
        make_settings, [None] * 4 + [_err(404)] + [None] * 4, models="m1,m2,m3"
    )
    for _ in range(2):
        with pytest.raises(LLMInvalidOutput):
            client.ask("p", Out, "score")
    assert seen == ["m1", "m1", "m2", "m2", "m3", "m1", "m1", "m2", "m2"]


def test_a_model_that_succeeds_after_a_429_is_not_cooling(make_settings):
    client, seen, _, _ = _client(make_settings, [_err(429), Out(answer="a"), Out(answer="b")])
    client.ask("p", Out, "score")
    assert client.ask("p", Out, "score").answer == "b"
    assert seen == ["m1", "m1", "m1"]
