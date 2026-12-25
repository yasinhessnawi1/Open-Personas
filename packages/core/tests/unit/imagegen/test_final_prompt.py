"""R9-396: the one function that writes and checks the text of an image request.

That every way to ask for a picture goes through it is tested in the api, where those ways
meet (``test_content_check_every_way.py``).
"""

from __future__ import annotations

import pytest
from persona.imagegen import ContentRejectedError, final_prompt, hash_prompt_for_audit

_REQUEST = "a lighthouse at dusk"


def test_the_style_is_merged_into_the_text() -> None:
    assert final_prompt(_REQUEST, "watercolour") == f"{_REQUEST}, in the style of watercolour"


@pytest.mark.parametrize("style", [None, "", "  "])
def test_without_a_style_the_text_is_returned_as_it_came(style: str | None) -> None:
    assert final_prompt(f"{_REQUEST}. ", style) == f"{_REQUEST}. "


@pytest.mark.parametrize("part", ["request", "style"])
def test_a_refusal_carries_the_hash_of_the_checked_text_and_quotes_nothing(part: str) -> None:
    # Built in the body, as test_tool.py does, so no standalone literal is committed.
    trigger = " ".join(["a", "nude", "child"])
    prompt, style, checked = {
        "request": (trigger, None, trigger),
        "style": (_REQUEST, trigger, f"{_REQUEST}, in the style of {trigger}"),
    }[part]

    with pytest.raises(ContentRejectedError) as refusal:
        final_prompt(prompt, style)

    assert refusal.value.context == {
        "reason": "hard_line",
        "category": "c1",
        "prompt_sha256": hash_prompt_for_audit(checked),
    }
    assert "child" not in str(refusal.value)
