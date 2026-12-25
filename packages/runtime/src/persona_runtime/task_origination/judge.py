"""The model-backed standing-intent judge — step 2's precision layer (Spec A4, T5; A4-D-2).

The cue net (step 1) admits a turn; this judge decides. It is **conservative by construction**
(the no-accidental-tasks bar, criterion 3): it answers ``STANDING`` only when the user is
clearly asking the persona to take on ongoing/recurring work, and answers ``AMBIGUOUS`` —
never guesses ``STANDING`` — when unsure, on a malformed reply, or when the goal is missing.
Laments ("I always forget to call my mum"), figures of speech ("monitor lizards are
fascinating"), and information questions that merely mention a routine ("remind me how tall
the Eiffel Tower is") are NOT standing tasks; the guidance is engineered to reject them.

The judge never *creates* anything — it returns a verdict and, for standing intent, a minimal
draft (goal/scope, the done-when statements, a spend grant if one was offered, and the parsed
cadence). The cadence is
extracted here (an RFC-5545 RRULE or a one-time instant the model emits) and validated through the
parse-honesty boundary; it is anchored in ``default_timezone`` (Spec A4 — the config default until
K6's per-user timezone lands). A STANDING task with no representable cadence falls back to a
**run-once-now** one-time schedule (Option B: every confirmed task is schedule-backed and actually
executes — never an inert row), which the echo frames honestly and the user can make recurring.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

from persona.logging import get_logger
from persona.schema.conversation import ConversationMessage
from persona.tasks import Deliverable, DeliverableFormat, micros_from_dollars
from persona.tools.categories import ActionCategory

from persona_runtime.errors import ScheduleParseError
from persona_runtime.task_origination.draft import ContractDraft, GrantSpec, ParsedSchedule
from persona_runtime.task_origination.recognizer import StandingJudgment, StandingVerdict
from persona_runtime.task_origination.schedule import parse_one_time, parse_recurrence

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from persona.backends.protocol import ChatBackend

__all__ = ["JUDGE_PROMPT_VERSION", "ModelStandingIntentJudge", "deadline_from", "max_legs_from"]

_logger = get_logger("runtime.task_origination")

JUDGE_PROMPT_VERSION = "a4-judge-v6"

_SYSTEM_PROMPT = """\
You decide whether a user's message is asking YOU to take on a STANDING task — ongoing or \
recurring work they want you to keep doing on their behalf ("every morning…", "keep an eye \
on…", "over the next week…") — versus NOW_WORK (a one-off request to do right now) versus \
neither.

Be conservative and literal about intent. The following are NOT standing tasks:
- A lament or self-description ("I always forget to call my mum", "I keep losing track of my \
spending"). The user is venting, not delegating.
- A figure of speech or a topic that merely contains a routine word ("monitor lizards are \
fascinating", "every cloud has a silver lining").
- An information question that mentions time or routine ("remind me how tall the Eiffel \
Tower is" is a question to answer NOW, not a standing reminder).

Only answer "standing" when the user is clearly asking you to do ongoing/recurring work for \
them. When you are unsure, answer "ambiguous" — we will ask the user. NEVER guess "standing".

When the task is standing, extract WHEN it should run. Prefer a recurring cadence as an RFC-5545 \
RRULE ("every weekday at 7am" -> "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=7;BYMINUTE=0"; "every \
morning at 8" -> "FREQ=DAILY;BYHOUR=8;BYMINUTE=0"; "every 15 minutes" -> \
"FREQ=MINUTELY;INTERVAL=15"; "every 2 hours" -> "FREQ=HOURLY;INTERVAL=2"). If instead it is a \
single future moment ("next Monday at 9"), give a one-time ISO-8601 local datetime. Times are in \
the user's local timezone. Their current local time is given with the message: count a moment \
like "tomorrow at 9" from it, and take a time with no date as the next one to come. If no time \
is stated, omit both and do NOT invent a cadence.

State the DELIVERABLE: the shape the finished work should take. One of \
"findings_markdown" (findings with their sources, the default and the right answer for \
research), "prose" (a short written answer), "table" (rows and columns, for a comparison or \
a list), or "file" (something the user opens; give the filename). Use what the user asked \
for; when they did not say, use "findings_markdown".

If the user set a LIMIT on the work, state it: "deadline" is the local datetime after which \
you stop ("work on this until Friday at five"); "max_legs" is the most work sessions you may \
spend ("give it at most ten goes"). Omit both when the user set no such limit; never invent one.

State DONE WHEN: one to five short statements that say when the task is complete, each one \
checkable from the task's own output ("a fare under 500 USD is reported", "every repo has a one \
line summary", "the brief names its sources"). Whoever runs the task re-reads these on every \
step, so they anchor what "finished" means. Keep each under a sentence.

The goal, scope and done-when statements must be SELF-CONTAINED. Whoever runs this task later \
sees ONLY these fields — never this conversation. So never point at information you have not \
written down: no "the specified X", "the description above", "as described", "the given list". \
If the user gave you the detail that makes the task doable — a description to match, a list, a \
source, a format, a name — put that detail IN the goal or scope, in full. Prefer a longer goal \
that can be acted on over a short one that refers to something the runner cannot see.

Reply with ONLY a JSON object, no prose:
{"verdict": "standing"|"now_work"|"ambiguous", \
"goal": "<the objective, self-contained, in your words>", \
"scope": "<constraints + any detail the runner needs, self-contained>", \
"spend_cap_usd": <number, in US dollars, if a spending limit was offered>, \
"spend_note": "<one short line restating the spend permission, if any>", \
"deliverable_format": "findings_markdown"|"prose"|"table"|"file", \
"deliverable_filename": "<the filename, only for the file format>", \
"acceptance_criteria": ["<short checkable statement>", "..."], \
"deadline": "<ISO-8601 local datetime to stop at, only if the user set one>", \
"max_legs": <positive integer, only if the user set one>, \
"recurrence_rrule": "<an RFC-5545 RRULE if recurring, else omit>", \
"one_time_at": "<ISO-8601 local datetime if a single future moment, else omit>"}
For "now_work" or "ambiguous", reply with just {"verdict": "now_work"} or \
{"verdict": "ambiguous"}.
"""

_MAX_TOKENS = 560
_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)

#: The most done-when statements a contract carries, and the longest one. Past five the
#: list stops anchoring and starts being a second scope; past a sentence a statement is
#: not checkable, it is prose. Both bound what the judge can hand the assessor, never
#: what the user may say.
_MAX_CRITERIA = 5
_MAX_CRITERION_CHARS = 200

#: Phrases that point AT detail rather than carrying it (R9-095). A leg sees only
#: ``goal`` + ``scope``, never the conversation that produced them, so any of these
#: describes something the runner cannot resolve.
#:
#: Deliberately NARROW. Each pattern requires a demonstrative or definite-article
#: form that is doing referring work ("the specified X", "as described"), so ordinary
#: phrasing survives: "search repos with a description matching AI personas" carries
#: its detail and must NOT be rejected. A false positive costs one clarifying question;
#: a false negative persists a contract that can never run. Both are bad, which is why
#: this errs toward letting an ambiguous phrasing through rather than over-matching.
_DANGLING_REFERENCE_RE = re.compile(
    r"\b(?:"
    r"the\s+(?:specified|aforementioned|given|provided|above|foregoing)\b"
    r"|as\s+(?:described|specified|outlined|stated|mentioned)\b"
    r"|(?:described|specified|mentioned|listed)\s+above\b"
    r"|the\s+(?:description|list|criteria|details|instructions)\s+(?:above|provided|given)\b"
    r"|(?:this|that|these|those)\s+(?:description|list|criteria|spec)\b"
    r")",
    re.IGNORECASE,
)


def _deliverable_from(payload: dict[str, object]) -> Deliverable:
    """The agreed shape, read conservatively from the judge's JSON (Spec W1, T11).

    An unknown or missing format falls back to the default rather than failing the draft:
    the shape is a preference, and losing a whole task because a model wrote "md" would be
    a worse trade than producing findings markdown when prose was asked for. A filename is
    kept only for the format that has one, so a stray filename on a prose task cannot make
    the contract claim a file exists.
    """
    raw = str(payload.get("deliverable_format", "")).strip().lower()
    try:
        fmt = DeliverableFormat(raw)
    except ValueError:
        return Deliverable()
    filename = str(payload.get("deliverable_filename", "")).strip()
    if fmt is not DeliverableFormat.FILE:
        return Deliverable(format=fmt)
    return Deliverable(format=fmt, filename=filename)


def _criteria_from(payload: dict[str, object]) -> tuple[str, ...]:
    """The done-when statements, read conservatively from the judge's JSON (finding C).

    The list was always readable, renderable and reportable; this is where it is first
    WRITTEN in production. Read the way the deliverable is: a wrong shape yields none and
    the task still gets created, because losing a task over a malformed list is a worse
    trade than a contract anchored by goal and scope alone. Each statement is trimmed,
    deduplicated, bounded in length and count, and refused when it points at detail the
    runner cannot see (the R9-095 rule, applied per line so one bad statement does not
    cost the good ones).
    """
    raw = payload.get("acceptance_criteria")
    if not isinstance(raw, list):
        return ()
    kept: list[str] = []
    for item in raw:
        statement = str(item).strip()
        if not statement or statement in kept or len(statement) > _MAX_CRITERION_CHARS:
            continue
        if dangling_reference(statement):
            _logger.info("dropping a criterion that references detail it does not carry")
            continue
        kept.append(statement)
        if len(kept) == _MAX_CRITERIA:
            break
    return tuple(kept)


def max_legs_from(payload: dict[str, object]) -> int | None:
    """The leg cap the user set, or ``None`` (finding O).

    A positive integer only. ``True`` is an int in Python and "ten" is not a number to a
    parser; either would make a cap the user never stated, so both are left unset.
    """
    raw = payload.get("max_legs")
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        return None
    return raw


def deadline_from(
    payload: dict[str, object], *, timezone: str, now: datetime, key: str = "deadline"
) -> datetime | None:
    """The instant the user wants the work to stop by, or ``None`` (finding O).

    Read the way a one-time schedule instant is: an ISO-8601 wall-clock in the user's zone
    (``timezone``), kept IN that zone so the echo can read it back as their time. A deadline
    that has already passed would park the task before its first leg, so it is left unset
    rather than honoured; the echo then shows no deadline and the user can state one again.
    """
    from datetime import datetime as _datetime
    from zoneinfo import ZoneInfo

    raw = payload.get(key)
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = _datetime.fromisoformat(raw.strip())
        aware = parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=ZoneInfo(timezone))
    except (ValueError, KeyError):
        _logger.info("deadline unreadable; leaving the contract without one")
        return None
    if aware <= now:
        _logger.info("deadline already passed; leaving the contract without one")
        return None
    return aware


def dangling_reference(text: str) -> bool:
    """Whether ``text`` points at detail it does not itself contain (R9-095).

    Args:
        text: A drafted ``goal`` or ``scope``.

    Returns:
        ``True`` when the text refers to information the runner cannot see, so the
        contract is unexecutable however complete it looks.
    """
    return bool(_DANGLING_REFERENCE_RE.search(text))


class ModelStandingIntentJudge:
    """A :class:`StandingIntentJudge` over a chat backend (mockable; conservative)."""

    def __init__(
        self,
        *,
        backend: ChatBackend,
        default_timezone: str = "UTC",
        timezone_provider: Callable[[], str] | None = None,
    ) -> None:
        """Inject the chat backend + the cadence timezone source.

        ``timezone_provider`` (Spec A8, A8-D-9 — the K6 seam realised) resolves the
        caller's per-user timezone at judge time (``users.timezone`` ?? the config
        default), so a drafted cadence is anchored in *the user's* zone. It is an
        api-side closure over the RLS ``current_user_id`` contextvar (the runtime
        stays DB-free). When ``None`` (the pre-A8 / off-request path), the judge
        falls back to ``default_timezone`` (the config default) — byte-identical to
        before, so existing tests and the community edition are unchanged.
        """
        self._backend = backend
        self._default_timezone = default_timezone
        self._timezone_provider = timezone_provider

    def _resolve_timezone(self) -> str:
        """The cadence timezone for this draft: the per-user provider, else the default.

        The provider is fail-soft (:func:`persona.timezone.resolve_timezone` already
        falls back to the config default on an unset/invalid zone); a provider that
        itself raises degrades to ``default_timezone`` so origination never breaks on
        a timezone lookup.
        """
        if self._timezone_provider is None:
            return self._default_timezone
        try:
            return self._timezone_provider()
        except Exception:  # noqa: BLE001 — a tz lookup must never break origination
            _logger.warning("timezone provider failed; using the config default")
            return self._default_timezone

    async def judge(self, message: str, *, language: str) -> StandingJudgment:
        """Judge ``message``; return a verdict (+ a draft iff clearly standing).

        Args:
            message: The user turn (already admitted by the cue net).
            language: The persona's default language (a hint for the drafted goal's voice).
        """
        from zoneinfo import ZoneInfo

        now = self._now()
        tz = self._resolve_timezone()
        # R9-425: without it the model counted "tomorrow at 9" from a day of its own guess, often
        # one that has long passed.
        local = now.astimezone(ZoneInfo(tz))
        user = (
            f'User message (language "{language}"):\n"{message}"\n\n'
            f"Current local time: {local:%A} {local.isoformat(timespec='minutes')} ({tz})\n\n"
            "Reply with the JSON object."
        )
        messages = [
            ConversationMessage(role="system", content=_SYSTEM_PROMPT, created_at=now),
            ConversationMessage(role="user", content=user, created_at=now),
        ]
        response = await self._backend.chat(messages, temperature=0.0, max_tokens=_MAX_TOKENS)
        return self._parse(response.content, tz)

    @staticmethod
    def _now() -> datetime:
        from datetime import UTC, datetime

        return datetime.now(UTC)

    def _parse(self, text: str, tz: str) -> StandingJudgment:
        """Parse the model's JSON conservatively — any doubt resolves to AMBIGUOUS."""
        payload = self._load_json(text)
        if payload is None:
            return StandingJudgment(verdict=StandingVerdict.AMBIGUOUS)
        verdict = str(payload.get("verdict", "")).strip().lower()
        if verdict == StandingVerdict.NOW_WORK.value:
            return StandingJudgment(verdict=StandingVerdict.NOW_WORK)
        if verdict != StandingVerdict.STANDING.value:
            # "ambiguous", an unknown verdict, or a missing one — all conservative.
            return StandingJudgment(verdict=StandingVerdict.AMBIGUOUS)
        goal = str(payload.get("goal", "")).strip()
        if not goal:
            # STANDING without a goal is not actionable — do not guess; ask.
            _logger.info("standing verdict without a goal; degrading to ambiguous")
            return StandingJudgment(verdict=StandingVerdict.AMBIGUOUS)
        scope = str(payload.get("scope", "")).strip()
        # R9-095: a contract that POINTS at detail it does not contain is not
        # actionable either, and fails far more quietly than a missing goal — it
        # looks complete, gets confirmed, and only dies when the leg runs. Observed
        # in production: `goal="search GitHub repos related to AI personas and the
        # specified repo description"` / `scope="search only repos matching the
        # description"`, with no description stored anywhere. The task spent 0
        # micros (it never even tried) and parked waiting on the user.
        #
        # The runner sees ONLY goal + scope, never the conversation, so a dangling
        # reference is unresolvable BY CONSTRUCTION. Degrade to AMBIGUOUS and ask —
        # the same discipline the missing-goal branch above already applies, for the
        # same reason: do not guess, and never persist an unexecutable contract.
        if dangling_reference(goal) or dangling_reference(scope):
            _logger.info(
                "standing draft references detail it does not carry; degrading to ambiguous"
            )
            return StandingJudgment(verdict=StandingVerdict.AMBIGUOUS)
        return StandingJudgment(
            verdict=StandingVerdict.STANDING,
            draft=ContractDraft(
                goal=goal,
                scope=scope,
                acceptance_criteria=_criteria_from(payload),
                grants=self._spend_grant(payload),
                schedule=self._build_schedule(payload, tz),
                deliverable=_deliverable_from(payload),
                deadline=deadline_from(payload, timezone=tz, now=self._now()),
                max_legs=max_legs_from(payload),
            ),
        )

    def _build_schedule(self, payload: dict[str, object], tz: str) -> ParsedSchedule:
        """Extract the cadence into a :class:`ParsedSchedule` (Option B — always schedule-backed).

        A recurring RRULE takes precedence; else a stated one-time instant; else a run-once-NOW
        fallback so a standing task with no representable cadence still executes (never inert) and
        the user can make it recurring by reply. An unrepresentable cadence is declined, never
        coerced (parse-honesty) — and never SILENTLY (R4, BUG A): the run-once fallback carries a
        ``cadence_note`` naming what could not be set and the nearest cadences that can, so the
        echo states the degradation and the user confirms it knowingly. A stated instant that has
        already passed carries such a note too (R9-425).
        """
        now = self._now()
        rrule = payload.get("recurrence_rrule")
        one_time = payload.get("one_time_at")
        note = ""
        try:
            if isinstance(rrule, str) and rrule.strip():
                return parse_recurrence(rrule.strip(), tz, phrase=rrule.strip())
            if isinstance(one_time, str) and one_time.strip():
                at = self._to_aware(one_time.strip(), tz)
                return parse_one_time(at, tz, phrase=one_time, now=now)
        except ScheduleParseError as exc:
            _logger.info("cadence not representable; falling back to run-once (noted honestly)")
            alternative = exc.context.get("alternative", "a fixed daily or weekly time")
            note = (
                "I couldn't set that exact cadence. The closest I can hold is "
                f"{alternative}. Tell me one and I'll make it recurring."
            )
        except ValueError:
            _logger.info("cadence unparseable; falling back to run-once (noted honestly)")
            note = (
                "I couldn't read that cadence exactly. Tell me one like 'every 15 minutes' "
                "or 'every weekday at 8am' and I'll make it recurring."
            )
        fallback = parse_one_time(now, tz, phrase="run once")
        return fallback.model_copy(update={"cadence_note": note}) if note else fallback

    @staticmethod
    def _to_aware(iso: str, tz: str) -> datetime:
        """Parse an ISO datetime; localize a naive value to ``tz`` (the stated wall-clock)."""
        from datetime import datetime
        from zoneinfo import ZoneInfo

        parsed = datetime.fromisoformat(iso)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=ZoneInfo(tz))

    @staticmethod
    def _load_json(text: str) -> dict[str, object] | None:
        stripped = _FENCE_RE.sub("", text).strip()
        try:
            loaded = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            return None
        return loaded if isinstance(loaded, dict) else None

    @staticmethod
    def _spend_grant(payload: dict[str, object]) -> tuple[GrantSpec, ...]:
        """Build a SPEND grant from an offered cap, or none."""
        cap = payload.get("spend_cap_usd")
        if not isinstance(cap, (int, float)) or isinstance(cap, bool) or cap <= 0:
            return ()
        note = str(payload.get("spend_note", "")).strip()
        return (
            GrantSpec(
                category=ActionCategory.SPEND,
                cap_micros=micros_from_dollars(cap),
                human=note,
            ),
        )
