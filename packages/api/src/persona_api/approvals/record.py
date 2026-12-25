"""What an answered approval leaves in its task's notes (R9-417).

An approved action runs once, and the task only knows that it ran from its notes: the head
checkpoint. Those hold a limited number of tokens and a tool can answer with far more. The
write was then refused after the action had run, so nothing said that it ran, and the task
could come back and ask for the same action again.

So the sentence is cut to what the notes have room for. When it cannot be saved like that
either, a plain one is saved that holds nothing a person or a tool wrote. That leaves a
process that dies between running the action and writing it down:
:class:`UnrecordedApprovals` tells the task about those before its next step.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, TypeGuard

from persona.approvals import ProposalStatus
from persona.errors import TaskLegFailedError
from persona.logging import get_logger
from persona.skills import count_tokens
from persona.tasks import (
    CheckpointKind,
    TaskCheckpoint,
    checkpoint_id,
    checkpoint_kind,
    merge_artifact_pointers,
)
from persona_runtime.legs.ledger import fold_oldest

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from persona.approvals import ActionProposal
    from persona.tasks import ArtifactPointer, Task

    from persona_api.approvals.store import ApprovalStore
    from persona_api.tasks.store import CheckpointStore, TaskStore

__all__ = ["AnswerNote", "UnrecordedApprovals", "record_answer"]

_log = get_logger("api.approvals.record")

_CUT_MARK: Final = " [cut here: the rest was too long to keep]"

#: Kept free of the budget: the marker for folded findings and the spaces between entries.
_SPARE_TOKENS: Final = 20

#: No text is counted past this many characters per token. Real text has about four, and
#: counting a very long answer to learn that it is too long costs seconds.
_MAX_CHARS_PER_TOKEN: Final = 16


@dataclass(frozen=True)
class AnswerNote:
    """The sentence an answered approval adds to the task's notes.

    ``action`` is what was approved, in the words the person read; ``result`` is what the tool
    answered, or ``None`` when there is no answer to tell.
    """

    lead: str
    action: str
    tool_name: str
    result: str | None = None
    tail: str = ""

    @property
    def plain(self) -> str:
        """The shortest form, holding nothing a person or a tool wrote."""
        tail = self.tail or ". Its result could not be saved here."
        return f"{self.lead}`{self.tool_name}`{tail}"

    def within(self, tokens: int) -> str:
        """The whole sentence when ``tokens`` hold it, otherwise with its long parts cut."""
        whole = self._sentence(self.action, self.result)
        if _fits(whole, tokens):
            return whole
        left = tokens - count_tokens(self.lead + self.tail)
        if self.result is None:
            return self._sentence(_cut(self.action, left), None)
        action = _cut(self.action, left // 2)
        return self._sentence(action, _cut(self.result, left - count_tokens(action)))

    def _sentence(self, action: str, result: str | None) -> str:
        answered = "" if result is None else f" → {result}"
        return f"{self.lead}{action}{answered}{self.tail}"


def record_answer(
    tasks: TaskStore,
    checkpoints: CheckpointStore,
    proposal: ActionProposal,
    note: AnswerNote,
    *,
    now: datetime,
    produced: Sequence[ArtifactPointer] = (),
) -> bool:
    """Add ``note`` at the head of the task's notes. Never raises; False: it is not there.

    Called when the answer is already carried out, so there is nothing to refuse any more.
    Three tries, each on a fresh read: the first two say all that fits (another write can take
    the head in between, the database can fail once), the last says it plainly, for a text
    that cannot be stored at all.
    """
    written = ""
    for plain in (False, False, True):
        try:
            prior = checkpoints.get_latest(proposal.owner_id, proposal.task_id)
            if written and _is_answer(prior) and prior.progress_conclusions[-1] == written:
                return True  # it was saved, and only what came after the save failed
            task = tasks.get(proposal.owner_id, proposal.task_id)
            checkpoint = _checkpoint(
                task,
                prior,
                note,
                plain=plain,
                token_budget=checkpoints.token_budget,
                produced=produced,
                now=now,
            )
            written = checkpoint.progress_conclusions[-1]
            if checkpoints.append_applied(task, checkpoint, spend={}, now=now)[1]:
                return True
        except Exception as exc:  # noqa: BLE001 - the action ran; the caller must go on
            _log.warning(
                "an answered approval could not be saved in the task's notes ({error})",
                task_id=proposal.task_id,
                proposal_id=proposal.proposal_id,
                error=type(exc).__name__,
            )
    return False


class UnrecordedApprovals:
    """Approved actions that were started and whose outcome the task was never told.

    ``approved`` and ``modified`` last only while the action runs: as soon as the notes or the
    queued next step say what came of it, the proposal is used up. One that is still there
    when a step starts means that a process died in between, and nobody knows whether the
    action went through. A step that is not told would find no trace of it in its notes and ask
    for it again.
    """

    def __init__(
        self, *, approvals: ApprovalStore, tasks: TaskStore, checkpoints: CheckpointStore
    ) -> None:
        self._approvals = approvals
        self._tasks = tasks
        self._checkpoints = checkpoints

    def tell(self, owner_id: str, task_id: str, now: datetime) -> bool:
        """Write them into the task's notes, once each. True when the notes changed.

        Raises:
            TaskLegFailedError: Not one of them could be written. The step must not run
                without knowing, so its job is tried again later.
        """
        told = False
        for proposal, answered_at in self._approvals.list_started_for_task(owner_id, task_id):
            head = self._checkpoints.get_latest(owner_id, task_id)
            # The resolver stamps the answer and its record with one time, so a head that
            # carries it IS the record, and only using the proposal up was missed.
            if not (_is_answer(head) and head.updated_at == answered_at):
                if not record_answer(
                    self._tasks, self._checkpoints, proposal, _outcome_unknown(proposal), now=now
                ):
                    raise TaskLegFailedError(
                        "an approved action could not be written into the task's notes",
                        context={"task_id": task_id},
                    )
                told = True
            self._approvals.transition_proposal(
                owner_id,
                proposal.proposal_id,
                expected=ProposalStatus.executable(),
                new=ProposalStatus.CONSUMED,
                now=now,
            )
        return told


def _outcome_unknown(proposal: ActionProposal) -> AnswerNote:
    edited = " with your edits" if proposal.status is ProposalStatus.MODIFIED else ""
    return AnswerNote(
        lead=f"Approved{edited}, and started: ",
        action=proposal.description,
        tool_name=proposal.tool_name,
        tail=(
            ". What came of it was never recorded, so it may have been done."
            " Check before doing it again, or ask the user."
        ),
    )


def _is_answer(head: TaskCheckpoint | None) -> TypeGuard[TaskCheckpoint]:
    """Whether ``head`` is the record of an answered approval."""
    return (
        head is not None and checkpoint_kind(head.task_id, head.leg_id) is CheckpointKind.APPROVAL
    )


def _checkpoint(
    task: Task,
    prior: TaskCheckpoint | None,
    note: AnswerNote,
    *,
    plain: bool,
    token_budget: int,
    produced: Sequence[ArtifactPointer],
    now: datetime,
) -> TaskCheckpoint:
    """The task's notes with ``note`` as the newest finding, inside ``token_budget``."""
    earlier = prior.progress_conclusions if prior is not None else ()
    # Spec W1 (D-W1-16): an approval decision is not a leg and asks the world nothing, so it
    # carries everything else forward untouched. Dropping the ledgers here would make every
    # approved task re-run every search it had already run, and dropping what it learned and
    # decided would make it repeat its mistakes. Only what leaves too little room for the
    # answer goes: the ledgers first, a search can be run again.
    decisions = prior.decisions if prior is not None else ()
    lessons = prior.lessons if prior is not None else ()
    queries = prior.queries_run if prior is not None else ()
    sources = prior.sources_seen if prior is not None else ()
    learned = count_tokens(
        " ".join((*(f"{d.decision} {d.rationale}" for d in decisions), *lessons))
    )
    asked = count_tokens(" ".join((*queries, *sources)))
    most = token_budget * 3 // 5
    if learned + asked > most:
        queries, sources, asked = (), (), 0
    if learned > most:
        decisions, lessons, learned = (), (), 0
    free = token_budget - _SPARE_TOKENS - learned - asked
    if plain:
        text = note.plain
    else:
        # What the notes have left, but at least a fifth of them: then the oldest findings
        # make room. And at most half: the next step folds the oldest until the notes are at
        # 80 percent, and one that fills them would go whole, with the fact that it ran.
        left = free - count_tokens(" ".join(earlier))
        text = note.within(min(max(left, token_budget // 5), token_budget // 2))
    seq = task.next_checkpoint_seq
    return TaskCheckpoint(
        task_id=task.id,
        leg_id=checkpoint_id(task.id, CheckpointKind.APPROVAL, seq),
        checkpoint_seq=seq,
        progress_conclusions=(
            *fold_oldest(earlier, target_tokens=free - count_tokens(text), noun="findings"),
            text,
        ),
        decisions=decisions,
        lessons=lessons,
        current_plan=prior.current_plan if prior is not None else (),
        next_step=prior.next_step if prior is not None else "",
        open_questions=prior.open_questions if prior is not None else (),
        # R9-162: an approved action that wrote a file leaves the file in the pointer list,
        # not only in a sentence. A denial produces nothing, so it carries the prior pointers
        # through unchanged (the merge with an empty tuple).
        artifact_pointers=merge_artifact_pointers(
            prior.artifact_pointers if prior is not None else (), produced
        ),
        queries_run=queries,
        sources_seen=sources,
        event_log_cursor=prior.event_log_cursor if prior is not None else None,
        blocked_on=None,
        updated_at=now,
    )


def _fits(text: str, tokens: int) -> bool:
    return len(text) <= tokens * _MAX_CHARS_PER_TOKEN and count_tokens(text) <= tokens


def _cut(text: str, tokens: int) -> str:
    """``text`` when it fits, otherwise its start and a mark that says the rest is gone."""
    if _fits(text, tokens):
        return text
    kept = text[: max(tokens, 0) * 4]
    while kept and count_tokens(kept + _CUT_MARK) > tokens:
        kept = kept[: len(kept) * 4 // 5]
    return kept.rstrip() + _CUT_MARK
