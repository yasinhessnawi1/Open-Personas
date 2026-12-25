"""Every read shape, operation, edit, job and reply crosses JSON and comes back equal.

FV1's viewers, the web client and the document worker all read the file contract as JSON,
so each union member must serialise and parse back to the same value, discriminated
correctly, and produce a JSON Schema. A member added to a union without an example here
fails the exhaustiveness test.
"""

from __future__ import annotations

import json
import types
import typing
from typing import Any

import pytest
from persona.files import jobs, operations, reads, windows
from pydantic import BaseModel, TypeAdapter

from . import _examples as ex

UNIONS: dict[str, tuple[Any, dict[type, Any]]] = {
    "ReadWindow": (windows.ReadWindow, ex.WINDOWS),
    "FileRead": (reads.FileRead, ex.READS),
    "FileEdit": (operations.FileEdit, ex.EDITS),
    "TextOperation": (operations.TextOperation, ex.OPERATIONS),
    "CsvOperation": (operations.CsvOperation, ex.OPERATIONS),
    "JsonOperation": (operations.JsonOperation, ex.OPERATIONS),
    "XlsxOperation": (operations.XlsxOperation, ex.OPERATIONS),
    "DocxOperation": (operations.DocxOperation, ex.OPERATIONS),
    "PptxOperation": (operations.PptxOperation, ex.OPERATIONS),
    "PdfOperation": (operations.PdfOperation, ex.OPERATIONS),
    "WorkerJob": (jobs.WorkerJob, ex.JOBS),
    "WorkerReply": (jobs.WorkerReply, ex.REPLIES),
}


def _members(annotation: Any) -> list[type]:  # noqa: ANN401
    """The model classes of a (possibly nested, possibly annotated) union."""
    if typing.get_origin(annotation) is typing.Annotated:
        return _members(typing.get_args(annotation)[0])
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        found: list[type] = []
        for arg in typing.get_args(annotation):
            found += _members(arg)
        return found
    return [annotation]


@pytest.mark.parametrize("name", sorted(UNIONS))
def test_every_member_of_the_union_has_an_example(name: str) -> None:
    union, examples = UNIONS[name]
    missing = [m.__name__ for m in _members(union) if m not in examples]
    assert missing == [], f"{name} members without an example: {missing}"


def _cases() -> list[tuple[str, Any, Any]]:
    cases = []
    for name, (union, examples) in sorted(UNIONS.items()):
        for member in _members(union):
            cases.append((f"{name}.{member.__name__}", union, examples[member]))
    return cases


@pytest.mark.parametrize(("label", "union", "value"), _cases(), ids=[c[0] for c in _cases()])
def test_it_crosses_json_and_comes_back_equal(label: str, union: Any, value: BaseModel) -> None:  # noqa: ANN401, ARG001
    adapter: TypeAdapter[Any] = TypeAdapter(union)
    text = value.model_dump_json()
    back = adapter.validate_json(text)
    assert type(back) is type(value)
    assert back == value
    # and from plain JSON data, as a client that never saw these classes would send it
    assert adapter.validate_python(json.loads(text)) == value


@pytest.mark.parametrize("value", ex.IDENTITY, ids=lambda v: type(v).__name__)
def test_identity_shapes_cross_json(value: BaseModel) -> None:
    back = type(value).model_validate_json(value.model_dump_json())
    assert back == value


def test_the_render_crosses_json() -> None:
    back = reads.RenderedText.model_validate_json(ex.RENDERED.model_dump_json())
    assert back == ex.RENDERED


@pytest.mark.parametrize("name", sorted(UNIONS))
def test_every_union_has_a_json_schema(name: str) -> None:
    union, _ = UNIONS[name]
    schema = TypeAdapter(union).json_schema()
    assert schema.get("discriminator") or schema.get("oneOf") or schema.get("$ref")


def test_a_client_payload_parses_without_the_classes() -> None:
    """What FV1 or the web would POST for an xlsx edit, written by hand."""
    payload = {
        "kind": "xlsx",
        "base_version": 4,
        "operations": [
            {"op": "set_cells", "sheet": "Q3", "cells": [{"ref": "B2", "value": 1300}]},
            {"op": "add_sheet", "name": "Q4"},
        ],
    }
    edit = TypeAdapter(operations.FileEdit).validate_python(payload)
    assert isinstance(edit, operations.XlsxEdit)
    assert isinstance(edit.operations[0], operations.SetCells)
    assert edit.operations[0].cells[0].value == 1300
