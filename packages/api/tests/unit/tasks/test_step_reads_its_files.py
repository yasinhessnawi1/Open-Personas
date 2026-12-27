"""A step of a task works in its persona's folder, so attached files can be read (R9-426).

The file tools find their folder through the request scope. A step runs outside any request and
had none, so every file was refused, while the task itself tells the persona to read the attached
ones first. These tests run a real step: the runner the worker builds, over the real runtime
factory, loop and tools, with files stored the way the upload route stores them. Only the model's
choices are scripted, and no network or database server is needed.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, Mock

import pytest
from persona.backends import BackendConfig, ChatResponse
from persona.backends.types import TokenUsage
from persona.imagegen import GeneratedImage, GenerationResult
from persona.sandbox.result import ExecutionResult
from persona.schema.persona import Persona, PersonaIdentity
from persona.schema.tools import ToolCall, ToolResult
from persona.tasks import Contract, LegBox, SpendKind, Task, bind_leg_spend_reporter
from persona.tasks.leg_spend import reset_leg_spend_reporter
from persona_api.db.community import (
    create_community_schema,
    ensure_owner,
    make_community_engine,
)
from persona_api.sandbox import SandboxRequestContext, get_sandbox_request_context
from persona_api.sandbox.pool import SandboxPool
from persona_api.services import task_attachment_service
from persona_api.services.runtime_factory import RuntimeFactory
from persona_api.storage import LocalFileStorage
from persona_api.tasks.leg_runner import RuntimeFactoryLegRunnerBuilder
from persona_runtime.agentic.run import CancelToken, RunStatus
from persona_runtime.tier import TierConfig, TierRegistry
from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "runtime" / "tests"))
from _fakes import FakeStore, ScriptedBackend  # type: ignore[import-not-found]  # noqa: E402

if TYPE_CHECKING:
    from persona.imagegen import ImageGenOptions
    from persona_runtime.agentic.events import RunEvent

_OWNER = "user_step"
_PERSONA = "p_step"
_NOW = datetime(2026, 12, 25, 9, 0, tzinfo=UTC)
_CFG = BackendConfig(provider="anthropic", model="m", api_key=None)  # type: ignore[arg-type]
_TIERS = ("frontier", "mid", "small")


class _FakeEmbedder:
    model_name = "fake"
    dimension = 384


class _NothingToApprove:
    """The approvals the worker's gate records into; nothing here should need one."""

    def create_proposal(self, proposal: object) -> object:
        msg = f"a step asked for approval: {proposal}"
        raise AssertionError(msg)


class _Model(ScriptedBackend):
    """Makes the given tool calls, one a turn, then ends. ``meet`` holds two steps in pace."""

    def __init__(self, *calls: ToolCall, meet: asyncio.Barrier | None = None) -> None:
        super().__init__(
            [],
            chat_script=[
                ChatResponse(
                    content=text,
                    tool_calls=tool_calls,
                    usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                    model="m",
                    provider="anthropic",
                    latency_ms=0.0,
                )
                for text, tool_calls in [*(("", [call]) for call in calls), ("[FINAL] done", [])]
            ],
        )
        self._meet = meet

    async def chat(self, messages: Any, **kwargs: Any) -> Any:  # noqa: ANN401 (the fake's own)
        if self._meet is not None:
            await self._meet.wait()
        return await super().chat(messages, **kwargs)


def _read(path: str) -> ToolCall:
    return ToolCall(name="file_read", args={"path": path}, call_id=f"read {path}")


def _factory(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    model: _Model,
    *,
    tools: tuple[str, ...] = ("file_read",),
    **extra: Any,  # noqa: ANN401 (the factory's optional parts)
) -> RuntimeFactory:
    registry = TierRegistry({t: TierConfig(name=t, backend_config=_CFG) for t in _TIERS})
    registry._cache = dict.fromkeys(_TIERS, model)  # type: ignore[assignment]  # noqa: SLF001
    factory = RuntimeFactory(
        rls_engine=object(),  # type: ignore[arg-type] (nothing here reads the database)
        embedder=_FakeEmbedder(),  # type: ignore[arg-type]
        tier_registry=registry,
        turn_log_writer=object(),  # type: ignore[arg-type]
        audit_root=root / "audit",
        workspace_root=root / "workspace",
        file_storage=LocalFileStorage(root / "workspace"),
        **extra,
    )
    monkeypatch.setattr(
        factory,
        "_load_persona",
        lambda persona_id: Persona(
            persona_id=persona_id,
            identity=PersonaIdentity(name="Astrid", role="assistant", background="bg"),
            tools=list(tools),
        ),
    )
    monkeypatch.setattr(
        factory,
        "_build_stores",
        lambda: {k: FakeStore() for k in ("identity", "self_facts", "worldview", "episodic")},
    )
    return factory


def _attach(
    root: Path, filename: str, body: bytes, *, owner: str = _OWNER, persona: str = _PERSONA
) -> str:
    """Store a file as the upload route does for a task; the path the task's text names."""
    return task_attachment_service.upload(
        file_storage=LocalFileStorage(root / "workspace"),
        owner_id=owner,
        persona_id=persona,
        file_bytes=body,
        filename=filename,
    ).workspace_path


async def _ignore(_event: RunEvent) -> None:
    return None


async def _run_step(factory: RuntimeFactory, *, owner: str = _OWNER) -> list[ToolResult]:
    """One step of a task of ``owner``, built the way the worker builds it: its tool results."""
    task = Task(
        id=f"task_{owner}",
        owner_id=owner,
        persona_id=_PERSONA,
        contract=Contract(goal="read what is attached"),
        created_at=_NOW,
        updated_at=_NOW,
    )
    builder = RuntimeFactoryLegRunnerBuilder(factory, recorder=_NothingToApprove())  # type: ignore[arg-type]
    run = await builder.build(task.id, _PERSONA, LegBox(), task=task).run(
        "read what is attached", on_event=_ignore, cancel_token=CancelToken()
    )
    assert run.status is RunStatus.COMPLETED, run.error
    return [result for step in run.steps for result in step.results]


@pytest.mark.asyncio
async def test_a_step_reads_a_text_file_attached_to_its_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _attach(tmp_path, "quarter.md", "# Q3\nrevenue up 4 % på året\n".encode())

    [result] = await _run_step(_factory(tmp_path, monkeypatch, _Model(_read(path))))

    assert (result.is_error, result.content) == (False, "# Q3\nrevenue up 4 % på året\n")


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", ["report.pdf", "plan.docx", "sheet.xlsx"])
async def test_a_step_is_told_that_an_attached_document_was_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str
) -> None:
    path = _attach(tmp_path, filename, b"PK\x03\x04\xff\xfe" * 500)

    [result] = await _run_step(_factory(tmp_path, monkeypatch, _Model(_read(path))))

    assert result.is_error is True
    assert result.content.startswith(f"Nothing was read: {path} is ")
    assert "�" not in result.content
    assert len(result.content) < 200


@pytest.mark.asyncio
async def test_a_step_cannot_reach_a_file_of_another_persona_or_of_another_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _attach(tmp_path, "own.md", b"the step's own folder exists")
    of_other_persona = _attach(tmp_path, "a.md", b"another persona's", persona="p_other")
    of_other_owner = _attach(tmp_path, "b.md", b"another owner's", owner="user_other")
    tries = (
        _read(of_other_persona),
        _read(of_other_owner),
        _read(f"../p_other/{of_other_persona}"),
        _read(f"../../user_other/{_PERSONA}/{of_other_owner}"),
    )

    results = await _run_step(_factory(tmp_path, monkeypatch, _Model(*tries)))

    assert [r.is_error for r in results] == [True] * len(tries)
    assert not [r.content for r in results if "another" in r.content]


@pytest.mark.asyncio
async def test_two_steps_at_the_same_time_each_work_in_their_own_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for owner in ("user_a", "user_b"):
        folder = tmp_path / "workspace" / owner / _PERSONA
        folder.mkdir(parents=True)
        (folder / "notes.md").write_text(f"notes of {owner}", encoding="utf-8")
    model = _Model(_read("notes.md"), _read("notes.md"), meet=asyncio.Barrier(2))
    model._chat_script.append(model._chat_script[-1])  # noqa: SLF001 (both steps end)
    factory = _factory(tmp_path, monkeypatch, model)

    [first], [second] = await asyncio.wait_for(
        asyncio.gather(_run_step(factory, owner="user_a"), _run_step(factory, owner="user_b")), 30
    )

    assert (first.content, second.content) == ("notes of user_a", "notes of user_b")


class _LookingLoop:
    """A loop that only looks at the scope it runs in."""

    def __init__(self, *, fail: bool) -> None:
        self._fail = fail
        self.seen: SandboxRequestContext | None = None

    async def run(self, _task: str, **_kwargs: object) -> None:
        self.seen = get_sandbox_request_context()
        if self._fail:
            msg = "the step broke"
            raise RuntimeError(msg)


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True], ids=["it ends", "it breaks"])
async def test_the_folder_is_given_back_when_the_step_is_over(fail: bool) -> None:
    loop = _LookingLoop(fail=fail)
    factory = MagicMock()

    async def build(_persona_id: str, **_kwargs: object) -> _LookingLoop:
        return loop

    factory.build_agentic_loop = build
    task = Task(
        id="task_1",
        owner_id=_OWNER,
        persona_id=_PERSONA,
        contract=Contract(goal="look"),
        created_at=_NOW,
        updated_at=_NOW,
    )
    runner = RuntimeFactoryLegRunnerBuilder(factory).build(task.id, _PERSONA, LegBox(), task=task)

    if fail:
        with pytest.raises(RuntimeError, match="the step broke"):
            await runner.run("look", on_event=_ignore, cancel_token=CancelToken())
    else:
        await runner.run("look", on_event=_ignore, cancel_token=CancelToken())

    assert loop.seen is not None
    assert (loop.seen.owner_id, loop.seen.conversation_id) == (_OWNER, "task_1")
    assert get_sandbox_request_context() is None, "the next job must not inherit it"


# --- what a step costs stays the same ---------------------------------------------------------


class _Images:
    provider_name = "openai"
    model_name = "gpt-image-1"

    async def generate(
        self,
        prompt: str,  # noqa: ARG002 (the backend's own signature)
        *,
        options: ImageGenOptions | None = None,  # noqa: ARG002
    ) -> GenerationResult:
        image = GeneratedImage(image_bytes=b"\x89PNG", media_type="image/png", width=1, height=1)
        return GenerationResult(
            images=[image], provider=self.provider_name, model=self.model_name, latency_ms=1.0
        )


@pytest.mark.asyncio
async def test_a_picture_made_in_a_step_is_saved_and_still_not_billed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pictures in a step stay free (R9-309); without a folder they were made and then lost."""
    wallet = Mock()
    model = _Model(ToolCall(name="generate_image", args={"prompt": "a red boat"}, call_id="p1"))
    factory = _factory(
        tmp_path,
        monkeypatch,
        model,
        tools=("generate_image",),
        image_backend=_Images(),
        credits_policy=wallet,
    )
    # The picture is recorded as a file of the persona (Spec FV0), so there is a database.
    engine = factory._engine = make_community_engine(tmp_path / "step.db")  # noqa: SLF001
    create_community_schema(engine)
    ensure_owner(engine, owner_id=_OWNER, email="step@example.test")
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO personas (id, owner_id, yaml, schema_version, create_complete) "
                "VALUES (:p, :o, '', '1.0', 1)"
            ),
            {"p": _PERSONA, "o": _OWNER},
        )

    [result] = await _run_step(factory)

    assert result.is_error is False, result.content
    [saved] = result.artifacts
    with engine.begin() as conn:
        assert conn.execute(text("SELECT origin, kind FROM files")).all() == [("produced", "other")]
    engine.dispose()
    folder = tmp_path / "workspace" / _OWNER / _PERSONA
    assert (folder / saved.workspace_path).read_bytes() == b"\x89PNG"
    assert wallet.mock_calls == []


class _Substrate:
    """A sandbox that says every run succeeded, and remembers the session each one used."""

    def __init__(self) -> None:
        self.sessions: list[str | None] = []

    async def execute(
        self, _code: str, *, session_id: str | None, **_kw: object
    ) -> ExecutionResult:
        self.sessions.append(session_id)
        return ExecutionResult(
            stdout="4\n", stderr="", exit_status=0, outcome="ok", duration_ms=1.0
        )

    async def create_session(self, _session_id: str, **_kw: object) -> None:
        return None

    async def destroy_session(self, _session_id: str) -> None:
        return None

    async def aclose(self) -> None:
        return None


class _Leg:
    """Listens for what the tools spend, as the leg handler does around a step."""

    def __init__(self) -> None:
        self.spent: list[tuple[SpendKind, float]] = []

    def report(self, kind: SpendKind, cost_cents: float) -> None:
        self.spent.append((kind, cost_cents))


@pytest.mark.asyncio
async def test_code_in_a_step_is_charged_once_and_needs_no_kept_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both kept sandboxes of the owner are in use by chats here. The step's code runs all the
    same, takes no place, and only the step's own charge hears of it."""
    substrate, wallet, leg = _Substrate(), Mock(), _Leg()
    pool = SandboxPool(sandbox=substrate, max_per_user=2)  # type: ignore[arg-type]
    for conversation in ("chat_1", "chat_2"):
        await pool.acquire(user_id=_OWNER, conversation_id=conversation)
    model = _Model(ToolCall(name="code_execution", args={"code": "print(2+2)"}, call_id="c1"))
    factory = _factory(
        tmp_path,
        monkeypatch,
        model,
        tools=("code_execution",),
        sandbox_pool=pool,
        credits_policy=wallet,
    )

    token = bind_leg_spend_reporter(leg)
    try:
        [result] = await _run_step(factory)
    finally:
        reset_leg_spend_reporter(token)
        await pool.aclose()

    assert result.is_error is False, result.content
    assert substrate.sessions == [None]
    assert leg.spent == [(SpendKind.SANDBOX, 1.0)]
    assert wallet.mock_calls == []
