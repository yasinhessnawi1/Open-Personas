"""Every built-in skill fits the budget the injector will give it (R9-152, spec S4 T6).

The injector cuts an over-budget skill at injection time, which no author sees. This test
moves that discovery to authoring: a built-in skill that grows past its injection budget
fails here, in CI, before it ships.

``web_research`` is the one known exception. It is over budget today and spec S4 (T5)
converts it to a front page plus sub-files read on demand. The exception is checked in both
directions, so it cannot outlive its reason: once ``web_research`` fits, the test fails
until it is taken off the list.
"""

from __future__ import annotations

from persona.skills import BUILTIN_ROOT, SkillScanner
from persona.skills.budget_check import injection_token_count, over_injection_budget
from persona.skills.injector import skill_budget

# Skill name -> why it is allowed to be over budget for now. Every entry names the spec that
# removes it.
_KNOWN_OVER_BUDGET: dict[str, str] = {
    "web_research": (
        "spec S4 (T5) splits it into a front page plus sub-files; until then the injector "
        "truncates its tail"
    ),
}


def _builtin_names() -> list[str]:
    return sorted(d.name for d in BUILTIN_ROOT.iterdir() if (d / "SKILL.md").is_file())


def _over_budget_builtins() -> dict[str, str]:
    names = _builtin_names()
    specs = SkillScanner([BUILTIN_ROOT]).scan(names)
    assert sorted(s.name for s in specs) == names, "every built-in skill must scan"
    return {
        s.name: f"{injection_token_count(s)} tokens against a budget of {skill_budget(s)}"
        for s in specs
        if over_injection_budget(s)
    }


def test_every_known_exception_names_the_spec_that_removes_it() -> None:
    for name, reason in _KNOWN_OVER_BUDGET.items():
        assert "spec S4" in reason, name


def test_no_builtin_skill_is_over_its_injection_budget_beyond_the_known_exceptions() -> None:
    over = _over_budget_builtins()
    unexpected = {name: size for name, size in over.items() if name not in _KNOWN_OVER_BUDGET}
    assert unexpected == {}, (
        "built-in skill over its injection budget; the injector would cut its tail on every "
        f"turn. Shorten it or split it: {unexpected}"
    )


def test_a_known_exception_is_still_over_budget() -> None:
    over = _over_budget_builtins()
    stale = sorted(name for name in _KNOWN_OVER_BUDGET if name not in over)
    assert stale == [], (
        f"{stale} now fit their injection budget; take them off _KNOWN_OVER_BUDGET so the "
        "next regression is caught"
    )
