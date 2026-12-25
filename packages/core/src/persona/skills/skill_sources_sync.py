"""Skill-sources fetch + aggregation (Spec S2, C1) — OFFLINE-ONLY.

The one structural difference from N2's single-upstream sync (S2-D-1): the build-new
step **fans out across the enabled per-source adapters** (Anthropic=``vetted`` ⊕
OpenClaw=``community``; arbitrary GitHub=``third_party`` joins in D1), each assigning its
tier. The reconcile + loader are reused unchanged.

This module is the network seam (git clone lives here, like N1's ``mirror_sync``); the
aggregation (:func:`build_curated_source_specs`) is pure so it is unit-tested with injected
local checkouts, and :func:`clone_at_ref` is the offline clone the worker uses. Never reached
from the request path.
"""

from __future__ import annotations

import shutil
import subprocess  # noqa: S404 — git clone of operator/curated repos; offline path
from dataclasses import dataclass
from typing import TYPE_CHECKING

from persona.child_env import git_env
from persona.logging import get_logger
from persona.skills.skill_mirror import load_skill_mirror
from persona.skills.skill_mirror_reconcile import SkillMirrorSyncResult, reconcile_skill_mirror
from persona.skills.sources.anthropic import ingest_anthropic_skills
from persona.skills.sources.github import ingest_github_skills
from persona.skills.sources.normalize import normalize_skill_into_mirror
from persona.skills.sources.openclaw import ingest_openclaw_skills

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from pathlib import Path

    from persona.schema.skills import SkillSpec

__all__ = [
    "GithubSourceCheckout",
    "SourceCheckout",
    "build_curated_source_specs",
    "clone_at_ref",
    "materialize_skill_mirror",
    "sync_skill_mirror",
]

_log = get_logger("skills.skill_sources_sync")


@dataclass(frozen=True)
class SourceCheckout:
    """A fetched source checkout + its resolved coordinate (for provenance/verification).

    Attributes:
        root: The checkout root on disk (a temp dir during a sync).
        repo_url: The origin URL the checkout was fetched from (``git remote get-url
            origin``) — verified for ``vetted`` (S2-D-4).
        commit: The commit the checkout is at (``git rev-parse HEAD``) — verified for
            ``vetted`` against the pinned constant (S2-D-4/D-5).
    """

    root: Path
    repo_url: str
    commit: str


@dataclass(frozen=True)
class GithubSourceCheckout:
    """A fetched arbitrary-GitHub repo checkout + its owner/repo coordinate (D1, R9-040).

    Pairs a :class:`SourceCheckout` (the generic fetched-checkout shape Anthropic/OpenClaw
    also use) with the ``owner``/``repo`` :func:`~persona.skills.sources.github.
    ingest_github_skills` needs for provenance (``source = "github:<owner>/<repo>"``) — unlike
    Anthropic/OpenClaw (one fixed curated URL each), arbitrary GitHub is N operator-configured
    repos (:data:`~persona.skills.sources.github.GithubRepoSpec`), so each checkout must carry
    its own coordinate alongside the fetch result.

    Attributes:
        owner: The repo owner (user or org).
        repo: The repo name.
        checkout: The fetched checkout (root/repo_url/commit).
    """

    owner: str
    repo: str
    checkout: SourceCheckout


def build_curated_source_specs(
    *,
    anthropic: SourceCheckout | None,
    openclaw: SourceCheckout | None,
    github: Sequence[GithubSourceCheckout] = (),
) -> list[SkillSpec]:
    """Aggregate the enabled curated + BYO source adapters into one ``SkillSpec`` list.

    Each source contributes its skills at its assigned tier; a ``None``/empty source
    contributes nothing. The Anthropic ingest verifies the pinned canonical coordinate before
    stamping ``vetted`` (S2-D-4) and raises on mismatch (fail-closed) — that propagates here, so
    a vetted-source authenticity failure aborts the build before any write. Each ``github``
    entry ingests via the existing hardened D1 adapter (:func:`~persona.skills.sources.github.
    ingest_github_skills` — the symlink-escape/resource-bound/ephemeral-clone walk, S2-D-8a),
    landing at ``third_party`` (S2-D-3), consent-gated downstream by S3 automatically.
    """
    out: list[SkillSpec] = []
    if anthropic is not None:
        out.extend(
            ingest_anthropic_skills(
                anthropic.root,
                fetched_repo_url=anthropic.repo_url,
                fetched_commit=anthropic.commit,
            )
        )
    if openclaw is not None:
        out.extend(
            ingest_openclaw_skills(
                openclaw.root,
                source_uri=openclaw.repo_url,
                source_ref=openclaw.commit,
            )
        )
    for gh in github:
        out.extend(
            ingest_github_skills(
                gh.checkout.root,
                owner=gh.owner,
                repo=gh.repo,
                commit=gh.checkout.commit,
            )
        )
    return out


def materialize_skill_mirror(
    specs: Sequence[SkillSpec], mirror_root: Path, *, previous: Collection[str]
) -> None:
    """Materialize the normalized skill trees into the mirror dir + clean removed ones (D2).

    For each spec, :func:`~persona.skills.sources.normalize.normalize_skill_into_mirror`
    writes ``mirror_root/<name>`` with ``SKILL.md`` + ``supplements/*.md`` (executables dropped,
    S2-D-6/D-7), so the runtime's ``collect_skill_supplements`` covers them unchanged. Skill
    directories no longer in ``specs`` are removed — a removed skill's tree degrades gracefully
    (it does not linger as a stale, orphaned dir).

    ``previous`` names the skills of the last snapshot. Only their folders are removed: anything
    else beside the snapshot is somebody else's data. A skill named like a folder that holds no
    ``SKILL.md`` stops the sync before anything is written.

    The source directory for each spec is ``spec.path`` (the fetched checkout dir, still intact
    during the sync — before the snapshot rebases the path to the mirror).

    Raises:
        ValueError: a skill's name belongs to a folder the mirror did not make.
    """
    keep = {spec.name for spec in specs}
    for name in sorted(keep):
        taken = mirror_root / name
        if taken.is_dir() and any(taken.iterdir()) and not _is_skill_folder(taken):
            msg = f"the skill mirror folder already holds {name!r}, which is not a skill"
            raise ValueError(msg)
    for spec in specs:
        normalize_skill_into_mirror(spec.path, mirror_root / spec.name)
    if mirror_root.is_dir():
        for child in mirror_root.iterdir():
            if child.name in previous and child.name not in keep and _is_skill_folder(child):
                shutil.rmtree(child, ignore_errors=True)


def _is_skill_folder(path: Path) -> bool:
    return (path / "SKILL.md").is_file()


def sync_skill_mirror(
    *,
    mirror_path: Path,
    anthropic: SourceCheckout | None,
    openclaw: SourceCheckout | None,
    github: Sequence[GithubSourceCheckout] = (),
) -> SkillMirrorSyncResult:
    """Build the aggregated specs, materialize their trees, and reconcile the snapshot.

    The build runs first (and raises on a vetted-authenticity / parse failure BEFORE any
    write), so a failure leaves the last-good mirror intact (D-N1-4). Materialization writes the
    normalized skill trees (D2) while the fetched checkout is still intact, then the reconcile
    writes the snapshot atomically. ``github`` (R9-040) fans in the operator-configured BYO
    repos alongside the curated sources — additive composition, same as Anthropic/OpenClaw.
    """
    new_specs = build_curated_source_specs(anthropic=anthropic, openclaw=openclaw, github=github)
    previous = {spec.name for spec in load_skill_mirror(mirror_path)}
    materialize_skill_mirror(new_specs, mirror_path.parent, previous=previous)
    return reconcile_skill_mirror(new_specs, mirror_path=mirror_path)


def clone_at_ref(repo_url: str, ref: str | None, dest: Path) -> SourceCheckout:
    """Shallow-clone ``repo_url`` (at ``ref`` when given) into ``dest`` (OFFLINE-ONLY).

    Resolves the checkout's actual origin URL + HEAD commit into a :class:`SourceCheckout`
    so the adapter can verify the coordinate (S2-D-4). Reuses N1's fixed-argv, no-shell git
    invocation shape. ``ref`` pins the fetch to an immutable commit (S2-D-5) when supplied.

    R9-041: a runtime image missing ``git`` previously failed here with a bare
    ``FileNotFoundError`` from ``subprocess`` — accurate but opaque. One honest
    WARNING names the real cause before the (unchanged) attempt, so whoever reads
    the eventual sync failure sees why, instead of decoding a raw ``[Errno 2]``.

    Raises:
        subprocess.CalledProcessError: the clone or rev-parse failed.
    """
    if shutil.which("git") is None:
        _log.warning(
            "git not on PATH — skill source sync cannot clone; keeping the last-good skill mirror"
        )
    # R9-258: one scrubbed env for every git call, never the api's DSNs, keys or tokens.
    env = git_env()
    subprocess.run(  # noqa: S603 — fixed argv, no shell; repo is a constant/operator arg
        ["git", "clone", "--depth", "1", repo_url, str(dest)],  # noqa: S607 — git on PATH by design
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    if ref is not None:
        subprocess.run(  # noqa: S603
            ["git", "-C", str(dest), "fetch", "--depth", "1", "origin", ref],  # noqa: S607
            check=True,
            capture_output=True,
            text=True,
            env=env,
        )
        subprocess.run(  # noqa: S603
            ["git", "-C", str(dest), "checkout", ref],  # noqa: S607
            check=True,
            capture_output=True,
            text=True,
            env=env,
        )
    commit = subprocess.run(  # noqa: S603
        ["git", "-C", str(dest), "rev-parse", "HEAD"],  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
        env=env,
    ).stdout.strip()
    return SourceCheckout(root=dest, repo_url=repo_url, commit=commit)
