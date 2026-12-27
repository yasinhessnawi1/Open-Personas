"""Hand-built pptx decks for the pptx engine tests.

A deck starts from the python-pptx minimal fixture (its master, eleven layouts, theme and
properties) and replaces its slides with the test's own: every slide byte is the test's
choice.
"""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

P = "http://schemas.openxmlformats.org/presentationml/2006/main"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
P14 = "http://schemas.microsoft.com/office/powerpoint/2010/main"
BASE = Path(__file__).resolve().parents[3] / "fixtures" / "pptx" / "python_pptx_minimal.pptx"
DECLARATION = "<?xml version='1.0' encoding='UTF-8' standalone='yes'?>\n"
_SLIDE_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.slide+xml"
_NOTES_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.notesSlide+xml"
MAIN_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"


def run(text: str, *, bold: bool = False) -> str:
    properties = '<a:rPr lang="en-US" b="1"/>' if bold else '<a:rPr lang="en-US"/>'
    return f"<a:r>{properties}<a:t>{text}</a:t></a:r>"


def para(*runs: str) -> str:
    """An ``a:p`` of ``runs`` (each a run's text, or raw XML when it starts with ``<``)."""
    return "<a:p>" + "".join(r if r.startswith("<") else run(r) for r in runs) + "</a:p>"


def sp(shape_id: int, name: str, *paragraphs: str, placeholder: str = "") -> str:
    """A text shape (``p:sp``) with id ``shape_id`` holding ``paragraphs`` (``para`` XML)."""
    ph = f"<p:nvPr>{placeholder}</p:nvPr>" if placeholder else "<p:nvPr/>"
    return (
        f'<p:sp><p:nvSpPr><p:cNvPr id="{shape_id}" name="{name}"/><p:cNvSpPr/>{ph}</p:nvSpPr>'
        f"<p:spPr/><p:txBody><a:bodyPr/><a:lstStyle/>{''.join(paragraphs) or '<a:p/>'}"
        "</p:txBody></p:sp>"
    )


def group(shape_id: int, *shapes: str) -> str:
    return (
        f'<p:grpSp><p:nvGrpSpPr><p:cNvPr id="{shape_id}" name="Group {shape_id}"/>'
        "<p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/>" + "".join(shapes) + "</p:grpSp>"
    )


def table(shape_id: int, *rows: tuple[str, ...]) -> str:
    cells = "".join(
        '<a:tr h="370840">'
        + "".join(
            f"<a:tc><a:txBody><a:bodyPr/><a:lstStyle/>{para(c)}</a:txBody><a:tcPr/></a:tc>"
            for c in row
        )
        + "</a:tr>"
        for row in rows
    )
    return (
        f'<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="{shape_id}" name="Table {shape_id}"/>'
        "<p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr><p:xfrm/>"
        '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/table">'
        f"<a:tbl><a:tblPr/><a:tblGrid/>{cells}</a:tbl></a:graphicData></a:graphic>"
        "</p:graphicFrame>"
    )


@dataclass
class Deck:
    """A deck to build: its slides' shape XML, and what else the test needs."""

    slides: list[str]
    hidden: set[int] = field(default_factory=set)
    notes: dict[int, str] = field(default_factory=dict)
    #: more shapes on every notes slide (a slide number placeholder, say)
    notes_extra: str = ""
    #: XML put just before ``</p:presentation>`` (an extLst) or after defaultTextStyle
    presentation_tail: str = ""
    after_default_text_style: str = ""
    #: extra parts: name to (content type or None, data)
    parts: dict[str, tuple[str | None, bytes]] = field(default_factory=dict)
    package_rels: str = ""
    presentation_rels: str = ""
    main_type: str = MAIN_TYPE
    declaration: str = DECLARATION

    def slide_xml(self, number: int) -> str:
        show = ' show="0"' if number in self.hidden else ""
        return (
            f'{self.declaration}<p:sld xmlns:a="{A}" xmlns:p="{P}" xmlns:r="{REL}"{show}>'
            '<p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/>'
            f"</p:nvGrpSpPr><p:grpSpPr/>{self.slides[number - 1]}</p:spTree></p:cSld>"
            "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sld>"
        )

    def build(self) -> bytes:
        source = zipfile.ZipFile(BASE)
        parts = {
            i.filename: source.read(i.filename)
            for i in source.infolist()
            if not i.filename.startswith("ppt/slides/")
        }
        types = parts["[Content_Types].xml"].decode()
        types = types.replace(
            f'<Override PartName="/ppt/slides/slide1.xml" ContentType="{_SLIDE_TYPE}"/>', ""
        )
        types = types.replace(
            "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml",
            self.main_type,
        )
        rels = parts["ppt/_rels/presentation.xml.rels"].decode()
        rels = rels.replace(
            f'<Relationship Id="rId7" Type="{REL}/slide" Target="slides/slide1.xml"/>', ""
        )
        entries = []
        for number in range(1, len(self.slides) + 1):
            name = f"ppt/slides/slide{number}.xml"
            parts[name] = self.slide_xml(number).encode()
            slide_rels = (
                f'<Relationship Id="rId1" Type="{REL}/slideLayout" '
                'Target="../slideLayouts/slideLayout2.xml"/>'
            )
            if number in self.notes:
                notes_name = f"ppt/notesSlides/notesSlide{number}.xml"
                parts[notes_name] = (
                    f'{DECLARATION}<p:notes xmlns:a="{A}" xmlns:p="{P}" xmlns:r="{REL}"><p:cSld>'
                    '<p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/>'
                    "</p:nvGrpSpPr><p:grpSpPr/>"
                    + sp(
                        3,
                        "Notes",
                        para(self.notes[number]),
                        placeholder='<p:ph type="body" idx="1"/>',
                    )
                    + self.notes_extra
                    + "</p:spTree></p:cSld></p:notes>"
                ).encode()
                types = types.replace(
                    "</Types>",
                    f'<Override PartName="/{notes_name}" ContentType="{_NOTES_TYPE}"/></Types>',
                )
                slide_rels += (
                    f'<Relationship Id="rId2" Type="{REL}/notesSlide" '
                    f'Target="../notesSlides/notesSlide{number}.xml"/>'
                )
            parts[f"ppt/slides/_rels/slide{number}.xml.rels"] = (
                f'{DECLARATION}<Relationships xmlns="http://schemas.openxmlformats.org/package/'
                f'2006/relationships">{slide_rels}</Relationships>'
            ).encode()
            types = types.replace(
                "</Types>", f'<Override PartName="/{name}" ContentType="{_SLIDE_TYPE}"/></Types>'
            )
            rels = rels.replace(
                "</Relationships>",
                f'<Relationship Id="rIdS{number}" Type="{REL}/slide" '
                f'Target="slides/slide{number}.xml"/></Relationships>',
            )
            entries.append(f'<p:sldId id="{255 + number}" r:id="rIdS{number}"/>')
        presentation = parts["ppt/presentation.xml"].decode()
        presentation = presentation.replace(
            '<p:sldIdLst><p:sldId id="256" r:id="rId7"/></p:sldIdLst>',
            f"<p:sldIdLst>{''.join(entries)}</p:sldIdLst>",
        )
        presentation = presentation.replace(
            "</p:defaultTextStyle>", "</p:defaultTextStyle>" + self.after_default_text_style
        )
        presentation = presentation.replace(
            "</p:presentation>", self.presentation_tail + "</p:presentation>"
        )
        parts["ppt/presentation.xml"] = presentation.encode()
        rels = rels.replace("</Relationships>", self.presentation_rels + "</Relationships>")
        parts["ppt/_rels/presentation.xml.rels"] = rels.encode()
        package = parts["_rels/.rels"].decode()
        parts["_rels/.rels"] = package.replace(
            "</Relationships>", self.package_rels + "</Relationships>"
        ).encode()
        for name, (content_type, data) in self.parts.items():
            parts[name] = data
            if content_type is not None:
                types = types.replace(
                    "</Types>",
                    f'<Override PartName="/{name}" ContentType="{content_type}"/></Types>',
                )
        parts["[Content_Types].xml"] = types.encode()
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, data in parts.items():
                archive.writestr(name, data)
        return out.getvalue()
