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
make theirs part of their normal terms. Oracle's page could not be read. **Tavily and E2B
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
| What we collect | `api/db/models.py` (`users`, `messages`, `memory_chunks`, `graph_nodes`, `graph_node_versions`, `tasks`, `approval_*`, `turn_logs`, `audit_log`, `request_telemetry`, `wellbeing_disclosures`); `api/services/image_service.py` (EXIF strip); `packages/voice/src/persona_voice/model/transcript.py` (transcripts, no audio) |
| Legal bases | The data above; Article 9(2)(a) explicit consent: asked in the web app before the first chat there and again when the wording id changes (PR #85: `api/sensitive_data.py`, `components/profile/sensitive-data-consent-gate.tsx`, `components/settings/sensitive-data-consent-card.tsx`); connectors and the api never wait for the answer; recorded with its time and wording version, changeable in Settings; a user who declines can still chat and is processed the same way (D-OWNER-12-10-b (8); a lawyer should confirm the basis for that case and for the wellbeing marker); Article 22 (no automated decisions with legal effect) |
| AI models | `deploy/server/env/common.env.example` (the six model chains): every chain entry is an `openrouter/...` model (verified on the running server, 2026-12-10). The direct provider keys (Anthropic, DeepSeek, Groq, NVIDIA, Cloudflare) are configured but no chain, image chain or `PERSONA_AUTHORING_MODEL` names a direct model, so the page names no direct model provider; add a row if a chain ever does. `core/backends/openai_compat.py` (request body: no `user`; on paid plans `provider.data_collection: deny`, D-OWNER-12-10-b (15), PR #82: `core/backends/openrouter_data_policy.py`, `persona_runtime/tier.py`, and the plan gate in `api/services/model_tiers.py` through `entitled_plan_code` in `core/billing/plans.py`, so a pack buyer on the free plan and a subscriber whose payment failed get the free chains); the free chains (`:free` models, whose providers may keep or train on prompts); `api/config.py` and `core/stores/embedder.py` (local embeddings), `core/recall/config.py` (local reranker); `packages/runtime/src/persona_runtime/crisis_encoder.py` |
| Voice | Not live (2026-12-10): the section says "when voice launches". `packages/voice/src/persona_voice/stt/config.py`, `tts/config.py`; D-OWNER-12-10-b (12) (Gladia speech to text, ElevenLabs text to speech, Cartesia unused); `deploy/server/docker-compose.voice.yml`, `deploy/azure-voice/REQUIREMENTS.md` (the host is in Azure Belgium Central); `packages/web/src/lib/voice/tts.ts` (read aloud and dictation go through the same voice server). Rewrite the section in the present tense when voice launches |
| Who else gets your data | `deploy/server/hosts/oracle.env` (region); `packages/web/vercel.json` (region); `api/services/user_service.py`, `api/routes/clerk_webhook.py` (Clerk); `api/billing/gateway.py` (Stripe fields); `packages/connectors/` (Telegram, Discord, Slack, Postmark); `packages/web/src/lib/connectors/catalogue.ts` (which connectors are live); `core/tools/builtin/_search_providers.py`, `core/config.py` (web search: Tavily in production); `api/app.py` (E2B, enabled); `core/imagegen/config.py`, `api/imagegen/service.py` (images and the avatar made at persona create: Cloudflare Workers AI in production); `packages/connectors/` and `api.env.example` (Twilio for SMS and WhatsApp, "coming soon" in `catalogue.ts` until the Twilio senders exist); `api.env.example` (`PERSONA_MCP_OAUTH_GITHUB_*`, GitHub sign-in for MCP); `packages/web/src/components/chat/renderers/_pdf-view.tsx` (unpkg) |
| Transfers | The processor list above; each processor's Data Privacy Framework entry (dataprivacyframework.gov/list) or the SCCs in its DPA (D-OWNER-12-10-b (9)); each processor's DPA (see "The rule" above) |
| How long we keep it | `deploy/server/bin/backup.sh` (`KEEP_DAYS`, also pre-deploy dumps); `deploy/server/docker-compose.yml` and `bin/provision.sh` (log rotation by size, journald cap); `deploy/server/Caddyfile` (no access log); `api/config.py` (`billing_retention_years`); `api/services/account_erasure.py` (`retain_until`); D-ORCH-11-18-o and its amendment (5 years, Norway) |
| Deleting your data | `api/routes/memory.py` (correct, forget, preview); `api/routes/conversations.py` (`forget_memory`); `api/services/erasure_service.py` (persona erasure); `api/services/account_erasure.py`, `api/routes/account_erase.py`, `api/routes/clerk_webhook.py` (account erasure); D-R9-284-erase (7) (re-apply after restore, not built yet) |
| Wellbeing and safety | `core/wellbeing.py` (the five categories); `core/wellbeing_policy.py`; `packages/runtime/src/persona_runtime/safety_intercept.py` (crisis message); `packages/runtime/src/persona_runtime/initiative/pipeline.py` and D-ORCH-11-18-m (initiative gate; the disclosure marker ships with PR #40, and per (7) the crisis intercept writes no marker); D-OWNER-11-18 (16) (the "fine to bring this up" control, shipped in PR #44: see the next row) |
| Wellbeing and safety: the "fine to bring this up" sentence | `api/initiative/disclosures.py` (the per-conversation release); `api/initiative/wellbeing_gate.py` (`honour_releases`: what a release may draw on); `api/services/erasure_audit.py` (`scrub_setting_changes`: after erasure the `conversation.setting_changed` row is kept with its action, account id and time only, D-OWNER-12-10-b (18)); PR #44 |
| Your rights | Export does not exist yet (handled by email within one month); `api/routes/me.py` (profile edit) |
| Cookies and storage | `packages/web/src/i18n/config.ts` (`NEXT_LOCALE`); `localStorage` and `sessionStorage` keys in `packages/web/src`; `packages/web/package.json` and `src/app/layout.tsx` (no analytics; checked 2026-12-10); the marketing site at openpersonas.si and www (no analytics script, D-OWNER-12-10-b (17)) |
| Security | `packages/api/alembic/versions/` (row level security policies); `deploy/server/Caddyfile*` (TLS); `deploy/server/env/api.env.example` (`MCP_CREDENTIAL_KEY`); D-ORCH-11-18-i (secrets kept from tool processes) |
| Children | Minimum age 18 (D-OWNER-12-10-b (3)) |

The Backups paragraph under "Deleting your data" has no restore sentence on purpose
(D-OWNER-12-10-b (16)). Once the off-site erasure list exists (R9-303), add: "If we
restore a backup, we delete again everything that was deleted after it was made."

## Terms of Service (`terms.ts`)

| Section | Depends on |
| --- | --- |
| Who we are, Law and disputes | Owner facts; D-OWNER-11-18-b (3) (Norway); D-OWNER-12-10-b (4) (Oslo District Court, consumers keep their home courts) |
| Your account | `packages/web/src/auth/sign-up.cloud.tsx` (email, password, email code); minimum age 18 (D-OWNER-12-10-b (3)) |
| What Open Personas does | `core/initiative/` (initiative), approvals in `api/db/models.py`, connectors as above |
| What AI can get wrong | `safety_intercept.py` (crisis behaviour) |
| Your content | The no-training claim in the Privacy Policy |
| Credits, plans and payment | `core/billing/plans.py` (plans, packs, expiry, USD); `core/billing/metered.py` (no rollover); `core/billing/formula.py`; D-ORCH-11-18-h and D-ORCH-11-18-s (served model, failed attempts with tokens charged); `api/billing/autotopup.py`; `api/billing/gateway.py` (Stripe Tax, address); no VAT is added (see the VAT note at the end); `billing.*` keys in `packages/web/src/i18n/messages/en.json` |
| Cancelling and refunds | `api/billing/consent.py` (the wording versions), `components/settings/immediate-start-consent.tsx` and `auto-topup-card.tsx` (PR #83); `billing-plans.tsx` `planChangeNote` (one paid plan at a time, PR #86); `api/billing/gateway.py` (portal; the required immediate-start checkbox recorded in the checkout session metadata); `settings.deleteAccountRefund` in `en.json`; the private `docs/decisions/spec_M4.md` (packs not refundable outside withdrawal); D-OWNER-12-10-b (7) (14 days from purchase; refund of a pack's unused credits; a plan pro rata by the smaller of the unused share of the billing period and the unused share of its credits, coordinator ruling 2026-12-10) |
| Our responsibility to you | D-OWNER-12-10-b (5) (business users capped at 12 months of fees, never for intent or gross negligence; consumers keep every statutory right). A lawyer's review of (5), (7) and (8) is still advised |
| Ending your use | `api/routes/personas.py` (persona delete); `api/routes/account_erase.py` |

## Where the links live

`src/lib/legal-routes.ts` holds both paths. The sign-up line
(`src/auth/sign-up.cloud.tsx`), the account menu (`src/components/shell/account-menu.tsx`)
and the legal page footer (`src/components/legal/legal-document.tsx`) read it.

VAT: the Terms say no VAT is added, because Hessnawi Solutions is not registered for VAT (owner, 2026-12-13, from the register extract). If the business registers for VAT, change the "Payment and tax" paragraph of `terms.ts` and check that every Stripe price is tax inclusive.
