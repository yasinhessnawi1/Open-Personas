"""Task continuation — disposition → state machine + the resume seam (Spec A2, T8).

Turns a leg's :class:`~persona_runtime.legs.LegOutcome` into the task's next move, and owns
the resume path. The three continuations:

- **CONTINUE (immediate)** — more work now: the task stays ``active`` and the next leg is
  enqueued immediately (rides A0; the A2-R-4 key dedups a double-enqueue).
- **CONTINUE + ``resume_at`` → ``waiting(until_time)``** — a "re-check in 4h" leg: the task goes
  ``waiting(until_time)`` and the next leg is enqueued with ``scheduled_at = resume_at`` (rides
  A0's ``scheduled_at``, the same mechanism A1's tick uses). Dormant: a queued-not-claimed job
  + a state row — no leg running, no box, no held connection.
- **COMPLETED** — the leg reached ``[FINAL]``: the task completes (the completion report is T9).

A leg **FAILED** raises :class:`~persona.errors.TaskLegFailedError` so A0 re-delivers (transient;
the leg appended nothing, so the head is unadvanced and the retry re-runs it). Exhaustion is
A0's dead-letter; the task→FAILED reaction is A3/T9.

**``waiting(on_user)``** is A3/A4-driven (an approval / a question — the leg poses something):
:meth:`wait_on_user` parks the task at **zero cost** (a state row, NO job). The reply/event
arrives later → :meth:`resume` enqueues the next leg carrying the trigger into its
reconstruction. ``EventTrigger`` stays the reserved seam (no producer in v1, D-A2-5); the
reply-injection is the defined ``UserReply`` path.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from persona.errors import ScheduleNotFoundError, TaskLegFailedError
from persona.logging import get_logger
from persona.schedules import next_fire_after
from persona.tasks import (
    CheckpointKind,
    Revived,
    ScheduledFire,
    TaskCheckpoint,
    TaskState,
    UserReply,
    WaitKind,
    build_cancellation_summary,
    build_stuck_report,
    checkpoint_id,
)
from persona_runtime.legs import LegDisposition, TaskMilestone, render_milestone_summary

from persona_api.services.background_limit import STRANDED_REASON
from persona_api.tasks.handler import (
    TASK_LEG_JOB_TYPE,
    USER_REPLY_KIND,
    TaskLegPayload,
    enqueue_task_leg,
    leg_anchor,
    task_leg_idempotency_key,
)

if TYPE_CHECKING:
    from datetime import datetime

    from persona.tasks import (
        CancellationSummary,
        EventFire,
        ResumeTrigger,
        StuckReport,
        Task,
    )
    from persona_runtime.legs import LegOutcome, MilestoneRecorder

    from persona_api.jobs.queue import JobQueue
    from persona_api.schedules.store import ScheduleStore
    from persona_api.tasks.store import CheckpointStore, TaskStore

#: The A11/A6 task.updated signal seam (owner_id, task_id, state) → best-effort live ping. The
#: worker binds it to ``publish_task_updated`` over the user event channel; routes/tests leave it
#: ``None`` (the surface catches up on its next poll/navigation — the durable floor).
TaskStateSignal = Callable[[str, str, str], None]

__all__ = ["TaskContinuation", "TaskStateSignal"]

_log = get_logger("api.tasks.continuation")


class TaskContinuation:
    """Applies a leg outcome to the task lifecycle + owns the resume / failure / cancel paths."""

    def __init__(
        self,
        *,
        task_store: TaskStore,
        queue: JobQueue,
        checkpoint_store: CheckpointStore | None = None,
        schedule_store: ScheduleStore | None = None,
        on_state_change: TaskStateSignal | None = None,
        milestones: MilestoneRecorder | None = None,
    ) -> None:
        self._tasks = task_store
        self._queue = queue
        self._checkpoints = checkpoint_store
        # Spec A4 recurrence: a leg completing on a RECURRING schedule-backed task is one
        # OCCURRENCE done, not the task — so the task returns to WAITING(until_time) for the next
        # scheduled fire (the schedule drives it) instead of terminating. Without a schedule store
        # a completed leg always terminates (the pre-recurrence A2 shape).
        self._schedules = schedule_store
        # Spec A11/A6 (W8): the task.updated live-refetch ping, fired on the transitions A6's
        # surfaces care about — terminal + waiting(on_user). Best-effort + AFTER the durable write
        # (surface-lags-truth). None → no ping (the surface catches up on its next poll).
        self._on_state_change = on_state_change
        # Spec A2 (T10, D-A2-4): the persona's episodic memory of its own task. WAITING is the
        # one milestone ``milestone_for`` does not decide, because waiting is a property of the
        # TRANSITION rather than of the leg that ran, and every wait transition there is goes
        # through :meth:`wait_on_user`. ``None`` → no milestone memory (the plain A2 shape, and
        # the routes and tests that build a continuation of their own).
        self._milestones = milestones

    def _signal(self, owner_id: str, task_id: str, state: str) -> None:
        """Best-effort task.updated ping — a subscriber failure never breaks the transition."""
        if self._on_state_change is None:
            return
        try:
            self._on_state_change(owner_id, task_id, state)
        except Exception:  # noqa: BLE001 — a live-ping failure must not fail the state write
            _log.warning("task.updated signal failed; degrading to poll", task_id=task_id)

    def apply(
        self,
        owner_id: str,
        outcome: LegOutcome,
        *,
        now: datetime,
        fired_at: datetime | None = None,
        event: EventFire | None = None,
    ) -> None:
        """Drive the task's next move from a leg outcome.

        ``outcome.task`` is the post-append task (head advanced) for CONTINUE/COMPLETED.
        ``fired_at`` is the scheduled instant that triggered this leg (a :class:`ScheduledFire`'s
        ``fire_time``), used to decide recurrence — "is there a fire strictly AFTER this one?" —
        independent of when the leg executes; defaults to ``now`` for non-scheduled continuations.
        ``event`` (Spec A7, A7-D-X-event-standing) is the :class:`~persona.tasks.EventFire` that
        fired this leg, if one did: a COMPLETED such leg returns to WAITING(on_event)
        — a standing "whenever X" watch keeps reacting (the echo said "whenever"; a one-fire death
        would break echo-honesty). It carries no schedule, so its next time is moot. A next step of
        the same turn carries it on, and so its causal chain (R9-439).

        Raises:
            TaskLegFailedError: On a FAILED leg (so A0 re-delivers — transient).
        """
        task = outcome.task
        if outcome.disposition == LegDisposition.COMPLETED:
            if event is None and self.comes_due_again(
                owner_id, task, after=fired_at if fired_at is not None else now
            ):
                # One occurrence done, but the schedule has a future fire — return to
                # WAITING(until_time); the next scheduled fire resumes it (no enqueue here, the
                # schedule drives the next leg). This is what makes a recurring task RECUR.
                self._tasks.begin_wait(owner_id, task.id, WaitKind.UNTIL_TIME, now=now)
                _log.info("recurring occurrence complete → waiting(until_time)", task_id=task.id)
            elif event is not None or self._tasks.watches_events(owner_id, task.id):
                # A7 standing watch: the event-fired occurrence is done → back to WAITING(on_event),
                # ready for the next matching event (the dispatcher's door-a fires the next leg).
                # The watch is asked for too (R9-439), because the person's answer, an approval or
                # Resume may have started the last step of the turn instead of the event.
                self._tasks.begin_wait(owner_id, task.id, WaitKind.ON_EVENT, now=now)
                _log.info("event occurrence complete → waiting(on_event)", task_id=task.id)
            else:
                self._tasks.complete(owner_id, task.id, now=now)
                _log.info("task completed", task_id=task.id)
                self._signal(owner_id, task.id, TaskState.COMPLETED.value)  # terminal — A11 ping
            return
        if outcome.disposition == LegDisposition.WAITING_APPROVAL:
            # A3 gate: the leg recorded a durable proposal and ended. Park the task
            # waiting(on_user) at zero cost — the user resolves it in the Approvals inbox or by
            # replying in chat (both wired via ApprovalResolutionService). The proactive C0
            # "may I do
            # X?" voice on park IS wired: the leg handler fires ``on_approval_parked``, which
            # goes through ``announce_parked_proposal`` (the PENDING guard lives there). This
            # comment claimed the opposite until 2026-09-15, long after the hook landed, and a
            # note saying a thing is missing is how a second copy of it gets written.
            # R9-163: WHAT it waits for is on the head before the park, for the task page, the
            # persona's own grounded answer and the next leg. The gated leg's own checkpoint
            # says it (R9-419); only when that one is not in the notes is it written here.
            if outcome.checkpoint is None:
                self._record_obstacle(owner_id, task, outcome.blocked_on, now=now)
            self.wait_on_user(owner_id, task.id, now=now)
            _log.info(
                "task waiting(on_user) — approval",
                task_id=task.id,
                proposal_id=outcome.proposal_id,
            )
            return
        if outcome.disposition == LegDisposition.WAITING_USER:
            # Spec W1 (D-W1-34): the leg stopped ON a question. Unlike the approval park it
            # DID work, so its checkpoint is already appended (the head moved) with the
            # question in ``open_questions`` — which is what the attention surface reads to
            # say why this waits and to show the question. Nothing is enqueued: the reply
            # route resumes from this head with the answer in the next leg's trigger.
            self.wait_on_user(owner_id, task.id, now=now)
            _log.info("task waiting(on_user) — question", task_id=task.id)
            return
        if outcome.disposition == LegDisposition.FAILED:
            raise TaskLegFailedError("task leg failed; retry", context={"task_id": task.id})
        # CONTINUE — another leg follows this checkpoint.
        predecessor = task.head_checkpoint_seq
        if outcome.resume_at is not None:
            self._tasks.begin_wait(owner_id, task.id, WaitKind.UNTIL_TIME, now=now)
            self._enqueue_next(owner_id, task.id, predecessor, outcome.resume_at, event)
            _log.info("task waiting(until_time)", task_id=task.id)
        else:
            self._enqueue_next(owner_id, task.id, predecessor, now, event)  # immediate

    def comes_due_again(self, owner_id: str, task: Task, *, after: datetime) -> bool:
        """True iff the task's schedule has a fire strictly AFTER the one that just fired.

        Recomputes ``next_fire_after`` from the schedule's rule + anchor (race-free — independent of
        the mutable ``next_fire_at`` column the tick advances in a separate txn) relative to
        ``after`` = this occurrence's fire instant. A recurring rule with a next occurrence →
        survive; a
        one-time schedule or an exhausted COUNT/UNTIL rule → ``None`` → terminate. No schedule store
        wired, or a scheduleless task → not recurring (terminate — the pre-recurrence shape).
        """
        if self._schedules is None or task.schedule_id is None:
            return False
        try:
            schedule = self._schedules.get(owner_id, task.schedule_id)
        except ScheduleNotFoundError:
            return False  # the schedule is gone (deleted/compensated) → nothing to recur on
        return next_fire_after(schedule, after=after) is not None

    def park_at_bound(self, owner_id: str, task: Task, reason: str, *, now: datetime) -> None:
        """Park a task that hit a stated contract bound: the deadline or the leg cap (finding O).

        The SAME park the approval gate uses, not a new mechanism: the reason lands on the
        head checkpoint as ``blocked_on`` (R9-163, so the task page, the grounded answer and
        the next leg's reconstruction all name it) and the task waits on the user at zero
        cost. It is a park rather than the budget cap's pause because there is no
        "extend" reply for a deadline: the user picks the task up for one more leg, or
        cancels it. Recording the obstacle is safe here for the reason it is safe for the
        gate: the leg's own job succeeded, so no dead job is keyed at this head.
        """
        self._record_obstacle(owner_id, task, reason, now=now)
        self.wait_on_user(owner_id, task.id, now=now)
        _log.info("task waiting(on_user) — contract bound", task_id=task.id, reason=reason)

    def wait_on_user(self, owner_id: str, task_id: str, *, now: datetime) -> None:
        """Park the task on the user at ZERO cost (a state row, no job). A3/A4 drive this.

        The leg posed an approval/question (C0 delivers it); the task is dormant until
        :meth:`resume` is called with the reply. No job is enqueued — that is the zero-cost.

        This is also the ONE wait transition, so it is where the WAITING milestone is
        remembered (D-A2-4). All three parks arrive here: the approval gate, the leg that
        ended on a question, and :meth:`park_at_bound`.
        """
        self._tasks.begin_wait(owner_id, task_id, WaitKind.ON_USER, now=now)
        _log.info("task waiting(on_user)", task_id=task_id)
        self._signal(owner_id, task_id, TaskState.WAITING.value)  # waiting_on_user — A11 ping
        self._record_waiting(owner_id, task_id)

    def _record_waiting(self, owner_id: str, task_id: str) -> None:
        """Remember that this task is waiting on the person (Spec A2, T10; D-A2-4).

        The task row is read here rather than taken as an argument because the three parks
        reach :meth:`wait_on_user` with a task id and nothing else, and the note needs the
        persona it belongs to and the goal it names. One indexed read on a path that runs
        once per park, which is the rarest transition a task makes.

        Fail-soft: the park is the durable outcome and it has already happened. A memory the
        store would not take is worth a warning, never the state change.
        """
        if self._milestones is None:
            return
        try:
            task = self._tasks.get(owner_id, task_id)
            self._milestones.record(
                task.persona_id,
                TaskMilestone.WAITING,
                render_milestone_summary(TaskMilestone.WAITING, goal=task.contract.goal),
                task_id=task_id,
            )
        except Exception as exc:  # noqa: BLE001 — additive; the park stands either way
            _log.warning(
                "task milestone memory write failed task_id={tid} milestone={m}: {err}",
                tid=task_id,
                m=TaskMilestone.WAITING.value,
                err=str(exc),
            )

    def resume(
        self,
        owner_id: str,
        task_id: str,
        trigger: ResumeTrigger,
        *,
        now: datetime,
    ) -> None:
        """The resume seam (TaskResumer) — a reply/fire/event arrived; enqueue the next leg.

        A resume that finds the person's answer still waiting for its turn queues nothing: that
        step carries the task on, and it alone holds the answer. It is made due at once.

        Enqueues a leg carrying ``trigger`` into its reconstruction (the reply lands in the
        next leg's trigger context). The handler performs the ``waiting → active`` transition
        when it picks the job up (one resume point).
        """
        task = self._tasks.get(owner_id, task_id)
        # Spec W1 (D-W1-20 / D-W1-29): a resume at a head whose job died, failed, or was
        # consumed without running (a paused task's leg skipped at claim, an over-budget park)
        # would re-key to that spent row's key and be absorbed (R9-130, R9-146); count the
        # spent attempts at this head and suffix the key.
        base = task_leg_idempotency_key(
            TaskLegPayload(
                task_id=task_id, predecessor_seq=task.head_checkpoint_seq, trigger=trigger
            )
        )
        if isinstance(trigger, Revived) and self._queue.bring_forward(
            owner_id=owner_id,
            job_type=TASK_LEG_JOB_TYPE,
            task_id=task_id,
            trigger_kind=USER_REPLY_KIND,
            idempotency_key=base,
            due=now,
        ):
            _log.info("task resumed; the step with the user's answer goes on", task_id=task_id)
            return
        if isinstance(trigger, Revived) and trigger.reason != STRANDED_REASON:
            # R9-094: a step that is still in the queue holds this key, so the one a Resume adds
            # is dropped below. The queued one must then not wait at the background limit. It
            # is not replaced: its trigger says what it is for (an event, a time).
            self.let_the_waiting_step_run(owner_id, task_id, now=now)
        if isinstance(trigger, UserReply):
            # R9-239 (round 2): a Resume queued while a tripped leg was still settling left a
            # Revived job at this head; the leg then parked on its question. That job will be
            # consumed at the claim (a Revived never answers a question), but while it is live
            # it holds this key, and A0 would drop the reply's leg as its duplicate: the answer
            # lost while the user is told it went through. Retire the queued one (it is spent
            # from then on, so the suffix below moves past it) and count one a worker already
            # claimed, so the reply always gets a key of its own.
            #
            # R9-420: the same goes for a schedule's step, or any other the person did not
            # write, now that one can wait in the queue for days. The answer's step does its work.
            self._retire_what_the_answer_replaces(owner_id, task_id)
        # Live BEFORE spent (the review's N1): a claimed step that its guard consumes
        # between the two counts is then seen by one or both, never by neither. Counted
        # twice, the suffix skips a number, which is harmless; counted by neither, the reply
        # would take its key.
        live = (
            self._queue.count_live_attempts(
                owner_id=owner_id,
                idempotency_key=base,
                except_trigger_kind=USER_REPLY_KIND,
            )
            if isinstance(trigger, UserReply)
            else 0
        )
        retry = live + self._queue.count_spent_attempts(owner_id=owner_id, idempotency_key=base)
        enqueue_task_leg(
            self._queue,
            owner_id=owner_id,
            task_id=task_id,
            predecessor_seq=task.head_checkpoint_seq,
            trigger=trigger,
            retry=retry,
        )
        if isinstance(trigger, UserReply):
            # Again, now that the answer's step is there: one a worker held at the first look
            # may have gone back to waiting since, and it did not find this step yet. Only at
            # this head: the answer's step can already have run, and what it queued stays.
            self._retire_what_the_answer_replaces(owner_id, task_id, at=base)
        _log.info("task resume enqueued", task_id=task_id, trigger=trigger.kind, retry=retry)

    def let_the_waiting_step_run(self, owner_id: str, task_id: str, *, now: datetime) -> None:
        """A person set the task going: its step in the queue passes the background limit."""
        self._queue.mark_asked_for(
            owner_id=owner_id, job_type=TASK_LEG_JOB_TYPE, task_id=task_id, now=now
        )

    def _retire_what_the_answer_replaces(
        self, owner_id: str, task_id: str, *, at: str | None = None
    ) -> None:
        self._queue.retire_queued(
            owner_id=owner_id,
            job_type=TASK_LEG_JOB_TYPE,
            task_id=task_id,
            keep_trigger_kind=USER_REPLY_KIND,
            reason="retired: the user answered before this step ran",
            idempotency_key=at,
        )

    # --- failure (A0 dead-letter → waiting(on_user)) + cancellation ---------

    def react_to_dead_leg(
        self,
        owner_id: str,
        task_id: str,
        cause: str,
        *,
        now: datetime,
        job_id: str | None = None,
    ) -> StuckReport | None:
        """React to A0's REAL dead-letter (jobs.state='dead'): park the task on the user.

        Failure-after-retries is NOT a silent terminal — the task transitions
        ``active → waiting(on_user)`` with an honest :class:`StuckReport` (the dead job's
        ``last_error`` as the real cause + where it stood). A3 voices it; the user can resume
        or cancel; A3's reminder/auto-pause keeps it from haunting (no zombie). **Idempotent**:
        a dead job processed twice (or for an already-parked/terminal task) is a no-op — the
        ``active``-only guard is the single check (no second exhaustion derivation).
        A dead job that a newer leg came after is history, not news (R9-294): the task was
        picked up since, and parking it again would stop the leg that is running now and make
        finished work run a second time.

        ``job_id`` is the dead job parked on. The park records it with the head it parked at
        (R9-219), because a leg that appended its checkpoint and THEN kept failing died keyed
        at the head before its own append, so the revival sweep's key match cannot find it.
        ``None`` means no job died: the leg itself failed in a way that trying again cannot
        fix. The park records that too (R9-294), so an older dead job at the same head is not
        read as this park's cause.

        Returns the :class:`StuckReport`, or ``None`` if the task was not active (no-op).
        """
        task = self._tasks.get(owner_id, task_id)
        if task.state != TaskState.ACTIVE:
            return None  # already reacted / waiting / terminal — idempotent
        if job_id is not None and self._tasks.went_on_after(owner_id, task_id, job_id=job_id):
            return None
        checkpoint = self._latest_checkpoint(owner_id, task_id)
        report = build_stuck_report(task, checkpoint, cause=cause, now=now)
        # R9-163: this park deliberately records NO obstacle checkpoint, and the reason is
        # worth keeping because the obvious improvement here is a live regression.
        #
        # The head checkpoint sequence is not just a pointer into the chain: it is the
        # CORRELATION KEY between a task and the job that died on it. The revival sweep finds
        # a transient failure by looking for a dead job whose idempotency key is
        # ``task:{id}:after:{head}`` (``_dead_cause_at_head``), and the pickup path keys the
        # replacement leg the same way. Appending anything here moves the head off the value
        # the dead job was enqueued at, so the dead row stops matching: transient failures
        # are never picked up again on the user's behalf, and the user is left to notice. An
        # earlier draft of this change did exactly that and the revival suite caught it.
        #
        # So the stuck cause still reaches the user the way it did before (the voiced
        # StuckReport built above, and A0's ``last_error``), and making it reach the task
        # page's blocked line means first teaching the sweep to read the cause off the head
        # checkpoint instead of off the job key. That is a change to shipped safety
        # machinery and belongs in its own spec, not in a display fix.
        self._tasks.begin_wait(owner_id, task_id, WaitKind.ON_USER, now=now)
        self._tasks.record_stuck(
            owner_id, task_id, head=leg_anchor(task.head_checkpoint_seq), job_id=job_id
        )
        _log.info("task stuck → waiting(on_user)", task_id=task_id, cause=cause)
        self._signal(owner_id, task_id, TaskState.WAITING.value)  # stuck→waiting_on_user — A11 ping
        return report

    def sweep_dead_legs(
        self, dead_letter_queue: JobQueue, *, now: datetime, limit: int = 50
    ) -> int:
        """Read A0's dead-letter queue and react to each dead ``task_leg`` job.

        The cross-tenant read of ``dead_letters()`` is the worker's (a privileged queue); the
        per-task reaction is owner-scoped. Returns the number of tasks parked.
        """
        reacted = 0
        for job in dead_letter_queue.dead_letters(limit=limit):
            if job.type != TASK_LEG_JOB_TYPE:
                continue
            task_id = str(job.payload.get("task_id", ""))
            if not task_id:
                continue
            cause = job.last_error or "leg failed after retries"
            reacted_to = self.react_to_dead_leg(
                job.owner_id, task_id, cause, now=now, job_id=job.id
            )
            if reacted_to is not None:
                reacted += 1
        return reacted

    def cancel(self, owner_id: str, task_id: str, *, now: datetime) -> CancellationSummary:
        """User-initiated cancel → a clean terminal state + an honest where-things-stood.

        The latest checkpoint is the durable where-it-stood (finalised at the prior leg end);
        the task lands ``cancelled``. A leg in flight stops at its next step boundary and its
        append no-ops against the now-terminal task (cancel wins; no corruption). The
        cooperative mid-leg trip is ``_ControlledRunner`` (D-W1-21), which reads this task row
        at every boundary, so it works whichever process pressed cancel. The executor's
        ``external_cancel`` seam carries the OTHER stop, the deploy drain (R9-129), which no
        user presses and which no durable row could carry.
        """
        task = self._tasks.get(owner_id, task_id)
        summary = build_cancellation_summary(
            task, self._latest_checkpoint(owner_id, task_id), now=now
        )
        self._tasks.cancel(owner_id, task_id, now=now)
        _log.info("task cancelled", task_id=task_id)
        self._signal(owner_id, task_id, TaskState.CANCELLED.value)  # terminal — A11 ping
        return summary

    def _record_obstacle(
        self, owner_id: str, task: Task, blocked_on: str | None, *, now: datetime
    ) -> None:
        """Append a checkpoint whose only news is the obstacle (R9-163).

        A park is the one moment a task learns something that is not progress: it cannot go
        on, and the reason is worth exactly one sentence. The checkpoint chain is the only
        durable per-task record with a reader on every surface, so the obstacle is recorded
        as a checkpoint carrying the prior state forward unchanged plus ``blocked_on``.

        Two things follow from that, both wanted. The obstacle is at the HEAD, which is what
        the task list, the task page and the grounded introspection read. And it CLEARS
        itself: the next leg to run writes an ordinary checkpoint with no ``blocked_on``, so
        a task that got moving again stops being described as stuck without anyone
        remembering to erase anything.

        Used by :meth:`park_at_bound`, and by the APPROVAL gate when the gated leg's own
        checkpoint, which names the obstacle itself (R9-419), was refused; see
        :meth:`react_to_dead_leg` for why the stuck park does not call it: advancing the head
        there breaks the revival sweep's correlation between a task and the job that died on
        it. Both callers are safe because no dead job exists at that head (the job doing the
        park succeeds). For the gate, moving the head is also what the approval resolver's
        own resolution checkpoint already does one step later.

        Best-effort. A task that parked is parked; failing the park because a context write
        failed would trade the durable state change for an explanatory line.
        """
        if blocked_on is None or self._checkpoints is None:
            return
        try:
            prior = self._checkpoints.get_latest(owner_id, task.id)
            seq = task.next_checkpoint_seq
            self._checkpoints.append(
                task,
                TaskCheckpoint(
                    task_id=task.id,
                    leg_id=checkpoint_id(task.id, CheckpointKind.BLOCKED, seq),
                    checkpoint_seq=seq,
                    progress_conclusions=prior.progress_conclusions if prior is not None else (),
                    decisions=prior.decisions if prior is not None else (),
                    lessons=prior.lessons if prior is not None else (),
                    queries_run=prior.queries_run if prior is not None else (),
                    sources_seen=prior.sources_seen if prior is not None else (),
                    current_plan=prior.current_plan if prior is not None else (),
                    next_step=prior.next_step if prior is not None else "",
                    open_questions=prior.open_questions if prior is not None else (),
                    artifact_pointers=prior.artifact_pointers if prior is not None else (),
                    event_log_cursor=prior.event_log_cursor if prior is not None else None,
                    blocked_on=blocked_on,
                    updated_at=now,
                ),
                spend={},
                now=now,
            )
        except Exception as exc:  # noqa: BLE001 — the park is the floor; the reason is extra
            _log.warning(
                "could not record the obstacle task_id={tid}: {err}", tid=task.id, err=str(exc)
            )

    def _latest_checkpoint(self, owner_id: str, task_id: str) -> TaskCheckpoint | None:
        return (
            self._checkpoints.get_latest(owner_id, task_id)
            if self._checkpoints is not None
            else None
        )

    def _enqueue_next(
        self,
        owner_id: str,
        task_id: str,
        predecessor: int | None,
        fire_time: datetime,
        event: EventFire | None,
    ) -> None:
        """Enqueue the next leg (immediate if ``fire_time`` is now; scheduled if future)."""
        trigger = event or ScheduledFire(schedule_id=f"self:{task_id}", fire_time=fire_time)
        enqueue_task_leg(
            self._queue,
            owner_id=owner_id,
            task_id=task_id,
            predecessor_seq=predecessor,
            trigger=trigger,
            scheduled_at=fire_time,
        )
