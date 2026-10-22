"""Review B: one spelling per workspace ref (B-H3), and the paths only file_edit changes (B-H1)."""

from __future__ import annotations

import pytest
from persona.files.paths import (
    PROTECTED_PATH_SENTENCE,
    NonCanonicalRefError,
    canonical_ref,
    protected_path_reason,
)

_HASH = "0123456789abcdef0123456789abcdef"


@pytest.mark.parametrize(
    "ref",
    [
        "uploads/report.txt",
        f"files/{_HASH}/report.docx",
        "conversations/conv_1/documents/notes-ab12.txt",
        "charts/plot.png",
        "a name with spaces.txt",
        "uploads/r%C3%A9sum%C3%A9.pdf",  # a percent sign naming no dot, slash or backslash
        "...hidden",
        "a..b/c.d",
    ],
)
def test_a_canonical_ref_is_returned_as_is(ref: str) -> None:
    assert canonical_ref(ref) == ref


@pytest.mark.parametrize(
    ("ref", "reason"),
    [
        ("", "empty"),
        ("a" * 1025, "too_long"),
        ("files/x\x00/a.txt", "control_character"),
        ("files/x/a\n.txt", "control_character"),
        ("files/x/a\x7f.txt", "control_character"),
        ("files\\x\\a.txt", "backslash"),
        ("files/%2E/x/a.txt", "percent_encoded"),
        ("files/%2e%2e/x/a.txt", "percent_encoded"),
        ("files%2Fx%2Fa.txt", "percent_encoded"),
        ("files/x%5ca.txt", "percent_encoded"),
        ("files//x/a.txt", "segment"),
        ("files/x/a.txt/", "segment"),
        ("/files/x/a.txt", "segment"),
        ("./files/x/a.txt", "segment"),
        ("files/./x/a.txt", "segment"),
        ("files/y/../x/a.txt", "segment"),
        ("..", "segment"),
    ],
)
def test_every_other_spelling_is_refused_not_normalised(ref: str, reason: str) -> None:
    with pytest.raises(NonCanonicalRefError) as refused:
        canonical_ref(ref)
    assert refused.value.reason == reason
    assert refused.value.context["reason"] == reason


def test_a_ref_of_exactly_the_limit_is_canonical() -> None:
    assert canonical_ref("a" * 1024) == "a" * 1024


@pytest.mark.parametrize(
    ("ref", "reason"),
    [
        (f"files/{_HASH}/report.docx", "version"),
        (f"Files/{_HASH}/report.docx", "version"),
        ("FILES/anything", "version"),
        ("files", "version"),
        ("conversations/conv_1/documents/notes-ab12.txt", "document"),
        ("conversations/conv_1/Documents/notes-ab12.txt.page-0001.png", "document"),
        ("Conversations/conv_1/documents/new.txt", "document"),
        (f"uploads/{_HASH}.png", "content_addressed"),
        (f"uploads/{_HASH}", "content_addressed"),
        (f"Uploads/{_HASH.upper()}.PNG", "content_addressed"),
        ("uploads/budget.txt.f5.json", "sidecar"),
        ("out/x.META.json", "sidecar"),
        ("notes.text.json", "sidecar"),
        ("deep/a/b.index.json", "sidecar"),
    ],
)
def test_the_file_models_paths_are_protected(ref: str, reason: str) -> None:
    assert protected_path_reason(ref) == reason


@pytest.mark.parametrize(
    "ref",
    [
        "uploads/report.txt",
        "uploads/notes.json",
        f"uploads/{_HASH[:31]}.png",  # not a content address
        f"uploads/{_HASH}x.png",
        f"uploads/sub/{_HASH}.png",  # only directly under uploads/
        f"out/{_HASH}.png",
        "conversations/conv_1/notes.txt",
        "conversations/documents/x.txt",
        "charts/plot.png",
        "myfiles/a.txt",
        "a.page-0001.png",
        "report.json",
    ],
)
def test_the_personas_own_paths_are_not(ref: str) -> None:
    assert protected_path_reason(ref) is None


def test_a_protected_check_refuses_a_non_canonical_ref() -> None:
    with pytest.raises(NonCanonicalRefError):
        protected_path_reason(f"out/../files/{_HASH}/a.txt")


def test_the_refusal_names_file_edit() -> None:
    assert "use file_edit" in PROTECTED_PATH_SENTENCE
    assert chr(0x2014) not in PROTECTED_PATH_SENTENCE  # no em dash
    assert chr(0x2013) not in PROTECTED_PATH_SENTENCE  # no en dash
