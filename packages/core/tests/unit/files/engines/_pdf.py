"""Hand-built pdfs for the pdf engine tests: every object is the test's own choice."""

from __future__ import annotations

import io

FONT = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"


def build(objects: list[bytes]) -> bytes:
    """A pdf of ``objects`` (bodies, numbered from 1; object 1 is the catalog) with a
    correct cross-reference table."""
    body = io.BytesIO()
    body.write(b"%PDF-1.7\n")
    offsets = []
    for number, content in enumerate(objects, start=1):
        offsets.append(body.tell())
        body.write(b"%d 0 obj\n" % number + content + b"\nendobj\n")
    xref = body.tell()
    body.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        body.write(b"%010d 00000 n \n" % offset)
    body.write(
        b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    )
    return body.getvalue()


def text_field(name: bytes, page: int, *, extra: bytes = b"") -> bytes:
    """A text field merged with its widget, on page object ``page``."""
    return (
        b"<< /Type /Annot /Subtype /Widget /FT /Tx /T (" + name + b") /Rect [50 50 250 70] "
        b"/P %d 0 R /DA (/Helv 10 Tf 0 g) " % page + extra + b">>"
    )


def form(fields: list[bytes], *, pages_text: list[bytes] | None = None) -> bytes:
    """One page holding every widget in ``fields`` (object bodies), plus pages of text.

    Objects: 1 catalog, 2 page tree, 3 font, 4 the form's page, then the fields, then one
    page and one content stream per text page.
    """
    pages_text = pages_text or []
    first_field = 5
    field_refs = b" ".join(b"%d 0 R" % (first_field + i) for i in range(len(fields)))
    first_text = first_field + len(fields)
    text_pages = [first_text + 2 * i for i in range(len(pages_text))]
    kids = b" ".join(b"%d 0 R" % n for n in [4, *text_pages])
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R /AcroForm << /Fields [" + field_refs + b"] "
        b"/DR << /Font << /Helv 3 0 R >> >> /DA (/Helv 10 Tf 0 g) >> >>",
        b"<< /Type /Pages /Kids [" + kids + b"] /Count %d >>" % (1 + len(pages_text)),
        FONT,
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Annots [" + field_refs + b"] >>",
        *fields,
    ]
    for number, text in zip(text_pages, pages_text, strict=True):
        stream = b"BT /F1 9 Tf 20 700 Td (" + text + b") Tj ET"
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % (number + 1)
        )
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    return build(objects)
