/**
 * R9-359: the persona page saves the whole persona, so each save carries the
 * stamp of the version it edits and the API refuses a stale one (409
 * `persona_changed_elsewhere`). These tests drive the real editor with the real
 * saver (`versionedSaver` over `savePersonaInline`) against a stand-in API that
 * keeps a stamp and refuses a stale one, as the route does.
 *
 * The rules under test: at most one save is in flight; an edit made meanwhile
 * only marks the page dirty; when the save returns, what it actually sent and
 * what was stored are applied to the document on screen now (a value from
 * elsewhere that clashes with an edit made since is a real conflict; on a clash
 * with the server's own rewrite the screen wins), and then, however the save
 * ended, a dirty page is saved once more. A real conflict shows the conflict
 * choice and sends nothing. A retry refused again is a race: the page tries
 * again by itself, twice at most.
 */
import { act, fireEvent, render, waitFor } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useAvatarEdits } from "@/components/persona/use-avatar-edits";
import messages from "@/i18n/messages/en.json";
import { savePersonaInline } from "@/lib/persona-actions";
import {
  docToYaml,
  type PersonaDoc,
  readIdentity,
  readStringList,
  writeStringList,
  yamlToDoc,
} from "@/lib/persona-draft";
import { versionedSaver } from "@/lib/persona-save-version";
import { PersonaEditor } from "./persona-editor";

const api = vi.hoisted(() => ({ PATCH: vi.fn(), GET: vi.fn() }));
vi.mock("@/lib/api/server", () => ({
  serverApi: async () => ({ PATCH: api.PATCH, GET: api.GET }),
}));
vi.mock("next/navigation", () => ({ redirect: vi.fn() }));
vi.mock("@clerk/nextjs", () => ({
  useAuth: () => ({ getToken: async () => null }),
}));
vi.mock("@/lib/api/models-client", () => ({
  getModels: vi.fn(async () => []),
}));
vi.mock("./byo-mcp-manager", () => ({ ByoMcpManager: () => null }));
vi.mock("./suggest-capabilities", () => ({
  SuggestCapabilities: () => null,
  applyRecommendation: () => ({ tools: [], skills: [] }),
  recommendationApplied: () => false,
}));
// The form is only the input surface here: a name field and a tools field that
// write the document the way the real form does.
vi.mock("./persona-form", async (importActual) => {
  const actual = await importActual<typeof import("./persona-form")>();
  const draft = await import("@/lib/persona-draft");
  return {
    ...actual,
    PersonaForm: ({
      doc,
      onChange,
    }: {
      doc: PersonaDoc;
      onChange: (next: PersonaDoc) => void;
    }) => (
      <div>
        <input
          aria-label="name"
          value={draft.readIdentity(doc).name}
          onChange={(e) =>
            onChange({
              ...doc,
              identity: {
                ...(doc.identity as object),
                name: e.target.value,
              },
            })
          }
        />
        <input
          aria-label="tools"
          value={draft.readStringList(doc, "tools").join(",")}
          onChange={(e) =>
            onChange(
              draft.writeStringList(
                doc,
                "tools",
                e.target.value ? e.target.value.split(",") : [],
              ),
            )
          }
        />
      </div>
    ),
  };
});
// Monaco does not run under jsdom: the raw YAML editor is a plain text area.
vi.mock("./yaml-editor", () => ({
  default: ({
    value,
    onChange,
  }: {
    value: string;
    onChange: (v: string) => void;
  }) => (
    <textarea
      aria-label="raw yaml"
      value={value}
      onChange={(e) => onChange(e.target.value)}
    />
  ),
}));

const DOC: PersonaDoc = {
  schema_version: "1.0",
  identity: { name: "Astrid", role: "assistant" },
  tools: [],
};
const copy = messages.author;

type Body = {
  yaml: string;
  avatar_url?: string | null;
  expected_updated_at?: string;
};

function respond(status: number, data?: unknown, error?: unknown) {
  return { data, error, response: new Response(null, { status }) };
}

/**
 * The stand-in API. It keeps the stored YAML, its stamp (`s<n>`) and the
 * avatar; refuses a stale stamp with 409; re-adds the default tools to what it
 * stores, as `_guard_default_capabilities` does; and with `legacy` it is the API
 * from before R9-359, which refuses the unknown `expected_updated_at` with 422.
 */
function standIn(
  opts: {
    doc?: PersonaDoc;
    defaults?: string[];
    legacy?: boolean;
    avatar?: string | null;
    /** A save of an empty name is refused with 422, as the schema does. */
    validate?: boolean;
  } = {},
) {
  const state = {
    yaml: docToYaml(opts.doc ?? DOC),
    stamp: 0,
    avatar: opts.avatar ?? null,
  };
  const bodies: Body[] = [];
  const written: PersonaDoc[] = [];
  const holds = new Map<number, Promise<void>>();
  const fails = new Set<number>();
  const refusals = new Map<number, number>();
  // How many reads of the stored persona are followed at once by another
  // change elsewhere, so the save retried after them is refused again.
  const race = { left: 0 };
  api.PATCH.mockReset();
  api.GET.mockReset();
  api.PATCH.mockImplementation(async (_path: string, init: { body: Body }) => {
    const n = bodies.push(init.body);
    const hold = holds.get(n);
    if (hold) await hold;
    if (fails.has(n)) throw new Error("network");
    const refusal = refusals.get(n);
    if (refusal) return respond(refusal, undefined, { detail: "not now" });
    const { yaml, expected_updated_at, avatar_url } = init.body;
    if (opts.validate && !readIdentity(yamlToDoc(yaml)).name) {
      return respond(422, undefined, {
        error: "validation_error",
        detail: [
          {
            type: "string_too_short",
            loc: ["identity", "name"],
            msg: "String should have at least 1 character",
            input: "",
            ctx: { min_length: 1 },
          },
        ],
      });
    }
    if (opts.legacy && "expected_updated_at" in init.body) {
      return respond(422, undefined, {
        error: "validation_error",
        detail: [
          {
            type: "extra_forbidden",
            loc: ["body", "expected_updated_at"],
            msg: "Extra inputs are not permitted",
          },
        ],
      });
    }
    if (
      expected_updated_at !== undefined &&
      expected_updated_at !== `s${state.stamp}`
    ) {
      return respond(409, undefined, {
        error: "persona_changed_elsewhere",
        detail: "this persona changed somewhere else after it was loaded",
      });
    }
    let stored = yaml;
    const tools = readStringList(yamlToDoc(yaml), "tools");
    const missing = (opts.defaults ?? []).filter((d) => !tools.includes(d));
    if (missing.length > 0)
      stored = docToYaml(
        writeStringList(yamlToDoc(yaml), "tools", [...tools, ...missing]),
      );
    written.push(yamlToDoc(stored));
    state.yaml = stored;
    state.stamp += 1;
    if (avatar_url) state.avatar = avatar_url;
    return respond(200, { yaml: stored, updated_at: `s${state.stamp}` });
  });
  api.GET.mockImplementation(async () => {
    const res = respond(200, {
      yaml: state.yaml,
      updated_at: `s${state.stamp}`,
    });
    if (race.left > 0) {
      race.left -= 1;
      state.stamp += 1;
    }
    return res;
  });
  return {
    state,
    race,
    /** PATCH number `n` (1 based) fails as a lost connection does. */
    fail(n: number) {
      fails.add(n);
    },
    /** PATCH number `n` (1 based) is answered with this status. */
    answer(n: number, status: number) {
      refusals.set(n, status);
    },
    bodies,
    written,
    stored: () => yamlToDoc(state.yaml),
    /** Something else changes the persona (a grant in chat, a voice pick). */
    elsewhere(change: (doc: PersonaDoc) => PersonaDoc) {
      state.yaml = docToYaml(change(yamlToDoc(state.yaml)));
      state.stamp += 1;
    },
    /** PATCH number `n` (1 based) waits for the returned release. */
    hold(n: number): () => void {
      let release: () => void = () => {};
      holds.set(
        n,
        new Promise<void>((resolve) => {
          release = resolve;
        }),
      );
      return release;
    },
  };
}

function grant(tool: string) {
  return (doc: PersonaDoc) =>
    writeStringList(doc, "tools", [...readStringList(doc, "tools"), tool]);
}

function rename(name: string) {
  return (doc: PersonaDoc) => ({
    ...doc,
    identity: { ...(doc.identity as object), name },
  });
}

function renderEditor(
  props: Partial<React.ComponentProps<typeof PersonaEditor>> = {},
  loaded: PersonaDoc = DOC,
) {
  const onSave = versionedSaver(
    (yaml, avatar, base) => savePersonaInline("persona_1", yaml, avatar, base),
    { yaml: docToYaml(loaded), updatedAt: "s0" },
  );
  const onSaveStatus = vi.fn();
  const view = render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <PersonaEditor
        initialDoc={loaded}
        tools={[]}
        skills={[]}
        onSave={onSave}
        onSaveStatus={onSaveStatus}
        saveLabel="Save"
        autosave
        personaId="persona_1"
        hideAvatar
        onReload={vi.fn()}
        {...props}
      />
    </NextIntlClientProvider>,
  );
  const field = (label: string) =>
    view.getByLabelText(label) as HTMLInputElement;
  return {
    ...view,
    onSaveStatus,
    name: () => field("name").value,
    tools: () => field("tools").value,
    type: (label: string, value: string) =>
      fireEvent.change(field(label), { target: { value } }),
  };
}

const settle = () => new Promise((resolve) => setTimeout(resolve, 1000));
const LONG = { timeout: 4000 };

describe("PersonaEditor saves one at a time and follows what was stored (R9-359)", () => {
  beforeEach(() => {
    api.PATCH.mockReset();
    api.GET.mockReset();
  });

  it("a. typing during a rebased save: the next PATCH carries the grant and the new typing", async () => {
    const server = standIn();
    server.elsewhere(grant("web_search"));
    const releaseRetry = server.hold(2);
    const view = renderEditor();

    view.type("name", "Astrid Renamed");
    await waitFor(() => expect(server.bodies).toHaveLength(2), LONG);
    view.type("name", "Astrid Renamed Again");
    await settle();
    // The edit only marked the page dirty: nothing else went out.
    expect(server.bodies).toHaveLength(2);
    releaseRetry();

    await waitFor(() => expect(server.written).toHaveLength(2), LONG);
    expect(server.written[0]).toMatchObject({
      identity: { name: "Astrid Renamed" },
      tools: ["web_search"],
    });
    expect(server.written[1]).toMatchObject({
      identity: { name: "Astrid Renamed Again" },
      tools: ["web_search"],
    });
    expect(server.bodies[2].expected_updated_at).toBe("s2");
    expect(view.tools()).toBe("web_search");
    expect(view.name()).toBe("Astrid Renamed Again");
    await settle();
    expect(server.bodies).toHaveLength(3);
    expect(view.queryByText(copy.conflictTitle)).not.toBeInTheDocument();
  });

  it("b. a tool removed while the save after a rebase is in flight stays removed", async () => {
    const server = standIn();
    server.elsewhere(grant("web_search"));
    const releaseRetry = server.hold(2);
    const releaseNext = server.hold(3);
    const view = renderEditor();

    // Save A: refused, rebased, its retry held in flight.
    view.type("name", "Astrid Renamed");
    await waitFor(() => expect(server.bodies).toHaveLength(2), LONG);
    view.type("name", "Astrid Renamed Again");
    await settle();
    // A returns: the grant shows, and the next save goes out.
    releaseRetry();
    await waitFor(() => expect(view.tools()).toBe("web_search"), LONG);
    await waitFor(() => expect(server.bodies).toHaveLength(3), LONG);
    // Before it returns the user removes the granted tool.
    view.type("tools", "");
    await settle();
    expect(server.bodies).toHaveLength(3);
    releaseNext();

    await waitFor(() => expect(server.bodies).toHaveLength(4), LONG);
    await waitFor(() => expect(server.written).toHaveLength(3), LONG);
    expect(view.tools()).toBe("");
    expect(server.written[2]).toMatchObject({
      identity: { name: "Astrid Renamed Again" },
      tools: [],
    });
    expect(server.stored().tools).toEqual([]);
    await settle();
    expect(view.tools()).toBe("");
    expect(server.bodies).toHaveLength(4);
    expect(view.queryByText(copy.conflictTitle)).not.toBeInTheDocument();
  });

  it("c. a removal after a single rebased save is kept", async () => {
    const server = standIn();
    server.elsewhere(grant("web_search"));
    const view = renderEditor();

    view.type("name", "Astrid Renamed");
    await waitFor(() => expect(view.tools()).toBe("web_search"), LONG);
    await settle();
    // Showing what was stored saves nothing more.
    expect(server.bodies).toHaveLength(2);

    view.type("tools", "");
    await waitFor(() => expect(server.written).toHaveLength(2), LONG);
    expect(server.stored()).toMatchObject({
      identity: { name: "Astrid Renamed" },
      tools: [],
    });
    expect(view.tools()).toBe("");
  });

  it("d. adding a tool while another was granted elsewhere stores and shows both", async () => {
    const server = standIn();
    server.elsewhere(grant("web_search"));
    const view = renderEditor();

    view.type("tools", "datetime");

    await waitFor(() => expect(server.written).toHaveLength(1), LONG);
    expect(server.stored().tools).toEqual(["datetime", "web_search"]);
    await waitFor(() => expect(view.tools()).toBe("datetime,web_search"));
    expect(view.queryByText(copy.conflictTitle)).not.toBeInTheDocument();
    expect(view.onSaveStatus).toHaveBeenLastCalledWith("saved");
  });

  it("e. the same field changed on both sides is a conflict: nothing sent, edits kept", async () => {
    const server = standIn();
    server.elsewhere(rename("Astrid Elsewhere"));
    const view = renderEditor();

    view.type("name", "Astrid Here");

    expect(
      await view.findByText(copy.conflictTitle, {}, LONG),
    ).toBeInTheDocument();
    expect(server.written).toHaveLength(0);
    expect(server.bodies).toHaveLength(1);
    expect(view.name()).toBe("Astrid Here");
    expect(server.stored()).toMatchObject({
      identity: { name: "Astrid Elsewhere" },
    });
    expect(view.onSaveStatus).toHaveBeenLastCalledWith(
      "error",
      copy.conflictStatus,
    );
  });

  it("a default tool the server puts back shows at once, and the next edit saves without a conflict", async () => {
    const loaded = { ...DOC, tools: ["file_read"] };
    const server = standIn({ doc: loaded, defaults: ["file_read"] });
    const view = renderEditor({}, loaded);

    view.type("tools", "");
    await waitFor(() => expect(view.tools()).toBe("file_read"), LONG);
    await settle();
    view.type("tools", "file_read,web_search");

    await waitFor(() => expect(server.written).toHaveLength(2), LONG);
    await settle();
    expect(server.bodies).toHaveLength(2);
    expect(yamlToDoc(server.bodies[1].yaml).tools).toEqual([
      "file_read",
      "web_search",
    ]);
    expect(view.queryByText(copy.conflictTitle)).not.toBeInTheDocument();
  });

  it("an API from before the version check: saves once more without the stamp, then never sends it", async () => {
    const server = standIn({ legacy: true });
    const view = renderEditor();

    view.type("name", "Astrid Renamed");
    await waitFor(() => expect(server.written).toHaveLength(1), LONG);
    expect(server.bodies[0].expected_updated_at).toBe("s0");
    expect("expected_updated_at" in server.bodies[1]).toBe(false);
    await waitFor(() =>
      expect(view.onSaveStatus).toHaveBeenLastCalledWith("saved"),
    );

    view.type("name", "Astrid Renamed Again");
    await waitFor(() => expect(server.written).toHaveLength(2), LONG);
    expect(server.bodies).toHaveLength(3);
    expect("expected_updated_at" in server.bodies[2]).toBe(false);
    expect(server.stored()).toMatchObject({
      identity: { name: "Astrid Renamed Again" },
    });
  });

  it("sends the avatar only when it was changed on this page, so a newer one is never written over", async () => {
    const server = standIn({ avatar: "workspace/old.png" });
    server.elsewhere(grant("web_search"));
    // A newly generated avatar was stored after the page loaded.
    server.state.avatar = "workspace/generated.png";
    let setAvatar: (url: string | null) => void = () => {};
    function Page() {
      const [avatar, set] = useState<string | null>("workspace/old.png");
      setAvatar = set;
      return (
        <NextIntlClientProvider locale="en" messages={messages}>
          <PersonaEditor
            initialDoc={DOC}
            tools={[]}
            skills={[]}
            onSave={onSave}
            saveLabel="Save"
            autosave
            hideAvatar
            avatarUrlOverride={avatar}
          />
        </NextIntlClientProvider>
      );
    }
    const onSave = versionedSaver(
      (yaml, avatar, base) =>
        savePersonaInline("persona_1", yaml, avatar, base),
      { yaml: docToYaml(DOC), updatedAt: "s0" },
    );
    const view = render(<Page />);
    const name = () => view.getByLabelText("name") as HTMLInputElement;

    // A rebased save (refused, then retried) of a name edit.
    fireEvent.change(name(), { target: { value: "Astrid Renamed" } });
    await waitFor(() => expect(server.written).toHaveLength(1), LONG);
    expect(server.bodies.every((b) => !("avatar_url" in b))).toBe(true);
    expect(server.state.avatar).toBe("workspace/generated.png");

    // The user uploads a new avatar here: that save carries it, once.
    act(() => setAvatar("workspace/upload.png"));
    await waitFor(() => expect(server.written).toHaveLength(2), LONG);
    expect(server.bodies.at(-1)?.avatar_url).toBe("workspace/upload.png");
    expect(server.state.avatar).toBe("workspace/upload.png");

    fireEvent.change(name(), { target: { value: "Astrid Again" } });
    await waitFor(() => expect(server.written).toHaveLength(3), LONG);
    expect("avatar_url" in (server.bodies.at(-1) as Body)).toBe(false);
  });

  it("the Save button waits for the save in flight, then saves the latest", async () => {
    const server = standIn();
    const release = server.hold(1);
    const view = renderEditor({ autosave: false });

    view.type("name", "Astrid One");
    fireEvent.click(view.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(server.bodies).toHaveLength(1));
    view.type("name", "Astrid Two");
    fireEvent.click(view.getByRole("button", { name: /Save|Saving/ }));
    await settle();
    expect(server.bodies).toHaveLength(1);
    release();

    await waitFor(() => expect(server.written).toHaveLength(2), LONG);
    expect(server.bodies[1].expected_updated_at).toBe("s1");
    expect(server.stored()).toMatchObject({ identity: { name: "Astrid Two" } });
  });
});

describe("the conflict choice (R9-359)", () => {
  beforeEach(() => {
    api.PATCH.mockReset();
    api.GET.mockReset();
  });

  it("shows plain words that do not make reloading the only way, and takes focus after a press of Save", async () => {
    const server = standIn();
    server.elsewhere(rename("Astrid Elsewhere"));
    const view = renderEditor({ autosave: false });

    view.type("name", "Astrid Here");
    fireEvent.click(view.getByRole("button", { name: "Save" }));
    const title = await view.findByText(copy.conflictTitle, {}, LONG);
    const banner = title.closest('[role="alert"]') as HTMLElement;

    expect(banner).toHaveTextContent(copy.conflictBody);
    expect(copy.conflictBody).not.toMatch(/until you reload/i);
    expect(copy.conflictBody).toMatch(/undo/i);
    await waitFor(() => expect(document.activeElement).toBe(banner));
  });

  it("a conflict from an autosave leaves focus in the field being typed in", async () => {
    const server = standIn();
    server.elsewhere(rename("Astrid Elsewhere"));
    const view = renderEditor();
    const name = view.getByLabelText("name") as HTMLInputElement;
    name.focus();

    view.type("name", "Astrid Here");
    const title = await view.findByText(copy.conflictTitle, {}, LONG);

    expect(title.closest('[role="alert"]')).not.toBeNull();
    await settle();
    expect(document.activeElement).toBe(name);
  });

  it("typing in a field while a pressed Save is in flight keeps focus there when the conflict appears", async () => {
    const server = standIn();
    server.elsewhere(rename("Astrid Elsewhere"));
    const release = server.hold(1);
    const view = renderEditor({ autosave: false });

    view.type("name", "Astrid Here");
    fireEvent.click(view.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(server.bodies).toHaveLength(1), LONG);
    const tools = view.getByLabelText("tools") as HTMLInputElement;
    tools.focus();
    view.type("tools", "web_search");
    release();

    await view.findByText(copy.conflictTitle, {}, LONG);
    await settle();
    expect(document.activeElement).toBe(tools);
  });

  it("goes away when a later save succeeds", async () => {
    const server = standIn();
    server.elsewhere(rename("Astrid Elsewhere"));
    const view = renderEditor();

    view.type("name", "Astrid Here");
    await view.findByText(copy.conflictTitle, {}, LONG);
    // Undoing the clashing change lets the next save through.
    view.type("name", "Astrid");

    await waitFor(() => expect(server.written).toHaveLength(1), LONG);
    await waitFor(() =>
      expect(view.queryByText(copy.conflictTitle)).not.toBeInTheDocument(),
    );
    expect(view.name()).toBe("Astrid Elsewhere");
    expect(view.onSaveStatus).toHaveBeenLastCalledWith("saved");
  });

  it("keep editing closes the message and leaves the edits as they are", async () => {
    const server = standIn();
    server.elsewhere(rename("Astrid Elsewhere"));
    const view = renderEditor();

    view.type("name", "Astrid Here");
    await view.findByText(copy.conflictTitle, {}, LONG);
    fireEvent.click(
      view.getByRole("button", { name: copy.conflictKeepEditing }),
    );

    await waitFor(() =>
      expect(view.queryByText(copy.conflictTitle)).not.toBeInTheDocument(),
    );
    expect(view.name()).toBe("Astrid Here");
  });

  it("reload calls the page's reload", async () => {
    const server = standIn();
    server.elsewhere(rename("Astrid Elsewhere"));
    const onReload = vi.fn();
    const view = renderEditor({ onReload });

    view.type("name", "Astrid Here");
    await view.findByText(copy.conflictTitle, {}, LONG);
    fireEvent.click(view.getByRole("button", { name: copy.conflictReload }));
    expect(onReload).toHaveBeenCalledTimes(1);
  });

  it("an ordinary error shows no conflict message", async () => {
    const onSave = vi.fn(async () => ({ error: "bad field" }));
    const view = renderEditor({ onSave, autosave: false });

    fireEvent.click(view.getByRole("button", { name: "Save" }));

    expect(await view.findByText(/bad field/)).toBeInTheDocument();
    expect(view.queryByText(copy.conflictTitle)).not.toBeInTheDocument();
  });
});

describe("raw YAML mode (R9-359)", () => {
  beforeEach(() => {
    api.PATCH.mockReset();
    api.GET.mockReset();
  });

  it("keeps the user's text as typed and applies taken values at the next save", async () => {
    const server = standIn();
    server.elsewhere(grant("web_search"));
    const view = renderEditor();

    fireEvent.click(view.getByRole("button", { name: copy.editRawYaml }));
    const area = (await view.findByLabelText(
      "raw yaml",
      {},
      LONG,
    )) as HTMLTextAreaElement;
    const typed = `# my own note\n${docToYaml({
      ...DOC,
      identity: { name: "Astrid Raw", role: "assistant" },
    })}`;
    fireEvent.change(area, { target: { value: typed } });

    await waitFor(() => expect(server.written).toHaveLength(1), LONG);
    expect(server.written[0]).toMatchObject({
      identity: { name: "Astrid Raw" },
      tools: ["web_search"],
    });
    await settle();
    // The buffer is the user's: not rewritten, comment and all.
    expect(area.value).toBe(typed);
    expect(server.bodies).toHaveLength(2);

    const more = typed.replace("Astrid Raw", "Astrid Raw Two");
    fireEvent.change(area, { target: { value: more } });
    await waitFor(() => expect(server.written).toHaveLength(2), LONG);
    expect(server.written[1]).toMatchObject({
      identity: { name: "Astrid Raw Two" },
      tools: ["web_search"],
    });
    expect(area.value).toBe(more);
    expect(readIdentity(server.stored()).name).toBe("Astrid Raw Two");
  });
});

describe("a save that ends while the user typed (R9-359)", () => {
  beforeEach(() => {
    api.PATCH.mockReset();
    api.GET.mockReset();
  });

  it("the server putting back a default tool during an edit is not a conflict, and the next save carries the edit", async () => {
    const loaded = { ...DOC, tools: ["file_read", "calc"] };
    const server = standIn({ doc: loaded, defaults: ["file_read"] });
    const release = server.hold(1);
    const view = renderEditor({}, loaded);

    view.type("tools", "calc");
    await waitFor(() => expect(server.bodies).toHaveLength(1), LONG);
    view.type("tools", "calc,web_search");
    await settle();
    release();

    await waitFor(() => expect(server.written).toHaveLength(2), LONG);
    expect(yamlToDoc(server.bodies[1].yaml).tools).toEqual([
      "calc",
      "web_search",
      "file_read",
    ]);
    expect(server.stored().tools).toEqual(["calc", "web_search", "file_read"]);
    await settle();
    expect(view.queryByText(copy.conflictTitle)).not.toBeInTheDocument();
    expect(view.tools()).toBe("calc,web_search,file_read");
    expect(view.onSaveStatus).toHaveBeenLastCalledWith("saved");
  });

  it("A. typing during a save that fails on the network is saved right after", async () => {
    const server = standIn();
    server.fail(1);
    const release = server.hold(1);
    const view = renderEditor();

    view.type("name", "Astrid One");
    await waitFor(() => expect(server.bodies).toHaveLength(1), LONG);
    view.type("name", "Astrid Two");
    await settle();
    release();

    await waitFor(() => expect(server.written).toHaveLength(1), LONG);
    expect(server.written[0]).toMatchObject({
      identity: { name: "Astrid Two" },
    });
    await waitFor(() =>
      expect(view.onSaveStatus).toHaveBeenLastCalledWith("saved"),
    );
  });

  it("a failed save hands the page a retry that saves the same edit (R9-367)", async () => {
    const server = standIn();
    server.fail(1);
    const view = renderEditor();

    view.type("name", "Astrid One");
    await waitFor(
      () =>
        expect(view.onSaveStatus).toHaveBeenLastCalledWith(
          "error",
          copy.saveFailed,
          expect.any(Function),
        ),
      LONG,
    );
    const retry = view.onSaveStatus.mock.lastCall?.[2] as () => void;
    act(() => retry());

    expect(view.onSaveStatus).toHaveBeenLastCalledWith("saving");
    await waitFor(() =>
      expect(view.onSaveStatus).toHaveBeenLastCalledWith("saved"),
    );
    expect(server.bodies).toHaveLength(2);
    expect(server.stored()).toMatchObject({ identity: { name: "Astrid One" } });
  });

  it.each([500, 503, 429])(
    "a %i can work later, so the page may try the same save again",
    async (status) => {
      const server = standIn();
      server.answer(1, status);
      const view = renderEditor();

      view.type("name", "Astrid One");
      await waitFor(
        () =>
          expect(view.onSaveStatus).toHaveBeenLastCalledWith(
            "error",
            "not now",
            expect.any(Function),
          ),
        LONG,
      );
      act(() => (view.onSaveStatus.mock.lastCall?.[2] as () => void)());

      await waitFor(() =>
        expect(view.onSaveStatus).toHaveBeenLastCalledWith("saved"),
      );
      expect(server.bodies).toHaveLength(2);
    },
  );

  it.each([400, 403, 404, 409, 422])(
    "a %i is a refusal: the same save is not offered again",
    async (status) => {
      const server = standIn();
      server.answer(1, status);
      const view = renderEditor();

      view.type("name", "Astrid One");
      await waitFor(
        () =>
          expect(view.onSaveStatus).toHaveBeenLastCalledWith(
            "error",
            "not now",
          ),
        LONG,
      );
    },
  );

  it("an empty line says to fill it in, and filling it in saves by itself", async () => {
    const server = standIn({ validate: true });
    const view = renderEditor();

    view.type("name", "");
    await waitFor(
      () =>
        expect(view.onSaveStatus).toHaveBeenLastCalledWith(
          "error",
          "Not saved. Fill in the empty line.",
        ),
      LONG,
    );
    view.type("name", "Astrid Filled");

    await waitFor(
      () => expect(view.onSaveStatus).toHaveBeenLastCalledWith("saved"),
      LONG,
    );
    expect(server.stored()).toMatchObject({
      identity: { name: "Astrid Filled" },
    });
  });

  it("a retry while the raw YAML is invalid says why nothing is sent, and mending it saves", async () => {
    const server = standIn();
    server.fail(1);
    const view = renderEditor();
    view.type("name", "Astrid One");
    await waitFor(
      () =>
        expect(view.onSaveStatus).toHaveBeenLastCalledWith(
          "error",
          copy.saveFailed,
          expect.any(Function),
        ),
      LONG,
    );
    const retry = view.onSaveStatus.mock.lastCall?.[2] as () => void;
    fireEvent.click(view.getByRole("button", { name: copy.editRawYaml }));
    const area = (await view.findByLabelText(
      "raw yaml",
      {},
      LONG,
    )) as HTMLTextAreaElement;
    const valid = area.value;
    fireEvent.change(area, { target: { value: `${valid}\n: [` } });

    act(() => retry());

    expect(view.onSaveStatus).toHaveBeenLastCalledWith(
      "error",
      "Not saved. Fix the raw YAML first.",
    );
    expect(server.bodies).toHaveLength(1);
    fireEvent.change(area, { target: { value: valid } });
    await waitFor(
      () => expect(view.onSaveStatus).toHaveBeenLastCalledWith("saved"),
      LONG,
    );
    expect(server.stored()).toMatchObject({ identity: { name: "Astrid One" } });
  });

  it("B. a valid name typed during a save refused for an empty name is sent, and the old error goes", async () => {
    const server = standIn({ validate: true });
    const release = server.hold(1);
    const view = renderEditor();

    view.type("name", "");
    await waitFor(() => expect(server.bodies).toHaveLength(1), LONG);
    view.type("name", "Astrid Valid");
    await settle();
    release();

    await waitFor(() => expect(server.written).toHaveLength(1), LONG);
    expect(server.written[0]).toMatchObject({
      identity: { name: "Astrid Valid" },
    });
    await waitFor(() =>
      expect(view.onSaveStatus).toHaveBeenLastCalledWith("saved"),
    );
  });

  it("C. the undo typed during a save that ends in a conflict is sent and resolves it", async () => {
    const server = standIn();
    server.elsewhere(rename("Astrid Elsewhere"));
    const release = server.hold(1);
    const view = renderEditor();

    view.type("name", "Astrid Here");
    await waitFor(() => expect(server.bodies).toHaveLength(1), LONG);
    view.type("name", "Astrid");
    await settle();
    release();

    await waitFor(() => expect(server.written).toHaveLength(1), LONG);
    expect(server.stored()).toMatchObject({
      identity: { name: "Astrid Elsewhere" },
    });
    await waitFor(() => expect(view.name()).toBe("Astrid Elsewhere"), LONG);
    expect(view.queryByText(copy.conflictTitle)).not.toBeInTheDocument();
    await waitFor(() =>
      expect(view.onSaveStatus).toHaveBeenLastCalledWith("saved"),
    );
  });

  it("a keystroke handled as the stored values arrive builds on them, so a grant is never dropped", async () => {
    const server = standIn();
    server.elsewhere(grant("web_search"));
    let typed = false;
    const view = renderEditor({
      onDocChange: (next) => {
        // The same tick the save's stored values reach the screen.
        if (typed || !readStringList(next, "tools").includes("web_search"))
          return;
        typed = true;
        fireEvent.change(view.getByLabelText("name"), {
          target: { value: "Astrid Renamed Again" },
        });
      },
    });

    view.type("name", "Astrid Renamed");
    await waitFor(() => expect(typed).toBe(true), LONG);
    await waitFor(() => expect(server.written).toHaveLength(2), LONG);
    expect(server.written[1]).toMatchObject({
      identity: { name: "Astrid Renamed Again" },
      tools: ["web_search"],
    });
    expect(view.tools()).toBe("web_search");
    expect(view.name()).toBe("Astrid Renamed Again");
  });

  it("a retry refused again is a race: it says not saved yet and tries once more by itself", async () => {
    const server = standIn();
    server.elsewhere(grant("web_search"));
    server.race.left = 1;
    const view = renderEditor();

    view.type("name", "Astrid Renamed");
    await waitFor(() => expect(server.bodies).toHaveLength(2), LONG);
    await waitFor(() => expect(server.written).toHaveLength(1), LONG);
    expect(server.bodies).toHaveLength(4);
    expect(server.written[0]).toMatchObject({
      identity: { name: "Astrid Renamed" },
      tools: ["web_search"],
    });
    expect(view.onSaveStatus.mock.calls.map(([s]) => s)).not.toContain("error");
    expect(view.queryByText(copy.conflictTitle)).not.toBeInTheDocument();
    await waitFor(() =>
      expect(view.onSaveStatus).toHaveBeenLastCalledWith("saved"),
    );
  });

  it("after two automatic tries that race again it shows the plain error, and the next edit tries again", async () => {
    const server = standIn();
    server.elsewhere(grant("web_search"));
    server.race.left = 99;
    const view = renderEditor();

    view.type("name", "Astrid Renamed");
    await waitFor(
      () =>
        expect(view.onSaveStatus).toHaveBeenLastCalledWith(
          "error",
          copy.saveFailed,
          expect.any(Function),
        ),
      { timeout: 8000 },
    );
    expect(server.bodies).toHaveLength(6);
    expect(view.queryByText(copy.conflictTitle)).not.toBeInTheDocument();
    await settle();
    await settle();
    expect(server.bodies).toHaveLength(6);

    server.race.left = 0;
    view.type("name", "Astrid Renamed Again");
    await waitFor(() => expect(server.written).toHaveLength(1), LONG);
    expect(server.written[0]).toMatchObject({
      identity: { name: "Astrid Renamed Again" },
      tools: ["web_search"],
    });
  }, 15000);
});

describe("leaving raw YAML mode (R9-359)", () => {
  beforeEach(() => {
    api.PATCH.mockReset();
    api.GET.mockReset();
  });

  it("puts the stored values that were waiting on the form", async () => {
    const server = standIn();
    server.elsewhere(grant("web_search"));
    const view = renderEditor();

    fireEvent.click(view.getByRole("button", { name: copy.editRawYaml }));
    const area = (await view.findByLabelText(
      "raw yaml",
      {},
      LONG,
    )) as HTMLTextAreaElement;
    fireEvent.change(area, {
      target: {
        value: docToYaml({
          ...DOC,
          identity: { name: "Astrid Raw", role: "assistant" },
        }),
      },
    });
    await waitFor(() => expect(server.written).toHaveLength(1), LONG);
    await settle();
    fireEvent.click(view.getByRole("button", { name: copy.hideRawYaml }));

    await waitFor(() => expect(view.tools()).toBe("web_search"));
    expect(view.name()).toBe("Astrid Raw");
    await settle();
    expect(server.bodies).toHaveLength(2);
    expect(view.queryByText(copy.conflictTitle)).not.toBeInTheDocument();
  });

  it("while a save is on its way does not bring back a tool switched off elsewhere", async () => {
    const doc: PersonaDoc = { ...DOC, tools: ["file_read"] };
    const server = standIn({ doc });
    const view = renderEditor({}, doc);
    fireEvent.click(view.getByRole("button", { name: copy.editRawYaml }));
    const area = await view.findByLabelText("raw yaml", {}, LONG);
    const typeRaw = (name: string) =>
      fireEvent.change(area, {
        target: { value: docToYaml(rename(name)(doc)) },
      });
    server.elsewhere(grant("send_email"));
    typeRaw("Astrid A");
    await waitFor(() => expect(server.written).toHaveLength(1), LONG);
    await settle();
    server.elsewhere((d) => writeStringList(d, "tools", ["file_read"]));
    const release = server.hold(3);
    typeRaw("Astrid B");
    await waitFor(() => expect(server.bodies).toHaveLength(3), LONG);

    fireEvent.click(view.getByRole("button", { name: copy.hideRawYaml }));
    release();

    await waitFor(() => expect(server.written.length).toBeGreaterThan(1), LONG);
    await settle();
    expect(readStringList(server.stored(), "tools")).toEqual(["file_read"]);
    expect(readIdentity(server.stored()).name).toBe("Astrid B");
    expect(view.tools()).toBe("file_read");
    expect(view.name()).toBe("Astrid B");
    expect(view.queryByText(copy.conflictTitle)).not.toBeInTheDocument();
  });
});

describe("a regenerated avatar (R9-359)", () => {
  beforeEach(() => {
    api.PATCH.mockReset();
    api.GET.mockReset();
  });

  it("is treated as stored, so an upload whose save failed is never sent over it", async () => {
    const server = standIn({ avatar: "workspace/old.png" });
    server.fail(1);
    let change: (url: string | null, how?: "uploaded" | "stored") => void =
      () => {};
    let shown: string | null = null;
    const onSave = versionedSaver(
      (yaml, avatar, base) =>
        savePersonaInline("persona_1", yaml, avatar, base),
      { yaml: docToYaml(DOC), updatedAt: "s0" },
    );
    function Page() {
      const avatar = useAvatarEdits("workspace/old.png");
      change = avatar.onChange;
      shown = avatar.shown;
      return (
        <NextIntlClientProvider locale="en" messages={messages}>
          <PersonaEditor
            initialDoc={DOC}
            tools={[]}
            skills={[]}
            onSave={onSave}
            saveLabel="Save"
            autosave
            hideAvatar
            personaId="persona_1"
            avatarUrlOverride={avatar.edit}
            storedAvatarUrl={avatar.stored}
          />
        </NextIntlClientProvider>
      );
    }
    const view = render(<Page />);

    // An upload whose save is lost on the network.
    act(() => change("workspace/upload.png", "uploaded"));
    await waitFor(() => expect(server.bodies).toHaveLength(1), LONG);
    await settle();
    // A regeneration is stored by the API, then the user edits the name.
    act(() => change("workspace/generated.png", "stored"));
    server.state.avatar = "workspace/generated.png";
    expect(shown).toBe("workspace/generated.png");
    await settle();
    fireEvent.change(view.getByLabelText("name"), {
      target: { value: "Astrid Renamed" },
    });

    await waitFor(
      () => expect(readIdentity(server.stored()).name).toBe("Astrid Renamed"),
      LONG,
    );
    expect(server.bodies[0].avatar_url).toBe("workspace/upload.png");
    expect(server.bodies.slice(1).every((b) => !("avatar_url" in b))).toBe(
      true,
    );
    expect(server.state.avatar).toBe("workspace/generated.png");
  });
});

describe("review lows (R9-359)", () => {
  beforeEach(() => {
    api.PATCH.mockReset();
    api.GET.mockReset();
  });

  it("an edit undone within the autosave wait leaves the status on saved", async () => {
    const server = standIn();
    const view = renderEditor();

    view.type("name", "Astrid X");
    view.type("name", "Astrid");
    await settle();

    expect(view.onSaveStatus).toHaveBeenLastCalledWith("saved");
    expect(server.bodies.length).toBeLessThanOrEqual(1);
  });

  it("a failed read of the stored version during a rebase is retried, not shown as a conflict", async () => {
    const server = standIn();
    server.elsewhere(grant("web_search"));
    api.GET.mockImplementationOnce(async () =>
      respond(503, undefined, { error: "unavailable", detail: "try again" }),
    );
    const view = renderEditor();

    view.type("name", "Astrid Renamed");
    await waitFor(() => expect(server.written).toHaveLength(1), LONG);
    expect(server.written[0]).toMatchObject({
      identity: { name: "Astrid Renamed" },
      tools: ["web_search"],
    });
    expect(view.queryByText(copy.conflictTitle)).not.toBeInTheDocument();
    expect(view.onSaveStatus.mock.calls.map(([s]) => s)).not.toContain("error");
    await waitFor(() =>
      expect(view.onSaveStatus).toHaveBeenLastCalledWith("saved"),
    );
  });

  it("a regeneration that lands while an upload's save is in flight is never sent back", async () => {
    const server = standIn({ avatar: "workspace/old.png" });
    const release = server.hold(1);
    let change: (url: string | null, how?: "uploaded" | "stored") => void =
      () => {};
    const onSave = versionedSaver(
      (yaml, avatar, base) =>
        savePersonaInline("persona_1", yaml, avatar, base),
      { yaml: docToYaml(DOC), updatedAt: "s0" },
    );
    function Page() {
      const avatar = useAvatarEdits("workspace/old.png");
      change = avatar.onChange;
      return (
        <NextIntlClientProvider locale="en" messages={messages}>
          <PersonaEditor
            initialDoc={DOC}
            tools={[]}
            skills={[]}
            onSave={onSave}
            saveLabel="Save"
            autosave
            hideAvatar
            personaId="persona_1"
            avatarUrlOverride={avatar.edit}
            storedAvatarUrl={avatar.stored}
          />
        </NextIntlClientProvider>
      );
    }
    render(<Page />);

    act(() => change("workspace/upload.png", "uploaded"));
    await waitFor(() => expect(server.bodies).toHaveLength(1), LONG);
    act(() => change("workspace/generated.png", "stored"));
    server.state.avatar = "workspace/generated.png";
    await settle();
    release();
    await settle();
    await settle();

    expect(server.bodies[0].avatar_url).toBe("workspace/upload.png");
    expect(
      server.bodies.some((b) => b.avatar_url === "workspace/generated.png"),
    ).toBe(false);
  });

  it("a create is never repeated: an edit and a Save press during its flight call onSave once", async () => {
    let finish: () => void = () => {};
    const onSave = vi.fn(
      () =>
        new Promise<undefined>((resolve) => {
          finish = () => resolve(undefined);
        }),
    );
    const view = renderEditor({
      autosave: false,
      personaId: undefined,
      onSave,
    });

    view.type("name", "Astrid One");
    fireEvent.click(view.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));
    view.type("name", "Astrid Two");
    fireEvent.click(view.getByRole("button", { name: /Save|Saving/ }));
    await act(async () => finish());
    await settle();

    expect(onSave).toHaveBeenCalledTimes(1);
  });

  it("after a failed create a later Save press sends the latest edits", async () => {
    const onSave = vi
      .fn()
      .mockResolvedValueOnce({ error: "bad field" })
      .mockResolvedValueOnce(undefined);
    const view = renderEditor({
      autosave: false,
      personaId: undefined,
      onSave,
    });

    view.type("name", "Astrid One");
    fireEvent.click(view.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));
    await settle();
    view.type("name", "Astrid Two");
    fireEvent.click(view.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(2));
    expect(readIdentity(yamlToDoc(onSave.mock.calls[1][0])).name).toBe(
      "Astrid Two",
    );
  });
});

describe("a hologram the server made arrives (HG0)", () => {
  // As the server stores it: only what the model wrote, so a lathe without a
  // size, parts without a place, and a glow of 1 spelled out.
  const MADE = {
    figure: "made",
    design: {
      name: "an old lighthouse",
      parts: [
        {
          shape: "lathe",
          profile: [
            [0.3, -0.7],
            [0.2, 0.5],
          ],
        },
        { shape: "ball", size: [0.2, 0.2, 0.2], glow: 1 },
        {
          shape: "tube",
          path: [
            [0, 0, 0],
            [0.5, 0.2, 0],
          ],
          turn: [0, 0, 0],
        },
      ],
    },
  };
  const make = (doc: PersonaDoc): PersonaDoc => ({
    ...doc,
    identity: { ...(doc.identity as object), hologram: MADE },
  });
  const hologramOf = (doc: PersonaDoc) =>
    (doc.identity as { hologram?: unknown }).hologram;

  function open(props: Partial<React.ComponentProps<typeof PersonaEditor>>) {
    const saver = versionedSaver(
      (yaml, avatar, base) =>
        savePersonaInline("persona_1", yaml, avatar, base),
      { yaml: docToYaml(DOC), updatedAt: "s0" },
    );
    const onDocChange = vi.fn();
    const onSaveStatus = vi.fn();
    const editor = (more: typeof props) => (
      <NextIntlClientProvider locale="en" messages={messages}>
        <PersonaEditor
          initialDoc={DOC}
          tools={[]}
          skills={[]}
          onSave={saver}
          onDocChange={onDocChange}
          onSaveStatus={onSaveStatus}
          saveLabel="Save"
          autosave
          personaId="persona_1"
          hideAvatar
          {...props}
          {...more}
        />
      </NextIntlClientProvider>
    );
    const view = render(editor({}));
    const arrival = {
      saver,
      read: async () => {
        const { data } = await api.GET();
        return { yaml: data.yaml, updatedAt: data.updated_at };
      },
    };
    return {
      ...view,
      arrival,
      onSaveStatus,
      shown: () => hologramOf(onDocChange.mock.lastCall?.[0] ?? DOC),
      update: (more: typeof props) => view.rerender(editor(more)),
      type: (label: string, value: string) =>
        fireEvent.change(view.getByLabelText(label), { target: { value } }),
    };
  }

  it("shows it without saving, and later edits are stored with it", async () => {
    const server = standIn();
    const view = open({});
    server.elsewhere(make);
    view.update({ arrival: view.arrival });
    await waitFor(() => expect(view.shown()).toEqual(MADE));
    await settle();
    expect(server.bodies).toHaveLength(0);
    expect(view.onSaveStatus.mock.lastCall?.[0] ?? "saved").toBe("saved");

    view.type("name", "Astrid Renamed");
    await waitFor(() => expect(server.written).toHaveLength(1), LONG);
    expect(server.bodies).toHaveLength(1); // the first try: its stamp is known
    expect(server.stored()).toMatchObject({
      identity: { name: "Astrid Renamed", hologram: MADE },
    });
    expect(view.queryByText(copy.conflictTitle)).not.toBeInTheDocument();
  });

  it("does not replace the one the user picked just before", async () => {
    const server = standIn();
    const view = open({});
    server.elsewhere(make);
    const pick = { hologramEdit: { figure: "oak" as const } };
    view.update(pick);
    view.update({ ...pick, arrival: view.arrival });
    await waitFor(() => expect(server.written).toHaveLength(1), LONG);
    await settle();
    expect(hologramOf(server.stored())).toEqual({ figure: "oak" });
    expect(view.shown()).toEqual({ figure: "oak" });
    expect(view.queryByText(copy.conflictTitle)).not.toBeInTheDocument();
  });

  it("keeps an edit whose save is in flight when it arrives", async () => {
    const server = standIn();
    const release = server.hold(1);
    const view = open({});
    view.type("name", "Astrid Renamed");
    await waitFor(() => expect(server.bodies).toHaveLength(1), LONG);
    server.elsewhere(make);
    view.update({ arrival: view.arrival });
    release();
    await waitFor(() => expect(view.shown()).toEqual(MADE), LONG);
    await settle();
    expect(server.stored()).toMatchObject({
      identity: { name: "Astrid Renamed", hologram: MADE },
    });
    expect(view.queryByText(copy.conflictTitle)).not.toBeInTheDocument();
  });

  it("leaves broken raw YAML as typed, and writes a pick once it is whole", async () => {
    const server = standIn();
    const view = open({});
    fireEvent.click(view.getByRole("button", { name: copy.editRawYaml }));
    const raw = () => view.getByLabelText("raw yaml") as HTMLTextAreaElement;
    await view.findByLabelText("raw yaml", {}, LONG);
    const broken = "# mine\nidentity: [broken";
    fireEvent.change(raw(), { target: { value: broken } });
    server.elsewhere(make);
    view.update({ arrival: view.arrival });
    view.update({
      arrival: view.arrival,
      hologramEdit: { figure: "oak" },
    });
    await settle();
    expect(raw().value).toBe(broken);
    expect(server.bodies).toHaveLength(0);

    fireEvent.change(raw(), { target: { value: docToYaml(DOC) } });
    await waitFor(
      () => expect(hologramOf(server.stored())).toEqual({ figure: "oak" }),
      LONG,
    );
  });
});
