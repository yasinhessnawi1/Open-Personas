"""Leaf retries, failure reports, the step-cap summary status, pauses and resume (R9-335).

The paid run kept stopping on provider errors that production absorbs through the SDKs'
own retries, which the eval switches off so every attempt is metered. These tests pin the
eval's replacement: a TRANSIENT error is retried at the leaf with backoff (each attempt
charged, Retry-After honoured, the spend guard checked before every attempt), anything
else fails at once; a failure is reported by class, status and a scrubbed message only;
a run that dies on its step-cap summary is its own status and does not stop the matrix;
and a matrix can resume from earlier result directories. Every backend is a local double
and every wait goes through an injected sleep.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from persona.backends import ChatResponse
from persona.backends.errors import (
    AllModelsFailedError,
    AuthenticationError,
    BackendTimeoutError,
    ProviderError,
    RateLimitError,
)
from persona.backends.types import TokenUsage
from persona.schema.conversation import ConversationMessage

from tools.compaction_eval.cli import fake_registry, main
from tools.compaction_eval.failures import (
    RetryPolicy,
    describe_failure,
    exhausted_attempts,
    sanitise_message,
)
from tools.compaction_eval.harness import Arm, EvalConfig, run_matrix
from tools.compaction_eval.metering import LeafMeter, MeteredBackend
from tools.compaction_eval.resume import ResumeError, load_prior
from tools.compaction_eval.spend import SpendCapExceededError, SpendGuard
from tools.compaction_eval.summary import SUMMARY_FAILED, load_records, summarise
from tools.compaction_eval.tasks import all_tasks

if TYPE_CHECKING:
    from pathlib import Path

    from persona_runtime.tier import TierRegistry

    from tools.compaction_eval.summary import RunRecord

_FIXED = ["--floor-tokens", "0", "--schema-tokens", "0"]


class _Sleeps:
    def __init__(self) -> None:
        self.waits: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)


class _Flaky:
    """Raises the given errors in order, then answers."""

    provider_name = "anthropic"
    model_name = "claude-haiku-4-5"
    supports_native_tools = True
    supports_vision = False

    def __init__(self, errors: list[Exception]) -> None:
        self.errors = list(errors)
        self.calls = 0

    async def chat(self, _messages: list[ConversationMessage], **_kw: Any) -> ChatResponse:  # noqa: ANN401
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return ChatResponse(
            content="an answer",
            usage=TokenUsage(prompt_tokens=1000, completion_tokens=100, total_tokens=1100),
            model=self.model_name,
            provider=self.provider_name,
            latency_ms=0.0,
        )

    def chat_stream(self, *_a: Any, **_kw: Any) -> Any:  # noqa: ANN401
        raise NotImplementedError


def _messages() -> list[ConversationMessage]:
    return [ConversationMessage(role="user", content="hello", created_at=datetime.now(UTC))]


def _status_error(status: int) -> ProviderError:
    return ProviderError("upstream said no", context={"status_code": str(status)})


def _leaf(
    errors: list[Exception], meter: LeafMeter, sleeps: _Sleeps
) -> tuple[_Flaky, MeteredBackend]:
    inner = _Flaky(errors)
    return inner, MeteredBackend(inner, meter=meter, tier="frontier", sleep=sleeps)  # type: ignore[arg-type]


class TestLeafRetry:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [
            BackendTimeoutError("the connection timed out"),
            RateLimitError("slow down"),
            _status_error(503),
            _status_error(429),
        ],
        ids=["timeout", "rate-limit", "503", "429"],
    )
    async def test_a_transient_error_is_retried_with_backoff(self, error: Exception) -> None:
        meter, sleeps = LeafMeter(guard=None, source=None), _Sleeps()
        inner, leaf = _leaf([error, error], meter, sleeps)
        response = await leaf.chat(_messages())
        assert response.content == "an answer"
        assert inner.calls == 3
        assert sleeps.waits == [2.0, 8.0]
        assert [c.outcome for c in meter.calls] == ["error", "error", "ok"]  # all charged
        assert all(c.cost_usd > 0 for c in meter.calls)
        assert [f.attempt for f in meter.failures] == [1, 2]
        assert all(f.transient for f in meter.failures)

    @pytest.mark.asyncio
    async def test_retry_after_is_honoured(self) -> None:
        meter, sleeps = LeafMeter(guard=None, source=None), _Sleeps()
        limited = RateLimitError("slow down", context={"retry_after_s": "12"})
        _inner, leaf = _leaf([limited], meter, sleeps)
        await leaf.chat(_messages())
        assert sleeps.waits == [12.0]
        assert meter.failures[0].retry_after_s == 12.0

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [_status_error(400), AuthenticationError("bad key"), ValueError("a bug")],
        ids=["400", "auth", "bug"],
    )
    async def test_a_non_transient_error_fails_at_once(self, error: Exception) -> None:
        meter, sleeps = LeafMeter(guard=None, source=None), _Sleeps()
        inner, leaf = _leaf([error], meter, sleeps)
        with pytest.raises(type(error)):
            await leaf.chat(_messages())
        assert inner.calls == 1
        assert sleeps.waits == []
        assert [c.outcome for c in meter.calls] == ["error"]
        assert not meter.failures[0].transient

    @pytest.mark.asyncio
    async def test_retries_run_out(self) -> None:
        meter, sleeps = LeafMeter(guard=None, source=None), _Sleeps()
        errors: list[Exception] = [_status_error(502) for _ in range(5)]
        inner, leaf = _leaf(errors, meter, sleeps)
        with pytest.raises(ProviderError):
            await leaf.chat(_messages())
        assert inner.calls == 4  # one try and three retries
        assert sleeps.waits == [2.0, 8.0, 20.0]
        assert len(meter.calls) == 4

    @pytest.mark.asyncio
    async def test_the_guard_trips_mid_retry(self) -> None:
        guard = SpendGuard(0.00001)  # the first failed attempt's charge passes 90% of it
        meter, sleeps = LeafMeter(guard=guard, source=None), _Sleeps()
        inner, leaf = _leaf([_status_error(503), _status_error(503)], meter, sleeps)
        with pytest.raises(SpendCapExceededError):
            await leaf.chat(_messages())
        assert inner.calls == 1  # the retry was never sent
        assert guard.tripped

    def test_policy_lengths(self) -> None:
        assert RetryPolicy().max_attempts == 4
        assert RetryPolicy.with_retries(0).max_attempts == 1
        assert RetryPolicy.with_retries(5).delays_s == (2.0, 8.0, 20.0, 20.0, 20.0)
        assert RetryPolicy().delay_before_retry(1, 600.0) == 60.0  # a hint is capped


class TestFailureReports:
    def test_a_message_is_scrubbed(self) -> None:
        text = (
            "model vendor/big-model-9 at https://api.example.invalid/v1 rejected "
            "the key sk-abcdef1234567890abcdef for my-model-x"
        )
        cleaned = sanitise_message(text, also_remove=["my-model-x"])
        for leaked in ("vendor/big-model-9", "example.invalid", "sk-abcdef", "my-model-x"):
            assert leaked not in cleaned

    def test_status_and_class_are_kept(self) -> None:
        info = describe_failure(_status_error(503), names=["claude-haiku-4-5"])
        assert (info.error_class, info.status_code, info.transient) == ("ProviderError", 503, True)

    def test_an_exhausted_chain_lists_classes_and_statuses_only(self) -> None:
        attempts = str(
            [
                {
                    "provider": "p",
                    "model": "vendor/secret",
                    "last_error_class": "ProviderError",
                    "last_error_status_code": 503,
                    "retried_same_model": True,
                },
                {
                    "provider": "p",
                    "model": "other",
                    "last_error_class": "EmptyCompletionError",
                    "last_error_status_code": None,
                    "retried_same_model": False,
                },
            ]
        )
        exc = AllModelsFailedError("exhausted", context={"attempts_json": attempts})
        assert exhausted_attempts(exc) == [("ProviderError", 503), ("EmptyCompletionError", None)]


def _config(*arms: Arm, max_steps: int = 20) -> EvalConfig:
    return EvalConfig(mode="fake", arms=arms, repeats=1, max_steps=max_steps, prune_ceiling=12_000)


def _summary_fails(task: Any) -> TierRegistry:  # noqa: ANN401
    """A fake registry whose frontier fails only on the step-cap summary (no tools)."""
    registry = fake_registry(task)
    backend = registry.get("frontier")
    original = backend.chat

    async def chat(messages: list[ConversationMessage], **kw: Any) -> Any:  # noqa: ANN401
        if not kw.get("tools"):
            raise _status_error(400)
        return await original(messages, **kw)

    backend.chat = chat  # type: ignore[method-assign]
    return registry


@pytest.mark.asyncio
async def test_a_failed_step_cap_summary_is_its_own_status_and_the_matrix_continues() -> None:
    seen: list[RunRecord] = []
    records = await run_matrix(
        all_tasks(("ledger_sum_07",)),
        _config(Arm("4096", 4096), Arm("8192", 8192), max_steps=3),
        registry_for=_summary_fails,
        metadata_source=None,
        guard=None,
        estimate_run_usd=lambda _task, _arm: 0.0,
        on_record=seen.append,
    )
    assert [r.status for r in records] == [SUMMARY_FAILED, SUMMARY_FAILED]
    assert all(not r.success for r in records)
    last = records[0].failures[-1]
    assert (last.level, last.call, last.status_code) == ("tier", "summary", 400)
    (row,) = [s for s in summarise(records) if s.arm == "4096"]
    assert (row.errors, row.summary_failures) == (0, 1)


@pytest.mark.asyncio
async def test_runs_are_paused_between_and_skipped_when_done() -> None:
    sleeps = _Sleeps()
    tasks = all_tasks(("ledger_sum_07", "flagged_ids_06"))
    records = await run_matrix(
        tasks,
        _config(Arm("4096", 4096), Arm("8192", 8192)),
        registry_for=fake_registry,
        metadata_source=None,
        guard=None,
        estimate_run_usd=lambda _task, _arm: 0.0,
        on_record=lambda _r: None,
        skip=frozenset({("ledger_sum_07", "8192", 0)}),
        pause_s=1.5,
        sleep=sleeps,
    )
    assert [r.key for r in records] == [
        ("ledger_sum_07", "4096", 0),
        ("flagged_ids_06", "4096", 0),
        ("flagged_ids_06", "8192", 0),
    ]
    assert sleeps.waits == [1.5, 1.5]  # between runs, never before the first


class TestResume:
    def _first_run(self, out: Path) -> None:
        code = main(
            ["--fake", "--tasks", "ledger_sum_07", "--arms", "4096", "--out", str(out), *_FIXED]
        )
        assert code == 0

    def test_finished_runs_are_reused_and_errors_rerun(self, tmp_path: Path) -> None:
        first = tmp_path / "first"
        self._first_run(first)
        broken = tmp_path / "broken"
        broken.mkdir()
        row = json.loads((first / "results.jsonl").read_text("utf-8"))
        row.update(arm="8192", budget=8192, status="error", error_class="ProviderError")
        (broken / "results.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")

        prior = load_prior(
            [first, broken], task_ids=["ledger_sum_07"], arm_labels=["4096", "8192"], repeats=1
        )
        assert prior.keys == frozenset({("ledger_sum_07", "4096", 0)})
        assert prior.read == 2

    def test_the_command_line_runs_only_what_is_missing(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        first = tmp_path / "first"
        self._first_run(first)
        second = tmp_path / "second"
        code = main(
            [
                "--fake",
                "--tasks",
                "ledger_sum_07",
                "--arms",
                "4096,8192",
                "--resume",
                str(first),
                "--out",
                str(second),
                *_FIXED,
            ]
        )
        assert code == 0
        assert "1 finished run(s) reused" in capsys.readouterr().out
        new = load_records(second / "results.jsonl")
        assert [r.arm for r in new] == ["8192"]
        combined = load_records(second / "combined.jsonl")
        assert sorted(r.arm for r in combined) == ["4096", "8192"]
        summary = (second / "summary.md").read_text("utf-8")
        assert "| 4096 |" in summary
        assert "| 8192 |" in summary
        assert "resumed from" in summary

    def test_a_directory_without_results_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ResumeError):
            load_prior([tmp_path], task_ids=["x"], arm_labels=["4096"], repeats=1)
        code = main(["--fake", "--resume", str(tmp_path), "--out", str(tmp_path / "o"), *_FIXED])
        assert code == 2
