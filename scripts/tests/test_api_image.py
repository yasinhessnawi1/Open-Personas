"""The api image installs only what the api process runs, and builds on arm64.

The Oracle server is aarch64 (2026-11-07). The api image used ``uv sync --all-packages``,
which also installed persona-voice, which at the time could not build on aarch64. Voice
runs on arm64 now, but the api never imports persona_voice (it reaches voice over HTTP),
so its image still leaves voice out. ``persona-connectors`` depends on ``persona-api`` (C1-D-1), and
the api hosts the connector transports in process (the I1 fold), so syncing that one
package installs exactly the api's closure: connectors, api, runtime and
core[documents,postgres].

Pinned here: the sync line, that its dependency closure in the lock holds no voice
package and has an aarch64 wheel (or is pure Python) for every native package, the uv
cache mount that keeps the cache out of the image layer, that no ``.env`` file anywhere
in the build context reaches an image, and that every file of the built-in skills does.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = ROOT / "packages" / "api" / "Dockerfile"
SYNC_PACKAGE = "persona-connectors"
VOICE_ONLY = {"persona-voice", "livekit", "livekit-api", "livekit-agents"}
WINDOWS_ONLY = re.compile(r"sys_platform == 'win32'|platform_system == 'Windows'")


def _lock() -> dict[str, Any]:
    return tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))


def _sync_lines() -> list[str]:
    text = DOCKERFILE.read_text(encoding="utf-8").replace("\\\n", " ")
    return [line for line in text.splitlines() if re.search(r"\buv sync\b", line)]


def closure(lock: dict[str, Any], root: str) -> set[str]:
    """Every package ``uv sync --package root`` can install, markers ignored except Windows.

    Extras named on a dependency (``persona-core[postgres]``) follow that package's
    optional dependencies for those extras. Ignoring markers over-approximates, which is
    the safe direction for a "nothing voice, nothing x86-only" check.
    """
    by_name = {p["name"]: p for p in lock["package"]}
    seen: set[str] = set()
    todo: list[tuple[str, tuple[str, ...]]] = [(root, ())]
    while todo:
        name, extras = todo.pop()
        key = f"{name}[{','.join(sorted(extras))}]"
        if key in seen:
            continue
        seen.add(key)
        package = by_name[name]
        deps = list(package.get("dependencies", []))
        for extra in extras:
            deps.extend(package.get("optional-dependencies", {}).get(extra, []))
        for dep in deps:
            if WINDOWS_ONLY.search(dep.get("marker", "")):
                continue
            todo.append((dep["name"], tuple(dep.get("extra", []))))
    return {k.split("[", 1)[0] for k in seen}


def lacks_aarch64_wheel(package: dict[str, Any]) -> bool:
    """A registry package with wheels, none of them pure Python or cp312 Linux aarch64."""
    source = package.get("source", {})
    if "registry" not in source:
        return False  # a workspace member: built from source, pure Python
    wheels = [w["url"].rsplit("/", 1)[-1] for w in package.get("wheels", [])]
    if any(w.endswith("-none-any.whl") for w in wheels):
        return False
    return not any(
        "aarch64" in w and "musllinux" not in w and re.search(r"-(cp312|cp3\d+-abi3|py3-none)", w)
        for w in wheels
    )


def test_the_api_image_syncs_only_the_api_closure() -> None:
    lines = _sync_lines()
    assert len(lines) == 1, lines
    assert "--all-packages" not in lines[0]
    for flag in ("--frozen", "--no-dev", f"--package {SYNC_PACKAGE}"):
        assert flag in lines[0], f"the api image's uv sync lacks {flag}"


def test_the_uv_cache_stays_out_of_the_image_layer() -> None:
    assert "--mount=type=cache,target=/root/.cache/uv" in _sync_lines()[0]


def test_connectors_bring_the_api_with_them() -> None:
    deps = (ROOT / "packages" / "connectors" / "pyproject.toml").read_text(encoding="utf-8")
    assert re.search(r'^\s*"persona-api', deps, re.M), "connectors must depend on persona-api"


def test_the_closure_holds_no_voice_package() -> None:
    installed = closure(_lock(), SYNC_PACKAGE)
    assert {"persona-api", "persona-core", "persona-runtime", "torch"} <= installed
    assert not installed & VOICE_ONLY, sorted(installed & VOICE_ONLY)


def test_the_closure_holds_the_libraries_that_read_documents() -> None:
    """Without them the api answers 503 to every PDF, Word and Excel file."""
    installed = closure(_lock(), SYNC_PACKAGE)
    assert {"openpyxl", "pypdf", "python-docx"} <= installed


def test_every_native_package_in_the_closure_has_an_arm64_wheel() -> None:
    lock = _lock()
    by_name = {p["name"]: p for p in lock["package"]}
    missing = []
    for name in sorted(closure(lock, SYNC_PACKAGE)):
        # torch has two entries (PyPI for non-Linux, the CPU index for Linux).
        entries = [p for p in lock["package"] if p["name"] == name] or [by_name[name]]
        if all(lacks_aarch64_wheel(p) for p in entries):
            missing.append(name)
    assert missing == []


def test_the_checks_are_not_vacuous() -> None:
    """Voice's closure DOES reach a voice-only package, and an x86-only wheel set IS caught."""
    lock = _lock()
    assert "livekit" in closure(lock, "persona-voice")
    x86_only = {
        "source": {"registry": "https://pypi.org/simple"},
        "wheels": [{"url": "https://example.test/a-1.0-cp312-cp312-manylinux_2_17_x86_64.whl"}],
    }
    assert lacks_aarch64_wheel(x86_only)


def test_no_env_file_anywhere_reaches_a_build() -> None:
    patterns = {
        line.strip()
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }
    assert {"**/.env", "**/.env.*"} <= patterns


def _reaches_a_build(path: str, rules: list[str]) -> bool:
    """Whether Docker sends ``path`` with the build: the last rule that matches it, or a
    folder it is in, decides. ``*`` and ``?`` stay inside one folder; ``**`` does not."""
    parts = path.split("/")
    parents = ["/".join(parts[:n]) for n in range(1, len(parts) + 1)]
    sent = True
    for rule in rules:
        pattern = re.escape(rule.removeprefix("!").strip("/"))
        pattern = pattern.replace(r"\*\*/", "(?:.*/)?").replace(r"\*\*", ".*")
        pattern = pattern.replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
        if any(re.fullmatch(pattern, parent) for parent in parents):
            sent = rule.startswith("!")
    return sent


def test_every_file_of_every_builtin_skill_reaches_the_image() -> None:
    """R9-152: ``**/*.md`` is ignored, so a new folder of a skill was left out in silence."""
    lines = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    rules = [line.strip() for line in lines if line.strip() and not line.startswith("#")]
    assert not _reaches_a_build("docs/any.md", rules)
    assert not _reaches_a_build("packages/core/any/notes.md", rules)
    assert not _reaches_a_build("packages/core/tests/unit/test_any.py", rules)

    builtin = ROOT / "packages" / "core" / "src" / "persona" / "skills" / "builtin"
    files = [
        path.relative_to(ROOT).as_posix()
        for path in builtin.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    ]
    assert any(name.endswith("/SKILL.md") for name in files)
    assert any("/sections/" in name for name in files)
    assert [name for name in sorted(files) if not _reaches_a_build(name, rules)] == []


def test_the_data_of_the_crisis_encoder_reaches_the_image() -> None:
    """R9-492: without the fitted heads every start would fit them again."""
    lines = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    rules = [line.strip() for line in lines if line.strip() and not line.startswith("#")]
    data = "packages/runtime/src/persona_runtime/data"
    for name in ("crisis_fewshot_train.yaml", "crisis_heads.json"):
        assert (ROOT / data / name).is_file()
        assert _reaches_a_build(f"{data}/{name}", rules)


#: Review of T1 to T6 (LOW): the Python base is pinned by its multi-arch index digest in
#: every Dockerfile, so amd64 and arm64 build from the same release and a re-tag upstream
#: cannot change a production build. Bump the digest deliberately, for security updates.
BASE = re.compile(r"^FROM python:3\.12-slim@sha256:[0-9a-f]{64} AS (builder|runtime)$")


def test_every_python_base_is_pinned_by_digest() -> None:
    checked = set()
    for dockerfile in sorted((ROOT / "packages").glob("*/Dockerfile")):
        for line in dockerfile.read_text(encoding="utf-8").splitlines():
            if line.startswith("FROM python"):
                assert BASE.match(line), f"{dockerfile.parent.name}: {line}"
                checked.add(dockerfile.parent.name)
    assert {"api", "connectors", "voice"} <= checked


def test_the_images_that_read_web_pages_hold_bytecode() -> None:
    """web_fetch starts a Python process for every page, in the api and in a voice call."""
    for package in ("api", "voice"):
        text = (ROOT / "packages" / package / "Dockerfile").read_text(encoding="utf-8")
        builder, runtime = text.split("AS runtime", 1)
        assert builder.index("UV_COMPILE_BYTECODE=1") < builder.index("uv sync --frozen")
        compiled = runtime.index(
            "RUN python -m compileall -q /usr/local/lib/python3.12 /app/packages/*/src"
        )
        # After the code is there, and while the user may still write.
        assert runtime.index("COPY --from=builder /app /app") < compiled
        assert compiled < runtime.index("USER persona")


def test_the_cache_mount_copies_out_of_the_cache() -> None:
    """With the cache on a mount, uv must COPY into the venv: a hardlink or reflink into a
    cache that is not part of the image would leave the venv's files behind."""
    builder = DOCKERFILE.read_text(encoding="utf-8").split("AS runtime", 1)[0]
    assert re.search(r"^\s*UV_LINK_MODE=copy\b", builder, re.M)
    assert "--mount=type=cache,target=/root/.cache/uv" in builder
