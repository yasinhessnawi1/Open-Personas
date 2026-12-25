"""Keeping a long run's per-step cost flat (Spec W1, T10; D-W1-13).

Every tool result a run collects is carried into every later step. A six-search leg pays for
the first search's output six times, and the bill grows quadratically while the model's answer
does not improve: it needed that 4,000-character fetch on the step it arrived, and needs a line
about it thereafter.

When this was ruled, the :class:`~persona_runtime.agentic.compactor.StepHistoryCompactor`
did not help here: it was meant to key off the model's window, and a 200-second leg measured
24.5k tokens per step against a 128k window. Cost, not the window, was the binding constraint.

So this prunes on cost. Once a step's context crosses a ceiling, tool results older than the
most recent steps are cut to a bounded head with a marker saying what happened. The ceiling:

- **By default it follows the compaction budget (R9-335).** The loop passes the budget its
  compactor sizes from (half the model window since R9-335, so compaction starts at 40% of
  it), and the ceiling IS that budget. A paid eval found the old fixed 12,000 ceiling
  firing before compaction once the budget passed about 15k, keeping a 400-character head
  of results the model still needed; following the budget means pruning never trims before
  compaction would fire. In this mode the per-step cost bound is the compaction budget
  itself, and the pruner is a BACKSTOP for the steps where compaction does not run: a step
  whose compaction summary failed (the loop then passes the compaction trigger as
  ``at_most``, so the context still shrinks), a cancelling step, or a context compaction
  could not bring under the budget.
- **A fixed number is one env var away** and wins over the budget, whatever it is. That is
  the D-W1-13 per-step cost bound. Below the compaction trigger it pre-empts compaction (the
  failure mode the eval measured), which is logged once per process.
- **Zero disables it**, which is the whole rollback, also after a failed compaction.
- **A pruner asked without a budget** (no loop around it) falls back to the ruled
  :data:`DEFAULT_COST_CEILING_TOKENS`.

What is never touched: the first message (the persona block and the task, the run's floor),
anything that is not a tool result, and everything from the last two STEPS, which the model
either has not been sent yet or has seen exactly once.

Steps, not messages (D-W1-41). A step is one model call and every tool call it asked for, so
a step that batches six lookups is six or seven messages, and a tail measured in messages
would cut the oldest results of a step the model has not been sent yet. D-W1-13 rejected
truncating at dispatch for exactly that reason: the model needs a result whole on the step it
arrives, and T11 asks it to batch independent lookups. The loop knows where each step's
messages begin and passes the boundary in; nothing here infers it.

A marker is left in place of what was cut, because a silently shortened result reads to the
model as the whole truth, and it would then reason from a fragment believing it had the rest.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from persona.logging import get_logger
from persona.skills import count_tokens

if TYPE_CHECKING:
    from collections.abc import Sequence

    from persona.schema.conversation import ConversationMessage

__all__ = [
    "DEFAULT_COST_CEILING_TOKENS",
    "PROTECTED_STEPS",
    "PRUNED_MARKER",
    "ToolResultPruner",
]

#: The per-step context size above which pruning fires, in tokens, when no compaction budget
#: is passed to follow (D-W1-13). Not a model limit: a cost limit, chosen so an ordinary leg
#: never trips it and a runaway one stops compounding. The loop always passes its budget,
#: so in a run the default ceiling is that budget instead (R9-335).
DEFAULT_COST_CEILING_TOKENS: Final = 12_000

#: How much of a pruned tool result survives, in characters. Enough to keep what the result WAS
#: (the query, the first hit, the shape of the answer) and let the model decide whether to look
#: again, without carrying the body forever.
DEFAULT_HEAD_CHARS: Final = 400

#: How many whole steps at the tail are off limits (D-W1-41). Two: the step that just ran,
#: whose results the model has not been sent yet, and the one before it, which it has seen
#: exactly once. The loop counts the steps; this is the number it counts to.
PROTECTED_STEPS: Final = 2

#: What replaces the body of a pruned result. It says the content was cut and that asking again
#: is possible, so the model never treats a fragment as the whole answer.
PRUNED_MARKER: Final = (
    "[earlier tool output trimmed to keep this run affordable. "
    "Call the tool again if you need the rest.]"
)

_logger = get_logger("agentic.pruner")

#: Whether the pre-emption warning has been logged, so it is logged once per process.
_warned_preempting: set[bool] = set()


def _reset_warnings() -> None:
    """Forget what has been logged (tests)."""
    _warned_preempting.clear()


class ToolResultPruner:
    """Trims old tool results once a step's context gets expensive (D-W1-13).

    Args:
        ceiling_tokens: Prune when the context exceeds this. ``None`` (the default) follows
            the compaction budget the caller passes (R9-335). ``0`` (or below) disables
            pruning entirely. A positive number is a fixed ceiling, whatever the budget.
        head_chars: How much of each pruned result is kept.
    """

    def __init__(
        self,
        *,
        ceiling_tokens: int | None = None,
        head_chars: int = DEFAULT_HEAD_CHARS,
    ) -> None:
        self._ceiling = None if ceiling_tokens is None else max(0, ceiling_tokens)
        self._head = max(0, head_chars)

    def ceiling(self, budget: int | None = None, *, at_most: int | None = None) -> int:
        """The ceiling in force: the fixed one if set, else ``budget``, else the ruled default.

        Args:
            budget: The compaction budget the loop is compacting against this step.
            at_most: A lower cap for this step only: the compaction trigger, passed when the
                step's compaction failed so the context still shrinks. A disabled pruner
                (``0``) stays disabled.
        """
        if self._ceiling is not None:
            base = self._ceiling
        else:
            base = DEFAULT_COST_CEILING_TOKENS if budget is None else budget
        if base <= 0 or at_most is None:
            return base
        return min(base, at_most)

    def should_prune(
        self,
        context: Sequence[ConversationMessage],
        *,
        budget: int | None = None,
        at_most: int | None = None,
    ) -> bool:
        """Is this context expensive enough to be worth trimming?

        Args:
            context: The run's working context.
            budget: The compaction budget to follow when no fixed ceiling is set.
            at_most: This step's lower cap (see :meth:`ceiling`).
        """
        ceiling = self.ceiling(budget, at_most=at_most)
        if ceiling <= 0:
            return False
        return self.size(context) > ceiling

    def warn_if_preempting(self, trigger: int) -> None:
        """Log once per process when a fixed ceiling sits below the compaction trigger.

        Pruning then trims before compaction ever fires, which is the failure mode the
        R9-335 eval measured. Following the budget (the default) never does this.

        Args:
            trigger: The context size above which the loop's compaction fires this step.
        """
        fixed = self._ceiling
        if fixed is None or fixed <= 0 or fixed >= trigger or _warned_preempting:
            return
        _warned_preempting.add(True)
        _logger.warning(
            "fixed agentic pruning ceiling {ceiling} is below the compaction trigger "
            "{trigger}; pruning pre-empts compaction and trims tool results the run may "
            "still need. Unset PERSONA_API_AGENTIC_CONTEXT_COST_CEILING_TOKENS to follow "
            "the compaction budget",
            ceiling=fixed,
            trigger=trigger,
        )

    @staticmethod
    def size(context: Sequence[ConversationMessage]) -> int:
        """The token cost of sending this context once.

        Counted over the same rendering the loop and the compactor use, so the ceiling means
        the same thing everywhere, and a multimodal block counts as the text it prints as.
        """
        return count_tokens("\n".join(f"{message.role}: {message.content}" for message in context))

    def prune(
        self,
        context: list[ConversationMessage],
        *,
        protect_from: int,
        budget: int | None = None,
        at_most: int | None = None,
    ) -> list[ConversationMessage]:
        """Return the context with old tool results trimmed, or unchanged if under the ceiling.

        Args:
            context: The run's working context.
            protect_from: Index where the last two steps begin. Nothing from there on is
                touched, whatever it is, because the model has not finished reading it.
                Required, and required from the CALLER: the loop knows where a step starts
                and this class would have to guess (D-W1-41).
            budget: The compaction budget to follow when no fixed ceiling is set.
            at_most: This step's lower cap (see :meth:`ceiling`).

        Idempotent: an already-pruned result carries the marker and is left alone, so repeated
        passes over a long run neither re-trim nor stack markers.
        """
        if not self.should_prune(context, budget=budget, at_most=at_most):
            return context
        limit = max(1, protect_from)
        pruned: list[ConversationMessage] = []
        for index, message in enumerate(context):
            if index == 0 or index >= limit or not self._is_prunable(message):
                pruned.append(message)
                continue
            pruned.append(message.model_copy(update={"content": self._trim(str(message.content))}))
        return pruned

    @staticmethod
    def _is_tool_result(message: ConversationMessage) -> bool:
        """Is this message a tool's output, in either shape the formatter produces?

        A native provider carries results as ``role="tool"``. A provider without native tool
        calling cannot (an orphaned tool message is illegal there, R9-068), so the same result
        arrives as ordinary conversation text and is marked in the metadata instead. Pruning
        only the first shape would leave every non-native run paying full price forever.
        """
        if message.role == "tool":
            return True
        return message.role == "user" and "tool_name" in message.metadata

    def _is_prunable(self, message: ConversationMessage) -> bool:
        """A tool result, long enough to be worth cutting, and not already cut."""
        if not self._is_tool_result(message):
            return False
        if not isinstance(message.content, str):
            return False  # multimodal blocks are not text to trim
        if PRUNED_MARKER in message.content:
            return False
        return len(message.content) > self._head

    def _trim(self, content: str) -> str:
        return f"{content[: self._head].rstrip()}\n{PRUNED_MARKER}"
