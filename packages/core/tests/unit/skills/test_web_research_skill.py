"""The research skill's cross-leg rules reach the model (Spec W1, T11; D-W1-12).

The front page is always injected whole; a section is read only when the model asks (Spec S4).
So where a rule lives is a correctness property: a rule that always holds and sits in a
section is a rule some turns never see.

These pin that the four leg rules are on the front page, that the whole page fits the budget,
and that the frontmatter still parses after the edit.
"""

from __future__ import annotations

from persona.skills import BUILTIN_ROOT, SkillInjector, SkillScanner

_RULES = (
    "Batch",
    "Never repeat a failed call",
    "QUERIES ALREADY RUN",
    "Deliver partially, early",
)


def _spec() -> object:
    [spec] = SkillScanner([BUILTIN_ROOT]).scan(["web_research"])
    return spec


def test_the_frontmatter_still_parses() -> None:
    spec = _spec()
    assert spec.name == "web_research"  # type: ignore[attr-defined]
    assert "web_search" in spec.tools_required  # type: ignore[attr-defined]
    assert spec.when_to_use  # type: ignore[attr-defined]


def test_the_cross_leg_rules_are_in_the_skill() -> None:
    content = _spec().content  # type: ignore[attr-defined]
    for rule in _RULES:
        assert rule in content, rule


def test_the_whole_front_page_fits_the_injection_budget() -> None:
    assert _spec().content_token_count <= SkillInjector.TOKEN_BUDGET  # type: ignore[attr-defined]


def test_the_rules_come_before_the_procedure() -> None:
    """Ordering is the mechanism: the procedure is what a leg does, the rules are how it
    does it across legs."""
    content = _spec().content  # type: ignore[attr-defined]
    assert content.index("Working across legs") < content.index("## Procedure")
