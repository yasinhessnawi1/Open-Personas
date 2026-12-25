"""The record speaks of edits only when the person changed something (R9-431).

The inbox sends "Approve with my changes" as a ``modify`` with the arguments on screen, also
when nothing was edited, so that a card that is out of date never runs a version nobody saw.
An unchanged one is a plain yes: the decision trail (which a reopened card reads), the status
and the task's own record must all say "approved", not "approved with your edits".
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from persona.approvals import ActionProposal, ApprovalDecision, DecisionType, ProposalStatus
from persona.tools import ActionCategory
from persona_api.approvals import ApprovalResolver, ExecutedAction, InboxDecision

if TYPE_CHECKING:
    from collections.abc import Mapping

_NOW = datetime(2026, 12, 25, 9, 0, tzinfo=UTC)
_ARGS = {"to": "landlord@example.com", "body": "Hi"}


def _decision(kind: DecisionType, edited: Mapping[str, Any] | None = None) -> ApprovalDecision:
    return ApprovalDecision(
        decision_id="dec_before",
        proposal_id="p1",
        type=kind,
        verbatim_reply="modify",
        channel="web",
        edited_arguments=edited,
        decided_at=_NOW,
    )


class _Approvals:
    """One pending proposal, with every decision and status it was given."""

    def __init__(self, earlier: list[ApprovalDecision]) -> None:
        self.decisions = list(earlier)
        self.statuses: list[ProposalStatus] = []
        self.proposal = ActionProposal(
            proposal_id="p1",
            owner_id="u1",
            task_id="t1",
            persona_id="persona_1",
            categories=frozenset({ActionCategory.COMMUNICATE_AS_USER}),
            tool_name="send_email",
            arguments=_ARGS,
            description="Email the landlord",
            created_at=_NOW,
        )

    def get_proposal(self, *_ids: str) -> ActionProposal:
        return self.proposal

    def list_decisions(self, *_ids: str) -> list[ApprovalDecision]:
        return list(self.decisions)

    def record_decision(self, _owner_id: str, decision: ApprovalDecision) -> None:
        self.decisions.append(decision)

    def transition_proposal(
        self, *_ids: str, new: ProposalStatus, **_kwargs: object
    ) -> ActionProposal:
        self.statuses.append(new)
        return self.proposal


class _Executor:
    def __init__(self) -> None:
        self.ran: list[dict[str, Any]] = []

    async def execute(self, _tool_name: str, arguments: Mapping[str, Any]) -> ExecutedAction:
        self.ran.append(dict(arguments))
        return ExecutedAction(summary="sent")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sent", "earlier", "recorded", "status", "headline"),
    [
        pytest.param(
            _ARGS, [], DecisionType.APPROVE, ProposalStatus.APPROVED, "Approved + ", id="unchanged"
        ),
        pytest.param(
            {**_ARGS, "body": "Dear landlord"},
            [],
            DecisionType.MODIFY,
            ProposalStatus.MODIFIED,
            "Approved with your edits + ",
            id="reworded",
        ),
        pytest.param(
            _ARGS,
            [_decision(DecisionType.MODIFY, _ARGS)],
            DecisionType.APPROVE,
            ProposalStatus.MODIFIED,
            "Approved with your edits + ",
            id="unchanged, but edited before",
        ),
    ],
)
async def test_only_a_real_change_is_recorded_as_an_edit(
    monkeypatch: pytest.MonkeyPatch,
    sent: dict[str, Any],
    earlier: list[ApprovalDecision],
    recorded: DecisionType,
    status: ProposalStatus,
    headline: str,
) -> None:
    approvals, executor = _Approvals(earlier), _Executor()
    resolver = ApprovalResolver(
        approvals=approvals,  # type: ignore[arg-type]
        tasks=None,  # type: ignore[arg-type]
        checkpoints=None,  # type: ignore[arg-type]
        continuation=None,  # type: ignore[arg-type]
        interpreter=None,  # type: ignore[arg-type]
        executor=executor,
        notifier=None,  # type: ignore[arg-type]
    )
    conclusions: list[str] = []
    monkeypatch.setattr(
        resolver,
        "_write_resolution_checkpoint",
        lambda _proposal, answer, **_k: conclusions.append(answer.lead) or True,
    )
    monkeypatch.setattr(resolver, "_resume_or_hold", lambda *_a, **_k: (False, ""))

    outcome = await resolver.resolve_structured(
        "u1",
        "p1",
        decision=InboxDecision.MODIFY,
        edited_arguments=sent,
        verbatim_reply="modify",
        channel="web",
        now=_NOW,
    )

    assert (outcome.outcome, outcome.executed) == (DecisionType.APPROVE, True)
    assert executor.ran == [sent]
    assert approvals.decisions[-1].type is recorded
    assert approvals.statuses == [status, ProposalStatus.CONSUMED]
    (conclusion,) = conclusions
    assert conclusion.startswith(headline)
