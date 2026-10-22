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

Directory names are compared case-folded, as the artifact routes compare them: on a
case-insensitive filesystem ``Files/`` is ``files/``.
"""

from __future__ import annotations

import re

from persona.errors import PersonaError

__all__ = [
    "PROTECTED_PATH_SENTENCE",
    "NonCanonicalRefError",
    "canonical_ref",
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
            ``control_character``, ``backslash``, ``percent_encoded`` or ``segment``.
    """
    if not ref:
        raise NonCanonicalRefError(ref, "empty")
    if len(ref) > MAX_REF_CHARS:
        raise NonCanonicalRefError(ref, "too_long")
    if any(ord(c) < 32 or ord(c) == 127 for c in ref):  # noqa: PLR2004 - control characters
        raise NonCanonicalRefError(ref, "control_character")
    if "\\" in ref:
        raise NonCanonicalRefError(ref, "backslash")
    folded = ref.casefold()
    if any(alias in folded for alias in _PERCENT_ALIASES):
        raise NonCanonicalRefError(ref, "percent_encoded")
    if any(segment in ("", ".", "..") for segment in ref.split("/")):
        raise NonCanonicalRefError(ref, "segment")
    return ref


def protected_path_reason(ref: str) -> str | None:
    """Why only ``file_edit`` may change the canonical ``ref``, or ``None`` if a byte
    writer may: ``version``, ``document``, ``content_addressed`` or ``sidecar``."""
    parts = [part.casefold() for part in canonical_ref(ref).split("/")]
    if parts[0] == "files":
        return "version"
    if len(parts) >= 3 and parts[0] == "conversations" and parts[2] == "documents":  # noqa: PLR2004
        return "document"
    if len(parts) == 2 and parts[0] == "uploads" and _CONTENT_ADDRESSED_NAME.match(parts[1]):  # noqa: PLR2004
        return "content_addressed"
    if parts[-1].endswith(_SIDECAR_SUFFIXES):
        return "sidecar"
    return None
