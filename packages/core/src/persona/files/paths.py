"""Workspace refs: one canonical spelling, and the paths only ``file_edit`` may change.

**One spelling per path** (Review B, B-H3). A workspace ref names a file relative to a
persona's workspace. Every place that looks a ref up, serves it, deletes it or guards a
write against it takes it through :func:`canonical_ref`, which refuses any ref that
another spelling could alias, instead of normalising it silently: an empty segment
(``//``, a leading or trailing ``/``), a ``.`` or ``..`` segment, a backslash, a control
character or NUL, and a percent-encoded dot, slash or backslash (``%2e``, ``%2f``,
``%5c``). A lookup and the delete that follows it therefore use the same string, and no
second spelling reaches the bytes a version names.

**The file model's own paths** (Review B, B-H1; D-FV0-17). Only ``file_edit`` changes
them, through the version store; a persona's byte writers (``file_write``, the built-in
filesystem server's ``write_file``, code execution's copy-out) refuse them:

- ``files/...``: version bytes (D-FV0-01);
- ``conversations/<id>/documents/...``: a conversation document's working copy, its
  sidecars and its page images (re-plan 2(a));
- ``uploads/<32 hex><ext>``: bytes a producer saved content-addressed and may have
  recorded as a version (T9a);
- any F5 sidecar (``*.f5.json``) or document sidecar (``*.meta.json``, ``*.text.json``,
  ``*.index.json``): what the Files list and the document pipeline read about a file.

Names are compared case-folded and without trailing dots and spaces, as a
case-insensitive filesystem (and Windows) compares them: there ``Files/`` is ``files/``
and ``x.f5.json.`` is ``x.f5.json``.
"""

from __future__ import annotations

import re
import unicodedata

from persona.errors import PersonaError

__all__ = [
    "PROTECTED_PATH_SENTENCE",
    "NonCanonicalRefError",
    "canonical_ref",
    "fold",
    "protected_name_reason",
    "protected_path_reason",
]

#: The longest ref accepted, as the sandbox resolver bounds a path.
MAX_REF_CHARS = 1024

#: What a persona's byte writer answers for a path only ``file_edit`` may change.
PROTECTED_PATH_SENTENCE = (
    "That path belongs to a file's saved versions, a conversation document or a file's "
    "metadata, which only change through file_edit: use file_edit to change the file."
)

_PERCENT_ALIASES = ("%2e", "%2f", "%5c")
_SIDECAR_SUFFIXES = (".f5.json", ".meta.json", ".text.json", ".index.json")
_CONTENT_ADDRESSED_NAME = re.compile(r"^[0-9a-f]{32}(\.[^/]*)?$")
_HEX = re.compile(r"[0-9a-f]{32}")
_PRODUCT_DIRS = ("files", "uploads")


def fold(text: str) -> str:
    """The one form in which two names a disk may treat as the same compare equal (Review
    B third pass, D-3). Every case comparison of a workspace ref goes through it.

    Compatibility-decomposed (NFKD: ``ﬁ`` is ``fi``, a fullwidth ``ｆ`` is ``f``, the Kelvin
    sign is ``K``), with combining marks dropped (``İ`` is ``I``), upper-cased (``ı`` and
    ``ſ`` become ``I`` and ``S``, as NTFS's upcase table maps them), then case-folded. It
    folds more than any filesystem does, so it refuses more, never less.
    """
    decomposed = unicodedata.normalize("NFKD", text)
    bare = "".join(c for c in decomposed if not unicodedata.combining(c))
    return bare.upper().casefold()


class NonCanonicalRefError(PersonaError):
    """A workspace ref spelled in a way another spelling could alias. Nothing was read."""

    def __init__(self, ref: str, reason: str) -> None:
        super().__init__(
            "That file reference is not in its plain form.",
            context={"reason": reason, "ref": ref[:120]},
        )
        self.reason = reason


def canonical_ref(ref: str) -> str:
    """``ref`` itself when it is canonical; refuses any other spelling.

    Raises:
        NonCanonicalRefError: With ``reason`` one of ``empty``, ``too_long``,
            ``control_character``, ``backslash``, ``percent_encoded``, ``segment`` or
            ``letter_case``.
    """
    if not ref:
        raise NonCanonicalRefError(ref, "empty")
    if len(ref) > MAX_REF_CHARS:
        raise NonCanonicalRefError(ref, "too_long")
    if any(ord(c) < 32 or ord(c) == 127 for c in ref):  # noqa: PLR2004 - control characters
        raise NonCanonicalRefError(ref, "control_character")
    if "\\" in ref:
        raise NonCanonicalRefError(ref, "backslash")
    folded = fold(ref)
    if any(alias in folded for alias in _PERCENT_ALIASES):
        raise NonCanonicalRefError(ref, "percent_encoded")
    segments = ref.split("/")
    if any(segment in ("", ".", "..") for segment in segments):
        raise NonCanonicalRefError(ref, "segment")
    if _another_case(segments):
        raise NonCanonicalRefError(ref, "letter_case")
    return ref


def _another_case(segments: list[str]) -> bool:
    """Whether a product path is spelled in another letter case (Review B second pass,
    C-4; third pass, D-3, through :func:`fold`). The product writes ``files/`` and
    ``uploads/`` and its 32-hex names in lower case only; on a case-insensitive disk any
    other case opens the same object."""
    first = segments[0]
    if fold(first) not in _PRODUCT_DIRS:
        return False
    if first not in _PRODUCT_DIRS:
        return True
    if len(segments) < 2:  # noqa: PLR2004
        return False
    second = segments[1]
    if first == "uploads":
        if len(segments) != 2:  # noqa: PLR2004 - only uploads/<32 hex><ext> is the product's
            return False
        stem = second.split(".", 1)[0]  # the whole name, extension included, is lower case
    else:
        stem = second  # files/<32 hex>/<name>: the name is the user's, any case
    return _HEX.fullmatch(fold(stem)) is not None and second != fold(second)


def protected_path_reason(ref: str) -> str | None:
    """Why only ``file_edit`` may change the canonical ``ref``, or ``None`` if a byte
    writer may: ``version``, ``document``, ``content_addressed`` or ``sidecar``."""
    parts = [_as_stored(part) for part in canonical_ref(ref).split("/")]
    if parts[0] == "files":
        return "version"
    if len(parts) >= 3 and parts[0] == "conversations" and parts[2] == "documents":  # noqa: PLR2004
        return "document"
    if len(parts) == 2 and parts[0] == "uploads" and _CONTENT_ADDRESSED_NAME.match(parts[1]):  # noqa: PLR2004
        return "content_addressed"
    return protected_name_reason(parts[-1])


def protected_name_reason(name: str) -> str | None:
    """``sidecar`` when the one file name ``name`` is an F5 or document sidecar's as a disk
    may store it, else ``None``. Judged case-folded and without trailing dots and spaces,
    which Windows drops (Review B second pass, C-2)."""
    return "sidecar" if _as_stored(name).endswith(_SIDECAR_SUFFIXES) else None


def _as_stored(part: str) -> str:
    """A path segment as a case-insensitive disk that drops trailing dots and spaces
    compares it (:func:`fold`, then the trailing dots and spaces dropped)."""
    return fold(part).rstrip(" .")
