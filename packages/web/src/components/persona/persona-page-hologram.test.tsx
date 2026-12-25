/** Spec HG0: the persona page shows the record's figure and follows the picker. */
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { beforeEach, describe, expect, it, vi } from "vitest";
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
const POST = vi.fn();
const DELETE = vi.fn();
const push = vi.fn();
const notify = vi.fn();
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
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));
vi.mock("@/app/actions", () => ({ startChat: vi.fn(), startVoice: vi.fn() }));
vi.mock("@/lib/persona-actions", () => ({
  savePersonaInline: vi.fn(),
  setConsent: vi.fn(),
}));
vi.mock("@/lib/api/use-api", () => ({ useApi: () => ({ GET, POST, DELETE }) }));
vi.mock("@/components/providers/confirm-provider", () => ({
  useConfirm: () => async () => true,
}));
vi.mock("@/components/providers/notification-provider", () => ({
  useNotify: () => ({ notify }),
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

describe("PersonaPage save status (R9-367)", () => {
  type Report = (status: string, error?: string, retry?: () => void) => void;
  const report: Report = (...args) =>
    act(() => (editor.onSaveStatus as Report)(...args));

  it("announces each change, a failed save included", () => {
    openPage();
    const status = screen.getByText("All changes saved");
    expect(status).toHaveRole("status");
    report("saving");
    expect(status).toHaveTextContent("Saving…");
    report("error", "The connection was lost");
    expect(status).toHaveTextContent("The connection was lost");
  });

  it("offers to try again after a failed save, and keeps focus on the status", () => {
    openPage();
    const retry = vi.fn(() => report("saving"));
    report("error", "The connection was lost", retry);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(retry).toHaveBeenCalledOnce();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    expect(screen.getByText("Saving…")).toHaveFocus();
  });

  it("offers no retry for a conflict, which has its own choice", () => {
    openPage();
    report("error", "Changed somewhere else");
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  });
});

describe("PersonaPage delete (R9-434)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  const remove = () => {
    openPage();
    fireEvent.click(screen.getByRole("button", { name: "Delete persona" }));
  };

  it.each([
    ["deleted it", { response: new Response(null, { status: 202 }) }],
    [
      "had it deleted from another tab",
      {
        error: { error: "persona_not_found" },
        response: new Response(null, { status: 404 }),
      },
    ],
  ])("goes to the library when the server %s", async (_, answer) => {
    DELETE.mockResolvedValue(answer);
    remove();
    await waitFor(() => expect(push).toHaveBeenCalledWith("/personas"));
    expect(notify).not.toHaveBeenCalled();
  });

  it("stays on the page and says so when the server refuses", async () => {
    DELETE.mockResolvedValue({
      error: { error: "rate_limited" },
      response: new Response(null, { status: 429 }),
    });
    remove();
    await waitFor(() =>
      expect(notify).toHaveBeenCalledWith({
        level: "error",
        title: "Couldn't delete. Try again.",
      }),
    );
    expect(push).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Delete persona" }),
      ).toBeEnabled(),
    );
  });
});

describe("PersonaPage duplicate (R9-434)", () => {
  const { duplicateFailed, duplicateUnknown } = messages.personaPage;
  const answer = (status: number, data?: unknown) => ({
    data,
    error: data ? undefined : { error: "refused" },
    response: new Response(null, { status }),
  });

  beforeEach(() => {
    vi.clearAllMocks();
    GET.mockResolvedValue({ data: { yaml: "identity:\n  name: Old Oak\n" } });
  });

  it("goes to the copy that was made", async () => {
    POST.mockResolvedValue(answer(201, { id: "p2" }));
    openPage();
    fireEvent.click(screen.getByRole("button", { name: "Duplicate" }));
    await waitFor(() => expect(push).toHaveBeenCalledWith("/personas/p2"));
  });

  it.each([
    ["refused", () => Promise.resolve(answer(429)), duplicateFailed],
    [
      "left open by a proxy",
      () => Promise.resolve(answer(504)),
      duplicateUnknown,
    ],
    [
      "lost",
      () => Promise.reject(new TypeError("no answer")),
      duplicateUnknown,
    ],
  ])("says what is known when the copy was %s", async (_, made, title) => {
    POST.mockImplementation(made);
    openPage();
    fireEvent.click(screen.getByRole("button", { name: "Duplicate" }));
    await waitFor(() =>
      expect(notify).toHaveBeenCalledExactlyOnceWith({ level: "error", title }),
    );
    expect(push).not.toHaveBeenCalled();
  });
});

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
