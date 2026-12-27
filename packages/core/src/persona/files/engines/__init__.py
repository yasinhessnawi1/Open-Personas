"""The file engines, one per editable kind (Spec FV0, T3 to T7).

Only the document worker imports this package's engine modules, and only when a job for
that kind arrives, so a document library is loaded under the worker's limits and never in
the api (re-plan 2(b); a test pins it). :func:`engine_for` is the one lookup.

Each engine module exposes ``ENGINE``, an object that satisfies
:class:`persona.files.ports.FileEngine` for its kind. A kind with no engine yet is
refused as unsupported.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, cast

from persona.documents.errors import UnsupportedFormatError

if TYPE_CHECKING:
    from persona.files.ports import FileEngine

__all__ = ["ENGINE_MODULES", "engine_for"]

#: The module holding each kind's engine. Filled as each engine lands (T3 to T7).
ENGINE_MODULES: dict[str, str] = {
    "txt": "persona.files.engines.text",
    "md": "persona.files.engines.markdown",
    "csv": "persona.files.engines.csvfile",
    "json": "persona.files.engines.jsonfile",
    "xlsx": "persona.files.engines.xlsxfile",
    "docx": "persona.files.engines.docxfile",
    "pptx": "persona.files.engines.pptxfile",
    "pdf": "persona.files.engines.pdffile",
}


def engine_for(kind: str) -> FileEngine:
    """The engine for ``kind``, imported on first use.

    Raises:
        UnsupportedFormatError: No engine reads or edits this kind (``reason`` ``no_engine``).
    """
    module_name = ENGINE_MODULES.get(kind)
    if module_name is None:
        msg = f"{kind} files cannot be read or edited yet"
        raise UnsupportedFormatError(msg, context={"kind": kind, "reason": "no_engine"})
    engine = importlib.import_module(module_name).ENGINE
    if getattr(engine, "kind", None) != kind:
        msg = f"the {kind} engine module holds an engine for another kind"
        raise TypeError(msg)
    return cast("FileEngine", engine)
