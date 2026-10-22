"""The ways a file read or edit is refused (Spec FV0).

Each error carries a sentence for the person or persona, and typed fields for the caller.
The api answers them as: stale 409 (with the head), unsupported 422, too large 413, consent
required 403, would damage 422. A persona's tool returns them as a structured refusal.
"""

from __future__ import annotations

from persona.errors import PersonaError
from persona.files.limits import edit_byte_cap
from persona.files.model import FILE_EDIT_UPLOADS_CAPABILITY
from persona.files.refusals import (
    DAMAGE_REASONS,
    REFUSAL_SENTENCES,
    UNSUPPORTED_REASONS,
    DamageReason,
    UnsupportedReason,
)

__all__ = [
    "FileEditConsentRequiredError",
    "FileEditWouldDamageError",
    "FileTooLargeError",
    "StaleFileVersionError",
    "UnsupportedFileOperationError",
]


class StaleFileVersionError(PersonaError):
    """The edit was based on a version that is no longer the head (D-FV0-19).

    Nothing was changed. ``head_version`` is the current head, to read again from.
    """

    def __init__(self, *, file_id: str, base_version: int, head_version: int) -> None:
        super().__init__(
            "The file changed since that version; read it again and redo the edit.",
            context={
                "file_id": file_id,
                "base_version": str(base_version),
                "head_version": str(head_version),
            },
        )
        self.file_id = file_id
        self.base_version = base_version
        self.head_version = head_version


class UnsupportedFileOperationError(PersonaError):
    """This operation cannot be applied to this file as asked; other operations can.

    ``operation_number`` is the refused operation's place in the edit, from 1; nothing was
    changed.
    """

    def __init__(
        self,
        *,
        kind: str,
        reason: UnsupportedReason,
        op: str = "",
        operation_number: int | None = None,
        detail: str = "",
    ) -> None:
        if reason not in UNSUPPORTED_REASONS:
            msg = f"not an unsupported-operation reason: {reason}"
            raise ValueError(msg)
        sentence = REFUSAL_SENTENCES[reason]
        context = {"kind": kind, "reason": reason, "op": op}
        if operation_number is not None:
            if operation_number < 1:
                msg = "operations are numbered from 1"
                raise ValueError(msg)
            context["operation_number"] = str(operation_number)
        if detail:
            context["detail"] = detail
        super().__init__(sentence, context=context)
        self.kind = kind
        self.reason: UnsupportedReason = reason
        self.op = op
        self.operation_number = operation_number


class FileEditWouldDamageError(PersonaError):
    """The file holds something an edit would lose or falsify, so it cannot be edited.

    It can still be read and downloaded. Nothing was changed.
    """

    def __init__(self, *, kind: str, reason: DamageReason) -> None:
        if reason not in DAMAGE_REASONS:
            msg = f"not a damage reason: {reason}"
            raise ValueError(msg)
        super().__init__(REFUSAL_SENTENCES[reason], context={"kind": kind, "reason": reason})
        self.kind = kind
        self.reason: DamageReason = reason


class FileTooLargeError(PersonaError):
    """The file is larger than an edit opens (5 MiB for text kinds, 25 MiB for the rest)."""

    def __init__(self, *, kind: str, size_bytes: int) -> None:
        max_bytes = edit_byte_cap(kind)
        super().__init__(
            f"This file is too large to edit here (the limit is {max_bytes // (1024 * 1024)} "
            "MB for this type); it can still be read and downloaded.",
            context={"kind": kind, "size_bytes": str(size_bytes), "max_bytes": str(max_bytes)},
        )
        self.kind = kind
        self.size_bytes = size_bytes
        self.max_bytes = max_bytes


class FileEditConsentRequiredError(PersonaError):
    """A persona tried to edit a file the user uploaded without the capability (D-FV0-24).

    The user grants :data:`FILE_EDIT_UPLOADS_CAPABILITY` to the persona to allow it.
    """

    def __init__(self, *, persona_id: str, file_id: str) -> None:
        super().__init__(
            "This file was uploaded by the user, so the persona may edit it only once the "
            f"user allows that, by granting the persona '{FILE_EDIT_UPLOADS_CAPABILITY}' "
            "(edit uploaded files) in its tools.",
            context={
                "persona_id": persona_id,
                "file_id": file_id,
                "capability": FILE_EDIT_UPLOADS_CAPABILITY,
            },
        )
        self.persona_id = persona_id
        self.file_id = file_id
        self.capability = FILE_EDIT_UPLOADS_CAPABILITY
