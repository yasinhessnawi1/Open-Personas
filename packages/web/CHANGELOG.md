# Changelog, persona-web

All notable changes to `persona-web` are recorded here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
The project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Per-spec entries are added by the close-out phase of each spec. The authoritative
project-wide changelog lives at [`/CHANGELOG.md`](../../CHANGELOG.md); this file
mirrors only the `persona-web`-touching surface.

---

## [Unreleased]

### Added, the Privacy Policy and the Terms of Service (D-OWNER-11-18 (4))

- **`/legal/privacy` and `/legal/terms`**: public pages rendered by `LegalDocumentView` from
  `src/content/legal/privacy.ts` and `terms.ts` (title, version, date, contents, sections).
  The paths live in `src/lib/legal-routes.ts`; the sign-up line, the account menu (cloud only)
  and the legal page footer read them.
- **`check:copy`** now also gates `src/content/legal/*.ts` for dashes and banned vocabulary.
- **`src/content/legal/MAINTAINING.md`** maps each section to the files it depends on.

### Added, Memory, the interactive knowledge-graph UI (Spec K5)

- **`/memory` area**: a 2-D-canvas force-graph (graphology ForceAtlas2 in a Web Worker):
  pan/zoom/neighbourhood-highlight, node colour by the seven `NodeKind`s, typed-edge encoding
  (causal red+arrow · temporal green-dashed · entity gold-solid · semantic faint-dotted),
  degree-sized hubs, far-zoom Louvain LOD, collision-avoided degree-priority labels, zoom-to-fit.
- **Editorial detail panel**: kind icon-square, provenance-as-story with a persona avatar,
  evolution timeline, traversable typed-link rows (colour swatches), the K4 care mark,
  content-only correction (`PATCH`, title hidden), consequence delete (`DELETE`),
  "Open conversation". Search-to-fly (K1) with a "⏎ fly to" hint.
- **Windowed working set**: seed → focus-expansion (merge) → eviction cap (`window-ops`,
  unit-tested); never draws the whole graph.
- Nav is **availability-gated**; a distinct "Memory isn't available here" state where no graph
  store exists (vs the "no memories yet" invite). New deps: `graphology`, `-layout-forceatlas2`,
  `-communities-louvain`. Dev harness at `scratch/memory` (NODE_ENV-guarded).

### Fixed

- **A yes in the chat counts only for a question the page has shown (R9-405).** Every message
  now names the last message of the persona on the page. If a question arrived unseen, the
  persona asks it again and the page shows it.
- **Approve counts for the version on the card (R9-405).** When the action was edited in another
  tab, nothing runs and the card shows the new version.
- **Your time zone is saved** (R9-422): a headless `TimezoneSaver` in the app shell reads
  `GET /v1/me/profile` once and saves the browser's time zone with `PATCH /v1/me/profile`
  when none is saved. It never replaces a saved one, and writes nothing when the read fails.
- **Your time zone can be changed in Settings** (R9-422): a `TimezoneSetting` row in the
  Preferences card shows the saved zone, saves another one, and offers the browser's zone with
  one press when the two differ. The calendar (also in the chat panel) shows and books in the
  saved zone, and a one-time moment is read in the zone the form names, no longer in the
  browser's (`lib/timezone.ts`, `useSavedTimezone`). The new-task dialog does the same and
  names the zone. A time the clock change skips or repeats is booked as the server books it.

### Notification Coverage Completion (Spec P6)

- **Deep-link foundation**: `useNotify()`'s `NotifyOptions`/`NotificationEntry` gain
  an optional `href`; bell rows with an `href` render as keyboard-reachable anchors
  that route, mark themselves read, and close the panel. Added `markRead(id)` for
  single-entry read. Additive to Spec 35 (hrefless callers unchanged).
- **Low-balance-at-load**: a headless `LowBalanceWatcher` reads `GET /v1/me/credits`
  once per session; below the server-computed threshold (`low_balance && balance > 0`)
  it emits a persistent warning deep-linking to billing, at most once per session
  (`sessionStorage`-guarded). Best-effort; never disrupts load.
- **Durable, cross-device bell feed**: a `ServerNotificationsProvider` (mounted once)
  polls `GET /v1/me/notifications` on load / window focus / a light interval and
  surfaces the server-authored feed (run-terminal, persona-ready). The bell renders
  the **union** of this durable feed and the client-session low-balance advisory,
  newest-first, with deep-links. A newly-seen notification toasts once, suppressed
  for a run-terminal whose run is the current route (no double-signal); the bell
  entry lands regardless.
- **i18n**: `notifications.{run.*,persona.ready,personaFallback,lowBalance.*}` keys;
  server rows carry a locale-neutral `message_key` + `params`, resolved at render.

### Fixed

- **A message that could not be sent is kept and marked (R9-429)**: `useChat` marks both rows
  of the pair `unsent` (`lib/chat/unsent.ts`), and Retry and Edit on it send it again with its
  pictures and documents. A reload puts it back under the saved messages, unless the saved
  messages show that it arrived after all. `regenerate` and `editAndRerun` run the reply or the
  question that was pressed (`savedTailTarget`), and send nothing when that is no longer the
  last one; they used to fall back to whatever was. New wording is an unsent message until
  it is written into the edited row, and again once the API shows the old message in its
  place, because the turn ended without a word (`stillUnsent`, `editedFrom`). While the
  conversation is read first (20 seconds at most) it says "Sending" (`looking`). A reply whose stream broke off (`brokeOff`) is read again on Retry and on `online`
  before a new one is asked for.
- **The chat says why a message was refused (R9-430)**: `useChat` hands over what the request
  threw (`cause`) and whether the conversation was reloaded; `TurnErrorNotice` shows the API's
  own sentence through `readRefusal` (`lib/api/refusal.ts`), with a link to billing on a 402.
- **The Back button shows the whole conversation (R9-437)**: `useChat` reads the saved messages
  once when it opens and no turn is running. A message sent in the meantime wins.
- **What is typed in a chat survives (R9-432)**: `useDraft` keeps the message box per
  conversation in sessionStorage. `useWaitingMessages` keeps sent messages until the first
  frame of their answer (an edit until its turn ends), and puts them back as unsent rows,
  which a reload drops when they arrived (`lib/chat/drafts.ts`). A sign-out clears both in
  every tab. `useDebouncedSidebarRefresh` does nothing while the browser is offline, and
  `MeLiveRefresh` refreshes on `online`.
- **An answered question shows no buttons after a refresh (R9-441)**: a later message of the
  person decides (`isAnswered`), and "Enable it and retry" sends the message before the
  question, from the list.
- **An answer stands in the chat once when the connection drops (R9-442)**: `reattach` gives
  the bubble that broke off the id of the live turn instead of adding a second one.
- **Out of credits is said as such (R9-430)**: the persona wizard, "Suggest capabilities" and
  the new-task dialog show the API's own sentence with a link to billing (`readRefusal`,
  `RefusalText`), and name too many requests; `startTask` hands its refusal back instead of
  throwing, and `createPersona` answers in words instead of codes. `(app)/error.tsx` keeps
  the shell when a page fails. It and `global-error.tsx` retry with `unstable_retry`, which
  asks the server again.
- **The bell's own notices are kept per account (R9-435)**: `NotificationProvider` takes the
  signed-in `accountId` from `AppShell` and keeps them under that account's key
  (`lib/account-storage.ts`); signing out clears everything kept that way. The key all
  accounts shared is removed on the next visit.
- **A refused persona keeps its edits (R9-432)**: `AuthorWizard` hides the full editor while
  it creates instead of removing it, and a call that breaks ends in the editor with an error,
  which gets the focus. The description survives a reload through `useSessionText`, per
  account and per tab.
- **A refused delete is not reported as done (R9-434)**: the library card, the persona page,
  the file gallery and the episodic view read the API's answer before they say "deleted",
  "duplicated" or "forgotten". A copy whose answer got lost may be there, and is said so. A
  404 means already gone and only brings the view up to date. The memory panel unlocks Delete
  and Save after each delete.
- **Controls that wait for the mouse are there without one (R9-433)**: the message bar, the
  conversation menu, the lines of the persona form and the file tiles share one class,
  `reveal-on-hover` (`globals.css`). It hides a control only where there is a mouse, and lets
  no tap through while it is hidden. On a coarse pointer each target is 44 px.
- **Billing knows the balance from before a payment (R9-436)**: the purchase buttons keep it
  in `sessionStorage` when the buyer leaves for Stripe, the wallet takes it once on the way
  back and then removes `?checkout=success` from the address. Without a kept balance it
  reads for the same time and says nothing. The auto top-up switch reads the stored value
  again after a failed change.
- **Approving with changes says what happens (R9-431)**: the button is "Approve with my
  changes" with a hint about the changes that are asked again, and the card says "Approved
  with your edits." as soon as the server answers that it ran the edited version. After a
  lost answer to a change the inbox shows the stored version, and locks the card while the
  record cannot be read. Edits that did not go through stay open. A first load that failed
  has its own state with "Try again", and a list read from before a decision is read again.
- **Mermaid labels are SVG text (R9-438)**: the renderer starts Mermaid with
  `htmlLabels: false`, because `sanitizeSvg` removes a `foreignObject` with the words in it.
  The cleaning is unchanged.
- **The bell says when background work is paused for credits (R9-420)**: the new row
  `notifications.credits.paused` opens the billing page, and so do the auto top-up rows.
- **The bell has texts for the limit on background work (R9-094)**: a warning and a note, with
  the credits as dollars and the end of the month as a date. The server sends them only with
  the limit switched on, which is off by default.
- **Usage shows the whole month in dollars (R9-094)**: on a metered install the card reads
  `GET /v1/me/usage/month` instead of the newest 50 rows of the ledger, with a line for
  what background work took. `surfaceKey` learned every reason that ended in "Other", and
  `task_leg_background` counts as background work. Self-hosted keeps the ledger view.
- **Usage has the limit for background work (R9-094)**: `BackgroundLimitSetting` shows the
  amount, "Continue this month" while work is paused, and the switch. It shows only what the
  server has stored, and reads the month again when an answer got lost. `as_of` in the answer
  keeps a page that was read earlier from replacing a saved choice. Without a limit, which
  is the default, the card is as before. The bell's rows about it link to `/settings#usage`.
- **Usage names days in the person's own time zone (R9-094)**: it uses the zone saved in the
  profile, and UTC when there is none.
- **The calendar can say that a routine was skipped (R9-094)**: the new history status
  `skipped` reads "Skipped, background work was paused". The server sends it only with the
  limit for background work switched on, which is off by default.
- **An approval whose answer got lost is looked up (R9-417)**: when the request to decide
  fails, `ApprovalsInbox` reads the approval again. It shows what the record says, says
  "That didn't go through" only while the approval still waits, and says that it cannot
  tell when the record cannot be read either.
- **A task or file that cannot start says why (R9-469).** On a self-hosted SQLite install no
  worker runs background jobs. The New task dialog and Turn into file now show the API's own
  sentence, and the dialog keeps what you typed. So do the New routine dialog and a task for
  later (R9-476), and a refused reply to a task stays in its box.

---

## [0.15.0]: 2026-06-07

> Subsumes Spec F4 (rich-output UI surface) + Spec F3 (file-input UI surface) + the Spec 19 amendment chain entry 18 (low-balance warning UI). Capability-UI specs built entirely from F2 primitives consuming Spec 12 / 13 / 14 / 15 / 16 / 17 / 06 / 08 contracts. **599 vitest tests across 54 files** (F3 baseline 400 → +199 from F4 work).

### Added (Spec 19 amendment, chain entry 18)

- **L6a (chain 18) D-19-X-low-balance-warning-ui**: credits-balance read surfaces a low-balance UI cue when the API's `CreditsResponse.low_balance` field is true (under-10 000 threshold per D-11-12). Banner placement matches F2 platform shell conventions; routes blocked at 402 surface the cue + retry-after copy. Closed-spec additive extension; no Spec 09 / Spec 11 reopen.

### Added (Spec F4, Rich-Output UI Surface, Phase 5 complete; Phase 6 pending operator-pass + sign-off)

- **`OutputContent` discriminated union + Zod schema** at [`src/lib/api/output-content.ts`](src/lib/api/output-content.ts): six variants (`inline-image` / `inline-chart` / `download-doc` / `result-block` / `working` / `failure`) with `kind` discriminator; `.strict()` per variant mirrors Pydantic `extra="forbid"`. D-F4-X-renderer-normaliser-shape.
- **chat + run normalisers via shared `_classify.ts`** at [`src/lib/normalisers/`](src/lib/normalisers/): `chatSseToOutputContent(event)` and `runEventToOutputContent(event)` produce IDENTICAL OutputContent for the same produced_file payload. Transport-shape leakage stops here (D-09-1).
- **`RunStep.outputs` view-time derivation** in [`src/lib/run.ts`](src/lib/run.ts): `runViewFromEvents` accumulates per-step `outputs: OutputContent[]` from tool_calling + tool_result events; no backend `Step` schema change (D-F4-X-output-derivation-shape).
- **F4 renderer set** at [`src/components/chat/output/`](src/components/chat/output/): `<InlineVisual>` (R-F4-4 one-component with intent prop) + `<DownloadChip>` (Bearer-auth blob download) + `<ResultBlock>` (monospace + truncation + collapsible Shiki code via React.lazy + Suspense) + `<WorkingState>` (F1 ToolRunningIndicator visual reused verbatim) + `<OutputDispatcher>` + `<OutputList>` (six-variant exhaustive switch + path-traversal defence-in-depth) + `<ImageLightbox>`.
- **MessageElement + StepCard surface integration**: `message-element.tsx` InterleavedContent emits dispatcher per recognized capability tool alongside ToolCallCard; `step-card.tsx` consumes derived `step.outputs` via `<OutputList>`. SAME renderer set across both surfaces.
- **`<AuthedImage>` F2 promotion**: strangler-fig move to `src/components/ui/authed-image.tsx`; re-export shim at the F3 path preserves all existing imports (D-F4-X-authedimage-f2-promotion).
- **Structural invariants test surface** at [`src/components/chat/output/__tests__/structural-invariants.test.tsx`](src/components/chat/output/__tests__/structural-invariants.test.tsx): six cross-cutting assertions: dispatcher exhaustiveness, 1MB-stays-by-reference (F3 T22 mirror), single-renderer-set parity across transports, path-traversal swap-to-failure, cross-surface DOM identity, dispatch-table parity with R-F4-1. 35 tests.
- **Playwright scaffold** at [`e2e/f4-rich-output.spec.ts`](e2e/f4-rich-output.spec.ts): 8 journeys (7 acceptance criteria coverage + 1 structural invariant journey); CSA-3 operator-passed at sign-off.

### Added (Spec F3, File-Input UI Surface, Phase 5 complete; Phase 6 pending operator-pass + sign-off)

- **Composer file-attach surface**: single attach control with content-type dispatch (D-F3-1); image preview tray; conversation-scoped document panel (D-F3-2 chip-only); inline image render in sent message bubbles via Bearer-authed blob URLs; at-send `NoVisionErrorBanner` safety net; deployment-honest no-vision tooltip on the disabled attach button.
- **Composer state slice + upload orchestration** at [`src/components/chat/composer/use-composer-attachments.ts`](src/components/chat/composer/use-composer-attachments.ts): image-attached state + per-image upload progress + per-image retry/remove. Conversation-switch state reset via sole-dep `useEffect(() => setAttachedImages([]), [conversationId])`.
- **Shared multipart upload service** at [`src/lib/upload.ts`](src/lib/upload.ts): `uploadImage(personaId, file, ...)` + `uploadDocument(personaId, conversationId, file, ...)`. XMLHttpRequest for byte-level upload progress; AbortController with two-phase early-exit; Bearer token + structured ApiError mapping.
- **`useAuthedImageBlobUrl` hook** at [`src/lib/hooks/use-authed-image-blob-url.ts`](src/lib/hooks/use-authed-image-blob-url.ts): fetch with Bearer auth, blob → `URL.createObjectURL`. Full 4-behaviour discipline asserted in tests.
- **`useObjectURL` hook** at [`src/lib/hooks/use-object-url.ts`](src/lib/hooks/use-object-url.ts): composer-local preview URL lifecycle with full 3-transition cleanup discipline per D-F3-X-preview-cleanup-discipline.
- **`useChat.send` strangler-fig extension** at [`src/lib/hooks/use-chat.ts`](src/lib/hooks/use-chat.ts): accepts optional `attachedImages: ImageRef[]`; threads them into `PostMessageRequest.images`. SSE consumption + `RunEvent` envelope + error-toast routing + reconnect behaviour ALL UNCHANGED.
- **F3-local composer components** at [`src/components/chat/composer/`](src/components/chat/composer/): `<ComposerAttachControl>`, `<ComposerImagePreview>`, `<DocumentChip>`, `<ConversationDocumentList>`, `<NoVisionErrorBanner>`.
- **`gen-api.sh` surgical fix** at [`scripts/gen-api.sh`](scripts/gen-api.sh): `PYTHONPATH` workaround for the Spec 01 D-01-9 hidden-`_editable_impl_` `.pth` skip on uv 0.6.x + CPython 3.13.
- **`src/lib/api/limits.ts`**: API-sourced caps with `// API source: <file>:<line>` comments on every constant.
- **Structural defence tests** at [`src/lib/hooks/use-chat-body-size.test.ts`](src/lib/hooks/use-chat-body-size.test.ts): three STRUCTURAL regression tests enforce Concern #4 store-by-reference invariant: 4×1MB-ref message body < 2 KB; text-only body < 500 B; body size linear in reference count.

### Inherited (prior versions)

The 0.15.0 anchor subsumes the persona-web Spec F2 close-out (`[persona-web 0.13.0]` 2026-06-06 in the project-wide CHANGELOG): component system + platform shell, the retokenised UI primitive kit (T03-T12), persona-identity components (T13-T16), measured-locked streaming-text renderer (T17), platform shell + layout primitives (T19-T20), interaction patterns (T21-T23), theme + i18n sweep (T24-T25), six rebuilt screens (T26-T31), and the component reference + Storybook defer artifact + criterion-#11 evidence package. Plus Spec 10 authoring draft + refine UI seam and Spec 09 web-app foundation (auth, chat keystone, run viewer, authoring marquee, settings, landing, i18n).
