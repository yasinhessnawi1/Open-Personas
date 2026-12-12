/**
 * R9-359: a save refused because the persona changed somewhere else (409
 * `persona_changed_elsewhere`) keeps the user's edits on screen, says so in
 * plain words, and offers to reload (losing the edits) or keep editing. Never a
 * silent overwrite, never a silent loss of what the user typed.
 */
import { fireEvent, render, waitFor } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import { savePersonaInline } from "@/lib/persona-actions";
import { docToYaml, type PersonaDoc, yamlToDoc } from "@/lib/persona-draft";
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
vi.mock("@/lib/voice/voices", () => ({
  fetchVoices: async () => ({ provider: null, voices: [] }),
}));
vi.mock("@/lib/specialities/specialities", () => ({
  fetchSpecialities: async () => [],
  recordSpecialityConsent: async () => ({}),
}));
vi.mock("@/lib/api/models-client", () => ({
  getModels: vi.fn(async () => []),
}));
vi.mock("./byo-mcp-manager", () => ({
  ByoMcpManager: () => null,
}));

const DOC: PersonaDoc = {
  schema_version: "1.0",
  identity: {
    name: "Astrid",
    role: "assistant",
    background: "",
    constraints: [],
  },
  self_facts: [],
  worldview: [],
  tools: [],
  skills: [],
  autonomy: "cautious",
};

const CONFLICT = {
  error: "this persona changed somewhere else after it was loaded",
  conflict: true,
};
const copy = messages.author;

function renderEditor(
  props: Partial<React.ComponentProps<typeof PersonaEditor>>,
) {
  return render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <PersonaEditor
        initialDoc={DOC}
        tools={[]}
        skills={[]}
        onSave={vi.fn(async () => undefined)}
        saveLabel="Save"
        {...props}
      />
    </NextIntlClientProvider>,
  );
}

describe("PersonaEditor: a save refused as changed elsewhere (R9-359)", () => {
  it("keeps the edits and shows the message with the reload choice (Save button)", async () => {
    const onSave = vi.fn(async () => CONFLICT);
    const onReload = vi.fn();
    const { getByDisplayValue, getByRole, findByText } = renderEditor({
      onSave,
      onReload,
    });

    fireEvent.change(getByDisplayValue("Astrid"), {
      target: { value: "Astrid Renamed" },
    });
    fireEvent.click(getByRole("button", { name: "Save" }));

    expect(await findByText(copy.conflictTitle)).toBeInTheDocument();
    expect(await findByText(copy.conflictBody)).toBeInTheDocument();
    expect(getByDisplayValue("Astrid Renamed")).toBeInTheDocument();
    expect(onReload).not.toHaveBeenCalled();

    fireEvent.click(getByRole("button", { name: copy.conflictReload }));
    expect(onReload).toHaveBeenCalledTimes(1);
  });

  it("keep editing closes the message and leaves the edits as they are", async () => {
    const onSave = vi.fn(async () => CONFLICT);
    const onReload = vi.fn();
    const { getByDisplayValue, getByRole, findByText, queryByText } =
      renderEditor({ onSave, onReload });

    fireEvent.change(getByDisplayValue("Astrid"), {
      target: { value: "Astrid Renamed" },
    });
    fireEvent.click(getByRole("button", { name: "Save" }));
    await findByText(copy.conflictTitle);

    fireEvent.click(getByRole("button", { name: copy.conflictKeepEditing }));

    await waitFor(() =>
      expect(queryByText(copy.conflictTitle)).not.toBeInTheDocument(),
    );
    expect(getByDisplayValue("Astrid Renamed")).toBeInTheDocument();
    expect(onReload).not.toHaveBeenCalled();
  });

  it("autosave: shows the message and a not saved status, edits stay", async () => {
    const onSave = vi.fn(async () => CONFLICT);
    const onSaveStatus = vi.fn();
    const { getByDisplayValue, findByText } = renderEditor({
      onSave,
      onSaveStatus,
      autosave: true,
      onReload: vi.fn(),
    });

    fireEvent.change(getByDisplayValue("Astrid"), {
      target: { value: "Astrid Renamed" },
    });

    // The autosave fires after its 800 ms debounce.
    expect(
      await findByText(copy.conflictTitle, {}, { timeout: 3000 }),
    ).toBeInTheDocument();
    expect(onSave).toHaveBeenCalledTimes(1);
    expect(onSaveStatus).toHaveBeenLastCalledWith("error", copy.conflictStatus);
    expect(getByDisplayValue("Astrid Renamed")).toBeInTheDocument();
  });

  it("an ordinary error shows no conflict message", async () => {
    const onSave = vi.fn(async () => ({ error: "bad field" }));
    const { getByRole, findByText, queryByText } = renderEditor({ onSave });

    fireEvent.click(getByRole("button", { name: "Save" }));

    expect(await findByText(/bad field/)).toBeInTheDocument();
    expect(queryByText(copy.conflictTitle)).not.toBeInTheDocument();
  });

  it("autosave: a rebased save puts the values taken from elsewhere on screen and keeps the typing", async () => {
    const stored = docToYaml({
      ...DOC,
      identity: {
        ...(DOC.identity as object),
        name: "Astrid Renamed",
        voice: "cartesia:c-new",
      },
      tools: ["datetime"],
    });
    const taken = [
      { path: ["tools"], value: ["datetime"], was: [] },
      { path: ["identity", "voice"], value: "cartesia:c-new" },
    ];
    const onSave = vi.fn(async (_yaml: string) => ({
      taken,
      stored,
      lineage: 1,
    }));
    const onSaveStatus = vi.fn();
    const onDocChange = vi.fn();
    const { getByDisplayValue, queryByText } = renderEditor({
      onSave,
      onSaveStatus,
      onDocChange,
      autosave: true,
    });

    fireEvent.change(getByDisplayValue("Astrid"), {
      target: { value: "Astrid Renamed" },
    });

    await waitFor(
      () => expect(onSaveStatus).toHaveBeenLastCalledWith("saved"),
      { timeout: 3000 },
    );
    const shown = onDocChange.mock.lastCall?.[0] as PersonaDoc;
    expect(shown.tools).toEqual(["datetime"]);
    expect(shown.identity).toMatchObject({
      name: "Astrid Renamed",
      voice: "cartesia:c-new",
    });
    expect(getByDisplayValue("Astrid Renamed")).toBeInTheDocument();
    expect(queryByText(copy.conflictTitle)).not.toBeInTheDocument();
    // The merged values are already stored: showing them saves nothing more.
    await new Promise((resolve) => setTimeout(resolve, 1000));
    expect(onSave).toHaveBeenCalledTimes(1);
  });

  it("typing during a rebased save: the next PATCH still carries the grant and the new typing", async () => {
    // The stand-in API keeps a stamp and refuses a stale one, as the route does.
    // A tool was granted in chat after the page loaded: the stored version moved.
    const stored = {
      yaml: docToYaml({ ...DOC, tools: ["web_search"] }),
      stamp: 1,
    };
    const written: PersonaDoc[] = [];
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    let patches = 0;
    api.PATCH.mockReset();
    api.GET.mockReset();
    api.PATCH.mockImplementation(
      async (
        _path: string,
        init: { body: { yaml: string; expected_updated_at?: string } },
      ) => {
        patches += 1;
        if (patches === 2) await held; // the rebased save is in flight
        const { yaml, expected_updated_at } = init.body;
        if (expected_updated_at !== `s${stored.stamp}`) {
          return {
            data: undefined,
            error: { error: "persona_changed_elsewhere", detail: "changed" },
            response: new Response(null, { status: 409 }),
          };
        }
        written.push(yamlToDoc(yaml));
        stored.yaml = yaml;
        stored.stamp += 1;
        return {
          data: { yaml, updated_at: `s${stored.stamp}` },
          error: undefined,
          response: new Response(null, { status: 200 }),
        };
      },
    );
    api.GET.mockImplementation(async () => ({
      data: { yaml: stored.yaml, updated_at: `s${stored.stamp}` },
      error: undefined,
      response: new Response(null, { status: 200 }),
    }));
    const versioned = versionedSaver(
      (yaml, avatar, base) =>
        savePersonaInline("persona_1", yaml, avatar, base),
      { yaml: docToYaml(DOC), updatedAt: "s0" },
    );
    const onSave = vi.fn(versioned);
    const onSaveStatus = vi.fn();
    const onDocChange = vi.fn();
    const { getByDisplayValue, queryByText } = renderEditor({
      onSave,
      onSaveStatus,
      onDocChange,
      autosave: true,
    });

    fireEvent.change(getByDisplayValue("Astrid"), {
      target: { value: "Astrid Renamed" },
    });
    await waitFor(() => expect(patches).toBe(2), { timeout: 3000 });
    fireEvent.change(getByDisplayValue("Astrid Renamed"), {
      target: { value: "Astrid Renamed Again" },
    });
    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(2), {
      timeout: 3000,
    });
    release();

    await waitFor(() => expect(written).toHaveLength(2), { timeout: 3000 });
    expect(written[0]).toMatchObject({
      identity: { name: "Astrid Renamed" },
      tools: ["web_search"],
    });
    expect(written[1]).toMatchObject({
      identity: { name: "Astrid Renamed Again" },
      tools: ["web_search"],
    });
    await waitFor(() =>
      expect(
        (onDocChange.mock.lastCall?.[0] as PersonaDoc | undefined)?.tools,
      ).toEqual(["web_search"]),
    );
    expect(getByDisplayValue("Astrid Renamed Again")).toBeInTheDocument();
    expect(queryByText(copy.conflictTitle)).not.toBeInTheDocument();
    // Nothing more is saved, and what is stored has both.
    await new Promise((resolve) => setTimeout(resolve, 1000));
    expect(yamlToDoc(stored.yaml)).toMatchObject({
      identity: { name: "Astrid Renamed Again" },
      tools: ["web_search"],
    });
  });
});
