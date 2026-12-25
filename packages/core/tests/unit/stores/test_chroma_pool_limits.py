"""The limit raises behind Chroma's index pool, on the paths a real machine rarely takes (R9-345).

On the CI runners the limits are usually raised already or plenty, so the branches that cap,
skip, or fail never run there. These drive them with a fake ``resource`` module and fake C
runtimes: every limit is only ever raised, and no failure escapes, because one that did would
stop ``ChromaBackend`` from starting and with it the community boot.
"""

from __future__ import annotations

import sys
import types
from dataclasses import dataclass, field
from typing import Any

import pytest
from persona.stores import chroma_pool
from persona.stores.chroma_pool import WANTED_FILE_HANDLES, WINDOWS_MSVCRT_CEILING

_INF = -1  # what ``resource.RLIM_INFINITY`` is on Linux


@dataclass
class _Log:
    lines: list[tuple[str, str]] = field(default_factory=list)

    def info(self, message: str, **_: Any) -> None:  # noqa: ANN401 - loguru's signature
        self.lines.append(("info", message))

    def warning(self, message: str, **_: Any) -> None:  # noqa: ANN401 - loguru's signature
        self.lines.append(("warning", message))

    def levels(self) -> list[str]:
        return [level for level, _ in self.lines]


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> _Log:
    recorder = _Log()
    monkeypatch.setattr(chroma_pool, "_log", recorder)
    return recorder


# -- the open-file limit (Linux and macOS) ----------------------------------------------------


def _fake_resource(
    monkeypatch: pytest.MonkeyPatch,
    *,
    soft: int,
    hard: int,
    refuse: type[Exception] | None = None,
) -> list[tuple[int, int]]:
    """Install a fake ``resource`` module; return the list every ``setrlimit`` call lands in."""
    calls: list[tuple[int, int]] = []

    def setrlimit(_which: int, limits: tuple[int, int]) -> None:
        if refuse is not None:
            msg = "not allowed"
            raise refuse(msg)
        calls.append(limits)

    fake = types.ModuleType("resource")
    fake.RLIMIT_NOFILE = 7  # type: ignore[attr-defined]
    fake.RLIM_INFINITY = _INF  # type: ignore[attr-defined]
    fake.getrlimit = lambda _which: (soft, hard)  # type: ignore[attr-defined]
    fake.setrlimit = setrlimit  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "resource", fake)
    monkeypatch.setattr(sys, "platform", "linux")
    return calls


def test_a_low_soft_limit_is_raised_to_the_wanted_one(
    monkeypatch: pytest.MonkeyPatch, log: _Log
) -> None:
    calls = _fake_resource(monkeypatch, soft=1024, hard=_INF)
    chroma_pool._raise_open_file_limit()
    assert calls == [(WANTED_FILE_HANDLES, _INF)]
    assert log.lines == []


def test_a_hard_limit_below_the_wanted_one_caps_the_raise_and_says_so(
    monkeypatch: pytest.MonkeyPatch, log: _Log
) -> None:
    calls = _fake_resource(monkeypatch, soft=1024, hard=4096)
    chroma_pool._raise_open_file_limit()
    assert calls == [(4096, 4096)]
    assert log.levels() == ["info"]


def test_an_unlimited_soft_limit_is_left_alone(monkeypatch: pytest.MonkeyPatch, log: _Log) -> None:
    calls = _fake_resource(monkeypatch, soft=_INF, hard=_INF)
    chroma_pool._raise_open_file_limit()
    assert calls == []
    assert log.lines == []


def test_a_soft_limit_above_the_wanted_one_is_never_lowered(
    monkeypatch: pytest.MonkeyPatch, log: _Log
) -> None:
    calls = _fake_resource(monkeypatch, soft=65536, hard=_INF)
    chroma_pool._raise_open_file_limit()
    assert calls == []
    assert log.lines == []


@pytest.mark.parametrize("refusal", [ValueError, OSError])
def test_a_refused_raise_is_logged_and_does_not_escape(
    monkeypatch: pytest.MonkeyPatch, log: _Log, refusal: type[Exception]
) -> None:
    calls = _fake_resource(monkeypatch, soft=256, hard=_INF, refuse=refusal)
    chroma_pool._raise_open_file_limit()
    assert calls == []
    assert log.levels() == ["warning"]


# -- the C runtime stdio limits (Windows) ------------------------------------------------------


@dataclass
class _FakeCrt:
    current: int
    accept: bool = True
    set_calls: list[int] = field(default_factory=list)

    def _getmaxstdio(self) -> int:
        return self.current

    def _setmaxstdio(self, new_max: int, /) -> int:
        self.set_calls.append(new_max)
        if not self.accept:
            return -1
        self.current = new_max
        return new_max


@pytest.fixture
def on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")


@pytest.mark.usefixtures("on_windows")
def test_both_runtimes_are_raised_to_their_wanted_limits(log: _Log) -> None:
    ucrt, msvcrt = _FakeCrt(current=512), _FakeCrt(current=512)
    chroma_pool._raise_windows_stdio_limits(
        [
            ("ucrt", lambda: ucrt, WANTED_FILE_HANDLES),
            ("msvcrt", lambda: msvcrt, WINDOWS_MSVCRT_CEILING),
        ]
    )
    assert ucrt.set_calls == [WANTED_FILE_HANDLES]
    assert msvcrt.set_calls == [WINDOWS_MSVCRT_CEILING]
    assert log.lines == []


@pytest.mark.usefixtures("on_windows")
def test_a_runtime_already_above_its_limit_is_never_lowered(log: _Log) -> None:
    crt = _FakeCrt(current=WANTED_FILE_HANDLES * 2)
    chroma_pool._raise_windows_stdio_limits([("ucrt", lambda: crt, WANTED_FILE_HANDLES)])
    assert crt.set_calls == []
    assert log.lines == []


@pytest.mark.usefixtures("on_windows")
def test_a_runtime_that_refuses_the_raise_is_logged_and_left_as_it_was(log: _Log) -> None:
    refusing, next_one = _FakeCrt(current=512, accept=False), _FakeCrt(current=512)
    chroma_pool._raise_windows_stdio_limits(
        [
            ("msvcrt", lambda: refusing, WINDOWS_MSVCRT_CEILING),
            ("ucrt", lambda: next_one, WANTED_FILE_HANDLES),
        ]
    )
    assert refusing.current == 512
    assert next_one.set_calls == [WANTED_FILE_HANDLES]
    assert log.levels() == ["warning"]


@pytest.mark.usefixtures("on_windows")
@pytest.mark.parametrize("failure", [OSError, AttributeError, ValueError])
def test_a_runtime_that_cannot_be_loaded_or_read_does_not_stop_the_backend(
    log: _Log, failure: type[Exception]
) -> None:
    def broken() -> _FakeCrt:
        msg = "no such runtime"
        raise failure(msg)

    class _Unreadable(_FakeCrt):
        def _getmaxstdio(self) -> int:
            msg = "unreadable"
            raise failure(msg)

    unreadable, healthy = _Unreadable(current=512), _FakeCrt(current=512)
    chroma_pool._raise_windows_stdio_limits(
        [
            ("ucrt", broken, WANTED_FILE_HANDLES),
            ("msvcrt", lambda: unreadable, WINDOWS_MSVCRT_CEILING),
            ("ucrt", lambda: healthy, WANTED_FILE_HANDLES),
        ]
    )
    assert unreadable.set_calls == []
    assert healthy.set_calls == [WANTED_FILE_HANDLES]
    assert log.levels() == ["warning", "warning"]


def test_off_windows_the_runtimes_are_not_touched(
    monkeypatch: pytest.MonkeyPatch, log: _Log
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    crt = _FakeCrt(current=512)
    chroma_pool._raise_windows_stdio_limits([("ucrt", lambda: crt, WANTED_FILE_HANDLES)])
    assert crt.set_calls == []
    assert log.lines == []
