"""Limits on what a ``.docx`` or ``.xlsx`` file may unpack to.

Both formats are zip files of XML parts. The libraries that read them unpack a part whole,
whatever its size, so a small file could unpack to gigabytes. :func:`check_archive` goes
through the file once in small steps, before a library sees it.
"""

from __future__ import annotations

import copy
import zipfile
from typing import BinaryIO

from persona.documents.errors import CorruptDocumentError, DocumentTooLongError

__all__ = [
    "MAX_PARTS",
    "MAX_UNPACKED_BYTES",
    "MAX_XML_PART_BYTES",
    "check_archive",
]

#: The most parts one file may have. A large real document has a few hundred.
MAX_PARTS: int = 10_000

#: The most all parts together may unpack to.
MAX_UNPACKED_BYTES: int = 256 * 1024 * 1024

#: The most one XML part may unpack to when the library builds a tree of all of it, which
#: takes many times its size in memory. A report of 1,200 pages has 9 MB.
MAX_XML_PART_BYTES: int = 32 * 1024 * 1024

#: Where the rows of a workbook are. openpyxl reads them one by one, so they may be larger.
_ROW_PARTS: str = "xl/worksheets/"

#: How a file starts that Office saved with a password, or in the format it had before 2007.
_OLE_MAGIC: bytes = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

_STEP_BYTES: int = 64 * 1024


def check_archive(handle: BinaryIO, *, document_format: str, filename: str) -> None:
    """Refuse a docx or xlsx file that unpacks to more than an ordinary document.

    Args:
        handle: The file, open for reading at its start. It is left open.
        document_format: ``"docx"`` or ``"xlsx"``, for the error context.
        filename: For the error context.

    Raises:
        DocumentTooLongError: The file unpacks to more than the limits of this module.
        CorruptDocumentError: The file has a password or an old format, or a part does not
            unpack to the size the file states for it.
        zipfile.BadZipFile: Not a zip file. This and what else :mod:`zipfile` raises for a
            damaged file is for the parser, which turns it into a domain error.
    """
    if handle.read(len(_OLE_MAGIC)) == _OLE_MAGIC:
        raise CorruptDocumentError(
            "the file has a password or an old Office format",
            context={
                "format": document_format,
                "reason": "password_or_old_format",
                "filename": filename,
            },
        )
    with zipfile.ZipFile(handle) as archive:
        parts = archive.infolist()
        if (
            len(parts) > MAX_PARTS
            or sum(part.file_size for part in parts) > MAX_UNPACKED_BYTES
            or any(part.file_size > MAX_XML_PART_BYTES for part in parts if _is_tree(part))
        ):
            raise DocumentTooLongError(
                "This file unpacks to more than can be read at once. Split it into smaller "
                "files and upload each one.",
                context={"reason": "unpacked_size", "format": document_format},
            )
        for part in parts:
            if not _has_stated_size(archive, part):
                raise CorruptDocumentError(
                    "a part of the file does not have the size the file states",
                    context={
                        "format": document_format,
                        "reason": "size_mismatch",
                        "filename": filename,
                    },
                )


def _is_tree(part: zipfile.ZipInfo) -> bool:
    """Whether the library builds a tree of all of this part."""
    name = part.filename.lower()
    return name.endswith((".xml", ".rels")) and not name.startswith(_ROW_PARTS)


def _has_stated_size(archive: zipfile.ZipFile, part: zipfile.ZipInfo) -> bool:
    """Whether ``part`` unpacks to the size the file states for it.

    :mod:`zipfile` cuts a part at its stated size, but a library that asks for all of it has
    it unpack everything first. So the part is opened as one byte longer than stated and
    unpacked in small steps, which a compression other than the two of Office does not allow.

    Raises:
        zipfile.BadZipFile: The part is longer than stated, or damaged: its checksum differs.
    """
    if part.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        return False
    one_longer = copy.copy(part)
    one_longer.file_size += 1
    size = 0
    with archive.open(one_longer) as stream:
        while step := stream.read(_STEP_BYTES):
            size += len(step)
    return size == part.file_size
