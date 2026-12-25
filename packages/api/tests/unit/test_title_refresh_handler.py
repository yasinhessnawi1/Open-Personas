"""R9-020 — unit tests for the ``title_refresh`` A0 tenant.

Fast, no-DB (the episodic/consolidation handler test pattern): the handler with
a SCRIPTED generator — a good generation writes the sanitized title + publishes
``sidebar.changed``; a BAD generation (instruction echo / empty — the exact R4
bug class) is a keep-existing no-op with one WARNING and NEVER regresses the
title to first-words; a deleted conversation is a graceful no-op. Plus the
excerpt window (first 4 + last 12, per-message truncation) and registration.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from loguru import logger
from persona.backends.types import ChatResponse, TokenUsage
from persona.jobs import JobRegistry
from persona_api.background import worker_root
from persona_api.jobs.handlers.title_refresh import (
    TITLE_REFRESH_JOB_TYPE,
    TitleRefreshData,
    TitleRefreshHandler,
    TitleRefreshJobPayload,
    build_title_refresh_generator,
    register_title_refresh_handler,
    transcript_excerpt,
)
from persona_api.services.llm_usage_collector import UsageCollectingBackend

if TYPE_CHECKING:
    from collections.abc import Iterator

_ECHO = "We need to output a title of at most 5 words, no quotes, no punctuation, no prose"


class _Repo:
    """Recording fake of the TitleRepository port."""

    def __init__(self, data: TitleRefreshData | None) -> None:
        self._data = data
        self.writes: list[tuple[str, str]] = []
        self.write_result = True

    def read(self, conn: object, *, conversation_id: str) -> TitleRefreshData | None:  # noqa: ARG002
        return self._data

    def write_title(self, conn: object, *, conversation_id: str, title: str) -> bool:  # noqa: ARG002
        self.writes.append((conversation_id, title))
        return self.write_result


class _Channel:
    """Duck-typed UserEventChannel: records every publish."""

    def __init__(self) -> None:
        self.published: list[tuple[str, object]] = []

    def publish(self, owner_id: str, event: object) -> None:
        self.published.append((owner_id, event))


class _Ctx:
    """Duck-typed JobContext: owner-scoped connection + meter recording."""

    def __init__(self) -> None:
        self.owner_id = "u1"
        self.metered: list[dict[str, Any]] = []

    def connection(self) -> contextlib.AbstractContextManager[object]:
        return contextlib.nullcontext(object())

    def meter(self, **kwargs: Any) -> None:  # noqa: ANN401
        self.metered.append(kwargs)


def _generator(raw: str) -> Any:  # noqa: ANN401
    async def generate(_excerpt: str) -> str:
        return raw

    return generate


def _data(*, title: str = "Old good title", turns: int = 3) -> TitleRefreshData:
    transcript: list[tuple[str, str]] = []
    for i in range(turns):
        transcript.append(("user", f"question {i}"))
        transcript.append(("assistant", f"answer {i}"))
    return TitleRefreshData(title=title, transcript=tuple(transcript))


@pytest.fixture
def captured_warnings() -> Iterator[list[str]]:
    messages: list[str] = []
    sink_id = logger.add(lambda m: messages.append(m), level="WARNING")
    try:
        yield messages
    finally:
        logger.remove(sink_id)


def _run(handler: TitleRefreshHandler, ctx: _Ctx | None = None) -> _Ctx:
    context = ctx or _Ctx()
    payload = TitleRefreshJobPayload(conversation_id="conv_1", threshold=4)
    asyncio.run(handler.handle(payload, context))  # type: ignore[arg-type]
    return context


# ----- good generation: write + publish --------------------------------------


def test_good_generation_writes_the_sanitized_title_and_publishes() -> None:
    repo = _Repo(_data())
    channel = _Channel()
    handler = TitleRefreshHandler(
        generator=_generator('"Norwegian lease dispute."'),
        repository=repo,
        event_channel=channel,  # type: ignore[arg-type]
    )
    ctx = _run(handler)

    assert repo.writes == [("conv_1", "Norwegian lease dispute")]  # quotes/punct stripped
    assert len(channel.published) == 1
    owner, event = channel.published[0]
    assert owner == "u1"
    assert getattr(event, "type", None) == "sidebar.changed"
    assert getattr(event, "reason", None) == "conversation.title_updated"
    assert len(ctx.metered) == 1
    assert ctx.metered[0]["detail"]["surface"] == "title_refresh"


# ----- bad generation: keep-existing, WARNING, no publish ---------------------


def test_echo_generation_keeps_the_existing_title_with_one_warning(
    captured_warnings: list[str],
) -> None:
    # The refresh contract that DIFFERS from the first-turn hook: where the
    # sanitizer would fall back (echo), the job keeps the existing title —
    # never a regression to first-6-words.
    repo = _Repo(_data(title="A perfectly good title"))
    channel = _Channel()
    handler = TitleRefreshHandler(
        generator=_generator(_ECHO),
        repository=repo,
        event_channel=channel,  # type: ignore[arg-type]
    )
    ctx = _run(handler)

    assert repo.writes == []  # existing title untouched
    assert channel.published == []  # no ping for a no-op
    assert ctx.metered == []
    assert sum("title refresh kept the existing title" in m for m in captured_warnings) == 1


def test_empty_generation_keeps_the_existing_title(captured_warnings: list[str]) -> None:
    repo = _Repo(_data())
    handler = TitleRefreshHandler(generator=_generator("   "), repository=repo)
    _run(handler)
    assert repo.writes == []
    assert sum("title refresh kept the existing title" in m for m in captured_warnings) == 1


# ----- graceful no-ops --------------------------------------------------------


def test_conversation_gone_is_a_graceful_noop() -> None:
    repo = _Repo(None)  # deleted between enqueue and run
    channel = _Channel()
    handler = TitleRefreshHandler(
        generator=_generator("Should never be asked"),
        repository=repo,
        event_channel=channel,  # type: ignore[arg-type]
    )
    _run(handler)
    assert repo.writes == []
    assert channel.published == []


def test_empty_transcript_is_a_graceful_noop() -> None:
    repo = _Repo(TitleRefreshData(title="t", transcript=()))
    handler = TitleRefreshHandler(generator=_generator("Anything"), repository=repo)
    _run(handler)
    assert repo.writes == []


def test_unchanged_title_skips_the_write_and_the_ping() -> None:
    # Idempotent re-run: the temperature-0 regeneration converging on the same
    # title is a no-op, not a redundant write + sidebar refresh storm.
    repo = _Repo(_data(title="Norwegian lease dispute"))
    channel = _Channel()
    handler = TitleRefreshHandler(
        generator=_generator("Norwegian lease dispute"),
        repository=repo,
        event_channel=channel,  # type: ignore[arg-type]
    )
    _run(handler)
    assert repo.writes == []
    assert channel.published == []


def test_deleted_mid_generation_skips_the_ping() -> None:
    repo = _Repo(_data())
    repo.write_result = False  # UPDATE matched no row
    channel = _Channel()
    handler = TitleRefreshHandler(
        generator=_generator("Fresh title"),
        repository=repo,
        event_channel=channel,  # type: ignore[arg-type]
    )
    ctx = _run(handler)
    assert repo.writes == [("conv_1", "Fresh title")]
    assert channel.published == []
    assert ctx.metered == []


# ----- background work paused for the month (R9-094) ---------------------------


async def _never_asked(_excerpt: str) -> str:
    raise AssertionError("no model call while background work is paused")


def _paused_handler(repo: _Repo, policy: _RecordingPolicy, channel: _Channel) -> Any:  # noqa: ANN401
    return TitleRefreshHandler(
        generator=_never_asked,
        repository=repo,
        event_channel=channel,  # type: ignore[arg-type]
        credits_policy=policy,  # type: ignore[arg-type]
        rls_engine=object(),  # type: ignore[arg-type]
        may_start=lambda owner_id: owner_id != "u1",
    )


def test_a_new_chat_gets_its_first_words_for_free_while_background_work_is_paused() -> None:
    repo, policy, channel = _Repo(_data(title="")), _RecordingPolicy(), _Channel()
    ctx = _run(_paused_handler(repo, policy, channel))
    assert repo.writes == [("conv_1", "question 0")]
    assert len(channel.published) == 1
    assert policy.charges == []
    assert ctx.metered == []


def test_a_named_chat_keeps_its_name_while_background_work_is_paused() -> None:
    repo, policy, channel = _Repo(_data()), _RecordingPolicy(), _Channel()
    _run(_paused_handler(repo, policy, channel))
    assert repo.writes == []
    assert channel.published == []
    assert policy.charges == []


# ----- the excerpt window ------------------------------------------------------


def test_excerpt_keeps_short_transcripts_whole() -> None:
    excerpt = transcript_excerpt((("user", "hi"), ("assistant", "hello")))
    assert excerpt == "user: hi\nassistant: hello"


def test_excerpt_windows_first_4_plus_last_12() -> None:
    transcript = tuple(("user", f"m{i}") for i in range(40))
    excerpt = transcript_excerpt(transcript)
    lines = excerpt.splitlines()
    assert len(lines) == 4 + 1 + 12  # head + omission marker + tail
    assert lines[0] == "user: m0"
    assert lines[3] == "user: m3"
    assert "omitted" in lines[4]
    assert lines[5] == "user: m28"
    assert lines[-1] == "user: m39"


def test_excerpt_truncates_each_message_to_500_chars() -> None:
    excerpt = transcript_excerpt((("user", "x" * 2000),))
    (line,) = excerpt.splitlines()
    assert len(line) <= len("user: ") + 500 + 1  # +1 for the ellipsis
    assert line.endswith("…")


def test_excerpt_collapses_internal_whitespace() -> None:
    excerpt = transcript_excerpt((("user", "a\n\n  b\t c"),))
    assert excerpt == "user: a b c"


# ----- registration -------------------------------------------------------------


def test_registration_declares_type_payload_and_key() -> None:
    registry = JobRegistry()
    register_title_refresh_handler(registry, generator=_generator("t"))
    assert TITLE_REFRESH_JOB_TYPE in registry.types()
    spec = registry.get(TITLE_REFRESH_JOB_TYPE)
    assert spec.payload_model is TitleRefreshJobPayload
    payload = TitleRefreshJobPayload(conversation_id="c", threshold=10)
    assert spec.idempotency_key(payload) == "title:c:10"


# --- the title model call is owner-billed like every other background LLM (M3 T5) --------


class _BillingBackend:
    """A backend whose usage the collector can see, like the metered background backends."""

    provider_name = "openrouter"
    model_name = "m"
    supports_native_tools = False
    supports_vision = False

    async def chat(self, messages: object, **_kw: object) -> ChatResponse:  # noqa: ARG002
        return ChatResponse(
            content="A Fine Title",
            usage=TokenUsage(
                prompt_tokens=400, completion_tokens=12, total_tokens=412, cost_usd=0.004
            ),
            model="m",
            provider="openrouter",
            latency_ms=1.0,
        )


class _RecordingPolicy:
    def __init__(self) -> None:
        self.charges: list[dict[str, Any]] = []

    def capture_up_to_idempotent(self, **kw: Any) -> tuple[int, int]:  # noqa: ANN401
        self.charges.append(kw)
        return int(kw["amount"]), 100


def _billing_handler(policy: _RecordingPolicy | None) -> TitleRefreshHandler:
    """The handler as the worker root builds it, over a usage-collecting backend."""
    backend = UsageCollectingBackend(_BillingBackend())  # type: ignore[arg-type]
    return TitleRefreshHandler(
        generator=build_title_refresh_generator(backend),  # type: ignore[arg-type]
        repository=_Repo(_data()),
        credits_policy=policy,  # type: ignore[arg-type]
        rls_engine=object(),  # type: ignore[arg-type]
    )


def test_a_refreshed_title_bills_its_model_call_to_the_owner() -> None:
    """Title refresh runs a real model call on every conversation that earns one and was
    billed to nobody: it never reached ``bill_background_llm``, and its backend was built
    with ``metered=False`` so the call recorded no usage to bill from either."""
    policy = _RecordingPolicy()

    _run(_billing_handler(policy))

    assert len(policy.charges) == 1, "the title model call was not billed"
    charge = policy.charges[0]
    assert charge["cost_cents"] == pytest.approx(0.4)  # 0.004 USD actual
    assert charge["cost_basis"] == "actual_openrouter"
    assert charge["reason"].startswith("title_refresh:")


def test_the_title_charge_is_keyed_so_a_retry_cannot_double_charge() -> None:
    """The job's own idempotency key: a re-delivered refresh re-runs the model and must
    hit the ON CONFLICT gate rather than charge twice."""
    policy = _RecordingPolicy()

    _run(_billing_handler(policy))
    _run(_billing_handler(policy))

    keys = {c["billing_key"] for c in policy.charges}
    assert len(keys) == 1, f"a retry would charge under a different key: {keys}"


def test_an_unmetered_install_still_refreshes_the_title() -> None:
    """No credits policy composed (community / self-host): the refresh must be untouched.

    ``bill_background_llm`` no-ops on a ``None`` policy, so the only thing to prove here is
    that adding the billing block did not change the job's actual deliverable.
    """
    repo = _Repo(_data())
    handler = TitleRefreshHandler(
        generator=build_title_refresh_generator(
            UsageCollectingBackend(_BillingBackend())  # type: ignore[arg-type]
        ),
        repository=repo,
        credits_policy=None,
    )

    _run(handler)

    assert repo.writes == [("conv_1", "A Fine Title")]


def test_the_worker_root_meters_the_title_backend_and_passes_a_credits_policy() -> None:
    """The composition half, which no behavioural test can see.

    Two things had to both be true for this surface to bill, and neither was: the handler
    has to be given a credits policy, AND its backend has to be metered so there is any
    usage to bill from. A test over the handler alone passes with the root still composing
    an unmetered backend, which is how the surface looked wired while charging nobody.
    """
    root = Path(worker_root.__file__).read_text(encoding="utf-8")
    tree = ast.parse(root)

    metered: list[bool] = []
    policies: list[bool] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        kwargs = {kw.arg for kw in node.keywords}
        if node.func.id == "plan_scoped_background_backend":
            for kw in node.keywords:
                if kw.arg == "tier" and "title" in ast.dump(kw.value):
                    metered.append(
                        any(
                            k.arg == "metered"
                            and isinstance(k.value, ast.Constant)
                            and k.value.value is True
                            for k in node.keywords
                        )
                    )
        if node.func.id == "register_title_refresh_handler":
            policies.append("credits_policy" in kwargs)

    assert metered == [True], "the title backend is not metered; its usage cannot be billed"
    assert policies == [True], "the title handler is registered without a credits policy"


def test_the_repository_reads_only_the_messages_still_in_force(tmp_path: Path) -> None:
    """R9-317: an edited first message is re-titled from its NEW wording.

    Editing supersedes the old user message and its reply (the rows stay, marked).
    The title job must read the transcript the user now sees, or an edit re-title
    would be anchored on the very wording the user replaced.
    """
    from datetime import UTC, datetime, timedelta

    from persona_api.db.community import (
        create_community_schema,
        ensure_owner,
        make_community_engine,
    )
    from persona_api.db.models import conversations, messages, personas
    from persona_api.jobs.handlers.title_refresh import PgTitleRepository
    from sqlalchemy import insert

    engine = make_community_engine(tmp_path / "t.db")
    create_community_schema(engine)
    ensure_owner(engine, owner_id="u1", email="u1@example.com")
    start = datetime(2026, 12, 8, tzinfo=UTC)
    with engine.begin() as conn:
        conn.execute(insert(personas).values(id="p1", owner_id="u1", yaml="name: A"))
        conn.execute(insert(conversations).values(id="c1", owner_id="u1", persona_id="p1"))
        for i, (role, content, superseded) in enumerate(
            [
                ("user", "old wording", True),
                ("assistant", "old reply", True),
                ("user", "new wording", False),
                ("assistant", "new reply", False),
            ]
        ):
            conn.execute(
                insert(messages).values(
                    id=f"m{i}",
                    conversation_id="c1",
                    role=role,
                    content=content,
                    created_at=start + timedelta(seconds=i),
                    superseded_at=start + timedelta(minutes=5) if superseded else None,
                )
            )

    with engine.begin() as conn:
        data = PgTitleRepository().read(conn, conversation_id="c1")

    assert data is not None
    assert data.transcript == (("user", "new wording"), ("assistant", "new reply"))


# ----- PR #73 review M1: an untitled conversation never stays untitled on a bad gen ---


def test_an_unusable_generation_names_an_untitled_conversation_from_its_first_words() -> None:
    """With no instant title, the first exchange's job is the only early chance.

    A rejected generation on an UNTITLED conversation writes the first words of the
    first in-force user message (the fallback the removed first-turn path had), so a
    single-exchange chat is not left untitled until a fourth message.
    """
    data = TitleRefreshData(
        title="",
        transcript=(
            ("assistant", "Hi, I noticed your lease ends soon."),
            ("user", "please help me understand my Norwegian lease agreement today"),
            ("assistant", "Of course."),
        ),
    )
    repo = _Repo(data)
    channel = _Channel()
    handler = TitleRefreshHandler(
        generator=_generator(_ECHO),
        repository=repo,
        event_channel=channel,  # type: ignore[arg-type]
    )
    _run(handler)

    assert repo.writes == [("conv_1", "please help me understand my Norwegian")]
    assert len(channel.published) == 1


def test_the_fallback_never_overwrites_a_title() -> None:
    repo = _Repo(_data(title="A perfectly good title"))
    handler = TitleRefreshHandler(generator=_generator("   "), repository=repo)
    _run(handler)
    assert repo.writes == []


def test_no_user_words_means_no_fallback() -> None:
    # An originated conversation with only the persona's message: nothing of the
    # user's to name it by, so it stays untitled for a later job.
    data = TitleRefreshData(title="", transcript=(("assistant", "Your report is ready."),))
    repo = _Repo(data)
    handler = TitleRefreshHandler(generator=_generator(_ECHO), repository=repo)
    _run(handler)
    assert repo.writes == []
