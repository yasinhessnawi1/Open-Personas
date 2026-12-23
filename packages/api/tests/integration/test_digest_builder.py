"""The morning-digest builder — ordering, caps, deferred-secondary, render (Spec A6, B5).

Composes the digest from real durable state (approvals + terminal tasks) on real Postgres. The
load-bearing properties: the fixed order (waiting → stuck → done → initiatives), the under-a-minute
caps with an honest overflow, and that deferred chatter is a SECONDARY input (the main sections
never depend on it). The report-builder internals are proven in core; not re-exercised here.
"""

# ruff: noqa: ARG001, ARG002 (``migrated_engine`` orders fixtures; the scripted check ignores owner)
from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from persona.approvals import ActionProposal
from persona.tasks import Contract, Task
from persona.tools import ActionCategory
from persona_api.approvals import ApprovalStore
from persona_api.config import APIConfig
from persona_api.digest import DeferredDigestItem, build_morning_digest, render_digest_message
from persona_api.jobs.queue import JobQueue
from persona_api.services import audit_service
from persona_api.tasks.store import CheckpointStore, TaskStore
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

pytestmark = pytest.mark.integration

_NOW = datetime(2026, 7, 7, 7, 0, tzinfo=UTC)
_CONFIG = APIConfig(
    database_url="postgresql+psycopg://super@localhost/persona_shell",
    app_database_url="postgresql+psycopg://persona_app@localhost/persona_shell",
)


@pytest.fixture
def app_engine(migrated_engine: Engine) -> Iterator[Engine]:
    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL (non-superuser role) not set; skipping digest-builder test")
    engine = create_engine(app_url.replace("+asyncpg", "+psycopg"))
    yield engine
    engine.dispose()


def _seed_persona(su: Engine) -> None:
    with su.begin() as conn:
        conn.execute(text("INSERT INTO users (id, email) VALUES ('u','u@x')"))
        conn.execute(
            text(
                "INSERT INTO personas (id, owner_id, yaml) VALUES "
                "('kai','u','identity:\n  name: Kai\n')"
            )
        )


def _task(tasks: TaskStore, task_id: str, goal: str) -> None:
    tasks.create(
        Task(
            id=task_id,
            owner_id="u",
            persona_id="kai",
            contract=Contract(goal=goal),
            created_at=_NOW,
            updated_at=_NOW,
        )
    )
    tasks.start("u", task_id, now=_NOW)


def _pending(store: ApprovalStore, pid: str, task_id: str, description: str) -> None:
    store.create_proposal(
        ActionProposal(
            proposal_id=pid,
            owner_id="u",
            task_id=task_id,
            persona_id="kai",
            categories=frozenset({ActionCategory.COMMUNICATE_AS_USER}),
            tool_name="send_email",
            arguments={"to": "x@y.com"},
            description=description,
            created_at=_NOW,
        )
    )


def test_build_composes_and_orders_the_sections(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    _seed_persona(migrated_engine)
    tasks = TaskStore(app_engine)
    _task(tasks, "t_done", "summarise the newsletters")
    tasks.complete("u", "t_done", now=_NOW)
    _task(tasks, "t_stuck", "book the dentist")
    tasks.fail("u", "t_stuck", now=_NOW)
    _task(tasks, "t_wait", "reply to the landlord")
    _pending(ApprovalStore(app_engine), "p1", "t_wait", "Reply to the landlord about the deposit")

    digest = build_morning_digest(app_engine, owner_id="u", config=_CONFIG, now=_NOW)

    kinds = [s.kind for s in digest.sections]
    assert kinds == ["waiting", "stuck", "done"]  # fixed order; initiatives empty → omitted
    assert digest.sections[0].items[0].title == "Reply to the landlord about the deposit"
    assert digest.sections[1].items[0].title == "book the dentist"
    assert digest.sections[2].items[0].title == "summarise the newsletters"
    assert digest.persona_names["kai"] == "Kai"  # self-contained for rendering
    # per-item deep-link refs (A6-D-6, W8): waiting → the approval; stuck/done → the task.
    waiting_ref = digest.sections[0].items[0].ref
    assert waiting_ref is not None
    assert (waiting_ref.kind, waiting_ref.id) == ("approval", "p1")
    stuck_ref = digest.sections[1].items[0].ref
    assert stuck_ref is not None
    assert (stuck_ref.kind, stuck_ref.id) == ("task", "t_stuck")
    done_ref = digest.sections[2].items[0].ref
    assert done_ref is not None
    assert (done_ref.kind, done_ref.id) == ("task", "t_done")

    text_render = render_digest_message(digest)
    assert text_render.index("Waiting on you") < text_render.index("Stuck")
    assert text_render.index("Stuck") < text_render.index("Done overnight")


def test_deferred_chatter_is_secondary_in_done(migrated_engine: Engine, app_engine: Engine) -> None:
    _seed_persona(migrated_engine)
    deferred = [
        DeferredDigestItem(
            id="d1",
            persona_id="kai",
            content="filed 3 receipts",
            created_at=_NOW,
            deferred_reason="progress",
        )
    ]
    # No approvals / tasks — the main sections are empty; the chatter appears under "done" alone.
    digest = build_morning_digest(
        app_engine, owner_id="u", config=_CONFIG, now=_NOW, deferred=deferred
    )
    assert [s.kind for s in digest.sections] == ["done"]
    assert digest.sections[0].items[0].title == "filed 3 receipts"


def test_under_a_minute_caps_with_honest_overflow(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    _seed_persona(migrated_engine)
    deferred = [
        DeferredDigestItem(
            id=f"d{i}",
            persona_id="kai",
            content=f"chatter {i}",
            created_at=_NOW,
            deferred_reason="progress",
        )
        for i in range(10)
    ]
    digest = build_morning_digest(
        app_engine, owner_id="u", config=_CONFIG, now=_NOW, deferred=deferred
    )
    done = digest.sections[0]
    assert len(done.items) == 6  # capped for the one-minute read
    assert done.overflow == 4  # honest "+4 more", never a wall of text


def test_empty_digest_reads_as_a_quiet_night(migrated_engine: Engine, app_engine: Engine) -> None:
    _seed_persona(migrated_engine)
    digest = build_morning_digest(app_engine, owner_id="u", config=_CONFIG, now=_NOW)
    assert digest.sections == ()
    assert render_digest_message(digest) == "Nothing to report: a quiet night."


def test_ran_because_renders_from_the_event_fired_audit_provenance(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """A7-D-9 (merge-back wiring): a task that ran from an event trigger shows "ran because: …".

    The A7 door-a writes an ``event_trigger.fired`` audit row (``target=task_id``,
    ``metadata["human"]``); the builder sources ``ran_because`` from the latest such row per task.
    A task with no fired row leaves ``ran_because`` None (no overclaim).
    """
    _seed_persona(migrated_engine)
    tasks = TaskStore(app_engine)
    _task(tasks, "t_evt", "summarise the landlord email")
    tasks.complete("u", "t_evt", now=_NOW)
    _task(tasks, "t_plain", "file the receipts")
    tasks.complete("u", "t_plain", now=_NOW)
    # The real A7 fired-audit row for the event-driven task (the exact shape door-a writes).
    audit_service.record(
        engine=app_engine,
        user_id="u",
        action="event_trigger.fired",
        target="t_evt",
        metadata={
            "trigger_id": "trg1",
            "event_kind": "connector.message_received",
            "event_id": "evt1",
            "human": "an email from landlord@example.com arrived",
            "door": "fire_task_leg",
        },
    )

    digest = build_morning_digest(app_engine, owner_id="u", config=_CONFIG, now=_NOW)

    done_items = {i.title: i for s in digest.sections if s.kind == "done" for i in s.items}
    assert (
        done_items["summarise the landlord email"].ran_because
        == "an email from landlord@example.com arrived"
    )
    assert done_items["file the receipts"].ran_because is None  # never ran from an event
    # …and the render carries it (the one string the user reads).
    assert "ran because: an email from landlord@example.com arrived" in render_digest_message(
        digest
    )


# --- Spec W1 (T5): one attention query feeds the review and the badge -------------------------


def _dead_letter_a_leg(su: Engine, task_id: str, cause: str) -> None:
    """Leave a REAL dead-lettered leg job the way A0 does: enqueue → claim → run → dead."""
    from persona.tasks import ScheduledFire
    from persona_api.tasks.handler import enqueue_task_leg

    queue = JobQueue(su)
    enqueue_task_leg(
        queue,
        owner_id="u",
        task_id=task_id,
        predecessor_seq=None,
        trigger=ScheduledFire(schedule_id="sched", fire_time=_NOW),
    )
    claimed = queue.claim(worker_id="w-digest", lease_seconds=60, limit=1)
    assert len(claimed) == 1
    job = claimed[0]
    assert queue.mark_running(job_id=job.id, worker_id="w-digest")
    assert queue.mark_dead(job_id=job.id, worker_id="w-digest", error=cause)


def test_waiting_and_dead_lettered_tasks_reach_the_review_and_the_badge_matches(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """The R9-099 fixture: a task waiting on the user, a dead-lettered task, a FAILED task and
    an approval, plus a working task. The review's waiting + stuck sections show all four and
    the nav badge equals their number, because ONE query feeds both (D-W1-5 / D-W1-6)."""
    from persona.tasks import WaitKind
    from persona_api.services import nav_counts_service
    from persona_api.tasks.continuation import TaskContinuation

    _seed_persona(migrated_engine)
    tasks = TaskStore(app_engine)
    _task(tasks, "t_wait_q", "book the dentist")
    tasks.begin_wait("u", "t_wait_q", WaitKind.ON_USER, now=_NOW)
    _task(tasks, "t_dead", "brief hacker news")
    _dead_letter_a_leg(migrated_engine, "t_dead", "every backend exhausted")
    # The REAL sweep reaction over the REAL dead-letter queue parks the task on the user.
    continuation = TaskContinuation(
        task_store=tasks, queue=JobQueue(app_engine), checkpoint_store=CheckpointStore(app_engine)
    )
    assert continuation.sweep_dead_legs(JobQueue(migrated_engine), now=_NOW) == 1
    _task(tasks, "t_failed", "renew the permit")
    tasks.fail("u", "t_failed", now=_NOW)
    _task(tasks, "t_approval", "reply to the landlord")
    tasks.begin_wait("u", "t_approval", WaitKind.ON_USER, now=_NOW)
    _pending(
        ApprovalStore(app_engine), "p9", "t_approval", "Reply to the landlord about the deposit"
    )
    _task(tasks, "t_working", "summarise the newsletters")

    digest = build_morning_digest(app_engine, owner_id="u", config=_CONFIG, now=_NOW)
    by_kind = {s.kind: s for s in digest.sections}
    waiting_ids = [(i.ref.kind, i.ref.id) for i in by_kind["waiting"].items if i.ref is not None]
    assert ("approval", "p9") in waiting_ids
    assert ("task", "t_wait_q") in waiting_ids
    assert ("task", "t_dead") in waiting_ids
    assert ("task", "t_approval") not in waiting_ids  # once, as the approval
    dead_item = next(i for i in by_kind["waiting"].items if i.ref and i.ref.id == "t_dead")
    assert dead_item.detail == "every backend exhausted"  # the dead job's real cause
    assert dead_item.actions == ("pickup", "cancel")
    assert dead_item.reason == "stuck"
    stuck_ids = [i.ref.id for i in by_kind["stuck"].items if i.ref is not None]
    assert stuck_ids == ["t_failed"]
    assert by_kind["stuck"].items[0].actions == ("retry",)
    assert "t_working" not in {i.ref.id for s in digest.sections for i in s.items if i.ref}

    listed = sum(len(s.items) + s.overflow for k, s in by_kind.items() if k in ("waiting", "stuck"))
    badge = nav_counts_service.get_nav_counts(app_engine, owner_id="u", include_memory=False)
    assert badge["attention"] == listed == 4


class _Subject:
    """A scripted wellbeing subject check: gates ``disclosed`` always, ``fresh`` in scan mode."""

    def __init__(self, *, disclosed: set[str] = frozenset(), fresh: set[str] = frozenset()) -> None:
        self._disclosed = set(disclosed)
        self._fresh = set(fresh)

    def tagged_refs(
        self, owner_id: str, citations: object, *, include_unsynthesised: bool
    ) -> set[str]:
        refs = {c.ref for c in citations}  # type: ignore[attr-defined]
        gated = self._disclosed | (self._fresh if include_unsynthesised else set())
        return refs & gated


def _hold(
    app_engine: Engine,
    *,
    ref: str = "u::node::n1",
    version: str = "a5-scan-v12",
    at: datetime = _NOW,
    why_now: str | None = None,
    scanned_at: datetime = _NOW,
) -> str:
    from persona.initiative import (
        CandidateSource,
        CitationKind,
        GroundingCitation,
        InitiativeCandidate,
        InitiativeTrigger,
        PlannedStep,
        Urgency,
    )
    from persona_api.initiative.store import InitiativeLedger, NoticeDisposition

    candidate = InitiativeCandidate(
        observation="The user's car insurance with If renews on Sunday 4 October.",
        citations=(GroundingCitation(kind=CitationKind.NODE, ref=ref),),
        trigger=InitiativeTrigger.APPROACHING_COMMITMENT,
        why_now=why_now
        or f"Your car insurance renews on Sunday 4 October 2026 ({ref}); if you haven't "
        "compared offers yet, there is still time.",
        plan=(PlannedStep(description="compare", categories=frozenset({ActionCategory.DRAFT})),),
        next_step="put together a shortlist of offers for you to review",
        value=0.8,
        acceptance=0.8,
        urgency=Urgency.BATCH,
        source=CandidateSource.SCAN,
        owner_id="u",
        persona_id="kai",
        prompt_version=version,
        scanned_at=scanned_at,
    )
    claimed = InitiativeLedger(app_engine).try_claim(
        candidate,
        voicer_persona_id="kai",
        disposition=NoticeDisposition.HELD,
        envelope_action="propose",
        held_until=None,
        now=at,
    )
    assert claimed is not None
    return candidate.why_now


def _initiative_titles(app_engine: Engine, wellbeing: object) -> list[str]:
    digest = build_morning_digest(
        app_engine,
        owner_id="u",
        config=_CONFIG,
        now=_NOW,
        wellbeing=wellbeing,  # type: ignore[arg-type]
    )
    section = next((s for s in digest.sections if s.kind == "initiatives"), None)
    return [] if section is None else [i.title for i in section.items]


def test_a_held_initiative_reads_as_its_reason_to_you(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """R9-256: the digest shows the user-facing reason ("you"), never the grounding
    observation written about "the user"."""
    _seed_persona(migrated_engine)
    why_now = _hold(app_engine)
    digest = build_morning_digest(
        app_engine, owner_id="u", config=_CONFIG, now=_NOW, wellbeing=_Subject()
    )
    section = next(s for s in digest.sections if s.kind == "initiatives")
    assert [(i.title, i.detail) for i in section.items] == [(why_now, "")]
    rendered = render_digest_message(digest)
    assert "the user" not in rendered.lower()
    assert "Kai: Your car insurance renews on Sunday 4 October 2026" in rendered


def test_the_digest_lists_only_what_the_flush_could_deliver(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """R9-249 review HIGH-A: a notice gated by a disclosure, gated by freshness, produced
    under a superseded prompt, past the hold age (third review LOW 7), or listed with no
    subject check at all, is not shown."""
    _seed_persona(migrated_engine)
    clear = _hold(app_engine, ref="u::node::clear")
    _hold(app_engine, ref="u::node::disclosed")
    _hold(app_engine, ref="u::node::fresh")
    _hold(app_engine, ref="u::node::old", version="a5-scan-v3")
    _hold(app_engine, ref="u::node::aged", at=_NOW - timedelta(days=8))  # past hold age
    subject = _Subject(disclosed={"u::node::disclosed"}, fresh={"u::node::fresh"})
    assert _initiative_titles(app_engine, subject) == [clear]
    assert _initiative_titles(app_engine, None) == []  # fail closed without the check


def test_a_lapsed_or_a_hedged_and_imminent_notice_is_not_listed(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """The digest reads a held notice without the judge (owner ruling 2026-10-30, T5): a
    notice whose moment has passed is not listed (the flush's lapse rule), and a message
    with a vague hedge is listed only while its moment is more than a day away."""
    _seed_persona(migrated_engine)
    earlier = _NOW - timedelta(days=3)  # written 4 July; the digest runs on 7 July
    _hold(
        app_engine,
        ref="u::node::lapsed",
        why_now="Your car insurance renewed on Sunday 5 July 2026.",
        scanned_at=earlier,
    )
    _hold(
        app_engine,
        ref="u::node::hedged-tomorrow",
        why_now="Your car insurance renews on 8 July 2026, so you may want to compare soon.",
        scanned_at=earlier,
    )
    later = _hold(
        app_engine,
        ref="u::node::hedged-later",
        why_now="Your car insurance renews on 9 July 2026, so you may want to compare soon.",
        scanned_at=earlier,
    )
    plain = _hold(
        app_engine,
        ref="u::node::plain-tomorrow",
        why_now="Your car insurance renews on 8 July 2026.",
        scanned_at=earlier,
    )
    assert sorted(_initiative_titles(app_engine, _Subject())) == sorted([later, plain])


def test_the_hedge_window_is_counted_on_the_users_local_day(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """At 07:00 UTC on 7 July it is still 6 July in Honolulu, so a hedged notice about
    8 July is two local days away and listed; an undated hedge is never listed."""
    _seed_persona(migrated_engine)
    with migrated_engine.begin() as conn:
        conn.execute(text("UPDATE users SET timezone = 'Pacific/Honolulu' WHERE id = 'u'"))
    earlier = _NOW - timedelta(days=3)
    local = _hold(
        app_engine,
        ref="u::node::hedged-local",
        why_now="Your car insurance renews on 8 July 2026, so you may want to compare soon.",
        scanned_at=earlier,
    )
    _hold(
        app_engine,
        ref="u::node::hedged-undated",
        why_now="Your car insurance renews soon.",
        scanned_at=earlier,
    )
    assert _initiative_titles(app_engine, _Subject()) == [local]


def test_a_stored_zone_that_is_not_a_known_zone_still_reads_the_review(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """R9-262: ``users.timezone`` has no DB CHECK (validity is a write-boundary rule), so
    a hand-edited row or a zone dropped by a tzdata update can hold a bad name. The
    review still answers, judging the lapse in the configured default zone."""
    _seed_persona(migrated_engine)
    with migrated_engine.begin() as conn:
        conn.execute(text("UPDATE users SET timezone = 'Not/A_Zone' WHERE id = 'u'"))
    why_now = _hold(app_engine)
    assert _initiative_titles(app_engine, _Subject()) == [why_now]
