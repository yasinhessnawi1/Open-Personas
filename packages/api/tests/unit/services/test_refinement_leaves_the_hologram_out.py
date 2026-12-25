"""The refinement prompt does not carry the hologram (Spec HG0)."""

from __future__ import annotations

import pytest
import yaml
from persona_api.services.authoring_prompt import build_refinement_prompt
from persona_api.services.hologram_design_service import EXAMPLES

_HEAD = "Here is the current persona:\n\n"
_IDENTITY = {"name": "Åse", "role": "keeper", "background": "Collects old holograms."}


def _sent(draft: str) -> str:
    messages = build_refinement_prompt(draft, "q", "a", [], [])
    (content,) = [m.content for m in messages if m.content.startswith(_HEAD)]
    return content.removeprefix(_HEAD)


def test_only_the_hologram_is_left_out() -> None:
    hologram = {"figure": "made", "design": EXAMPLES[0]}
    draft = {
        "schema_version": "1.0",
        "identity": {**_IDENTITY, "hologram": hologram},
        "tools": ["web_search"],
    }
    sent = _sent(yaml.safe_dump(draft, sort_keys=False, allow_unicode=True))
    assert yaml.safe_load(sent) == {**draft, "identity": _IDENTITY}
    assert "lathe" not in sent


@pytest.mark.parametrize(
    "draft",
    [
        "identity:\n  name: A  # a comment\n",
        yaml.safe_dump({"identity": _IDENTITY}),
        "identity: [hologram",
        "hologram",
        "- hologram",
    ],
)
def test_any_other_draft_is_sent_as_it_is(draft: str) -> None:
    assert _sent(draft) == draft
