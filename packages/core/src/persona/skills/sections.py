"""Skill sections: the detail files a persona reads on demand (Spec S4).

``SKILL.md`` is the front page and is always injected. Detail lives beside it, in
``<skill>/sections/<name>.md``, and reaches the model verbatim when it calls ``use_skill``
with a ``section``.

**Why a directory of its own.** ``supplements/`` already means "staged into the sandbox for
``code_execution``", and existing skills have one. Making those files readable here would
change the consent hash of every such skill. A new directory changes nothing for a skill
that does not use it.

**What keeps a read inside the skill.** The model never supplies a path. It supplies a name,
which is only looked up among the sections recorded on the spec; those names come from
listing one directory and match a pattern with no path syntax. A file that is a link, or
that is reached through one (symlink or Windows junction), is not a section.

**What keeps a read honest.** Each section's hash is recorded on the spec and is part of the
skill's ``content_hash``, which consent is bound to. A read hashes the text it is about to
return, so the model gets the text that was approved or nothing.
"""

from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from typing import TYPE_CHECKING

from pydantic import ValidationError

from persona.errors import SkillSectionError
from persona.logging import get_logger
from persona.schema.skills import SkillSection
from persona.skills._tokens import count_tokens

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from persona.schema.skills import SkillSpec

__all__ = [
    "SECTIONS_DIR",
    "list_sections",
    "mapped_section_names",
    "read_section",
    "skill_content_hash",
]

_logger = get_logger("skills.sections")

SECTIONS_DIR = "sections"

# A fetched skill is untrusted input and a scan reads every section, so both are bounded.
_MAX_SECTIONS = 32
_MAX_SECTION_BYTES = 64 * 1024

# Section bodies are at most 64 KiB, so the cache holds at most 4 MiB.
_BODY_CACHE_SIZE = 64

# Blanks are ``[ \t]`` and never ``\s``, which also matches line ends: each blank line would
# then start a new scan over all the others, and one fetched file could take hours.
_MAP_HEADING = re.compile(r"^##[ \t]+Sections[ \t]*$", re.MULTILINE)
_NEXT_HEADING = re.compile(r"^#{1,2}\s", re.MULTILINE)
_MAP_ENTRY = re.compile(r"^[ \t]*[-*][ \t]+`([^`\n]+)`", re.MULTILINE)


def list_sections(skill_dir: Path) -> tuple[SkillSection, ...]:
    """The readable sections of the skill in ``skill_dir``, sorted by name.

    A file that cannot be a section (a link, too large, not UTF-8, a name with other
    characters than ``a-z 0-9 _ -``) is left out and reported at WARNING: it is then
    neither readable nor part of the consent hash.
    """
    directory = skill_dir / SECTIONS_DIR
    if not directory.is_dir():
        return ()
    found: list[SkillSection] = []
    for path in sorted(directory.iterdir()):
        if path.suffix != ".md":
            continue
        if len(found) == _MAX_SECTIONS:
            _logger.warning(
                "skill has too many sections; the rest are not readable",
                skill=skill_dir.name,
                limit=_MAX_SECTIONS,
            )
            break
        try:
            text = _read_text(skill_dir, path.stem)
            data = text.encode("utf-8")
            found.append(
                SkillSection(
                    name=path.stem,
                    size_bytes=len(data),
                    token_count=count_tokens(text),
                    sha256=hashlib.sha256(data).hexdigest(),
                )
            )
        except (OSError, ValueError, SkillSectionError) as exc:
            _logger.warning(
                "skill section is not readable; leaving it out",
                skill=skill_dir.name,
                file=path.name,
                reason="invalid section name"
                if isinstance(exc, ValidationError)
                else str(exc)[:200],
            )
    return tuple(found)


def skill_content_hash(body: str, sections: Sequence[SkillSection]) -> str:
    """The hash consent is bound to: the body and every readable section.

    Without sections this is the plain sha256 of the body, unchanged since Spec S1, so a
    consent given before sections existed still holds. With sections, the hashed bytes start
    with ``0xFF``, which no UTF-8 text contains: no body of a skill without sections can be
    written to collide with the hash of a skill that has them.
    """
    if not sections:
        return hashlib.sha256(body.encode("utf-8")).hexdigest()
    manifest = json.dumps(
        {
            "body": hashlib.sha256(body.encode("utf-8")).hexdigest(),
            "sections": {s.name: s.sha256 for s in sections},
        },
        sort_keys=True,
    )
    return hashlib.sha256(b"\xff" + manifest.encode("utf-8")).hexdigest()


def read_section(skill: SkillSpec, name: str) -> str:
    """The text of section ``name``, exactly as it was when the skill was hashed.

    Raises:
        SkillSectionError: the skill has no such section, or its file is gone, is a link, or
            no longer matches the recorded hash.
    """
    section = next((s for s in skill.sections if s.name == name), None)
    if section is None:
        raise SkillSectionError("no such section", context={"skill": skill.name})
    content_hash = skill.provenance.content_hash if skill.provenance else None
    return _verified_body(skill.path, content_hash, section)


@lru_cache(maxsize=_BODY_CACHE_SIZE)
def _verified_body(skill_dir: Path, content_hash: str | None, section: SkillSection) -> str:  # noqa: ARG001
    """Read and verify one body. ``content_hash`` is part of the cache key only."""
    try:
        text = _read_text(skill_dir, section.name)
    except (OSError, ValueError) as exc:
        raise SkillSectionError(
            "section file cannot be read",
            context={"section": section.name, "error": type(exc).__name__},
        ) from exc
    if hashlib.sha256(text.encode("utf-8")).hexdigest() != section.sha256:
        raise SkillSectionError(
            "section file changed since the skill was loaded", context={"section": section.name}
        )
    return text


def _read_text(skill_dir: Path, name: str) -> str:
    """Read ``<skill_dir>/sections/<name>.md``, refusing a path that leads anywhere else.

    ``resolve`` follows symlinks and junctions alike, so comparing its result with the
    literal location refuses both. Line endings and a BOM are normalised as they are for
    ``SKILL.md``, so a checkout with CRLF has the same hash.
    """
    path = skill_dir / SECTIONS_DIR / f"{name}.md"
    try:
        real = path.resolve(strict=True)
    except RuntimeError as exc:  # a link that leads back to itself, before Python 3.13
        raise SkillSectionError("section is a link", context={"section": name}) from exc
    if real != skill_dir.resolve() / SECTIONS_DIR / f"{name}.md":
        raise SkillSectionError("section is a link", context={"section": name})
    with path.open("rb") as handle:
        data = handle.read(_MAX_SECTION_BYTES + 1)
    if len(data) > _MAX_SECTION_BYTES:
        raise SkillSectionError(
            "section is too large", context={"section": name, "limit": str(_MAX_SECTION_BYTES)}
        )
    return data.decode("utf-8-sig").replace("\r\n", "\n")


def mapped_section_names(body: str) -> tuple[str, ...]:
    """The section names the front page's map lists, in order.

    The map is the ``## Sections`` heading with one list entry per section, the name in
    backticks and then when to read it: ``- `sources`: read before you cite anything``.
    """
    heading = _MAP_HEADING.search(body)
    if heading is None:
        return ()
    rest = body[heading.end() :]
    end = _NEXT_HEADING.search(rest)
    return tuple(_MAP_ENTRY.findall(rest[: end.start()] if end else rest))
