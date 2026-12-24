/** Spec HG0: the persona page shows the record's figure and follows the picker. */
import { act, fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import type { PersonaDoc } from "@/lib/persona-draft";
import type { Arrival } from "@/lib/persona-save-version";
import { PersonaPage } from "./persona-page";

let onDocChange: (doc: PersonaDoc) => void = () => {};
let editor: Record<string, unknown> = {};
const show = vi.fn();
vi.mock("@/components/hologram/holograms-provider", () => ({
  useShowHologram: () => show,
  useHologramOf: () => null,
}));
let onMade: (hologram: unknown) => void = () => {};
vi.mock("@/components/hologram/use-make-hologram", () => ({
  useMakeHologram: (options: { onMade: typeof onMade }) => {
    onMade = options.onMade;
    return { making: false, problem: null, make: vi.fn() };
  },
}));
const GET = vi.fn();
vi.mock("@/components/personas/persona-editor", () => ({
  PersonaEditor: (props: { onDocChange: typeof onDocChange }) => {
    onDocChange = props.onDocChange;
    editor = props;
    return null;
  },
}));
vi.mock("@/components/hologram/persona-hologram", () => ({
  PersonaHologram: ({ label }: { label: string }) => <p>{label}</p>,
}));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock("@/app/actions", () => ({ startChat: vi.fn(), startVoice: vi.fn() }));
vi.mock("@/lib/persona-actions", () => ({
  savePersonaInline: vi.fn(),
  setConsent: vi.fn(),
}));
vi.mock("@/lib/api/use-api", () => ({ useApi: () => ({ GET }) }));
vi.mock("@/components/providers/confirm-provider", () => ({
  useConfirm: () => vi.fn(),
}));
vi.mock("@/components/providers/notification-provider", () => ({
  useNotify: () => ({ notify: vi.fn() }),
}));
vi.mock("@/components/activity/new-task-dialog", () => ({
  NewTaskDialog: () => null,
}));
vi.mock("@/components/artifacts/artifact-gallery", () => ({
  ArtifactGallery: () => null,
}));
vi.mock("@/components/memory/episodic-manager-modal", () => ({
  EpisodicManagerModal: () => null,
}));
vi.mock("@/components/persona/persona-memories-modal", () => ({
  PersonaMemoriesModal: () => null,
}));

const doc = (figure?: string): PersonaDoc => ({
  identity: {
    name: "Old Oak",
    role: "Storyteller",
    ...(figure ? { hologram: { figure } } : {}),
  },
});

function openPage() {
  render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <PersonaPage
        personaId="p1"
        initialDoc={doc()}
        tools={[]}
        skills={[]}
        mcpServers={[]}
        mcpConnections={[]}
        initialConsent={null}
        initialAvatarUrl={null}
        conversationCount={0}
        tasksRunCount={0}
        memoryCount={0}
        createdAt={null}
        initialArtifacts={
          {
            items: [],
          } as unknown as Parameters<typeof PersonaPage>[0]["initialArtifacts"]
        }
        newTaskAction={vi.fn()}
      />
    </NextIntlClientProvider>,
  );
}

describe("PersonaPage hologram", () => {
  it("shows the neutral figure, then the one just picked", () => {
    openPage();
    expect(screen.getByText("Hologram of Old Oak: Star")).toBeInTheDocument();
    act(() => onDocChange(doc("oak")));
    expect(
      screen.getByText("Hologram of Old Oak: Oak tree"),
    ).toBeInTheDocument();
    expect(show).toHaveBeenLastCalledWith("p1", { figure: "oak" });
  });

  it("gives a pick to the editor to store", () => {
    openPage();
    fireEvent.click(screen.getByRole("button", { name: "Change" }));
    fireEvent.click(screen.getByRole("button", { name: "Robot" }));
    expect(editor.hologramEdit).toEqual({ figure: "robot" });
    expect(editor.arrival).toBeNull();
  });

  it("has the editor take in one the server made, not store it again", async () => {
    GET.mockResolvedValue({ data: { yaml: "y", updated_at: "s1" } });
    openPage();
    act(() => onMade({ figure: "robot" }));
    expect(editor.hologramEdit).toBeNull();
    const arrival = editor.arrival as Arrival;
    expect(await arrival.read()).toEqual({ yaml: "y", updatedAt: "s1" });
  });
});
