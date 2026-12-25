"""Reading one section of an active skill, shared by the chat and agentic loops (Spec S4).

Both loops intercept ``use_skill`` and differ only in where the text goes. What decides
whether it goes there is here: is it loaded already, is it the text that was approved, and
does it fit the total budget. The caller has checked consent, and wraps ``content`` in the
subordination guard as it does for the skill's own body.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

from persona.errors import SkillSectionError
from persona.skills import count_tokens
from persona.skills.composition import SKILL_TOTAL_TOKEN_BUDGET, AdmissionResult

if TYPE_CHECKING:
    from collections.abc import Callable

    from persona.schema.skills import SkillSection, SkillSpec
    from persona.skills import SkillInjector
    from persona.skills.composition import SkillCompositionState

__all__ = ["LoadedSkillText", "SectionRead", "find_section", "read_skill_section"]


class LoadedSkillText(NamedTuple):
    """A front page or a section that a long run put in its context, and what it was debited.

    ``message`` is the whole message that carries it. Its nonce makes it unique, so the text
    is in the context exactly as long as the message is.
    """

    message: str
    skill: str
    tokens: int
    is_section: bool


class SectionRead(NamedTuple):
    """The outcome: ``content`` to inject, or a ``message`` for the model saying why not.

    ``refusal`` is the audit state when the file was not the one approved, which is a
    security signal; a section that is loaded already or does not fit is not one.
    """

    content: str | None = None
    tokens: int = 0
    message: str | None = None
    refusal: str | None = None


def find_section(spec: SkillSpec, name: str) -> SkillSection | None:
    """The section's record on ``spec``, for the audit trail."""
    return next((s for s in spec.sections if s.name == name), None)


def read_skill_section(
    spec: SkillSpec,
    name: str,
    *,
    injector: SkillInjector,
    state: SkillCompositionState,
    is_loaded: Callable[[str], bool],
) -> SectionRead:
    """Read section ``name`` of ``spec`` and debit it from the total skill budget.

    ``is_loaded`` says whether a text is in the prompt now. The loops ask the prompt rather
    than remember, because a long run's compaction can drop a section. The run then gives its
    tokens back to ``state``, and it may be read again.
    """
    try:
        content = f"Section {name} of skill {spec.name}:\n\n{injector.inject_section(spec, name)}"
    except SkillSectionError:
        return SectionRead(
            message=(
                f"Section '{name}' of skill '{spec.name}' is not available: its file is "
                "missing or is not the one that was approved. Continue with the skill's own "
                "instructions."
            ),
            refusal="refused_section_unverified",
        )
    if is_loaded(content):
        return SectionRead(
            message=f"Section '{name}' of skill '{spec.name}' is already loaded above."
        )
    tokens = count_tokens(content)
    left = state.total_remaining()
    if state.admit_section(content_tokens=tokens) is AdmissionResult.SKIPPED_BUDGET:
        return SectionRead(
            message=(
                f"Section '{name}' of skill '{spec.name}' was not loaded: it is {tokens} "
                f"tokens and {left} of the {SKILL_TOTAL_TOKEN_BUDGET} for skills are left. "
                "Continue with the instructions already loaded."
            )
        )
    return SectionRead(content=content, tokens=tokens)
