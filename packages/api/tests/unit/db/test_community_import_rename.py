"""A complete community import renames its sources even if Windows holds them a moment (R9-332).

The import closes the legacy SQLite engine and the Chroma backend, then renames both to
``*.migrated-<stamp>``. On Windows the closed files can stay held for a moment (SQLite, an
antivirus or indexing scan), and a refused rename there failed the boot of an import that
had already finished. The rename now goes through ``rename_when_released``.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from persona import released_rename
from persona_api.db.community import create_community_schema, make_community_engine
from persona_api.db.community_import import CommunityImporter

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine


def _importer(tmp_path: Path) -> CommunityImporter:
    sqlite_path = tmp_path / ".persona_community.db"
    sqlite_path.write_bytes(b"")
    chroma_path = tmp_path / ".persona_chroma"
    chroma_path.mkdir()
    # The rename touches only the two source paths, never the target or the embedder.
    engine: Engine = None  # type: ignore[assignment]
    return CommunityImporter(
        sqlite_path=sqlite_path,
        chroma_path=chroma_path,
        target_engine=engine,
        embedder=None,  # type: ignore[arg-type]
    )


def test_a_source_held_for_a_moment_is_still_renamed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    importer = _importer(tmp_path)
    real = Path.rename
    refused: list[str] = []

    def _held_once(src: Path, dest: Path) -> Path:
        if src.name == ".persona_chroma" and not refused:
            refused.append(src.name)
            raise PermissionError(13, "Access is denied")
        return real(src, dest)

    monkeypatch.setattr(Path, "rename", _held_once)
    # Retry here on every platform, with no real wait, so the test runs the same anywhere.
    original = released_rename.rename_when_released

    def _fast(src: Path, dest: Path, **kwargs: Any) -> Path:  # noqa: ANN401
        return original(src, dest, attempts=3, sleep=lambda _s: None, **kwargs)

    monkeypatch.setattr("persona_api.db.community_import.rename_when_released", _fast)

    renamed = importer._rename_sources()  # noqa: SLF001

    assert refused == [".persona_chroma"]
    names = sorted(Path(p).name for p in renamed)
    assert names[0].startswith(".persona_chroma.migrated-")
    assert names[1].startswith(".persona_community.db.migrated-")
    assert not (tmp_path / ".persona_chroma").exists()
    assert not (tmp_path / ".persona_community.db").exists()


def _no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    original = released_rename.rename_when_released

    def _fast(src: Path, dest: Path) -> Path:
        # Real, short waits: a test that opens Chroma for real can meet the real race too.
        return original(src, dest, attempts=4)

    monkeypatch.setattr("persona_api.db.community_import.rename_when_released", _fast)


def test_a_chroma_folder_held_past_every_try_leaves_the_import_to_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review MEDIUM-1: the next boot finds the import only by its SQLite file.

    So the Chroma folder is renamed first. If it is still held after every try, the boot
    fails with the SQLite file still in place, and the next boot resumes the import (every
    unit skipped, the vector leg returning once its folder is gone) and renames what is left.
    """
    importer = _importer(tmp_path)
    sqlite_path = tmp_path / ".persona_community.db"
    chroma_path = tmp_path / ".persona_chroma"
    # A legacy store with no personas or conversations: the real vector leg has no unit.
    engine = make_community_engine(sqlite_path)
    create_community_schema(engine)
    engine.dispose()
    real = Path.rename
    held = {"chroma": True}

    def _rename(src: Path, dest: Path) -> Path:
        if src.name == ".persona_chroma" and held["chroma"]:
            raise PermissionError(13, "Access is denied")
        return real(src, dest)

    monkeypatch.setattr(Path, "rename", _rename)
    _no_wait(monkeypatch)
    # Every unit is already journalled: a stand-in for the import's Postgres journal.
    monkeypatch.setattr(importer, "_ensure_journal", lambda: None)
    monkeypatch.setattr(importer, "_completed_units", lambda: {"table:personas"})

    def _tables(_source: Any, done: set[str], expected: set[str], report: Any) -> None:  # noqa: ANN401
        expected.add("table:personas")
        assert "table:personas" in done
        report.units_skipped += 1

    monkeypatch.setattr(importer, "_import_tables", _tables)
    real_vectors = importer._import_vectors  # noqa: SLF001
    monkeypatch.setattr(importer, "_import_vectors", lambda *_a: None)

    with pytest.raises(PermissionError):
        importer.run()
    assert sqlite_path.exists()
    assert chroma_path.is_dir()
    assert importer.has_legacy_data()

    # The next boot: the folder is free now. The real vector leg opens and closes it.
    held["chroma"] = False
    monkeypatch.setattr(importer, "_import_vectors", real_vectors)
    first = importer.run()
    assert first.journal_complete
    assert not sqlite_path.exists()
    assert not chroma_path.exists()
    names = sorted(Path(p).name for p in first.renamed)
    assert [n.split(".migrated-")[0] for n in names] == [".persona_chroma", ".persona_community.db"]


def test_a_sqlite_file_held_past_every_try_leaves_the_import_to_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other order of failure: the folder is renamed, the SQLite file stays held.

    The next boot still finds the SQLite file, resumes, finds no Chroma folder (the vector
    leg returns at once) and renames the SQLite file.
    """
    importer = _importer(tmp_path)
    sqlite_path = tmp_path / ".persona_community.db"
    real = Path.rename
    held = {"sqlite": True}

    def _rename(src: Path, dest: Path) -> Path:
        if src.name == ".persona_community.db" and held["sqlite"]:
            raise PermissionError(13, "Access is denied")
        return real(src, dest)

    monkeypatch.setattr(Path, "rename", _rename)
    _no_wait(monkeypatch)
    with pytest.raises(PermissionError):
        importer._rename_sources()  # noqa: SLF001
    assert importer.has_legacy_data()
    assert not (tmp_path / ".persona_chroma").exists()

    held["sqlite"] = False
    monkeypatch.setattr(importer, "_ensure_journal", lambda: None)
    monkeypatch.setattr(importer, "_completed_units", lambda: {"table:personas"})
    monkeypatch.setattr(
        importer,
        "_import_tables",
        lambda _s, _d, expected, _r: expected.add("table:personas"),
    )
    report = importer.run()  # the real vector leg: no folder, so nothing to open
    assert report.journal_complete
    assert [Path(p).name.split(".migrated-")[0] for p in report.renamed] == [
        ".persona_community.db"
    ]
    assert not sqlite_path.exists()
