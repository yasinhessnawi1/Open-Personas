"use client";

import {
  Code2,
  Cpu,
  Save,
  Settings2,
  SlidersHorizontal,
  Sparkles,
} from "lucide-react";
import dynamic from "next/dynamic";
import { useTranslations } from "next-intl";
import { useCallback, useEffect, useRef, useState } from "react";
import { useAuth } from "@/auth";
import {
  AutonomyConsentSection,
  type AutonomyLevel,
} from "@/components/persona/autonomy-consent-section";
import { PersonaModelPicker } from "@/components/persona/persona-model-picker";
import { buttonVariants } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import type { ClarifyingQuestion } from "@/lib/api";
import { getModels, type ModelOption } from "@/lib/api/models-client";
import {
  docToYaml,
  type PersonaDoc,
  readIdentity,
  readPreferredModel,
  readStringList,
  writePreferredModel,
  writeStringList,
  yamlToDoc,
} from "@/lib/persona-draft";
import { rebasePersona } from "@/lib/persona-rebase";
import type { EditorSaveResult } from "@/lib/persona-save-version";
import { cn } from "@/lib/utils";
import { AvatarEditor } from "./avatar-editor";
import { ByoMcpManager } from "./byo-mcp-manager";
import {
  CollapsibleSection,
  SectionGroup,
  SectionTimelineNav,
} from "./collapsible-section";
import type { McpConnectionStatus } from "./mcp-connection-label";
import {
  MCP_CAPABILITIES_OFF,
  type McpCatalogEntry,
  type McpDeploymentCapabilities,
  PersonaForm,
} from "./persona-form";
import {
  applyRecommendation,
  recommendationApplied,
  SuggestCapabilities,
  type ToolRecommendation,
} from "./suggest-capabilities";

const AUTONOMY_LEVELS: readonly AutonomyLevel[] = [
  "cautious",
  "balanced",
  "decisive",
];

// Spec M1 (M1-T7) — the Model section self-fetches the catalog client-side,
// same Clerk JWT-template convention as VoiceSelector / SpecialitiesChooser /
// useApi().
const MODEL_TEMPLATE = process.env.NEXT_PUBLIC_CLERK_JWT_TEMPLATE;

/** Read the doc's autonomy field, defaulting to the schema default "cautious". */
function readAutonomy(doc: PersonaDoc): AutonomyLevel {
  const value = doc.autonomy;
  return typeof value === "string" &&
    (AUTONOMY_LEVELS as readonly string[]).includes(value)
    ? (value as AutonomyLevel)
    : "cautious";
}

// Monaco is lazy + client-only so it never enters the chat-page bundle (D-09-8).
const YAMLEditor = dynamic(() => import("./yaml-editor"), {
  ssr: false,
  loading: () => <Skeleton className="h-[440px] w-full rounded-md" />,
});

/** R9-359: `conflict` marks a save refused because the persona changed elsewhere;
 * `stored` is the YAML a versioned save stored. */
type SaveResult = EditorSaveResult;

/** How one round of saving ended (R9-359). */
type SaveOutcome =
  | { kind: "saved"; stored: boolean }
  | { kind: "conflict" }
  | { kind: "error"; error: string }
  | { kind: "failed" };

/**
 * The clarifying-questions + refinement seam (spec 10, D-10-2 / D-10-5). Present
 * only in the authoring wizard (not when editing an existing persona). Answering
 * a question re-generates the draft; the wizard owns the round counter and hides
 * this once `round >= maxRounds` (the server backstops the cap).
 */
export type Refinement = {
  questions: ClarifyingQuestion[];
  round: number;
  maxRounds: number;
  refining: boolean;
  onAnswer: (question: string, answer: string, currentYaml: string) => void;
};

/**
 * The shared persona editor (T08): structured form ⇄ Monaco YAML, kept in sync
 * with the parsed object as the single source of truth (D-09-9). A form edit
 * regenerates the YAML; a YAML edit re-parses into the form, and invalid YAML
 * surfaces an error while the form keeps its last valid state (save is blocked
 * until the YAML parses).
 */
export function PersonaEditor({
  initialDoc,
  tools,
  skills,
  mcpServers = [],
  mcpConnections = [],
  mcpCapabilities = MCP_CAPABILITIES_OFF,
  personaId,
  onSave,
  saveLabel,
  refinement,
  initialConsent,
  initialAvatarUrl,
  onConsentChange,
  autosave = false,
  onSaveStatus,
  onDocChange,
  hideAvatar = false,
  avatarUrlOverride,
  nav = true,
  sectionsOpen = false,
  onReload,
}: {
  initialDoc: PersonaDoc;
  tools: string[];
  skills: string[];
  // Spec 30 T11 — built-in MCP servers for the unified capability section.
  mcpServers?: McpCatalogEntry[];
  // N6 merge-back — per-assigned-server connection status (GET /personas/{id}/
  // mcp-connections), threaded to the form's apps chooser for the friendly
  // connection badge. Optional: the author/new flow (no persona yet) and any
  // fail-soft fetch (older api, community without the runtime) pass nothing.
  mcpConnections?: McpConnectionStatus[];
  // Spec N7 (D-N7-2) — which MCP mechanisms this deployment can run, threaded to
  // the form's apps chooser (adopt gate + image-toggle suppression). Optional,
  // defaults all-off (the pre-N7 behavior) so existing callers/tests are unchanged.
  mcpCapabilities?: McpDeploymentCapabilities;
  // Spec 30 T12 — the saved persona's id; enables the BYO-MCP manager (needs an
  // id to assign servers to). Absent in the author/new flow (no id yet). Spec 31
  // (D-31-X-autonomy-placement): also gates the autonomy + consent section —
  // when set with `onConsentChange`, the selector + toggle are surfaced (a
  // consent PATCH needs a persisted persona; the author/new flow omits them).
  personaId?: string;
  // The persona's avatar is carried on the YAML save's `avatar_url` field; the
  // editor tracks it out-of-band from the doc (it's a presentation field, not
  // schema). Absent in the author/new flow (the avatar auto-generates at create).
  // R9-359: `avatarUrl` is given only when the avatar was changed on this page.
  onSave: (yaml: string, avatarUrl?: string | null) => Promise<SaveResult>;
  saveLabel: string;
  refinement?: Refinement;
  initialConsent?: boolean | null;
  initialAvatarUrl?: string | null;
  onConsentChange?: (
    granted: boolean | null,
  ) => Promise<{ error: string } | undefined>;
  /** R11-B6 — the consolidated persona page: debounced save-on-change replaces
   * the Save button; status streams to the page's sticky bar. */
  autosave?: boolean;
  onSaveStatus?: (status: "saving" | "saved" | "error", error?: string) => void;
  /** Live doc echo for the page hero (name/role follow edits instantly). */
  onDocChange?: (doc: PersonaDoc) => void;
  /** The page hosts the avatar in its hero — suppress the inline block. */
  hideAvatar?: boolean;
  /** Controlled avatar (page-hosted AvatarEditor); rides the save unchanged. */
  avatarUrlOverride?: string | null;
  /** The kit page is a single column with a right rail — no timeline nav. */
  nav?: boolean;
  /** R11-B6 (owner-ruled): open every section card by default (Advanced stays
   * folded). The consolidated page sets this; the wizard keeps staged reveal. */
  sectionsOpen?: boolean;
  /** R9-359: the reload a save conflict offers (loads the latest version and
   * drops the edits here). Defaults to reloading the page. */
  onReload?: () => void;
}) {
  const t = useTranslations("author");
  const [doc, setDoc] = useState<PersonaDoc>(initialDoc);
  const [yamlText, setYamlText] = useState<string>(() => docToYaml(initialDoc));
  const [yamlError, setYamlError] = useState<string | null>(null);
  const [showYaml, setShowYaml] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  // R9-359: a save refused because the persona changed somewhere else in a
  // way that cannot be combined with the edits here. The edits stay.
  const [conflict, setConflict] = useState(false);
  const conflictRef = useRef<HTMLDivElement>(null);
  // Consent is a DB-backed tri-state persisted out-of-band from the YAML save
  // (PATCH /consent); autonomy rides the doc → YAML save like any other field.
  const [consent, setConsent] = useState<boolean | null>(
    initialConsent ?? null,
  );
  const [consentPending, setConsentPending] = useState(false);
  const [consentError, setConsentError] = useState<string | null>(null);
  // The avatar (a presentation field) rides the YAML save's `avatar_url`; a
  // replacement uploads immediately for preview and persists on Save.
  const [avatarUrl, setAvatarUrl] = useState<string | null>(
    initialAvatarUrl ?? null,
  );

  // Spec M1 (M1-T7) — the Model section's catalog (id/label/prices/recommended).
  // Self-fetched once (`scope=all`: the picker filters recommended-vs-all
  // locally, T7) — fail-open to `[]` on any transport/auth failure, so the
  // picker degrades to "Use tier default" only, never an error state (matches
  // T5's own fail-open contract). The token getter is held in a ref (not an
  // effect dependency): Clerk memoises it in production, but a fresh function
  // identity per render (as a test mock legitimately returns) would otherwise
  // re-run the effect every render (VoiceSelector's precedent for the same hazard).
  const { getToken } = useAuth();
  const getTokenRef = useRef(getToken);
  getTokenRef.current = getToken;
  const [models, setModels] = useState<ModelOption[]>([]);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const token = await getTokenRef.current(
          MODEL_TEMPLATE ? { template: MODEL_TEMPLATE } : undefined,
        );
        const list = await getModels(token, "all");
        if (!cancelled) setModels(list);
      } catch {
        if (!cancelled) setModels([]);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const onFormChange = useCallback(
    (next: PersonaDoc) => {
      setDoc(next);
      setYamlText(docToYaml(next));
      setYamlError(null);
      onDocChange?.(next);
    },
    [onDocChange],
  );

  const handleConsentChange = useCallback(
    async (granted: boolean | null) => {
      if (!onConsentChange) return;
      const prev = consent;
      setConsent(granted); // optimistic
      setConsentPending(true);
      setConsentError(null);
      try {
        const result = await onConsentChange(granted);
        if (result?.error) {
          setConsent(prev); // revert
          setConsentError(result.error);
        }
      } catch {
        setConsent(prev);
        setConsentError(t("saveFailed"));
      } finally {
        setConsentPending(false);
      }
    },
    [consent, onConsentChange, t],
  );

  const onYamlChange = useCallback(
    (text: string) => {
      setYamlText(text);
      try {
        const parsed = yamlToDoc(text);
        setDoc(parsed);
        setYamlError(null);
        onDocChange?.(parsed);
      } catch (e) {
        setYamlError((e as Error).message);
      }
    },
    [onDocChange],
  );

  // Spec 30 T11 — apply a recommender pick to the persona (skill → skills list;
  // MCP → mcp:<name> in tools; else tools), keeping the YAML buffer in sync.
  const currentCapabilities = useCallback(
    () => ({
      tools: readStringList(doc, "tools"),
      skills: readStringList(doc, "skills"),
    }),
    [doc],
  );
  const applyRec = useCallback(
    (rec: ToolRecommendation) => {
      const next = applyRecommendation(rec, currentCapabilities());
      onFormChange(
        writeStringList(
          writeStringList(doc, "tools", next.tools),
          "skills",
          next.skills,
        ),
      );
    },
    [doc, currentCapabilities, onFormChange],
  );
  const identity = readIdentity(doc);
  const suggestDescription = [identity.role, identity.background]
    .filter(Boolean)
    .join(". ")
    .trim();

  const effectiveAvatar =
    avatarUrlOverride !== undefined ? avatarUrlOverride : avatarUrl;

  // R9-359: one save in flight at a time, and the page follows what was stored.
  //
  // The document on screen descends from a stored version (`ancestor`). Each
  // save returns the YAML it stored, which can hold more than was sent: values
  // taken from a change made elsewhere (a tool allowed in chat, a voice picked
  // in the background) or defaults the server put back. When a save returns,
  // that is applied to the document on screen now (base: the document the save
  // sent, mine: the screen, theirs: the stored one), so the values show and what
  // the user typed since stays. Then, if the page changed meanwhile, the current
  // document is saved with the stamp that save returned. An edit made while a
  // save is in flight only marks the page dirty; nothing is queued.
  //
  // A path changed here and in what was stored, in different ways, is a real
  // conflict: the conflict choice shows and nothing is sent. The stored version
  // is kept aside (`latest`), and every later save first rebases the screen onto
  // it the same way, so undoing the clashing change lets the save go through.
  // The same holds in raw YAML mode, where the buffer the user is typing in is
  // never rewritten: what was stored is taken in at the next save instead.
  const docRef = useRef(doc);
  docRef.current = doc;
  const yamlTextRef = useRef(yamlText);
  yamlTextRef.current = yamlText;
  const yamlErrorRef = useRef(yamlError);
  yamlErrorRef.current = yamlError;
  const showYamlRef = useRef(showYaml);
  showYamlRef.current = showYaml;
  const avatarRef = useRef(effectiveAvatar);
  avatarRef.current = effectiveAvatar;
  const onSaveRef = useRef(onSave);
  onSaveRef.current = onSave;
  const onDocChangeRef = useRef(onDocChange);
  onDocChangeRef.current = onDocChange;
  // What the screen descends from, and the latest stored version. Equal unless
  // stored values are waiting to be taken in (raw YAML mode, or a conflict).
  const ancestor = useRef(yamlText);
  const latest = useRef(yamlText);
  // The screen YAML known to be stored as it is: autosave skips it.
  const savedScreen = useRef<string | null>(yamlText);
  // The avatar the stored persona has as far as this page knows: a save sends
  // the avatar only when the user changed it here, never an old one.
  const avatarStored = useRef(effectiveAvatar);
  const flight = useRef<Promise<SaveOutcome> | null>(null);
  const dirty = useRef(false);

  const showOnScreen = useCallback((next: PersonaDoc) => {
    const nextYaml = docToYaml(next);
    docRef.current = next;
    yamlTextRef.current = nextYaml;
    setDoc(next);
    setYamlText(nextYaml);
    onDocChangeRef.current?.(next);
    return nextYaml;
  }, []);

  // Apply what a save stored to the document on screen now.
  const followStored = useCallback(
    (sentScreen: string, stored: string): SaveOutcome => {
      const keepAside = () => {
        ancestor.current = sentScreen;
        latest.current = stored;
        savedScreen.current = null;
      };
      // The raw YAML buffer is the user's text, comments and all: not rewritten.
      if (showYamlRef.current || yamlErrorRef.current) {
        keepAside();
        setConflict(false);
        return { kind: "saved", stored: true };
      }
      let rebased: ReturnType<typeof rebasePersona>;
      try {
        rebased = rebasePersona(
          yamlToDoc(sentScreen),
          docRef.current,
          yamlToDoc(stored),
        );
      } catch {
        keepAside();
        setConflict(true);
        return { kind: "conflict" };
      }
      if (rebased.conflicts.length > 0) {
        keepAside();
        setConflict(true);
        return { kind: "conflict" };
      }
      const unchanged = yamlTextRef.current === sentScreen;
      ancestor.current = stored;
      latest.current = stored;
      setConflict(false);
      const shown =
        rebased.taken.length > 0
          ? showOnScreen(rebased.merged)
          : yamlTextRef.current;
      savedScreen.current = unchanged ? shown : null;
      return { kind: "saved", stored: true };
    },
    [showOnScreen],
  );

  const saveOnce = useCallback(async (): Promise<SaveOutcome> => {
    if (yamlErrorRef.current) return { kind: "saved", stored: false };
    const screen = yamlTextRef.current;
    const avatar = avatarRef.current;
    const avatarChanged = avatar !== avatarStored.current;
    const waiting = ancestor.current !== latest.current;
    // Autosave: nothing new to store.
    if (
      autosave &&
      !waiting &&
      !avatarChanged &&
      screen === savedScreen.current
    )
      return { kind: "saved", stored: false };
    // Known again only once this save is stored: a refused one leaves the page
    // unsaved, even when it is later edited back to what was loaded.
    savedScreen.current = null;
    let send = screen;
    if (waiting) {
      let rebased: ReturnType<typeof rebasePersona>;
      try {
        rebased = rebasePersona(
          yamlToDoc(ancestor.current),
          yamlToDoc(screen),
          yamlToDoc(latest.current),
        );
      } catch {
        setConflict(true);
        return { kind: "conflict" };
      }
      if (rebased.conflicts.length > 0) {
        setConflict(true);
        return { kind: "conflict" };
      }
      if (rebased.taken.length > 0) send = docToYaml(rebased.merged);
    }
    let result: SaveResult;
    try {
      result = await onSaveRef.current(send, avatarChanged ? avatar : null);
    } catch {
      return { kind: "failed" };
    }
    if (result && "error" in result) {
      if (result.conflict) {
        setConflict(true);
        return { kind: "conflict" };
      }
      return { kind: "error", error: result.error };
    }
    if (avatarChanged) avatarStored.current = avatar;
    // A save that reports no stored version (creating a persona) ends here.
    if (!result) {
      setConflict(false);
      return { kind: "saved", stored: false };
    }
    return followStored(screen, result.stored);
  }, [autosave, followStored]);

  // At most one save in flight. A request while one flies marks the page dirty
  // and gets that flight's outcome; the flight then saves the latest document
  // once more, with the stamp of the save that just returned.
  const requestSave = useCallback((): Promise<SaveOutcome> => {
    if (flight.current) {
      dirty.current = true;
      return flight.current;
    }
    const run = (async () => {
      let outcome: SaveOutcome;
      try {
        do {
          dirty.current = false;
          outcome = await saveOnce();
        } while (dirty.current && outcome.kind === "saved" && outcome.stored);
      } finally {
        flight.current = null;
        dirty.current = false;
      }
      return outcome;
    })();
    flight.current = run;
    return run;
  }, [saveOnce]);

  // The conflict choice takes focus when it appears, so it is seen and heard.
  useEffect(() => {
    if (!conflict) return;
    const banner = conflictRef.current;
    banner?.focus({ preventScroll: true });
    banner?.scrollIntoView?.({ block: "nearest", behavior: "smooth" });
  }, [conflict]);

  async function save() {
    if (yamlError) return;
    setSaving(true);
    setSaveError(null);
    const outcome = await requestSave();
    if (outcome.kind === "error") setSaveError(outcome.error);
    else if (outcome.kind === "failed") setSaveError(t("saveFailed"));
    if (!flight.current) setSaving(false);
  }

  // R11-B6, autosave: any change to the (valid) YAML or the avatar debounces
  // into the same single save; the page's sticky bar shows Saving… ⇄ All
  // changes saved ⇄ the honest error. First render never saves.
  const editSeq = useRef(0);
  const firstRender = useRef(true);
  const onSaveStatusRef = useRef(onSaveStatus);
  onSaveStatusRef.current = onSaveStatus;
  // biome-ignore lint/correctness/useExhaustiveDependencies: yamlText + avatar ARE the save inputs; refs carry the rest.
  useEffect(() => {
    if (!autosave) return;
    if (firstRender.current) {
      firstRender.current = false;
      return;
    }
    if (yamlError) return; // never persist a doc that doesn't parse
    // Stored values just put on screen are already stored (R9-359).
    if (
      yamlText === savedScreen.current &&
      effectiveAvatar === avatarStored.current
    )
      return;
    const seq = ++editSeq.current;
    onSaveStatusRef.current?.("saving");
    const timer = setTimeout(() => {
      void (async () => {
        const outcome = await requestSave();
        if (editSeq.current !== seq) return; // a newer edit reports instead
        const report = onSaveStatusRef.current;
        if (outcome.kind === "saved") report?.("saved");
        else if (outcome.kind === "conflict")
          report?.("error", t("conflictStatus"));
        else if (outcome.kind === "error") report?.("error", outcome.error);
        else report?.("error", t("saveFailed"));
      })();
    }, 800);
    return () => clearTimeout(timer);
  }, [autosave, yamlText, effectiveAvatar, yamlError]);

  return (
    <SectionGroup>
      <div
        className={
          nav ? "lg:grid lg:grid-cols-[14rem_1fr] lg:gap-6" : undefined
        }
      >
        {nav ? <SectionTimelineNav /> : null}
        <div className="flex min-w-0 flex-col gap-5">
          {conflict ? (
            <div
              ref={conflictRef}
              role="alert"
              tabIndex={-1}
              className="flex flex-col gap-3 rounded-lg border border-destructive/50 bg-destructive/5 p-4 outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <p className="type-body font-medium">{t("conflictTitle")}</p>
              <p className="text-sm text-muted-foreground">
                {t("conflictBody")}
              </p>
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  onClick={() =>
                    onReload ? onReload() : window.location.reload()
                  }
                  className={cn(buttonVariants({ size: "sm" }))}
                >
                  {t("conflictReload")}
                </button>
                <button
                  type="button"
                  onClick={() => setConflict(false)}
                  className={cn(
                    buttonVariants({ variant: "outline", size: "sm" }),
                  )}
                >
                  {t("conflictKeepEditing")}
                </button>
              </div>
            </div>
          ) : null}
          {/* Avatar — existing-persona edit only (upload needs a persisted id). */}
          {personaId && !hideAvatar ? (
            <AvatarEditor
              personaId={personaId}
              name={identity.name}
              avatarUrl={avatarUrl}
              onChange={setAvatarUrl}
            />
          ) : null}

          <PersonaForm
            doc={doc}
            onChange={onFormChange}
            tools={tools}
            skills={skills}
            mcpServers={mcpServers}
            mcpConnections={mcpConnections}
            mcpCapabilities={mcpCapabilities}
            personaId={personaId}
            openAll={sectionsOpen}
          />

          {/* Model — Spec M1 (M1-T7): pick a specific priced model for this
              persona, or leave it on the tier default. Rides
              `routing.preferred_model` (T1, additive-optional) — NOT the
              retired P9 tuning surface (P9-D-5): a direct model choice, not a
              tier/weights/budget dial. Renders in BOTH the create wizard and
              the edit flow (no personaId gate — the choice rides the YAML
              itself; no separate PATCH needed here). */}
          <CollapsibleSection
            id="model"
            title={t("modelTitle")}
            icon={Cpu}
            defaultOpen={sectionsOpen}
          >
            <p className="type-caption text-muted-foreground">
              {t("modelHint")}
            </p>
            <PersonaModelPicker
              models={models}
              value={readPreferredModel(doc)}
              onSelect={(id) => onFormChange(writePreferredModel(doc, id))}
            />
          </CollapsibleSection>

          {/* Autonomy + consent: existing-persona edit only (D-31-X-autonomy-placement). */}
          {personaId && onConsentChange ? (
            <CollapsibleSection
              id="autonomy"
              title={t("autonomyTitle")}
              icon={SlidersHorizontal}
              defaultOpen={sectionsOpen}
            >
              <AutonomyConsentSection
                autonomy={readAutonomy(doc)}
                onAutonomyChange={(level) =>
                  onFormChange({ ...doc, autonomy: level })
                }
                consent={consent}
                onConsentChange={(granted) => void handleConsentChange(granted)}
                pending={consentPending}
              />
              {consentError ? (
                <p className="mt-2 text-sm text-destructive">
                  {t("saveError", { error: consentError })}
                </p>
              ) : null}
            </CollapsibleSection>
          ) : null}

          <SuggestCapabilities
            description={suggestDescription}
            onApply={applyRec}
            isApplied={(rec) =>
              recommendationApplied(rec, currentCapabilities())
            }
          />

          {/* Spec-10 seam: clarifying questions + refinement (D-10-2 / D-10-5).
              Authoring-only; a collapsible section that opens by default so it
              is the second open card in the authoring flow. */}
          {refinement && refinement.round >= refinement.maxRounds ? (
            <p className="rounded-md border border-dashed px-3 py-2 text-xs text-muted-foreground">
              {t("refineLimitReached")}
            </p>
          ) : refinement && refinement.questions.length > 0 ? (
            <CollapsibleSection
              id="refine"
              title={t("questionsTitle")}
              defaultOpen
              icon={Sparkles}
              accent="var(--primary)"
            >
              <RefineQuestions refinement={refinement} currentYaml={yamlText} />
            </CollapsibleSection>
          ) : null}

          {/* Advanced options — BYO MCP servers + raw YAML, folded away so the
              main editor stays clean (Spec 35). Collapsed by default. */}
          <CollapsibleSection
            id="advanced"
            title={t("advancedTitle")}
            icon={Settings2}
          >
            {/* Raw YAML first: a fixed toggle position so it never drifts as the
                MCP list below grows for power users. */}
            <div className="flex flex-col gap-2">
              <button
                type="button"
                onClick={() => setShowYaml((v) => !v)}
                className="inline-flex w-fit items-center gap-1.5 text-sm text-muted-foreground hover:text-foreground"
              >
                <Code2 className="size-4" />
                {showYaml ? t("hideRawYaml") : t("editRawYaml")}
              </button>
              {showYaml ? (
                <>
                  <YAMLEditor value={yamlText} onChange={onYamlChange} />
                  {yamlError ? (
                    <p className="text-sm text-destructive">
                      {t("yamlInvalid", { error: yamlError })}
                    </p>
                  ) : null}
                </>
              ) : null}
            </div>
            {personaId ? (
              <div className="border-border border-t pt-4">
                <ByoMcpManager
                  personaId={personaId}
                  bare
                  oauthProviders={mcpCapabilities.oauthProviders}
                />
              </div>
            ) : null}
          </CollapsibleSection>

          {autosave ? null : (
            <div className="flex items-center justify-end gap-3">
              {saveError ? (
                <p className="flex-1 text-sm text-destructive">
                  {t("saveError", { error: saveError })}
                </p>
              ) : null}
              <button
                type="button"
                onClick={() => void save()}
                disabled={yamlError !== null}
                aria-busy={saving}
                className={cn(buttonVariants(), "gap-2")}
              >
                <Save className="size-4" />
                {saving ? t("saving") : saveLabel}
              </button>
            </div>
          )}
        </div>
      </div>
    </SectionGroup>
  );
}

function RefineQuestions({
  refinement,
  currentYaml,
}: {
  refinement: Refinement;
  currentYaml: string;
}) {
  const t = useTranslations("author");
  const [answers, setAnswers] = useState<Record<number, string>>({});

  return (
    <div className="flex flex-col gap-3">
      <p className="type-caption flex items-center gap-1.5 text-muted-foreground">
        <Sparkles className="size-3.5 text-primary" aria-hidden />
        {t("questionsHint", { max: refinement.maxRounds })}
      </p>
      <ul className="flex flex-col gap-2.5">
        {refinement.questions.map((q, i) => {
          const answer = answers[i] ?? "";
          return (
            <li
              key={`${q.section}-${q.question}`}
              className="flex flex-col gap-2 rounded-lg border border-border bg-muted/30 p-3"
            >
              <span className="type-body">
                <span className="type-caption mr-1.5 rounded border border-border bg-background px-1.5 py-0.5 font-mono uppercase text-muted-foreground">
                  {q.section}
                </span>
                {q.question}
              </span>
              <div className="flex items-end gap-2">
                <Textarea
                  rows={1}
                  value={answer}
                  onChange={(e) =>
                    setAnswers((a) => ({ ...a, [i]: e.target.value }))
                  }
                  placeholder={t("answerPlaceholder")}
                  className="min-h-9 resize-none bg-background"
                />
                <button
                  type="button"
                  disabled={refinement.refining || !answer.trim()}
                  onClick={() =>
                    refinement.onAnswer(q.question, answer.trim(), currentYaml)
                  }
                  className={cn(buttonVariants(), "shrink-0")}
                >
                  {refinement.refining ? t("refining") : t("applyAnswer")}
                </button>
              </div>
            </li>
          );
        })}
      </ul>
    </div>
  );
}
