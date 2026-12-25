"""Held work outlives an outage of the model provider (R9-094).

One held job stands for up to a month of a chat or of a persona's summaries. The few retries of
its type, seconds apart, are made for the work of a single turn: a short outage would end the
job, and nobody would read what it stood for. So it goes back into the queue for an hour, as
often as it has to, and keeps its retries for what a retry can settle.

There is no last time. An error that stays (a revoked key, a model that is gone) is one warning
per hour and per job in the log, and the reason stands in the job's row.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

from persona.backends.errors import AllModelsFailedError, ProviderError
from persona.errors import JobPostponedError
from persona.logging import get_logger

if TYPE_CHECKING:
    from persona.jobs import JobContext

__all__ = ["PROVIDER_ERRORS", "after_the_outage"]

_log = get_logger("api.jobs.held")

#: What a model call raises when no provider gave an answer.
PROVIDER_ERRORS: Final = (ProviderError, AllModelsFailedError)

_PROVIDER_RECHECK: Final = timedelta(hours=1)


def after_the_outage(job_type: str, context: JobContext, *, error: str) -> JobPostponedError:
    """What a held job raises when the provider failed; ``error`` names the failure, no text."""
    _log.warning(
        "held work waits another hour for the model provider",
        job_id=context.job_id,
        type=job_type,
        error=error,
    )
    return JobPostponedError(
        "the model provider did not answer", until=datetime.now(UTC) + _PROVIDER_RECHECK
    )
