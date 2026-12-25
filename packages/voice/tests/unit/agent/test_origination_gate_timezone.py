"""A time said on a call is read in the caller's own zone (R9-422).

The gate's judge was built without a zone, so the plan spoken back on a call said UTC while the
task it leads to is booked in the zone the chat uses. The runner now reads the zone once, at
session setup, with the chat's rule: the caller's saved zone, else the configured default.
"""

from __future__ import annotations

import ast
import inspect
from typing import TYPE_CHECKING, Any

import pytest
from persona.backends.types import ChatResponse, TokenUsage
from persona.schema.persona import Persona, PersonaIdentity
from persona_voice.agent import runner as runner_module
from persona_voice.config import VoiceConfig
from sqlalchemy import create_engine, text

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy import Engine

_load_zone = runner_module._load_user_timezone  # noqa: SLF001
_build_gate = runner_module._build_origination_gate  # noqa: SLF001


class _Judge:
    """The small tier's backend: every message is a daily 08:00 task."""

    provider_name = "openrouter"
    model_name = "vendor/small"
    supports_native_tools = False
    supports_vision = False

    async def chat(self, messages: Any, **_kwargs: Any) -> ChatResponse:  # noqa: ANN401, ARG002
        return ChatResponse(
            content=(
                '{"verdict": "standing", "goal": "read me the news", '
                '"recurrence_rrule": "FREQ=DAILY;BYHOUR=8;BYMINUTE=0"}'
            ),
            usage=TokenUsage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            model=self.model_name,
            provider=self.provider_name,
            latency_ms=1.0,
        )


def _users(tmp_path: Path, timezone: str | None) -> Engine:
    engine = create_engine(f"sqlite:///{tmp_path / 'users.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (id TEXT PRIMARY KEY, timezone TEXT)"))
        conn.execute(text("INSERT INTO users VALUES ('u1', :zone)"), {"zone": timezone})
    return engine


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("saved", "spoken_zone"),
    [
        ("America/New_York", "America/New_York"),
        (None, "Europe/Oslo"),
        ("Mars/Phobos", "Europe/Oslo"),
    ],
)
async def test_the_spoken_plan_names_the_zone_the_task_is_booked_in(
    tmp_path: Path, saved: str | None, spoken_zone: str
) -> None:
    engine = _users(tmp_path, saved)
    gate = _build_gate(
        VoiceConfig().model_copy(update={"delegation_enabled": True}),
        Persona(
            persona_id="astrid",
            identity=PersonaIdentity(name="Astrid", role="assistant", background="x"),
        ),
        _Judge(),  # type: ignore[arg-type]
        timezone=_load_zone(engine, "u1", default="Europe/Oslo"),
    )
    engine.dispose()
    assert gate is not None

    decision = await gate.on_user_turn("remind me every morning at 8 to read the news")

    assert decision.spoken is not None
    assert "every day at 08:00 your time" in decision.spoken
    assert spoken_zone in decision.spoken
    assert "UTC" not in decision.spoken


@pytest.mark.parametrize("table", [True, False], ids=["an unknown caller", "a failed read"])
def test_a_zone_that_cannot_be_read_is_the_default_and_never_breaks_the_call(
    tmp_path: Path, table: bool
) -> None:
    engine = _users(tmp_path, "Asia/Tokyo") if table else create_engine("sqlite://")
    try:
        assert _load_zone(engine, "somebody-else", default="Europe/Oslo") == "Europe/Oslo"
    finally:
        engine.dispose()


def test_the_runner_builds_the_gate_with_the_callers_zone() -> None:
    """``build_agent_session`` needs a database and a room, so its source is read."""
    tree = ast.parse(inspect.getsource(runner_module.build_agent_session))
    zones = [
        ast.unparse(keyword.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_build_origination_gate"
        for keyword in node.keywords
        if keyword.arg == "timezone"
    ]
    assert zones == [
        "_load_user_timezone(rls_engine, user_id, default=core_config.default_timezone)"
    ]
