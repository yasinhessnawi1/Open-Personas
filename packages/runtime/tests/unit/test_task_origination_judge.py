"""Unit tests for the model-backed standing-intent judge's parsing (Spec A4, T5).

Deterministic — a stub backend returns canned JSON; these pin the judge's *conservative*
parsing (any doubt → AMBIGUOUS), not a real model's discrimination (that is the external
battery run in test_task_origination_no_accidental.py).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from persona.backends.types import ChatResponse, TokenUsage
from persona.tasks import Deliverable, DeliverableFormat
from persona.tools.categories import ActionCategory
from persona_runtime.task_origination import (
    ContractDraft,
    ModelStandingIntentJudge,
    StandingVerdict,
    build_contract,
)


class _StubBackend:
    """A chat backend that returns one canned response and counts calls."""

    def __init__(self, content: str) -> None:
        self._content = content
        self.calls = 0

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

    async def chat(self, messages: object, **kwargs: Any) -> ChatResponse:  # noqa: ANN401, ARG002
        self.calls += 1
        return ChatResponse(
            content=self._content,
            model=self.model_name,
            provider=self.provider_name,
            usage=TokenUsage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            latency_ms=1.0,
        )


async def _judge(content: str, message: str = "every morning, track fares") -> object:
    judge = ModelStandingIntentJudge(backend=_StubBackend(content))
    return await judge.judge(message, language="en")


@pytest.mark.asyncio
async def test_standing_json_yields_standing_with_draft() -> None:
    result = await _judge('{"verdict": "standing", "goal": "track the fares each morning"}')
    assert result.verdict is StandingVerdict.STANDING
    assert result.draft is not None
    assert result.draft.goal == "track the fares each morning"


@pytest.mark.asyncio
async def test_now_work_json() -> None:
    result = await _judge('{"verdict": "now_work"}')
    assert result.verdict is StandingVerdict.NOW_WORK
    assert result.draft is None


@pytest.mark.asyncio
async def test_ambiguous_json() -> None:
    result = await _judge('{"verdict": "ambiguous"}')
    assert result.verdict is StandingVerdict.AMBIGUOUS


@pytest.mark.asyncio
async def test_unparseable_output_is_conservative_ambiguous() -> None:
    result = await _judge("I think you might want a daily task?")
    assert result.verdict is StandingVerdict.AMBIGUOUS


@pytest.mark.asyncio
async def test_unknown_verdict_is_conservative_ambiguous() -> None:
    result = await _judge('{"verdict": "maybe_standing", "goal": "x"}')
    assert result.verdict is StandingVerdict.AMBIGUOUS


@pytest.mark.asyncio
async def test_standing_without_goal_degrades_to_ambiguous() -> None:
    # STANDING without an actionable goal must not be guessed into a task.
    result = await _judge('{"verdict": "standing", "goal": ""}')
    assert result.verdict is StandingVerdict.AMBIGUOUS


@pytest.mark.asyncio
async def test_json_in_markdown_fence_is_parsed() -> None:
    result = await _judge('```json\n{"verdict": "standing", "goal": "watch the portal"}\n```')
    assert result.verdict is StandingVerdict.STANDING
    assert result.draft is not None


@pytest.mark.asyncio
async def test_spend_cap_becomes_a_spend_grant() -> None:
    result = await _judge(
        '{"verdict": "standing", "goal": "book the trip", "spend_cap_usd": 1500, '
        '"spend_note": "I may book under $1500"}'
    )
    assert result.draft is not None
    spend = [g for g in result.draft.grants if g.category is ActionCategory.SPEND]
    assert len(spend) == 1
    assert spend[0].cap_micros == 15_000_000  # $1500 → micros (MICROS_PER_DOLLAR)
    assert spend[0].human == "I may book under $1500"


@pytest.mark.asyncio
async def test_zero_or_negative_spend_cap_is_ignored() -> None:
    result = await _judge('{"verdict": "standing", "goal": "g", "spend_cap_usd": 0}')
    assert result.draft is not None
    assert result.draft.grants == ()


# --- cadence extraction (Spec A4 schedule-attach) ----------------------------------------


@pytest.mark.asyncio
async def test_recurrence_rrule_becomes_a_recurring_schedule() -> None:
    result = await _judge(
        '{"verdict": "standing", "goal": "track fares", '
        '"recurrence_rrule": "FREQ=DAILY;BYHOUR=8;BYMINUTE=0"}'
    )
    assert result.draft is not None
    assert result.draft.schedule is not None
    assert result.draft.schedule.recurrence is not None  # a real recurring cadence
    assert result.draft.schedule.recurrence.byhour == (8,)
    assert result.draft.schedule.one_time_at is None


@pytest.mark.asyncio
async def test_one_time_at_becomes_a_one_time_schedule() -> None:
    result = await _judge(
        '{"verdict": "standing", "goal": "brief me", "one_time_at": "2099-01-02T09:00:00"}'
    )
    assert result.draft is not None
    assert result.draft.schedule is not None
    assert result.draft.schedule.one_time_at is not None  # a single future instant
    assert result.draft.schedule.recurrence is None


@pytest.mark.asyncio
async def test_no_cadence_falls_back_to_run_once_now_never_inert() -> None:
    # Option B: a standing task with no representable cadence still gets a one-time schedule so it
    # ACTUALLY runs (never an inert row) — the user can make it recurring by reply.
    result = await _judge('{"verdict": "standing", "goal": "watch the portal"}')
    assert result.draft is not None
    assert result.draft.schedule is not None
    assert result.draft.schedule.one_time_at is not None  # run-once, not None → not inert
    assert result.draft.schedule.recurrence is None


@pytest.mark.asyncio
async def test_unrepresentable_rrule_declines_to_run_once_not_coerced() -> None:
    # Parse-honesty: a bad RRULE is NOT coerced into an approximate cadence — it degrades to the
    # safe run-once fallback (a one-time schedule), never a wrong recurring rule.
    result = await _judge('{"verdict": "standing", "goal": "g", "recurrence_rrule": "NOT-A-RRULE"}')
    assert result.draft is not None
    assert result.draft.schedule is not None
    assert result.draft.schedule.recurrence is None  # never a coerced/approximate rule
    assert result.draft.schedule.one_time_at is not None


# --- R4 (BUG A): sub-daily cadences parse; unrepresentable ones decline HONESTLY ---------


@pytest.mark.asyncio
async def test_every_15_minutes_becomes_a_recurring_schedule_with_the_volume_line() -> None:
    """The transcript ask now parses: MINUTELY;15 → the pinned-DAILY grid, volume stated."""
    result = await _judge(
        '{"verdict": "standing", "goal": "check email inbox", '
        '"recurrence_rrule": "FREQ=MINUTELY;INTERVAL=15"}'
    )
    assert result.draft is not None
    assert result.draft.schedule is not None
    assert result.draft.schedule.recurrence is not None
    assert result.draft.schedule.cadence_note == ""
    assert "every 15 minutes, around the clock, 96 times a day" in (
        result.draft.schedule.human_terms
    )


@pytest.mark.asyncio
async def test_unrepresentable_cadence_fallback_carries_the_honest_note() -> None:
    """NEVER a silent once-fallback (the R4 transcript): the run-once fallback names what
    could not be set and the nearest cadences that CAN be held."""
    result = await _judge(
        '{"verdict": "standing", "goal": "g", "recurrence_rrule": "FREQ=MINUTELY;INTERVAL=45"}'
    )
    assert result.draft is not None
    assert result.draft.schedule is not None
    assert result.draft.schedule.recurrence is None  # still the safe run-once
    assert result.draft.schedule.one_time_at is not None
    note = result.draft.schedule.cadence_note
    assert "couldn't set that exact cadence" in note
    assert "every 5, 10, 15, 20, 30 or 60 minutes" in note


# --- the moment is counted from the user's own clock (R9-425) ------------------------------


class _RecordingBackend(_StubBackend):
    """Keeps the text the model was given."""

    async def chat(self, messages: Any, **kwargs: Any) -> ChatResponse:  # noqa: ANN401
        self.asked = str(messages[-1].content)
        return await super().chat(messages, **kwargs)


@pytest.mark.asyncio
async def test_the_judge_is_told_the_users_local_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """It has to write "tomorrow at 9" as a date, and nothing told it which day it is."""
    evening = datetime(2026, 12, 26, 2, 30, tzinfo=UTC)  # still Friday the 25th in New York
    monkeypatch.setattr(ModelStandingIntentJudge, "_now", staticmethod(lambda: evening))
    backend = _RecordingBackend('{"verdict": "now_work"}')
    judge = ModelStandingIntentJudge(backend=backend, timezone_provider=lambda: "America/New_York")

    await judge.judge("remind me tomorrow at 9 to call the bank", language="en")

    assert "Current local time: Friday 2026-12-25T21:30-05:00 (America/New_York)" in backend.asked


@pytest.mark.asyncio
async def test_a_stated_moment_that_has_passed_says_so() -> None:
    result = await _judge(
        '{"verdict": "standing", "goal": "call the bank", "one_time_at": "2020-01-02T09:00:00"}'
    )
    assert result.draft is not None
    assert result.draft.schedule is not None
    assert "has already passed" in result.draft.schedule.cadence_note


class TestDanglingReferenceGuard:
    """R9-095: a contract must never point at detail it does not carry.

    Production: `goal="search GitHub repos related to AI personas and the
    specified repo description"`, `scope="search only repos matching the
    description"` -- with no description stored anywhere. A leg sees ONLY goal
    and scope, never the conversation, so that task was unexecutable by
    construction. It spent 0 micros (never tried) and parked waiting on the
    user. Unlike a missing goal, it fails QUIETLY: it looks complete, gets
    confirmed, and only dies when the leg runs.
    """

    @pytest.mark.asyncio
    async def test_the_production_contract_is_refused(self) -> None:
        result = await _judge(
            '{"verdict": "standing", '
            '"goal": "search GitHub repos related to AI personas and the specified '
            'repo description", '
            '"scope": "search only repos matching the description"}'
        )
        assert result.verdict is StandingVerdict.AMBIGUOUS, (
            "a contract referring to a description it does not contain must ask, "
            "not persist an unexecutable task"
        )
        assert result.draft is None

    @pytest.mark.asyncio
    async def test_a_dangling_reference_in_scope_alone_is_refused(self) -> None:
        """Scope carries the constraints, so it can strand the task by itself."""
        result = await _judge(
            '{"verdict": "standing", "goal": "brief me on Hacker News", '
            '"scope": "only the topics listed above"}'
        )
        assert result.verdict is StandingVerdict.AMBIGUOUS

    @pytest.mark.asyncio
    async def test_a_self_contained_contract_still_passes(self) -> None:
        """The guard must not tax ordinary phrasing.

        This is the failure mode that would make the guard worse than the bug:
        rejecting workable contracts turns every task into an interrogation.
        """
        result = await _judge(
            '{"verdict": "standing", '
            '"goal": "search GitHub for repos about AI personas with typed memory", '
            '"scope": "only repos updated in the last year, with over 100 stars"}'
        )
        assert result.verdict is StandingVerdict.STANDING
        assert result.draft is not None

    @pytest.mark.asyncio
    async def test_the_word_description_alone_is_not_a_dangling_reference(self) -> None:
        """The bare noun is fine; only REFERRING uses are refused."""
        result = await _judge(
            '{"verdict": "standing", '
            '"goal": "write a description of each new repo I star", '
            '"scope": "one paragraph per repo"}'
        )
        assert result.verdict is StandingVerdict.STANDING


# --- the deliverable (Spec W1, T11) -----------------------------------------


@pytest.mark.asyncio
async def test_the_judge_carries_the_shape_the_user_asked_for() -> None:
    judgment = await _judge(
        '{"verdict": "standing", "goal": "compare the three cheapest fibre plans", '
        '"scope": "Norwegian providers", "deliverable_format": "table"}'
    )

    assert judgment.draft is not None  # type: ignore[attr-defined]
    assert judgment.draft.deliverable.format is DeliverableFormat.TABLE  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_file_deliverable_keeps_its_filename() -> None:
    judgment = await _judge(
        '{"verdict": "standing", "goal": "keep a rolling brief on fibre pricing", '
        '"deliverable_format": "file", "deliverable_filename": "fibre-brief.md"}'
    )

    deliverable = judgment.draft.deliverable  # type: ignore[attr-defined]
    assert deliverable.format is DeliverableFormat.FILE
    assert deliverable.filename == "fibre-brief.md"


@pytest.mark.asyncio
async def test_a_filename_on_a_non_file_shape_is_dropped() -> None:
    """Otherwise the contract would claim a file exists that nothing ever writes."""
    judgment = await _judge(
        '{"verdict": "standing", "goal": "brief me on fibre pricing", '
        '"deliverable_format": "prose", "deliverable_filename": "stray.md"}'
    )

    deliverable = judgment.draft.deliverable  # type: ignore[attr-defined]
    assert deliverable.format is DeliverableFormat.PROSE
    assert deliverable.filename == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ['"deliverable_format": "md"', ""])
async def test_an_unknown_or_missing_shape_falls_back_to_findings_markdown(raw: str) -> None:
    """A preference nobody stated, or one a model spelled its own way, is not worth losing a
    whole task over. The default is the right answer for research either way."""
    payload = (
        '{"verdict": "standing", "goal": "track the rules"' + (f", {raw}" if raw else "") + "}"
    )
    judgment = await _judge(payload)

    assert judgment.draft.deliverable == Deliverable()  # type: ignore[attr-defined]


def test_the_draft_shape_reaches_the_frozen_contract() -> None:
    """The draft is the conversational artifact; the contract is what every leg re-reads."""
    draft = ContractDraft(
        goal="compare fibre plans", deliverable=Deliverable(format=DeliverableFormat.TABLE)
    )

    assert build_contract(draft).deliverable.format is DeliverableFormat.TABLE


# --- acceptance criteria (completion sweep, part 2, finding C) --------------


@pytest.mark.asyncio
async def test_the_judge_authors_the_contracts_acceptance_criteria() -> None:
    """The reader, the renderer, the report and the REST schema for criteria were all built
    and nothing in production ever wrote one, so every contract block a leg re-read had zero
    criteria lines and "done" was whatever the model decided on the day. The judge is the
    producer: what it extracts here is what the frozen contract carries to every leg."""
    judgment = await _judge(
        '{"verdict": "standing", "goal": "find the cheapest Oslo to Bergen fare", '
        '"acceptance_criteria": ["a fare under 500 USD is reported", '
        '"the report names the airline and the date"]}'
    )

    draft = judgment.draft  # type: ignore[attr-defined]
    assert draft.acceptance_criteria == (
        "a fare under 500 USD is reported",
        "the report names the airline and the date",
    )
    contract = build_contract(draft)
    assert [c.statement for c in contract.acceptance_criteria] == [
        "a fare under 500 USD is reported",
        "the report names the airline and the date",
    ]
    assert [c.id for c in contract.acceptance_criteria] == ["ac1", "ac2"]


@pytest.mark.asyncio
async def test_criteria_are_bounded_cleaned_and_deduplicated() -> None:
    """Short and checkable is the whole value: a wall of criteria is as unanchoring as none,
    a blank one anchors nothing, and a repeat is one criterion the assessor would settle
    twice. Anything past the cap is dropped rather than the contract refused."""
    judgment = await _judge(
        '{"verdict": "standing", "goal": "g", "acceptance_criteria": '
        '["  one ", "", "one", 7, "two", "three", "four", "five", "six", "seven"]}'
    )

    assert judgment.draft.acceptance_criteria == (  # type: ignore[attr-defined]
        "one",
        "7",
        "two",
        "three",
        "four",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    ['"acceptance_criteria": "a single string"', '"acceptance_criteria": null', ""],
)
async def test_missing_or_malformed_criteria_leave_the_contract_without_any(raw: str) -> None:
    """A model that answers in the wrong shape has told us nothing about done-ness; the task
    still gets created, with the goal and scope as its only anchor, which is what it had."""
    extra = f", {raw}" if raw else ""
    judgment = await _judge('{"verdict": "standing", "goal": "track the rules"' + extra + "}")

    assert judgment.draft.acceptance_criteria == ()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_criterion_that_points_at_detail_it_does_not_carry_is_dropped() -> None:
    """R9-095 for criteria: a leg sees the statement and never the conversation, so "matches
    the description above" can never be checked. Dropping the one bad line keeps the others
    rather than degrading a clear standing intent to a clarifying question."""
    judgment = await _judge(
        '{"verdict": "standing", "goal": "g", "acceptance_criteria": '
        '["matches the description above", "each repo has a one line summary"]}'
    )

    assert judgment.draft.acceptance_criteria == (  # type: ignore[attr-defined]
        "each repo has a one line summary",
    )


# --- deadline + leg cap (completion sweep, part 2, finding O) ---------------


@pytest.mark.asyncio
async def test_a_deadline_is_resolved_in_the_users_timezone_and_reaches_the_contract() -> None:
    """ "Until Friday at five" is a wall-clock in the user's zone, the way a one-time schedule
    is; the contract stores the instant, and the REST API that always advertised the field
    finally has something to show."""
    judge = ModelStandingIntentJudge(
        backend=_StubBackend(
            '{"verdict": "standing", "goal": "find a flat", "deadline": "2099-09-19T17:00:00"}'
        ),
        timezone_provider=lambda: "Europe/Oslo",
    )

    judgment = await judge.judge("find me a flat, work on it until Friday at five", language="en")

    draft = judgment.draft
    assert draft is not None
    assert draft.deadline is not None
    assert draft.deadline.utcoffset() is not None  # tz-aware
    assert draft.deadline.astimezone(ZoneInfo("Europe/Oslo")).hour == 17
    assert build_contract(draft).bounds.deadline == draft.deadline


@pytest.mark.asyncio
async def test_a_leg_cap_reaches_the_contract() -> None:
    judgment = await _judge('{"verdict": "standing", "goal": "g", "max_legs": 10}')

    draft = judgment.draft  # type: ignore[attr-defined]
    assert draft.max_legs == 10
    assert build_contract(draft).bounds.max_legs == 10


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        '"deadline": "2020-01-01T09:00:00"',  # already passed: a bound the task would start over
        '"deadline": "next Friday"',
        '"deadline": 5',
        '"max_legs": 0',
        '"max_legs": -3',
        '"max_legs": true',
        '"max_legs": "ten"',
    ],
)
async def test_a_bound_that_cannot_be_honoured_is_left_unset(raw: str) -> None:
    judgment = await _judge('{"verdict": "standing", "goal": "g", ' + raw + "}")

    draft = judgment.draft  # type: ignore[attr-defined]
    assert draft.deadline is None
    assert draft.max_legs is None
