# Open Persona on the Oracle core host: restore runbook

Production has had no host since 2026-10-02, when all six Fly apps were deleted. The owner
ruled on 2026-11-07 that it comes back on **two hosts**:

- the **core host**, an Oracle Cloud Always Free server (VM.Standard.A1.Flex, Ampere arm64,
  2 OCPU, 12 GB RAM, eu-frankfurt-1, Ubuntu 24.04), runs everything except voice: Postgres
  with pgvector, the api (with its in-process worker and the connector transports), Caddy,
  the migrate step, backups and alerts;
- the **voice host**, on Azure (provisioned by the Terraform session), runs voice and its
  LiveKit SFU later. See "Phase B" near the end.

This runbook brings the core host up by **restoring from backup**. There is no live
cutover and nothing to switch back to. What exists is the backup set in
`~/Backups/fly-2026-10-02` on the owner's PC:

| file | what it is |
|---|---|
| `persona.dump` | `pg_dump -Fc` of database `persona` (Postgres 16.14, pgvector) |
| `globals.sql` | the roles `persona` and `persona_app` (old password hashes, never replayed) |
| `persona_volume.tgz` | the api volume `/var/lib/persona` without the HF model cache |
| `secret_names.txt` | Fly secret NAMES (api only; voice and livekit came out as `*`) |

Treat the first three as production user data: never paste their contents anywhere, never
commit them, delete the copy on the host once the move is signed off.

**Never paste the output of `bin/compose.sh config`, `printenv`, `env` or `docker inspect`
anywhere** (a chat, an issue, a log paste): each prints every secret the service holds.
The same goes for `pg_restore` error output, which can echo row data.

**The host is shared with the owner's other work**, about 21 GB under `/home/ubuntu`
(runs, review-scratch, pinned, .cache). Nothing in this kit reads, moves or deletes
anything there, and no step below may either.

## Who can do what

- **`ubuntu`** (uid 1000) is the owner's login and keeps passwordless sudo. The kit does
  not lock it out: it stays in the SSH allow list.
- **`deploy`** (uid 2000) is the operator `provision.sh` creates, with ubuntu's SSH key. It
  is **root-equivalent** (passwordless sudo and the `docker` group): its key IS the key to
  production. Use a hardware key (`ssh-keygen -t ed25519-sk`) or at least a
  passphrase-protected key that never leaves the owner's machine.
- **The app's data belongs to uid 2001**, the data uid: the api and migrate containers run
  as it and `/srv/open-persona/persona` is owned by it. Not 1000: on this host that is
  `ubuntu`. Not 2000: that is the operator. The nightly backup runs as root.
  **What this separation does and does not do:** it guards against accidents (a script of
  the owner's other work, running as ubuntu, cannot read or overwrite tenant files by
  mistake). It does NOT guard against anything that runs as ubuntu on purpose: ubuntu has
  passwordless sudo, so ubuntu, and every process running as it, is root-equivalent and can
  read everything on this host. Treat the owner's other work as trusted code, or move it
  off this host (the owner is deciding, 2026-11-07).
- **Database roles.** `persona` (superuser) is used only by the one-shot `migrate` service
  (`migrate.env`, read by nothing else) and by the restore scripts. The api's cross-tenant
  engines use `persona_platform` (bypasses RLS, NOT a superuser, DML only: it cannot
  `COPY ... TO PROGRAM`, alter roles or create tables). The api's request path uses
  `persona_app` (RLS enforced). `bin/preflight.sh` checks all three.
- Turn on two-factor authentication on the Oracle Cloud account and the DNS account before
  any production data is uploaded (step 5).

## What is in this directory

| file | role |
|---|---|
| `docker-compose.yml` | the CORE host: postgres (pgvector pg16, unpublished, internal network only), migrate (one-shot), api (single instance, uid 2001), caddy, and `pglink` (compose profile `voicelink`, opt-in per host: the voice host's way to Postgres, on the tunnel address only) |
| `docker-compose.voice.yml`, `Caddyfile.voice` | the VOICE host: voice, livekit, its own Caddy. Deployed by `hosts/azure.env` (see "Phase B") |
| `hosts/oracle.env` | the core host's profile: memory budget, Postgres sizes, data uid, block volume, SSH allow list, Oracle specifics, the voice link's addresses. Plain, non-secret, tracked |
| `hosts/azure.env` | the voice host's profile (role `voice`): sizes, x86_64, the hostnames, the voice link's addresses |
| `pglink.cfg`, `sql/voice_role.sql` | pglink's HAProxy config (admits the voice host's tunnel address only); the `persona_voice` role, applied by `restore.sh --roles-only` |
| `wireguard/*.conf.template`, `bin/voicelink.sh` | the tunnel: key pair made on each host, config rendered from the template, ufw rule, boot order, `check` |
| `bin/deploy_voice.sh`, `bin/preflight_voice.sh` | the voice host's deploy and preflight; `deploy.sh` and `preflight.sh` are the core's only |
| `Caddyfile` | TLS for the two core hostnames (from the profile), Let's Encrypt, HTTP to HTTPS, admin API off |
| `bin/provision.sh` | provisions and hardens the host from its profile. Idempotent |
| `bin/lib/profile.sh`, `bin/lib/compose.sh`, `bin/lib/oracle_firewall.sh` | the profile loader, the one way scripts reach compose, Oracle's firewall handed to ufw |
| `bin/compose.sh` | Compose for this host with the profile applied: every manual compose command below goes through it |
| `render_env.py` | owner's PC: turns `env/*.env.example` + the local `.env` into the env files, printing names only |
| `env/*.env.example` | every variable each service needs, with its source |
| `bin/fill_generated.sh` | on the host: generates the new database passwords |
| `bin/restore.sh` | on the host: roles, pgvector, `pg_restore`, verification, the api volume |
| `bin/deploy.sh` | on the host: build, pre-migrate dump, migrate, start, health checks |
| `bin/preflight.sh` | on the host: env completeness, the host as provisioned, firewall, listeners, DNS |
| `bin/backup.sh` + `systemd/` | nightly dump, roles, api data, facts, checksums; refuses below a free-space floor; off-site copy when configured |
| `bin/alert.sh`, `bin/diskcheck.sh`, `bin/erasurecheck.sh` | a failed backup, a full disk or a stalled erasure raises an alert (marker, login banner, optional notifier) |
| `sql/verify.sql` | the post-restore facts (counts and schema facts only) |
| `cloud-init.yaml` | first-boot baseline for a NEW host only; the Oracle instance already exists |

Tests: `scripts/tests/test_server_kit*.py` and `test_server_runbook.py` (CI runs them with
every other script test).

## Rulings already made

- **Two hosts** (2026-11-07): core on Oracle, voice on Azure later. The core host runs no
  voice and no LiveKit, and opens only 22, 80 and 443.
- **Deploy order: the core host migrates before the voice host deploys.** Voice reads the
  core's database, and a newer voice image may read a column only a newer migration adds
  (`personas.create_complete`, migration 069), so a voice deploy ahead of the core's migrate
  answers 500 until it runs.
- **CPU torch** on Linux (D1): the api image carries no CUDA libraries and builds on arm64.
- **Build on the host** for go-live, Docker's data root on the block volume (D2); images
  built in CI and pulled from GHCR by digest are a follow-up.
- **A separate 100 GB block volume** for `/srv` (D3): data, backups, Docker, swap.
- **Off-site backups to Azure Blob** with an immutability policy, a write-only SAS and age
  encryption, provisioned by the Terraform session (D4). Until then the backup runs locally
  and says so.
- **unified-monitoring-agent masked, oracle-cloud-agent kept** (D5); rpcbind masked.
- **Voice reaches Postgres over WireGuard** through a `pglink` proxy with its own
  `persona_voice` role (D6), built by task T13: see "Phase B".
- **Per-tenant MCP runtime: OFF** (`PERSONA_ALLOW_PER_TENANT_MCP=0`). See "Seam: per-tenant
  MCP".
- **Initiative: OFF** until the A5-R-1 re-run is green and the owner says so. The api
  template pins `PERSONA_INITIATIVE_ENABLED=false` whatever `.env` says.
- **The domain is openpersonas.si** (owner, 2026-11-07), DNS at Namecheap. The web is on
  Vercel at `openpersonas.si`, `app.` and `www.`; this host serves `api.openpersonas.si`
  and `connectors.openpersonas.si` (named once, in `hosts/oracle.env`); the voice host will
  serve `voice.` and `livekit.`. The old domains are dropped, with no alias: nothing was
  ever deployed on them. So **every provider registration moves** (see "New hostnames:
  what moves with them").
- **Stripe stays in test mode**, as production ran. Going live is a separate decision.

## Blockers before go-live

- **R9-285** (CRITICAL, path traversal in persona delete): its fix
  (`fix/persona-id-traversal`) must be merged to main, and this kit's branch rebased on it,
  before any deploy. No deploy without it.
- The **production Clerk** values (step 4).
- **DNS** for the two core hostnames (step 8) and the **ACME email**.
- Every **provider registration** moved to the new hostnames (see "New hostnames: what
  moves with them"), and the **web's** api and voice base URLs on Vercel.
- The seven **model chain** settings and the production **`MCP_CREDENTIAL_KEY`** (step 4).
- Not a blocker: the off-site backup target. Go-live may happen with it PENDING; the
  nightly backup says so every night until it exists.
- Voice blockers (R9-265 VAD threshold check, R9-216 latency sign-off) belong to the voice host ("Phase B").

## Owner inputs (checklist)

- [ ] SSH access to the instance as `ubuntu` from this PC (the coordinator has it).
- [ ] The instance's **public IPv4** (for `--public-ipv4` and DNS).
- [ ] DNS access to `openpersonas.si` (Namecheap).
- [ ] The `render_env.py --inventory` checklist (step 4) marked `[p]` or `[d]` per name, and
      the production value for every `[d]`. Look hardest at `PERSONA_API_JWT_PUBLIC_KEY` and
      `PERSONA_CONNECTORS_JWT_*` (the production Clerk instance, not a
      `*.clerk.accounts.dev` key), `MCP_CREDENTIAL_KEY` (must be the exact production key or
      stored MCP credentials become unreadable), the Stripe test keys and webhook secret,
      every connector bot token (a dev process polling the production Telegram bot steals
      its updates), and the behaviour flags marked "confirm".
- [ ] The seven shared settings (`PERSONA_*_MODELS` and
      `PERSONA_OPENROUTER_SUBSCRIPTION_MODE`). GitHub cannot read a secret back, so either
      supply the Production environment's values or confirm `.env` holds them.
- [ ] The CORS origins are already set to the web's three (`https://openpersonas.si`,
      `https://app.openpersonas.si`, `https://www.openpersonas.si`); change them only if the
      web moves.
- [ ] An email address for Let's Encrypt notices (`ACME_EMAIL`).
- [ ] Later: the off-site backup command once the Terraform session has the Azure Blob
      container and its write-only SAS (see "Backups off the host").

## Step 0: close the subdomain takeover (DONE 2026-10-23)

Done by the owner on 2026-10-23: every record naming a deleted `*.fly.dev` app is gone.
Kept as the rule for later: **never point a record at a name someone else can claim** (a
`*.fly.dev` app name, an Azure `*.cloudapp.azure.com` label). Use A records to static
addresses.

## Step 1: the Oracle console (owner)

Already done on 2026-11-07:

- the instance (VM.Standard.A1.Flex, 2 OCPU, 12 GB, Ubuntu 24.04, 45 GB boot volume);
- the **block volume**: 100 GB, Balanced, attached **paravirtualized**, read/write, at
  `/dev/oracleoci/oraclevdb`, still unformatted (provision formats it);
- the instance metadata service set to **IMDSv2** only;
- the security list admits **TCP 22, 80 and 443**. Nothing else is needed: the core host
  runs no LiveKit. ("Phase B" adds UDP 51820 from the Azure host's address only, step O2.)

Still to decide or do:

- **Reserved public IP**: if the console offers one free in this tenancy, convert the
  ephemeral address to reserved, so the DNS records survive an instance replacement.
- **Idle reclamation**: Oracle may reclaim an Always Free instance that is idle for 7 days
  (CPU p95, network AND memory under 20 %). With the api's resident models and Postgres
  the memory stays well above that. Upgrading the tenancy to Pay As You Go with a budget
  alert is the extra safety; Always Free resources stay free after the upgrade.
- **Volume backups**: manual ones only, at the milestones below (at most five Always Free
  backups in total, boot and block together). Do NOT attach a Bronze, Silver or Gold
  policy: they keep more than five. A boot volume backup includes the owner's other work.

## Step 2: put the code on the host (as ubuntu)

The repository is public, so the host needs no GitHub credential:

```bash
# on the host, as ubuntu
sudo git clone https://github.com/<owner>/<repo>.git /opt/open-persona/repo
sudo git -C /opt/open-persona/repo checkout main     # the branch carrying this kit
```

`provision.sh` hands the checkout to `deploy` (step 3).

## Step 3: provision (as ubuntu, with sudo)

```bash
# on the host, as ubuntu
sudo /opt/open-persona/repo/deploy/server/bin/provision.sh --profile oracle \
     --public-ipv4 <the instance's public IPv4>
```

From `hosts/oracle.env` it:

- creates `deploy` (uid 2000) with ubuntu's SSH key, writes the SSH lockdown (no root
  login, keys only, `AllowUsers deploy ubuntu`; it refuses to run if the allow list leaves
  out the user running it), fail2ban, unattended upgrades;
- formats the block volume ext4 (label `op-data`) **only if blkid finds no signature at
  all** (any blkid error refuses), mounts it by UUID at `/srv` with `nofail` (an existing
  mount there is accepted only if it is this device with the op-data label), and puts Docker's data root
  (`/srv/docker`), a 4 GB swapfile and all data under it (see "The block volume");
- hands Oracle's image firewall to ufw: a copy of the image's rules goes to
  `/root/open-persona-firewall-backup`, the `InstanceServices` chain (it keeps non-root
  processes off the iSCSI and metadata endpoints) is carried verbatim into
  `/etc/ufw/before.rules`, `netfilter-persistent` is masked, the image's live REJECT rules
  are removed, and ufw allows 22 (limited), 80 and 443 only;
- masks rpcbind and the unified-monitoring-agent (oracle-cloud-agent stays);
- installs Docker for arm64 (signing key fingerprint checked), the backup, disk-check and
  alert units, and records the profile and the public address in `/etc/open-persona/`.

The ubuntu session that ran it stays open: **before closing it, check from a second
terminal** that `ssh deploy@<ipv4>` works and `sudo -n true` succeeds, and that
`ssh ubuntu@<ipv4>` still works. From then on the kit runs as `deploy`; a re-run is the
same command with `sudo`.

**Reboot once now** (`sudo reboot`), then as deploy:

```bash
# on the host, as deploy
cd /opt/open-persona/repo/deploy/server
bin/preflight.sh          # the host section must pass; env and database checks fail until steps 4 to 6
```

It checks the architecture, the mounted block volume, Docker's data root, the data owner
(uid 2001), that Oracle's INPUT REJECT is gone and the `InstanceServices` chain is live
after the reboot, that no masked unit runs, swap and the clock. Once the api image exists
(step 6) it also starts a throwaway container that must resolve a public name (Docker
forwards DNS to Oracle's resolver, 169.254.169.254, which the metadata block lets through)
and must NOT reach the metadata service on 169.254.169.254:80. Then take a manual volume
backup of the block volume, "provisioned, empty".

## The block volume

`/srv` is the 100 GB block volume (`/dev/oracleoci/oraclevdb`). If it is ever missing
(detached, or the mount failed at boot), `nofail` lets the host boot, and then:

- neither containerd nor Docker starts (`RequiresMountsFor=/srv` on both), so no container
  comes up on an empty data root or containerd root on the boot disk;
- `bin/deploy.sh`, `bin/backup.sh` and `bin/restore.sh` stop with "the block volume is
  missing".

Reattach it in the console (paravirtualized), then `sudo mount /srv` and
`sudo systemctl start containerd docker`. `provision.sh` refuses to format a device that already holds
anything but its own `op-data` filesystem, and refuses to mount over a non-empty `/srv`.

### containerd's root (R9-289)

Docker keeps its image layers in containerd's snapshotter, under containerd's root, not under
Docker's data root. `provision.sh` puts that root on the block volume (`OP_CONTAINERD_ROOT`,
`/srv/containerd` on Oracle) on a fresh host. It refuses to move a root that must change
while Docker holds containers or images. On a host already on the root it never restarts
containerd: at most it adds containerd's wait for the block volume (a drop-in and a
`daemon-reload`, taking effect at the next start).

**The Oracle core host was moved by hand on 2026-11-16, 17:22 to 17:28 UTC**, with the
owner's approval, by the steps below: its `/etc/containerd/config.toml` starts with
`root = "/srv/containerd"`, the original is kept as `/etc/containerd/config.toml.bak-r9289`,
and `/var/lib/containerd` is gone. The first re-run of `provision.sh` there adds containerd's
wait for the block volume (a drop-in and a `daemon-reload`, no restart); later re-runs change
nothing.

For any other host that already holds images on the boot disk: as ubuntu, with sudo,
outside call hours. **Stop the app first.** `daemon.json` sets `live-restore: true`, so
stopping Docker alone leaves the containers running on the old snapshot mounts, and copying
containerd's root under running containers is not safe. Expect about 6 minutes of downtime
for about 10 GB of images.

Paste the numbered steps one at a time, never a block whole, and read what each prints
before the next: several must print nothing, and step 6 can print STOP.

```bash
# on the host, as ubuntu
# 1. a fresh backup first; it must end Result=success
sudo systemctl start open-persona-backup.service
systemctl show -p Result open-persona-backup.service

# 2. stop the app (live-restore would keep it running through step 3)
cd /opt/open-persona/repo && sudo -u deploy deploy/server/bin/compose.sh stop </dev/null
sudo docker ps -q                  # must print nothing; stop any container it lists first

# 3. stop Docker and containerd
sudo systemctl stop docker.socket docker containerd
pgrep -a containerd-shim           # must print nothing: no shim may hold the old root

# 4. copy the root (--delete: a redo after a rollback drops what the first copy left)
sudo rsync -aHAX --numeric-ids --delete /var/lib/containerd/ /srv/containerd/

# 5. the copy is exact: this dry run must print nothing; stop here (and roll back) if it does
sudo rsync -aHAXn --numeric-ids --delete -i /var/lib/containerd/ /srv/containerd/
```

Step 6 sets the root, and says so when a paste before already did: then go on to step 7.
When it prints STOP, the config sets a root this procedure did not, so do not go on: roll
back (below), skipping its `cp` line, since step 6 changed nothing.

```bash
# on the host, as ubuntu
# 6. only when no root is set yet, back up the config (an earlier backup is never
#    overwritten) and prepend the root. Not `cp -n`: coreutils 9.2 to 9.4 (Ubuntu 24.04)
#    make it fail when it skips, so a redo after a rollback would never set the root.
if sudo grep -qx 'root = "/srv/containerd"' /etc/containerd/config.toml; then
  echo "step 6 already done, go on to step 7"
elif sudo grep -qE '^[[:space:]]*"?root"?[[:space:]]*=' /etc/containerd/config.toml; then
  echo "STOP: containerd's config sets another root; do not go on"
else
  { sudo test -e /etc/containerd/config.toml.bak-r9289 \
      || sudo cp -a /etc/containerd/config.toml /etc/containerd/config.toml.bak-r9289; } \
    && sudo sed -i '1i root = "/srv/containerd"' /etc/containerd/config.toml
fi
```

```bash
# on the host, as ubuntu
# 7. keep the old root aside; do not delete it yet
sudo mv /var/lib/containerd /var/lib/containerd.old

# 8. containerd first, then Docker
sudo systemctl start containerd
sudo systemctl start docker

# 9. the images are there
sudo docker images | grep 'open-persona/api' | grep current

# 10. the app, then /healthz 200 (waited for: the api takes a while to start)
sudo -u deploy deploy/server/bin/compose.sh up -d </dev/null
healthy=0
for _ in $(seq 1 60); do
  curl -fsS -o /dev/null http://127.0.0.1:8000/healthz && { healthy=1; break; }
  sleep 5
done
[ "${healthy}" = 1 ] && echo "healthz 200" || echo "healthz NOT 200 after 5 minutes: roll back (below)"

# 11. preflight
sudo -u deploy deploy/server/bin/preflight.sh </dev/null

# 12. containerd's root, and new files landing under it
sudo containerd config dump | grep ^root
sudo find /srv/containerd -newer /etc/containerd/config.toml | head

# 13. only once 9 to 12 all passed
sudo rm -rf /var/lib/containerd.old
```

**Rolling back**, if any check fails before step 13. Stop the app first, as in step 2:
`live-restore` would otherwise keep containers running on the new root while it is put back.

```bash
# on the host, as ubuntu
cd /opt/open-persona/repo && sudo -u deploy deploy/server/bin/compose.sh stop </dev/null
sudo docker ps -q                  # must print nothing; stop any container it lists first
sudo systemctl stop docker.socket docker containerd
pgrep -a containerd-shim           # must print nothing
sudo cp -a /etc/containerd/config.toml.bak-r9289 /etc/containerd/config.toml   # after step 6 only
sudo mv -T /var/lib/containerd.old /var/lib/containerd   # after step 7 only
sudo systemctl start containerd
sudo systemctl start docker
cd /opt/open-persona/repo && sudo -u deploy deploy/server/bin/compose.sh up -d </dev/null
```

The `mv` takes `-T` so that it refuses when `/var/lib/containerd` is there again and not
empty: a plain `mv` would put the old root inside it, as `/var/lib/containerd/containerd.old`,
and containerd would start on a root without the images. If it refuses, stop there and look
at what `/var/lib/containerd` holds before going on.

After a rollback, `provision.sh` refuses (containerd's old root holds images again) until
the move is redone from step 1; `/srv/containerd` still holds the first copy, which step 4's
rsync brings up to date.

Then, after a move that went through, re-run `provision.sh`: it adds containerd's wait for
the block volume (a drop-in and a `daemon-reload`, no restart) and is otherwise a no-op.

## Step 4: the env files

On the **owner's PC**, from the repo. First the inventory (it writes nothing and shows
presence only, never a value), then mark each line `[p]` or `[d]`:

```bash
# on the PC, in the repo
uv run python -I deploy/server/render_env.py --dotenv .env --inventory > ~/op-inventory.txt
```

Then render, into a directory OUTSIDE the repo. The default `--host core` renders only the
files the core host reads, so no voice or LiveKit secret is written for it:

```bash
# on the PC, in the repo
uv run python -I deploy/server/render_env.py --dotenv .env --out ~/op-env
# Add --chains-from-dotenv only after confirming .env holds the production chains.
```

Edit the files in `~/op-env`:

- `__OWNER__`: fill in (the ACME email).
- `__GITHUB_PRODUCTION__`: the Production environment's value.
- `__MISSING_FROM_DOTENV__`: supply the value, or **delete the line** if production never
  set it (the code default then applies, exactly as on Fly).
- Every name marked `[d]`: replace the copied dev value with production's.
- `__OWNER_CLERK_PROD__`: every Clerk-derived value, from the **production** instance,
  whose Frontend API becomes `clerk.openpersonas.si`. **Change the domain of the EXISTING production Clerk instance in the Clerk dashboard;
  never create a new instance, or the restored users' ids stop matching.** A new instance issues new user
  ids, the api takes each user's identity from the token's `sub`, and every restored user
  would sign in as a stranger with their data unreachable. Then:
  - `PERSONA_API_JWT_PUBLIC_KEY` and `PERSONA_CONNECTORS_JWT_PUBLIC_KEY`: Configure > API
    keys > the JWT public key, PEM format. The same PEM in both.
  - `PERSONA_CONNECTORS_JWT_JWKS_URL`: `https://clerk.openpersonas.si/.well-known/jwks.json`.
  - `PERSONA_CONNECTORS_JWT_SECRET`: the HS256 development path; delete the line.
  - `PERSONA_CLERK_SECRET_KEY` (Configure > API keys > the secret key) and
    `PERSONA_CLERK_WEBHOOK_SECRET` (Webhooks > the `user.deleted` endpoint's signing secret,
    `whsec_...`): paste from the production instance, or set empty to leave account deletion
    off (every deletion then answers 503, and preflight and the api's boot log say so).
  - Check under Configure > JWT templates that the `persona-api` template has
    `aud` = `persona-api`.
- `PERSONA_VOICE_SERVICE_URL` stays **empty**: voice is not up yet, and the api answers its
  voice routes with a clean 503 until the voice host is up ("Phase B", O6).
- `offsite.env` stays empty until the off-site target exists.

Copy them to the host over SSH only (never a chat, mail or shared drive), and finish them
there:

```bash
# on the PC
scp ~/op-env/*.env deploy@<ipv4>:/opt/open-persona/env/
ssh deploy@<ipv4>
```

```bash
# on the host, as deploy
cd /opt/open-persona/repo/deploy/server
bin/fill_generated.sh          # new passwords for the three database roles
bin/preflight.sh --env-only    # must pass: roles separated, no dev Clerk instance
```

`/opt/open-persona/env/.generated` now holds the only copy of the new database passwords.
Put the whole `/opt/open-persona/env` directory in the owner's password manager. Delete
`~/op-env` from the PC afterwards.

## Step 5: restore

**R9-285 must be merged first** (see "Blockers"). On the owner's PC, checksum a COPY of the
set (never write into the original directory), then upload:

```bash
# on the PC
mkdir -p ~/op-restore && cp ~/Backups/fly-2026-10-02/{persona.dump,globals.sql,persona_volume.tgz} ~/op-restore/
(cd ~/op-restore && sha256sum persona.dump globals.sql persona_volume.tgz > SHA256SUMS)
scp ~/op-restore/* deploy@<ipv4>:/srv/open-persona/restore/
rm -rf ~/op-restore
```

On the host:

```bash
# on the host, as deploy
cd /opt/open-persona/repo/deploy/server
bin/restore.sh --backup-dir /srv/open-persona/restore
```

The dump is the custom format, which does not depend on the architecture: an x86 dump
restores on arm64. What a correct restore prints (from the 2026-10-23 rehearsal against
this exact set):

```
tables|54   forced_rls_tables|45   policies|46
persona_app_superuser|false   persona_app_bypassrls|false
persona_app_tables_without_select|0
persona_platform_superuser|false   persona_platform_tables_without_dml|0
vector_columns|4   hnsw_indexes|3
alembic_revision|058_jobs_live_task_leg_index
RLS check passed: persona_app with no user set sees 0 personas
platform check passed: persona_platform has no DDL
volume archive scan passed: regular files and directories only
volume entries: 214 (the backup listed 214)
```

One fact was added after that rehearsal, so it is not in the output above:
`personas_unexpected_ids|0`, the count of personas whose id is not in the minted format
(R9-285). It must be 0: the api refuses any other id in a URL, so such a persona could never
be opened or deleted. A higher count prints a warning and the restore carries on; stop there
and bring the count to the owner before deploying.

`memory_orphan_owners` is also newer than that rehearsal: how many groups of memory rows belong
to a persona or conversation that no longer exists (R9-284). A count above 0 prints a warning and
the restore carries on. It is expected on any dump older than migration 062, and step 5 settles
it.

Apart from those warnings and the memory chains one below, anything else stops the script.
`pg_restore` runs in one transaction, so a failed restore
leaves no tables behind, and the role and extension steps are idempotent: fix the cause and
run `bin/restore.sh` again. If the failure came AFTER `pg_restore` (a verification check),
the tables are there and the script refuses to restore over them; start clean with
`bin/compose.sh down` then `docker volume rm open-persona_pgdata`. **Only before
go-live:** once real users write to this database, that command destroys production.

The volume is unpacked as uid 2001 (the data uid), never as root, after a scan that refuses
any symlink, hardlink, device node, absolute path or `..` path; no owners or modes come from
the archive. `bin/restore.sh --roles-only` re-applies the roles and grants to an existing
database (a password rotation), touching no data.

### Check the memory chains

The first deploy runs migration 059, which builds the index that allows one current version
per memory chain (R9-205). It cannot be built while any chain has two. `restore.sh` printed
the count as `memory_chains_two_heads`; this is the same count by kind:

```bash
# on the host, as deploy, in /opt/open-persona/repo/deploy/server
bin/compose.sh exec -T postgres psql -U persona -d persona -X -q -t -A -F '|' <<'SQL'
SELECT kind, count(*) FROM (
  SELECT kind FROM memory_chunks
   WHERE logical_id IS NOT NULL AND superseded_by IS NULL
   GROUP BY persona_id, kind, logical_id HAVING count(*) > 1) AS two_heads
 GROUP BY kind ORDER BY kind;
SQL
```

- **No rows** is the expected answer. Carry on to step 6.
- **Any rows**: nothing is lost, both versions are on disk, and the migration will refuse,
  changing nothing, until this is settled. See what is there, as the migrate service (it
  holds the superuser connection):

  ```bash
  # on the host, as deploy, in /opt/open-persona/repo/deploy/server
  bin/compose.sh run --rm migrate sh -c 'persona repair --all-personas --database-url "$DATABASE_URL"'
  ```

  That changes nothing and prints each chain and what can be done with it. Settle the
  chains two saves raced by adding `--resolve-raced --apply` to the same command: every
  version is kept, the later one stays current, and each chain gets an audit row. A chain
  it reports as "left alone" needs a person: stop and bring the output to the owner.

### Sweep the memory summaries

Forgetting something now also deletes every memory summary written from it. The dump
predates that, so it can hold summaries of evidence a person had already asked to forget
(R9-209). This looks for them, with no model and no cost:

```bash
# on the host, as deploy, in /opt/open-persona/repo/deploy/server
bin/compose.sh run --rm migrate sh -c 'persona repair --all-personas --database-url "$DATABASE_URL" --forgotten-evidence'
```

- **"No memory summary ... cites anything forgotten"**, exit 0: nothing to do.
- **A count per persona**, exit 1: add `--apply` to delete those versions (each deletion is
  audited with ids and counts only), then run it again to confirm. Those personas may
  briefly know less until the next consolidation pass. That is expected.

### Sweep what deleted personas left behind

Deleting a persona used to delete only its row, so a dump can still hold the memory of personas
the person had deleted, and of the conversations that went with them (R9-284). This is the
`memory_orphan_owners` count above. The same command also finds their initiative notices and the
daily scan schedules still firing for them. It uses no model and costs nothing:

```bash
# on the host, as deploy, in /opt/open-persona/repo/deploy/server
bin/compose.sh run --rm migrate sh -c 'persona repair --all-personas --database-url "$DATABASE_URL" --orphaned'
```

It changes nothing without `--apply`, and prints ids and counts, never content.

- **"Nothing here was left behind"**, exit 0: nothing to do.
- **A count per persona or conversation**, exit 1: show the owner the list. These rows cannot be
  put back, so `--apply` waits for the owner's yes. Then add `--apply` (each removal is audited
  in `audit_log` with ids and counts only) and run it once more without `--apply` to confirm it
  says nothing is left.

## Step 6: deploy

```bash
# on the host, as deploy, in /opt/open-persona/repo/deploy/server
bin/deploy.sh
```

The first build runs on the host's 2 cores: expect 10 to 20 minutes (the image carries CPU
torch, no CUDA). It competes with nothing yet; later deploys run off-hours. The migrate step
takes the restored dump from `058` to head (`062` today: `059` the memory chain index, `060`
the channel's persona pointer, `061` the erasure ledger, `062` the memory owner guard). The first
boot downloads the HF models (the bge
embedder, the reranker and the crisis encoder, about 1 to 2 GB) into the data volume and
loads them in 1 to 2 minutes on Ampere, hence the long health timeouts. `deploy.sh` ends with
`api /livez: ok` and `api /healthz (database): ok`. The Caddy smoke test warns until DNS
points here.

Before DNS, check through an SSH tunnel from the PC:

```bash
# on the PC: a tunnel, then the api through it (from a second PC terminal)
ssh -L 8000:127.0.0.1:8000 deploy@<ipv4>
curl -fsS http://127.0.0.1:8000/healthz
```

```bash
# on the host, as deploy, in /opt/open-persona/repo/deploy/server
bin/compose.sh logs api | grep -iE "model chain|mcp runtime|connectors"
```

The api boot log should show the model chains, the MCP startup summary with the per-tenant
runtime `off (reason: unconfigured)`, and the connector transports starting.

## Step 7: volume backup

A manual backup of the block volume: "restored, not yet public". This is the move's
rollback point.

## Step 8: DNS and certificates

At Namecheap (Advanced DNS for openpersonas.si), create A records, TTL 5 min, for the
core host's two names (the names `hosts/oracle.env` holds):

```
api.openpersonas.si           A  <ipv4>
connectors.openpersonas.si    A  <ipv4>
```

AAAA records only if the VCN and the instance have IPv6 configured. **No record for the
voice and livekit names yet**: they will point at the voice host ("Phase B"), and the core
host's Caddy does not serve them.

Then on the host: `bin/preflight.sh` (the two names should resolve to the recorded public
address) and watch Caddy obtain STAGING certificates: `bin/compose.sh logs -f caddy`. When
every name has one, switch to production certificates:

```bash
# on the host, as deploy, in /opt/open-persona/repo/deploy/server (the curl from anywhere)
sed -i 's|^ACME_CA=.*|ACME_CA=https://acme-v02.api.letsencrypt.org/directory|' /opt/open-persona/env/caddy.env
bin/compose.sh up -d --force-recreate caddy
curl -fsS https://api.openpersonas.si/healthz      # from anywhere
```

Once stable for a day, raise the TTLs to 3600.

## Step 9: verify the product

- Sign in on the web app; open a conversation (history from the restore is there); send a
  message and watch it stream (SSE through Caddy).
- An uploaded image or document from before the move opens (the workspace volume).
- Telegram (and any other linked channel): a message round trip.
- Stripe dashboard (test mode): send a test event to
  `https://api.openpersonas.si/v1/billing/webhook`; it returns 200.
- MCP: an existing GitHub OAuth connection still works (proves `MCP_CREDENTIAL_KEY`).
- Voice is expected to be unavailable: the api's voice routes answer 503 until the voice host is up.
- `bin/preflight.sh` passes in full.

## Step 10: the operator passes that need no voice

The **Stripe test-mode pass** for the auto top-up invoice chain (R9-177): a card crossing the
$2 line, a retry within the hour, a 3DS card, a decline card. The V6 voice pass and the
R9-216 latency sign-off move to the voice host.

## Step 11: sign-off

- Delete `/srv/open-persona/restore` on the host (production data, no longer needed there).
- Delete the "restored, not yet public" volume backup from step 7 once users write: it
  holds the database and secrets as they were before go-live.
- Optional: CAA records (`0 issue "letsencrypt.org"`) on both domains.
- Confirm the nightly backup ran (`systemctl list-timers open-persona-backup.timer`,
  `ls /srv/open-persona/backups/nightly`, `journalctl -u open-persona-backup`). Its log says
  `off-site copy PENDING` until the off-site target exists.
- A manual volume backup, "live".
- Initiative stays OFF until the A5-R-1 re-run.

## New hostnames: what moves with them

The production hostnames changed with the domain (2026-11-07), so every place outside this
host that names them must be updated before go-live, by the owner, in each provider's
dashboard. And the values copied from `.env` in step 4 may still carry an old domain:
check each of these in the rendered files.

| where | the new value |
|---|---|
| Stripe (test mode): webhook endpoint | `https://api.openpersonas.si/v1/billing/webhook` (then the new signing secret into `PERSONA_STRIPE_WEBHOOK_SECRET`), subscribed to `checkout.session.completed`, `customer.subscription.created`, `customer.subscription.updated`, `customer.subscription.deleted`, `invoice.paid`, `invoice.payment_failed` and `payment_intent.succeeded`. `customer.subscription.created` is new with account deletion (R9-284 T9): it is how a subscription made for an erased account's Customer is cancelled at once, and how one made by hand in the Stripe dashboard gives its plan |
| Clerk (production instance): webhook endpoint | `https://api.openpersonas.si/v1/webhooks/clerk`, subscribed to `user.deleted` (then its signing secret into `PERSONA_CLERK_WEBHOOK_SECRET`; the Backend API secret key goes into `PERSONA_CLERK_SECRET_KEY`) |
| Stripe checkout and portal return URLs (`PERSONA_STRIPE_CHECKOUT_*_URL`, `PERSONA_STRIPE_PORTAL_RETURN_URL`) | on `https://app.openpersonas.si` |
| Discord and Slack OAuth redirect URIs (their developer portals, and `PERSONA_CONNECTORS_*_OAUTH_REDIRECT_URI`) | `https://connectors.openpersonas.si/discord/oauth/callback`, `.../slack/oauth/callback` |
| Slack events URL | `https://connectors.openpersonas.si/slack/events` |
| Telegram webhook | `https://connectors.openpersonas.si/telegram/webhook` |
| Twilio SMS and WhatsApp webhooks and status callbacks | `https://connectors.openpersonas.si/{sms,whatsapp}/{webhook,status}` |
| Postmark inbound webhook | `https://connectors.openpersonas.si/email/webhook` |
| GitHub OAuth app for MCP (`PERSONA_MCP_OAUTH_REDIRECT_BASE_URL`, the WEB origin: sign-in to a tool server returns to a page of the web app, and messages by email, SMS and WhatsApp link to its Approvals page) | on `https://app.openpersonas.si` |
| Clerk production instance | its domain `openpersonas.si` (Frontend API `clerk.openpersonas.si`), the `persona-api` JWT template. Change the domain of the EXISTING production Clerk instance in the Clerk dashboard; never create a new instance, or the restored users' ids stop matching. |
| Vercel (the web's env) | the api base URL `https://api.openpersonas.si`; the voice base URL `https://voice.openpersonas.si` ("Phase B") |

## Seam: per-tenant MCP

Per-tenant MCP is OFF at launch. The coming spec uses **provider-hosted MCP**: the model
providers call remote MCP servers themselves, so nothing new needs to run on this host and
no container runtime is planned. The seam is marked `SEAM: per-tenant MCP runtime` in
`docker-compose.yml`, and whatever mechanism comes is held to this, nothing more:

- It reaches the api only through settings in `api.env` (`PERSONA_ALLOW_PER_TENANT_MCP`
  plus its own), added to the templates, `render_env.py` and preflight in the same change.
- **The api never gets the Docker socket**, `/run` or `/var/run` mounts, `privileged` or
  `DOCKER_HOST`. The api holds every tenant's data and credentials. The kit's tests fail on
  any of these, for every service.
- If it ever needs an endpoint WE host for providers to call, that is a new public route
  through Caddy with its own auth and request limits, and a firewall review. None is
  planned.

## Alerts

A failed nightly backup, an erasure failed or unfinished for 15 minutes or a persona create
unfinished for 30 (hourly, `bin/erasurecheck.sh`; the api's sweep erases such a create after
15, so one still there means that sweep is not running; each count is its own query, and
the create count is skipped with a notice until migration 069 has run), a withdrawal from a
purchase that waits for its refund (same check; within the hour, then once a day at 07:00 UTC,
"Withdrawals from a purchase" below), a disk-usage check over 85 % (daily, `bin/diskcheck.sh`) or a
backup refused for lack of free space (`OP_BACKUP_MIN_FREE_GB` in the profile, 20 on
Oracle) is never silent: the unit's `OnFailure=` runs `bin/alert.sh`, which

1. appends a line to `/var/lib/open-persona/alerts/ALERTS`, shown on every SSH login (the
   banner), failed by `bin/preflight.sh` and warned about by `bin/deploy.sh` (at its start
   and again at its end; a warning, never a refusal, since the deploy may be the fix) until
   acknowledged with `bin/alert.sh --ack`;
2. runs `OP_ALERT_CMD` from `alert.env` if the owner set one (a webhook or a mail command;
   examples in `env/alert.env.example`). The marker never depends on it.

**Set a notifier, and prove it.** With `OP_ALERT_CMD` empty an alert never leaves the host:
in December 2026 seven nightly backups and seven disk checks failed in a row unseen, because
nobody logged in and the deploys never looked at the marker. `bin/preflight.sh` (both
runs, so every deploy) warns while no notifier is set, and `bin/alert.sh` says so in the
journal each time. The value may be unquoted, `'...'` or `"..."` (the way `render_env.py`
writes it; `''` and `""` count as not set). After setting it, on the host:

```bash
# on the host, as deploy
/opt/open-persona/repo/deploy/server/bin/alert.sh --test
```

It sends one line marked `TEST` through the notifier, writes nothing to the marker, and
exits non-zero with a plain message when no notifier is set or the command fails. Check
that the line arrived where you expect it.

**Alerts as a Discord message.** `bin/alert_discord.py <Discord user id> "$1"` sends the line
as a direct message from the app's own bot. It reads the bot token from `api.env`, so there
is no second copy, and it runs on the host itself, so it works while the api is down. The
receiver has to share a server with the bot. It exits non-zero when Discord refuses, which
`bin/alert.sh` records in the marker. For the core host only: the voice host has no `api.env`.

**What an alert line says.** `<UTC time> <host> <unit>: systemd unit <unit> failed:
<reason>; see: journalctl -u <unit>`. The reason is the failed run's last error line in the
unit's own prefix, for example `diskcheck: / is 91% full (limit 85%)` or `backup: REFUSED:
3 GB free under /srv/open-persona/backups, need 20 GB`: the checks write their failure lines
with the journal's error priority, and `bin/alert.sh` reads only those, only in the prefix
of the unit that failed (`diskcheck:`, `backup:`, `erasurecheck:`), printable ASCII only and
at most 200 characters. Nothing else from the journal leaves the host: a tool's output or a
traceback could hold a secret or user content. When the journal has no such line (a step
failed without one, `journalctl` is missing or does not answer within 10 seconds), the line
says `no reason in its journal` and the alert is recorded and sent all the same; read the
unit's journal on the host.

**A host provisioned before R9-380 needs the new alert unit.** Only `provision.sh` installs
units, so the host keeps the old `open-persona-alert@.service` (its alerts are still recorded
and sent, but carry no reason) until it is copied again. `bin/preflight.sh` warns while the
installed unit differs from the kit's, so a deploy shows it. Re-run `provision.sh`, or:

```bash
# on the host, as ubuntu
sudo install -m 0644 /opt/open-persona/repo/deploy/server/systemd/open-persona-alert@.service /etc/systemd/system/
sudo systemctl daemon-reload
```

Every failure of a check has a reason: a backup step that fails without its own line (a
missing block volume, the dump, the archive, the off-site copy) is named in fixed words, for
example `backup: FAILED at the database dump (exit 3)`; never the command or its output.

## Backups off the host

A backup on the host's own disk does not survive the disk, and Oracle's volume backups live
in the same account. Ruling D4: **Azure Blob**, provisioned by the Terraform session:

- a container with a **time-based immutability policy** (14 to 30 days), so a compromised
  host cannot delete or overwrite history;
- a **write-only SAS** scoped to that container: the only credential this host holds;
- each night's directory **encrypted with `age`** to a public key before it leaves; the
  decryption key stays OFF the host (the owner's password manager and one offline copy).

Wiring: `/opt/open-persona/env/offsite.env` sets `OFFSITE_CMD`, a command that receives the
night's directory as its argument (for example a script under `/opt/open-persona/bin` that
encrypts and uploads). A failing copy fails the unit and raises an alert. Until it is set
the backup runs locally and logs `off-site copy PENDING` every night. After setup, do one
test restore into a throwaway database (`bin/restore.sh --container ... --db-only`).

## Rolling back

**The move:** there is no Fly to go back to. The rollback is the "restored, not yet public"
volume backup from step 7 plus the untouched backup set on the PC.

**A deploy:** `deploy.sh` tags the api image it replaces as `:previous` and dumps the
database before migrating (`/srv/open-persona/backups/pre-deploy-*.dump`):

```bash
# on the host, as deploy, in /opt/open-persona/repo/deploy/server
docker image tag open-persona/api:previous open-persona/api:current
bin/compose.sh up -d
```

If that deploy ran a migration the old code cannot live with, restore the pre-deploy dump
into an emptied database with `pg_restore` (the same commands `bin/restore.sh` uses) before
starting the old image.

**After a failed deploy, roll back before you deploy again.** The api that failed its checks
may still run; a deploy started on top of it does not move `:previous` (it moves it only when
the running api answers `/healthz`, R9-379) and says so, but roll back first all the same,
so that the next deploy starts from an api that serves.

**With voice running:** migration 073 (`worker_job_types`, R9-347) is one the old api can
live with, but voice cannot live with the old api on top of it. An api from before 073 does
not refresh that table, so within five minutes voice answers every delegated task with its
"could not set it up" line and enqueues nothing, although the old worker would run the job.
When an api rollback goes back past 073 while voice runs code that has R9-347, roll voice
back in the same sitting ('Rolling back voice', below).

**With made holograms:** a persona whose hologram was made (`figure: made` or
`figure: human`) cannot be loaded by code from before them. Never roll the api or voice back past that version once
`PERSONA_API_HOLOGRAM_GENERATION_ENABLED` has been on ('Turning on made holograms', below).
Turning the setting off stops new ones; it does not remove those already stored.

**With shared personas:** once `PERSONA_API_SHARED_PERSONAS_ENABLED` has been on, do not start an
api or voice from before migration 075 on this database. That code takes a member's copy for an
ordinary persona of theirs: it offers chat and calls with it, with everything the person told
their other personas. Stop the api and voice, and close every copy first, while `:current` is
still an image that has 075:

```bash
# on the host, as deploy, in /opt/open-persona/repo/deploy/server
bin/compose.sh run --rm -w /app/packages/api migrate alembic downgrade 074_approval_asked_in
```

Then start the old api and the old voice in the same sitting: a newer one reads columns that are
gone. Who shared with whom is lost by that; what members told their copies stays.

**With held credits for persona pictures:** migration 077 only adds a table, so an older api runs
on this database as it is. An api from before 077 cannot read a waiting request to make a persona's
picture again, and does not give back the credits held for pictures that were being made. Go back
when none is being made, or return to the newer api, which gives those credits back by itself.

**With file versions:** an api from before migration 080 runs on this database as it is. It knows
no versions: its Files list shows every saved version as a file of its own, and a document that was
still waiting for the index stays unsearchable. The stored copy of an edited document is its
newest version.
If you mean to return to the newer api soon, leave the database alone, and the versions are there
again when it is back.

To stay on the older api, take the new tables out first. **The version history is lost by that, for
good:** who changed a file, when, what the change did, and which version is the newest. The saved
files themselves stay. Take a backup and stop the api first, while `:current` is still an image that
has 080:

```bash
# on the host, as deploy, in /opt/open-persona/repo/deploy/server
bin/backup.sh
bin/compose.sh stop api
bin/compose.sh run --rm -w /app/packages/api migrate alembic downgrade 077_connector_received_emails
```

Then start the older api.

**Losing the host:** a new instance, the block volume reattached (or a new one), steps 2 to
6 with the newest off-site nightly backup as `--backup-dir`. A nightly backup carries
`facts.txt`, so `restore.sh` checks the schema shape against that night's own facts.

## Routine operations

| on Fly | here (as deploy, from `/opt/open-persona/repo/deploy/server`) |
|---|---|
| `flyctl ssh console -a open-persona-api` | `bin/compose.sh exec api bash` |
| `flyctl ssh console -C "printenv NAME"` | `bin/compose.sh exec api printenv NAME` (prints a secret: never paste it) |
| `flyctl logs -a open-persona-api` | `bin/compose.sh logs -f api` |
| `flyctl status` | `bin/compose.sh ps` |
| release_command | `bin/compose.sh run --rm migrate` |
| `flyctl secrets set` | edit `/opt/open-persona/env/<service>.env`, then `bin/compose.sh up -d <service>` |
| `fly scale count` | not applicable: one api, by design |

- **Updates:** security updates install by themselves; the host never reboots by itself.
  When `/var/run/reboot-required` exists, reboot in a quiet hour (`sudo reboot`; every
  service has `restart: unless-stopped`, and Docker waits for `/srv`).
- **Disk:** `docker system df` shows what holds the space; the images live under
  containerd's root (`/srv/containerd`), on the same disk as the database. `bin/deploy.sh`
  keeps it in check by itself (R9-379). Before building it measures the free space there
  and under `/srv/open-persona`, takes the smaller, and refuses to build below
  `OP_DEPLOY_MIN_FREE_GB` (default 15, 1 to 4 digits; set it in the environment or in the
  host profile); it refuses as well when `docker info` fails. Short of room it first removes
  the old images and the build cache once and measures again. After a deploy whose api
  answered `/healthz`, and only then, it removes every `open-persona/api` image that is
  neither `:current` nor `:previous` nor used by a container (old tags and the untagged
  builds each deploy leaves behind) and all unused build cache (`docker builder prune -a -f`:
  without `-a` the cache that old images still use stays). The next build is then cold: uv
  downloads every package again, so allow extra time and network for it. On a host that also
  runs the voice kit, `-a` empties its build cache too; its images
  (`open-persona/voice`, `open-persona/livekit`) are never removed. Third-party images
  (postgres, caddy, haproxy) and volumes are never touched; a removal that fails warns and
  the deploy still succeeds. **When the guard refuses**, nothing was built or restarted and
  the old containers still serve: see what is left with `docker system df -v` and
  `sudo du -xsh /srv/*` (old pre-deploy dumps under `/srv/open-persona/backups` add up too),
  free it, and deploy again. Lower the threshold for one run
  (`OP_DEPLOY_MIN_FREE_GB=10 bin/deploy.sh`) only when you know the build fits: a full disk
  stops Postgres. **On the voice host** `bin/deploy_voice.sh` does the same (R9-382), for
  `open-persona/voice` and `open-persona/livekit` only, once both answer; everything there is
  on the one OS disk.
- **A new release:** `git -C /opt/open-persona/repo pull`, then `bin/deploy.sh`.
- **Debugging the api process:** the api marks itself non-dumpable at start (R9-258,
  D-ORCH-11-18-g), so the built-in MCP servers, which run as the same uid, cannot read
  its `/proc/<pid>/environ`. The cost: no core dumps, and `py-spy dump`, `gdb -p` or
  `strace -p` as the api's uid are refused. Use the logs. Only a deliberate root session
  on the host (with `CAP_SYS_PTRACE`) can still attach. A shell opened with
  `bin/compose.sh exec api` holds every api secret in its own environment and is not
  hardened, and the built-in MCP servers run as the same uid. So open it with a cleared
  env, `bin/compose.sh exec api env -i HOME=/tmp PATH=/opt/venv/bin:/usr/bin:/bin bash`
  (add only the one variable you need with `NAME=value`), or keep it short.

## The Claude connector

Lets a page on claude.ai use a persona through `https://api.openpersonas.si/mcp`. Off until
`PERSONA_API_MCP_SERVER_ENABLED=true` in `api.env`; the address answers 404 while it is off.

First, in the Clerk dashboard, on the production instance, under OAuth applications (the owner
does this):

1. Turn on **Publish CIMD support**, so Claude can introduce itself without open registration.
2. Turn on **Include Audience**. Without it a token does not say which server it is for, and
   every sign-in ends in a 401.
3. Set access tokens to **JWT**.

Claude's callback address, where Clerk asks for one: `https://claude.ai/api/mcp/auth_callback`.

Then set the flag, check that the three `PERSONA_API_MCP_SERVER_*` addresses in `api.env` are
right, and restart the api. It refuses to start when one is missing. Check from outside:

```bash
# on the PC
curl -s https://api.openpersonas.si/.well-known/oauth-protected-resource/mcp
curl -si -X POST https://api.openpersonas.si/mcp | grep -i -e '^HTTP' -e www-authenticate
```

The first names the server address and the Clerk issuer. The second is a 401 with
`resource_metadata`. Claude calls from 160.79.104.0/21, so no firewall rule may block that range.
In Claude, add a custom connector with the address `https://api.openpersonas.si/mcp`.

To turn it off, set the flag to false and restart. An access token works until it expires (up to
a day), also after the person takes the access back in Clerk, so the flag is the fast way to stop
everyone.

## Shared personas

An owner shares a persona with named people through a one-time link. Each of them uses it from
Claude with their own account and has a copy with memories of their own. Off until
`PERSONA_API_SHARED_PERSONAS_ENABLED=true` in `api.env`; while it is off, nobody can share, join
or talk to a shared persona, and somebody who never shared sees nothing of it.

1. Turn on the Claude connector first (above): it is the only place a member can use the persona.
2. Migrate to 075 or later, and deploy the api, the voice service and the web app of the same
   release. The voice service reads a column that 075 adds, so migrate before it restarts.
3. Set the flag and restart the api. The web app shows sharing as soon as the api answers.

With it on, everyone who uses the connector, also with their own personas, must once have answered
the web app's question about sensitive information. Someone who never did reads that in Claude.

What an owner changes or takes out reaches a member's copy with that member's next turn. For someone
who does not write, the worker looks at every copy about once an hour and empties one that is behind;
their next turn fills it again. Until then the older text stays in the copy's `personas.yaml` and in
its `identity`, `self_facts` and `worldview` rows in `memory_chunks`. No route and no tool returns it;
someone with access to the database can read it, and a backup keeps it as long as the backup lasts.
A line `shared copy not checked` in the log names a membership the worker could not check. With
sharing switched off, or no worker running, copies are not looked at.

What the owner cannot see, they cannot see in Open Personas: no route returns a member's chats,
memories, counts or last use to them. We cannot promise it for a page someone made in Claude. A
page that calls the connector gets what its visitor types and what the persona answers, and
whoever made the page decides what it does with that. The web app says so to both sides.

To turn it off, set the flag to false and restart: members can no longer use shared personas, and
nothing is deleted. Members still find theirs on the Personas page, to read and delete what they
told it and to leave; an owner still sees who joined and can remove people and stop sharing.
Memberships work again when it is turned back on. To end one for good, the owner removes the
person or stops sharing.

Going back below 075 closes every copy: members keep what they told it, and who shared with whom
is lost. A copy then shows in its member's list, with its name and the role "No longer shared".

## The limit for background work

Routines, memory, event watches and personas that speak first may use half of a plan's monthly
credits, then they pause until the person's next month. Off until
`PERSONA_BACKGROUND_LIMIT_ENABLED=true` in `api.env`; it needs migration 076.

Turn it on at the 1st of a month, or people who already used more are paused without a warning
first. Set it and restart the api. Each person then sees the limit under Usage in Settings and can
lift it there.

To turn it off, set it to false and restart. New background work runs again at once. Work that
already waits keeps its time, which is within nine hours after that person's month turned.

## Finding memories in many languages

Memories are found by a small model that knows English. A second one knows many languages. It
costs nothing for each message. Each memory gets a second vector beside the first, so nothing is
replaced and nobody has to wait. The setting is `PERSONA_MEMORY_MANY_LANGUAGES` in `common.env`,
which the api reads and with it the worker and the connectors, since they are one process. It needs
migration 083, which a deploy runs.

**What it takes:** 280 MB on disk and about 600 MB more memory in the api. On this server a
question takes about 30 ms, and a memory about 1 second for each 350 words. No message waits for
that: a memory is saved as before, and one thread of low priority in the api gives it its second
vector a moment later. The same thread does everything from before the switch and whatever was saved
while the model was missing, the newest first, and rests as long as it works. There is nothing to
start by hand. Until a new memory has its vector, usually a few seconds, it comes last in a search:
up to three of the last ten minutes may wait like that. With more of them, or an older one, that
persona is searched in English until they are done.

1. Look at the memory of the machine: `free -m` should show 1,500 or more under `available`.
   Then get the file, and see that it says "can use it". The app never
   downloads it, and says so in its log when it is missing.

   ```bash
   # on the host, as deploy
   docker exec open-persona-api python -m persona.stores.many_languages
   docker exec open-persona-api env OMP_NUM_THREADS=1 python -m persona.stores.many_languages --check
   ```

   The check loads the model beside the app for a moment, so leave it out below 1,500 MB, or when
   `docker stats --no-stream open-persona-api` shows more than 3 GB of its 4. Repeat the check after
   a deploy that brings a new onnxruntime: CI sees only its own machine.
2. Set `PERSONA_MEMORY_MANY_LANGUAGES=write` and run `bin/compose.sh up -d --no-build --no-deps api`.
   Searches are as before, and the api begins to fill in.
3. See how many still wait. 1,000 memories take 20 to 60 minutes. Go on at 0:

   ```bash
   # on the host, as deploy, in /opt/open-persona/repo/deploy/server
   bin/compose.sh exec -T postgres psql -U persona -d persona -Atc \
     "SELECT count(*) FROM memory_chunks WHERE embedding_wide IS NULL"
   ```

4. Set `search` and restart as in step 2.

From then on the hourly `bin/erasurecheck.sh` counts the memories that have waited for an hour and
raises an alert. While a persona has one, its searches stay in English. How often that happened is in
the api's log once an hour, when it happened at all: "12 of 340 memory searches in the last hour
were English ones". A few in a busy hour are normal. Two reasons for an alert are likely. The
file is gone: the api's log says "many-language vectors wait", with the command from step 1. Or one
memory cannot be done: the log says "a memory got no many-language vector", the others go on, and it
is tried again every hour.

**Voice stays `off`** until its processor fits. It runs on its own amd64 host, and the numbers of this
model depend on the processor: against one arm64 machine, the same sentence came out 0.01 away on
one amd64 machine and up to 0.10 on another, where different sentences are about 0.2 apart. The
kept numbers come from the core host (Neoverse-N1), so another arm64 machine may be refused too. Calls go on finding memories
in English, and the api gives what a call said its second vector. To see whether a host fits, get
the file into the model folder of the voice container and check it there:

```bash
# on the host that voice runs on
docker exec <the voice container> python -m persona.stores.many_languages
docker exec <the voice container> python -m persona.stores.many_languages --check
```

Only when that says "can use it" may voice have the setting `search`. Set by mistake it does no
harm: the app compares three kept sentences when it loads the model, says once in its log that this
processor computes other numbers, and searches in English.

**To go back:** set `off` and restart. The first vectors were kept all along. Memories saved while
it is off have no second vector, so before going forward again start at step 2.

**A rollback to an older version** needs nothing: it does not know the second vector, and the
database can stay as it is.

## Withdrawals from a purchase

On the Billing page a person can withdraw from a credit pack or a plan they paid for in the last
14 days. The app stores the request and what is refunded, takes the refunded credits off the
balance, and emails a confirmation when the email channel is configured. **You make the refund at
Stripe, within 14 days of the request.** Off until `PERSONA_WITHDRAWALS_ENABLED=true` in
`api.env`; it needs migration 082, billing switched on, and an alert command (above), since the
alert is how you hear of a request.

The confirmation email needs a sender that is confirmed at Postmark: confirm the domain there (its
DKIM and Return-Path records in the DNS), then set `PERSONA_CONNECTORS_EMAIL_FROM_ADDRESS` in
`api.env` and run `bin/compose.sh up -d --no-build --no-deps api` (a plain restart does not read the
file again). Take a mailbox somebody reads: an answer to the confirmation goes there, not to a
persona. Mail written from that address to a persona counts as our own and is dropped. Until the
address is set, the page says that no email could be sent.

List what waits, the withdrawals of erased accounts included:

```bash
# on the host, as deploy, in /opt/open-persona/repo/deploy/server
bin/compose.sh exec -T postgres psql -U persona -d persona -x -c "
  SELECT purchase_id, kind, product, billing_key, refund_cents, requested_at
    FROM purchase_withdrawals WHERE refunded_at IS NULL
  UNION ALL
  SELECT source_id, 'erased account', '', billing_key, cost_cents, occurred_at
    FROM retained_billing_records WHERE reason = 'withdrawal_open'
  ORDER BY requested_at"
```

For each one, at Stripe:

1. Find the payment (`pi_...`) or the invoice (`in_...`) of `billing_key` and refund
   `refund_cents` (US cents) of it. It is worked out from the list price: when the payment
   included tax or a discount, refund the same share of what was really paid. Zero means there
   is nothing to refund.
2. For a plan, also cancel the subscription at once, without a proration of its own.

Then say so, with the `purchase_id`; the person sees the date on the Billing page, and the daily
reminder stops:

```bash
# on the host, as deploy, in /opt/open-persona/repo/deploy/server
bin/compose.sh exec -T postgres psql -U persona -d persona -c "
  UPDATE purchase_withdrawals SET refunded_at = now() WHERE purchase_id = 'THE_ID'"
# for an erased account:
bin/compose.sh exec -T postgres psql -U persona -d persona -c "
  UPDATE retained_billing_records SET reason = 'withdrawal_refunded'
    WHERE source_table = 'purchase_withdrawals' AND source_id = 'THE_ID'"
```

To turn it off, set it to false and restart. Stored requests stay, and still need their refund.

## Sizing and the host profile

`hosts/oracle.env` holds every size: the memory budget (12 GB with 3.5 GB kept free of
container limits), postgres (3 GB limit, never swapping, 1 GB shared buffers, 60
connections), the api (4 GB: the resident models take about 2 to 2.5 GB) and Caddy. The
owner's other work is assumed idle (2026-11-07). If it starts using real memory or CPU,
raise `OP_HOST_RESERVED_GB` and lower the limits until the kit's budget test passes, then
`bin/deploy.sh --skip-build`. The api stays one uvicorn process, always.

Expect chat latency to be the model provider's plus about 0.2 to 0.4 s of local inference
(embedding, the crisis check and reranking) on the two Ampere cores. If that hurts,
`PERSONA_RECALL_RERANK_ENABLED` is the first lever.

## Phase B: the voice host

Voice and LiveKit run on an Azure VM (task T13; the requirements are
`deploy/azure-voice/REQUIREMENTS.md`): a **Spot** Standard_D4as_v5, x86_64, Ubuntu 24.04, in
belgiumcentral, with a static public IPv4 that survives an eviction. Its profile is
`hosts/azure.env` (role `voice`): `bin/compose.sh` there runs `docker-compose.voice.yml`
(voice, livekit, its own Caddy), `bin/deploy_voice.sh` deploys it and
`bin/preflight_voice.sh` checks it. `bin/deploy.sh` and `bin/preflight.sh` refuse to run there,
and the voice scripts refuse to run on the core.

Voice reads and writes the core's Postgres directly (D-V1-4), so the two hosts are joined
(ruling D6):

- a **WireGuard** tunnel, interface `opvoice`: the Oracle end `10.213.0.1` listens on UDP
  51820, admitted by ufw and the OCI security list from the VM's IPv4 only; the VM end
  `10.213.0.2` dials it and keeps it alive every 25 s, and opens no inbound port. Each host
  makes its own key (`bin/voicelink.sh keygen`); only public keys travel. Docker starts after
  the tunnel at every boot. On the core, traffic arriving on the tunnel reaches pglink's
  container port and no other container (`bin/container_firewall.sh`, DOCKER-USER).
- **`pglink`** (`docker-compose.yml`, compose profile `voicelink`, on only where the host has
  opted in with `/etc/open-persona/voicelink`, step O3): HAProxy as a plain TCP forwarder to `postgres:5432`, published on
  `10.213.0.1:6432` and nowhere else, admitting only `10.213.0.2` (`pglink.cfg`). Postgres
  itself stays unpublished on its internal network. A compose service rather than a host
  unit, because no host process can reach Postgres without publishing it.
- **`persona_voice`** (`sql/voice_role.sql`, applied by `bin/restore.sh --roles-only`): a
  login role, a member of `persona_app` with INHERIT, no superuser, NOBYPASSRLS, at most
  `OP_VOICE_DB_CONNECTION_LIMIT` (25) connections. Every RLS policy is written without a
  `TO` clause, so each applies to it exactly as to `persona_app` (restore.sh checks that, and
  that it sees 0 personas with no user set). Not an alembic migration: migrations run in CI,
  development and the community edition, where no voice host exists, and a role's password
  is a host secret no migration may carry. Its password is generated on the core and copied
  once to the VM; it rotates without touching `persona_app`'s.

**Deploy order: the core first, then voice.** `bin/deploy_voice.sh` reads the core's schema
revision through the tunnel and refuses a checkout whose head the core has not reached.

**A Spot eviction is a normal restart.** Azure deallocates the VM and a Logic App starts it
again: `wg-quick@opvoice`, then Docker, then voice, livekit and Caddy come back by
themselves (`restart: unless-stopped`). Calls in progress are dropped, as in any reboot. The
public IPv4 is static, so DNS, LiveKit's advertised address and the core's ufw rule hold.
After one, `bin/preflight_voice.sh` on the VM says whether everything came back.

**The link is opt-in on the core, per host.** The tracked profile never turns pglink on, so a
`git pull` cannot make the core depend on the tunnel: until the host-local file
`/etc/open-persona/voicelink` holds the word `enabled` (step O3), `bin/deploy.sh`,
`bin/preflight.sh` and their health checks run exactly as before the voice host, start no
pglink and check nothing about the link. Once enabled, `bin/deploy.sh` stops before building
when the tunnel is down and says so; a core-only deploy for that one run is
`OP_VOICELINK=0 bin/deploy.sh`. To turn the link off for good:

```bash
# on the host (Oracle), as ubuntu, in /opt/open-persona/repo/deploy/server
sudo rm /etc/open-persona/voicelink
sudo -u deploy bin/compose.sh --profile voicelink rm -sf pglink
```

### Who does what

| who | where | what |
|---|---|---|
| orchestrator | Oracle, as ubuntu (sudo) and deploy | WireGuard, pglink, `persona_voice`, the api's voice URL |
| infra session | the Azure VM, as its admin user (sudo) and deploy | provision, WireGuard, the env files, deploy, acceptance |
| owner | OCI console, Namecheap, Vercel, the PC | the security list rule, DNS, `NEXT_PUBLIC_VOICE_BASE_URL`, the env files' owner values |

The infra session hands back: **the VM's public IPv4**, **its WireGuard public key** (step V3)
and **the admin CIDRs** for SSH. The orchestrator hands over: **the Oracle host's public IPv4**
and **its WireGuard public key** (step O1). The admin user is assumed to be `azureuser`
(`OP_SSH_ALLOW_USERS` in `hosts/azure.env`); another name means changing that line first.

### The Oracle side (orchestrator)

```bash
# on the host (Oracle), as deploy, in /opt/open-persona/repo/deploy/server
git -C /opt/open-persona/repo pull            # a checkout with this kit
```

**O1. The key pair.** Prints the Oracle public key for the infra session:

```bash
# on the host (Oracle), as ubuntu, in /opt/open-persona/repo/deploy/server
sudo bin/voicelink.sh keygen
```

**O2. The OCI security list (owner, console).** Networking > Virtual cloud networks > the
instance's VCN > its subnet's security list > Add ingress rule: stateful, source
`<VM IPv4>/32`, IP protocol UDP, destination port 51820. Nothing else changes there; 5432
and 6432 are never opened.

**O3. The tunnel**, once the infra session has handed back the VM's IPv4 and public key. It
writes `/etc/wireguard/opvoice.conf`, adds the ufw rule for that one address, enables
`wg-quick@opvoice` and orders Docker after it:

```bash
# on the host (Oracle), as ubuntu, in /opt/open-persona/repo/deploy/server
sudo bin/voicelink.sh up --peer-public-key <VM public key> --peer-ipv4 <VM IPv4>
echo enabled | sudo tee /etc/open-persona/voicelink   # the opt-in: pglink from the next deploy
```

The opt-in is a host-local file, outside the checkout, so no pull can set or clear it. From
here `bin/deploy.sh` expects the tunnel and persona_voice's password: do O4 and O5 in the
same sitting (preflight names the missing piece if not).

**O4. The role.** The host's `postgres.env` predates the voice password: add its token, have
it generated, then apply the role (it touches no data). The changed `postgres.env` makes the
next `up` recreate postgres, a few seconds, inside the deploy of O5.

```bash
# on the host (Oracle), as deploy, in /opt/open-persona/repo/deploy/server
printf '%s\n' 'PERSONA_VOICE_DB_PASSWORD=__GEN_VOICE_DB_PASSWORD__' >> /opt/open-persona/env/postgres.env
bin/fill_generated.sh                 # generates VOICE_DB_PASSWORD, prints names only
bin/restore.sh --roles-only           # persona_voice; ends "persona_voice check passed"
```

**O5. pglink**, with the core deployed at the commit the voice host will run (the migrations
run first, as always):

```bash
# on the host (Oracle), as deploy, in /opt/open-persona/repo/deploy/server
bin/deploy.sh                         # starts pglink with the rest
bin/voicelink.sh check                # the handshake passes once the VM has run V4
bin/preflight.sh                      # the tunnel, 51820/udp from one address, pglink, persona_voice
```

**O6. The api's voice URL**, after V7 passes:

```bash
# on the host (Oracle), as deploy, in /opt/open-persona/repo/deploy/server
sed -i "s|^PERSONA_VOICE_SERVICE_URL=.*|PERSONA_VOICE_SERVICE_URL='https://voice.openpersonas.si'|" /opt/open-persona/env/api.env
bin/compose.sh up -d api
```

### The voice VM side (infra session)

**V1. The code and the host.** `--ssh-from` takes the admin CIDRs (comma separated); it is
recorded in `/etc/open-persona/ssh-from` and refused if the running SSH session comes from
outside it, or cannot be placed (sudo drops `SSH_CLIENT`, so `who -m` and the established
SSH peers are read instead). From the serial console, with no SSH session, add `--console`. Check `ssh deploy@<VM IPv4>` from a second terminal before closing the first.

```bash
# on the host (the voice VM), as azureuser
sudo git clone https://github.com/<owner>/<repo>.git /opt/open-persona/repo
sudo /opt/open-persona/repo/deploy/server/bin/provision.sh --profile azure \
     --public-ipv4 <VM IPv4> --ssh-from <admin CIDRs>
```

**V2.** If provision says a reboot is required, reboot now.

**V3. The key pair.** Prints the VM's public key for the orchestrator:

```bash
# on the host (the voice VM), as azureuser, in /opt/open-persona/repo/deploy/server
sudo bin/voicelink.sh keygen
```

**V4. The tunnel**, once the orchestrator has handed over the Oracle IPv4 and public key:

```bash
# on the host (the voice VM), as azureuser, in /opt/open-persona/repo/deploy/server
sudo bin/voicelink.sh up --peer-public-key <Oracle public key> --peer-ipv4 <Oracle IPv4>
```

**V5. The env files.** On the owner's PC, into a directory of its own (not the core's):

```bash
# on the PC, in the repo
uv run python -I deploy/server/render_env.py --dotenv .env --host voice --out ~/op-env-voice
```

Fill in `PERSONA_VOICE_JWT_PUBLIC_KEY` (the production Clerk PEM, the same as the api's),
`ACME_EMAIL`, every `__GITHUB_PRODUCTION__` and `__MISSING_FROM_DOTENV__` as in step 4, and
check `PERSONA_STT_PROVIDER=gladia` and `PERSONA_TTS_PROVIDER=elevenlabs` with their keys in
`common.env`. Then copy them, and copy persona_voice's password from the core's store into
the VM's, through a pipe that never shows it:

```bash
# on the PC
scp ~/op-env-voice/*.env deploy@<VM IPv4>:/opt/open-persona/env/
ssh deploy@<Oracle IPv4> "grep '^VOICE_DB_PASSWORD=' /opt/open-persona/env/.generated" \
  | ssh deploy@<VM IPv4> 'umask 077; cat >> /opt/open-persona/env/.generated'
```

```bash
# on the host (the voice VM), as deploy, in /opt/open-persona/repo/deploy/server
bin/fill_generated.sh                 # reuses VOICE_DB_PASSWORD; makes the LiveKit pair and NODE_IP
bin/preflight_voice.sh --env-only     # persona_voice through the tunnel, the LiveKit pair agrees
```

Put `/opt/open-persona/env` in the owner's password manager; delete `~/op-env-voice`.

**V6. DNS (owner, Namecheap).** A records, TTL 5 min, to the VM's IPv4, never a CNAME:

```
voice.openpersonas.si      A  <VM IPv4>
livekit.openpersonas.si    A  <VM IPv4>
```

**V7. Deploy**, outside call hours, after the core's O5:

```bash
# on the host (the voice VM), as deploy, in /opt/open-persona/repo/deploy/server
bin/deploy_voice.sh
bin/voicelink.sh check                # A6 and A6b from inside the voice container
bin/preflight_voice.sh
```

The first build takes a while (CPU torch); the first boot downloads the models (up to 300 s
before voice answers). Caddy starts on STAGING certificates; when both names have one:

```bash
# on the host (the voice VM), as deploy, in /opt/open-persona/repo/deploy/server
sed -i 's|^ACME_CA=.*|ACME_CA=https://acme-v02.api.letsencrypt.org/directory|' /opt/open-persona/env/caddy.env
bin/compose.sh up -d --force-recreate caddy
```

Then O6 on the core, and the owner sets `NEXT_PUBLIC_VOICE_BASE_URL=https://voice.openpersonas.si`
on Vercel.

### Acceptance (REQUIREMENTS.md section 12)

On the VM, as deploy, in `/opt/open-persona/repo/deploy/server`, unless it says otherwise.

| # | command | pass |
|---|---|---|
| A1 | `uname -m; lsb_release -ds; nproc; free -g` | `x86_64`, Ubuntu 24.04, 4, about 16 |
| A2 | from an outside host: `nc -vz -w3 <VM IPv4> 80; nc -vz -w3 <VM IPv4> 443; nc -vz -w3 <VM IPv4> 7881; nc -vzu -w3 <VM IPv4> 7882` | open (7882 never answers; A8 is the UDP check) |
| A3 | from an outside, non-admin address: `for p in 22 7880 8001 2375 5432 51820; do nc -vz -w3 <VM IPv4> $p; done` | all refused or timed out |
| A4 | `curl -sS -o /dev/null -w '%{http_code}\n' https://voice.openpersonas.si/v1/voices; curl -sS -o /dev/null -w '%{http_code}\n' https://livekit.openpersonas.si/; echo \| openssl s_client -connect voice.openpersonas.si:443 -servername voice.openpersonas.si 2>/dev/null \| openssl x509 -noout -issuer` | `401`, `200`, a Let's Encrypt production issuer |
| A5 | `sudo ss -ulpn \| grep 7882; sudo ss -ltnp \| grep -E ':(7880\|7881\|8001) '; sudo ufw status verbose` | listening; 8001 on 127.0.0.1; ufw allows 22 (admin CIDRs only), 80, 443, 7881/tcp, 7882/udp and nothing else |
| A6 | `sudo wg show opvoice; bin/voicelink.sh check` here and on Oracle; from an outside host `nc -vz -w3 <Oracle IPv4> 6432` | handshake under 2 minutes; the median of 20 `SELECT 1` recorded (single digit ms hoped for; Brussels to Frankfurt is not measured yet); 6432 not reachable on Oracle's public address |
| A6b | `bin/voicelink.sh check` (the line `role persona_voice: ...`) | `rolsuper=False rolbypassrls=False member_of_persona_app=True`; then a call reads and writes (A9) |
| A7 | `bin/compose.sh logs livekit \| grep -m1 'advertising node_ip'` | the VM's public IPv4 |
| A8 | a real call in Chrome with `chrome://webrtc-internals` | the selected pair's remote candidate is the VM IPv4, port 7882, udp |
| A9 | during A8 | the persona greets and answers (the agent's hairpin to its own public address works) |
| A10 | `sudo ufw deny 7882/udp`, call again, then `sudo ufw delete deny 7882/udp` | the pair is tcp 7881 and audio still flows |
| A11 | one call of at least five turns; `bin/compose.sh logs voice` for first audio per turn; `vmstat 1` during it | P50 at or under 800 ms, P95 at or under 1.5 s, no 20 s stall, `st` near 0 |
| A12 | N_CALLS (5) calls at once, each measured as A11 | each within budget; CPU and memory at peak recorded |
| A13 | from the checkout, with the provider keys loaded from the env files (never echoed): `uv run pytest -m external packages/voice/tests/external/test_real_provider_smoke.py`; then the VAD threshold by ear | gates 1, 3 and 4 pass; the owner signs off the threshold (R9-265) |
| A14 | `sudo rm -rf /srv/open-persona/voice/hf && bin/compose.sh restart voice`, then `bin/compose.sh ps voice` | healthy within 300 s |
| A15 | `sudo reboot` (or, by the infra session, a simulated Spot eviction); then `bin/preflight_voice.sh` and `bin/compose.sh ps` | the tunnel, voice, livekit and caddy back with no manual step; A4 and A8 pass again |
| A16 | `bin/compose.sh exec voice curl -sS -m 3 http://169.254.169.254/`; `bin/compose.sh exec voice curl -sS -m 3 http://168.63.129.16/` | both fail (preflight_voice checks them too; `bin/container_firewall.sh` drops the WireServer's 80 and 32526, DNS on 53 stays) |
| A17 | after A8: `bin/compose.sh logs caddy 2>&1 \| grep -ciE 'access_token\|authorization'` | `0` |

### Turning on made holograms

The first deploy of the version that can make holograms keeps
`PERSONA_API_HOLOGRAM_GENERATION_ENABLED=false` in `api.env`, because older code refuses a
persona that has one, and that persona then cannot be opened at all. With it off nothing
makes one: not a create, not the button (503), not a job that was already queued.

Set it to `true` and run `bin/compose.sh up -d api` only when both are true:

1. The voice service runs this version or a later one, and so does every other service that
   loads personas (connectors).
2. The images a rollback would start have it too: `open-persona/api:previous` on the core
   and `open-persona/voice:previous` on the voice VM. That is so after a second deploy of
   each.

`PERSONA_API_HOLOGRAM_DAILY_LIMIT` (default 20 per user and UTC day) bounds what they cost,
above all once `PERSONA_HOLOGRAM_MODEL` names a paid model.

### Rolling back voice

`bin/deploy_voice.sh` tags the images it replaces as `:previous`, each only when its service
answers, so after a failed deploy `:previous` is still the last good image:

```bash
# on the host (the voice VM), as deploy, in /opt/open-persona/repo/deploy/server
docker image tag open-persona/voice:previous open-persona/voice:current
docker image tag open-persona/livekit:previous open-persona/livekit:current
bin/compose.sh up -d
```

Voice never migrates the database, so a voice rollback needs nothing on the core. To take
voice away entirely, empty `PERSONA_VOICE_SERVICE_URL` on the core (the api answers its voice
routes with a clean 503), `bin/compose.sh down` on the VM, and turn the link off on the core
(above).

### Rotating the voice link's secrets

- **persona_voice's password:** on the core, delete the `VOICE_DB_PASSWORD=` line from
  `/opt/open-persona/env/.generated`, put the token back in `postgres.env`
  (`PERSONA_VOICE_DB_PASSWORD=__GEN_VOICE_DB_PASSWORD__`), `bin/fill_generated.sh`,
  `bin/restore.sh --roles-only`; on the VM the same two edits for `.generated` and
  `voice.env`'s DSN (`__GEN_VOICE_DB_PASSWORD__`), the copy pipe of V5,
  `bin/fill_generated.sh`, `bin/compose.sh up -d voice`.
- **A WireGuard key:** on that host `sudo rm /etc/wireguard/opvoice.key`, `keygen`, then `up`
  on BOTH hosts with the new public key.
- **The VM's address** (a new VM): O2 and O3 again with the new address; `up` replaces the
  old ufw rule.

### Before the first voice deploy

The R9-265 VAD threshold check (A13). Voice is done when the R9-216 call (A11) meets the
800 ms P50 budget on this host.

## Later: CI/CD and images

`.github/workflows/deploy.yml` still targets Fly and is manual-only. `images.yml` already
builds and smoke-tests the api image for amd64 and arm64 on every relevant pull request,
pushing nothing. The follow-up after go-live (ruling D2):

- **Images:** the repository is public, so GHCR storage and pulls of public images cost
  nothing. Build once in Actions, push by digest, and `bin/compose.sh pull` on the host
  instead of building on its two cores.
- **Deploys:** `workflow_dispatch` from `main` only, `environment: production`, the same
  fork and branch gates `scripts/check_deploy_wiring.py` enforces. Job 1 is the existing
  `validate-model-chains`. Job 2 holds three Production secrets, `ORACLE_SSH_KEY` (a
  dedicated ed25519 key), `ORACLE_KNOWN_HOSTS` (the host's pinned key) and `ORACLE_HOST`, and
  runs `ssh deploy@$ORACLE_HOST <commit sha>` with the seven settings on stdin. On the host
  that key's line is `command="/opt/open-persona/bin/ci-deploy",restrict ssh-ed25519 ...`:
  the key can run exactly one script, which validates the SHA, checks it out, writes the
  seven settings (each checked against a strict per-name pattern) and runs `deploy.sh`.
