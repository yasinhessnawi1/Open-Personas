# shellcheck shell=bash
# Open Persona: where Docker keeps its images, how much room is left there, and the safe
# prune (R9-379). Sourced by deploy.sh, deploy_voice.sh and diskcheck.sh, never run.
#
# Docker on the kit's hosts uses the containerd image store: image layers live under
# containerd's root (/srv/containerd on Oracle, see lib/containerd_root.sh), not under
# Docker's data-root. A check of the data-root alone measures the wrong place as soon as the
# two are on different filesystems, so every check here asks where the images really are.
#
# The safe prune removes only what nothing needs: the kit's own images that are neither
# :current nor :previous (nor OP_IMAGE_TAG) nor used by any container, and the build cache.
# It never forces a removal, never touches a third-party image (postgres, caddy, haproxy:
# pulled, so tagged under their own names and never labelled with this compose project),
# nor one of the other kit (the core's open-persona/api, the voice host's open-persona/voice
# and open-persona/livekit), never a volume, and never fails its caller: a prune that fails
# only warns.

# The repositories this compose project builds (docker-compose.yml), space separated, and
# the project's name, which compose writes into every image it builds as the label
# com.docker.compose.project. Only these images are ever removed. The core's; the voice
# host's deploy_voice.sh sets its own after sourcing this file (R9-382).
DISK_KIT_REPOSITORIES="open-persona/api"
DISK_KIT_PROJECT="open-persona"

_disk_say() { echo "$(basename "$0" .sh): $*" >&2; }

# containerd_configured_root
# Prints the top-level `root` of containerd's config (OP_CONTAINERD_CONFIG, default
# /etc/containerd/config.toml): a top-level key, so only lines before the first table count.
# containerd's own default, /var/lib/containerd, when the config sets none or is unreadable.
containerd_configured_root() {
  local config="${OP_CONTAINERD_CONFIG:-/etc/containerd/config.toml}" root=""
  if [ -r "${config}" ]; then
    root="$(sed '1s/^\xEF\xBB\xBF//' "${config}" | awk '
      /^[[:space:]]*\[/ { exit }
      /^[[:space:]]*"?root"?[[:space:]]*=/ {
        sub(/^[^=]*=[[:space:]]*/, "")
        sub(/[[:space:]]*#.*$/, "")
        gsub(/^"|"$/, "")
        print
        exit
      }
    ' | sed "s/^'\(.*\)'\$/\1/")"
  fi
  echo "${root:-/var/lib/containerd}"
}

# image_store_root
# Prints the directory that holds Docker's image layers: containerd's root when Docker uses
# the containerd snapshotter (`docker info` reports driver-type io.containerd.snapshotter.v1),
# else Docker's data root. When `docker info` fails it prints Docker's default data root and
# returns 1: a guess, which a caller that must not measure the wrong place refuses.
image_store_root() {
  local driver root
  if ! driver="$(docker info --format '{{json .DriverStatus}}' 2>/dev/null)"; then
    echo /var/lib/docker
    return 1
  fi
  if grep -q 'io\.containerd\.snapshotter' <<< "${driver}"; then
    containerd_configured_root
    return 0
  fi
  root="$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || true)"
  echo "${root:-/var/lib/docker}"
}

# free_gb <path>
# Prints the whole GB free on the filesystem that holds <path> (its nearest existing parent
# when <path> does not exist yet), rounded down: df -BG rounds up, so 14.5 GB would read 15.
# Prints nothing, and still returns 0, when df fails or prints no number: the caller must
# check.
free_gb() {
  local path="$1" bytes
  while [ ! -e "${path}" ] && [ "${path}" != / ] && [ -n "${path}" ]; do
    path="$(dirname "${path}")"
  done
  bytes="$(df --output=avail -B1 "${path:-/}" 2>/dev/null | tail -n 1 | tr -dc '0-9')" || bytes=""
  [ -n "${bytes}" ] || return 0
  echo "$(( 10#${bytes} / 1073741824 ))"
}

# require_build_space
# Stops the calling deploy (its `die`) unless OP_DEPLOY_MIN_FREE_GB (default 15) GB are free
# for a build. On 2026-12-19 a build filled /srv, which holds the images AND the Postgres
# volume: the image export failed ('failed to extract layer') and Postgres, unable to write
# its lock file, restarted in a loop. Measured where the images really are
# (image_store_root: containerd's root under the containerd image store, not Docker's
# data-root) AND on OP_DATA_DIR, the data's disk; the smaller counts, so a wrong guess at the
# image root can never let the data's disk fill. When Docker cannot say where its images are,
# there is no build. Short of room, the safe prune runs once and the space is measured again:
# a disk that only holds old images and build cache needs no human. The prune keeps :current,
# :previous (which the caller tagged from the running container) and every image a container
# uses, so a refused deploy still serves and still rolls back.
require_build_space() {
  local need="${OP_DEPLOY_MIN_FREE_GB:-15}" store free="" where="" tried=""
  case "${need}" in
    [0-9] | [0-9][0-9] | [0-9][0-9][0-9] | [0-9][0-9][0-9][0-9]) ;;
    *) die "OP_DEPLOY_MIN_FREE_GB must be a whole number of GB (1 to 4 digits), not '${need}'" ;;
  esac
  store="$(image_store_root)" \
    || die "\`docker info\` failed, so where Docker keeps its images is unknown; nothing was built"
  _disk_measure_free
  if [ "${free}" -lt "${need}" ]; then
    _disk_say "only ${free} GB free on ${where}, need ${need} GB to build: removing old images and the build cache once"
    prune_old_images
    prune_build_cache
    tried=" after one try at removing old images and the build cache (see the lines above)"
    _disk_measure_free
  fi
  if [ "${free}" -lt "${need}" ]; then
    die "only ${free} GB free on ${where}, need ${need} GB (OP_DEPLOY_MIN_FREE_GB)" \
      "to build${tried}. See what holds the space with \`docker system df\`" \
      "and \`sudo du -xsh ${where%/*}/*\`, drop the build cache with \`docker builder prune -a -f\`," \
      "then deploy again (RUNBOOK.md, 'Disk')." \
      "Nothing was built or restarted: the running containers still serve."
  fi
  _disk_say "${free} GB free on ${where} (images under ${store}; need ${need} GB)"
}

# _disk_measure_free: sets require_build_space's free (GB) and where (the path with the
# least free space), from its store.
_disk_measure_free() {
  local path gb
  free=""; where=""
  for path in "${store}" "${OP_DATA_DIR}"; do
    gb="$(free_gb "${path}")"
    [ -n "${gb}" ] || die "could not measure the free space on ${path} (df); nothing was built"
    if [ -z "${free}" ] || [ "${gb}" -lt "${free}" ]; then
      free="${gb}"; where="${path}"
    fi
  done
}

# prune_old_images
# Removes the kit's images nothing needs. Kept, whatever else holds:
#   * every image a container uses, running or stopped (the serving api, a stopped one that
#     a rollback restarts, postgres, caddy);
#   * :current, :previous and :${OP_IMAGE_TAG} of the kit's repositories (the next start and
#     the rollback);
#   * every image with a tag outside DISK_KIT_REPOSITORIES (third-party, the other kit's,
#     whoever pulled or built it);
#   * an untagged image not built by this compose project (label com.docker.compose.project
#     exactly DISK_KIT_PROJECT: open-persona-voice is not open-persona).
# Removed: other tags of the kit's repositories, and untagged images this project built
# (each deploy's build leaves the image :current pointed at before untagged: 28 of them on
# 2026-12-19).
# Without -f, Docker itself refuses an image a container uses. When the containers cannot be
# listed, nothing is removed. Always returns 0.
prune_old_images() {
  local cids in_use line id ref_line ref repo tag keep other ours label failed=0 removed=0
  local -a refs
  if ! cids="$(docker ps -aq 2>/dev/null)"; then
    _disk_say "WARNING: could not remove old images: the containers cannot be listed"
    return 0
  fi
  in_use=""
  if [ -n "${cids}" ]; then
    # shellcheck disable=SC2086 # one id per word
    if ! in_use="$(docker inspect --format '{{.Image}}' ${cids} 2>/dev/null)"; then
      _disk_say "WARNING: could not remove old images: the images in use cannot be read"
      return 0
    fi
  fi
  # One line per image: "<id> <ref> <ref> ...", every ref "<repository>:<tag>".
  # --all: without it Docker 29 leaves the untagged builds out of the list, so none of them was
  # ever removed and they filled the disk (R9-509).
  while IFS= read -r line; do
    [ -n "${line}" ] || continue
    read -r id ref_line <<< "${line}"
    keep=0; other=0; ours=0; refs=()
    if grep -qxF -- "${id}" <<< "${in_use}"; then
      continue
    fi
    for ref in ${ref_line}; do
      repo="${ref%:*}"; tag="${ref##*:}"
      [ "${repo}" = "<none>" ] && continue
      case " ${DISK_KIT_REPOSITORIES} " in
        *" ${repo} "*) ours=1 ;;
        *) other=1; continue ;;
      esac
      case "${tag}" in
        current | previous | "${OP_IMAGE_TAG:-current}") keep=1 ;;
        "<none>") ;;
        *) refs+=("${ref}") ;;
      esac
    done
    [ "${keep}" = 0 ] && [ "${other}" = 0 ] || continue
    if [ "${#refs[@]}" = 0 ]; then
      # Untagged: ours by a digest-only ref of a kit repository, or by the project label.
      if [ "${ours}" = 0 ]; then
        label="$(docker image inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "${id}" 2>/dev/null || true)"
        [ "${label}" = "${DISK_KIT_PROJECT}" ] || continue
      fi
      refs=("${id}")
    fi
    for ref in "${refs[@]}"; do
      if docker image rm "${ref}" >/dev/null 2>&1; then
        removed=$((removed + 1))
      else
        failed=$((failed + 1))
      fi
    done
  done < <(docker image ls --all --no-trunc --format '{{.ID}} {{.Repository}}:{{.Tag}}' 2>/dev/null \
    | awk '{ refs[$1] = refs[$1] " " $2 } END { for (i in refs) print i refs[i] }')
  [ "${removed}" = 0 ] || _disk_say "removed ${removed} old image reference(s)"
  [ "${failed}" = 0 ] || _disk_say "WARNING: could not remove ${failed} old image reference(s) (docker image ls)"
  return 0
}

# prune_build_cache
# Drops ALL unused build cache (-a). Without -a, `docker builder prune` drops only the cache
# Docker counts as dangling, and with the containerd image store a cache record whose layers
# an image still uses is not dangling: as long as the old images stayed, so did their cache
# (R9-379). The next build starts cold; the deploy builds on the host off-hours anyway.
# Always returns 0.
prune_build_cache() {
  docker builder prune -a -f >/dev/null 2>&1 || _disk_say "WARNING: could not prune the build cache"
  return 0
}
