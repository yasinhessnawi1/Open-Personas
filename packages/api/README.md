# persona-api

> The hosted FastAPI service for Open Personas. REST and SSE over the typed memory runtime.

`persona-api` is **layer 2** of the [Open Personas](../../README.md) stack: the
HTTP composition root that exposes [`persona-core`](../core/README.md) and
[`persona-runtime`](../runtime/README.md) over a REST plus Server Sent Events
surface. It owns transport, persistence, auth, and the per edition commercial
seams. It sits between [`persona-web`](../web/README.md), the browser client, and
the in process runtime.

---

## What it is and where it fits

![The whole system with the hosted service in the middle: the background worker and the chat connectors run inside it, the voice service hands work to it, and one Postgres database sits underneath.](https://raw.githubusercontent.com/yasinhessnawi1/Open-Personas-ai/main/assets/readme/diagrams/whole-system.png)

*The service is the only network facing process in the text stack; the worker and the six chat transports run inside it, on one database.*

The API is the only network facing process in the text stack. It owns everything
the runtime deliberately does not: HTTP transport, persistence, request ownership,
credits, the agentic run event bus, the code execution sandbox pool, and produced
file storage. The runtime is composed *inside* the API
(`services/runtime_factory.py`), so every request is conditioned on the caller's
persona and typed memory before it ever reaches a model.

It ships in **two editions**, selected by a single `PERSONA_EDITION` switch:

- **community** (the default). Local, single user, **zero infra**. SQLite plus a
  local Chroma directory, **no auth wall, no credits, no Postgres, no Docker**. A
  fixed local owner is seeded at boot, and the whole product runs from one model
  API key.
- **cloud**. The owner's commercial hosting: Clerk JWT auth, multi tenant Postgres
  and pgvector with Row Level Security, and metered credits.

The edition is a seam, not scattered flags. `OwnerResolver` (who owns this
request), `CreditsPolicy` (is it metered), and the relational and vector backend
are chosen once at the app factory. Every call site downstream consumes the
selected interface, so `owner_id`, RLS scoping, and ownership pre-flights are
identical across editions. Community just feeds them a constant.

## Features

- **Persona CRUD** with a full YAML round trip. Creating a persona also
  auto generates a demographically safe avatar (free, fail soft) and auto picks a
  fitting voice.
- **Streaming chat.** SSE streamed conversations with visible identity, tool call
  events, per turn tier badges, and file and image attachments.
- **Agentic runs.** Create, SSE stream, cancel, and reply to ask user prompts over
  an in process event bus (catch up plus reconcile on drop).
- **Documents and uploads.** Ingestion of txt, md, code, csv, docx, xlsx, and pdf,
  plus image upload for vision (Pillow downscale, EXIF strip).
- **Files with versions.** Every file a persona makes or a user uploads has a stable
  id and append only versions (source, actor, operations). Edits and rollbacks, by
  the user through the routes or by the persona through its file tools, run in the
  document worker pool, compare and set on the head, and publish one `file.version`
  event on the user's live channel.
- **Image generation.** Pre deduct credits plus a per user advisory lock cap;
  artifacts are served back through the API.
- **Tools and MCP.** Toolbox introspection, bring your own MCP servers with
  credentials encrypted at rest (Fernet), a per tenant image MCP runtime (cloud
  only: a Fly Machine per tenant with the user's secret injected, isolated, behind
  `PERSONA_ALLOW_PER_TENANT_MCP`), and code execution via the E2B Code Interpreter
  sandbox (lazy imported, absent without a key).
- **Credits and usage.** Balance plus per turn usage (`/me`), pre deduct and refund
  in cloud, an unlimited no-op in community. The wallet also reports the plan, its
  renewal date and payment status, and the live credit packs with their expiry.
- **Billing** (`/v1/billing`, cloud plus flag plus key only, else the whole surface
  404s). The plan and pack catalog the web renders from, Stripe Checkout and
  billing portal sessions, and the webhook that grants credits. Pro auto top up is
  armed through `/v1/me/billing/auto-topup` and enforced by the same eligibility
  rule the charge engine applies.
- **Safety guard.** A community or no-auth process refuses to start on a non
  loopback bind unless `PERSONA_ALLOW_PUBLIC_NOAUTH=1` is set, so an open
  unauthenticated instance can't quietly burn the operator's model keys.
- **Durable jobs and the worker service.** A Postgres backed job queue
  (`SELECT … FOR UPDATE SKIP LOCKED`, claim then commit) and a separate long lived
  **worker** process (`persona_api.jobs`) for background work that has to survive a
  restart, run while nobody is connected, and resume after a crash: lease and
  heartbeat crash resume, retry, backoff, dead letter, claim time fairness caps,
  terminal job archival, graceful drain. Delivery is at least once with idempotent
  by contract handlers. Avatar generation is the first tenant (the default path
  whenever the worker runs; `PERSONA_API_AVATAR_INLINE_ONLY` opts a deployment back to
  the in request path), knowledge graph **synthesis** the second, and the
  episodic **sleep time engine** the third (gists plus graph candidates, kill switch
  `PERSONA_EPISODIC_ENGINE_ENABLED`, summarizer tier
  `PERSONA_API_EPISODIC_SUMMARY_TIER`, cadence via `PERSONA_EPISODIC_*`).
- **Knowledge graph write paths.** The graph fills two ways. A model callable
  `record_user_fact` tool (on by default) lets a persona record an explicit durable
  fact mid conversation in one fast inline write. And a durable **synthesis** job,
  enqueued off the critical path at interaction boundaries (turn end, completed
  agentic run), distils the emergent understanding into the graph with provenance.
  Grounded extraction is measured and gated on the wired model tier, and self harm
  method or means are rejected before any write.
- **Scheduling, the clock.** A durable, RLS scoped `schedules` table (RRULE class
  recurrence or a one time future, with the user's timezone on the row) and a single
  leader **scheduler tick** hosted in the worker (`persona_api.schedules`). The tick
  takes leadership via a Postgres advisory lock, claims due schedules, and
  materialises each into an A0 job keyed by `schedule_id + fire_time`, so a double
  tick, a leader handover, or a crash rerun still fires exactly once. Next fire
  computation is DST correct (the user's 7am survives both transitions), the missed
  fire policy (`fire-late-once` within a grace window, or `skip-and-note`) never
  burst replays, and every mutation emits one `AuditEvent`. Scheduler knobs are
  `PERSONA_SCHEDULER_*` env vars. One store, three verbs: the calendar reads computed
  occurrences, edits go through the single CAS guarded reschedule door, and the user
  can **create** a schedule directly (`POST /v1/me/schedule`, picker state in, engine
  previewed, quiet hours warned, idempotent on a client key) with a backing task the
  named persona executes at each fire.
- **The autonomous task model.** RLS scoped, audited `tasks` and `task_checkpoints`
  tables and the durable stores (`persona_api.tasks`). A task spans days through many
  bounded **legs**, each a leg job hosted additively in the worker. The checkpoint
  append is an atomic compare and set (`UNIQUE(task_id, checkpoint_seq)` plus `head
  IS NOT DISTINCT FROM :predecessor`), so a re-delivered leg is a clean no-op: at
  least once becomes effectively once *at the task layer*. Self continuation rides
  the worker's `scheduled_at`. `waiting(on_user)` parks the task at zero cost until a
  reply resumes it. Failure after retries reads the durable **dead letter** queue and
  parks the task `waiting(on_user)` with an honest stuck report. Cancel and pause
  land cleanly. Every stopped task has a door back: `pickup`, `reply`, `retry` and
  `resume` all ride one continuation seam, a sweep revives a leg that was consumed
  without running and retries a transient failure once, and the persona itself can
  see and carry on its own stalled work. Knobs are the `PERSONA_TASK_*` env vars,
  including the last few legs a reconstruction carries and whether the model backed
  checkpoint distiller runs.
- **MCP catalog auto sync.** A third leader gated periodic task on the worker loop
  keeps the Docker MCP catalog mirror fresh. On a daily-ish cadence it re-pulls
  `github.com/docker/mcp-registry`, reconciles the mirror (added, updated, removed,
  all logged), and writes the writable snapshot (`PERSONA_MCP_MIRROR_PATH`) the
  request path catalog reads. It updates **availability** only, never a persona's
  enablement, so nothing is auto enabled. Knobs are `PERSONA_MCP_SYNC_*` env vars,
  and the blocking git clone is offloaded off the event loop.

The api can additionally **host the chat connectors in process**, enabled with
`PERSONA_API_EMBED_CONNECTORS` (default off). With it on, the Telegram, Discord,
Slack, WhatsApp, SMS and email transports run as supervised tasks in the api's
lifespan and their webhook and OAuth routes are served from the api's own port,
reusing its engines and runtime so one process holds one model stack rather than
two. Off, nothing from `persona-connectors` is even imported. Turning it on while a
separate connectors process is still running would double deliver every message, so
follow the cutover order in `docs/ops/`.

The **api** runs as a single uvicorn worker by design, because its in process run
event bus and in memory rate limiter assume one worker. The **job worker** is a
separate process class and scales horizontally to N processes; durable job state
lives in Postgres, so it is multi worker correct. Worker knobs are `WORKER_*` env
vars (see `.env.example`), and `WORKER_DISPATCH_DATABASE_URL` points the worker's
cross tenant dispatch engine at a least privilege `job_dispatcher` role to harden
it. The scheduler tick rides the worker loop, leader gated and additive, and shares
those engines.

## Install and run

`persona-api` is a `uv` workspace package, installed from a clone; it is not on
PyPI. The `persona-api` project on PyPI is an unrelated project, so do not
`pip install persona-api`. From the repo root:

```bash
uv sync                       # install the workspace
```

### Community (the default, zero infra)

```bash
# one model API key is all community needs (put these in .env or export them)
export PERSONA_PROVIDER=anthropic
export PERSONA_API_KEY=sk-ant-...
export PERSONA_MODEL=claude-sonnet-4-6

# SQLite + Chroma are created on first boot; a fixed local owner is seeded.
# PERSONA_EDITION defaults to community.
uv run persona-api            # or:  uv run python -m persona_api
```

The `persona-api` console script is the portable, cross platform launcher, with no
shell script involved: it loads the nearest `.env` as-is, then serves the app via
uvicorn. Bind is configurable from the environment via `PERSONA_API_HOST` (default
`127.0.0.1`), `PERSONA_API_PORT` (default `8000`), and `PERSONA_API_RELOAD`
(default off). Existing env vars always win over `.env`, so
`PERSONA_API_PORT=9000 uv run persona-api` works.

On Windows the same commands run in PowerShell; set a variable with
`$env:PERSONA_PROVIDER = "anthropic"` instead of `export`. Voice and the local Docker
sandbox are not available on Windows; see the Windows section of the
[root README](../../README.md) for what works there.

### Cloud (Clerk auth, Postgres RLS, credits)

```bash
docker compose up -d postgres                 # Postgres 16 + pgvector
export PERSONA_EDITION=cloud
# + DATABASE_URL / APP_DATABASE_URL, Clerk JWT vars, provider keys

uv run alembic -c packages/api/alembic.ini upgrade head    # migrations are explicit
cd packages/api && bash run-local.sh          # api :8000 (+ voice :8001)
```

A `cloud` deploy **refuses to start** if it is misconfigured. Fail fast, never fail
open: `APP_DATABASE_URL` must be set and distinct from the superuser
`DATABASE_URL`, so the request path never runs as an RLS bypassing superuser, and
`PERSONA_API_JWT_AUDIENCE` must be set, so the JWT `aud` claim is verified.

Migrations never run on container start. Production runs from the included
`Dockerfile`:

```bash
docker build -t persona-api -f packages/api/Dockerfile .
docker run -p 8000:8000 --env-file .env persona-api    # sets PERSONA_EDITION=cloud
```

### Test

```bash
uv run pytest packages/api                 # unit (default)
uv run pytest packages/api -m integration  # needs Postgres
uv run pytest packages/api -m external     # needs live provider keys
uv run mypy packages/api/src
uv run ruff check packages/api
```

## Usage and key surfaces

All routes are under `/v1`:

| Group | What |
| --- | --- |
| `personas` | list / create / read / update / delete; YAML round trip; avatar, voice auto pick and a made 3D hologram on create; `POST /{id}/hologram` makes a new one (before turning this on over older services, see `PERSONA_API_HOLOGRAM_GENERATION_ENABLED` in `.env.example`) |
| `conversations` | chat resource plus **SSE streaming** and cascade delete; the `origin` marker (`chat`/`call`) keeps voice born conversations out of the chat list |
| `calls` | voice call history. `GET /v1/calls` lists the durable call records (persona, time, duration), owner scoped and paginated, each linking to its saved transcript |
| `runs` | agentic run create, **SSE stream**, cancel, ask user reply |
| `documents`, `uploads` | document ingestion plus image upload for vision |
| `files` | a persona's files: resolve a ref, a file and its versions, a version's content, edit (the kind's operations, body at most 8 MiB) and rollback |
| `imagegen`, `artifacts` | image generation (credit gated) plus chart and image serve |
| `tools`, `mcp_servers` | toolbox introspection; bring your own MCP servers |
| `me` | credit balance and per turn usage; the durable cross device notification feed (`GET /v1/me/notifications` plus mark read), owner scoped and RLS |
| `connectors` | the web front door for messaging platform linking. `GET /v1/me/connectors` (the owner's connections and identity, RLS), `DELETE …/{platform}/{identity}` (unlink, which triggers the real sever), `POST …/{platform}/link` (proxies link initiation to the connector service via `PERSONA_CONNECTOR_SERVICE_URL`, fail soft) |
| `health` | liveness and readiness |

**SSE.** Chat, runs, and LLM assisted authoring stream over Server Sent Events:
token deltas, tool call events, run timeline events, and the authoring draft as it
forms. OpenAPI cannot model SSE, so the event shapes are the contract the web
client consumes.

**Auth (cloud).** Clerk JWT (RS256), verified through the `JwtVerifier` seam in
`persona-core`. Row Level Security at the database layer (the `persona_app` non
superuser role, with a per request `owner_id` bound through the RLS engine
context). **Community** has no auth: a fixed local owner, no JWT required, RLS fed
a constant.

## Architecture (brief)

```
persona-web  ──HTTP / SSE / OpenAPI──▶  persona-api  ──in-process──▶  persona-runtime ──▶ persona-core
                                          │
                          edition seam: OwnerResolver · CreditsPolicy · backend
                          community → SQLite + Chroma (no auth/credits)
                          cloud     → Postgres + pgvector + RLS + Clerk + credits
```

The API depends on `persona-core` (typed memory, schema, backends) and
`persona-runtime` (the turn loop, router, prompt builder), both `uv` workspace
packages. It never reaches into a provider SDK directly, because that boundary
lives in `persona-core`.

## License

`persona-api` is licensed under **PolyForm Noncommercial 1.0.0**; see
[LICENSE](LICENSE). It is **source-available, not OSI "open source"**: you may
read, modify, and self-host it for personal, research, evaluation, educational,
and other **noncommercial** use, but **commercial use requires a separate
license** from the rights holder. The engine it composes
(`persona-core` / `persona-runtime` / `persona-voice`) is separately
**MIT**-licensed and free for any use.

## Links

- [Open Personas root README](../../README.md)
- [`persona-core`](../core/README.md) · [`persona-runtime`](../runtime/README.md) · [`persona-voice`](../voice/README.md) · [`persona-web`](../web/README.md)
- [CHANGELOG](CHANGELOG.md)
