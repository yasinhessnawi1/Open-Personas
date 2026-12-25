"""Scan-time check of a skill against the budget the injector will apply (R9-152, spec S4 T6).

Before this, ``token_budget`` was read from front matter and compared with nothing, so a
skill over its injection budget was found only at injection time, by being truncated. The
scanner now calls :func:`warn_if_over_budget` once per skill per scan: a WARNING naming
the skill, its tokens and the budget (never body text), once per process per skill version.
The skill itself is not rejected, dropped or changed, so injection behaves exactly as before.

**One source.** The counter is :func:`persona.skills._tokens.count_tokens` and the budget is
:func:`persona.skills.injector.skill_budget` (the per-skill ``token_budget`` or
``SkillInjector.TOKEN_BUDGET``): the same two the injector uses.

**What is measured** is the body the injector can be handed. For almost every skill that is
the scanned body, whose ``content_token_count`` the scanner has already counted, so the check
adds no tokeniser work. The ``document_generation`` skill carries a fidelity fence with two
variants, and the runtime resolves it to one of them before injection (Spec P5), so the raw
body (both variants) is never what is injected. For that skill the larger variant is
measured, once per distinct body (cached), so a scan that runs on every turn does not
recount it.
"""

from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING

from persona.logging import get_logger
from persona.skills._tokens import count_tokens
from persona.skills.document_generation.fidelity import (
    is_fidelity_fenced,
    resolve_fidelity_markers,
)
from persona.skills.injector import SkillInjector, skill_budget
from persona.skills.sections import mapped_section_names

if TYPE_CHECKING:
    from persona.schema.skills import SkillSpec

__all__ = [
    "injection_token_count",
    "over_injection_budget",
    "section_problems",
    "warn_if_over_budget",
    "warn_if_sections_do_not_fit",
]

_logger = get_logger("skills.budget_check")

# (skill name, tokens, budget) already reported at WARNING by this process.
_warned_over_budget: set[tuple[str, int, int]] = set()
# (skill name, problem) already reported at WARNING by this process.
_warned_sections: set[tuple[str, str]] = set()

# Both fidelity variants: whichever a deployment resolves to must fit.
_FIDELITY_VARIANTS = (True, False)

# Distinct fenced bodies seen by one process: the builtin document skill, and a changed copy
# after an edit. Small on purpose.
_VARIANT_CACHE_SIZE = 8


def injection_token_count(skill: SkillSpec) -> int:
    """Tokens of the largest body the injector can be handed for ``skill``."""
    if not is_fidelity_fenced(skill):
        return skill.content_token_count
    return _largest_variant_tokens(skill.content)


def over_injection_budget(skill: SkillSpec) -> bool:
    """Whether the injector will summarise or truncate ``skill`` instead of injecting it whole."""
    return injection_token_count(skill) > skill_budget(skill)


def warn_if_over_budget(skill: SkillSpec) -> None:
    """Report a skill that is over its injection budget; otherwise do nothing.

    The scan runs on every loop build and every catalog request, so the WARNING is logged
    once per process for each (skill, tokens, budget); a repeat is logged at DEBUG. An
    edited skill, or a changed budget, warns again.
    """
    tokens = injection_token_count(skill)
    budget = skill_budget(skill)
    if tokens <= budget:
        return
    key = (skill.name, tokens, budget)
    log = _logger.debug if key in _warned_over_budget else _logger.warning
    _warned_over_budget.add(key)
    log(
        "skill is over its injection budget; the injector will summarise or truncate it "
        "on every activation. Shorten it, split it, or raise its token_budget.",
        skill=skill.name,
        tokens=tokens,
        budget=budget,
    )


def section_problems(skill: SkillSpec) -> list[str]:
    """What is wrong between a skill's sections and its front page, in plain words (Spec S4).

    Only what can be checked honestly: every map entry has its file, every file has its map
    entry (a model never asks for one it is not told about), and every section fits. Whether
    the front page is enough to act on without a read is the author's to judge.
    """
    mapped = mapped_section_names(skill.content)
    present = {s.name for s in skill.sections}
    return [
        *(f"the map names '{n}' but there is no such section" for n in mapped if n not in present),
        *(f"section '{n}' is not in the map" for n in sorted(present - set(mapped))),
        *(
            f"section '{s.name}' is {s.token_count} tokens and will be cut at "
            f"{SkillInjector.TOKEN_BUDGET}"
            for s in skill.sections
            if s.token_count > SkillInjector.TOKEN_BUDGET
        ),
    ]


def warn_if_sections_do_not_fit(skill: SkillSpec) -> None:
    """Report each :func:`section_problems` entry, at WARNING once per process."""
    for problem in section_problems(skill):
        key = (skill.name, problem)
        log = _logger.debug if key in _warned_sections else _logger.warning
        _warned_sections.add(key)
        log("skill sections do not fit the front page", skill=skill.name, problem=problem)


@lru_cache(maxsize=_VARIANT_CACHE_SIZE)
def _largest_variant_tokens(content: str) -> int:
    return max(
        count_tokens(resolve_fidelity_markers(content, full_fidelity=variant))
        for variant in _FIDELITY_VARIANTS
    )
