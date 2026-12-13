/**
 * R9-359: the persona page saves the whole persona, so each save carries the
 * stamp of the version it edits and the API refuses a stale one (409
 * `persona_changed_elsewhere`). These tests drive the real editor with the real
 * saver (`versionedSaver` over `savePersonaInline`) against a stand-in API that
 * keeps a stamp and refuses a stale one, as the route does.
 *
 * The rules under test: at most one save is in flight; an edit made meanwhile
 * only marks the page dirty; when the save returns, what it stored is applied to
 * the document on screen now (base: what it sent, mine: the screen, theirs: the
 * stored document), and then, if dirty, the current document is saved with the
 * stamp that save returned. A real conflict shows the conflict choice and sends
 * nothing.
 */
import { act, fireEvent, render, waitFor } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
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
  api.PATCH.mockReset();
  api.GET.mockReset();
  api.PATCH.mockImplementation(async (_path: string, init: { body: Body }) => {
    const n = bodies.push(init.body);
    const hold = holds.get(n);
    if (hold) await hold;
    const { yaml, expected_updated_at, avatar_url } = init.body;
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
  api.GET.mockImplementation(async () =>
    respond(200, { yaml: state.yaml, updated_at: `s${state.stamp}` }),
  );
  return {
    state,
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

  it("d. adding a tool while another was granted elsewhere is a conflict: nothing sent, edits kept", async () => {
    const server = standIn();
    server.elsewhere(grant("web_search"));
    const view = renderEditor();

    view.type("tools", "datetime");

    expect(
      await view.findByText(copy.conflictTitle, {}, LONG),
    ).toBeInTheDocument();
    expect(server.written).toHaveLength(0);
    expect(server.bodies).toHaveLength(1);
    expect(view.tools()).toBe("datetime");
    expect(server.stored().tools).toEqual(["web_search"]);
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

  it("shows plain words that do not make reloading the only way, and takes focus", async () => {
    const server = standIn();
    server.elsewhere(grant("web_search"));
    const view = renderEditor();

    view.type("tools", "datetime");
    const title = await view.findByText(copy.conflictTitle, {}, LONG);
    const banner = title.closest('[role="alert"]') as HTMLElement;

    expect(banner).toHaveTextContent(copy.conflictBody);
    expect(copy.conflictBody).not.toMatch(/until you reload/i);
    expect(copy.conflictBody).toMatch(/undo/i);
    await waitFor(() => expect(document.activeElement).toBe(banner));
  });

  it("goes away when a later save succeeds", async () => {
    const server = standIn();
    server.elsewhere(grant("web_search"));
    const view = renderEditor();

    view.type("tools", "datetime");
    await view.findByText(copy.conflictTitle, {}, LONG);
    // Undoing the clashing change lets the next save through.
    view.type("tools", "");

    await waitFor(() => expect(server.written).toHaveLength(1), LONG);
    await waitFor(() =>
      expect(view.queryByText(copy.conflictTitle)).not.toBeInTheDocument(),
    );
    expect(view.tools()).toBe("web_search");
    expect(view.onSaveStatus).toHaveBeenLastCalledWith("saved");
  });

  it("keep editing closes the message and leaves the edits as they are", async () => {
    const server = standIn();
    server.elsewhere(grant("web_search"));
    const view = renderEditor();

    view.type("tools", "datetime");
    await view.findByText(copy.conflictTitle, {}, LONG);
    fireEvent.click(
      view.getByRole("button", { name: copy.conflictKeepEditing }),
    );

    await waitFor(() =>
      expect(view.queryByText(copy.conflictTitle)).not.toBeInTheDocument(),
    );
    expect(view.tools()).toBe("datetime");
  });

  it("reload calls the page's reload", async () => {
    const server = standIn();
    server.elsewhere(grant("web_search"));
    const onReload = vi.fn();
    const view = renderEditor({ onReload });

    view.type("tools", "datetime");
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
