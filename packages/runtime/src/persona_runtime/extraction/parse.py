"""Lenient JSON → ``ExtractionCandidate`` parsing (Spec K2, T2).

The floor-model-friendly half of the structured-output contract (D-10-1): no
provider ``response_format`` dependency — the model returns JSON text and this
parses it. **Lenient and never-raising** (the authoring-parse posture): a
malformed candidate is dropped, unparseable output yields no candidates. Better
to extract nothing than to crash an off-critical-path synthesis pass.

R9-254: "parsed and held no candidates" and "could not be parsed" are different
results. :func:`parse_extraction` says which one it was (``ParsedExtraction.parsed``),
so the extractor can report unreadable output as a failure instead of an empty answer
and synthesis does not mark an unread window as synthesised. R9-357 draws that line by
what the reply says, not by its form: one plain sentence saying there is nothing to extract
is an empty answer, and JSON that holds something under another name than ``candidates`` is
not. :func:`parse_candidates` keeps the old lenient shape for callers that only want the
candidates.

The grounded-extraction invariant rides for free: ``ExtractionCandidate`` requires
a non-empty ``evidence_span`` at construction, so an ungrounded item raises
``ValidationError`` here and is dropped rather than entering the graph (criterion 5).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from persona.extraction import EntityMention, ExtractionCandidate, ProposedRelation
from persona.graph.models import LinkType, NodeKind
from persona.graph.protocol import UpdateIntent
from persona.logging import get_logger
from persona.wellbeing import WellbeingCategory
from pydantic import ValidationError

__all__ = ["ParsedExtraction", "parse_candidates", "parse_extraction"]

_logger = get_logger("extraction.parse")

#: What there is none of, with at most two words saying it would be worth keeping.
_KEEPABLE = (
    r"(?:(?:durable|lasting|memorable|extractable|candidate) ){0,2}"
    r"(?:candidates?|facts?|knowledge|information)"
)

#: The whole reply is one short sentence saying there is nothing to extract (R9-357). Narrow
#: on purpose: a reply it does not know is retried, a wrong match would lose a window for good.
#: So no colon, comma or second sentence may follow, where a fact could stand; only words
#: about remembering may stand before the noun ("no prior coding knowledge" is a fact); and
#: nothing a refusal could say matches: "can't", "unable to", "won't", "could not extract".
_NOTHING = re.compile(
    r"(?:sorry,? )?"
    r"(?:none|nothing"
    r"|(?:there (?:is|are|was|were) |i (?:found|see) )?"
    rf"(?:nothing|no {_KEEPABLE})"
    r"(?: (?:to extract|to remember|to record|found|here))?"
    rf"|i (?:could not|couldn't|did not|didn't) find (?:anything|any {_KEEPABLE})"
    r")[.!]?",
    re.IGNORECASE,
)

#: Keys only a candidate has: an object with one is a candidate outside its list.
_CANDIDATE_KEYS = frozenset({"concept_name", "content", "evidence_span"})


def _strip_code_fences(text: str) -> str:
    """Strip a leading/trailing markdown code fence (```json ... ```), if present."""
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    # Drop the first fence line (``` or ```json) and a trailing fence.
    body = stripped.split("\n", 1)[1] if "\n" in stripped else ""
    if body.rstrip().endswith("```"):
        body = body.rstrip()[: -len("```")]
    return body.strip()


def _coerce_entity_mentions(raw: object) -> tuple[EntityMention, ...]:
    if not isinstance(raw, list):
        return ()
    mentions: list[EntityMention] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            mentions.append(EntityMention(surface=item))
    return tuple(mentions)


def _coerce_wellbeing(raw: object) -> WellbeingCategory | None:
    """Map a category string to the enum; an unknown value falls back to untagged.

    A bad tag must not lose grounded knowledge — the candidate is kept, untagged
    (K4 governs only what carries a *valid* tag; an invalid one is no tag).
    """
    if not isinstance(raw, str):
        return None
    try:
        return WellbeingCategory(raw)
    except ValueError:
        _logger.warning("unknown wellbeing_category dropped to untagged", category=raw)
        return None


def _coerce_update_intent(raw: object) -> UpdateIntent:
    if not isinstance(raw, str):
        return UpdateIntent.NONE
    try:
        return UpdateIntent(raw)
    except ValueError:
        return UpdateIntent.NONE


def _coerce_proposed_relations(raw: object) -> tuple[ProposedRelation, ...]:
    """Build temporal/causal relations; drop anything malformed or non-K2-assertable.

    A relation with a missing/empty ``target_concept`` or a non-temporal/causal
    ``link_type`` (the ``ProposedRelation`` boundary rejects SEMANTIC/ENTITY) is
    dropped — the candidate itself is kept.
    """
    if not isinstance(raw, list):
        return ()
    relations: list[ProposedRelation] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        link_raw = item.get("link_type")
        if not isinstance(link_raw, str):
            continue
        try:
            link_type = LinkType(link_raw)
        except ValueError:
            continue
        try:
            relations.append(
                ProposedRelation(
                    target_concept=item.get("target_concept", ""),
                    link_type=link_type,
                    reason=item.get("reason"),
                )
            )
        except ValidationError:
            # Empty target_concept, or a non-temporal/causal link the boundary rejects.
            continue
    return tuple(relations)


def _build_candidate(obj: dict[str, Any]) -> ExtractionCandidate | None:
    """Build one candidate from a parsed dict, or ``None`` if it is malformed."""
    try:
        node_kind = NodeKind(obj["node_kind"])
    except (KeyError, ValueError):
        return None
    try:
        return ExtractionCandidate(
            concept_name=obj.get("concept_name", ""),
            content=obj.get("content", ""),
            node_kind=node_kind,
            evidence_span=obj.get("evidence_span", ""),
            entity_mentions=_coerce_entity_mentions(obj.get("entity_mentions")),
            wellbeing_category=_coerce_wellbeing(obj.get("wellbeing_category")),
            update_intent=_coerce_update_intent(obj.get("update_intent")),
            update_target_hint=obj.get("update_target_hint"),
            proposed_relations=_coerce_proposed_relations(obj.get("proposed_relations")),
        )
    except ValidationError:
        # Missing/empty concept/content/evidence_span (the grounding invariant) —
        # drop the candidate rather than admit ungrounded knowledge.
        return None


@dataclass(frozen=True)
class ParsedExtraction:
    """What the parser made of the extractor's output (R9-254).

    Attributes:
        parsed: ``True`` when the output held candidates or said there are none. ``False``
            when it was empty, not JSON (which includes JSON cut off part way through), or
            JSON with content that is not in a list of candidates.
        candidates: The well-formed candidates; always empty when ``parsed`` is false.
    """

    parsed: bool
    candidates: tuple[ExtractionCandidate, ...] = ()


_UNPARSED = ParsedExtraction(parsed=False)


def _build_all(raw_items: list[Any]) -> tuple[ExtractionCandidate, ...]:
    built: list[ExtractionCandidate] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        candidate = _build_candidate(item)
        if candidate is not None:
            built.append(candidate)
    return tuple(built)


def _holds_something_else(loaded: object) -> bool:
    """Whether JSON without a candidates list still carries content (R9-357).

    ``{"facts": [...]}`` or one bare candidate does: reading it as "no candidates" would mark
    the window synthesised and lose it. ``{}`` and ``{"notes": "nothing here"}`` do not.
    """
    if not isinstance(loaded, dict):
        return False
    return not _CANDIDATE_KEYS.isdisjoint(loaded) or any(
        isinstance(value, dict | list) and value for value in loaded.values()
    )


def _reports_an_error(loaded: object) -> bool:
    """Whether the reply is an error object, such as ``{"error": "I cannot ..."}`` (R9-357).

    A refusal in JSON read nothing. Only an error whose text says there is nothing to extract
    is an answer; an empty ``error`` is none at all.
    """
    error = loaded.get("error") if isinstance(loaded, dict) else None
    if isinstance(error, str):
        error = error.strip()
        return bool(error) and _NOTHING.fullmatch(error) is None
    return bool(error)


def parse_extraction(text: str) -> ParsedExtraction:
    """Parse the extractor's JSON output, saying whether it could be read. Never raises.

    Accepts ``{"candidates": [...]}`` (preferred) or a bare top-level array.
    Markdown code fences are stripped. Malformed candidates are dropped. Empty or
    non-JSON output is ``parsed=False``, except one sentence saying there is nothing to
    extract. Valid JSON of another shape is a readable answer that held no candidates,
    unless it carries content somewhere else or reports an error (``parsed=False``, R9-357).
    """
    body = _strip_code_fences(text)
    if not body:
        return _UNPARSED
    if _NOTHING.fullmatch(body):
        return ParsedExtraction(parsed=True)
    try:
        loaded: Any = json.loads(body)
    except (json.JSONDecodeError, ValueError):
        return _UNPARSED

    if isinstance(loaded, dict):
        raw_items = loaded.get("candidates")
    elif isinstance(loaded, list):
        raw_items = loaded
    else:
        raw_items = None
    candidates = _build_all(raw_items) if isinstance(raw_items, list) else ()
    if not candidates and _reports_an_error(loaded):
        return _UNPARSED
    if not isinstance(raw_items, list):
        return ParsedExtraction(parsed=not _holds_something_else(loaded))
    return ParsedExtraction(parsed=True, candidates=candidates)


def parse_candidates(text: str) -> tuple[ExtractionCandidate, ...]:
    """Parse the extractor's JSON output into candidates. Never raises.

    The lenient view of :func:`parse_extraction`: an empty tuple both when the output
    held no candidates and when it could not be parsed. Synthesis must not use it to
    decide whether a window was read (R9-254); the extractor uses ``parse_extraction``.
    """
    return parse_extraction(text).candidates
