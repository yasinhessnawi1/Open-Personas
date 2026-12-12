"""R9-262: the review endpoint answers when the user-context read fails.

``GET /v1/autonomy/review`` builds the morning digest; the digest reads the user's time
zone (through :class:`ApiUserContextReader`) only to apply the initiative lapse to held
notices. That read is an optional detail of one section, so a failure must not take the
whole review down. The digest then lists no initiative (the safe side: the lapse exists
so a stale notice is never served, and a guessed zone such as UTC would show a notice
that has already lapsed for a user east of UTC), logs one WARNING with the exception
class and the owner id, and keeps every other section as it is.

No database: the builder's durable reads are replaced by small fakes, so these run
locally; the real-Postgres digest tests live in ``tests/integration/test_digest_builder``.
"""

# ruff: noqa: ARG001, ARG002 (fakes keep the real signatures; `no_database` orders fixtures)
from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from loguru import logger as _loguru_logger
from persona.initiative import (
    CandidateSource,
    CitationKind,
    GroundingCitation,
    InitiativeCandidate,
    InitiativeTrigger,
    PlannedStep,
    Urgency,
)
from persona.tools import ActionCategory
from persona_api.digest import DeferredDigestItem, MorningDigest
from persona_api.digest import builder as builder_mod
from persona_api.initiative import pipeline_wiring
from persona_api.initiative.pipeline_wiring import ApiUserContextReader
from persona_api.initiative.store import NoticeDisposition, NoticeRecord
from persona_api.routes import autonomy as autonomy_mod

_OWNER = "owner-r9-262"
# Noon UTC on 6 July is already 00:00 on 7 July in Auckland (NZST, UTC+12).
_NOW = datetime(2026, 7, 6, 12, 0, tzinfo=UTC)
_SCANNED = datetime(2026, 7, 4, 0, 0, tzinfo=UTC)
#: Its moment is 6 July: lapsed in Auckland at _NOW, not yet lapsed in UTC.
_EAST_LAPSED = "Your car insurance renews on 6 July 2026."
#: Its moment is 9 July: not lapsed anywhere at _NOW.
_LATER = "Your car insurance renews on 9 July 2026."
_DEFERRED_LINE = "Kai tidied the reading list"


def _notice(why_now: str, ref: str) -> NoticeRecord:
    candidate = InitiativeCandidate(
        observation="The user's car insurance renews soon.",
        citations=(GroundingCitation(kind=CitationKind.NODE, ref=ref),),
        trigger=InitiativeTrigger.APPROACHING_COMMITMENT,
        why_now=why_now,
        plan=(PlannedStep(description="compare", categories=frozenset({ActionCategory.DRAFT})),),
        next_step="put together a shortlist of offers for you to review",
        value=0.8,
        acceptance=0.8,
        urgency=Urgency.BATCH,
        source=CandidateSource.SCAN,
        owner_id=_OWNER,
        persona_id="kai",
        prompt_version="a5-scan-v12",
        scanned_at=_SCANNED,
    )
    return NoticeRecord(
        id=f"notice-{ref}",
        owner_id=_OWNER,
        persona_id="kai",
        opportunity_key=f"key-{ref}",
        trigger=candidate.trigger.value,
        source=candidate.source.value,
        disposition=NoticeDisposition.HELD,
        envelope_action="propose",
        candidate=candidate,
        held_until=None,
        delivered_at=None,
        superseded_at=None,
        created_at=_SCANNED,
    )


class _Subject:
    """A wellbeing subject check that gates nothing (every notice is CLEAR)."""

    def tagged_refs(
        self, owner_id: str, citations: object, *, include_unsynthesised: bool
    ) -> set[str]:
        return set()


class _NoTasks:
    def list_recent_terminal(self, *, limit: int) -> list[object]:
        return []


class _Ledger:
    def __init__(self, engine: object) -> None:
        self._engine = engine

    def held_for_owner(self, owner_id: str) -> list[NoticeRecord]:
        return [_notice(_EAST_LAPSED, "u::node::east"), _notice(_LATER, "u::node::later")]


class _Deferred:
    def __init__(self, engine: object) -> None:
        self._engine = engine

    def mark_delivered(self, owner_id: str, ids: object, *, now: datetime) -> int:
        return 0

    def read_undelivered(self, owner_id: str) -> list[DeferredDigestItem]:
        return [
            DeferredDigestItem(
                id="d1",
                persona_id="kai",
                content=_DEFERRED_LINE,
                created_at=_SCANNED,
                deferred_reason="over_cap",
            )
        ]


class _DatabaseDownError(Exception):
    """Stands in for a driver error raised by the users read."""


def _reader_that(behaviour: Callable[[str], object]) -> type:
    class _Reader:
        def __init__(self, engine: object, *, default_timezone: str) -> None:
            self._default_timezone = default_timezone

        def user_context(self, owner_id: str) -> object:
            return behaviour(owner_id)

    return _Reader


def _zone(name: str) -> Callable[[str], object]:
    return lambda _owner: SimpleNamespace(timezone=name, quiet_hours=None)


def _raise(_owner: str) -> object:
    raise _DatabaseDownError("connection reset")


@pytest.fixture
def no_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every durable read of the digest, faked; only the user-context read varies."""
    monkeypatch.setattr(builder_mod, "list_attention", lambda *_a, **_k: [])
    monkeypatch.setattr(builder_mod, "APITaskStateReader", lambda *_a, **_k: _NoTasks())
    monkeypatch.setattr(builder_mod, "TaskStore", lambda *_a, **_k: None)
    monkeypatch.setattr(builder_mod, "CheckpointStore", lambda *_a, **_k: None)
    monkeypatch.setattr(builder_mod, "_ran_because_for_tasks", lambda *_a, **_k: {})
    monkeypatch.setattr(builder_mod, "InitiativeLedger", _Ledger)
    monkeypatch.setattr(
        builder_mod.occurrences_service,
        "list_occurrences",
        lambda *_a, **_k: SimpleNamespace(occurrences=[]),
    )
    monkeypatch.setattr(builder_mod, "_resolve_names", lambda *_a, **_k: {"kai": "Kai"})
    monkeypatch.setattr(autonomy_mod, "DeferredDigestStore", _Deferred)
    monkeypatch.setattr(autonomy_mod, "datetime", SimpleNamespace(now=lambda _tz: _NOW))


@pytest.fixture
def warnings() -> Iterator[list[str]]:
    captured: list[str] = []
    sink_id = _loguru_logger.add(lambda msg: captured.append(str(msg)), level="WARNING")
    try:
        yield captured
    finally:
        _loguru_logger.remove(sink_id)


def _review() -> MorningDigest:
    """Call the review endpoint the way FastAPI does, with a graph store present."""
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(rls_engine=object(), graph_store=object(), config=None)
        )
    )
    return asyncio.run(
        autonomy_mod.get_review(request, user=SimpleNamespace(id=_OWNER))  # type: ignore[arg-type]
    )


def _titles(digest: MorningDigest, kind: str) -> list[str]:
    section = next((s for s in digest.sections if s.kind == kind), None)
    return [] if section is None else [i.title for i in section.items]


@pytest.fixture(autouse=True)
def _subject_is_clear(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(autonomy_mod, "ApiWellbeingSubjectCheck", lambda *_a: _Subject())


def test_the_review_answers_when_the_user_context_read_raises(
    no_database: None, monkeypatch: pytest.MonkeyPatch, warnings: list[str]
) -> None:
    monkeypatch.setattr(builder_mod, "ApiUserContextReader", _reader_that(_raise))

    digest = _review()

    assert _titles(digest, "done") == [_DEFERRED_LINE]  # the rest of the digest is intact
    assert _titles(digest, "initiatives") == []  # unknown zone: no initiative is listed
    relevant = [w for w in warnings if "review" in w]
    assert len(relevant) == 1
    assert "_DatabaseDownError" in relevant[0]
    assert _OWNER in relevant[0]
    assert "insurance" not in relevant[0]  # no user content in the log
    assert "connection reset" not in relevant[0]


def test_a_utc_guess_would_show_a_notice_that_has_lapsed_in_the_users_own_zone(
    no_database: None, monkeypatch: pytest.MonkeyPatch, warnings: list[str]
) -> None:
    """Why a failed read hides initiatives instead of guessing UTC: in Auckland the
    6 July notice has lapsed at noon UTC on 6 July, but in UTC it has not."""
    monkeypatch.setattr(builder_mod, "ApiUserContextReader", _reader_that(_zone("UTC")))
    assert sorted(_titles(_review(), "initiatives")) == sorted([_EAST_LAPSED, _LATER])

    monkeypatch.setattr(
        builder_mod, "ApiUserContextReader", _reader_that(_zone("Pacific/Auckland"))
    )
    assert _titles(_review(), "initiatives") == [_LATER]
    assert warnings == []


def test_a_healthy_read_lists_initiatives_in_the_users_zone_as_before(
    no_database: None, monkeypatch: pytest.MonkeyPatch, warnings: list[str]
) -> None:
    monkeypatch.setattr(
        builder_mod, "ApiUserContextReader", _reader_that(_zone("Pacific/Auckland"))
    )

    digest = _review()

    assert _titles(digest, "done") == [_DEFERRED_LINE]
    assert _titles(digest, "initiatives") == [_LATER]
    assert warnings == []


def test_other_errors_on_the_review_path_are_not_swallowed(
    no_database: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the user-context read is made soft: a failing attention read still fails."""

    def _attention_down(*_a: object, **_k: object) -> list[object]:
        raise _DatabaseDownError("attention read failed")

    monkeypatch.setattr(builder_mod, "list_attention", _attention_down)
    monkeypatch.setattr(builder_mod, "ApiUserContextReader", _reader_that(_zone("UTC")))
    with pytest.raises(_DatabaseDownError):
        _review()


# --- a stored zone that is not a known zone -------------------------------------------------


class _Connection:
    def __init__(self, row: tuple[object, ...] | None) -> None:
        self._row = row

    def __enter__(self) -> _Connection:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def execute(self, _stmt: object) -> SimpleNamespace:
        return SimpleNamespace(first=lambda: self._row)


def _stored_zone(monkeypatch: pytest.MonkeyPatch, zone: str | None) -> None:
    row = (zone, None, None)
    monkeypatch.setattr(pipeline_wiring, "rls_connection", lambda *_a: _Connection(row))


@pytest.fixture(autouse=True)
def _fresh_bad_zone_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bad-zone warning is once per owner per process (R9-360); each test starts afresh."""
    monkeypatch.setattr(
        pipeline_wiring,
        "_BAD_ZONE_WARNED",
        pipeline_wiring._OncePerKey(limit=pipeline_wiring._BAD_ZONE_WARNED_LIMIT),
    )


def test_a_bad_stored_zone_warns_once_per_owner_however_often_it_is_read(
    monkeypatch: pytest.MonkeyPatch, warnings: list[str]
) -> None:
    """R9-360: one background scan reads the user context several times; one bad row
    must not log on every read. Once per owner per process, then again for another."""
    _stored_zone(monkeypatch, "Mars/Olympus_Mons")
    reader = ApiUserContextReader(object(), default_timezone="UTC")  # type: ignore[arg-type]

    for _ in range(5):
        assert reader.user_context(_OWNER).timezone == "UTC"
    assert len([w for w in warnings if "timezone" in w]) == 1

    other = "owner-r9-360-other"
    for _ in range(3):
        assert reader.user_context(other).timezone == "UTC"
    relevant = [w for w in warnings if "timezone" in w]
    assert len(relevant) == 2
    assert other in relevant[1]
    assert all("Mars" not in w for w in relevant)


def test_the_once_per_owner_memory_is_bounded() -> None:
    """The memory keeps at most ``limit`` owners: the oldest is forgotten first (so at
    worst an owner is warned about again), and the process never grows it without end."""
    memory = pipeline_wiring._OncePerKey(limit=2)

    assert memory.first("a") is True
    assert memory.first("a") is False
    assert memory.first("b") is True
    assert memory.first("c") is True  # "a" is forgotten to make room
    assert len(memory) == 2
    assert memory.first("b") is False
    assert memory.first("a") is True


def test_the_once_per_owner_memory_rejects_a_limit_below_one() -> None:
    with pytest.raises(ValueError, match="limit"):
        pipeline_wiring._OncePerKey(limit=0)


def test_a_malformed_stored_zone_reads_as_the_default_with_one_warning(
    monkeypatch: pytest.MonkeyPatch, warnings: list[str]
) -> None:
    """A stored zone that is not a known zone (a hand-edited row, or a zone dropped by a
    tzdata update) already resolves to the configured default (A8-D-9), the zone the
    flush uses too; R9-262 adds the one WARNING so the bad row is seen."""
    _stored_zone(monkeypatch, "Mars/Olympus_Mons")

    context = ApiUserContextReader(object(), default_timezone="UTC").user_context(_OWNER)  # type: ignore[arg-type]

    assert context.timezone == "UTC"
    relevant = [w for w in warnings if "timezone" in w]
    assert len(relevant) == 1
    assert _OWNER in relevant[0]
    assert "Mars" not in relevant[0]  # the stored value is user data; it is not logged


def test_the_review_answers_with_the_default_zone_when_the_stored_zone_is_malformed(
    no_database: None, monkeypatch: pytest.MonkeyPatch, warnings: list[str]
) -> None:
    """The real reader over a row holding a bad zone: the review answers, the lapse is
    applied in the configured default zone (here Auckland), and one WARNING is logged."""
    _stored_zone(monkeypatch, "Not/A_Zone")
    monkeypatch.setattr(builder_mod, "ApiUserContextReader", ApiUserContextReader)
    monkeypatch.setattr(
        builder_mod,
        "PersonaCoreConfig",
        lambda: SimpleNamespace(default_timezone="Pacific/Auckland"),
    )

    digest = _review()

    assert _titles(digest, "initiatives") == [_LATER]
    assert _titles(digest, "done") == [_DEFERRED_LINE]
    assert len([w for w in warnings if "timezone" in w]) == 1


@pytest.mark.parametrize("stored", [None, "", "Pacific/Auckland"])
def test_a_valid_or_unset_stored_zone_logs_nothing(
    monkeypatch: pytest.MonkeyPatch, warnings: list[str], stored: str | None
) -> None:
    _stored_zone(monkeypatch, stored)

    context = ApiUserContextReader(object(), default_timezone="UTC").user_context(_OWNER)  # type: ignore[arg-type]

    assert context.timezone == (stored or "UTC")
    assert warnings == []


def test_a_missing_user_row_reads_as_the_default_without_raising(
    monkeypatch: pytest.MonkeyPatch, warnings: list[str]
) -> None:
    monkeypatch.setattr(pipeline_wiring, "rls_connection", lambda *_a: _Connection(None))

    context = ApiUserContextReader(object(), default_timezone="UTC").user_context(_OWNER)  # type: ignore[arg-type]

    assert context.timezone == "UTC"
    assert warnings == []


def test_with_nothing_held_the_zone_is_never_read(
    no_database: None, monkeypatch: pytest.MonkeyPatch, warnings: list[str]
) -> None:
    """The zone only serves the lapse of held notices: with none held there is no read,
    so a failing read costs nothing and warns about nothing."""
    monkeypatch.setattr(_Ledger, "held_for_owner", lambda _self, _owner: [])
    monkeypatch.setattr(builder_mod, "ApiUserContextReader", _reader_that(_raise))

    digest = _review()

    assert _titles(digest, "done") == [_DEFERRED_LINE]
    assert _titles(digest, "initiatives") == []
    assert [w for w in warnings if "review" in w] == []
