"""Hand-built docx packages for the docx engine tests: every byte is the test's own choice."""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass, field

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
STRICT_W = "http://purl.oclc.org/ooxml/wordprocessingml/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
MAIN_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
DECLARATION = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n'


def paragraph(*runs: str, style: str | None = None) -> str:
    """A ``w:p`` holding ``runs`` (each a run's text, or raw XML when it starts with ``<``)."""
    properties = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    body = "".join(r if r.startswith("<") else f"<w:r><w:t>{r}</w:t></w:r>" for r in runs)
    return f"<w:p>{properties}{body}</w:p>"


@dataclass
class Docx:
    """A document to build: its body, and the parts around it."""

    body: str
    settings: str | None = None
    comments: str | None = None
    namespace: str = W
    main_type: str = MAIN_TYPE
    declaration: str = DECLARATION
    #: extra parts: name to (content type or None, data)
    parts: dict[str, tuple[str | None, bytes]] = field(default_factory=dict)
    package_rels: str = ""
    document_rels: str = ""

    def document_xml(self) -> str:
        return (
            f'{self.declaration}<w:document xmlns:w="{self.namespace}" xmlns:r="{REL}" '
            f'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
            f"<w:body>{self.body}<w:sectPr/></w:body></w:document>"
        )

    def build(self) -> bytes:
        overrides = {"/word/document.xml": self.main_type}
        rels = [f'<Relationship Id="rIdS" Type="{REL}/styles" Target="styles.xml"/>']
        parts: dict[str, bytes] = {
            "word/document.xml": self.document_xml().encode(),
            "word/styles.xml": f'<w:styles xmlns:w="{self.namespace}"/>'.encode(),
        }
        overrides["/word/styles.xml"] = (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"
        )
        if self.settings is not None:
            parts["word/settings.xml"] = (
                f'<w:settings xmlns:w="{self.namespace}">{self.settings}</w:settings>'.encode()
            )
            overrides["/word/settings.xml"] = (
                "application/vnd.openxmlformats-officedocument.wordprocessingml.settings+xml"
            )
            rels.append(f'<Relationship Id="rIdT" Type="{REL}/settings" Target="settings.xml"/>')
        if self.comments is not None:
            parts["word/comments.xml"] = (
                f'<w:comments xmlns:w="{self.namespace}">{self.comments}</w:comments>'.encode()
            )
            overrides["/word/comments.xml"] = (
                "application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml"
            )
            rels.append(f'<Relationship Id="rIdC" Type="{REL}/comments" Target="comments.xml"/>')
        for name, (content_type, data) in self.parts.items():
            parts[name] = data
            if content_type is not None:
                overrides["/" + name] = content_type
        parts["word/_rels/document.xml.rels"] = (
            f'<Relationships xmlns="{PKG_REL}">{"".join(rels)}{self.document_rels}</Relationships>'
        ).encode()
        parts["_rels/.rels"] = (
            f'<Relationships xmlns="{PKG_REL}"><Relationship Id="rId1" '
            f'Type="{REL}/officeDocument" Target="word/document.xml"/>{self.package_rels}'
            "</Relationships>"
        ).encode()
        types = (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            + "".join(f'<Override PartName="{p}" ContentType="{t}"/>' for p, t in overrides.items())
            + "</Types>"
        )
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("[Content_Types].xml", types)
            for name, data in parts.items():
                archive.writestr(name, data)
        return out.getvalue()
