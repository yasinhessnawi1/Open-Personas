"""The consent gate on a persona's edits of uploaded files (Spec FV0 T12, D-FV0-24, option B).

A persona edits a file the user uploaded only once the user has granted it the
``file_edit_uploads`` capability: a ``TOOL_CATALOG`` entry granted through the existing
see-then-grant path (``grant_tool_consent``, ``POST /v1/personas/{id}/tools``), read here
from the persona's allow-list, and never composed as a tool. Revoking it is removing it
from the allow-list, as for any tool.

- The user's own edits need no grant: it is their file.
- Files the persona produced need no grant: producing them implies it (spec section 2).
- A file registered lazily without an F5 sidecar has ``origin='uploaded'`` (T10): its
  provenance is unknown, and treating an unknown file as the user's own makes the gate
  ask rather than let a persona change something the user may have uploaded.

:class:`FileEditService` runs the gate before the worker, for an edit and a rollback
alike. There is no flag (D-FV0-27): the gate is always on.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import yaml
from persona.files.errors import FileEditConsentRequiredError
from persona.files.model import FILE_EDIT_UPLOADS_CAPABILITY
from sqlalchemy import select

from persona_api.db.engine import rls_connection
from persona_api.db.models import personas as personas_t

if TYPE_CHECKING:
    from persona.files.model import FileRef
    from sqlalchemy import Engine

    from persona_api.services.file_edit_service import FileActor

__all__ = ["UploadEditConsent"]


class UploadEditConsent:
    """The gate: refuses a persona's edit of an uploaded file without the grant."""

    def __init__(self, rls_engine: Engine) -> None:
        self._engine = rls_engine

    def __call__(self, owner_id: str, file: FileRef, actor: FileActor) -> None:
        """Raises:
        FileEditConsentRequiredError: A ``persona_self`` edit of an ``uploaded`` file by
            a persona whose allow-list does not hold ``file_edit_uploads``.
        """
        if actor.source != "persona_self" or file.origin != "uploaded":
            return
        if FILE_EDIT_UPLOADS_CAPABILITY in self._allow_list(owner_id, file.persona_id):
            return
        raise FileEditConsentRequiredError(persona_id=file.persona_id, file_id=file.file_id)

    def _allow_list(self, owner_id: str, persona_id: str) -> list[str]:
        """The persona's ``tools`` allow-list, as its YAML holds it now (empty if none)."""
        with rls_connection(self._engine, owner_id) as conn:
            text = conn.execute(
                select(personas_t.c.yaml).where(
                    personas_t.c.id == persona_id, personas_t.c.owner_id == owner_id
                )
            ).scalar_one_or_none()
        raw = yaml.safe_load(str(text)) if text is not None else None
        tools = raw.get("tools") if isinstance(raw, dict) else None
        return [str(t) for t in tools] if isinstance(tools, list) else []
