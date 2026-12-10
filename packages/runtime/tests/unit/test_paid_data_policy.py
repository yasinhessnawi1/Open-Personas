"""The paid tier registry carries OpenRouter's no-data-collection policy; the free one does not.

D-OWNER-12-10-b item 15. The policy is attached where the paid registry BUILDS its
OpenRouter backends (:func:`persona_runtime.tier.tier_registry_from_env`), so every
caller that resolves a paid tier (chat turns, side calls, compaction, recommenders,
initiative, delegated runs, voice, the connector service) sends it without opting in.
The free plan's registry (:func:`free_tier_registry_from_env`) never does.

Real registries over dummy keys; only the SDK's ``create`` is patched, so the assertions
read the request each registry would actually send. No network.
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from persona.backends.multi_model import MultiModelChatBackend
from persona.backends.openai_compat import OpenAICompatibleBackend
from persona.backends.openrouter_data_policy import PAID_DATA_POLICY_ENV
from persona.schema.conversation import ConversationMessage
from persona_runtime.tier import free_tier_registry_from_env, tier_registry_from_env

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from persona.backends.protocol import ChatBackend
    from persona_runtime.tier import TierRegistry

_DENY = {"data_collection": "deny"}
_MODEL = "z-ai/glm-5.3"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dummy keys (no network at construction) and no inherited tier or policy settings."""
    monkeypatch.setenv("PERSONA_OPENROUTER_API_KEY", "sk-or-dummy")
    monkeypatch.setenv("PERSONA_ANTHROPIC_API_KEY", "sk-ant-dummy")
    for prefix in ("PERSONA_", "PERSONA_FREE_"):
        for tier in ("FRONTIER", "MID", "SMALL"):
            for suffix in ("MODELS", "PROVIDER", "MODEL", "API_KEY"):
                monkeypatch.delenv(f"{prefix}{tier}_{suffix}", raising=False)
    for name in ("PERSONA_PROVIDER", "PERSONA_MODEL", "PERSONA_API_KEY", PAID_DATA_POLICY_ENV):
        monkeypatch.delenv(name, raising=False)
    # The hosted product: the edition whose default is on. Community is tested below.
    monkeypatch.setenv("PERSONA_EDITION", "cloud")


def _members(registry: TierRegistry, tier: str) -> list[OpenAICompatibleBackend]:
    backend = registry.get(tier)
    assert isinstance(backend, MultiModelChatBackend)
    members = backend.backends
    assert members, "a chain with no members proves nothing"
    assert all(isinstance(m, OpenAICompatibleBackend) for m in members)
    return members  # type: ignore[return-value]


def _sent_extra_body(member: OpenAICompatibleBackend) -> dict[str, Any] | None:
    """What the member would send as ``extra_body`` (the backend's own request builder)."""
    return member._openai_extra_body()


def _user(text: str) -> ConversationMessage:
    return ConversationMessage(role="user", content=text, created_at=datetime.now(UTC))


def _completion() -> SimpleNamespace:
    message = SimpleNamespace(content="hello", tool_calls=[])
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason="stop")],
        model=_MODEL,
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )


async def _stream() -> AsyncIterator[SimpleNamespace]:
    yield SimpleNamespace(
        usage=None,
        choices=[SimpleNamespace(delta=SimpleNamespace(content="hi", tool_calls=None))],
    )
    yield SimpleNamespace(usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1), choices=[])


async def _request_kwargs(backend: ChatBackend, *, stream: bool) -> dict[str, Any]:
    """The kwargs the registry's backend hands the SDK for one call."""
    member = _members_of(backend)[0]
    create = AsyncMock(return_value=_stream() if stream else _completion())
    with patch.object(member._openai.chat.completions, "create", new=create):  # type: ignore[union-attr]
        if stream:
            [c async for c in backend.chat_stream([_user("hi")])]
        else:
            await backend.chat([_user("hi")])
    assert create.await_count == 1
    return dict(create.call_args.kwargs)


def _members_of(backend: ChatBackend) -> list[OpenAICompatibleBackend]:
    assert isinstance(backend, MultiModelChatBackend)
    return backend.backends  # type: ignore[return-value]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_paid_and_free_requests_differ_only_by_the_data_policy(
    monkeypatch: pytest.MonkeyPatch, *, stream: bool
) -> None:
    """Same model on both plans: the paid request is the free one plus the provider field."""
    monkeypatch.setenv("PERSONA_MID_MODELS", f"openrouter/{_MODEL}")
    monkeypatch.setenv("PERSONA_FREE_MID_MODELS", f"openrouter/{_MODEL}")
    paid = await _request_kwargs(tier_registry_from_env().get("mid"), stream=stream)
    free = await _request_kwargs(free_tier_registry_from_env().get("mid"), stream=stream)

    paid_body = paid.pop("extra_body")
    free_body = free.pop("extra_body")
    assert paid.keys() == free.keys()
    assert {k: v for k, v in paid.items() if k != "messages"} == {
        k: v for k, v in free.items() if k != "messages"
    }
    assert paid_body == {**free_body, "provider": _DENY}
    assert "provider" not in free_body


def test_every_openrouter_member_of_every_paid_tier_carries_the_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PERSONA_FRONTIER_MODELS", f"openrouter/{_MODEL},anthropic/claude-sonnet-5")
    monkeypatch.setenv("PERSONA_MID_MODELS", "openrouter/a/one,openrouter/b/two")
    monkeypatch.setenv("PERSONA_SMALL_MODELS", "openrouter/c/three")
    registry = tier_registry_from_env()
    seen = 0
    for tier in ("frontier", "mid", "small"):
        for member in _members(registry, tier):
            body = _sent_extra_body(member) or {}
            if member.provider_name == "openrouter":
                assert body.get("provider") == _DENY, (tier, member.model_name)
                seen += 1
            else:
                assert "provider" not in body, (tier, member.provider_name)
    assert seen == 4


def test_no_free_tier_member_carries_the_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PERSONA_FREE_FRONTIER_MODELS", "openrouter/a/one:free,openrouter/b:free")
    monkeypatch.setenv("PERSONA_FREE_MID_MODELS", "openrouter/c/two:free")
    registry = free_tier_registry_from_env()
    members = [m for tier in ("frontier", "mid") for m in _members(registry, tier)]
    assert len(members) == 3
    for member in members:
        assert "provider" not in (_sent_extra_body(member) or {})


def test_the_off_switch_removes_the_policy_from_the_paid_tiers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(PAID_DATA_POLICY_ENV, "false")
    monkeypatch.setenv("PERSONA_MID_MODELS", f"openrouter/{_MODEL}")
    (member,) = _members(tier_registry_from_env(), "mid")
    assert "provider" not in (_sent_extra_body(member) or {})


def test_the_community_edition_defaults_off_and_the_setting_turns_it_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PERSONA_EDITION", "community")
    monkeypatch.setenv("PERSONA_MID_MODELS", f"openrouter/{_MODEL}")
    (member,) = _members(tier_registry_from_env(), "mid")
    assert "provider" not in (_sent_extra_body(member) or {})
    monkeypatch.setenv(PAID_DATA_POLICY_ENV, "true")
    (member,) = _members(tier_registry_from_env(), "mid")
    assert (_sent_extra_body(member) or {}).get("provider") == _DENY


def test_a_free_mode_key_skips_the_policy_for_the_paid_tiers_with_a_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Free mode leaves only free models in the paid tiers; under the policy all would 404."""
    from loguru import logger as _loguru_logger

    monkeypatch.setenv("PERSONA_MID_MODELS", f"openrouter/{_MODEL},openrouter/x/y:free")
    captured: list[str] = []
    sink = _loguru_logger.add(lambda msg: captured.append(str(msg)), level="WARNING")
    try:
        registry = tier_registry_from_env(openrouter_subscription_mode="free")
    finally:
        _loguru_logger.remove(sink)
    (member,) = _members(registry, "mid")
    assert member.model_name == "x/y:free"
    assert "provider" not in (_sent_extra_body(member) or {})
    assert any("free mode" in line and "data policy is skipped" in line for line in captured)


def test_a_paid_mode_key_keeps_the_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PERSONA_MID_MODELS", f"openrouter/{_MODEL}")
    (member,) = _members(tier_registry_from_env(openrouter_subscription_mode="paid"), "mid")
    assert (_sent_extra_body(member) or {}).get("provider") == _DENY


def test_a_triplet_configured_openrouter_tier_carries_the_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PERSONA_FRONTIER_PROVIDER", "openrouter")
    monkeypatch.setenv("PERSONA_FRONTIER_MODEL", _MODEL)
    monkeypatch.setenv("PERSONA_FRONTIER_API_KEY", "sk-or-dummy")
    (member,) = _members(tier_registry_from_env(), "frontier")
    assert (_sent_extra_body(member) or {}).get("provider") == _DENY


def test_a_provider_only_legacy_tier_carries_the_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The defensive branch: PROVIDER is set but the resolver saw neither MODELS nor a triplet."""
    import persona_runtime.tier as tier_module
    from persona.backends.credentials import TierResolution

    monkeypatch.setenv("PERSONA_FRONTIER_PROVIDER", "openrouter")
    monkeypatch.setenv("PERSONA_FRONTIER_MODEL", _MODEL)
    monkeypatch.setenv("PERSONA_FRONTIER_API_KEY", "sk-or-dummy")
    resolved: list[str] = []

    def _unconfigured(tier_name: str, *, env: dict[str, str]) -> TierResolution:  # noqa: ARG001
        resolved.append(tier_name)
        return TierResolution(tier=tier_name, models=None, triplet=None)

    monkeypatch.setattr(tier_module, "resolve_tier_config", _unconfigured)
    registry = tier_registry_from_env()
    assert "frontier" in resolved
    assert registry.configured_tier_names == ("frontier",)
    (member,) = _members(registry, "frontier")
    assert member.provider_name == "openrouter"
    assert (_sent_extra_body(member) or {}).get("provider") == _DENY


def test_the_single_default_openrouter_backend_carries_the_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PERSONA_PROVIDER", "openrouter")
    monkeypatch.setenv("PERSONA_MODEL", _MODEL)
    monkeypatch.setenv("PERSONA_API_KEY", "sk-or-dummy")
    (member,) = _members(tier_registry_from_env(), "small")
    assert (_sent_extra_body(member) or {}).get("provider") == _DENY


# ---------------------------------------------------------------------------
# Wiring: every production place that builds a chat BackendConfig goes through the
# policy, or is named here with the reason it does not.
# ---------------------------------------------------------------------------

_POLICY_FN = "with_paid_data_policy"
#: ``(module, function)`` pairs that build a BackendConfig without the policy, and why.
_EXEMPT: dict[tuple[str, str], str] = {
    # The local ``persona chat`` CLI: the operator's own machine and key, no plans.
    ("packages/core/src/persona/cli/chat_cmd.py", "_build_backend"): "local CLI",
    # The primary slot's (provider, model) for model_name_for(); never sent to a provider.
    (
        "packages/runtime/src/persona_runtime/tier.py",
        "_tier_config_from_models_list#primary_config",
    ): "metadata only",
}
_MIN_MODULES_SCANNED = 200


def _repo_root() -> Path:
    for candidate in Path(__file__).resolve().parents:
        if (candidate / "packages").is_dir() and (candidate / "pyproject.toml").is_file():
            return candidate
    msg = "could not locate the repository root from the test file"
    raise AssertionError(msg)


def _is_backend_config_build(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name) and func.id == "BackendConfig":
        return True
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "from_env"
        and isinstance(func.value, ast.Name)
        and func.value.id == "BackendConfig"
    )


def _wrapped_calls(tree: ast.AST) -> set[int]:
    """ids of BackendConfig builds passed straight into ``with_paid_data_policy``."""
    wrapped: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == _POLICY_FN
            and node.args
            and isinstance(node.args[0], ast.Call)
        ):
            wrapped.add(id(node.args[0]))
    return wrapped


def _assigned_name(func: ast.AST, call: ast.Call) -> str | None:
    for node in ast.walk(func):
        if isinstance(node, ast.Assign) and node.value is call and len(node.targets) == 1:
            target = node.targets[0]
            return target.id if isinstance(target, ast.Name) else None
    return None


def _unwrapped_builds() -> tuple[list[tuple[str, str]], int]:
    root = _repo_root()
    paths = sorted(root.glob("packages/*/src/**/*.py"))
    assert len(paths) >= _MIN_MODULES_SCANNED, f"only {len(paths)} modules scanned"
    found: list[tuple[str, str]] = []
    total = 0
    for path in paths:
        rel = path.relative_to(root).as_posix()
        if rel == "packages/core/src/persona/backends/config.py":
            continue  # the class itself
        tree = ast.parse(path.read_text(encoding="utf-8"))
        wrapped = _wrapped_calls(tree)
        for func in ast.walk(tree):
            if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for node in ast.walk(func):
                if not (isinstance(node, ast.Call) and _is_backend_config_build(node)):
                    continue
                total += 1
                if id(node) in wrapped:
                    continue
                name = _assigned_name(func, node)
                key = f"{func.name}#{name}" if name == "primary_config" else func.name
                found.append((rel, key))
    return found, total


def test_every_production_backend_config_goes_through_the_policy() -> None:
    unwrapped, total = _unwrapped_builds()
    assert total >= 6, f"only {total} BackendConfig builds found; the scan is broken"
    unexpected = sorted(set(unwrapped) - set(_EXEMPT))
    assert not unexpected, (
        "a BackendConfig is built without with_paid_data_policy; wrap it, or add it to "
        f"_EXEMPT with the reason: {unexpected}"
    )


#: Modules that send a prompt with ``chat.completions.create``, and how each gets the policy.
#: ``openai_compat`` sends the ``extra_body`` of a BackendConfig the test above already
#: requires to go through ``with_paid_data_policy``; the image backend merges it itself.
_REQUEST_SITES: dict[str, str] = {
    "packages/core/src/persona/backends/openai_compat.py": "BackendConfig.extra_body",
    "packages/core/src/persona/imagegen/openrouter_image.py": "with_data_policy_body",
}


def test_every_prompt_request_site_is_known_and_applies_the_policy() -> None:
    """A new place that sends ``chat.completions.create`` must be added here, with its policy."""
    root = _repo_root()
    sites: set[str] = set()
    for path in sorted(root.glob("packages/*/src/**/*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "create"
                and isinstance(node.func.value, ast.Attribute)
                and node.func.value.attr == "completions"
            ):
                sites.add(path.relative_to(root).as_posix())
    assert sites, "no request sites found; the scan is broken"
    assert sites == set(_REQUEST_SITES), (
        "a module sends chat.completions.create without being listed in _REQUEST_SITES; "
        f"apply the data policy there and list it: {sorted(sites ^ set(_REQUEST_SITES))}"
    )
    image = (root / "packages/core/src/persona/imagegen/openrouter_image.py").read_text(
        encoding="utf-8"
    )
    image_tree = ast.parse(image)
    called = {
        n.func.id
        for n in ast.walk(image_tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    }
    assert {"with_data_policy_body", "paid_data_policy_enabled"} <= called


def test_the_free_registry_never_applies_the_policy_and_the_paid_one_does() -> None:
    """``_tier_config_from_models_list`` is told explicitly, by each builder, which it is."""
    tier_py = _repo_root() / "packages/runtime/src/persona_runtime/tier.py"
    tree = ast.parse(tier_py.read_text(encoding="utf-8"))
    by_caller: dict[str, list[ast.expr]] = {}
    for func in ast.walk(tree):
        if not isinstance(func, ast.FunctionDef):
            continue
        for node in ast.walk(func):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "_tier_config_from_models_list"
            ):
                kw = {k.arg: k.value for k in node.keywords}
                assert "deny_data_collection" in kw, func.name
                by_caller.setdefault(func.name, []).append(kw["deny_data_collection"])
    assert set(by_caller) == {"tier_registry_from_env", "free_tier_registry_from_env"}
    for value in by_caller["free_tier_registry_from_env"]:
        assert isinstance(value, ast.Constant)
        assert value.value is False
    for value in by_caller["tier_registry_from_env"]:
        assert not isinstance(value, ast.Constant), "the paid registry must follow the setting"
