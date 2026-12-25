"""Held work outlives an outage of the model provider (R9-094).

One held job stands for up to a month of a chat or of a persona's summaries. The few retries of
its type, seconds apart, are made for the work of a single turn: a short outage would end the
job, and nobody would read what it stood for. So it goes back into the queue for an hour, as
often as it has to, and keeps its retries for what a retry can settle.

Only an outage is waited for without end (also one an operator has to repair: a revoked key, a
model that is gone). Each hour is one warning per job in the log, and the reason stands in the
job's row. A refusal is not waited for, and a failure nobody can place at most
:data:`UNCLEAR_ROUNDS` times in a row: what it stands in front of has to be read some day.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

from persona.backends.errors import AllModelsFailedError, ProviderError
from persona.backends.multi_model import ProviderFailure
from persona.errors import JobPostponedError
from persona.logging import get_logger

if TYPE_CHECKING:
    from persona.jobs import JobContext

__all__ = ["PROVIDER_ERRORS", "PROVIDER_RECHECK", "UNCLEAR_ROUNDS", "wait_for_the_provider"]

_log = get_logger("api.jobs.held")

#: What a model call raises when it brought no reply.
PROVIDER_ERRORS: Final = (ProviderError, AllModelsFailedError)

#: How many hours in a row a job waits over a failure that may be an outage or a refusal.
UNCLEAR_ROUNDS: Final = 24

#: How long held work waits before it asks the provider again.
PROVIDER_RECHECK: Final = timedelta(hours=1)

#: The job's row is where the count is kept from one hour to the next.
_UNCLEAR: Final = "the model call failed for an unclear reason, round"


def wait_for_the_provider(
    job_type: str, context: JobContext, failure: ProviderFailure, *, error: str
) -> JobPostponedError | None:
    """What a held job raises to try again in an hour; ``None`` when waiting does not help.

    ``error`` names the failure for the log, no text of it.
    """
    if failure is ProviderFailure.REFUSED:
        return None
    reason = "the model provider did not answer"
    if failure is ProviderFailure.UNKNOWN:
        waited = re.search(rf"{_UNCLEAR} (\d+)", context.last_error or "")
        rounds = int(waited[1]) + 1 if waited else 1
        if rounds > UNCLEAR_ROUNDS:
            _log.warning(
                "held work no longer waits: the model call keeps failing for an unclear reason",
                job_id=context.job_id,
                type=job_type,
                error=error,
                rounds=UNCLEAR_ROUNDS,
            )
            return None
        reason = f"{_UNCLEAR} {rounds}"
    _log.warning(
        "held work waits another hour for the model provider",
        job_id=context.job_id,
        type=job_type,
        error=error,
        reason=reason,
    )
    return JobPostponedError(reason, until=datetime.now(UTC) + PROVIDER_RECHECK)
