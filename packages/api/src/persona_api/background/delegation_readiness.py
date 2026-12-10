"""Say at boot when this process cannot run voice's delegated tasks (R9-344).

Voice turns a confirmed spoken ask into a durable ``delegated_turn`` job and enqueues it from
its own process. It cannot ask this process whether anything will run the job: persona_voice
does not import persona_api, and the worker's job types are not published anywhere voice
reads (R9-347 tracks that). So the producer-side gate the avatar routes have
(``avatar_queue_available``) does not exist for voice, and the api, which knows whether it
started a worker that carries the ``delegated_turn`` handler, is the side that has to say so.

The realistic case is no worker at all: the in-process worker is off, the boot is keyless,
there is no tier registry, or the engine is not Postgres. The jobs are not dead-lettered then;
they stay queued and are never run, while the voice hand-back poller waits for a result that
does not come. The alert is raised only when a voice service is configured explicitly
(``PERSONA_VOICE_SERVICE_URL``). The community default URL is not enough: keyless community
boots are common and mostly do not use voice delegation, so an alert there would be noise.
"""

from __future__ import annotations

from persona.jobs import DELEGATED_TURN_JOB_TYPE
from persona.logging import get_logger

from persona_api.jobs.handlers.avatar import JobTypeCarrier

__all__ = ["alert_if_delegated_turns_cannot_run", "delegated_turn_worker_available"]

_log = get_logger("api.delegation_readiness")


def delegated_turn_worker_available(in_process_worker: object | None) -> bool:
    """Whether this process started a worker that carries the ``delegated_turn`` handler."""
    if not isinstance(in_process_worker, JobTypeCarrier):
        return False
    return DELEGATED_TURN_JOB_TYPE in in_process_worker.job_types


def alert_if_delegated_turns_cannot_run(
    *, voice_service_url: str, in_process_worker: object | None
) -> bool:
    """Raise an operator alert when voice is configured and nothing here runs its tasks.

    Args:
        voice_service_url: The EXPLICIT ``PERSONA_VOICE_SERVICE_URL``, ``config.voice_service_url``,
            never the community default from ``effective_voice_service_url()``.
        in_process_worker: The started in-process worker, or ``None`` when none was started.

    Returns:
        ``True`` when the alert was raised.
    """
    if not voice_service_url or delegated_turn_worker_available(in_process_worker):
        return False
    _log.error(
        "OPERATOR ALERT: a voice service is configured but this process runs no worker that "
        "can run delegated_turn jobs; with PERSONA_VOICE_DELEGATION_ENABLED on, every task "
        "confirmed on a voice call stays queued and is never run. Start the in-process worker "
        "(PERSONA_API_IN_PROCESS_WORKER with a usable model key) or keep voice delegation off",
        worker_started=in_process_worker is not None,
    )
    return True
