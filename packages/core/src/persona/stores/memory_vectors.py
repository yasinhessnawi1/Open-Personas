"""The second vector of a stored memory, for a search in many languages (R9-504).

``embedding`` holds the vector of the English model, as always. ``embedding_wide`` holds one of
:mod:`persona.stores.many_languages` beside it, and ``embedding_wide_of`` says which model made
it from which text (:func:`made_from`). A vector counts only while that is still true, so a
text that an older version of the app changed does not keep the vector of its old words.

``PERSONA_MEMORY_MANY_LANGUAGES`` goes in three steps:

- ``off``: the English model only.
- ``write``: the api gives every memory its second vector, stored and new ones, in the background
  (:mod:`persona.stores.memory_vectors_fill`). Searches use the English one.
- ``search``: searches use the wide vector. Up to three memories of the last ten minutes may still
  wait for theirs and come last. With more, or an older one, the search uses the English vectors
  instead. How often that happens is in the log, once an hour.

A save never computes the second vector: it stores a memory as it always did, and wakes the
keeper. So no turn waits for the model, and nothing about saving, stopping or forgetting changes.
Every memory keeps its English vector, so ``off`` is the whole way back.
"""

from __future__ import annotations

import asyncio
import threading
import time
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Protocol

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from persona.logging import get_logger
from persona.stores.many_languages import (
    DIMENSION,
    ModelNotReadyError,
    WrongProcessorError,
    shared_model,
)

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
    "memory_was_saved",
    "wide_relevance",
]

_log = get_logger("stores.memory_vectors")

WIDE_DIM: Final = DIMENSION

#: How much relevance one unit of cosine distance costs with the wide model. Its distances lie
#: close together: an unrelated memory is about 0.2 away, where the English model says 0.6. Recall
#: adds relevance to recency and importance, so the reading has to be spread as it was, or the
#: newest memory would beat the right one. Held to real texts by ``test_memory_models_live``.
RELEVANCE_PER_DISTANCE: Final = 2.3

#: How often a process says how many searches were English ones.
_REPORT_S: Final = 3600.0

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

    @property
    def ready(self) -> bool:
        """Whether it can answer now, without loading anything first."""
        ...

    def questions(self, texts: Sequence[str]) -> list[list[float]]: ...

    def texts(self, texts: Sequence[str]) -> list[list[float]]: ...


def made_from(model_key: str, content_hash: str) -> str:
    """What ``embedding_wide_of`` says of a vector that belongs to its text."""
    return f"{model_key}:{content_hash}"


def wide_relevance(distance: float) -> float:
    """How relevant a memory at this distance is, on the scale recall was tuned on."""
    return min(1.0, max(0.0, 1.0 - RELEVANCE_PER_DISTANCE * distance))


#: Set when a memory was saved here, so the keeper of this process need not wait for its next look.
memory_was_saved: Final = threading.Event()


class SearchCount:
    """Says once an hour how many searches had to be English ones, when any had to be."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._began = clock()
        self._all = self._english = 0

    def add(self, *, in_english: bool) -> None:
        with self._lock:
            self._all += 1
            self._english += in_english
            if self._clock() - self._began < _REPORT_S:
                return
            every, english = self._all, self._english
            self._all = self._english = 0
            self._began = self._clock()
        if english:
            _log.warning(
                "{n} of {all} memory searches in the last hour were English ones, because "
                "memories waited for their many-language vector or the model was not there",
                n=english,
                all=every,
            )


#: The searches of this process.
_searches: Final = SearchCount()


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
    """

    def __init__(
        self,
        step: ManyLanguages | None = None,
        model: WideModel | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.step = ManyLanguagesSettings().many_languages if step is None else step
        self._model: WideModel = shared_model() if model is None else model
        self._clock = clock
        self._rest_until = 0.0

    @property
    def model_key(self) -> str:
        return self._model.key

    def saved(self) -> None:
        """A memory was committed without its second vector."""
        if self.step is not ManyLanguages.OFF:
            memory_was_saved.set()

    def searched(self, *, in_english: bool) -> None:
        """Count a search that found something, in the last step."""
        if self.step is ManyLanguages.SEARCH:
            _searches.add(in_english=in_english)

    def for_question(self, text: str) -> list[float] | None:
        """The vector to search with, in the last step.

        Never loads the model on an event loop: another thread may be loading it for seconds, and
        all turns would wait. The search is an English one until it is there.
        """
        if self.step is not ManyLanguages.SEARCH or self._clock() < self._rest_until:
            return None
        if _on_an_event_loop() and not self._model.ready:
            return None
        found = self._try(text)
        if found is None:
            self._rest_until = self._clock() + _TRY_AGAIN_S
        return found

    def warm(self) -> None:
        """Load the model now, if searches will use it."""
        if self.step is ManyLanguages.SEARCH:
            self._try("warm up")

    def _try(self, text: str) -> list[float] | None:
        try:
            [vector] = self._model.questions([text])
        except WrongProcessorError:
            return None  # the model said so once, for the whole process
        except ModelNotReadyError as exc:
            reason = str(exc)
        except Exception as exc:  # noqa: BLE001 - the memories are found without it
            reason = type(exc).__name__  # the message could quote the text
        else:
            if len(vector) == WIDE_DIM:
                return vector
            reason = "vectors of the wrong length"
        _log.warning("memories go on with the English search model: {why}", why=reason)
        return None
