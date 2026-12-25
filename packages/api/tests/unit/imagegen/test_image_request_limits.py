"""R9-388: the image route takes a prompt no longer than the chat tool does.

Both read :data:`persona.imagegen.MAX_PROMPT_CHARS`. The tool's side is tested in core
(``test_tool_charge.py``); here is the request body FastAPI validates before anything runs.
"""

from __future__ import annotations

import pytest
from persona.imagegen import MAX_PROMPT_CHARS
from persona_api.routes.imagegen import ImageGenRequest
from pydantic import ValidationError


def test_the_longest_prompt_is_accepted() -> None:
    assert ImageGenRequest(prompt="x" * MAX_PROMPT_CHARS).prompt == "x" * MAX_PROMPT_CHARS


@pytest.mark.parametrize("length", [0, MAX_PROMPT_CHARS + 1])
def test_an_empty_or_too_long_prompt_is_refused(length: int) -> None:
    with pytest.raises(ValidationError) as refusal:
        ImageGenRequest(prompt="x" * length)

    assert [error["loc"] for error in refusal.value.errors()] == [("prompt",)]
