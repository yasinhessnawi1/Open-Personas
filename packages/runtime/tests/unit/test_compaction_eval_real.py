"""The paid mode's refusals, the redaction rule and the no-network promise (R9-335, M6).

``--real`` is never run here against a provider: its composition is replaced by stubs
over the fakes, which is enough to pin each refusal. ``--plan`` IS run for real, over a
tier configuration set in the test's own environment (no ``.env`` is read) with every
socket blocked, to prove it makes no request and prints no configured value.
"""

from __future__ import annotations

import socket
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from tools.compaction_eval import cli, real
from tools.compaction_eval.cli import _Composed, fake_registry, main
from tools.compaction_eval.fake_backends import FakeAgentBackend, FakeSummariserBackend
from tools.compaction_eval.real import (
    ConfigurationError,
    build_metadata_source,
    build_real_registry,
)
from tools.compaction_eval.tasks import all_tasks

if TYPE_CHECKING:
    from persona_runtime.tier import TierRegistry

_SENTINEL = "sentinel-model-name"
_FIXED = ["--floor-tokens", "0", "--schema-tokens", "0"]


def _stub_compose(
    monkeypatch: pytest.MonkeyPatch, registry: TierRegistry, effective: dict[int, int]
) -> None:
    def compose(_args: Any, **_kw: bool) -> _Composed:  # noqa: ANN401
        return _Composed(registry, "none", None, 12_000, effective)  # type: ignore[arg-type]

    monkeypatch.setattr(cli, "_compose_real", compose)


def _unpriced_registry() -> TierRegistry:
    from persona.backends import BackendConfig
    from persona_runtime.tier import TierConfig, TierRegistry

    (task,) = all_tasks(("ledger_sum_07",))
    agent = FakeAgentBackend(task, identity=("anthropic", "model-without-a-price"))

    def config(name: str, backend: object) -> TierConfig:
        return TierConfig(
            name=name,
            backend_config=BackendConfig(provider="anthropic", model="m", api_key=None),
            preconstructed_backend=backend,  # type: ignore[arg-type]
        )

    return TierRegistry(
        {"frontier": config("frontier", agent), "small": config("small", FakeSummariserBackend())}
    )


class TestRealRefusals:
    def test_a_clamped_budget_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (task,) = all_tasks(("ledger_sum_07",))
        _stub_compose(monkeypatch, fake_registry(task), {4096: 4096, 16384: 4096})
        code = main(["--real", "--max-usd", "5", "--arms", "4096,16384", *_FIXED])
        assert code == 2
        assert "clamped" in capsys.readouterr().err

    def test_an_unpriced_tier_is_refused_unless_allowed(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
    ) -> None:
        _stub_compose(monkeypatch, _unpriced_registry(), {4096: 4096})
        args = ["--real", "--arms", "4096", "--tasks", "ledger_sum_07", *_FIXED]
        assert main([*args, "--max-usd", "5"]) == 2
        assert "cannot price" in capsys.readouterr().err
        # Unpriced calls count at the conservative rate, so the cap has to allow for it.
        allowed = main([*args, "--max-usd", "100", "--allow-unpriced", "--out", str(tmp_path)])
        assert allowed == 0
        out = capsys.readouterr().out
        assert "NOT fully priced" in out
        assert "model-without-a-price" not in out

    def test_missing_and_invalid_caps_never_reach_composition(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def explode(*_a: Any, **_kw: Any) -> Any:  # noqa: ANN401
            msg = "composition must not run"
            raise AssertionError(msg)

        monkeypatch.setattr(cli, "_compose_real", explode)
        for argv in (["--real"], ["--real", "--max-usd", "inf"], ["--real", "--max-usd", "-1"]):
            with pytest.raises(SystemExit):
                main(argv)


class TestRedaction:
    def test_a_tier_configuration_error_names_its_class_only(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import persona_runtime.tier as tier_module

        def broken(**_kw: Any) -> Any:  # noqa: ANN401
            msg = f"cannot parse {_SENTINEL}"
            raise ValueError(msg)

        monkeypatch.setattr(tier_module, "tier_registry_from_env", broken)
        with pytest.raises(ConfigurationError) as raised:
            build_real_registry(probe_openrouter=False)
        assert "ValueError" in str(raised.value)
        assert _SENTINEL not in str(raised.value)
        assert raised.value.__cause__ is None

    def test_a_metadata_chain_error_names_its_class_only(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from persona_api.services.runtime_factory import RuntimeFactory

        def broken() -> Any:  # noqa: ANN401
            msg = f"catalog refused {_SENTINEL}"
            raise OSError(msg)

        monkeypatch.setattr(RuntimeFactory, "_build_metadata_resolver", staticmethod(broken))
        with pytest.raises(ConfigurationError) as raised:
            build_metadata_source(warm_catalog=False)
        assert "OSError" in str(raised.value)
        assert _SENTINEL not in str(raised.value)


_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})


def _host(address: Any) -> str:  # noqa: ANN401
    return str(address[0]) if isinstance(address, tuple) and address else str(address)


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every connection or lookup beyond loopback fails the test.

    Loopback stays open: on Windows the asyncio event loop builds its own self-pipe from a
    loopback socket pair, and that is not a request to anyone.
    """
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex
    getaddrinfo = socket.getaddrinfo

    def refuse(what: object) -> AssertionError:
        return AssertionError(f"a network request was attempted ({what})")

    def guarded_connect(self: socket.socket, address: Any) -> None:  # noqa: ANN401
        if _host(address) not in _LOOPBACK:
            raise refuse(_host(address))
        connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: Any) -> int:  # noqa: ANN401
        if _host(address) not in _LOOPBACK:
            raise refuse(_host(address))
        return connect_ex(self, address)

    def guarded_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if str(host) not in _LOOPBACK:
            raise refuse(host)
        return getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)


@pytest.mark.usefixtures("no_network")
def test_fake_mode_makes_no_request(tmp_path: Path) -> None:
    # The fixed prompt is measured here too: it builds a production toolbox offline.
    code = main(["--fake", "--tasks", "ledger_sum_07", "--arms", "4096", "--out", str(tmp_path)])
    assert code == 0


@pytest.mark.usefixtures("no_network")
def test_plan_mode_makes_no_request_and_prints_no_configured_value(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in (
        "PERSONA_OPENROUTER_API_KEY",
        "PERSONA_MID_MODELS",
        "PERSONA_FREE_FRONTIER_MODELS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PERSONA_FRONTIER_MODELS", "anthropic/claude-sonnet-4-6")
    monkeypatch.setenv("PERSONA_SMALL_MODELS", "anthropic/claude-haiku-4-5")
    monkeypatch.setenv("PERSONA_ANTHROPIC_API_KEY", "placeholder")
    monkeypatch.setattr(real, "load_env_file", lambda _path: Path("stub.env"))  # no .env read

    code = main(["--plan", "--arms", "4096,16384:noprune"])

    assert code == 0
    out = capsys.readouterr().out
    assert "tier frontier: 1 member(s), priced" in out
    assert "openrouter subscription mode: not probed" in out
    assert "16384:noprune (budget 16384, prune 0)" in out
    for configured in ("claude-sonnet-4-6", "claude-haiku-4-5", "placeholder"):
        assert configured not in out
