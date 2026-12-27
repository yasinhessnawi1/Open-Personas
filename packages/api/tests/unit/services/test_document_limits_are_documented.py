"""The document limits a self-hoster reads are the ones the code uses.

A machine is sized from ``.env.example`` and the README: a wrong worker count is a wrong
amount of memory, and a wrong wait a proxy that closes uploads.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from persona.documents.ingest import MAX_DOCUMENT_TOKENS
from persona.documents.parsers import MAX_DOCUMENT_SECTIONS
from persona_api.document_worker import admission, pool
from persona_api.routes import uploads
from persona_api.services import document_index

_ROOT = Path(__file__).resolve().parents[5]


def _text(name: str) -> str:
    return " ".join((_ROOT / name).read_text(encoding="utf-8").replace("\n#", "\n").split())


@pytest.mark.parametrize(
    ("variable", "default"),
    [
        (pool.WORKERS_ENV_VAR, pool.DEFAULT_WORKERS),
        (pool.UPLOAD_WAIT_ENV_VAR, pool.UPLOAD_WAIT_SECONDS),
        (document_index.INDEX_DUTY_CYCLE_ENV_VAR, document_index.INDEX_DUTY_CYCLE),
    ],
)
def test_the_example_shows_each_default(variable: str, default: float) -> None:
    example = (_ROOT / ".env.example").read_text(encoding="utf-8")
    shown = re.findall(rf"^# {variable}=(\S+)$", example, re.M)
    assert [float(value) for value in shown] == [default]


def test_the_example_and_the_readme_give_the_limits_of_one_read() -> None:
    example, readme = _text(".env.example"), _text("README.md")
    cpu, wall = pool.CPU_SECONDS, int(pool.DEADLINE_SECONDS)
    wait = int(pool.UPLOAD_WAIT_SECONDS)
    assert f"{cpu} s of CPU and a {wall} s wall-clock kill" in example
    assert f"up to about {wait + wall} s" in example
    assert f"| {wall} s wall-clock kill |" in readme
    assert f"| {cpu} s CPU limit per file |" in readme
    assert f"(default {pool.DEFAULT_WORKERS}; each worker" in readme
    assert f"for at most {wait} s (`{pool.UPLOAD_WAIT_ENV_VAR}`" in readme


def test_the_readme_gives_the_limits_of_one_person_and_one_document() -> None:
    readme = _text("README.md")
    assert f"wait up to {int(admission.TURN_WAIT_SECONDS)} s for their turn" in readme
    assert f"{int(admission.WORKER_SECONDS_BUDGET)} s of worker time" in readme
    assert f"go silent for {int(uploads.MAX_UPLOAD_GAP_SECONDS)} s" in readme
    assert f"({MAX_DOCUMENT_TOKENS:,} tokens)" in readme
    assert f"{MAX_DOCUMENT_SECTIONS:,} sections" in readme
