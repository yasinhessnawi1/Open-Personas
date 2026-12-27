"""The permission to edit the person's uploaded files is the person's to give.

``file_edit_uploads`` in a persona's tools lets the persona change every file its owner
uploads. The models that draft, refine and recommend never see it and cannot add it: it is
left out of what they may choose from, dropped from what they answer, and kept in a refined
draft only when the person's own draft already had it.
"""

# ruff: noqa: ANN401, ARG002
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from persona.files.model import FILE_EDIT_UPLOADS_CAPABILITY as PERMISSION
from persona.tools import TOOL_CATALOG
from persona_api.services import authoring_service, catalog_service

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_IDENTITY = """\
schema_version: "1.0"
identity:
  name: Lex
  role: Editor
  background: Edits the documents people bring.
  constraints:
    - Say when you do not know.
"""
_WITH_PERMISSION = f"{_IDENTITY}tools:\n  - web_search\n  - {PERMISSION}\n"
_WITHOUT = f"{_IDENTITY}tools:\n  - web_search\n"


class _Backend:
    """Answers with the queued texts, streamed or not, and keeps the prompts it saw."""

    provider_name = "mock"
    model_name = "mock"

    def __init__(self, *texts: str) -> None:
        self._texts = list(texts)
        self.prompts: list[str] = []

    async def chat(self, messages: list[Any], **kwargs: Any) -> Any:
        self.prompts.append("\n".join(str(m.content) for m in messages))
        return SimpleNamespace(content=self._texts.pop(0))

    def chat_stream(self, messages: list[Any], **kwargs: Any) -> AsyncIterator[Any]:
        self.prompts.append("\n".join(str(m.content) for m in messages))
        text = self._texts.pop(0)

        async def _chunks() -> AsyncIterator[Any]:
            yield SimpleNamespace(delta=text, usage=None, served=None)

        return _chunks()


def _tools(draft: Any) -> list[str]:
    return list(yaml.safe_load(draft.yaml).get("tools", []))


async def _streamed(events: AsyncIterator[Any]) -> Any:
    return [payload async for kind, payload in events if kind == "draft"][-1]


# What a model may choose from.


def test_a_model_chooses_only_from_tools_that_are_a_choice() -> None:
    offered = catalog_service.authoring_tool_names()
    left_out = {entry.name for entry in TOOL_CATALOG} - set(offered)
    # The permission; two reads every persona has; and the edit that follows file_write.
    assert left_out == {PERMISSION, "file_inspect", "file_render", "file_edit"}
    assert "file_write" in offered


def test_the_person_can_still_find_the_permission_in_the_list() -> None:
    assert PERMISSION in {name for name, _ in catalog_service.list_tools()}


@pytest.mark.asyncio
async def test_neither_recommender_offers_or_accepts_the_permission() -> None:
    names = [PERMISSION, "file_edit", "web_search"]
    backend = _Backend(
        json.dumps([{"tool_name": n, "rationale": "edits", "confidence": 0.9} for n in names]),
        json.dumps([{"name": n, "rationale": "edits", "confidence": 0.9} for n in names]),
    )
    text = "an assistant that edits my documents"
    tools = await authoring_service.recommend_tools_for_persona(backend, text)  # type: ignore[arg-type]
    capabilities = await authoring_service.recommend_capabilities_for_persona(backend, text)  # type: ignore[arg-type]

    assert [r.tool_name for r in tools] == ["web_search"]
    assert [r.tool_name for r in capabilities] == ["web_search"]
    assert len(backend.prompts) == 2
    assert not any(PERMISSION in prompt for prompt in backend.prompts)


# What a draft may hold.


@pytest.mark.asyncio
async def test_a_draft_never_holds_the_permission_streamed_or_not() -> None:
    offered = catalog_service.authoring_tool_names()
    backend = _Backend(_WITH_PERMISSION, _WITH_PERMISSION)
    streamed = await _streamed(
        authoring_service.stream_authoring_draft(backend, "edits my documents", offered, [])  # type: ignore[arg-type]
    )
    blocking = await authoring_service.generate_authoring_draft(
        backend,  # type: ignore[arg-type]
        "edits my documents",
        offered,
        [],
    )
    for draft in (streamed, blocking):
        assert _tools(draft) == ["web_search"]
        assert draft.errors is None
        assert yaml.safe_load(draft.yaml)["identity"]["name"] == "Lex"
    assert not any(PERMISSION in prompt for prompt in backend.prompts)


@pytest.mark.asyncio
async def test_a_repaired_draft_never_holds_it_either() -> None:
    invalid = _WITH_PERMISSION + "hobbies:\n  - chess\n"
    draft = await _streamed(
        authoring_service.stream_authoring_draft(_Backend(invalid, invalid), "x", [], [])  # type: ignore[arg-type]
    )
    assert draft.errors, "precondition: the second answer is invalid too"
    assert PERMISSION not in draft.yaml


@pytest.mark.asyncio
async def test_a_draft_that_is_not_yaml_does_not_carry_it_to_the_form() -> None:
    broken = _WITH_PERMISSION + "identity: [unclosed\n"
    draft = await _streamed(
        authoring_service.stream_authoring_draft(_Backend(broken, broken), "x", [], [])  # type: ignore[arg-type]
    )
    assert draft.errors, "precondition: it does not parse"
    assert PERMISSION not in draft.yaml


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("current", "expected"),
    [(_WITHOUT, ["web_search"]), (_WITH_PERMISSION, ["web_search", PERMISSION])],
)
async def test_a_refinement_keeps_the_permission_only_if_the_person_had_given_it(
    current: str, expected: list[str]
) -> None:
    backend = _Backend(_WITH_PERMISSION, _WITH_PERMISSION)
    streamed = await _streamed(
        authoring_service.stream_refine_authoring_draft(
            backend,  # type: ignore[arg-type]
            current,
            "Which files?",
            "All of them.",
            [],
            [],
        )
    )
    blocking = await authoring_service.refine_authoring_draft(
        backend,  # type: ignore[arg-type]
        current,
        "Which files?",
        "All of them.",
        [],
        [],
    )
    assert _tools(streamed) == expected
    assert _tools(blocking) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("current", [_WITH_PERMISSION, _WITHOUT])
@pytest.mark.parametrize("answer", [_WITHOUT, _IDENTITY, f"{_IDENTITY}tools:\n"])
async def test_a_refinement_that_leaves_the_permission_out_does_not_take_it_away(
    current: str, answer: str
) -> None:
    """The model is told to use only the names it is offered, and this one is not offered."""
    had = PERMISSION in current
    asked = ("Which files?", "All of them.", ["web_search"], [])
    backend = _Backend(answer, answer, answer, answer)
    streamed = await _streamed(
        authoring_service.stream_refine_authoring_draft(backend, current, *asked)  # type: ignore[arg-type]
    )
    blocking = await authoring_service.refine_authoring_draft(backend, current, *asked)  # type: ignore[arg-type]
    own = ["web_search"] if answer == _WITHOUT else []
    for draft in (streamed, blocking):
        assert (yaml.safe_load(draft.yaml).get("tools") or []) == [*own, *([PERMISSION] * had)]
        assert yaml.safe_load(draft.yaml)["identity"]["name"] == "Lex"
        if had:
            assert draft.errors is None


def test_a_draft_without_the_permission_keeps_its_text_as_written() -> None:
    text = _WITHOUT + "# a note\n"
    draft, _ = authoring_service._finalize_text(text)  # noqa: SLF001
    assert draft.yaml.strip() == text.strip()
