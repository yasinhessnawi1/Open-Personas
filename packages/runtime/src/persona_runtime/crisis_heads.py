"""The fitted heads of the crisis encoder as a small file (R9-492).

Fitting the heads means encoding the whole few-shot set, which took seconds after every start, and
until it was done a message was checked by its words alone. So the result ships next to the set, as
plain JSON numbers. The file says what it was fitted on: the sentence model, a hash of the few-shot
file and the settings of the fit. :func:`read_heads` refuses a file that does not fit all three, and
the encoder then fits by itself, as it does without a file.

After a change of the few-shot file, the settings or the model, write the file again (it loads the
real model, so it takes a while the first time)::

    python -c "from persona_runtime.crisis_heads import write_heads; write_heads()"
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "HEADS_RESOURCE",
    "HeadsFileError",
    "LinearHead",
    "fewshot_hash",
    "heads_as_json",
    "read_heads",
    "write_heads",
]

HEADS_RESOURCE: Final = "crisis_heads.json"

#: Digits kept of each weight. Far finer than the scores, which are compared to two or three.
_DIGITS: Final = 8


class HeadsFileError(ValueError):
    """The file is missing or broken, or was fitted on something else."""


@dataclass(frozen=True)
class LinearHead:
    """A fitted logistic regression: one weight per dimension of a vector, and an intercept."""

    weights: tuple[float, ...]
    intercept: float

    def predict_proba(self, x: list[list[float]]) -> list[list[float]]:
        """``[1 - p, p]`` for each vector, like sklearn's method of that name."""
        rows = []
        for vector in x:
            z = self.intercept + math.fsum(w * v for w, v in zip(self.weights, vector, strict=True))
            # The two forms are equal; each is the one that cannot overflow on its side of zero.
            p = 1.0 / (1.0 + math.exp(-z)) if z >= 0 else math.exp(z) / (1.0 + math.exp(z))
            rows.append([1.0 - p, p])
        return rows


def fewshot_hash(package: str, resource: str) -> str:
    """SHA-256 of the few-shot file, the same whether a checkout has LF or CRLF."""
    raw = resources.files(package).joinpath(resource).read_bytes()
    return hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()


def _head(raw: Any) -> LinearHead:  # noqa: ANN401 (parsed JSON, checked here)
    head = LinearHead(tuple(float(w) for w in raw["weights"]), float(raw["intercept"]))
    if not head.weights or not all(math.isfinite(n) for n in (*head.weights, head.intercept)):
        msg = "a head without weights, or with one that is no number"
        raise HeadsFileError(msg)
    return head


def read_heads(
    package: str, *, fitted_on: Mapping[str, object], resource: str = HEADS_RESOURCE
) -> tuple[LinearHead, LinearHead]:
    """The distress head and the explicit head.

    Raises:
        HeadsFileError: the file is missing or broken, or ``fitted_on`` is not what it says.
    """
    try:
        raw = json.loads(resources.files(package).joinpath(resource).read_text("utf-8"))
        found = raw["fitted_on"]
        differs = sorted(key for key, value in fitted_on.items() if found[key] != value)
        heads = (_head(raw["distress"]), _head(raw["explicit"]))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        msg = f"{resource} cannot be read: {type(exc).__name__}: {exc}"
        raise HeadsFileError(msg) from exc
    if differs:
        msg = f"{resource} was fitted on another {', '.join(differs)}"
        raise HeadsFileError(msg)
    if len(heads[0].weights) != len(heads[1].weights):
        msg = f"{resource} has heads of two sizes"
        raise HeadsFileError(msg)
    return heads


def heads_as_json(
    distress: LinearHead, explicit: LinearHead, *, fitted_on: Mapping[str, object]
) -> str:
    """The content of the file."""

    def plain(head: LinearHead) -> dict[str, object]:
        return {
            "intercept": round(head.intercept, _DIGITS),
            "weights": [round(w, _DIGITS) for w in head.weights],
        }

    content = {
        "fitted_on": dict(fitted_on),
        "distress": plain(distress),
        "explicit": plain(explicit),
    }
    return json.dumps(content, indent=1) + "\n"


def write_heads() -> Path:
    """Fit the heads with the real model and write the shipped file, in a checkout."""
    from persona_runtime.crisis_encoder import CrisisEncoder

    encoder = CrisisEncoder()
    distress, explicit = encoder.fit_heads()
    path = Path(__file__).parent / "data" / HEADS_RESOURCE
    content = heads_as_json(distress, explicit, fitted_on=encoder.fitted_on())
    path.write_text(content, encoding="utf-8", newline="\n")
    return path
