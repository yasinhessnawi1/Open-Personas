#!/usr/bin/env python
"""Prove that the api can read an uploaded PDF, Word and Excel file.

The libraries that read them are an extra of persona-core: an image built without them
starts, and then refuses each of these files. This makes one small file of each kind with
the standard library alone, and reads it as the api reads an upload:

    python packages/api/document_reader_check.py

The Images workflow runs it in the image. The image's build runs it too, which leaves the
bytecode of all that the reading process loads: that process then starts in half the time.
It prints one line per file, and exits 1 when one was not read.
"""

from __future__ import annotations

import asyncio
import io
import sys
import tempfile
import zipfile
from pathlib import Path

from persona.documents.errors import DocumentError
from persona_api.document_worker.pool import DocumentParserUnavailableError, ProcessDocumentParser

#: The word each file holds.
WORD = "lantern"

_PACKAGE = "http://schemas.openxmlformats.org/package/2006"
_OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_TYPE = "application/vnd.openxmlformats-officedocument"


def _office(main: str, content_type: str, parts: dict[str, str]) -> bytes:
    """A docx or xlsx file: ``parts`` plus the two every such file has."""
    types = (
        f'<Types xmlns="{_PACKAGE}/content-types"><Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f'<Override PartName="/{main}" ContentType="{_TYPE}.{content_type}"/></Types>'
    )
    start = {"[Content_Types].xml": types, "_rels/.rels": _relationship("officeDocument", main)}
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in {**start, **parts}.items():
            archive.writestr(name, content)
    return data.getvalue()


def _relationship(kind: str, target: str) -> str:
    return (
        f'<Relationships xmlns="{_PACKAGE}/relationships">'
        f'<Relationship Id="rId1" Type="{_OFFICE}/{kind}" Target="{target}"/></Relationships>'
    )


def docx() -> bytes:
    """A Word file with one paragraph."""
    space = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = f"<w:body><w:p><w:r><w:t>The word is {WORD}.</w:t></w:r></w:p></w:body>"
    return _office(
        "word/document.xml",
        "wordprocessingml.document.main+xml",
        {"word/document.xml": f'<w:document xmlns:w="{space}">{body}</w:document>'},
    )


def xlsx() -> bytes:
    """An Excel file with one cell."""
    space = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    row = f'<row r="1"><c r="A1" t="inlineStr"><is><t>{WORD}</t></is></c></row>'
    return _office(
        "xl/workbook.xml",
        "spreadsheetml.sheet.main+xml",
        {
            "xl/workbook.xml": f'<workbook xmlns="{space}" xmlns:r="{_OFFICE}"><sheets>'
            '<sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>',
            "xl/_rels/workbook.xml.rels": _relationship("worksheet", "worksheets/sheet1.xml"),
            "xl/worksheets/sheet1.xml": f'<worksheet xmlns="{space}"><sheetData>{row}'
            "</sheetData></worksheet>",
        },
    )


def pdf() -> bytes:
    """A PDF of one page."""
    content = f"BT /F1 12 Tf 72 720 Td (The word is {WORD}.) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    data, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(data))
        data += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    table = b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    return (
        data
        + b"xref\n0 6\n0000000000 65535 f \n%s" % table
        + b"trailer << /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % len(data)
    )


async def read_all(files: dict[str, bytes]) -> int:
    """Read each file as an upload is read, print a line for it, and count the failures."""
    parser = ProcessDocumentParser(workers=1, spare_worker=False)
    failed = 0
    try:
        with tempfile.TemporaryDirectory(prefix="persona-check-") as folder:
            for name, data in files.items():
                path = Path(folder, name)
                path.write_bytes(data)
                try:
                    result = await parser.parse(path, owner_id="check", purpose="upload")
                    read = WORD in result.full_text
                    print(f"{name}: {'read' if read else 'NOT READ'}")
                except (DocumentError, DocumentParserUnavailableError) as exc:
                    read = False
                    print(f"{name}: NOT READ: {exc}")
                failed += not read
    finally:
        await parser.aclose()
    return failed


def main() -> int:
    """Read one file of each kind and return the exit code."""
    return 1 if asyncio.run(read_all({"a.pdf": pdf(), "a.docx": docx(), "a.xlsx": xlsx()})) else 0


if __name__ == "__main__":
    sys.exit(main())
