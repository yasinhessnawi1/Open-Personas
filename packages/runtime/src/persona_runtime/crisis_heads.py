"""The fitted heads of the crisis encoder as a small file (R9-492).

Fitting the heads means encoding the whole few-shot set, which took seconds after every start, and
until it was done a message was checked by its words alone. So the result ships next to the set, as
plain JSON numbers. The file says what it was fitted on: the sentence model, a hash of the few-shot
file, the settings of the fit and what the text normalisation does. It also has a checksum over its
weights. :func:`read_heads` refuses a file that is broken, altered or fitted on something else, and
the encoder then fits by itself, as it does without a file.

NOT recorded: the revision of the sentence model. It is loaded by its name alone, and which revision
that gives is not known before the model is loaded, nor said by the model after it.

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

#: Far above any weight or intercept a fit gives (about 10). It also refuses infinity and NaN.
_LARGEST: Final = 1_000.0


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


def _number(raw: Any) -> float:  # noqa: ANN401 (parsed JSON, checked here)
    if isinstance(raw, bool) or not isinstance(raw, int | float) or not abs(raw) <= _LARGEST:
        msg = "a weight that is no number a fit gives"
        raise HeadsFileError(msg)
    return float(raw)


def _head(raw: Any, dimension: int) -> LinearHead:  # noqa: ANN401 (parsed JSON, checked here)
    head = LinearHead(tuple(_number(w) for w in raw["weights"]), _number(raw["intercept"]))
    if len(head.weights) != dimension:
        msg = f"a head with {len(head.weights)} weights, not {dimension}"
        raise HeadsFileError(msg)
    return head


def _checksum(distress: LinearHead, explicit: LinearHead) -> str:
    """SHA-256 of the numbers in their order, so a changed sign or two swapped heads show."""
    numbers = [[head.intercept, *head.weights] for head in (distress, explicit)]
    return hashlib.sha256(json.dumps(numbers).encode()).hexdigest()


def read_heads(
    package: str,
    *,
    fitted_on: Mapping[str, object],
    dimension: int,
    resource: str = HEADS_RESOURCE,
) -> tuple[LinearHead, LinearHead]:
    """The distress head and the explicit head, with ``dimension`` weights each.

    Raises:
        HeadsFileError: the file is missing, broken or altered, or ``fitted_on`` is not what it
            says. No other error: that one leads to a fresh fit.
    """
    try:
        raw = json.loads(resources.files(package).joinpath(resource).read_text("utf-8"))
        found = raw["fitted_on"]
        differs = sorted(key for key, value in fitted_on.items() if found[key] != value)
        heads = (_head(raw["distress"], dimension), _head(raw["explicit"], dimension))
        altered = raw["sha256"] != _checksum(*heads)
    except (OSError, ValueError, LookupError, TypeError, ArithmeticError, RecursionError) as exc:
        msg = f"{resource} cannot be read: {type(exc).__name__}: {exc}"
        raise HeadsFileError(msg) from exc
    if differs:
        msg = f"{resource} was fitted on another {', '.join(differs)}"
        raise HeadsFileError(msg)
    if altered:
        msg = f"{resource} has other weights than it was written with"
        raise HeadsFileError(msg)
    return heads


def heads_as_json(
    distress: LinearHead, explicit: LinearHead, *, fitted_on: Mapping[str, object]
) -> str:
    """The content of the file."""

    def rounded(head: LinearHead) -> LinearHead:
        weights = tuple(round(float(w), _DIGITS) for w in head.weights)
        return LinearHead(weights, round(float(head.intercept), _DIGITS))

    def plain(head: LinearHead) -> dict[str, object]:
        return {"intercept": head.intercept, "weights": list(head.weights)}

    distress, explicit = rounded(distress), rounded(explicit)
    content = {
        "fitted_on": dict(fitted_on),
        "sha256": _checksum(distress, explicit),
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
