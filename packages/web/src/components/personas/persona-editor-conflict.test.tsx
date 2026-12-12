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
import type { PersonaDoc } from "@/lib/persona-draft";
import { PersonaEditor } from "./persona-editor";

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
    const taken = [
      { path: ["tools"], value: ["datetime"], was: [] },
      { path: ["identity", "voice"], value: "cartesia:c-new" },
    ];
    const onSave = vi.fn(async (_yaml: string) => ({ taken }));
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
});
