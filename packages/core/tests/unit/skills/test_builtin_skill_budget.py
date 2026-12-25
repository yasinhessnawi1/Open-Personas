"""Every built-in skill fits the budget the injector will give it (R9-152, spec S4 T6).

The injector cuts an over-budget skill at injection time, which no author sees. This test
moves that discovery to authoring: a built-in skill that grows past its injection budget
fails here, in CI, before it ships. Its detail belongs in ``sections/``.
"""

from __future__ import annotations

from persona.skills import BUILTIN_ROOT, SkillScanner
from persona.skills.budget_check import injection_token_count, over_injection_budget
from persona.skills.injector import skill_budget


def test_no_builtin_skill_is_over_its_injection_budget() -> None:
    names = sorted(d.name for d in BUILTIN_ROOT.iterdir() if (d / "SKILL.md").is_file())
    specs = SkillScanner([BUILTIN_ROOT]).scan(names)
    assert specs
    assert sorted(s.name for s in specs) == names, "every built-in skill must scan"
    over = {
        s.name: f"{injection_token_count(s)} tokens against a budget of {skill_budget(s)}"
        for s in specs
        if over_injection_budget(s)
    }
    assert over == {}, (
        "built-in skill over its injection budget; the injector would cut its tail on every "
        f"turn. Move detail into sections/: {over}"
    )
