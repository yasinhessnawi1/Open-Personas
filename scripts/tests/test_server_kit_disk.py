"""R9-379: a deploy checks free disk before it builds and removes old images after the swap.

On 2026-12-19 the core host's one data disk (/srv) filled during an image export: 28 old
untagged api images (39 GB) and 52 GB of build cache had piled up, the build failed with
'failed to extract layer' and Postgres could not write its lock file. Pinned here, by
running bin/deploy.sh and bin/diskcheck.sh against a fake ``docker``, ``df`` and friends on
PATH (the real kit is copied to tmp_path, its preflight replaced by a stub):

* the guard refuses a build below the free-space threshold (default 15 GB,
  OP_DEPLOY_MIN_FREE_GB) and passes above it, measured where the images really live: the
  containerd root when the containerd snapshotter is in use, else Docker's data root;
* below the threshold it prunes once (the safe prune) and checks again before refusing;
* old images and the build cache go only after the swap succeeded; a deploy that fails
  keeps everything it needs to keep serving and to roll back;
* :current, :previous and every image a container uses are kept, third-party images too;
* a prune that fails warns and never fails the deploy;
* the daily disk check watches the containerd root as well.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
KIT = ROOT / "deploy" / "server"

# Every call is logged, one line each, to $STUB_DIR/calls. Its answers come from files in
# $STUB_DIR, so a test sets up a host by writing files:
#   driver        `docker info` DriverStatus (json); empty: the classic store
#   docker_root   `docker info` DockerRootDir
#   images        one image per line: "<id> <repo>:<tag> <compose project label or ->"
#                 (an untagged image is "<id> <none>:<none> <label>")
#   containers    one container per line: "<id> <image id>"
#   avail         GB free that `df --output=avail` reports
#   avail_after   GB free once `docker builder prune` ran (the prune freed space)
#   pcent         percent used that `df --output=pcent` reports
#   build_fails, curl_fails, rm_fails, prune_fails   make that step fail
_STUB = r"""#!/usr/bin/env bash
name="$(basename "$0")"
printf '%s %s\n' "${name}" "$*" >> "${STUB_DIR}/calls"
f() { cat "${STUB_DIR}/$1" 2>/dev/null; }
case "${name}" in
  df)
    path="${*: -1}"
    printf '%s\n' "${path}" >> "${STUB_DIR}/df_paths"
    case "$*" in
      *avail*) echo Avail; echo "$(f avail)G" ;;
      *pcent*) echo Use%; echo "$(f pcent)%" ;;
    esac
    exit 0 ;;
  curl) [ -e "${STUB_DIR}/curl_fails" ] && exit 7; exit 0 ;;
  git) echo abc1234; exit 0 ;;
  sudo|sleep) exit 0 ;;
esac
# docker
case "$1" in
  compose)
    for a in "$@"; do
      case "${a}" in
        build) [ -e "${STUB_DIR}/build_fails" ] && exit 1; exit 0 ;;
        ps) echo cid-api; exit 0 ;;
        exec)
          case "$*" in
            *pg_tables*) echo 7 ;;
            *rolsuper*) echo false ;;
            *pg_dump*) echo dump ;;
          esac
          exit 0 ;;
        up|run) exit 0 ;;
      esac
    done
    exit 0 ;;
  info)
    case "$*" in
      *DriverStatus*) f driver ;;
      *DockerRootDir*) f docker_root ;;
    esac
    exit 0 ;;
  ps) f containers | awk '{print $1}'; exit 0 ;;
  inspect)
    shift
    while [ "$#" -gt 0 ]; do
      case "$1" in
        --format|-f) shift ;;
        cid-api) f containers | awk '$1 == "cid-api" {print $2}' ;;
        *) f containers | awk -v c="$1" '$1 == c {print $2}' ;;
      esac
      shift
    done
    exit 0 ;;
  image)
    case "$2" in
      tag) exit 0 ;;
      ls) f images | awk '{split($2, r, ":"); print $1, r[1] ":" r[2]}'; exit 0 ;;
      inspect)
        f images | awk -v i="${*: -1}" '$1 == i {print ($3 == "-" ? "" : $3); exit}'
        exit 0 ;;
      rm) [ -e "${STUB_DIR}/rm_fails" ] && exit 1; exit 0 ;;
    esac
    exit 0 ;;
  builder)
    [ -e "${STUB_DIR}/prune_fails" ] && exit 1
    [ -e "${STUB_DIR}/avail_after" ] && cp "${STUB_DIR}/avail_after" "${STUB_DIR}/avail"
    exit 0 ;;
esac
exit 0
"""

_PREFLIGHT_STUB = "#!/usr/bin/env bash\nexit 0\n"

# The host of the incident: the api runs :current (A), :previous is B, the migrate run's
# container still holds C, D is one of the 28 old untagged api builds, E an old api tag.
# Postgres and Caddy are third-party and tagged; H is an untagged image nobody here built.
IMAGES = """\
sha256:aaa open-persona/api:current open-persona
sha256:bbb open-persona/api:previous open-persona
sha256:ccc <none>:<none> open-persona
sha256:ddd <none>:<none> open-persona
sha256:eee open-persona/api:r9-100 open-persona
sha256:fff pgvector/pgvector:pg16 -
sha256:ggg caddy:2.10.2 -
sha256:hhh <none>:<none> -
"""
CONTAINERS = """\
cid-api sha256:aaa
cid-pg sha256:fff
cid-old sha256:ccc
"""


def _bash() -> str:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash unavailable")
    return bash


def _host(tmp_path: Path, *, avail: int = 40, containerd: bool = True) -> dict[str, Path]:
    """A fake host under tmp_path: the kit, the stubs and a containerd config."""
    kit = tmp_path / "kit"
    shutil.copytree(KIT, kit)
    (kit / "bin" / "preflight.sh").write_text(_PREFLIGHT_STUB, encoding="utf-8")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "stub").write_text(_STUB, encoding="utf-8")
    (stubs / "stub").chmod(0o755)
    for tool in ("docker", "df", "curl", "git", "sudo", "sleep"):
        (stubs / tool).symlink_to(stubs / "stub")
    state = tmp_path / "state"
    state.mkdir()
    containerd_root = tmp_path / "srv" / "containerd"
    docker_root = tmp_path / "srv" / "docker"
    containerd_root.mkdir(parents=True)
    docker_root.mkdir(parents=True)
    config = tmp_path / "containerd-config.toml"
    config.write_text(f'root = "{containerd_root}"\nversion = 2\n\n[plugins]\n', encoding="utf-8")
    driver = (
        '[["driver-type","io.containerd.snapshotter.v1"]]'
        if containerd
        else '[["Backing Filesystem","extfs"]]'
    )
    (state / "driver").write_text(driver + "\n", encoding="utf-8")
    (state / "docker_root").write_text(f"{docker_root}\n", encoding="utf-8")
    (state / "images").write_text(IMAGES, encoding="utf-8")
    (state / "containers").write_text(CONTAINERS, encoding="utf-8")
    (state / "avail").write_text(f"{avail}\n", encoding="utf-8")
    (state / "pcent").write_text("50\n", encoding="utf-8")
    env_dir = tmp_path / "env"
    env_dir.mkdir()
    (env_dir / "caddy.env").write_text("ACME=production\n", encoding="utf-8")
    return {
        "kit": kit,
        "stubs": stubs,
        "state": state,
        "config": config,
        "containerd_root": containerd_root,
        "docker_root": docker_root,
        "env_dir": env_dir,
        "data_dir": tmp_path / "data",
    }


def _env(host: dict[str, Path], **extra: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("OP_")}
    env.update(
        {
            "PATH": f"{host['stubs']}:{os.environ['PATH']}",
            "STUB_DIR": str(host["state"]),
            "OP_HOST_PROFILE": "oracle",
            "OP_DATA_MOUNT": "",
            "OP_VOICELINK": "0",
            "OP_ENV_DIR": str(host["env_dir"]),
            "OP_DATA_DIR": str(host["data_dir"]),
            "OP_CONTAINERD_CONFIG": str(host["config"]),
        }
    )
    env.update(extra)
    return env


def _deploy(
    host: dict[str, Path], *args: str, **extra: str
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    result = subprocess.run(
        [_bash(), str(host["kit"] / "bin" / "deploy.sh"), *args],
        capture_output=True,
        text=True,
        check=False,
        env=_env(host, **extra),
        timeout=120,
    )
    calls_file = host["state"] / "calls"
    calls = calls_file.read_text(encoding="utf-8").splitlines() if calls_file.exists() else []
    return result, calls


def _first(calls: list[str], needle: str) -> int:
    return next((i for i, c in enumerate(calls) if needle in c), -1)


def _builds(calls: list[str]) -> list[int]:
    """Where `compose build` ran (not `docker builder prune`)."""
    return [
        i
        for i, c in enumerate(calls)
        if c.startswith("docker compose") and c.split()[-1] == "build"
    ]


def _removed(calls: list[str]) -> list[str]:
    return [c.split()[-1] for c in calls if c.startswith("docker image rm")]


def _df_paths(host: dict[str, Path]) -> list[str]:
    paths = host["state"] / "df_paths"
    return paths.read_text(encoding="utf-8").splitlines() if paths.exists() else []


# --- the guard before the build ---------------------------------------------------------


def test_the_guard_refuses_a_build_below_the_threshold(tmp_path: Path) -> None:
    host = _host(tmp_path, avail=9)
    result, calls = _deploy(host)
    assert result.returncode == 1, result.stderr
    assert _first(calls, "compose") >= 0, "the deploy got as far as the guard"
    assert _builds(calls) == [], "it never builds"
    message = result.stderr
    assert str(host["containerd_root"]) in message, "it names the path"
    assert "9 GB free" in message, "it names the free space"
    assert "15 GB" in message, "it names the threshold"
    assert "docker builder prune -a -f" in message, "it names a command that frees space"


def test_the_guard_passes_above_the_threshold(tmp_path: Path) -> None:
    host = _host(tmp_path, avail=40)
    result, calls = _deploy(host)
    assert result.returncode == 0, result.stderr
    assert _builds(calls), "it builds"
    assert str(host["containerd_root"]) in _df_paths(host), "the guard measured free space"
    assert _first(calls, "df ") < _builds(calls)[0], "measured before the build"


def test_the_threshold_is_set_by_an_environment_variable(tmp_path: Path) -> None:
    host = _host(tmp_path, avail=40)
    result, calls = _deploy(host, OP_DEPLOY_MIN_FREE_GB="50")
    assert result.returncode == 1
    assert "40 GB free" in result.stderr
    assert "50 GB" in result.stderr
    assert _builds(calls) == []


def test_the_guard_reads_the_containerd_root_when_images_live_there(tmp_path: Path) -> None:
    host = _host(tmp_path, avail=40, containerd=True)
    _deploy(host)
    paths = _df_paths(host)
    assert str(host["containerd_root"]) in paths
    assert str(host["docker_root"]) not in paths, "Docker's data root holds no image layers here"


def test_the_guard_reads_dockers_data_root_with_the_classic_store(tmp_path: Path) -> None:
    host = _host(tmp_path, avail=40, containerd=False)
    _deploy(host)
    paths = _df_paths(host)
    assert str(host["docker_root"]) in paths
    assert str(host["containerd_root"]) not in paths


def test_a_disk_full_of_old_images_is_pruned_and_checked_again_before_refusing(
    tmp_path: Path,
) -> None:
    host = _host(tmp_path, avail=6)
    (host["state"] / "avail_after").write_text("45\n", encoding="utf-8")
    result, calls = _deploy(host)
    assert result.returncode == 0, result.stderr
    build = _builds(calls)[0]
    before = calls[:build]
    assert any(c.startswith("docker builder prune") for c in before), "pruned before building"
    assert "sha256:ddd" in _removed(before), "old images went before the build"
    assert len([c for c in before if c.startswith("df ")]) >= 2, "checked again"


def test_a_prune_that_frees_too_little_still_refuses(tmp_path: Path) -> None:
    host = _host(tmp_path, avail=6)
    (host["state"] / "avail_after").write_text("8\n", encoding="utf-8")
    result, calls = _deploy(host)
    assert result.returncode == 1
    assert any(c.startswith("docker builder prune") for c in calls), "it tried once"
    assert "8 GB free" in result.stderr
    assert _builds(calls) == []


# --- the prune after the swap -----------------------------------------------------------


def test_old_images_and_the_build_cache_go_only_after_the_swap(tmp_path: Path) -> None:
    host = _host(tmp_path, avail=40)
    result, calls = _deploy(host)
    assert result.returncode == 0, result.stderr
    up = next(i for i, c in enumerate(calls) if "compose" in c and "up -d --remove-orphans" in c)
    healthz = _first(calls, "curl -fsS --max-time 4 http://127.0.0.1:8000/healthz")
    first_rm = _first(calls, "docker image rm")
    first_prune = _first(calls, "docker builder prune")
    assert first_rm > healthz > up, "images go once the new api is healthy"
    assert first_prune > healthz, "the build cache goes once the new api is healthy"
    assert "-a" in calls[first_prune].split(), "all unused cache, not only the dangling part"


@pytest.mark.parametrize("fails", ["build_fails", "curl_fails"], ids=["build", "health"])
def test_a_failed_deploy_removes_nothing(tmp_path: Path, fails: str) -> None:
    host = _host(tmp_path, avail=40)
    (host["state"] / fails).touch()
    result, calls = _deploy(host)
    assert result.returncode == 1
    assert _df_paths(host), "the guard ran and passed: the failure came later"
    assert _removed(calls) == [], "the rollback and the serving image stay"
    assert not [c for c in calls if c.startswith("docker builder prune")]


def test_current_previous_in_use_and_third_party_images_are_kept(tmp_path: Path) -> None:
    host = _host(tmp_path, avail=40)
    result, calls = _deploy(host)
    assert result.returncode == 0, result.stderr
    removed = _removed(calls)
    assert "sha256:ddd" in removed, "an old untagged api build goes"
    assert "open-persona/api:r9-100" in removed, "an old api tag goes"
    for kept in (
        "sha256:aaa",
        "open-persona/api:current",
        "sha256:bbb",
        "open-persona/api:previous",
        "sha256:ccc",
        "sha256:fff",
        "pgvector/pgvector:pg16",
        "sha256:ggg",
        "caddy:2.10.2",
        "sha256:hhh",
    ):
        assert kept not in removed, kept
    for call in calls:
        words = call.split()
        if words[0] != "docker" or words[1] == "compose":
            continue
        assert words[1] not in ("volume", "system", "rmi"), call
        assert "prune" not in words or words[1] == "builder", "only the build cache is pruned"
        if words[1] == "image":
            assert "-f" not in words, call
            assert "--force" not in words, call


def test_a_failing_prune_warns_and_never_fails_the_deploy(tmp_path: Path) -> None:
    host = _host(tmp_path, avail=40)
    (host["state"] / "rm_fails").touch()
    (host["state"] / "prune_fails").touch()
    result, calls = _deploy(host)
    assert result.returncode == 0, result.stderr
    assert _removed(calls), "it tried"
    assert "WARNING: could not remove" in result.stderr
    assert "WARNING: could not prune the build cache" in result.stderr
    assert "deployed abc1234" in result.stderr


def test_skip_build_never_runs_the_guard_and_still_prunes_after_the_swap(tmp_path: Path) -> None:
    """--skip-build builds nothing, so a full disk is no reason to refuse a restart; the
    restart is a swap all the same, so what is old goes after it."""
    host = _host(tmp_path, avail=1)
    result, calls = _deploy(host, "--skip-build")
    assert result.returncode == 0, result.stderr
    assert _builds(calls) == []
    assert "sha256:ddd" in _removed(calls)


# --- the daily disk check ---------------------------------------------------------------


def test_the_disk_check_watches_the_containerd_root(tmp_path: Path) -> None:
    host = _host(tmp_path)
    (host["state"] / "pcent").write_text("96\n", encoding="utf-8")
    result = subprocess.run(
        [_bash(), str(host["kit"] / "bin" / "diskcheck.sh")],
        capture_output=True,
        text=True,
        check=False,
        env=_env(host),
        timeout=60,
    )
    assert result.returncode == 1
    assert str(host["containerd_root"]) in _df_paths(host)
    assert f"{host['containerd_root']} is 96% full" in result.stderr
