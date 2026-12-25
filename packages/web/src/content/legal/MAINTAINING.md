# Maintaining the legal documents

`privacy.ts` (the Privacy Policy, served at `/legal/privacy`) and `terms.ts` (the Terms
of Service, served at `/legal/terms`) are the source text. The pages in
`src/app/legal/*/page.tsx` only render them. The owner asked the orchestrator to write
and keep them current (D-OWNER-11-18 (4) in the private docs `DECISIONS.md`).

## The rule

Every sentence must be true of the product as it runs in production. When a change
touches one of the files below, re-read the sections that depend on it, update the text,
bump `version` (patch for wording, minor for a new fact, major for a change in what users
agree to or what we do with their data) and set `lastUpdated`.

Text in `[[OWNER: ...]]` is a fact only the owner can give. It stays visible on purpose.
Do not fill one in with a guess. Only the contact email and the privacy contact email
remain (D-OWNER-12-10-b, ruling 2; one mailbox at openpersonas.si may serve both). There is
no data protection officer (ruling 2), so neither document names one.

Data processing agreements, read on the providers' own sites on 2026-12-23: Clerk, Vercel
(its scope names the Pro and Enterprise plans), Stripe, Cloudflare, Postmark and OpenRouter
make theirs part of their normal terms. Twilio's page, read on 2026-12-25, says its addendum
is part of the agreement too. Oracle's page could not be read; search results of 2026-12-25
show Oracle's own contract files saying the same, so open them once by hand. **Tavily and E2B
give theirs only on request**, so the policy says those two are not in place yet. When one is
signed, take that company out of the two sentences in "Data sent outside the EEA" and name
its transfer safeguard there. The Data Privacy Framework status and processing location of each
processor were checked on 2026-12-10 against the provider's own pages and
dataprivacyframework.gov; a certification lapses unless it is renewed every year, so
re-check them each year and whenever a processor is added.

`pnpm check:copy` gates both files for dashes and banned vocabulary, the same as
`en.json`. `src/components/legal/legal-pages.test.tsx` checks the pages render and that
every link to them has a page.

## Paths

Paths are relative to the repo root. `api` is `packages/api/src/persona_api`, `core` is
`packages/core/src/persona`.

## Privacy Policy (`privacy.ts`)

| Section | Depends on |
| --- | --- |
| Who is responsible | Owner facts: entity, address, privacy contact (no DPO, D-OWNER-12-10-b (2)) |
| What we collect | `packages/web/src/auth/sign-up.cloud.tsx` and `auth-flow.cloud.ts` (sign-up needs an email address and a password; `OAUTH_PROVIDERS` is empty, so no Google or GitHub sign-in: name them in both pages if it is filled); `api/billing/gateway.py` (`billing_address_collection`); `api/db/models.py` (`users`, `messages`, `memory_chunks`, `graph_nodes`, `graph_node_versions`, `tasks`, `approval_*`, `turn_logs`, `audit_log`, `request_telemetry`, `wellbeing_disclosures`, `connector_identities`, `schedules.timezone`); `api/services/image_service.py` (`_maybe_downscale`: EXIF goes only when a picture over `DOWNSCALE_CEILING_PX` is made smaller; once every picture is cleaned, say simply that we remove it); `identity.hologram` in the persona's text; `packages/voice/src/persona_voice/model/transcript.py` (transcripts, no audio) |
| Legal bases | The data above; Article 9(2)(a) explicit consent: asked in the web app before the first chat there and again when the wording id changes (PR #85: `api/sensitive_data.py`, `components/profile/sensitive-data-consent-gate.tsx`, `components/settings/sensitive-data-consent-card.tsx`); connectors, Claude and the api never wait for the answer; recorded with its time and wording version, changeable in Settings; a user who declines can still chat and is processed the same way (D-OWNER-12-10-b (8); a lawyer should confirm the basis for that case and for the wellbeing marker); Article 22 (no automated decisions with legal effect) |
| AI models | `deploy/server/env/common.env.example` (the six model chains): every chain entry is an `openrouter/...` model (verified on the running server, 2026-12-10). The direct provider keys (Anthropic, DeepSeek, Groq, NVIDIA, Cloudflare) are configured but no text chain or `PERSONA_AUTHORING_MODEL` names a direct model, so the page names no direct model provider for text; add a row if a chain ever does. The list of work done by models: every `.chat(` call in `api`, `core` and `packages/runtime/src`. `core/backends/multi_model.py` sends the same request to the next model of a chain when one fails or is slow. Pictures: `core/imagegen/openrouter_image.py` (the same data policy on every plan) and the image chain, OpenAI first and Cloudflare as the direct backup (D-OWNER-12-23-i). Holograms: `api/services/hologram_design_service.py` (what is sent), `api/services/model_override.py` (the data policy; `PERSONA_HOLOGRAM_MODEL` must stay an `openrouter/...` model), D-OWNER-12-25-b. `core/backends/openai_compat.py` (request body: no `user`; on paid plans `provider.data_collection: deny`, D-OWNER-12-10-b (15), PR #82: `core/backends/openrouter_data_policy.py`, `persona_runtime/tier.py`, and the plan gate in `api/services/model_tiers.py` through `entitled_plan_code` in `core/billing/plans.py`, so a pack buyer on the free plan and a subscriber whose payment failed get the free chains; the policy is skipped in free mode, which a failed check of the key at start also falls back to, so keep `PERSONA_OPENROUTER_SUBSCRIPTION_MODE` on `paid`; the api logs at start which policy it uses); the free chains (`:free` models, whose providers may keep or train on prompts); `api/config.py` and `core/stores/embedder.py` (local embeddings), `core/recall/config.py` (local reranker); `packages/runtime/src/persona_runtime/crisis_encoder.py` |
| Using a persona in Claude | `api/mcp/server.py` (the three tools, their limits, the sign-in scopes; persona text, messages and tokens are never logged); `packages/runtime/src/persona_runtime/turn_preparer.py` (what goes to Claude, the crisis reply); `api/services/claude_connector_service.py` (what is stored: episodic memory only, so no marker, no label, no conversation); `api/services/memory_service.py` (`_CONNECTOR_WINDOW`: the newest 1,000 turns are listed; Memory has no search in that view); `deploy/server/RUNBOOK.md`, "The Claude connector" (an access lasts up to a day); Clerk's OAuth page, read 2026-12-25 (the `profile` and `email` scopes give name and email address); D-OWNER-12-24-d (no credits) |
| Voice | Not live (2026-12-10): the section says "when voice launches". `packages/voice/src/persona_voice/stt/config.py`, `tts/config.py`; D-OWNER-12-10-b (12) (Gladia speech to text, ElevenLabs text to speech, Cartesia unused); `deploy/server/docker-compose.voice.yml`, `deploy/azure-voice/REQUIREMENTS.md` (the host is in Azure Belgium Central); `packages/web/src/lib/voice/tts.ts` (read aloud and dictation go through the same voice server). When voice launches, rewrite the section in the present tense, add to "AI models" that a model picks a voice for a new persona (`api/services/voice_assignment_service.py`), and name voice in the Terms among the things with their own price |
| Who else gets your data | `deploy/server/hosts/oracle.env` (region); `packages/web/vercel.json` (region); `packages/web/src/lib/api/server.ts` (pages are built on Vercel with the person's own data); `api/services/user_service.py`, `api/routes/clerk_webhook.py` (Clerk); `api/billing/gateway.py` (Stripe fields); `packages/connectors/` (Telegram, Discord, Slack, Postmark); `packages/web/src/lib/connectors/catalogue.ts` (which connectors are live); `core/tools/builtin/_search_providers.py`, `core/config.py` (web search: Tavily in production); `api/app.py` (E2B, enabled); `api/services/chat_service.py` (`_resolve_turn_documents`) and `api/sandbox/runtime_tool.py` (which files go along with code); `core/tools/builtin/currency_convert.py` (Frankfurter); `core/imagegen/config.py`, `api/imagegen/service.py` (pictures: OpenAI through OpenRouter, Cloudflare Workers AI as backup; drawn portraits are off, `PERSONA_API_AVATAR_GENERATION_ENABLED=false` in `api.env.example`); `packages/connectors/src/persona_connectors/service.py` (Twilio carries SMS and WhatsApp on the server; `catalogue.ts` still shows both as coming soon); `api.env.example` (`PERSONA_MCP_OAUTH_GITHUB_*`, GitHub sign-in for MCP); `packages/web/src/components/chat/renderers/_pdf-view.tsx` (unpkg), `components/personas/yaml-editor.tsx` (cdn.jsdelivr.net), `components/ui/markdown.tsx` (pictures from other websites). Not on the page because the server template does not name it: the weather tool, which sends place names to Open-Meteo (`PERSONA_MCP_BUILTIN_ENABLED`); add it if it is switched on |
| Transfers | The processor list above; each processor's Data Privacy Framework entry (dataprivacyframework.gov/list) or the SCCs in its DPA (D-OWNER-12-10-b (9)); each processor's DPA (see "The rule" above) |
| How long we keep it | `deploy/server/bin/backup.sh` (`KEEP_DAYS`, also pre-deploy dumps: `-mtime +14` after a good backup, so a copy lives 15 to 16 days); `api/services/connectors_service.py` (`revoke_connection` keeps the row with the id, phone number or email address); `api/routes/tasks.py` (a task can be cancelled, there is no delete); `schedule_tombstones` and `initiative_declines` in `api/db/models.py` (kept until the account goes, see the head of `api/services/erasure_service.py`); `credit_transactions` (goes with the account, `PAID_REASONS` rows are kept as payment records); `deploy/server/docker-compose.yml` and `bin/provision.sh` (log rotation by size, journald cap); `deploy/server/Caddyfile` (no access log); `api/config.py` (`billing_retention_years`); `api/services/account_erasure.py` (`retain_until`); D-ORCH-11-18-o and its amendment (5 years, Norway) |
| Deleting your data | `api/routes/memory.py` (correct, forget, preview); `api/routes/conversations.py` (`forget_memory`); `api/services/chat_service.py` (`_stage_documents_for_file_read`: the copy of a document in Files), `api/routes/artifacts.py` (`delete_artifact`: the file only, not its text), `core/registry.py` (a fact taken out of a persona's text stays); `api/services/erasure_service.py` (persona erasure); `api/services/account_erasure.py`, `api/routes/account_erase.py`, `api/routes/clerk_webhook.py` (account erasure); D-R9-284-erase (7) (re-apply after restore, not built yet) |
| Wellbeing and safety | `core/wellbeing.py` (the five categories); `core/wellbeing_policy.py` (methods are left out of facts about self harm only); `packages/runtime/src/persona_runtime/extraction/means_guard.py`; `packages/runtime/src/persona_runtime/loop.py` (`_write_episodic` stores the words as written); `packages/runtime/src/persona_runtime/safety_intercept.py` (crisis message); `packages/runtime/src/persona_runtime/initiative/pipeline.py` and D-ORCH-11-18-m (initiative gate; the disclosure marker ships with PR #40, and per (7) the crisis intercept writes no marker); D-OWNER-11-18 (16) (the "fine to bring this up" control, shipped in PR #44: see the next row) |
| Wellbeing and safety: the "fine to bring this up" sentence | `api/initiative/disclosures.py` (the per-conversation release); `api/initiative/wellbeing_gate.py` (`honour_releases`: what a release may draw on); `api/services/erasure_audit.py` (`scrub_setting_changes`: after erasure the `conversation.setting_changed` row is kept with its action, account id and time only, D-OWNER-12-10-b (18)); PR #44 |
| Your rights | Export does not exist yet (handled by email within one month); `api/routes/me.py` (profile edit) |
| Cookies and storage | `packages/web/src/i18n/config.ts` (`NEXT_LOCALE`), `components/settings/preferences-card.tsx` (one year); `components/shell/command-palette.tsx` (the last five places opened); `localStorage` and `sessionStorage` keys in `packages/web/src`; `packages/web/package.json` and `src/app/layout.tsx` (no analytics; checked 2026-12-25); the marketing site at openpersonas.si and www (its own repository, Open-Personas-ai-landing: no analytics, cookies or outside scripts in the code on 2026-12-25; D-OWNER-12-10-b (17)) |
| Security | `packages/api/alembic/versions/` (row level security policies); `deploy/server/Caddyfile*` (TLS); `deploy/server/env/api.env.example` (`MCP_CREDENTIAL_KEY`); D-ORCH-11-18-i (secrets kept from tool processes) |
| Children | Minimum age 18 (D-OWNER-12-10-b (3)) |

The Backups paragraph under "Deleting your data" has no restore sentence on purpose
(D-OWNER-12-10-b (16)). Once the off-site erasure list exists (R9-303), add: "If we
restore a backup, we delete again everything that was deleted after it was made."

Some sentences under "Deleting your data" describe a gap, not a choice. Take them out when
the fix is live: a copy of each attached document, and "Delete a file" (PR #133); "Change a
persona" (PR #128). The pictures and files of a deleted conversation have no fix yet.

## Terms of Service (`terms.ts`)

| Section | Depends on |
| --- | --- |
| Who we are, Law and disputes | Owner facts; D-OWNER-11-18-b (3) (Norway); D-OWNER-12-10-b (4) (Oslo District Court, consumers keep their home courts) |
| Your account | `packages/web/src/auth/sign-up.cloud.tsx` (email, password, email code); minimum age 18 (D-OWNER-12-10-b (3)) |
| What Open Personas does | `core/initiative/` (initiative), approvals in `api/db/models.py`, connectors and Claude as above; `api/services/runtime_factory.py` (`preferred_backend_provider`: a picked model works only on a paid plan) |
| What AI can get wrong | `safety_intercept.py` (crisis behaviour) |
| Your content | The no-training claim in the Privacy Policy |
| Credits, plans and payment | `core/billing/plans.py` (plans, packs, expiry, USD); `core/billing/metered.py` (no rollover); `core/billing/formula.py` (`credits_charged`: the model's price times `PERSONA_CREDIT_MARKUP`, rounded up); `api/services/turn_charge.py` and `credits_per_turn` in `api/config.py` (at least one credit for a chat reply); `api/services/background_billing.py` (work in the background); `components/settings/usage-breakdown.tsx` and `app/(app)/settings/page.tsx` (what the usage list shows); D-ORCH-11-18-h and D-ORCH-11-18-s (served model, failed attempts with tokens charged); `api/billing/autotopup.py`; `api/billing/gateway.py` (Stripe Tax, address); no VAT is added (see the VAT note at the end); `billing.*` keys in `packages/web/src/i18n/messages/en.json` |
| Cancelling and refunds | `api/billing/consent.py` (the wording versions), `components/settings/immediate-start-consent.tsx` and `auto-topup-card.tsx` (PR #83); `billing-plans.tsx` `planChangeNote` (one paid plan at a time, PR #86); `api/billing/gateway.py` (portal; the required immediate-start checkbox recorded in the checkout session metadata); `settings.deleteAccountRefund` in `en.json`; the private `docs/decisions/spec_M4.md` (packs not refundable outside withdrawal); D-OWNER-12-10-b (7) (14 days from purchase; refund of a pack's unused credits; a plan pro rata by the smaller of the unused share of the billing period and the unused share of its credits, coordinator ruling 2026-12-10) |
| Our responsibility to you | D-OWNER-12-10-b (5) (business users capped at 12 months of fees, never for intent or gross negligence; consumers keep every statutory right). A lawyer's review of (5), (7) and (8) is still advised |
| Ending your use | `api/routes/personas.py` (persona delete); `api/routes/account_erase.py` |

## Where the links live

`src/lib/legal-routes.ts` holds both paths. The sign-up line
(`src/auth/sign-up.cloud.tsx`), the account menu (`src/components/shell/account-menu.tsx`)
and the legal page footer (`src/components/legal/legal-document.tsx`) read it.

VAT: the Terms say no VAT is added, because Hessnawi Solutions is not registered for VAT (owner, 2026-12-13, from the register extract). If the business registers for VAT, change the "Payment and tax" paragraph of `terms.ts` and check that every Stripe price is tax inclusive.
