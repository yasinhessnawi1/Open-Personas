"""The text of a web page is taken out in a process of its own, which is stopped in time.

These tests start the process for real.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from typing import TYPE_CHECKING, Any

import pytest
import trafilatura
from persona.tools import readable_text as module
from persona.tools.readable_text import PageReader, PageReaderBusyError

if TYPE_CHECKING:
    from pathlib import Path

_WORDS = "Rent disputes go to a tribunal that sits in Oslo, Bergen and Trondheim, fünf Tage. "
_PAGE = f"<html><body><nav>menu</nav><article><p>{_WORDS * 5}</p></article></body></html>"


async def _read(
    page: bytes = b"", codec: str = "utf-8", *, by: PageReader | None = None
) -> str | None:
    return await (by or PageReader()).read(page, codec, wait_seconds=60)


def _child_runs(monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    monkeypatch.setattr(module, "_CHILD", ("-c", code))


@pytest.mark.parametrize("codec", ["utf-8", "cp1252", "utf-16-le"])
@pytest.mark.asyncio
async def test_the_text_is_taken_out_by_another_process(
    monkeypatch: pytest.MonkeyPatch, codec: str
) -> None:
    def not_here(*_a: object, **_k: object) -> str:
        raise AssertionError("the page was read in this process")

    monkeypatch.setattr(trafilatura, "extract", not_here)
    text = await _read(_PAGE.encode(codec), codec)
    assert text is not None
    assert "Trondheim, fünf Tage." in text
    assert "menu" not in text


@pytest.mark.asyncio
async def test_a_page_without_text_is_empty_and_not_a_failure() -> None:
    assert await _read(b"<html><body></body></html>", "utf-8") == ""


@pytest.mark.asyncio
async def test_a_process_that_takes_too_long_is_stopped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mark = tmp_path / "went on"
    code = f"import pathlib, time; time.sleep(2); pathlib.Path({str(mark)!r}).touch()"
    _child_runs(monkeypatch, code)
    monkeypatch.setattr(module, "READ_SECONDS", 0.5)
    assert await _read() is None
    await asyncio.sleep(3)
    assert not mark.exists()


@pytest.mark.asyncio
async def test_a_process_that_breaks_off_gives_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _child_runs(monkeypatch, "import os; print('half', flush=True); os._exit(3)")
    assert await _read() is None


@pytest.mark.asyncio
async def test_the_process_gets_none_of_the_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "secret")
    _child_runs(monkeypatch, "import os; print(os.environ.get('DATABASE_URL', 'nothing'))")
    assert (await _read() or "").strip() == "nothing"


# Says that it runs, then takes the seconds that its page names, and says that it is done.
_SLOW = """
import pathlib, sys, time, uuid
mark = pathlib.Path({folder!r}, uuid.uuid4().hex)
page = sys.stdin.read()
mark.with_suffix(".began").touch()
time.sleep(float(page))
mark.with_suffix(".done").touch()
print("read")
"""


def _slow_children(monkeypatch: pytest.MonkeyPatch, folder: Path) -> None:
    _child_runs(monkeypatch, _SLOW.format(folder=str(folder)))


def _count(folder: Path, what: str) -> int:
    return len(list(folder.glob(f"*.{what}")))


async def _until_begun(folder: Path, children: int) -> None:
    async with asyncio.timeout(30):
        while _count(folder, "began") < children:
            await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_a_cancelled_caller_takes_its_child_with_it_and_frees_the_place(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    children: list[subprocess.Popen[bytes]] = []
    start = subprocess.Popen

    def started(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:  # noqa: ANN401
        children.append(start(*args, **kwargs))
        return children[-1]

    monkeypatch.setattr(module.subprocess, "Popen", started)
    monkeypatch.setattr(module, "READ_SECONDS", 1000.0)
    _slow_children(monkeypatch, tmp_path)
    reader = PageReader()
    callers = [asyncio.create_task(_read(b"900", by=by)) for by in (reader, PageReader())]
    await _until_begun(tmp_path, 2)
    for caller in callers:
        caller.cancel()
    assert [type(r) for r in await asyncio.gather(*callers, return_exceptions=True)] == [
        asyncio.CancelledError
    ] * 2
    # Ended, and waited for: a child that nobody waits for would stay as a zombie.
    assert all(child.returncode is not None for child in children)
    # Both the place and the turn are free.
    async with asyncio.timeout(60):
        assert (await _read(b"0", by=reader) or "").strip() == "read"


@pytest.mark.asyncio
async def test_a_second_person_is_served_while_the_first_has_slow_pages(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(module, "READ_SECONDS", 1000.0)
    _slow_children(monkeypatch, tmp_path)
    first = PageReader()
    slow = [asyncio.create_task(_read(b"900", by=first)) for _ in range(3)]
    await _until_begun(tmp_path, 1)
    async with asyncio.timeout(60):
        assert (await _read(b"0") or "").strip() == "read"
    assert _count(tmp_path, "began") == 2  # one of the first person, one of the second
    for caller in slow:
        caller.cancel()
    await asyncio.gather(*slow, return_exceptions=True)


@pytest.mark.asyncio
async def test_who_gets_no_place_in_time_is_told_that_the_reader_is_busy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(module, "READ_SECONDS", 1000.0)
    _slow_children(monkeypatch, tmp_path)
    slow = [asyncio.create_task(_read(b"900")) for _ in range(2)]
    await _until_begun(tmp_path, 2)
    monkeypatch.setattr(module, "WAIT_SECONDS", 0.2)
    with pytest.raises(PageReaderBusyError):
        await _read(b"0")
    assert _count(tmp_path, "began") == 2
    for caller in slow:
        caller.cancel()
    await asyncio.gather(*slow, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_free_place_is_taken_even_when_no_time_is_left_to_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _child_runs(monkeypatch, "print('read')")
    assert (await PageReader().read(b"", "utf-8", wait_seconds=0) or "").strip() == "read"


@pytest.mark.skipif(sys.platform != "linux", reason="these limits exist on Linux only")
@pytest.mark.asyncio
async def test_the_process_has_a_limit_on_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    child = module._CHILD[-1]
    code = (
        f"import runpy; runpy.run_path({child!r})['_limit_this_process'](); "
        "x = bytearray(2 * 1024 ** 3); print('got it')"
    )
    _child_runs(monkeypatch, code)
    assert await _read() is None
