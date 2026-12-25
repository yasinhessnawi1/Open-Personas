"""The text an image provider gets, written and checked in one place (R9-396).

Every image request passes :func:`final_prompt` before anything is charged or sent: the HTTP
route, the chat ``generate_image`` tool, and a persona's picture in the request path and in its
job. The content check (:mod:`persona.imagegen.safety`) reads the final text, so what was
checked is what is sent.
"""

from __future__ import annotations

from persona.imagegen._merge import merge_visual_style
from persona.imagegen.errors import ContentRejectedError
from persona.imagegen.safety import hash_prompt_for_audit, is_hard_line_violation

__all__ = ["final_prompt"]


def final_prompt(prompt: str, visual_style: str | None = None) -> str:
    """``prompt`` with the persona's ``visual_style`` merged in, once the content check passed it.

    Args:
        prompt: What the caller asks for.
        visual_style: The persona's ``identity.visual_style``, merged per D-15-4. ``None`` when
            it has none, or when ``prompt`` holds it already, as a crafted avatar prompt does.

    Returns:
        The text to hand to :meth:`persona.imagegen.protocol.ImageBackend.generate`, unchanged.

    Raises:
        ContentRejectedError: The check refused the text. ``context`` has
            ``reason="hard_line"``, the ``category`` and the ``prompt_sha256`` of the text, for
            the caller's audit; never the text itself.
    """
    text = merge_visual_style(prompt, visual_style)
    triggered, category = is_hard_line_violation(text)
    if triggered:
        raise ContentRejectedError(
            "image prompt refused by the content check",
            context={
                "reason": "hard_line",
                "category": category or "",
                "prompt_sha256": hash_prompt_for_audit(text),
            },
        )
    return text
