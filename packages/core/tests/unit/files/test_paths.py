"""Review B: one spelling per workspace ref (B-H3), and the paths only file_edit changes (B-H1)."""

from __future__ import annotations

import pytest
from persona.files.paths import (
    PROTECTED_PATH_SENTENCE,
    NonCanonicalRefError,
    canonical_ref,
    fold,
    protected_name_reason,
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
        f"files/{_HASH}/Report.DOCX",  # the name in a version path is the user's
        "uploads/Report.TXT",  # a by-name path: not the product's own name
        f"uploads/sub/{_HASH.upper()}.png",
        "Charts/plot.png",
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
        (f"Files/{_HASH}/report.docx", "letter_case"),
        ("FILES/anything", "letter_case"),
        ("\ufb01les/x.txt", "letter_case"),  # a ligature that case-folds to "files"
        (f"files/{_HASH.upper()}/report.docx", "letter_case"),
        (f"Uploads/{_HASH}.png", "letter_case"),
        (f"uploads/{_HASH.upper()}.png", "letter_case"),
        (f"uploads/{_HASH}.PNG", "letter_case"),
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
        ("files", "version"),
        ("conversations/conv_1/documents/notes-ab12.txt", "document"),
        ("conversations/conv_1/Documents/notes-ab12.txt.page-0001.png", "document"),
        ("Conversations/conv_1/documents/new.txt", "document"),
        (f"uploads/{_HASH}.png", "content_addressed"),
        (f"uploads/{_HASH}", "content_addressed"),
        ("uploads/budget.txt.f5.json", "sidecar"),
        ("out/x.META.json", "sidecar"),
        ("notes.text.json", "sidecar"),
        ("deep/a/b.index.json", "sidecar"),
        ("uploads/budget.txt.f5.json.", "sidecar"),  # Windows drops the trailing dot
        ("uploads/budget.txt.F5.JSON ", "sidecar"),
        ("files. /x.txt", "version"),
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


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("report.txt.f5.json", "sidecar"),
        ("report.txt.F5.Json", "sidecar"),
        ("report.txt.f5.json.", "sidecar"),
        ("report.txt.f5.json . ", "sidecar"),
        ("notes.meta.json", "sidecar"),
        ("notes.TEXT.json", "sidecar"),
        ("x.index.json...", "sidecar"),
        ("report.txt", None),
        ("report.json", None),
        ("f5.json", None),
        ("report.f5.json.txt", None),
    ],
)
def test_a_stored_name_is_judged_as_a_disk_compares_it(name: str, expected: str | None) -> None:
    assert protected_name_reason(name) == expected


def test_a_protected_check_refuses_a_non_canonical_ref() -> None:
    with pytest.raises(NonCanonicalRefError):
        protected_path_reason(f"out/../files/{_HASH}/a.txt")


def test_the_refusal_names_file_edit() -> None:
    assert "use file_edit" in PROTECTED_PATH_SENTENCE
    assert chr(0x2014) not in PROTECTED_PATH_SENTENCE  # no em dash
    assert chr(0x2013) not in PROTECTED_PATH_SENTENCE  # no en dash


# ----- Review B third pass, D-3: one fold -------------------------------------------------


@pytest.mark.parametrize(
    ("text", "folded"),
    [
        ("files", "files"),
        ("FILES", "files"),
        ("fıles", "files"),  # dotless i: NTFS upcases it to I
        ("FİLES", "files"),  # dotted capital I: the dot is a combining mark
        ("ﬁles", "files"),  # the fi ligature
        ("ｆｉｌｅｓ", "files"),  # fullwidth
        ("uploaḋs", "uploads"),  # d with a dot above
        ("uploadsſ", "uploadss"),  # the long s
        ("K", "k"),  # the Kelvin sign
        ("Straße", "strasse"),
    ],
)
def test_the_fold_maps_names_as_a_case_insensitive_disk_may(text: str, folded: str) -> None:
    assert fold(text) == folded


@pytest.mark.parametrize(
    "ref",
    [
        f"fıles/{_HASH}/notes.txt",
        f"FİLES/{_HASH}/notes.txt",
        f"ﬁles/{_HASH}/notes.txt",
        f"uploadſ/{_HASH}.png",
        f"files/{_HASH[:-1]}ｆ/notes.txt",  # a fullwidth hex digit
    ],
)
def test_no_unicode_spelling_of_a_product_path_is_canonical(ref: str) -> None:
    with pytest.raises(NonCanonicalRefError) as refused:
        canonical_ref(ref)
    assert refused.value.reason == "letter_case"


@pytest.mark.parametrize("name", ["notes.txt.ındex.json", "notes.txt.METÂ.json", "a.f5.json…"])
def test_a_sidecar_name_in_any_spelling_is_one(name: str) -> None:
    assert protected_name_reason(name) == "sidecar"


def test_a_documents_folder_in_any_spelling_is_protected() -> None:
    assert protected_path_reason("conversations/c/documénts/x.txt") == "document"
