"""A8 T6 — the conversational reschedule verb: honest resolution + full re-echo (bars 1, 2, 5).

Deterministic: a stub backend returns canned JSON for the interpreter (a clean match resolves; an
ambiguous one lists candidates; a hallucinated/absent id or empty list never reschedule). The
re-echo assembly re-states the FULL new clause in the user's tz + a next-run preview, with a
quiet-hours warn-plus-offer when the new time lands in the window.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from persona.backends.types import ChatResponse, TokenUsage
from persona.schedules import QuietHours, RecurrenceRule
from persona.tasks import IntrospectionStatus, TaskSummary
from persona_runtime.errors import ScheduleTimePassedError
from persona_runtime.task_origination import (
    ModelRescheduleInterpreter,
    RescheduleIntent,
    RescheduleResolutionKind,
    render_proposal_echo,
)
from persona_runtime.task_origination.reschedule_flow import (
    assemble_reschedule_echo,
    change_has_passed,
)

_ACTIVE = (
    TaskSummary(task_id="task-brief", goal="morning brief", status=IntrospectionStatus.SCHEDULED),
    TaskSummary(task_id="task-fare", goal="track fares", status=IntrospectionStatus.PROGRESSING),
)
_NOW = datetime(2026, 7, 6, 12, 0, tzinfo=UTC)


class _StubBackend:
    def __init__(self, content: str) -> None:
        self._content = content
        self.calls = 0
        self.prompt = ""

    @property
    def provider_name(self) -> str:
        return "anthropic"

    @property
    def model_name(self) -> str:
        return "claude-haiku-4-5-20251001"

    @property
    def supports_native_tools(self) -> bool:
        return False

    @property
    def supports_vision(self) -> bool:
        return False

    async def chat(self, messages: Any, **kwargs: Any) -> ChatResponse:  # noqa: ANN401, ARG002
        self.calls += 1
        self.prompt = "\n".join(str(m.content) for m in messages)
        return ChatResponse(
            content=self._content,
            model=self.model_name,
            provider=self.provider_name,
            usage=TokenUsage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            latency_ms=1.0,
        )


async def _interpret(content: str, message: str = "move the morning brief to 9") -> object:
    return await ModelRescheduleInterpreter(backend=_StubBackend(content)).interpret(
        message, _ACTIVE
    )


# --- bar 1: honest target resolution -------------------------------------------------------


@pytest.mark.asyncio
async def test_clean_match_resolves_target_and_cadence() -> None:
    res = await _interpret(
        '{"match":"one","task_id":"task-brief","recurrence_rrule":"FREQ=DAILY;BYHOUR=9;BYMINUTE=0"}'
    )
    assert res.kind is RescheduleResolutionKind.RESOLVED  # type: ignore[attr-defined]
    assert res.intent.task_id == "task-brief"  # type: ignore[union-attr]
    assert res.intent.recurrence_rrule == "FREQ=DAILY;BYHOUR=9;BYMINUTE=0"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_ambiguous_lists_candidates_and_asks() -> None:
    res = await _interpret('{"match":"ambiguous","candidate_ids":["task-brief","task-fare"]}')
    assert res.kind is RescheduleResolutionKind.AMBIGUOUS  # type: ignore[attr-defined]
    assert set(res.candidate_goals) == {"morning brief", "track fares"}  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_hallucinated_id_never_reschedules() -> None:
    res = await _interpret('{"match":"one","task_id":"task-ghost","recurrence_rrule":"FREQ=DAILY"}')
    assert res.kind is RescheduleResolutionKind.NOT_FOUND  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_not_a_reschedule_is_not_found() -> None:
    assert (await _interpret('{"match":"none"}')).kind is RescheduleResolutionKind.NOT_FOUND  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_empty_active_list_short_circuits_without_a_model_call() -> None:
    backend = _StubBackend('{"match":"one","task_id":"x"}')
    res = await ModelRescheduleInterpreter(backend=backend).interpret("move it", ())
    assert res.kind is RescheduleResolutionKind.NOT_FOUND
    assert backend.calls == 0  # no active tasks → never asks the model


@pytest.mark.asyncio
async def test_skip_next_intent() -> None:
    res = await _interpret('{"match":"one","task_id":"task-brief","skip_next":true}')
    assert res.intent.skip_next is True  # type: ignore[union-attr]


# --- a single moment: local time, and never one that has passed -----------------------------

_OSLO_TOMORROW_AT_NINE = datetime(2026, 7, 7, 7, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_the_model_is_told_the_local_time_where_each_task_runs() -> None:
    # Without it "tomorrow at 9" had no day to count from, and no zone.
    class _At(ModelRescheduleInterpreter):
        @staticmethod
        def _now() -> datetime:
            return datetime(2026, 7, 6, 22, 30, tzinfo=UTC)

    backend = _StubBackend('{"match":"none"}')
    zones = {"task-brief": "Europe/Oslo", "task-fare": "America/New_York"}
    await _At(backend=backend, timezone_provider=zones.__getitem__).interpret("move it", _ACTIVE)

    assert "morning brief (local time there: Tuesday 2026-07-07T00:30 Europe/Oslo)" in (
        backend.prompt
    )
    assert "track fares (local time there: Monday 2026-07-06T18:30 America/New_York)" in (
        backend.prompt
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", [None, lambda _task_id: "Mars/Phobos"])
async def test_without_a_known_zone_the_model_is_told_utc(provider: Any) -> None:  # noqa: ANN401
    backend = _StubBackend('{"match":"none"}')
    await ModelRescheduleInterpreter(backend=backend, timezone_provider=provider).interpret(
        "move it", _ACTIVE
    )
    assert " UTC)" in backend.prompt


@pytest.mark.asyncio
async def test_a_moment_said_without_a_zone_is_the_persons_own_time() -> None:
    # "Move it to tomorrow at 9" was always declined: the moment had no zone and none was given.
    res = await _interpret(
        '{"match":"one","task_id":"task-brief","one_time_at":"2026-07-07T09:00:00"}',
        "move the morning brief to tomorrow at 9",
    )
    echo = assemble_reschedule_echo(
        res.intent,  # type: ignore[attr-defined]
        task_goal="morning brief",
        timezone="Europe/Oslo",
        quiet_hours=None,
        now=_NOW,
    )
    assert "once, on Tuesday 07 July at 09:00 your time" in echo.echo_text
    assert "next run Tue 7 Jul." in echo.echo_text
    assert datetime.fromisoformat(str(echo.event_data["one_time_at"])) == _OSLO_TOMORROW_AT_NINE


@pytest.mark.parametrize(
    "gone",
    [
        {"one_time_at": datetime(2026, 7, 6, 13, 59)},  # noqa: DTZ001 - local time, on purpose
        {"one_time_at": _NOW},
        {"recurrence_rrule": "FREQ=DAILY;BYHOUR=9;UNTIL=20260701T000000Z"},
    ],
    ids=["a minute ago, local", "this instant", "a routine that has ended"],
)
def test_a_change_with_no_run_left_to_come_is_refused(gone: dict[str, Any]) -> None:
    # It asked "next run no upcoming run. Apply that?", and a yes put the routine to sleep.
    with pytest.raises(ScheduleTimePassedError):
        assemble_reschedule_echo(
            RescheduleIntent(task_id="task-brief", **gone),
            task_goal="morning brief",
            timezone="Europe/Oslo",
            quiet_hours=None,
            now=_NOW,
        )


@pytest.mark.parametrize(
    ("change", "passed"),
    [
        ({"one_time_at": _OSLO_TOMORROW_AT_NINE}, True),
        ({"recurrence_rrule": "FREQ=DAILY;BYHOUR=9;UNTIL=20260707T120000Z"}, True),
        ({"recurrence_rrule": "FREQ=DAILY;BYHOUR=9"}, False),
        ({"skip_next": True}, False),
    ],
    ids=["one moment", "a routine with an end", "a routine", "a skip"],
)
def test_a_yes_two_days_later_finds_only_a_moment_or_an_ended_routine_gone(
    change: dict[str, Any], passed: bool
) -> None:
    event = assemble_reschedule_echo(
        RescheduleIntent(task_id="task-brief", **change),
        task_goal="morning brief",
        timezone="Europe/Oslo",
        quiet_hours=None,
        now=_NOW,
    ).event_data
    assert change_has_passed(event, now=_NOW) is False
    assert change_has_passed(event, now=_NOW + timedelta(days=2)) is passed


# --- bars 2 + 5: the full re-echo in the user's tz + quiet-hours warn -----------------------


def test_reecho_restates_full_clause_in_user_tz() -> None:
    intent = RescheduleIntent(
        task_id="task-brief", recurrence_rrule="FREQ=WEEKLY;BYDAY=MO;BYHOUR=9;BYMINUTE=0"
    )
    echo = assemble_reschedule_echo(
        intent, task_goal="morning brief", timezone="Europe/Oslo", quiet_hours=None, now=_NOW
    )
    # The WHOLE new clause (not a diff fragment) + the tz + a next-run preview + a confirm invite.
    assert "morning brief" in echo.echo_text
    assert "every Monday at 09:00" in echo.echo_text
    assert "Europe/Oslo" in echo.echo_text
    assert "next run" in echo.echo_text
    assert echo.echo_text.rstrip().endswith("Apply that?")
    assert "FREQ=" not in echo.echo_text  # no raw RRULE, ever


@pytest.mark.parametrize(
    ("said", "words", "hours", "minutes"),
    [
        ("FREQ=HOURLY;INTERVAL=2", "every 2 hours", tuple(range(0, 24, 2)), (0,)),
        ("FREQ=MINUTELY;INTERVAL=30", "every 30 minutes", tuple(range(24)), (0, 30)),
    ],
)
def test_a_cadence_below_a_day_is_asked_back_and_can_be_stored(
    said: str, words: str, hours: tuple[int, ...], minutes: tuple[int, ...]
) -> None:
    # R9-424: the corrected rule was used for the words only. The question, and the event a yes
    # emits, read the original again, and that one has no stored form.
    echo = assemble_reschedule_echo(
        RescheduleIntent(task_id="task-brief", recurrence_rrule=said),
        task_goal="morning brief",
        timezone="Europe/Oslo",
        quiet_hours=None,
        now=_NOW,
    )
    assert f"When: {words}, around the clock" in echo.echo_text
    assert "next run Mon 6 Jul." in echo.echo_text
    # What the api does with the event: read the rule to store it.
    stored = RecurrenceRule.from_rrule_string(str(echo.event_data["recurrence_rrule"]))
    assert (stored.byhour, stored.byminute) == (hours, minutes)


def test_a_one_off_and_a_skip_still_carry_only_their_own_change() -> None:
    at = datetime(2026, 7, 7, 7, 0, tzinfo=UTC)
    moved = assemble_reschedule_echo(
        RescheduleIntent(task_id="task-brief", one_time_at=at),
        task_goal="morning brief",
        timezone="Europe/Oslo",
        quiet_hours=None,
        now=_NOW,
    )
    skipped = assemble_reschedule_echo(
        RescheduleIntent(task_id="task-brief", skip_next=True),
        task_goal="morning brief",
        timezone="Europe/Oslo",
        quiet_hours=None,
        now=_NOW,
    )
    common = {"task_id": "task-brief", "timezone": "Europe/Oslo", "recurrence_rrule": None}
    assert moved.event_data == {**common, "one_time_at": at.isoformat(), "skip_next": False}
    assert skipped.event_data == {**common, "one_time_at": None, "skip_next": True}


def test_reecho_warns_and_offers_edge_when_inside_quiet_hours() -> None:
    # New time 06:00 Oslo, quiet hours 22:00–07:00 → warn + offer the 07:00 edge.
    intent = RescheduleIntent(
        task_id="task-brief", recurrence_rrule="FREQ=DAILY;BYHOUR=6;BYMINUTE=0"
    )
    quiet = QuietHours(start_minute=22 * 60, end_minute=7 * 60)
    echo = assemble_reschedule_echo(
        intent, task_goal="morning brief", timezone="Europe/Oslo", quiet_hours=quiet, now=_NOW
    )
    assert "quiet hours" in echo.echo_text
    assert "07:00" in echo.echo_text  # the offered nearest edge


def test_reecho_no_warn_when_quiet_hours_unset() -> None:
    intent = RescheduleIntent(
        task_id="task-brief", recurrence_rrule="FREQ=DAILY;BYHOUR=6;BYMINUTE=0"
    )
    echo = assemble_reschedule_echo(
        intent, task_goal="morning brief", timezone="Europe/Oslo", quiet_hours=None, now=_NOW
    )
    assert "quiet hours" not in echo.echo_text  # off-until-set → no warn


def test_reecho_names_the_next_run_day_without_a_leading_zero() -> None:
    # R9-225: the day came from a glibc-only strftime flag, which raises on Windows. The exact
    # phrase is pinned so a portable rewrite keeps the text: "Tue 7 Jul", never "Tue 07 Jul".
    intent = RescheduleIntent(
        task_id="task-brief", recurrence_rrule="FREQ=DAILY;BYHOUR=6;BYMINUTE=0"
    )
    echo = assemble_reschedule_echo(
        intent, task_goal="morning brief", timezone="Europe/Oslo", quiet_hours=None, now=_NOW
    )
    assert "next run Tue 7 Jul." in echo.echo_text


def test_reecho_names_the_next_run_day_in_the_users_timezone() -> None:
    # 01:00 Tuesday in Oslo is 23:00 MONDAY in UTC, so this pins the conversion: a phrase
    # formatted from the UTC instant would say "Mon 6 Jul".
    intent = RescheduleIntent(
        task_id="task-brief", recurrence_rrule="FREQ=DAILY;BYHOUR=1;BYMINUTE=0"
    )
    echo = assemble_reschedule_echo(
        intent, task_goal="morning brief", timezone="Europe/Oslo", quiet_hours=None, now=_NOW
    )
    assert "next run Tue 7 Jul." in echo.echo_text


# --- T7 bar 4: the persona-proposed copy invites only the wired capability ------------------


def test_proposal_echo_states_reason_and_proposed_cadence_and_asks() -> None:
    echo = render_proposal_echo(
        task_goal="morning brief",
        reason="The 08:00 run keeps hitting your quiet hours.",
        human_terms="every day at 09:00 your time",
        timezone="Europe/Oslo",
    )
    assert "quiet hours" in echo  # the reason
    assert "morning brief" in echo  # the target
    assert "every day at 09:00" in echo  # the proposed cadence, human terms
    assert "Europe/Oslo" in echo
    assert echo.rstrip().endswith("?")  # a plain yes/no invite (the only wired action)
    assert "FREQ=" not in echo  # no raw RRULE
