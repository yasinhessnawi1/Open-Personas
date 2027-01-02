"""What a prepared turn remembers: the chat's recall, which says so when it failed.

:func:`~persona_runtime.retrieval.retrieve_context` does the work, as it does for a chat. Around
it stand three things a chat does not have, because there a model call follows and here the
caller is told what happened:

- An error in one search does not end the turn. The others still count, and the result says
  that something failed.
- The first message of a new chat always gets the newest memories, with the unified recall too,
  which has no place of its own for them. "What did we talk about last time?" is like none of
  them in meaning. When the unified recall's gate says that nothing fits, nothing is added.
- The memories have an order, for a prompt with room for only some of them: the best hit, the
  newest, the next best, the next newest, and so on.
"""

from __future__ import annotations

from itertools import chain, zip_longest
from typing import TYPE_CHECKING, Any, NamedTuple

from persona.logging import get_logger

from persona_runtime.prompt import GraphContext
from persona_runtime.retrieval import MIN_RECENCY, retrieve_context
from persona_runtime.unified_recall import UnifiedProjection

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from persona.schema.chunks import PersonaChunk
    from persona.stores.protocol import MemoryStore

    from persona_runtime.prompt import RetrievedContext
    from persona_runtime.retrieval import EpisodicSearch

__all__ = ["PreparedRecall", "recall_for_prepared_turn"]

_log = get_logger("runtime.prepared_recall")


class PreparedRecall(NamedTuple):
    """What was recalled, and whether a search raised an error on the way."""

    context: RetrievedContext
    failed: bool


class _Failures:
    """Whether recall failed in this turn."""

    def __init__(self) -> None:
        self.any = False

    def add(self, error: Exception) -> None:
        self.any = True
        # The type only: a database error quotes the statement's values, which are the user's.
        _log.warning("recall failed for a prepared turn error={kind}", kind=type(error).__name__)


class _SteadyEpisodic:
    """The episodic store, but a search that raises finds nothing and is noted."""

    def __init__(self, store: MemoryStore, failures: _Failures) -> None:
        self._store = store
        self._failures = failures

    def query(self, persona_id: str, query: str, top_k: int) -> list[PersonaChunk]:
        try:
            return self._store.query(persona_id, query, top_k)
        except Exception as exc:  # noqa: BLE001 - the answer must still come
            self._failures.add(exc)
            return []

    def recent(self, persona_id: str, limit: int) -> list[PersonaChunk]:
        try:
            return self._store.recent(persona_id, limit)
        except Exception as exc:  # noqa: BLE001 - the answer must still come
            self._failures.add(exc)
            return []

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 - whatever the store has
        return getattr(self._store, name)


class _SteadyAuthored:
    """The persona's own facts or views, in the order they are stored when a search raises.

    They are who the persona is and not what it remembers, so this is no failed recall.
    """

    def __init__(self, store: MemoryStore) -> None:
        self._store = store

    def query(self, persona_id: str, query: str, top_k: int) -> list[PersonaChunk]:
        try:
            return self._store.query(persona_id, query, top_k)
        except Exception as exc:  # noqa: BLE001 - the answer must still come
            _log.warning("a search of a persona's text failed error={k}", k=type(exc).__name__)
            return self._store.get_all(persona_id)[:top_k]

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 - whatever the store has
        return getattr(self._store, name)


def recall_for_prepared_turn(
    stores: Mapping[str, MemoryStore],
    persona_id: str,
    message: str,
    *,
    history_turns: int,
    graph_retrieval: Callable[[str], GraphContext] | None = None,
    unified_recall: Callable[[str], UnifiedProjection] | None = None,
    core_block_provider: Callable[[], str | None] | None = None,
) -> PreparedRecall:
    """Recall for one prepared turn. The arguments are those of ``retrieve_context``."""
    failures = _Failures()
    episodic = _SteadyEpisodic(stores["episodic"], failures)
    ranked: list[PersonaChunk] = []
    newest: list[PersonaChunk] = []

    def graph(query: str) -> GraphContext:
        assert graph_retrieval is not None
        try:
            found = graph_retrieval(query)
        except Exception as exc:  # noqa: BLE001 - the answer must still come
            failures.add(exc)
            return GraphContext()
        # A wrapper that caught the error itself says so, and has logged it.
        failures.any = failures.any or found.failed
        return found

    def unified(query: str) -> UnifiedProjection:
        assert unified_recall is not None
        found = unified_recall(query)
        failures.any = failures.any or found.failed
        ranked.extend(found.episodic)
        if found.abstained or history_turns:
            return found
        newest.extend(episodic.recent(persona_id, MIN_RECENCY))
        shown = {i for c in found.episodic for i in (c.id, *(c.member_ids or ()))}
        missing = [c for c in reversed(newest) if c.id not in shown]
        return UnifiedProjection(
            episodic=[*found.episodic, *missing],
            episodic_recalled_ids=found.episodic_recalled_ids,
            graph=found.graph,
            failed=found.failed,
        )

    def searched(search: EpisodicSearch) -> None:
        ranked.extend(search.similar)
        newest.extend(search.recent)

    steady: dict[str, Any] = {
        **stores,
        "self_facts": _SteadyAuthored(stores["self_facts"]),
        "worldview": _SteadyAuthored(stores["worldview"]),
        "episodic": episodic,
    }
    context = retrieve_context(
        steady,
        persona_id,
        message,
        history_turns=history_turns,
        graph_retrieval=graph if graph_retrieval is not None else None,
        core_block_provider=core_block_provider,
        unified_recall=unified if unified_recall is not None else None,
        on_episodic_search=searched,
    )
    order = _best_first(context.episodic, ranked, newest)
    return PreparedRecall(
        context.model_copy(update={"episodic_best_first": order}), failed=failures.any
    )


def _best_first(
    shown: Sequence[PersonaChunk], ranked: Sequence[PersonaChunk], newest: Sequence[PersonaChunk]
) -> tuple[str, ...]:
    """The ids of ``shown``, the one to keep longest first."""
    place: dict[str, int] = {}
    for chunk in chain.from_iterable(zip_longest(ranked, newest)):
        if chunk is not None:
            place.setdefault(chunk.id, len(place))

    def of(chunk: PersonaChunk) -> int:
        # A summary that stands for older memories has the place of the best of them.
        return min(place.get(i, len(place)) for i in (chunk.id, *(chunk.member_ids or ())))

    return tuple(c.id for c in sorted(shown, key=of))
