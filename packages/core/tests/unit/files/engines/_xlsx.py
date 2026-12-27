"""Hand-built workbooks for the xlsx engine tests: every byte is the test's own choice."""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass, field

MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
STRICT_MAIN = "http://purl.oclc.org/ooxml/spreadsheetml/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
SHEET_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"
MAIN_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"

#: cellXfs: 0 General, 1 a date (numFmtId 14), 2 a custom date-time, 3 a time, 4 a percentage,
#: 5 unlocked by its own protection, 6 unlocked by the named style it inherits from,
#: 7 a protection that only hides formulas (no ``locked`` attribute: still locked).
STYLES = (
    f'<styleSheet xmlns="{MAIN}"><numFmts count="2">'
    '<numFmt numFmtId="164" formatCode="yyyy-mm-dd hh:mm"/>'
    '<numFmt numFmtId="165" formatCode="hh:mm:ss"/></numFmts>'
    '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
    '<fills count="1"><fill><patternFill patternType="none"/></fill></fills>'
    '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
    '<cellStyleXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0"><protection locked="0"/></xf>'
    "</cellStyleXfs>"
    '<cellXfs count="8"><xf numFmtId="0"/><xf numFmtId="14"/><xf numFmtId="164"/>'
    '<xf numFmtId="165"/><xf numFmtId="10"/>'
    '<xf numFmtId="0" applyProtection="1"><protection locked="0"/></xf>'
    '<xf numFmtId="0" xfId="1"/>'
    '<xf numFmtId="0" applyProtection="1"><protection hidden="1"/></xf></cellXfs>'
    '<cellStyles count="2"><cellStyle name="Normal" xfId="0" builtinId="0"/>'
    '<cellStyle name="Input" xfId="1"/></cellStyles>'
    "</styleSheet>"
)


def sheet(rows: str, *, before: str = "", after: str = "", prefix: str = "") -> str:
    """A worksheet part around ``rows`` (the sheetData's content)."""
    if prefix:
        return (
            f'<{prefix}:worksheet xmlns:{prefix}="{MAIN}" xmlns:r="{REL}">{before}'
            f"<{prefix}:sheetData>{rows}</{prefix}:sheetData>{after}</{prefix}:worksheet>"
        )
    return (
        f'<worksheet xmlns="{MAIN}" xmlns:r="{REL}">{before}<sheetData>{rows}</sheetData>'
        f"{after}</worksheet>"
    )


@dataclass
class Book:
    """A workbook to build: sheets by name, and the parts and relationships around them."""

    sheets: list[tuple[str, str]]
    workbook_children: str = '<calcPr calcId="191029"/>'
    workbook_pr: str = ""
    shared_strings: list[str] | None = None
    calc_chain: bool = False
    #: extra parts: name to (content type or None for a Default, data)
    parts: dict[str, tuple[str | None, bytes]] = field(default_factory=dict)
    #: relationships from a sheet (by number, from 1): (type name, target relative to it)
    sheet_rels: dict[int, list[tuple[str, str]]] = field(default_factory=dict)
    defaults: dict[str, str] = field(default_factory=dict)
    main_namespace: str = MAIN
    main_type: str = MAIN_TYPE
    sheet_states: dict[str, str] = field(default_factory=dict)
    stored: bool = False

    def build(self) -> bytes:
        parts: dict[str, bytes] = {}
        overrides = {
            "/xl/workbook.xml": self.main_type,
            "/xl/styles.xml": (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"
            ),
        }
        workbook_rels = []
        sheets_xml = []
        for number, (name, xml) in enumerate(self.sheets, start=1):
            part = f"xl/worksheets/sheet{number}.xml"
            parts[part] = xml.encode()
            overrides["/" + part] = SHEET_TYPE
            workbook_rels.append(
                (f"rId{number}", f"{REL}/worksheet", f"worksheets/sheet{number}.xml")
            )
            state = self.sheet_states.get(name)
            state_attr = f' state="{state}"' if state else ""
            sheets_xml.append(
                f'<sheet name="{name}" sheetId="{number}"{state_attr} r:id="rId{number}"/>'
            )
            rels = self.sheet_rels.get(number)
            if rels:
                parts[f"xl/worksheets/_rels/sheet{number}.xml.rels"] = _rels(
                    [
                        (f"rId{n}", f"{REL}/{kind}", target)
                        for n, (kind, target) in enumerate(rels, start=1)
                    ]
                )
        workbook_rels.append(("rIdS", f"{REL}/styles", "styles.xml"))
        parts["xl/styles.xml"] = STYLES.encode()
        if self.shared_strings is not None:
            items = "".join(f"<si><t>{s}</t></si>" for s in self.shared_strings)
            parts["xl/sharedStrings.xml"] = (
                f'<sst xmlns="{MAIN}" count="{len(self.shared_strings)}">{items}</sst>'
            ).encode()
            overrides["/xl/sharedStrings.xml"] = (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"
            )
            workbook_rels.append(("rIdT", f"{REL}/sharedStrings", "sharedStrings.xml"))
        if self.calc_chain:
            parts["xl/calcChain.xml"] = (
                f'<calcChain xmlns="{MAIN}"><c r="B1" i="1"/></calcChain>'.encode()
            )
            overrides["/xl/calcChain.xml"] = (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.calcChain+xml"
            )
            workbook_rels.append(("rIdC", f"{REL}/calcChain", "calcChain.xml"))
        for name, (content_type, data) in self.parts.items():
            parts[name] = data
            if content_type is not None:
                overrides["/" + name] = content_type
        workbook = (
            f'<workbook xmlns="{self.main_namespace}" xmlns:r="{REL}">{self.workbook_pr}'
            f"<sheets>{''.join(sheets_xml)}</sheets>{self.workbook_children}</workbook>"
        )
        parts["xl/workbook.xml"] = workbook.encode()
        parts["xl/_rels/workbook.xml.rels"] = _rels(workbook_rels)
        parts["_rels/.rels"] = _rels([("rId1", f"{REL}/officeDocument", "xl/workbook.xml")])
        defaults = {
            "rels": "application/vnd.openxmlformats-package.relationships+xml",
            "xml": "application/xml",
            **self.defaults,
        }
        types = "".join(
            f'<Default Extension="{e}" ContentType="{t}"/>' for e, t in defaults.items()
        )
        types += "".join(
            f'<Override PartName="{p}" ContentType="{t}"/>' for p, t in overrides.items()
        )
        content_types = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            f"{types}</Types>"
        )
        out = io.BytesIO()
        method = zipfile.ZIP_STORED if self.stored else zipfile.ZIP_DEFLATED
        with zipfile.ZipFile(out, "w", method) as archive:
            archive.writestr("[Content_Types].xml", content_types)
            for name, data in parts.items():
                archive.writestr(name, data)
        return out.getvalue()


def _rels(items: list[tuple[str, str, str]]) -> bytes:
    body = "".join(
        f'<Relationship Id="{i}" Type="{t}" Target="{target}"/>' for i, t, target in items
    )
    return f'<Relationships xmlns="{PKG_REL}">{body}</Relationships>'.encode()


def parts(data: bytes) -> dict[str, bytes]:
    archive = zipfile.ZipFile(io.BytesIO(data))
    return {info.filename: archive.read(info.filename) for info in archive.infolist()}


def entries(data: bytes) -> list[tuple[str, int]]:
    """Each entry's name and compression method, in order."""
    return [(i.filename, i.compress_type) for i in zipfile.ZipFile(io.BytesIO(data)).infolist()]
