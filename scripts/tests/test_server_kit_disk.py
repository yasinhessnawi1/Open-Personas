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

R9-382: the voice host's bin/deploy_voice.sh has the same guard and the same prune, for its
own images only (open-persona/voice, open-persona/livekit).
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
#   avail_bytes   bytes free instead (`-BG` rounds them up, as GNU df does; `-B1` is exact)
#   avail_data    GB free on OP_DATA_DIR, when it differs from the rest
#   avail_after   GB free once `docker builder prune` ran (the prune freed space)
#   pcent         percent used that `df --output=pcent` reports
#   build_fails, curl_fails, rm_fails, prune_fails, info_fails, ps_fails, df_fails
#                 make that step fail; df_empty: `df` succeeds and prints nothing
#   simulate      Docker keeps state: `image tag` moves the tag, `compose build` makes a new
#                 image and tags it :current, `compose up --remove-orphans` starts the api on
#                 :current; with breaks_on_up as well, that new api never answers (curl fails)
_STUB = r"""#!/usr/bin/env bash
name="$(basename "$0")"
printf '%s %s\n' "${name}" "$*" >> "${STUB_DIR}/calls"
f() { cat "${STUB_DIR}/$1" 2>/dev/null; }
case "${name}" in
  df)
    path="${*: -1}"
    printf '%s\n' "${path}" >> "${STUB_DIR}/df_paths"
    case "$*" in
      *avail*)
        [ -e "${STUB_DIR}/df_fails" ] && exit 1
        [ -e "${STUB_DIR}/df_empty" ] && exit 0
        bytes="$(f avail_bytes)"
        [ -n "${bytes}" ] || bytes=$(( $(f avail) * 1073741824 ))
        if [ "${path}" = "${OP_DATA_DIR:-}" ] && [ -e "${STUB_DIR}/avail_data" ]; then
          bytes=$(( $(f avail_data) * 1073741824 ))
        fi
        echo Avail
        case "$*" in
          *-B1*) echo "${bytes}" ;;
          *) echo "$(( (bytes + 1073741823) / 1073741824 ))G" ;;
        esac ;;
      *pcent*) echo Use%; echo "$(f pcent)%" ;;
    esac
    exit 0 ;;
  curl)
    [ -e "${STUB_DIR}/curl_fails" ] && exit 7
    # The voice host: voice answers 401, livekit 200; voice_fails, livekit_fails: no answer.
    case "$*" in
      *127.0.0.1:8001*) [ -e "${STUB_DIR}/voice_fails" ] && { printf 000; exit 7; }; printf 401 ;;
      *127.0.0.1:7880*) [ -e "${STUB_DIR}/livekit_fails" ] && exit 7 ;;
      *http_code*/v1/voices*) printf 401 ;;
      *http_code*) printf 200 ;;
    esac
    exit 0 ;;
  ip) echo "9: opvoice inet 10.213.0.2/24 scope global opvoice"; exit 0 ;;
  timeout) exit 0 ;;
  git) echo abc1234; exit 0 ;;
  sudo|sleep) exit 0 ;;
esac
# docker
sim() { [ -e "${STUB_DIR}/simulate" ]; }
retag() {  # retag <image id> <repo:tag>: the tag leaves whatever image had it
  awk -v s="$1" -v d="$2" '
    $2 == d { $2 = "<none>:<none>" }
    $1 == s && lab == "" { lab = $3 }
    { print }
    END { print s, d, (lab == "" ? "open-persona" : lab) }
  ' "${STUB_DIR}/images" > "${STUB_DIR}/images.new"
  mv "${STUB_DIR}/images.new" "${STUB_DIR}/images"
}
case "$1" in
  compose)
    if sim && [ "${*: -1}" = --remove-orphans ]; then
      cur="$(awk '$2 == "open-persona/api:current" {print $1}' "${STUB_DIR}/images")"
      awk -v i="${cur}" '$1 == "cid-api" { $2 = i } { print }' "${STUB_DIR}/containers" \
        > "${STUB_DIR}/containers.new"
      mv "${STUB_DIR}/containers.new" "${STUB_DIR}/containers"
      [ -e "${STUB_DIR}/breaks_on_up" ] && touch "${STUB_DIR}/curl_fails"
      exit 0
    fi
    for a in "$@"; do
      case "${a}" in
        build)
          [ -e "${STUB_DIR}/build_fails" ] && exit 1
          if sim; then
            n=$(( $(f builds || echo 0) + 1 )); echo "${n}" > "${STUB_DIR}/builds"
            retag "sha256:build${n}" open-persona/api:current
          fi
          exit 0 ;;
        ps)
          case "$*" in
            *" -q voice") echo cid-voice ;;
            *" -q livekit") echo cid-livekit ;;
            *) echo cid-api ;;
          esac
          exit 0 ;;
        exec)
          case "$*" in
            *pg_tables*) echo 7 ;;
            *rolsuper*) echo false ;;
            *pg_dump*) echo dump ;;
          esac
          exit 0 ;;
        run) case "$*" in *alembic_version*) echo 099_head ;; esac; exit 0 ;;
        up) exit 0 ;;
      esac
    done
    exit 0 ;;
  info)
    [ -e "${STUB_DIR}/info_fails" ] && exit 1
    case "$*" in
      *DriverStatus*) f driver ;;
      *DockerRootDir*) f docker_root ;;
    esac
    exit 0 ;;
  ps) [ -e "${STUB_DIR}/ps_fails" ] && exit 1; f containers | awk '{print $1}'; exit 0 ;;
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
      tag) sim && retag "$3" "$4"; exit 0 ;;
      # Docker 29 lists no untagged image unless it is asked for all of them.
      ls) all=0; case " $* " in *" --all "* | *" -a "*) all=1 ;; esac
        f images | awk -v all="${all}" '$2 != "<none>:<none>" || all == 1 {
          split($2, r, ":"); print $1, r[1] ":" r[2]}'; exit 0 ;;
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
# Postgres and Caddy are third-party: F and G tagged, I pulled by its digest, so without a tag.
# H is an untagged image nobody here built.
IMAGES = """\
sha256:aaa open-persona/api:current open-persona
sha256:bbb open-persona/api:previous open-persona
sha256:ccc <none>:<none> open-persona
sha256:ddd <none>:<none> open-persona
sha256:eee open-persona/api:r9-100 open-persona
sha256:fff pgvector/pgvector:pg16 -
sha256:ggg caddy:2.10.2 -
sha256:iii caddy:<none> -
sha256:hhh <none>:<none> -
"""
CONTAINERS = """\
cid-api sha256:aaa
cid-pg sha256:fff
cid-old sha256:ccc
"""

# The voice host: V and L serve, v04 is an old untagged build, v05 one a container still
# holds, and the core's image, an untagged core build and a third party's are not its own.
VOICE_IMAGES = """\
sha256:v00 open-persona/voice:current open-persona-voice
sha256:v01 open-persona/voice:previous open-persona-voice
sha256:l00 open-persona/livekit:current open-persona-voice
sha256:l01 open-persona/livekit:previous open-persona-voice
sha256:v03 open-persona/voice:r9-1 open-persona-voice
sha256:l03 open-persona/livekit:v1.9 open-persona-voice
sha256:v04 <none>:<none> open-persona-voice
sha256:v05 <none>:<none> open-persona-voice
sha256:a01 open-persona/api:r9-1 open-persona
sha256:a02 <none>:<none> open-persona
sha256:ggg caddy:2.10.2 -
sha256:hhh <none>:<none> -
"""
VOICE_CONTAINERS = """\
cid-voice sha256:v00
cid-livekit sha256:l00
cid-old sha256:v05
"""


def _bash() -> str:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash unavailable")
    return bash


def _host(tmp_path: Path, *, avail: int = 40, containerd: bool = True) -> dict[str, Path]:
    """A fake host under tmp_path: the kit, the stubs and a containerd config."""
    # Two levels down, as in the repo: deploy_voice.sh reads the migrations from there.
    kit = tmp_path / "deploy" / "server"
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
    (tmp_path / "data").mkdir()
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
    host: dict[str, Path], *args: str, script: str = "deploy.sh", **extra: str
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    result = subprocess.run(
        [_bash(), str(host["kit"] / "bin" / script), *args],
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


def test_free_space_exactly_at_the_threshold_builds(tmp_path: Path) -> None:
    host = _host(tmp_path, avail=15)
    result, calls = _deploy(host)
    assert result.returncode == 0, result.stderr
    assert _builds(calls), "15 GB free is enough for a 15 GB threshold"
    assert not [c for c in calls[: _builds(calls)[0]] if c.startswith("docker builder prune")]


def test_free_space_is_floored_not_rounded_up(tmp_path: Path) -> None:
    """GNU `df -BG` rounds up: 14.5 GB free would read as 15 and pass."""
    host = _host(tmp_path)
    (host["state"] / "avail_bytes").write_text(f"{int(14.5 * 2**30)}\n", encoding="utf-8")
    result, calls = _deploy(host)
    assert result.returncode == 1, result.stderr
    assert _builds(calls) == []
    assert "only 14 GB free" in result.stderr


@pytest.mark.parametrize("how", ["df_fails", "df_empty"], ids=["fails", "prints-nothing"])
def test_a_df_that_measures_nothing_stops_with_a_clear_message(tmp_path: Path, how: str) -> None:
    host = _host(tmp_path)
    (host["state"] / how).touch()
    result, calls = _deploy(host)
    assert result.returncode == 1
    assert _builds(calls) == []
    assert "FAILED: could not measure the free space on" in result.stderr


@pytest.mark.parametrize("value", ["99999", "99999999999999999999", "10G", "-1"])
def test_the_threshold_takes_one_to_four_digits_only(tmp_path: Path, value: str) -> None:
    host = _host(tmp_path, avail=1)
    result, calls = _deploy(host, OP_DEPLOY_MIN_FREE_GB=value)
    assert result.returncode == 1
    assert _builds(calls) == []
    assert "OP_DEPLOY_MIN_FREE_GB must be" in result.stderr


def test_the_threshold_of_four_digits_is_taken(tmp_path: Path) -> None:
    host = _host(tmp_path, avail=40)
    result, calls = _deploy(host, OP_DEPLOY_MIN_FREE_GB="9999")
    assert result.returncode == 1
    assert "need 9999 GB" in result.stderr
    assert _builds(calls) == []


def test_the_guard_stops_when_docker_info_fails(tmp_path: Path) -> None:
    """A wrong guess at where the images live could let the build fill the disk."""
    host = _host(tmp_path, avail=40)
    (host["state"] / "info_fails").touch()
    result, calls = _deploy(host)
    assert result.returncode == 1
    assert _builds(calls) == []
    assert "docker info" in result.stderr


def test_the_guard_also_measures_the_data_directory(tmp_path: Path) -> None:
    """The database lives under OP_DATA_DIR: the build must not fill that disk either."""
    host = _host(tmp_path, avail=40)
    (host["state"] / "avail_data").write_text("7\n", encoding="utf-8")
    result, calls = _deploy(host)
    assert result.returncode == 1
    assert _builds(calls) == []
    assert f"only 7 GB free on {host['data_dir']}" in result.stderr
    assert str(host["containerd_root"]) in _df_paths(host)


# --- the prune after the swap -----------------------------------------------------------


def test_old_images_and_the_build_cache_go_only_after_the_swap(tmp_path: Path) -> None:
    host = _host(tmp_path, avail=40)
    result, calls = _deploy(host)
    assert result.returncode == 0, result.stderr
    up = next(i for i, c in enumerate(calls) if "compose" in c and "up -d --remove-orphans" in c)
    healthz = next(
        i
        for i, c in enumerate(calls)
        if i > up and "curl -fsS --max-time 4 http://127.0.0.1:8000/healthz" in c
    )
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
        "sha256:iii",
        "caddy:<none>",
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


def _voice_host(tmp_path: Path, *, avail: int = 40) -> dict[str, Path]:
    """The fake host as the voice VM: its images, containers, preflight, link and schema."""
    host = _host(tmp_path, avail=avail)
    (host["kit"] / "bin" / "preflight_voice.sh").write_text(_PREFLIGHT_STUB, encoding="utf-8")
    for tool in ("ip", "timeout"):
        (host["stubs"] / tool).symlink_to(host["stubs"] / "stub")
    versions = tmp_path / "packages" / "api" / "alembic" / "versions"
    versions.mkdir(parents=True)
    (versions / "099_head.py").write_text(
        'revision = "099_head"\ndown_revision = "098"\n', encoding="utf-8"
    )
    (host["state"] / "images").write_text(VOICE_IMAGES, encoding="utf-8")
    (host["state"] / "containers").write_text(VOICE_CONTAINERS, encoding="utf-8")
    return host


def _deploy_voice(
    host: dict[str, Path], *args: str
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    return _deploy(host, *args, script="deploy_voice.sh", OP_HOST_PROFILE="azure")


def test_the_voice_deploy_refuses_a_build_below_the_threshold(tmp_path: Path) -> None:
    host = _voice_host(tmp_path, avail=6)
    (host["state"] / "avail_after").write_text("8\n", encoding="utf-8")
    result, calls = _deploy_voice(host)
    assert result.returncode == 1, result.stderr
    assert _builds(calls) == []
    assert "sha256:v04" in _removed(calls), "it tried the safe prune once"
    assert "deploy_voice: FAILED: only 8 GB free" in result.stderr
    assert "Nothing was built or restarted" in result.stderr


def test_a_good_voice_deploy_removes_only_its_own_old_images(tmp_path: Path) -> None:
    host = _voice_host(tmp_path)
    result, calls = _deploy_voice(host)
    assert result.returncode == 0, result.stderr
    build = _builds(calls)[0]
    assert _first(calls, "df ") < build, "measured before the build"
    up = _first(calls, "up -d --remove-orphans")
    livekit = max(i for i, c in enumerate(calls) if "http://127.0.0.1:7880/" in c)
    assert _first(calls, "docker image rm") > livekit > up > build, "after the new ones answer"
    assert _first(calls, "docker builder prune -a -f") > livekit
    assert sorted(_removed(calls)) == [
        "open-persona/livekit:v1.9",
        "open-persona/voice:r9-1",
        "sha256:v04",
    ], "not :current, :previous, one in use, the core's, or a third party's"


@pytest.mark.parametrize("fails", ["build_fails", "voice_fails", "livekit_fails"])
def test_a_failed_voice_deploy_removes_nothing(tmp_path: Path, fails: str) -> None:
    host = _voice_host(tmp_path)
    (host["state"] / fails).touch()
    result, calls = _deploy_voice(host)
    assert result.returncode == 1
    assert _removed(calls) == []
    assert not [c for c in calls if c.startswith("docker builder prune")]


@pytest.mark.parametrize(("broken", "works"), [("voice", "livekit"), ("livekit", "voice")])
def test_a_voice_service_that_does_not_answer_is_no_rollback(
    tmp_path: Path, broken: str, works: str
) -> None:
    """After a failed swap the running image is the broken build: tagging it :previous would
    untag the last good one, and the prune would then remove it."""
    host = _voice_host(tmp_path)
    (host["state"] / f"{broken}_fails").touch()
    result, calls = _deploy_voice(host)
    tagged = [c.split()[-1] for c in calls if c.startswith("docker image tag")]
    assert tagged == [f"open-persona/{works}:previous"]
    assert f"keeping the existing open-persona/{broken}:previous" in result.stderr


def test_a_voice_restart_without_a_build_needs_no_space(tmp_path: Path) -> None:
    host = _voice_host(tmp_path, avail=1)
    result, calls = _deploy_voice(host, "--skip-build")
    assert result.returncode == 0, result.stderr
    assert _builds(calls) == []
    assert "sha256:v04" in _removed(calls)


def _with_images(host: dict[str, Path], extra: str) -> None:
    images = host["state"] / "images"
    images.write_text(images.read_text(encoding="utf-8") + extra, encoding="utf-8")


def test_only_images_of_this_kit_are_removed(tmp_path: Path) -> None:
    """Tagged or not, the voice kit's images (open-persona/voice, open-persona/livekit,
    project open-persona-voice) and every look-alike repository are not this kit's."""
    host = _host(tmp_path, avail=40)
    _with_images(
        host,
        "sha256:v01 open-persona/voice:r9-1 open-persona-voice\n"
        "sha256:v02 open-persona/livekit:v1.9 open-persona-voice\n"
        "sha256:v03 open-persona/voice:current open-persona-voice\n"
        "sha256:v04 <none>:<none> open-persona-voice\n"
        "sha256:x01 ghcr.io/x/open-persona/api:x -\n"
        "sha256:x02 open-persona-tools/api:x -\n"
        "sha256:x03 <none>:<none> open-persona-tools\n"
        "sha256:x04 open-persona/api:old open-persona\n"
        "sha256:x04 redis:7 -\n",
    )
    result, calls = _deploy(host)
    assert result.returncode == 0, result.stderr
    removed = _removed(calls)
    assert "sha256:ddd" in removed
    assert "open-persona/api:r9-100" in removed
    for kept in (
        "open-persona/voice:r9-1",
        "sha256:v01",
        "open-persona/livekit:v1.9",
        "sha256:v02",
        "open-persona/voice:current",
        "sha256:v04",
        "ghcr.io/x/open-persona/api:x",
        "open-persona-tools/api:x",
        "sha256:x03",
        "open-persona/api:old",
        "sha256:x04",
        "redis:7",
    ):
        assert kept not in removed, kept


def test_the_image_tag_of_this_deploy_is_kept(tmp_path: Path) -> None:
    host = _host(tmp_path, avail=40)
    _with_images(host, "sha256:v09 open-persona/api:v9 open-persona\n")
    result, calls = _deploy(host, OP_IMAGE_TAG="v9")
    assert result.returncode == 0, result.stderr
    assert "open-persona/api:v9" not in _removed(calls)
    assert "sha256:v09" not in _removed(calls)


def test_nothing_is_removed_when_the_containers_cannot_be_listed(tmp_path: Path) -> None:
    host = _host(tmp_path, avail=40)
    (host["state"] / "ps_fails").touch()
    result, calls = _deploy(host)
    assert result.returncode == 0, result.stderr
    assert _removed(calls) == []
    assert "the containers cannot be listed" in result.stderr


def test_a_failed_swap_never_costs_the_last_good_image(tmp_path: Path) -> None:
    """Deploy N swaps in a build that never answers /healthz. The operator deploys again,
    short of space, without rolling back first: the image that last served (A, :previous
    since deploy N) must survive, and :previous must not move to the broken build."""
    host = _host(tmp_path, avail=40)
    (host["state"] / "simulate").touch()
    (host["state"] / "breaks_on_up").touch()
    result, calls = _deploy(host)
    assert result.returncode == 1, "the new api never answered"
    assert _removed(calls) == []
    images = (host["state"] / "images").read_text(encoding="utf-8")
    assert "sha256:aaa open-persona/api:previous" in images, "deploy N kept A as :previous"
    assert "sha256:build1 open-persona/api:current" in images
    assert "cid-api sha256:build1" in (host["state"] / "containers").read_text(encoding="utf-8")

    (host["state"] / "calls").unlink()
    (host["state"] / "avail").write_text("6\n", encoding="utf-8")
    (host["state"] / "avail_after").write_text("8\n", encoding="utf-8")
    result, calls = _deploy(host)
    assert result.returncode == 1
    removed = _removed(calls)
    assert "sha256:aaa" not in removed, "the last good image stays"
    assert "open-persona/api:previous" not in removed
    images = (host["state"] / "images").read_text(encoding="utf-8")
    assert "sha256:aaa open-persona/api:previous" in images, ":previous still names A"
    assert "keeping the existing open-persona/api:previous" in result.stderr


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


def test_the_disk_check_still_runs_when_docker_info_fails(tmp_path: Path) -> None:
    """The daily check must not stop at an unknown image root: the data tree is still watched."""
    host = _host(tmp_path)
    (host["state"] / "info_fails").touch()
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
    assert f"{host['data_dir']} is 96% full" in result.stderr
