"""The one shared morning-digest builder (Spec A6, B5; A6-D-2).

A6 owns it, C0 consumes it — one builder, two renderings (the C6/K5 one-mechanism discipline).
:func:`build_morning_digest` composes a render-agnostic :class:`MorningDigest` from the durable
A0–A5 state, RLS-scoped per owner; the web review serialises the model, and C0's morning message
renders it via :func:`render_digest_message` — one source of truth for "what happened overnight".

Ordering is fixed (A6-D-2): **waiting-on-you → stuck → done → initiatives**, then a compact upcoming
strip. The under-a-minute promise (A6-R-1) is kept by per-section caps + an honest ``overflow``
count (never a wall of text). Deferred chatter is a **secondary** input folded into "done" — the
main sections never depend on it (A6-D-10). The A7 "ran because" line is sourced from the
``event_trigger.fired`` audit provenance (route (a), A7-D-9): a done/stuck task that ran from an
event carries its ``human`` string; a task that never fired from an event leaves it ``None``.
"""

from __future__ import annotations

from datetime import datetime, timedelta  # noqa: TC003 — runtime Pydantic field types
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import yaml as _yaml
from persona.config import PersonaCoreConfig
from persona.initiative import InitiativeSettings, prompt_version_deliverable
from persona.initiative.restraint import why_now_lapsed
from persona.logging import get_logger
from persona.tasks import TaskState
from persona.tasks.reports import build_completion_report, build_stuck_report
from persona_runtime.initiative import HeldSubject, held_notice_subject
from persona_runtime.initiative.pipeline import notice_lapse_anchor
from persona_runtime.initiative.specifics import earliest_upcoming_date, vague_hedges
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from persona_api.db.engine import rls_connection
from persona_api.db.models import audit_log as audit_log_t
from persona_api.db.models import personas as personas_t
from persona_api.initiative.pipeline_wiring import ApiUserContextReader
from persona_api.initiative.store import InitiativeLedger
from persona_api.services import occurrences_service
from persona_api.services.attention_service import (
    TERMINAL_WINDOW,
    AttentionKind,
    list_attention,
)
from persona_api.tasks.reader import APITaskStateReader
from persona_api.tasks.store import CheckpointStore, TaskStore
from persona_api.textline import LINE_BUDGET, one_line

if TYPE_CHECKING:
    from collections.abc import Sequence

    from persona_runtime.initiative import WellbeingSubjectCheck
    from sqlalchemy import Engine

    from persona_api.config import APIConfig
    from persona_api.digest.store import DeferredDigestItem
    from persona_api.initiative.store import NoticeRecord

__all__ = [
    "DigestItem",
    "DigestRef",
    "DigestSection",
    "MorningDigest",
    "UpcomingItem",
    "build_morning_digest",
    "render_digest_message",
]

_log = get_logger("api.digest.builder")

#: Per-section item caps — the under-a-minute bound (A6-R-1). Over the cap → an honest overflow.
_SECTION_CAP = {"waiting": 6, "stuck": 6, "done": 6, "initiatives": 3}
_UPCOMING_CAP = 6
_UPCOMING_HORIZON = timedelta(days=2)
#: The A7 fired-audit action; its ``target`` is the task_id and ``metadata["human"]`` is the one
#: canonical "ran because: {human}" string A6 renders (A7-D-9, route (a)).
_EVENT_FIRED_ACTION = "event_trigger.fired"
_SECTION_ORDER = ("waiting", "stuck", "done", "initiatives")
_SECTION_LABEL = {
    "waiting": "Waiting on you",
    "stuck": "Stuck",
    "done": "Done overnight",
    "initiatives": "Noticed",
}


class DigestRef(BaseModel):
    """The durable referent a Review line deep-links to (A6-D-6; criterion-10 glance→approve).

    ``kind="approval"`` → the proposal (``/approvals?id=``); ``kind="task"`` → the task
    (``/tasks/{id}``). ``None`` on an item with no actionable target (a noticed initiative, a
    deferred one-liner).
    """

    model_config = ConfigDict(frozen=True)

    kind: str  # approval | task
    id: str


class DigestItem(BaseModel):
    """One line in a section — persona-voiced where the persona speaks; verbatim-safe as text."""

    model_config = ConfigDict(frozen=True)

    persona_id: str
    title: str
    detail: str = ""
    #: The durable referent for a per-item deep-link (A6-D-6); ``None`` when there is no target.
    ref: DigestRef | None = None
    #: A7 provenance ("ran because: …") from the ``event_trigger.fired`` audit ``human`` (A7-D-9);
    #: ``None`` when the item's task never ran from an event trigger.
    ran_because: str | None = None
    #: Spec W1 (D-W1-6): the verbs this item offers (approve / decline / reply / pickup /
    #: cancel). Empty for a done or noticed line, which needs nothing from the user.
    actions: tuple[str, ...] = ()
    #: Spec W1: why a waiting item waits (approval / question / stuck / waiting), for the surface.
    reason: str | None = None


class DigestSection(BaseModel):
    """A priority-ordered section, capped for the one-minute read (with an honest overflow)."""

    model_config = ConfigDict(frozen=True)

    kind: str  # waiting | stuck | done | initiatives
    items: tuple[DigestItem, ...]
    overflow: int = 0  # how many more beyond the cap ("+N more")


class UpcomingItem(BaseModel):
    """One entry in the compact upcoming strip (from A8's occurrences — the engine's own fires)."""

    model_config = ConfigDict(frozen=True)

    fire_at: datetime
    persona_id: str | None
    label: str


class MorningDigest(BaseModel):
    """The render-agnostic morning review — the same content the web surface and C0 both render."""

    model_config = ConfigDict(frozen=True)

    generated_at: datetime
    sections: tuple[DigestSection, ...]  # ordered; empty sections omitted
    upcoming: tuple[UpcomingItem, ...]
    total_spent_micros: int = 0  # what the overnight work cost
    persona_names: dict[str, str] = {}  # persona_id → display name (self-contained for rendering)


def _first(values: Sequence[str]) -> str:
    return values[0] if values else ""


# One calm line per digest item (A6-R-1) — the shared read-seam sanitizer;
# the task-detail projections flatten through the same module (R11-B2 rider).
_LINE_BUDGET = LINE_BUDGET
_line = one_line


def _section(kind: str, items: list[DigestItem]) -> DigestSection | None:
    """Cap the section and record the overflow; ``None`` when there is nothing to show."""
    if not items:
        return None
    cap = _SECTION_CAP[kind]
    return DigestSection(kind=kind, items=tuple(items[:cap]), overflow=max(0, len(items) - cap))


def _ran_because_for_tasks(
    engine: Engine, owner_id: str, task_ids: Sequence[str]
) -> dict[str, str]:
    """Map each task_id → its A7 "ran because: {human}" string, when the task ran from an event.

    A task fired by an A7 event trigger (door-a) writes an ``event_trigger.fired`` audit row keyed
    ``target = task_id`` with ``metadata["human"]`` (A7-D-9). The most recent such row per task is
    the provenance A6 renders. Tasks that never ran from an event have no row → absent from the map
    (``ran_because`` stays ``None``). One RLS-scoped query over the ``(target, action)`` index; the
    ``DISTINCT ON (target)`` keeps the newest fire per task. Empty ``task_ids`` → no query.
    """
    if not task_ids:
        return {}
    stmt = (
        select(audit_log_t.c.target, audit_log_t.c.metadata)
        .where(
            audit_log_t.c.user_id == owner_id,  # defensive scope (audit_log is a platform table)
            audit_log_t.c.action == _EVENT_FIRED_ACTION,
            audit_log_t.c.target.in_(list(task_ids)),
        )
        .order_by(audit_log_t.c.target, audit_log_t.c.created_at.desc())
        .distinct(audit_log_t.c.target)
    )
    out: dict[str, str] = {}
    with rls_connection(engine, owner_id) as conn:
        for row in conn.execute(stmt):
            human = (row.metadata or {}).get("human")
            if human:
                out[row.target] = str(human)
    return out


#: A hedged held notice is listed only while its moment is MORE than this many days away:
#: the digest shows it without the judge, so "a few days left" must not be read on the eve.
_HEDGE_MIN_DAYS_AHEAD = 1


def _listable(
    notice: NoticeRecord,
    owner_id: str,
    wellbeing: WellbeingSubjectCheck | None,
    *,
    now: datetime,
    hold_max_days: int,
    zone: str,
) -> bool:
    """Whether a held initiative may be shown: the flush's own rules, never looser.

    The prompt-version floor, the hold age, the lapse (the earliest date the message or
    offer looks ahead to has passed in the user's zone) and the subject rule are the
    flush's, applied the same way. Re-grounding (the judge) stays flush-only: the digest
    is a read and spends no model call, so a message carrying a vague hedge ("soon", "a
    few days left") is listed only while its moment is more than a day away; a notice the
    flush later finds dissolved simply expires then.
    """
    candidate = notice.candidate
    if wellbeing is None or not prompt_version_deliverable(candidate.prompt_version):
        return False
    if now - notice.created_at > timedelta(days=hold_max_days):
        return False
    if why_now_lapsed(anchor_time=notice_lapse_anchor(candidate, zone), now=now):
        return False
    if vague_hedges(candidate.why_now, candidate.next_step):
        local = ZoneInfo(zone)
        written_on = candidate.scanned_at.astimezone(local).date()
        moment = earliest_upcoming_date(
            candidate.why_now, candidate.next_step, written_on=written_on
        )
        today = now.astimezone(local).date()
        if moment is None or (moment - today).days <= _HEDGE_MIN_DAYS_AHEAD:
            return False
    return held_notice_subject(wellbeing, owner_id, candidate) is HeldSubject.CLEAR


def _initiative_zone(engine: Engine, owner_id: str) -> str | None:
    """The user's zone for the initiative lapse, or ``None`` when it cannot be read (R9-262).

    The zone is an optional detail of one section, so a failed read never takes the
    review down. It fails CLOSED: no initiative is listed rather than one judged in a
    guessed zone, because the lapse exists so a notice whose moment has passed is never
    served, and a guess (UTC) would still show one that has lapsed for a user east of
    UTC. The held notices stay held; the flush delivers or expires them as before.
    """
    default_timezone = PersonaCoreConfig().default_timezone
    try:
        reader = ApiUserContextReader(engine, default_timezone=default_timezone)
        return reader.user_context(owner_id).timezone
    except Exception as exc:  # noqa: BLE001 (the review answers without its initiatives)
        _log.warning(
            "user-context read failed for the review ({}); initiatives not listed, owner={}",
            type(exc).__name__,
            owner_id,
        )
        return None


def build_morning_digest(
    engine: Engine,
    *,
    owner_id: str,
    config: APIConfig,
    now: datetime,
    deferred: Sequence[DeferredDigestItem] = (),
    wellbeing: WellbeingSubjectCheck | None = None,
    hold_max_days: int | None = None,
) -> MorningDigest:
    """Compose the owner's morning digest from durable A0–A5 state (RLS-scoped per source).

    ``deferred`` is the undelivered over-cap chatter (a secondary input, folded into "done"); the
    caller marks it delivered only after this build returns (R9-360).
    Pure composition over the RLS engine + ``config`` (for occurrences) — no RuntimeFactory.

    ``wellbeing`` is the initiative subject check (R9-249 review HIGH-A): a held initiative
    is listed only when the flush could deliver it (its prompt version is current and its
    subject is clear). Without the check, no initiative is listed (fail closed); the same
    when the user's zone cannot be read for the lapse (R9-262, :func:`_initiative_zone`).
    ``hold_max_days`` is the flush's hold-age bound (default: the configured setting).
    """
    if hold_max_days is None:
        hold_max_days = InitiativeSettings().hold_max_days
    # Every title/detail below passes through _line — the digest promises one
    # calm line per item, whatever the executor/persona wrote (R11-B2 fix).
    # Spec W1 (D-W1-5 / D-W1-6): "waiting" and "stuck" come from the ONE attention query the
    # nav badge also counts, so the badge equals this list. Approvals, tasks waiting on the
    # user (a question, a stuck leg, a dead-lettered offer) and FAILED tasks in the window.
    attention = list_attention(engine, owner_id=owner_id, now=now)
    waiting = [
        DigestItem(
            persona_id=a.persona_id,
            title=_line(a.title),
            detail=_line(a.detail),
            ref=(
                DigestRef(kind="approval", id=a.proposal_id)
                if a.kind is AttentionKind.APPROVAL and a.proposal_id is not None
                else DigestRef(kind="task", id=a.task_id)
                if a.task_id is not None
                else None
            ),
            actions=a.actions,
            reason=a.reason.value,
        )
        for a in attention
        if a.kind is not AttentionKind.FAILED
    ]
    stuck = [
        DigestItem(
            persona_id=a.persona_id,
            title=_line(a.title),
            detail=_line(a.detail),
            ref=DigestRef(kind="task", id=a.task_id) if a.task_id is not None else None,
            actions=a.actions,
            reason=a.reason.value,
        )
        for a in attention
        if a.kind is AttentionKind.FAILED
    ]

    reader = APITaskStateReader(TaskStore(engine), CheckpointStore(engine), owner_id)
    done: list[DigestItem] = []
    spent = 0
    terminal_tasks = list(reader.list_recent_terminal(limit=TERMINAL_WINDOW))
    # A7 provenance (A7-D-9): the "ran because: {human}" for any of these that ran from an event
    # trigger — one RLS-scoped audit read keyed by task_id (absent ⇒ ``ran_because`` stays None).
    ran_because = _ran_because_for_tasks(engine, owner_id, [t.id for t in terminal_tasks])
    for task in terminal_tasks:
        checkpoint = reader.get_latest_checkpoint(task.id)
        if task.state is TaskState.COMPLETED:
            completion = build_completion_report(task, checkpoint, now=now)
            spent += completion.total_micros
            done.append(
                DigestItem(
                    persona_id=task.persona_id,
                    title=_line(task.contract.goal),
                    detail=_line(_first(completion.conclusions)),
                    ref=DigestRef(kind="task", id=task.id),
                    ran_because=ran_because.get(task.id),
                )
            )
        elif task.state is TaskState.FAILED:
            # The stuck LINE comes from the attention query above; only the spend is
            # accounted here, so the two never disagree about what is stuck.
            cause = (checkpoint.blocked_on if checkpoint is not None else None) or ""
            spent += build_stuck_report(task, checkpoint, cause=cause, now=now).total_micros
    stuck = [
        item.model_copy(update={"ran_because": ran_because.get(item.ref.id)})
        if item.ref is not None and item.ref.id in ran_because
        else item
        for item in stuck
    ]
    # secondary: the deferred chatter, as one-liners under "done" (never load-bearing).
    done.extend(DigestItem(persona_id=d.persona_id, title=_line(d.content)) for d in deferred)

    # R9-256: a held initiative reads as its user-facing reason ("you"), never the
    # grounding observation written about "the user".
    held = InitiativeLedger(engine).held_for_owner(owner_id)
    zone = _initiative_zone(engine, owner_id) if held else None
    initiatives = (
        []
        if zone is None
        else [
            DigestItem(persona_id=n.persona_id, title=_line(n.candidate.why_now))
            for n in held
            if _listable(n, owner_id, wellbeing, now=now, hold_max_days=hold_max_days, zone=zone)
        ]
    )

    occ = occurrences_service.list_occurrences(
        engine, owner_id=owner_id, from_=now, to=now + _UPCOMING_HORIZON, config=config
    )
    upcoming = tuple(
        UpcomingItem(fire_at=o.fire_at, persona_id=o.persona_id, label=o.human_terms)
        for o in occ.occurrences[:_UPCOMING_CAP]
    )

    by_kind = {"waiting": waiting, "stuck": stuck, "done": done, "initiatives": initiatives}
    sections = tuple(
        s for kind in _SECTION_ORDER if (s := _section(kind, by_kind[kind])) is not None
    )
    return MorningDigest(
        generated_at=now,
        sections=sections,
        upcoming=upcoming,
        total_spent_micros=spent,
        persona_names=_resolve_names(engine, owner_id, sections, upcoming),
    )


def _persona_name(raw_yaml: str) -> str:
    """The persona's display name from its YAML (``identity.name``); ``""`` if absent/malformed."""
    try:
        data = _yaml.safe_load(raw_yaml) or {}
        return (data.get("identity") or {}).get("name") or ""
    except Exception:  # noqa: BLE001 — a malformed persona YAML must not break the digest
        return ""


def _resolve_names(
    engine: Engine,
    owner_id: str,
    sections: tuple[DigestSection, ...],
    upcoming: tuple[UpcomingItem, ...],
) -> dict[str, str]:
    """Resolve each persona's display name so the digest is self-contained for both renderings.

    Self-scoped (``rls_connection``) like every other read here, so the builder is correct even off
    a request (a background C0 build) — not reliant on an ambient GUC. One query; id is fallback.
    """
    ids = {item.persona_id for s in sections for item in s.items}
    ids |= {u.persona_id for u in upcoming if u.persona_id is not None}
    names: dict[str, str] = {persona_id: persona_id for persona_id in ids}
    if not ids:
        return names
    with rls_connection(engine, owner_id) as conn:
        rows = (
            conn.execute(select(personas_t.c.id, personas_t.c.yaml).where(personas_t.c.id.in_(ids)))
            .mappings()
            .all()
        )
    for row in rows:
        names[str(row["id"])] = _persona_name(str(row["yaml"])) or str(row["id"])
    return names


def render_digest_message(digest: MorningDigest) -> str:
    """Render the digest as C0's morning message (the second rendering; same source of truth)."""
    lines: list[str] = []
    for section in digest.sections:
        lines.append(f"{_SECTION_LABEL.get(section.kind, section.kind)}:")
        for item in section.items:
            name = digest.persona_names.get(item.persona_id, item.persona_id)
            line = f"  · {name}: {item.title}"
            if item.detail:
                line += f": {item.detail}"
            if item.ran_because:
                line += f" (ran because: {item.ran_because})"
            lines.append(line)
        if section.overflow:
            lines.append(f"  (+{section.overflow} more)")
    if digest.upcoming:
        lines.append("Upcoming:")
        for u in digest.upcoming:
            name = digest.persona_names.get(u.persona_id or "", u.persona_id or "")
            suffix = f" ({name})" if name else ""
            lines.append(f"  · {u.label}{suffix}")
    return "\n".join(lines) if lines else "Nothing to report: a quiet night."
