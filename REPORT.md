# R9-379: deploy disk guard, report

Branch `fix/r9-379-deploy-disk-guard`, one commit, pushed:
**4c317c2e798afbfbc19e4a2e12c915f6cd28453d**
`fix(deploy): a deploy checks free disk first and removes old images after the swap (R9-379)`

No pull request was opened and nothing was merged. The production host was not contacted.

## What each change does

- **`deploy/server/bin/lib/disk.sh` (new, sourced):**
  - `containerd_configured_root` reads the top-level `root` from containerd's config
    (`OP_CONTAINERD_CONFIG`, default `/etc/containerd/config.toml`; only the lines before the
    first table count, a BOM is dropped). It falls back to `/var/lib/containerd`.
  - `image_store_root` returns containerd's root when `docker info` reports the containerd
    snapshotter (`io.containerd.snapshotter.v1`). Otherwise it returns Docker's `DockerRootDir`.
  - `free_gb <path>` runs `df --output=avail -BG` on the path, or on its nearest existing parent.
  - `prune_old_images` keeps:
    - every image any container uses, running or stopped;
    - `open-persona/*:current`, `:previous` and `:$OP_IMAGE_TAG`;
    - every image that has a tag outside `open-persona/`, so third-party images like
      postgres, caddy and haproxy are never touched;
    - every untagged image that does not carry `com.docker.compose.project=open-persona`.

    It removes other `open-persona/*` tags and the untagged images this compose project built,
    one by one with `docker image rm` and never with `-f`. If the containers cannot be listed,
    it removes nothing. It only warns, and always returns 0.
  - `prune_build_cache` runs `docker builder prune -a -f`. On failure it warns and returns 0.
- **`deploy/server/bin/deploy.sh`:**
  - **Step 4:** before `compose build`, the deploy measures free space on the image store.
    Below `OP_DEPLOY_MIN_FREE_GB` (default 15; it must be a whole number) it runs the safe
    prune once and measures again.
    - If there is still too little, it dies. The message names the path, the free GB, the
      threshold and its variable, and the commands `docker system df`,
      `sudo du -xsh /srv/*` and `docker builder prune -a -f`. It also says nothing was built
      or restarted.
    - If `df` gives no answer, it dies too, so the guard can never be skipped silently.
    - `--skip-build` skips the guard, because nothing is built.
    - The R9-289 `docker builder prune -f` right after the build has been removed.
  - **New step 9:** after `/livez`, `/healthz` and the Caddy smoke, it runs
    `prune_old_images` and then `prune_build_cache`. Every earlier failure stops the deploy
    first, so a failed deploy keeps the serving image and `:previous`.
- **`deploy/server/bin/diskcheck.sh`** now also watches `image_store_root`
  (`/srv/containerd` on Oracle), on top of `/`, Docker's data root and the data and backup
  trees.
- **`deploy/server/RUNBOOK.md`:** the "Disk" bullet under Routine operations is rewritten.
  It covers what is pruned and when, the threshold variable, and what to do when the guard
  refuses. The old advice, `docker image prune` "keeps :current and :previous", was misleading
  and has been removed.
- **`CHANGELOG.md`:** a new Fixed entry.

## Why the existing builder prune did not keep the cache small

The three questions, each marked proved or guessed:

1. **Was the prune reached?**
   - **Proved from the code:** on the code path, yes. It ran after every successful
     `compose build` that did not use `--skip-build`. The old `deploy.sh`, run under the fake
     docker harness, ran `docker builder prune -f` right after the build.
   - **Proved from git:** the prune line only arrived on main on 2026-12-06 (commit `a9e1bc0`,
     squashed into the R9-327 PR). Deploys before that pruned nothing at all.
   - **Not provable here:**
     - whether every deploy since then went through `deploy.sh` with a host checkout that had
       that line, and not through `bin/compose.sh build` by hand or a host-side wrapper such as
       `/opt/open-persona/bin/ci-deploy` (the RUNBOOK describes it; it is not in the repo);
     - whether the incident deploy reached it at all. It did not: the build failed first, and
       the prune only ran after a successful build.
   - The prune's stdout went to `/dev/null`, so a successful run left no log line.
2. **Was it run by a user who can prune?** **Very likely yes (reasoned, not proved on the
   host).** `provision.sh` puts `deploy` in the `docker` group, which gives full daemon access.
   The same client had just built through the same daemon. A permission error would have
   failed the build first, or printed docker's error plus `WARNING: could not prune the build
   cache` (only stdout was silenced).
3. **What does `-f` without `-a` leave?** **Guessed from Docker and BuildKit behaviour; not
   proved without a host.** Without `-a`, `docker builder prune` removes only dangling cache.
   BuildKit skips "shared" records unless `--all` is given. Under the containerd image store,
   the snapshots behind built layers are shared with the images, so while the 28 old untagged
   images existed, their cache records were not dangling and stayed. This fits the incident:
   the cache stayed as long as the images did, and a manual prune freed 52 GB.
   - Not known: whether that manual prune ran with `-a`, or after the images were removed.
   - A second possible cause, not checked: `docker compose build` used a non-default buildx
     builder (for example the docker-container driver), so `docker builder prune` pruned the
     default builder's cache instead of the one that grew.
   - The fix covers the first cause either way: it prunes with `-a` and removes the old images
     first. If the second cause is real, the cache of a non-default builder is still not pruned.

## Where the disk alert goes, and why it may not have been seen

The route:

1. `open-persona-diskcheck.timer` runs once a day at 06:00 UTC.
2. `open-persona-diskcheck.service` exits 1 when any watched filesystem is at 85% or more.
   Its `OnFailure=` then starts `open-persona-alert@open-persona-diskcheck.service.service`.
3. That unit runs `bin/alert.sh <unit> "systemd unit ... failed; see: journalctl -u ..."`.
4. `alert.sh` appends the line to `/var/lib/open-persona/alerts/ALERTS`. That file is on `/`,
   so it can be written even with `/srv` full.
5. Two things then show it:
   - the login banner `/etc/update-motd.d/99-open-persona-alerts`, on an interactive SSH login;
   - a full `bin/preflight.sh`, which fails until the alert is acknowledged.
6. Only if `/opt/open-persona/env/alert.env` sets `OP_ALERT_CMD` does anything leave the host.
   The template ships it empty.

Reasons it may not have been seen (none proved without the host):

- **Nothing leaves the host by default.** With `OP_ALERT_CMD` empty, the alert is seen only
  by someone who opens an interactive SSH login. A non-interactive `ssh host cmd`, or a
  forced-command deploy key, shows no motd.
- **A deploy never surfaces it.** `deploy.sh` runs `preflight.sh --env-only`, which exits at
  line 99, before the alerts check at line 101. So the deploy on 2026-12-19 went ahead with an
  unacknowledged alert, if there was one.
- **A notifier written in double quotes fails silently off the host.** `alert.sh` strips only
  single quotes from `OP_ALERT_CMD`. A value written as `OP_ALERT_CMD="curl ..."` keeps its
  double quotes, and `sh -c` then fails. That failure is recorded only in the on-host marker.
- **The alert carries no detail.** It runs daily and says only "unit failed", not which path or
  what percentage. An earlier `alert.sh --ack` moves the marker aside, and a later alert starts
  a new one.
- **Whether it fired at all:**
  - On 2026-12-12 the disk was at 83%, below 85%, so no alert that day.
  - The old path list (`/srv/docker`, `/srv/open-persona`) is on the same filesystem as
    `/srv/containerd`, so the old check would have seen the high percentage. The wrong path
    did not hide this incident (it is fixed anyway).
  - So if the timer was active, it should have fired on the first 06:00 run at 85% or more.
    My best guess: **it fired and reached nobody.** The alternative is that the timer was not
    active. Only a full preflight checks that, and the deploy does not run one.

## Tests added (each failed before the fix)

New file `scripts/tests/test_server_kit_disk.py`. It runs the real `deploy.sh` and
`diskcheck.sh` from a copy of the kit, with fake `docker`, `df`, `curl`, `git`, `sudo` and
`sleep` on PATH and the preflight stubbed. This follows `test_server_kit.py`, which already
stubs `compose.sh` for `erasurecheck.sh`.

All 14 were run against the unfixed scripts and all 14 failed:

- `test_the_guard_refuses_a_build_below_the_threshold`
- `test_the_guard_passes_above_the_threshold`
- `test_the_threshold_is_set_by_an_environment_variable`
- `test_the_guard_reads_the_containerd_root_when_images_live_there`
- `test_the_guard_reads_dockers_data_root_with_the_classic_store`
- `test_a_disk_full_of_old_images_is_pruned_and_checked_again_before_refusing`
- `test_a_prune_that_frees_too_little_still_refuses`
- `test_old_images_and_the_build_cache_go_only_after_the_swap`
- `test_a_failed_deploy_removes_nothing[build]`
- `test_a_failed_deploy_removes_nothing[health]`
- `test_current_previous_in_use_and_third_party_images_are_kept`
- `test_a_failing_prune_warns_and_never_fails_the_deploy`
- `test_skip_build_never_runs_the_guard_and_still_prunes_after_the_swap`
- `test_the_disk_check_watches_the_containerd_root`

Two tests in `scripts/tests/test_server_kit.py` were changed, because they pinned the R9-289
prune that this fix moves:

- `test_deploy_prunes_the_build_cache_after_a_successful_build` is now
  `test_deploy_prunes_the_build_cache_only_after_the_swap`. It fails before the fix: there is
  no `lib/disk.sh`, and the prune sits before the swap.
- `test_deploy_never_prunes_images_or_the_whole_system` is now parametrized over `deploy.sh`
  and `lib/disk.sh`. The `lib/disk.sh` case fails before the fix (the file is missing).
  `deploy.sh` still has no image removal of its own. The helper removes images only with
  `image rm`, never with `-f`, and never through a prune of images, the system or volumes.

## Tests run

- `.venv/bin/python -m pytest scripts/tests/test_server_kit_disk.py -q`: **14 passed** (no shim
  needed).
- Server kit (`-k server_kit`, all five `test_server_kit*.py` files): **311 passed**.
  - These had to run with a throwaway `tiktoken` shim on PYTHONPATH, kept in the scratchpad
    and not committed.
  - Without the shim, `test_server_kit.py` and three other modules fail at collection. Importing
    `persona_runtime` loads tiktoken's `cl100k_base`, which downloads from
    openaipublic.blob.core.windows.net, and this sandbox's proxy blocks that host.
- Whole `scripts/tests` with the shim: **452 passed, 1 failed**.
  - The failure is `test_api_image_offline.py::test_the_builder_downloads_and_checks_the_encoding`.
    It needs the real `tiktoken.load`, which the shim lacks, and it fails the same way on
    origin/main.
  - It is unrelated to this change. It should pass on CI, which has network access.
- `bash -n` on `deploy.sh`, `diskcheck.sh` and `lib/disk.sh`: OK.
- shellcheck 0.12.0 (via `uvx --from shellcheck-py`, `-x -P deploy/server/bin`):
  - `diskcheck.sh` and `lib/disk.sh` are clean.
  - `deploy.sh` has two findings, both on unchanged lines and both on origin/main too:
    SC2043 on `for svc in api` and SC2153 on `OP_DATA_UID`.
- `ruff check` and `ruff format` on the test files: clean.
- `bash scripts/check-no-em-dashes.sh`: clean.

## What only the host can check, and how

Run these on the core host as `deploy`, unless they say `sudo`.

```bash
# Where the images live, and the free space there
docker info --format '{{json .DriverStatus}}'          # expect io.containerd.snapshotter.v1
sudo containerd config dump | grep -m1 '^root'          # expect /srv/containerd
df -h / /srv /srv/containerd /srv/docker
docker system df -v | head -40

# ASSUMPTION TO VERIFY: compose labels the images it builds with the project name. The
# untagged old api images are only removed if this prints "open-persona" for them:
docker image ls --filter dangling=true --format '{{.ID}}' \
  | xargs -r docker image inspect --format '{{.Id}} {{index .Config.Labels "com.docker.compose.project"}}'
# If the label is empty, remove those old images once by hand after checking each one
# (docker image rm <id>, never -f). Later builds will be removed by deploy.sh only once
# the label is confirmed.

# Which builder the build used (a non-default builder is not pruned by `docker builder prune`)
docker buildx ls
docker buildx du | tail -3

# The user can reach the daemon
id deploy                                               # expect the docker group

# How deploys really run
ls -l /opt/open-persona/bin/ci-deploy 2>/dev/null && sudo cat /opt/open-persona/bin/ci-deploy
git -C /opt/open-persona/repo log -1 --format='%h %ad' --date=iso

# Whether the disk alert fired, and where it went
systemctl list-timers open-persona-diskcheck.timer
systemctl is-enabled open-persona-diskcheck.timer; systemctl is-active open-persona-diskcheck.timer
journalctl -u open-persona-diskcheck.service --since 2026-12-12 --no-pager
journalctl -u 'open-persona-alert@*' --since 2026-12-12 --no-pager
cat /var/lib/open-persona/alerts/ALERTS; ls -l /var/lib/open-persona/alerts/
sudo grep -q '^OP_ALERT_CMD=.' /opt/open-persona/env/alert.env && echo notifier-set || echo notifier-empty
sudo grep -c '^OP_ALERT_CMD="' /opt/open-persona/env/alert.env   # 1 means double quotes, which alert.sh does not strip

# After the first deploy with this fix
docker image ls                                         # only :current, :previous and the third-party images
docker buildx du | tail -1                              # near zero right after the deploy
bin/diskcheck.sh                                        # lists /srv/containerd
```

## Not done

- **`bin/deploy_voice.sh` was not changed.** The voice host builds its own images the same
  way, so it has the same untagged-image build-up and no guard. Recommended: a follow-up that
  reuses `lib/disk.sh` (the voice compose project is `open-persona-voice`).
- **Alert delivery was not changed.** Recommendations for follow-ups:
  - set `OP_ALERT_CMD` on the host;
  - make `deploy.sh` refuse, or at least warn, on unacknowledged alerts (a full-preflight
    alerts check);
  - make `alert.sh` accept a double-quoted `OP_ALERT_CMD`;
  - put the path and the percentage in the disk alert line.
- **Untagged old images are found through compose's `com.docker.compose.project` label.** This
  comes from Compose's source; I did not observe it on a host. If the label is not there, those
  images stay until removed by hand (command above). Tagged `open-persona/*` images are removed
  either way.
- **`prune_build_cache` uses `-a`.** The next build starts cold, including uv's cache mount, so
  it takes longer.
- **Nothing was checked on the host,** by design.
