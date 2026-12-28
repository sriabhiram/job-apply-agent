"""Persist LLM call records to the `llm_calls` table, one short transaction per record."""

from collections.abc import Callable

from sqlalchemy import Engine

from jobagent.db.session import session_scope
from jobagent.db.tables import LlmCallRow
from jobagent.llm import CallRecord


def db_recorder(engine: Engine, step_prefix: str = "") -> Callable[[CallRecord], None]:
    def record(call: CallRecord) -> None:
        with session_scope(engine) as session:
            session.add(
                LlmCallRow(
                    step=f"{step_prefix}{call.step}",
                    model=call.model,
                    status=call.status,
                    duration_ms=call.duration_ms,
                )
            )

    return record
