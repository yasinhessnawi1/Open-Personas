<p align="center">
  <img src="assets/openpersona-banner.svg" alt="Open Personas : AI personas with real memory, real autonomy, and a real voice" width="100%">
</p>

<p align="center">
  <a href="https://pypi.org/project/persona-core/"><img alt="PyPI" src="https://img.shields.io/pypi/v/persona-core?label=persona-core&color=e2532f"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-3776ab">
  <img alt="Engine license: MIT" src="https://img.shields.io/badge/engine-MIT-2ba193">
  <img alt="App license: PolyForm NC" src="https://img.shields.io/badge/app-PolyForm--NC-8283e0">
  <a href="https://app.openpersonas.si"><img alt="Hosted app" src="https://img.shields.io/badge/hosted-app.openpersonas.si-d879ae"></a>
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#what-your-personas-can-do">What it does</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#editions">Editions</a> ·
  <a href="#roadmap">Roadmap</a> ·
  <a href="#license">License</a>
</p>

---

Most AI personas are a system prompt and a vibe.

Yours get a **typed, versioned memory** that survives hundreds of turns. A **shared brain**, so every persona can use what you told the others. A **calendar**. Standing **work that runs while you sleep**, behind consent gates you control. And a **realtime voice** that remembers the call afterwards. Sixty starter personas written by hand, or author your own from one sentence.

> *"But before I agree or disagree, I want to make sure I understand what is being asserted. When this leader says fear is 'more reliable,' what do you take that word to mean? Reliable **for what purpose**, exactly?"*
>
> **Socrates**, starter persona, being exactly who you'd hope (a real reply)

Clone it, set one model key, and run the whole product locally. No Docker, no sign in wall, no infrastructure.

![Open Personas](assets/readme/home.png)

---

## What your personas can do

![What ships today and what is planned: personas, chat with tools, memory, voice, autonomy, channels, billing and the community edition on the left; the roadmap on the right](assets/readme/diagrams/capabilities.png)

*Left: shipped and in use today. Right: planned, no dates, subject to change. Three more diagrams, the whole system, one turn and how memory works, are in [Architecture](#architecture).*

### 🧠 Memory that's a data structure, not a vibe

A persona is a typed YAML document with four separate, versioned memory stores: **identity** (immutable at runtime), **self facts**, **worldview** (with epistemic tags), and **episodic**. The mutable stores never overwrite anything. Updates append new versions, with full history and rollback in one call, and every write carries its source (`system` / `user` / `persona_self`) and lands in an audit log. Episodic memory runs as a pyramid: raw turns compact into gists, gists into summaries, so a persona recalls last week's details without dragging last week's transcripts into context.

![The persona page: identity, constraints, self facts, autosaving](assets/readme/persona-page.png)

### 🕸️ One brain, many personas, and it's yours to edit

Beyond each persona's own memory, a **knowledge graph** scoped to you lets every persona draw on what you told the others. The tutor adapts to a struggle you mentioned to your coach. The planner budgets for the move it was never told about directly. Knowledge is applied where relevant (never recited), held tentatively when old, and honestly attributable when you ask *"how do you know that?"*, with topics that touch wellbeing handled with explicit care. The **Memory** page draws it all as a living map with typed links (semantic, entity, temporal, causal). Correct a node and every persona retrieves the fix. Delete it and it's gone from what they all recall.

![The knowledge graph memory map](assets/readme/memory.png)

### 🌙 Autonomy: "what did my personas do while I slept?"

Personas can hold **schedules** ("every weekday at 9, review my priorities with me"), take **initiative** on things they notice, and react to **typed platform events** ("when the landlord's email arrives, summarise it"). Every impulse passes an approvals and bounds spine, with spend caps per task, before anything runs. The **Activity** surface answers the morning question honestly: what ran, what it produced, what's parked waiting for your yes. Approvals resolve from the inbox or right inside chat. Initiative and event triggers ship off by default; autonomy is opt in, per persona, by design.

![Activity: tasks, runs and approvals](assets/readme/activity.png)

### 📅 A real calendar

A schedule made in conversation ("remind me Fridays at 15:00") and a schedule made on the calendar grid are the same object. Two doors into one mechanism, with previews, reschedule, and firing exactly once. Each persona's calendar also sits right in its chat panel.

![Schedule calendar](assets/readme/schedule.png)

### 🎙️ Voice that is the same persona, not a phone tree

Realtime calls over WebRTC (LiveKit): streaming speech to text, streaming speech synthesis, natural turn taking (interrupt it mid sentence, it copes), and a spoken register that's genuinely different from its chat prose. Voice and text are **one shared memory**. In the call below, the persona opens by picking up the lighthouse campaign from its *text* thread, unprompted. Ask for something heavy mid call and it delegates to the same audited task machinery chat uses, then hands you the result.

![A real community voice call: the greeting recalls the text conversation](assets/readme/voice.png)

### 💬 Chat built for real work

SSE streaming with **resumable turns**: navigate away or reload, the turn keeps running server side and reattaches when you return. Collapsible tool call cards, file and image attachments, and a side panel artifact renderer covering ten formats (Markdown, code, PDF, images, CSV, JSON, HTML, Mermaid, Graphviz, plaintext). Message actions include copy, retry, read aloud, and **turn into file**, which extracts the substance of any message into a real PDF, XLSX, or Markdown file in the persona's workspace. Conversations title themselves, and retitle as they grow.

![Chat: a game master generating scene art and diagrams mid story](assets/readme/chat.png)

> *"You stand at the edge of **Tidewatch Village** as the last copper light drains out of the sky. The town is small enough to know everyone's name and old enough that some of those names belong to people who drowned a century ago."*
>
> **Quill the Game Master**, starter persona, generating the scene art above while narrating (also a real reply)

### 🛠️ Tools, specialities and apps, behind informed consent

A bundled toolbox (web search, sandboxed code execution, image generation, diagrams, file I/O, and more), installable **specialities** with trust labels, and an **MCP catalog** of 300+ servers, plus bring your own MCP with credential isolation per tenant. The grammar everywhere is *see, then grant*: nothing is enabled before you've seen what it is.

### 🔌 Reach them where you actually talk

Connect the apps you already live in and message a persona by name. **Telegram, Discord, Slack, and email** connect today with a guided flow (deep link or a verification code). **WhatsApp and SMS are next**: the transports are built, each still needs its provider leg finished, and the UI says "coming soon" because it's honest. Persona switching, `/new`, and conversation boundaries all work over a real chat app, with the same ownership isolation as the web. A persona can also **speak first** there: hand work over on Telegram and its progress, its questions, and its honest account when something fails come back to that chat rather than to a browser tab you had open once. It can only ever speak in a conversation you started with it, and one setting turns speaking first off without taking the channel down.

![Connectors: reach your personas anywhere](assets/readme/connectors.png)

### 🎛️ Pick the brain, see the price

Any persona can run on a model you pick from a live catalog, USD price tags included, with the readable tier router (rules, not vibes: frontier / mid / small, with fallback across providers) as the default and the safety net. Ten providers out of the box: Anthropic, OpenAI, DeepSeek, Groq, Together, NVIDIA, Cloudflare, OpenRouter, Ollama, and local HuggingFace. Costs are recorded per turn as **what actually ran**, not what was guessed.

Local HuggingFace models in a clone run on the CPU on Linux: the lock installs PyTorch's CPU build there (production has no GPU). For an NVIDIA GPU, install a CUDA build of torch into the environment yourself; a later `uv sync` restores the CPU build. Installs from PyPI are not affected.

![Model selection per persona, with live price tags](assets/readme/model-picker.png)

### 🛡️ Safety that's engineered, not promised

Character adherence with researched exceptions: a persona never claims to be human when sincerely asked, and never roleplays through a wellbeing signal. A **crisis gate** at turn time takes the persona out of the loop entirely on acute signals, backed by a trained encoder for phrasing that's euphemistic or not in English, with its limits documented rather than waved away. Generated images carry provenance records and disclosure. And the community edition refuses to bind to a public interface without auth unless you explicitly opt in.

---

## Quick start

### Run the whole product locally, no infra

You need Python 3.11+, [uv](https://docs.astral.sh/uv/), [pnpm](https://pnpm.io/), and one model API key.

```bash
# 1. clone + install
git clone https://github.com/yasinhessnawi1/Open-Personas-ai.git
cd Open-Personas-ai
uv sync

# 2. set ONE model key (community needs nothing else)
export PERSONA_PROVIDER=anthropic
export PERSONA_API_KEY=sk-ant-...
export PERSONA_MODEL=claude-sonnet-4-6

# 3. run the API (storage is created on first boot; community edition is the default)
uv run persona-api

# 4. run the web app (the community build has no sign-in wall)
cd packages/web && pnpm install && pnpm dev
```

> **No key yet? It still boots.** Persona browsing and creation work immediately; endpoints that need a model return a clean `503 model_unavailable` ("set a model key") instead of an error. Explore first, add a key when you want to talk to someone.

Prefer the terminal? The MIT library ships a CLI, no API or web app required:

```bash
uv run persona init                                       # interactive → a persona.yaml
uv run persona chat packages/core/examples/astrid_tenancy_law.yaml
```

> **The api is not on PyPI.** Install it from a clone as above. Our PyPI packages are `persona-core`, `persona-runtime` and `persona-voice`; the `persona-api` project on PyPI is an unrelated project, so do not `pip install persona-api`.

<details>
<summary><b>Windows</b></summary>
<br>

The community edition runs on Windows 10 (version 1803 or later) and Windows 11, 64-bit.

**What works on Windows:** the `persona` CLI from PyPI (`pip install persona-core persona-runtime`); the community api from a clone, with SQLite (`legacy-sqlite`) or the bundled Postgres (`auto`, `embedded`, including the automatic import); chat, memory with the knowledge graph, file tools, uploads, artifacts, the builtin MCP servers, skills, schedules and tasks; the web app pointed at the api; running code through the hosted E2B sandbox; local models through Ollama (the Hugging Face `local` extra is best effort).

**What does not:** voice (the voice service runs on Linux and macOS; on Windows it refuses to start and says so, and the api answers that voice is not available on Windows); the local Docker code sandbox (use E2B); the hosted cloud edition; the bash and fly scripts under `scripts/`.

The quick start above works in PowerShell with one change, how you set a variable:

```powershell
$env:PERSONA_PROVIDER = "anthropic"
$env:PERSONA_API_KEY = "sk-ant-..."
$env:PERSONA_MODEL = "claude-sonnet-4-6"
uv run persona-api
```

**Keep the working folder and `~/.persona` out of OneDrive.** The persona workspace never follows a link or shortcut, and on Windows it refuses every reparse point. A file that OneDrive keeps online only is a cloud placeholder, which is a reparse point, so the workspace refuses it the way it refuses a link ("This path goes through a link or shortcut"). Put the clone and your data in a plain local folder such as `C:\dev`.

</details>

<details>
<summary><b>🗄️ Community storage: the invisible managed Postgres</b></summary>
<br>

The community edition is moving to a **Postgres + pgvector the product manages for you**, so the community build gets the **full memory stack**: knowledge graph, node versioning, the episodic pyramid, consolidation, and graph backed recall. The same code paths the cloud edition runs, in single owner mode. You still install nothing: a Postgres 16 + pgvector is **bundled in the Python package** and provisioned for you.

`PERSONA_COMMUNITY_DB_MODE` selects the store:

| mode | what it does |
| --- | --- |
| `legacy-sqlite` (current default) | the original SQLite + Chroma, no infra at all. No background work: tasks and bookings do not run, an answer cannot be turned into a file, and chats get no titles. **Deprecated** (retained one release as the auto import source + rollback target); prints a deprecation notice at boot. |
| `auto` | detects a legacy SQLite store → **imports it automatically** into managed Postgres → boots managed; no legacy store → a fresh bundled Postgres. *(Becomes the default once the migration is field verified.)* |
| `embedded` | always the bundled Postgres (datadir under `~/.persona/pg16/`). |
| `external` | use your own `DATABASE_URL`. |

The bundled database is genuinely invisible. It runs **rootless over a unix socket with no TCP listener** on Linux, macOS and Windows (it can never conflict with a port or be exposed on the network), is created and migrated on first boot (on Linux **~4.2 s** first boot, **~2.2 s** after), and stops cleanly when the app exits. The socket sits inside the data folder, which only your account can open. On Windows the database also requires a password: it is generated on first boot and kept beside the data folder in `~/.persona/pg16.pgpass`, readable only by your account, and the connection names that file rather than carrying the password. Keep that file with the data folder; without it the database refuses to start. If you move the data with `PERSONA_API_COMMUNITY_MANAGED_DB_DIR`, pick a folder only your account can change, such as one in your user profile: the database refuses a folder where another account can create or replace files, and a data folder or password file that another account owns. A data folder that an earlier build set up in such a place (for example under `C:\data`) is now refused at start: stop the app, move `pg16` and `pg16.pgpass` into `%USERPROFILE%\.persona`, and unset `PERSONA_API_COMMUNITY_MANAGED_DB_DIR` (or point it at another folder in your user profile). Move those two, not the folder around them: a moved folder keeps the access it had where it was. Upgrading the app applies new migrations on the next boot; you never run a migration command.

**Existing SQLite users:** on the first managed boot the app **imports your data automatically** (typed memory gets new embeddings; relational rows are copied in FK order) and renames the old files to `*.migrated-<date>` as a rollback marker. The import survives a crash and resumes. To run it by hand:

```bash
python -m persona_api.db.community_import \
  --sqlite .persona_community.db --chroma .persona_chroma \
  --database-url postgresql+psycopg://…/persona
```

> **Already running your own Postgres?** You already have full parity today: point the community build at your DB with `PERSONA_COMMUNITY_DB_MODE=external` + `DATABASE_URL=…`. The graph and every worker driven memory pass light up on any Postgres engine (the gate is the engine, not the edition).

</details>

<details>
<summary><b>📄 Document uploads: parsed in a separate worker process, indexed in the background</b></summary>
<br>

Every uploaded PDF, Word, Excel or text file is parsed in a separate worker process, never in the API itself. A file that exhausts a limit or crashes the parser takes down only its worker: the API answers with a clean refusal and starts a fresh worker for the next upload. The worker starts on the first upload, in an empty directory, with none of your environment's variables except the few it needs to run, and it never opens the database. A worker serves one user for its whole life; a spare worker (about 35 MB) is kept ready so the next user does not wait for one to start.

What this does **not** do: the worker runs as the **same operating-system user** as the API. If a file exploited a bug in the native PDF or image code to take over the worker, that code could read or change any file your user can read (your `.env` and every user's workspace included), or signal the API process, and hand data back as document text. On Linux the API marks itself non-dumpable, so the worker cannot read the API's memory or environment, at the cost that `py-spy` and `gdb` can no longer attach to the API without root. Run the API as a dedicated user that can read nothing it does not need.

| | Linux | macOS | Windows |
| --- | --- | --- | --- |
| Crash isolation | yes | yes | yes |
| 90 s wall-clock kill | yes | yes | yes |
| 60 s CPU limit per file | yes | yes | no (no `resource` module) |
| 1 GiB memory limit | yes | no (macOS does not enforce `RLIMIT_AS`) | no |
| Worker time charged as CPU time | yes | no: wall time (no `/proc`) | no: wall time |
| Background index at low priority | yes (niceness 19, one core) | normal priority; one core where torch's OpenMP runtime is found | same as macOS |

`PERSONA_DOC_PARSER_WORKERS` sets how many files parse at once (default 2; each worker may use up to 1 GiB, so set 1 on a small machine). While every worker is busy, up to four uploads wait, for at most 60 s (`PERSONA_DOC_PARSER_UPLOAD_WAIT_SECONDS`; an upload sends nothing back until it is parsed, so lower it if your proxy closes a silent request before the wait and the 90 s of reading are over), users taking turns; past that the API answers `503 parser_busy` with a `Retry-After`. Per user: one upload is read at a time (`429 upload_in_progress`) and at most two upload bodies arrive at once (`429 uploads_arriving`); the next ones wait up to 60 s for their turn before they are refused. A body may take ten minutes to arrive, but not go silent for 30 s (`408 upload_too_slow`). A user has 180 s of worker time in any 10 minutes (`429 parse_budget_exhausted`). For ten minutes after a file that hit a limit, the user's files wait behind everyone else's, and a second such file in that time means a one-minute wait (`429 parse_cooldown`). A document can have about 150,000 words (200,000 tokens), two million characters and 9,000 sections, and a workbook two million cells. A PDF that is only scanned pages is refused, because there is no text in it.

A document too long to put into a turn whole is stored at once and **indexed in the background**: the upload returns straight away, the document shows "Indexing…", and the persona is told what it cannot search yet. The index runs on one low-priority thread, a few dozen chunks at a time, and uses at most a quarter of one core on average (`PERSONA_DOC_INDEX_DUTY_CYCLE`, default 0.25, about 3,000 chunks an hour), so chat stays responsive while it runs. On a burstable VM such as Fly's shared CPUs, low priority alone does not stop the index spending the machine's CPU burst balance; lower the setting if it does (this is still to be verified on Fly). A document is indexed up to 1,000 chunks (the rest is not searchable and the document shows "Partly indexed"), and one user's documents up to 2,000 chunks in any hour (past that, indexing pauses until the hour allows more). Users take turns: each has one place in the index queue however many documents they upload, and at most 20 documents may wait to be indexed at once (`429 index_backlog_full`). With the jobs worker (`PERSONA_API_IN_PROCESS_WORKER`) the index survives a restart; without it, an interrupted index resumes the next time its conversation is opened.

</details>

<details>
<summary><b>☁️ Cloud edition: hosting for many tenants</b></summary>
<br>

`PERSONA_EDITION=cloud` reproduces the hosted product: Clerk auth, a shared Postgres with row level isolation (RLS), and metered credits. It needs `DATABASE_URL` / `APP_DATABASE_URL`, the Clerk/JWT vars, and `docker compose up -d postgres`. Both the API process and the web build must set `PERSONA_EDITION=cloud`. (Or skip all of it and use [app.openpersonas.si](https://app.openpersonas.si).)

</details>

<details>
<summary><b>🧪 Developing & testing</b></summary>
<br>

```bash
docker compose up -d postgres          # for the hosted-path integration tests
uv run pytest                          # default suite (integration + external skip)
uv run pytest -m integration           # integration suite (needs Postgres)
uv run mypy packages/core/src --strict # type-check the engine
uv run ruff check                      # lint
uv run lint-imports                    # the MIT engine never imports the PolyForm app
cd packages/web && pnpm check:clerk-free   # the community bundle stays Clerk-free
```

To verify the tree is green the way CI sees it (same tools, flags, order):

```bash
./scripts/ci-local.sh                  # full: lint + types + unit + integration + web
./scripts/ci-local.sh --fast           # quick: lint + types + collect-only + unit
./scripts/ci-local.sh --no-integration # skip the Postgres leg (loudly reported)
```

Integration runs against a disposable `persona_test` DB on `:5436`, never the dev `persona` DB (the fixtures `DROP SCHEMA`). Optional pre-push hook:

```bash
ln -sf ../../scripts/pre-push.hook .git/hooks/pre-push   # runs --fast on push; bypass with --no-verify
```

For all environment variables (provider keys, Postgres URLs, voice credentials, feature toggles), copy `.env.example` to `.env`. Each section is grouped by package with the minimum set documented.

</details>

---

## Architecture

![The whole system: web app, hosted service with the background worker and the chat connectors inside it, voice service, runtime engine and core engine, one Postgres database, and the outside services around them. The dashed regions mark the MIT engine and the source available app.](assets/readme/diagrams/whole-system.png)

*Four layers, each talking only to the one below it. The engine, the runtime and voice are MIT; the app, the web and the connectors are source available. One database, one service process, and the worker and the six chat transports live inside it.*

Four layers, each talking only to the one below it, plus a voice trunk and a connector trunk that attach at the API layer and reuse the same persona, memory, and runtime surface.

<details>
<summary>Text version of the system diagram</summary>

```
   ┌──────────────────────────────────────────────────────────────────────┐
   │                          Web App (Next.js 16)                        │
   │   authoring · chat · memory map · calendar · activity & approvals    │
   │   voice client · connector setup · model picker · settings           │
   └──────────────────────────────┬───────────────────────────────────────┘
                                  │ HTTPS · SSE · OpenAPI
   ┌──────────────────────────────▼───────────────────────────────────────┐      ┌───────────────────────────┐
   │                        persona-api (FastAPI)                         │      │    persona-voice trunk    │
   │  personas · conversations · memory graph · schedules · tasks         │      │  LiveKit WebRTC · stream  │
   │  approvals · initiative · event triggers · models · usage · bell     │◀───▶│  STT / TTS · turn-taking  │
   │  + durable Postgres job queue + long-lived worker                    │      │  & barge-in · emotion ·   │
   │    (consolidation · synthesis · titles · scheduled fires · avatars)  │      │  shared call memory       │
   └──────────────────────────────┬───────────────────────────────────────┘      ├───────────────────────────┤
                                  │ in-process                                   │ persona-connectors trunk  │
   ┌──────────────────────────────▼───────────────────────────────────────┐      │  Telegram · Discord ·     │
   │                      persona-runtime (Python)                        │      │  Slack (WhatsApp · SMS ·  │
   │  conversation loop · tier router · prompt builder · history          │      │  email staged)            │
   │  compaction · agentic plan-act-reflect · character adherence ·       │      └───────────────────────────┘
   │  crisis safety gate                                                  │
   └──────────────────────────────┬───────────────────────────────────────┘
   ┌──────────────────────────────▼───────────────────────────────────────┐
   │                persona-core (Python library, MIT)                    │
   │  YAML schema · four typed memory stores · knowledge graph ·          │
   │  model backends · tools · skills · MCP · image-gen · sandbox ·       │
   │  audit · CLI                                                         │
   └──────────────────────────────────────────────────────────────────────┘
                 │                                     │
                 ▼                                     ▼
      ┌─────────────────────────┐      ┌────────────────────────────────┐
      │  Storage                │      │  Model providers               │
      │  community: SQLite +    │      │  Anthropic · OpenAI · DeepSeek │
      │   Chroma, or managed    │      │  Groq · Together · NVIDIA ·    │
      │   Postgres + pgvector   │      │  Cloudflare · OpenRouter ·     │
      │  cloud: Postgres + RLS  │      │  Ollama · local HuggingFace    │
      └─────────────────────────┘      └────────────────────────────────┘
```

</details>

### One persona, one turn

![One turn as a sequence: a typed message or a spoken sentence arrives as the same turn, memory is recalled, a model is picked by tier, tools run, the reply streams, and only afterwards the turn is remembered, metered and handed to the background worker](assets/readme/diagrams/one-turn.png)

*A chat message and a spoken sentence run the same loop. Memory writes and cost metering happen after you already have the answer, and the background worker picks up the slow work.*

### How memory works

![Memory as a data flow: conversations and your own edits feed four typed stores, facts are lifted into a shared graph and made sense of off the reply path, recall assembles what this turn needs, and the memory map and forget are yours to change](assets/readme/diagrams/how-memory-works.png)

*Four typed stores, versioned and never overwritten. Facts are lifted into one graph per account, made sense of later, and come back ranked. You can see the graph drawn, correct it in place, and forget something everywhere at once.*

The interactive originals (pan, zoom, search, light and dark) are kept with the project's private design notes; the exports above are the same renders with the grid removed.


| Layer | Package | What it is | License |
| --- | --- | --- | --- |
| Library | [`packages/core/`](packages/core/README.md) | Persona schema, four typed memory stores, the knowledge graph, model backends, tools / skills / MCP, image generation, sandbox, audit, and the `persona` CLI. The `pip install persona-core` foundation. | **MIT** |
| Engine | [`packages/runtime/`](packages/runtime/README.md) | Conversation loop, tier router, prompt builder, history manager, agentic plan-act-reflect loop, character adherence, crisis gate, telemetry per turn. | **MIT** |
| Voice | [`packages/voice/`](packages/voice/README.md) | Realtime voice on LiveKit: streaming STT/TTS, turn taking and barge in, emotion, persona conditioned replies, unified call memory. | **MIT** |
| Connectors | [`packages/connectors/`](packages/connectors/README.md) | The framework that puts a persona on messaging platforms, plus the platform adapters. | PolyForm-NC 1.0.0 |
| API | [`packages/api/`](packages/api/README.md) | FastAPI service: the whole product surface above, edition gated auth / credits / RLS, durable job queue + worker. | PolyForm-NC 1.0.0 |
| Web | [`packages/web/`](packages/web/README.md) | Next.js 16 app. Everything users touch. | PolyForm-NC 1.0.0 |

The dependency arrow points one way: the MIT engine never imports the source available app, enforced in CI by an `import-linter` contract.

---

## Editions

One config switch, `PERSONA_EDITION`, selects the product's posture:

| | **community** (default) | **cloud** |
| --- | --- | --- |
| Use case | Local, single user, on your machine | Hosted service, many tenants |
| Auth | None. A fixed local owner | Clerk JWT |
| Credits | Unlimited (no metering) | Metered |
| Relational store | SQLite → managed Postgres | Postgres + RLS |
| Vector memory | Chroma / pgvector | pgvector |
| Infra to start | A model API key | Postgres, Clerk, object storage |

> **Safety guard:** community has no auth wall by design, so the API refuses to start on a bind that isn't loopback unless you explicitly opt in with `PERSONA_ALLOW_PUBLIC_NOAUTH=1`. A public deployment is meant to be `cloud`.

---

## Roadmap

Shipped and load bearing:

- [x] Four typed memory stores with versioning, history and rollback
- [x] Knowledge graph scoped to the user + the interactive memory map
- [x] Episodic memory pyramid (details on demand, summaries by default)
- [x] Realtime voice with emotion, barge in and shared call memory
- [x] Autonomy: schedules + calendar, initiative, event triggers, approvals spine, activity inbox
- [x] Telegram, Discord, Slack & email connectors with a guided connect flow
- [x] Model selection per persona with live price tags + honest cost accounting per turn
- [x] Specialities, MCP catalog, bring your own MCP, sandboxed execution
- [x] 60 starter personas written by hand
- [x] Unified forget: one deletion that reaches every memory layer, graph and episodic alike
- [x] Chat connectors hosted inside the service process, one model stack instead of two
- [x] Work that carries on: a persona sees its own stalled work and picks it back up, a task that needs you stops and asks, and every leg hands the next one its plan and what it already looked up

Coming (the planned region of the [capabilities diagram](#what-your-personas-can-do) carries the longer list):

- [ ] WhatsApp & SMS open for linking from the web (the transports run inside the service; each needs its provider leg finished)
- [ ] Managed embedded Postgres becomes the community default (automatic import from SQLite)
- [ ] Autonomy defaults maturing from opt in feature gates toward safe defaults
- [ ] Voice: tier visibility per turn and continued latency work

---

## License

Open Personas is **open core**: a permissively licensed engine plus a source available application. There is no single license for the whole repo; each package declares its own (an SPDX expression in its `pyproject.toml` / `package.json`, with a `LICENSE` file alongside).

**Engine, MIT (true OSI open source):** `packages/core/`, `packages/runtime/`, and `packages/voice/` are [MIT](https://opensource.org/license/mit). Free for **any** use, including commercial.

**Application, PolyForm Noncommercial 1.0.0 (source available):** `packages/api/`, `packages/web/`, and `packages/connectors/` are licensed under [PolyForm Noncommercial 1.0.0](https://polyformproject.org/licenses/noncommercial/1.0.0). The source is public. Read it, modify it, run it yourself for personal, research, educational and other **noncommercial** use. Commercial use requires a separate license from the rights holder.

| Package | SPDX |
| --- | --- |
| `persona-core`, `persona-runtime`, `persona-voice` | `MIT` |
| `persona-api`, `persona-web`, `persona-connectors` | `PolyForm-Noncommercial-1.0.0` |

The MIT engine never imports the PolyForm NC app (enforced in CI), so the permissive packages stay genuinely permissive.

---

## Contributing

Contributions are welcome on the MIT engine packages (`core`, `runtime`, `voice`):

1. **Open an issue first** if the change isn't trivial. A quick design check saves a round trip.
2. **Match the bar:** Python 3.11+, Pydantic v2 frozen models on every boundary, `mypy --strict` on `persona-core`, full docstrings on public APIs, `ruff check` + `ruff format` clean, and tests for new behaviour.
3. **Conventional commits** (`feat:`, `fix:`, `refactor:`, `docs:`, `test:`, `chore:`), squash merged to `main`.

`persona-api` and `persona-web` aren't accepting external contributions yet. They're under active hardening and the surface is still moving.

---

<p align="center">
  If a persona ever asks how it's doing, tell it the truth. It can handle history <i>and</i> rollback.<br><br>
  ⭐ <b>Star the repo</b> to watch it grow.
</p>
