"""A rename Windows refuses for a moment after a close is tried again (R9-332)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from persona.released_rename import rename_when_released


class _RefusesFirst:
    """A ``Path.rename`` stand-in that raises ``error`` for the first ``times`` calls."""

    def __init__(self, times: int, error: OSError) -> None:
        self.times = times
        self.error = error
        self.calls = 0
        real = Path.rename

        def _rename(src: Path, dest: Path) -> Path:
            self.calls += 1
            if self.calls <= self.times:
                raise self.error
            return real(src, dest)

        # A plain function, so it binds as a method once set on ``Path``.
        self.rename = _rename


def _denied() -> PermissionError:
    return PermissionError(13, "Access is denied")


def test_a_rename_refused_for_a_moment_lands_after_a_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / ".persona_chroma"
    src.mkdir()
    refuses = _RefusesFirst(times=3, error=_denied())
    monkeypatch.setattr(Path, "rename", refuses.rename)
    waits: list[float] = []

    moved = rename_when_released(
        src, tmp_path / ".persona_chroma.migrated", attempts=5, sleep=waits.append
    )

    assert moved.is_dir()
    assert not src.exists()
    assert refuses.calls == 4
    assert waits == [0.05, 0.1, 0.2]


def test_the_wait_between_tries_is_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "legacy.db"
    src.write_text("x")
    monkeypatch.setattr(Path, "rename", _RefusesFirst(times=7, error=_denied()).rename)
    waits: list[float] = []

    rename_when_released(src, tmp_path / "legacy.db.migrated", attempts=8, sleep=waits.append)

    assert waits == [0.05, 0.1, 0.2, 0.4, 0.8, 1.0, 1.0]


def test_a_path_still_held_after_every_try_raises_the_last_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / ".persona_chroma"
    src.mkdir()
    last = _denied()
    refuses = _RefusesFirst(times=99, error=last)
    monkeypatch.setattr(Path, "rename", refuses.rename)
    waits: list[float] = []

    with pytest.raises(PermissionError) as info:
        rename_when_released(src, tmp_path / "dest", attempts=3, sleep=waits.append)

    assert info.value is last

    assert refuses.calls == 3
    assert len(waits) == 2
    assert src.is_dir()


def test_any_other_error_is_raised_at_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / ".persona_chroma"
    src.mkdir()
    refuses = _RefusesFirst(times=1, error=FileNotFoundError(2, "gone"))
    monkeypatch.setattr(Path, "rename", refuses.rename)
    waits: list[float] = []

    with pytest.raises(FileNotFoundError):
        rename_when_released(src, tmp_path / "dest", attempts=5, sleep=waits.append)

    assert refuses.calls == 1
    assert waits == []


def test_one_attempt_means_no_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "a"
    src.mkdir()
    refuses = _RefusesFirst(times=1, error=_denied())
    monkeypatch.setattr(Path, "rename", refuses.rename)

    with pytest.raises(PermissionError):
        rename_when_released(src, tmp_path / "b", attempts=1, sleep=pytest.fail)

    assert refuses.calls == 1


def test_attempts_below_one_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="at least 1"):
        rename_when_released(tmp_path / "a", tmp_path / "b", attempts=0)


def test_a_free_path_is_renamed_without_waiting(tmp_path: Path) -> None:
    src = tmp_path / "free"
    src.mkdir()

    moved = rename_when_released(src, tmp_path / "moved", sleep=pytest.fail)

    assert moved == tmp_path / "moved"
    assert moved.is_dir()


@pytest.mark.parametrize(("platform", "tries"), [("win32", 8), ("linux", 1), ("darwin", 1)])
def test_by_default_only_windows_tries_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, tries: int
) -> None:
    """Review LOW-1: the default is 8 tries on Windows and one try anywhere else."""
    src = tmp_path / "held"
    src.mkdir()
    refuses = _RefusesFirst(times=99, error=_denied())
    monkeypatch.setattr(Path, "rename", refuses.rename)
    monkeypatch.setattr(sys, "platform", platform)
    waits: list[float] = []

    with pytest.raises(PermissionError):
        rename_when_released(src, tmp_path / "dest", sleep=waits.append)

    assert refuses.calls == tries
    assert len(waits) == tries - 1
