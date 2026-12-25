"""The extractor's typed failure (R9-254).

The extractor used to turn output it could not read into an empty result, which the
synthesis job could not tell from "this stretch held nothing worth keeping": it
advanced its marker and the stretch was lost from memory for good. The two cases are
now different results. "Parsed and held no candidates" is still an empty tuple; "could
not be parsed" or "was cut off" is this error, which the synthesis job retries.

The error carries no model output and no conversation text: it becomes the job's
``last_error`` and log lines.
"""

from __future__ import annotations

from enum import StrEnum

from persona.errors import PersonaError

__all__ = ["ExtractionFailure", "ExtractionOutputError"]


class ExtractionFailure(StrEnum):
    """Why the extractor's output could not be used."""

    #: The reply was empty, was not JSON, or was JSON with its content outside a candidates list.
    UNPARSEABLE = "unparseable"
    #: The reply was not JSON and the call spent its whole output cap: it was cut off.
    CUT_OFF = "cut_off"


class ExtractionOutputError(PersonaError):
    """The extractor's output could not be parsed, or was cut off (R9-254).

    Not a :class:`~persona.errors.PermanentJobError`: a later try of the same window
    can succeed, so the synthesis job retries it under its own retry policy.

    Args:
        failure: Which of the two failures it was.
        interaction_id: The interaction whose window was being read (an id, no text).
    """

    def __init__(self, *, failure: ExtractionFailure, interaction_id: str) -> None:
        super().__init__(
            "extraction output could not be parsed",
            context={"failure": failure.value, "interaction_id": interaction_id},
        )
        self.failure = failure
        self.interaction_id = interaction_id
