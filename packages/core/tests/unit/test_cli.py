"""Tests for ``persona.cli``.

Uses typer's ``CliRunner`` to invoke commands without spawning a subprocess.
The ``persona chat`` REPL is exercised in the integration suite where it can
talk to a real ChromaBackend (this file covers validate/init/audit/run).
"""

from __future__ import annotations

from pathlib import Path
from typing import get_args

import pytest
import typer
import yaml
from persona.audit import StoreKind
from persona.cli.main import app
from typer.testing import CliRunner

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "personas"
VALID_FIXTURES = sorted((FIXTURES / "valid").glob("*.yaml"))
INVALID_FIXTURES = sorted((FIXTURES / "invalid").glob("*.yaml"))


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


# -- validate ---------------------------------------------------------------


class TestValidateCommand:
    @pytest.mark.parametrize("fixture", VALID_FIXTURES, ids=lambda p: p.name)
    def test_exits_zero_on_valid(self, runner: CliRunner, fixture: Path) -> None:
        result = runner.invoke(app, ["validate", str(fixture)])
        assert result.exit_code == 0, result.stderr
        assert "valid" in result.stdout

    @pytest.mark.parametrize("fixture", INVALID_FIXTURES, ids=lambda p: p.name)
    def test_exits_one_on_invalid(self, runner: CliRunner, fixture: Path) -> None:
        result = runner.invoke(app, ["validate", str(fixture)])
        assert result.exit_code == 1, result.stdout


# -- init -------------------------------------------------------------------


class TestInitCommand:
    def test_writes_a_valid_yaml(self, runner: CliRunner, tmp_path: Path) -> None:
        output = tmp_path / "new_persona.yaml"
        # typer.prompt reads from stdin one line at a time; emulate the
        # ordered-prompts flow: persona_id, name, role, background,
        # language_default, constraints empty, tools empty, skills empty.
        responses = (
            "\n".join(
                [
                    "",  # persona_id (accept default)
                    "Astrid",  # name
                    "tester role",  # role
                    "Background text",  # background
                    "",  # language_default (default en)
                    "",  # constraints[+] (empty → exit list)
                    "",  # tools (empty → skip)
                    "",  # skills (empty → skip)
                ]
            )
            + "\n"
        )
        result = runner.invoke(app, ["init", "--output", str(output)], input=responses)
        assert result.exit_code == 0, result.stderr
        assert output.exists()
        doc = yaml.safe_load(output.read_text(encoding="utf-8"))
        assert doc["identity"]["name"] == "Astrid"
        assert doc["schema_version"] == "1.0"

        # And the file we wrote is validatable.
        validate_result = runner.invoke(app, ["validate", str(output)])
        assert validate_result.exit_code == 0

    def test_init_with_from_is_stub(self, runner: CliRunner, tmp_path: Path) -> None:
        result = runner.invoke(
            app,
            [
                "init",
                "--output",
                str(tmp_path / "x.yaml"),
                "--from",
                "a Norwegian legal assistant",
            ],
        )
        assert result.exit_code == 2
        assert "LLM-assisted" in result.stderr

    def test_init_refuses_to_overwrite_without_confirmation(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        existing = tmp_path / "p.yaml"
        existing.write_text("existing: true\n", encoding="utf-8")
        # Default for confirm is "no"; sending an empty line should abort.
        result = runner.invoke(app, ["init", "--output", str(existing)], input="\n")
        assert result.exit_code == 0
        assert "aborted" in result.stdout


# -- run --------------------------------------------------------------------


class TestRunCommandRemoved:
    """``persona run`` was a stub and is gone (R9-032); core never depends on the runtime."""

    def test_run_is_an_unknown_command(self, runner: CliRunner) -> None:
        result = runner.invoke(app, ["run", "any", "task"])
        assert result.exit_code == 2
        assert "No such command 'run'" in result.output
        assert "persona-runtime" not in result.output

    def test_help_lists_no_run_command(self, runner: CliRunner) -> None:
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0
        names = {cmd.name for cmd in typer.main.get_command(app).commands.values()}
        assert "run" not in names
        first_words = [line.strip(" \u2502").split()[:1] for line in result.stdout.splitlines()]
        assert ["run"] not in first_words


# -- audit ------------------------------------------------------------------


class TestAuditCommand:
    def test_audit_on_missing_log_prints_no_events(
        self,
        runner: CliRunner,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Redirect both chroma + audit roots into tmp_path so the audit log
        # we read from doesn't exist (it will simply have no events).
        monkeypatch.setenv("PERSONA_CHROMA_PATH", str(tmp_path / "chroma"))
        monkeypatch.setenv("PERSONA_AUDIT_PATH", str(tmp_path / "audit_dir"))
        result = runner.invoke(app, ["audit", str(VALID_FIXTURES[0])])
        assert result.exit_code == 0, result.stderr
        assert "no audit events" in result.stdout

    def test_audit_rejects_unknown_store_filter(
        self,
        runner: CliRunner,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("PERSONA_CHROMA_PATH", str(tmp_path / "chroma"))
        monkeypatch.setenv("PERSONA_AUDIT_PATH", str(tmp_path / "audit_dir"))
        result = runner.invoke(
            app,
            ["audit", str(VALID_FIXTURES[0]), "--store", "bogus"],
        )
        assert result.exit_code != 0

    @pytest.mark.parametrize("store", get_args(StoreKind))
    def test_audit_accepts_every_current_store_kind(
        self,
        runner: CliRunner,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        store: str,
    ) -> None:
        """R9-031's "same class of gap": ``--store`` used to hardcode the
        original four typed stores, silently rejecting every kind added since
        (episodic_gist, knowledge_graph, skill — and now core_memory). It is
        now derived from ``persona.audit.StoreKind`` itself, so it can never
        drift again — this pins every CURRENT member accepted, not a
        hand-copied subset.

        R9-184: this parametrize list WAS a hand-copied subset, which is the
        very drift the docstring above claims is impossible: it silently
        stopped covering the newest kind the moment one was added. It now reads
        ``get_args(StoreKind)``, the same source the command itself reads."""
        monkeypatch.setenv("PERSONA_CHROMA_PATH", str(tmp_path / "chroma"))
        monkeypatch.setenv("PERSONA_AUDIT_PATH", str(tmp_path / "audit_dir"))
        result = runner.invoke(
            app,
            ["audit", str(VALID_FIXTURES[0]), "--store", store],
        )
        assert result.exit_code == 0, result.stderr
        assert "no audit events" in result.stdout

    def test_audit_renders_a_voice_session_lifecycle_row(
        self,
        runner: CliRunner,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """R9-184: a lifecycle event has to be READABLE once reopened, not just stored.

        The three voice session events carry their identity in ``metadata``
        (``session_id``), and the printed line dropped metadata entirely, so a
        durable record of three calls read back as three indistinguishable rows.
        """
        from datetime import UTC, datetime

        from persona.audit import AuditAction, AuditEvent, JSONLAuditLogger
        from persona.schema.chunks import WriteSource
        from persona.schema.persona import Persona

        audit_root = tmp_path / "audit_dir"
        monkeypatch.setenv("PERSONA_CHROMA_PATH", str(tmp_path / "chroma"))
        monkeypatch.setenv("PERSONA_AUDIT_PATH", str(audit_root))
        persona_id = Persona.from_yaml(VALID_FIXTURES[0]).persona_id
        assert persona_id is not None

        logger = JSONLAuditLogger(audit_root)
        for action in (
            AuditAction.SESSION_CREATED,
            AuditAction.SESSION_ACTIVE,
            AuditAction.SESSION_ENDED,
        ):
            logger.emit(
                AuditEvent(
                    timestamp=datetime.now(UTC),
                    persona_id=persona_id,
                    action=action,
                    store="voice_session",
                    source=WriteSource.SYSTEM,
                    written_by="u-owner",
                    metadata={"session_id": "sess-42", "conversation_id": "conv-7"},
                )
            )

        result = runner.invoke(app, ["audit", str(VALID_FIXTURES[0]), "--store", "voice_session"])
        assert result.exit_code == 0, result.stderr
        assert result.stdout.count("sess-42") == 3
        for action in ("session_created", "session_active", "session_ended"):
            assert action in result.stdout

    def test_audit_invalid_since_value_is_rejected(
        self,
        runner: CliRunner,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("PERSONA_CHROMA_PATH", str(tmp_path / "chroma"))
        monkeypatch.setenv("PERSONA_AUDIT_PATH", str(tmp_path / "audit_dir"))
        result = runner.invoke(
            app,
            ["audit", str(VALID_FIXTURES[0]), "--since", "tomorrow"],
        )
        assert result.exit_code != 0


# -- help -------------------------------------------------------------------


class TestHelp:
    def test_top_level_help(self, runner: CliRunner) -> None:
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0
        for cmd in ("init", "validate", "chat", "audit", "repair"):
            assert cmd in result.stdout
