"""Scan-time check of a skill against the budget the injector will apply (R9-152, spec S4 T6).

Before this, ``token_budget`` was read from front matter and compared with nothing, so a
skill over its injection budget was found only at injection time, by being truncated. The
scanner now calls :func:`warn_if_over_budget` once per skill per scan: one WARNING naming
the skill, its tokens and the budget (never body text). The skill itself is not rejected,
dropped or changed, so injection behaves exactly as before.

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
from persona.skills.injector import skill_budget

if TYPE_CHECKING:
    from persona.schema.skills import SkillSpec

__all__ = ["injection_token_count", "over_injection_budget", "warn_if_over_budget"]

_logger = get_logger("skills.budget_check")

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
    """Log one WARNING when ``skill`` is over its injection budget; otherwise do nothing."""
    tokens = injection_token_count(skill)
    budget = skill_budget(skill)
    if tokens <= budget:
        return
    _logger.warning(
        "skill is over its injection budget; the injector will summarise or truncate it "
        "on every activation. Shorten it, split it, or raise its token_budget.",
        skill=skill.name,
        tokens=tokens,
        budget=budget,
    )


@lru_cache(maxsize=_VARIANT_CACHE_SIZE)
def _largest_variant_tokens(content: str) -> int:
    return max(
        count_tokens(resolve_fidelity_markers(content, full_fidelity=variant))
        for variant in _FIDELITY_VARIANTS
    )
