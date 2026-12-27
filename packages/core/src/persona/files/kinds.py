"""File kinds: what a file is, for reading and editing (Spec FV0, D-FV0-13 and D-FV0-28).

A file's kind decides which read shape it has and which operations may change it. The kind
comes from the file's name, never from its bytes: a file named ``report.xlsx`` is read as a
workbook, and if its bytes are not one, the engine refuses it as corrupt.

The plain-text family (D-FV0-28, the owner's working answer of 2026-10-10): yaml, toml, ini,
log and code files are kind ``txt``. They are edited line by line and nothing in them is
parsed, so their comments and order cannot be lost.
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Literal, get_args

__all__ = [
    "EDITABLE_KINDS",
    "FILE_KINDS",
    "PLAIN_TEXT_EXTENSIONS",
    "TEXT_FAMILY_KINDS",
    "EditableKind",
    "FileKind",
    "kind_for_name",
]

#: Every kind a file can have. ``other`` is listed and downloadable, never read or edited.
FileKind = Literal["txt", "md", "csv", "json", "xlsx", "docx", "pptx", "pdf", "other"]

#: The kinds that have a read shape and operations.
EditableKind = Literal["txt", "md", "csv", "json", "xlsx", "docx", "pptx", "pdf"]

FILE_KINDS: tuple[str, ...] = get_args(FileKind)
EDITABLE_KINDS: frozenset[str] = frozenset(get_args(EditableKind))

#: The kinds edited by the standard library alone (no ``[documents]`` extra).
TEXT_FAMILY_KINDS: frozenset[str] = frozenset({"txt", "md", "csv", "json"})

_KIND_BY_EXTENSION: dict[str, FileKind] = {
    ".md": "md",
    ".markdown": "md",
    ".csv": "csv",
    ".json": "json",
    ".xlsx": "xlsx",
    ".docx": "docx",
    ".pptx": "pptx",
    ".pdf": "pdf",
}

#: Extensions read and edited as plain text (kind ``txt``). Configuration and logs, and the
#: code extensions the document upload path already accepts (``document_service``'s code
#: set), less ``.json``, which has its own kind.
PLAIN_TEXT_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".txt",
        ".text",
        ".log",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".conf",
        ".py",
        ".js",
        ".jsx",
        ".ts",
        ".tsx",
        ".rs",
        ".go",
        ".java",
        ".kt",
        ".swift",
        ".rb",
        ".php",
        ".c",
        ".cc",
        ".cpp",
        ".h",
        ".hpp",
        ".cs",
        ".scala",
        ".sh",
        ".bash",
        ".zsh",
        ".sql",
        ".html",
        ".css",
        ".scss",
        ".xml",
    }
)


def kind_for_name(name: str) -> FileKind:
    """The kind of a file called ``name``, from its extension (case-insensitive).

    ``.xlsm``, ``.doc`` and any extension not named here are ``other``: a macro workbook is
    never editable (D-FV0-13), and an old binary format has no engine.
    """
    suffix = PurePosixPath(name).suffix.lower()
    kind = _KIND_BY_EXTENSION.get(suffix)
    if kind is not None:
        return kind
    if suffix in PLAIN_TEXT_EXTENSIONS:
        return "txt"
    return "other"
