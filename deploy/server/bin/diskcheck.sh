#!/usr/bin/env bash
# Open Persona: daily disk check (open-persona-diskcheck.timer). Exits 1 when any watched
# filesystem is fuller than OP_DISK_ALERT_PCT (default 85), which raises an alert through
# the unit's OnFailure=. Watched: /, Docker's data root, where the images really live
# (containerd's root under the containerd image store, R9-379), and the data and backup
# trees. On Oracle all but / are one filesystem (/srv); listing each keeps the check right
# on a host where they are not. A full filesystem's line is the alert's reason (R9-380).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/alert.sh
. "${SCRIPT_DIR}/lib/alert.sh"
trap 'check_exit diskcheck' EXIT
# shellcheck source=lib/disk.sh
. "${SCRIPT_DIR}/lib/disk.sh"

OP_DATA_DIR="${OP_DATA_DIR:-/srv/open-persona}"
LIMIT="${OP_DISK_ALERT_PCT:-85}"
docker_root="$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || echo /var/lib/docker)"
# A failing `docker info` leaves a guess here; the data tree below is watched all the same.
image_root="$(image_store_root)" || true

over=0
check_step="reading the disk usage"
for path in / "${docker_root}" "${image_root}" "${OP_DATA_DIR}" "${OP_DATA_DIR}/backups"; do
  [ -e "${path}" ] || continue
  used="$(df --output=pcent "${path}" | tail -n 1 | tr -dc '0-9')"
  if [ "${used}" -ge "${LIMIT}" ]; then
    check_failed "diskcheck: ${path} is ${used}% full (limit ${LIMIT}%)"
    over=1
  else
    echo "diskcheck: ${path} ${used}%"
  fi
done
exit "${over}"
