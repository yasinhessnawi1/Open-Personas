"""Why an edit is refused (Spec FV0, D-FV0-13 and D-FV0-15).

An operation an engine cannot apply without damage is refused with a sentence, never
degraded silently. Two families:

- **Damage** (:data:`DamageReason`): the file holds something the library would lose or
  falsify if it saved it, so no operation may change this file. The read says so too
  (``editable`` false with this reason).
- **Unsupported** (:data:`UnsupportedReason`): this operation cannot be applied to this
  file as asked, but others can.

Every reason has one sentence, written for the person and the persona alike.
"""

from __future__ import annotations

from typing import Literal, get_args

__all__ = [
    "DAMAGE_REASONS",
    "REFUSAL_SENTENCES",
    "UNSUPPORTED_REASONS",
    "DamageReason",
    "NotEditableReason",
    "UnsupportedReason",
]

DamageReason = Literal[
    "not_utf8",
    "duplicate_keys",
    "workbook_has_drawings",
    "workbook_has_macros",
    "tracked_changes",
    "encrypted",
    "signed",
    "strict_ooxml",
    "has_macros",
    "document_protected",
    "xfa_form",
    "broken_structure",
]

UnsupportedReason = Literal[
    "formula_injection",
    "match_spans_runs",
    "deck_has_sections",
    "radio_field",
    "out_of_range",
    "sheet_exists",
    "no_such_sheet",
    "no_such_field",
    "not_editable_kind",
    "unknown_operation",
    "in_array_formula",
    "shared_formula_master",
    "table_header",
    "in_pivot_table",
    "merged_cell",
    "unsupported_layout",
    "sheet_protected",
    "workbook_protected",
    "sheet_referenced",
    "in_field",
    "layout_has_no_title",
    "field_read_only",
    "field_not_fillable",
    "single_line_field",
    "unsupported_characters",
    "wrong_value_type",
    "field_turned",
    "ambiguous_date",
]

#: Why a read says a file is not editable: damage, or a kind with no engine.
NotEditableReason = Literal[DamageReason, "not_editable_kind"]

DAMAGE_REASONS: frozenset[str] = frozenset(get_args(DamageReason))
UNSUPPORTED_REASONS: frozenset[str] = frozenset(get_args(UnsupportedReason))

REFUSAL_SENTENCES: dict[str, str] = {
    "not_utf8": (
        "This file is not UTF-8 text, so it cannot be edited without changing characters "
        "in it; it can still be read and downloaded."
    ),
    "duplicate_keys": (
        "This JSON file repeats a key in one object, so saving it would drop one of the "
        "values; it can still be read and downloaded."
    ),
    "workbook_has_drawings": (
        "This workbook has charts, images or shapes, which editing would remove; it can "
        "still be read and downloaded."
    ),
    "workbook_has_macros": (
        "This workbook has macros, which editing would remove; it can still be read and downloaded."
    ),
    "tracked_changes": (
        "This document has tracked changes, and an edit here would not be tracked; accept "
        "or reject them first, or download it."
    ),
    "strict_ooxml": (
        "This file is saved as Strict Open XML, which cannot be edited here yet; it can still "
        "be read and downloaded."
    ),
    "has_macros": (
        "This file has macros, which editing could break or carry along unseen; it can still "
        "be read and downloaded."
    ),
    "document_protected": (
        "This file is protected against editing by its author; it can still be read and downloaded."
    ),
    "encrypted": (
        "This file is protected with a password, so it cannot be read or edited here; it can "
        "still be downloaded."
    ),
    "signed": (
        "This file is signed, and an edit would break the signature; it can still be read "
        "and downloaded."
    ),
    "formula_injection": (
        "A value starting with =, +, -, @, a tab or a carriage return, or with such a part "
        "after a comma, semicolon, tab, pipe or line break, would run as a formula when the "
        "file is opened in a spreadsheet, so it is not written; a plain number is fine."
    ),
    "match_spans_runs": (
        "That text crosses formatting boundaries in the paragraph, so it cannot be replaced "
        "without losing formatting; replace each run on its own."
    ),
    "deck_has_sections": "This deck is divided into sections, so its slides cannot be moved.",
    "radio_field": "Radio button fields cannot be filled yet; text fields and checkboxes can.",
    "out_of_range": "That position is not in the file.",
    "sheet_exists": "A sheet with that name already exists.",
    "no_such_sheet": "There is no sheet with that name.",
    "no_such_field": "There is no form field with that name.",
    "not_editable_kind": "Files of this type can be downloaded but not edited.",
    "unknown_operation": "That operation does not exist for this kind of file.",
    "in_array_formula": (
        "That cell is part of an array formula, which changes only as a whole in a spreadsheet "
        "application, so it is not written."
    ),
    "shared_formula_master": (
        "Other cells copy that cell's formula, so writing it would change them too; it is "
        "not written."
    ),
    "table_header": (
        "That cell is a table's header and names the table's column, so it is not written."
    ),
    "in_pivot_table": (
        "That cell is inside a pivot table, which the spreadsheet rebuilds from its source, "
        "so it is not written."
    ),
    "sheet_protected": (
        "That cell is locked on a protected sheet; its author opened only some cells for "
        "changes, so it is not written."
    ),
    "workbook_protected": (
        "This workbook's structure is protected, so sheets cannot be added or renamed."
    ),
    "sheet_referenced": (
        "Formulas, names or other parts of this workbook refer to that sheet by name, and "
        "renaming it would break them, so it is not renamed."
    ),
    "merged_cell": (
        "That cell is hidden under a merged range, so a value there would never show; write "
        "to the top left cell of the range instead."
    ),
    "unsupported_layout": (
        "This part of the file is written in a way the editor does not change safely, so it "
        "is not changed; it can still be read and downloaded."
    ),
    "xfa_form": (
        "This form is built with XFA, which keeps its own copy of the fields; filling only "
        "the other copy would leave the two disagreeing, so it is not edited. It can still be "
        "read and downloaded."
    ),
    "broken_structure": (
        "This PDF's internal index is damaged; a viewer can still open it, but a change could "
        "not be added to it safely. It can still be read and downloaded."
    ),
    "field_read_only": "That form field is read-only, so it is not filled.",
    "field_not_fillable": (
        "Only text fields and checkboxes are filled here; that field is a list, a signature or "
        "a button."
    ),
    "single_line_field": (
        "That form field holds one line, so text with a line break is not written into it."
    ),
    "unsupported_characters": (
        "That form field's font cannot show some of the characters in the text, so it is not "
        "written; plain Latin letters, digits and punctuation work."
    ),
    "wrong_value_type": "A text field takes text, and a checkbox takes true or false.",
    "field_turned": (
        "That form field is turned on its side, and text written into it here could not be "
        "read, so it is not filled; fill it in a PDF viewer."
    ),
    "ambiguous_date": (
        "That date can be read in more than one way, so it is not written into a date cell; "
        "write the one you mean as year-month-day, for example 2026-01-31."
    ),
    "layout_has_no_title": (
        "That layout has no title placeholder, so a slide made from it cannot take a title; "
        "choose a layout with one, or add the slide without a title."
    ),
    "in_field": (
        "That text is part of a field (a page number, a date, a table of contents), which "
        "the document fills in itself, so it is not edited."
    ),
}
