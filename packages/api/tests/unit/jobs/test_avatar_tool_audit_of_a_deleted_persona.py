"""An avatar job leaves no tool audit for a persona that went while it ran (R9-383).

``generate_avatar`` audits every outcome: success, a provider error, a refusal. A persona
erased during the generation had its ``{persona}.tools.jsonl`` removed by the erasure, and the
outcome line then recreated it for good. The job now removes it on every exit path when the
persona is gone, and touches nothing of a live persona, including when another delivery won
the compare-and-set. The real generator runs here over a fake image backend: nothing is drawn,
billed or sent anywhere.
"""

# ruff: noqa: ANN401, ARG002, ARG005 - protocol-required arguments the fakes do not use
from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from persona.imagegen import (
    ContentRejectedError,
    GeneratedImage,
    GenerationResult,
    ImageProviderError,
)
from persona.tools.audit import JSONLToolAuditLogger, ToolAuditEvent
from persona_api.imagegen.service import ImagegenAvatarGenerator
from persona_api.jobs.handlers import avatar as avatar_module
from persona_api.jobs.handlers.avatar import (
    AvatarGenerationHandler,
    AvatarGenerationPayload,
    AvatarResult,
)
from persona_api.storage import LocalFileStorage
from sqlalchemy import Engine, create_engine, text

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

_OWNER = "u_avatar_audit"
_PERSONA = "persona_e0e0e0e0e0e0e0e0e0e0e0e0e0e0e0e0"
_OTHER = "persona_d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0"
_YAML = (
    "schema_version: '1.0'\n"
    "identity:\n"
    "  name: Astrid\n"
    "  role: navigator\n"
    "  background: Charts courses.\n"
)


@pytest.fixture
def engine() -> Iterator[Engine]:
    eng = create_engine("sqlite+pysqlite:///:memory:")
    with eng.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE personas (id TEXT PRIMARY KEY, owner_id TEXT, yaml TEXT, "
                "avatar_url TEXT, avatar_source TEXT, updated_at TEXT)"
            )
        )
        conn.execute(
            text("INSERT INTO personas (id, owner_id, yaml) VALUES (:p, :o, :y)"),
            {"p": _PERSONA, "o": _OWNER, "y": _YAML},
        )
    yield eng
    eng.dispose()


@pytest.fixture(autouse=True)
def announced(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    written: list[str] = []
    monkeypatch.setattr(
        avatar_module.persona_service,
        "write_persona_ready",
        lambda conn, persona_id: written.append(persona_id),
    )
    return written


class _Context:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self.metered: list[int] = []

    @property
    def owner_id(self) -> str:
        return _OWNER

    @property
    def job_id(self) -> str:
        return "job-1"

    @contextmanager
    def connection(self) -> Iterator[Any]:
        with self._engine.begin() as conn:
            yield conn

    def meter(self, *, amount_micros: int, kind: str, detail: Any = None) -> None:
        self.metered.append(amount_micros)


class _Backend:
    """An image backend that runs ``meanwhile`` (the erasure, or another delivery), then ends."""

    def __init__(self, meanwhile: Callable[[], None], outcome: Exception | None = None) -> None:
        self._meanwhile = meanwhile
        self._outcome = outcome

    @property
    def provider_name(self) -> str:
        return "fake"

    @property
    def model_name(self) -> str:
        return "fake-1"

    async def generate(self, prompt: str, *, options: Any = None) -> GenerationResult:
        self._meanwhile()
        if self._outcome is not None:
            raise self._outcome
        return GenerationResult(
            images=[
                GeneratedImage(
                    image_bytes=b"\x89PNG fake",
                    workspace_path=None,
                    media_type="image/png",
                    width=1,
                    height=1,
                    revised_prompt=None,
                )
            ],
            provider="fake",
            model="fake-1",
            latency_ms=1.0,
        )

    async def edit(self, *_a: Any, **_k: Any) -> Any:
        raise NotImplementedError


def _erase(engine: Engine, root: Path) -> Callable[[], None]:
    """The erasure finishing mid-generation: the row goes, then its tool log."""

    def erase() -> None:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM personas WHERE id = :p"), {"p": _PERSONA})
        (root / f"{_PERSONA}.tools.jsonl").unlink(missing_ok=True)

    return erase


def _another_delivery_won(engine: Engine) -> Callable[[], None]:
    def won() -> None:
        with engine.begin() as conn:
            conn.execute(text("UPDATE personas SET avatar_url = 'uploads/winner.png'"))

    return won


def _nothing() -> None:
    return None


_PROVIDER_ERROR = ImageProviderError("upstream down", context={"reason": "provider_error"})
_REFUSED = ContentRejectedError("moderated", context={"reason": "provider_moderation"})


async def _run(
    engine: Engine, tmp_path: Path, backend: _Backend, logger: Any = None
) -> tuple[Path, LocalFileStorage]:
    root = tmp_path / "audit"
    root.mkdir(exist_ok=True)
    storage = LocalFileStorage(tmp_path / "files")
    # What the persona had before: its log exists while it is live.
    JSONLToolAuditLogger(root).emit(_event(_PERSONA))
    generator = ImagegenAvatarGenerator(
        backend=backend,  # type: ignore[arg-type]
        file_storage=storage,
        audit_logger=logger if logger is not None else JSONLToolAuditLogger(root),
    )
    await AvatarGenerationHandler(generator=generator).handle(
        AvatarGenerationPayload(persona_id=_PERSONA),
        _Context(engine),  # type: ignore[arg-type]
    )
    return root, storage


def _event(persona_id: str | None) -> ToolAuditEvent:
    return ToolAuditEvent(
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        persona_id=persona_id,
        tool_name="file_write",
        action="execute",
        resource="notes.md",
    )


def _tool_log(root: Path) -> Path:
    return root / f"{_PERSONA}.tools.jsonl"


# --- a persona erased while its avatar was generated ---------------------------------------


@pytest.mark.asyncio
async def test_success_for_an_erased_persona_leaves_no_tool_log(
    engine: Engine, tmp_path: Path, announced: list[str]
) -> None:
    root, storage = await _run(engine, tmp_path, _Backend(_erase(engine, tmp_path / "audit")))

    assert not _tool_log(root).exists()
    assert list(storage.list(f"{_OWNER}/{_PERSONA}")) == []
    assert announced == []


@pytest.mark.asyncio
async def test_a_provider_error_for_an_erased_persona_leaves_no_tool_log(
    engine: Engine, tmp_path: Path
) -> None:
    """Still raised, as before; the retry then finds no persona and does nothing."""
    with pytest.raises(ImageProviderError):
        await _run(engine, tmp_path, _Backend(_erase(engine, tmp_path / "audit"), _PROVIDER_ERROR))

    assert not _tool_log(tmp_path / "audit").exists()


@pytest.mark.asyncio
async def test_a_refusal_for_an_erased_persona_leaves_no_tool_log(
    engine: Engine, tmp_path: Path
) -> None:
    root, _ = await _run(engine, tmp_path, _Backend(_erase(engine, tmp_path / "audit"), _REFUSED))

    assert not _tool_log(root).exists()


@pytest.mark.asyncio
async def test_a_declined_generation_for_an_erased_persona_is_discarded(
    engine: Engine,
) -> None:
    """``None`` from any generator: the handler discards when the persona went."""

    class _Declines:
        def __init__(self) -> None:
            self.discarded: list[tuple[str, str]] = []

        async def generate(self, **_k: Any) -> AvatarResult | None:
            with engine.begin() as conn:
                conn.execute(text("DELETE FROM personas"))
            return None

        def discard(self, *, persona_id: str, owner_id: str) -> None:
            self.discarded.append((persona_id, owner_id))

    generator = _Declines()

    await AvatarGenerationHandler(generator=generator).handle(  # type: ignore[arg-type]
        AvatarGenerationPayload(persona_id=_PERSONA),
        _Context(engine),  # type: ignore[arg-type]
    )

    assert generator.discarded == [(_PERSONA, _OWNER)]


@pytest.mark.asyncio
async def test_another_personas_tool_log_and_the_cli_log_are_kept(
    engine: Engine, tmp_path: Path
) -> None:
    root = tmp_path / "audit"
    root.mkdir()
    JSONLToolAuditLogger(root).emit(_event(_OTHER))
    JSONLToolAuditLogger(root).emit(_event(None))
    (root / f"{_PERSONA}.jsonl").write_text("{}\n", encoding="utf-8")  # its store log

    await _run(engine, tmp_path, _Backend(_erase(engine, root)))

    assert (root / f"{_OTHER}.tools.jsonl").exists()
    assert (root / "_cli.tools.jsonl").exists()
    assert (root / f"{_PERSONA}.jsonl").exists()


@pytest.mark.asyncio
async def test_the_postgres_backend_is_told_to_forget_an_erased_persona(
    engine: Engine, tmp_path: Path
) -> None:
    """Any logger with ``forget`` (the Postgres one is exercised on Postgres in integration)."""

    class _Rows:
        def __init__(self) -> None:
            self.rows: list[str | None] = []

        def emit(self, event: ToolAuditEvent) -> None:
            self.rows.append(event.persona_id)

        def forget(self, persona_id: str) -> int:
            gone = self.rows.count(persona_id)
            self.rows = [r for r in self.rows if r != persona_id]
            return gone

    logger = _Rows()
    logger.emit(_event(_OTHER))

    def erase() -> None:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM personas WHERE id = :p"), {"p": _PERSONA})
        logger.forget(_PERSONA)

    with pytest.raises(ImageProviderError):
        await _run(engine, tmp_path, _Backend(erase, _PROVIDER_ERROR), logger)

    assert logger.rows == [_OTHER]


# --- a live persona: its audit is untouched ------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "lines"),
    [(None, 2), (_REFUSED, 2), (_PROVIDER_ERROR, 2)],
    ids=["success", "refusal", "provider_error"],
)
async def test_a_live_personas_tool_log_is_untouched(
    engine: Engine, tmp_path: Path, outcome: Exception | None, lines: int
) -> None:
    backend = _Backend(_nothing, outcome)
    if isinstance(outcome, ImageProviderError):
        with pytest.raises(ImageProviderError):
            await _run(engine, tmp_path, backend)
    else:
        await _run(engine, tmp_path, backend)

    log = _tool_log(tmp_path / "audit")
    assert len(log.read_text(encoding="utf-8").splitlines()) == lines


@pytest.mark.asyncio
async def test_losing_the_compare_and_set_keeps_the_tool_log_and_the_files(
    engine: Engine, tmp_path: Path, announced: list[str]
) -> None:
    root, storage = await _run(engine, tmp_path, _Backend(_another_delivery_won(engine)))

    assert len(_tool_log(root).read_text(encoding="utf-8").splitlines()) == 2
    assert list(storage.list(f"{_OWNER}/{_PERSONA}")) != []
    assert announced == []


# --- the loggers' forget -------------------------------------------------------------------


def test_the_jsonl_forget_removes_that_persona_only(tmp_path: Path) -> None:
    logger = JSONLToolAuditLogger(tmp_path)
    for pid in (_PERSONA, _OTHER, None):
        logger.emit(_event(pid))
    (tmp_path / f"{_PERSONA}.jsonl").write_text("{}\n", encoding="utf-8")

    assert logger.forget(_PERSONA) == 1
    assert logger.forget(_PERSONA) == 0
    with pytest.raises(ValueError, match="persona id"):
        logger.forget("")

    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        ["_cli.tools.jsonl", f"{_OTHER}.tools.jsonl", f"{_PERSONA}.jsonl"]
    )


def test_the_jsonl_forget_counts_only_a_file_it_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review finding 5: another process removed the log between a check and the unlink."""
    logger = JSONLToolAuditLogger(tmp_path)
    monkeypatch.setattr(type(tmp_path), "exists", lambda _self: True)

    assert logger.forget(_PERSONA) == 0


# --- the generator's discard ---------------------------------------------------------------


class _BrokenStorage(LocalFileStorage):
    def delete_prefix(self, prefix: str) -> int:
        msg = "the object store went away"
        raise OSError(msg)


def test_the_tool_log_is_forgotten_when_removing_the_stored_objects_fails(
    tmp_path: Path,
) -> None:
    """Review finding 4 (M7): the tool log goes in a ``finally``, the storage error still rises."""
    root = tmp_path / "audit"
    logger = JSONLToolAuditLogger(root)
    logger.emit(_event(_PERSONA))
    generator = ImagegenAvatarGenerator(
        backend=object(),  # type: ignore[arg-type]
        file_storage=_BrokenStorage(tmp_path / "files"),
        audit_logger=logger,
    )

    with pytest.raises(OSError, match="object store"):
        generator.discard(persona_id=_PERSONA, owner_id=_OWNER)

    assert not _tool_log(root).exists()


def test_the_postgres_tool_audit_logger_has_no_forget() -> None:
    """Review finding 2: the request role may not delete from ``tool_audit_events``.

    The job never tries; the erasure's late_writes step and the erase sweep remove the rows
    on the platform engine.
    """
    from persona_api.db.audit_loggers import PostgresToolAuditLogger  # noqa: PLC0415

    assert not hasattr(PostgresToolAuditLogger, "forget")


# --- a persona check that fails changes nothing (review finding 1) --------------------------


class _CheckFails(_Context):
    """The job's first read works; every later connection (the persona check) fails."""

    def __init__(self, engine: Engine, error: BaseException) -> None:
        super().__init__(engine)
        self._error = error
        self._calls = 0

    @contextmanager
    def connection(self) -> Iterator[Any]:
        self._calls += 1
        if self._calls > 1:
            raise self._error
        with self._engine.begin() as conn:
            yield conn


class _Recording:
    """A generator that runs ``meanwhile``, then ends with ``outcome``, and records discards."""

    def __init__(self, meanwhile: Callable[[], None], outcome: Exception | None = None) -> None:
        self._meanwhile = meanwhile
        self._outcome = outcome
        self.discarded: list[str] = []

    async def generate(self, **_k: Any) -> AvatarResult | None:
        self._meanwhile()
        if self._outcome is not None:
            raise self._outcome
        return None

    def discard(self, *, persona_id: str, owner_id: str) -> None:
        self.discarded.append(persona_id)


def _gone(engine: Engine) -> Callable[[], None]:
    def gone() -> None:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM personas WHERE id = :p"), {"p": _PERSONA})

    return gone


_DB_BLIP = OSError("the database went away")


@pytest.mark.asyncio
async def test_a_failing_check_after_a_decline_leaves_the_job_succeeded(engine: Engine) -> None:
    generator = _Recording(_gone(engine))

    await AvatarGenerationHandler(generator=generator).handle(  # type: ignore[arg-type]
        AvatarGenerationPayload(persona_id=_PERSONA),
        _CheckFails(engine, _DB_BLIP),  # type: ignore[arg-type]
    )

    assert generator.discarded == []


@pytest.mark.asyncio
async def test_a_failing_check_after_a_provider_error_keeps_the_provider_error(
    engine: Engine,
) -> None:
    """The retry policy sees the provider's error, not the check's."""
    generator = _Recording(_gone(engine), _PROVIDER_ERROR)

    with pytest.raises(ImageProviderError):
        await AvatarGenerationHandler(generator=generator).handle(  # type: ignore[arg-type]
            AvatarGenerationPayload(persona_id=_PERSONA),
            _CheckFails(engine, _DB_BLIP),  # type: ignore[arg-type]
        )

    assert generator.discarded == []


@pytest.mark.asyncio
async def test_a_failing_check_is_logged_by_its_error_class_only(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    logged: list[str] = []
    monkeypatch.setattr(
        avatar_module._log,  # noqa: SLF001 - the log line is the contract
        "warning",
        lambda msg, *_a, **k: logged.append(msg.format(**k)),
    )

    await AvatarGenerationHandler(generator=_Recording(_gone(engine))).handle(  # type: ignore[arg-type]
        AvatarGenerationPayload(persona_id=_PERSONA),
        _CheckFails(engine, OSError("row detail 42")),  # type: ignore[arg-type]
    )

    assert len(logged) == 1
    assert "OSError" in logged[0]
    assert "row detail 42" not in logged[0]


@pytest.mark.asyncio
async def test_a_cancelled_check_is_not_swallowed(engine: Engine) -> None:
    import asyncio  # noqa: PLC0415

    generator = _Recording(_gone(engine))

    with pytest.raises(asyncio.CancelledError):
        await AvatarGenerationHandler(generator=generator).handle(  # type: ignore[arg-type]
            AvatarGenerationPayload(persona_id=_PERSONA),
            _CheckFails(engine, asyncio.CancelledError()),  # type: ignore[arg-type]
        )

    assert generator.discarded == []
