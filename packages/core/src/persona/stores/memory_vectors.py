"""The second vector of a stored memory, for a search in many languages (R9-504).

``embedding`` holds the vector of the English model, as always. ``embedding_wide`` holds one of
:mod:`persona.stores.many_languages` beside it, and ``embedding_wide_of`` says which model made
it from which text (:func:`made_from`). A vector counts only while that is still true, so a
text that an older version of the app changed does not keep the vector of its old words.

``PERSONA_MEMORY_MANY_LANGUAGES`` goes in three steps:

- ``off``: the English model only.
- ``write``: new memories get both vectors, searches use the English one. The stored ones are
  filled in by the app itself (:mod:`persona.stores.memory_vectors_fill`).
- ``search``: searches use the wide vector. Where a persona still has a memory without one, the
  search uses the English vectors instead, so no memory is ever left out.

Every memory keeps its English vector, so ``off`` is the whole way back.
"""

from __future__ import annotations

import asyncio
import time
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Protocol

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from persona.logging import get_logger
from persona.stores.many_languages import DIMENSION, ModelNotReadyError, shared_model

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

__all__ = [
    "RELEVANCE_PER_DISTANCE",
    "WIDE_DIM",
    "ManyLanguages",
    "ManyLanguagesSettings",
    "WideModel",
    "WideVectors",
    "made_from",
    "wide_relevance",
]

_log = get_logger("stores.memory_vectors")

WIDE_DIM: Final = DIMENSION

#: How much relevance one unit of cosine distance costs with the wide model. Its distances lie
#: close together: an unrelated memory is about 0.2 away, where the English model says 0.6. Recall
#: adds relevance to recency and importance, so the reading has to be spread as it was, or the
#: newest memory would beat the right one. Held to real texts by ``test_memory_models_live``.
RELEVANCE_PER_DISTANCE: Final = 2.3

#: How many characters one save computes itself, about two pieces of the model and two seconds.
#: The keeper does the rest a moment later.
_AT_ONCE: Final = 4000

#: After the model could not be used, how long it is left alone.
_TRY_AGAIN_S: Final = 300.0


class ManyLanguages(StrEnum):
    """How far the search in many languages is switched on."""

    OFF = "off"
    WRITE = "write"
    SEARCH = "search"


class ManyLanguagesSettings(BaseSettings):
    """``PERSONA_MEMORY_MANY_LANGUAGES``: ``off`` (default), ``write`` or ``search``."""

    model_config = SettingsConfigDict(
        env_prefix="PERSONA_MEMORY_", extra="ignore", env_ignore_empty=True
    )

    many_languages: ManyLanguages = Field(default=ManyLanguages.OFF)


class WideModel(Protocol):
    """A model that encodes questions and stored texts in two ways."""

    @property
    def key(self) -> str: ...

    def questions(self, texts: Sequence[str]) -> list[list[float]]: ...

    def texts(self, texts: Sequence[str]) -> list[list[float]]: ...


def made_from(model_key: str, content_hash: str) -> str:
    """What ``embedding_wide_of`` says of a vector that belongs to its text."""
    return f"{model_key}:{content_hash}"


def wide_relevance(distance: float) -> float:
    """How relevant a memory at this distance is, on the scale recall was tuned on."""
    return min(1.0, max(0.0, 1.0 - RELEVANCE_PER_DISTANCE * distance))


def _on_an_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


class WideVectors:
    """The wide model behind the setting. Never raises: ``None`` means "use the English one".

    Args:
        step: How far it is switched on. ``None`` reads the setting.
        model: The model. ``None`` is the one this process shares.
        stores: Whether saves here compute the vector. A process that only searches leaves it
            to the keeper in the api.
    """

    def __init__(
        self,
        step: ManyLanguages | None = None,
        model: WideModel | None = None,
        *,
        stores: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.step = ManyLanguagesSettings().many_languages if step is None else step
        self._model: WideModel = shared_model() if model is None else model
        self._stores = stores
        self._clock = clock
        self._rest_until = 0.0

    @property
    def model_key(self) -> str:
        return self._model.key

    def for_texts(self, texts: Sequence[str]) -> list[list[float] | None]:
        """Vectors to store beside the English ones, from the second step on.

        ``None`` leaves a text to the keeper: what is too long for a save to wait for, and
        everything when an event loop runs in this thread, where all other turns would wait.
        """
        nothing: list[list[float] | None] = [None] * len(texts)
        if self.step is ManyLanguages.OFF or not self._stores or _on_an_event_loop():
            return nothing
        fits = 0
        room = _AT_ONCE
        while fits < len(texts) and len(texts[fits]) <= room:
            room -= len(texts[fits])
            fits += 1
        made = self._try(self._model.texts, texts[:fits]) if fits else None
        return nothing if made is None else [*made, *nothing[fits:]]

    def for_question(self, text: str) -> list[float] | None:
        """The vector to search with, in the last step."""
        if self.step is not ManyLanguages.SEARCH:
            return None
        found = self._try(self._model.questions, [text])
        return found[0] if found else None

    def warm(self) -> None:
        """Load the model now, if it will be used."""
        if self.step is not ManyLanguages.OFF:
            self._try(self._model.questions, ["warm up"])

    def _try(
        self, encode: Callable[[Sequence[str]], list[list[float]]], texts: Sequence[str]
    ) -> list[list[float]] | None:
        if self._clock() < self._rest_until:
            return None
        try:
            vectors = encode(texts)
        except ModelNotReadyError as exc:
            reason = str(exc)
        except Exception as exc:  # noqa: BLE001 - a memory is saved and found without it
            reason = type(exc).__name__  # the message could quote the text
        else:
            if all(len(vector) == WIDE_DIM for vector in vectors):
                return vectors
            reason = "vectors of the wrong length"
        self._rest_until = self._clock() + _TRY_AGAIN_S
        _log.warning("memories go on with the English search model: {why}", why=reason)
        return None
