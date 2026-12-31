"""Which embedding model the stored memories use, and how two models share one table (R9-504).

Every row of ``memory_chunks`` names the model that made its vector. Vectors of two models have
nothing to do with each other, so a search compares a query only with rows of the model that
embedded it. While rows of both are stored, :class:`~persona.stores.postgres.PostgresBackend`
searches once for each model and puts the answers together by distance.

That needs distances that mean the same. One model puts two unrelated texts at 0.5, the other
near 0.9, and thresholds above the store (what counts as the same memory, what a forget may
delete, when recall gives up) were chosen for the first. So each model has a scale that brings
its distances to those of :data:`BASE_MODEL`. It is one factor, so it never changes the order
within a model, and equal texts stay at 0.

Memories only. The knowledge graph has its own table, vectors and thresholds, and stays on the
base model; so does the topic split of the consolidation engine, which stores no vectors.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache
from typing import TYPE_CHECKING, Final, Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from persona.stores.embedder import SentenceTransformerEmbedder

if TYPE_CHECKING:
    from collections.abc import Mapping

    from persona.stores.embedder import Embedder

__all__ = [
    "BASE_MODEL",
    "MANY_LANGUAGES_MODEL",
    "MemoryModelSettings",
    "MemoryVectors",
]

#: The model every row was made with before there was a choice. It names the embedder that the
#: composition root injects, as the column always did.
BASE_MODEL: Final = "bge-small-en-v1.5"
#: Finds a memory in about fifty languages, where the base model knows English.
MANY_LANGUAGES_MODEL: Final = "paraphrase-multilingual-MiniLM-L12-v2"

ModelName = Literal["bge-small-en-v1.5", "paraphrase-multilingual-MiniLM-L12-v2"]


@dataclass(frozen=True)
class _Extra:
    """A model besides the base one."""

    hub_id: str
    #: Brings its cosine distances to those of the base model. Held to real texts by
    #: ``test_memory_models_live``.
    distance_scale: float


_EXTRAS: Mapping[str, _Extra] = {
    MANY_LANGUAGES_MODEL: _Extra(f"sentence-transformers/{MANY_LANGUAGES_MODEL}", 0.55),
}


class MemoryModelSettings(BaseSettings):
    """The model that new memories are stored with (``PERSONA_MEMORY_EMBEDDER_MODEL``).

    Attributes:
        embedder_model: Default: the base model, so nothing changes. Rows that are stored
            already are computed again by ``python -m persona_api.db.memory_vectors``; until
            then both kinds are found.
    """

    model_config = SettingsConfigDict(
        env_prefix="PERSONA_MEMORY_", extra="ignore", env_ignore_empty=True
    )

    embedder_model: ModelName = Field(default=BASE_MODEL)


@cache
def _shared_embedder(hub_id: str) -> SentenceTransformerEmbedder:
    """One instance for each model in a process; the weights load on first use."""
    return SentenceTransformerEmbedder(model_name=hub_id, device="cpu")


class MemoryVectors:
    """The models a memory table can hold, and the one that new rows get.

    Args:
        base: The injected embedder, which made every row named :data:`BASE_MODEL`.
        model: What new rows are stored with. ``None`` reads the setting.
        extras: Embedders for the other models, by name. ``None`` loads the real ones when
            they are first needed.
    """

    def __init__(
        self,
        base: Embedder,
        *,
        model: str | None = None,
        extras: Mapping[str, Embedder] | None = None,
    ) -> None:
        self.model = model if model is not None else MemoryModelSettings().embedder_model
        self._base = base
        self._extras = extras
        if self.model != BASE_MODEL and self.model not in _EXTRAS:
            msg = f"no such memory model: {self.model!r}"
            raise ValueError(msg)

    def knows(self, model: str) -> bool:
        """Whether rows of ``model`` can be searched."""
        return model == BASE_MODEL or model in _EXTRAS

    def embedder(self, model: str) -> Embedder:
        """The embedder that makes vectors of ``model``."""
        if model == BASE_MODEL:
            return self._base
        if self._extras is not None:
            return self._extras[model]
        return _shared_embedder(_EXTRAS[model].hub_id)

    def distance(self, model: str, cosine_distance: float) -> float:
        """``cosine_distance`` between two vectors of ``model``, as the base model would say it."""
        if model == BASE_MODEL:
            return cosine_distance
        return cosine_distance * _EXTRAS[model].distance_scale
