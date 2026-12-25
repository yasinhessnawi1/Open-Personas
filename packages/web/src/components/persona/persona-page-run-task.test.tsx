/** R9-363: "Run a task" on the persona page says why a task could not start. */
import { fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import { PersonaPage } from "./persona-page";

vi.mock("@/auth", () => ({
  useAuth: () => ({ getToken: () => Promise.resolve("test-token") }),
}));
vi.mock("@/lib/api/schedule-client", () => ({ createSchedule: vi.fn() }));
vi.mock("@/components/hologram/holograms-provider", () => ({
  useShowHologram: () => vi.fn(),
  useHologramOf: () => null,
}));
vi.mock("@/components/hologram/persona-hologram-hero", () => ({
  PersonaHologramHero: () => null,
}));
vi.mock("@/components/personas/persona-editor", () => ({
  PersonaEditor: () => null,
}));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock("@/app/actions", () => ({ startChat: vi.fn(), startVoice: vi.fn() }));
vi.mock("@/lib/persona-actions", () => ({
  savePersonaInline: vi.fn(),
  setConsent: vi.fn(),
}));
vi.mock("@/lib/api/use-api", () => ({ useApi: () => ({ GET: vi.fn() }) }));
vi.mock("@/components/providers/confirm-provider", () => ({
  useConfirm: () => vi.fn(),
}));
vi.mock("@/components/providers/notification-provider", () => ({
  useNotify: () => ({ notify: vi.fn() }),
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

it("shows that no worker is running and keeps what the person typed", async () => {
  const newTaskAction = vi
    .fn()
    .mockResolvedValue({ message: "Background work can't run right now." });
  render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <PersonaPage
        personaId="p1"
        initialDoc={{ identity: { name: "Old Oak", role: "Storyteller" } }}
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
        newTaskAction={newTaskAction}
      />
    </NextIntlClientProvider>,
  );

  fireEvent.click(
    screen.getByRole("button", { name: messages.personaPage.runTask }),
  );
  fireEvent.change(screen.getByLabelText(messages.tasks.goalLabel), {
    target: { value: "Summarise the papers" },
  });
  fireEvent.click(screen.getByLabelText(messages.tasks.whoLabel));
  fireEvent.click(await screen.findByRole("menuitem", { name: /Old Oak/ }));
  fireEvent.click(
    screen.getByRole("button", { name: messages.tasks.startNow }),
  );

  expect(
    await screen.findByText("Background work can't run right now."),
  ).toBeInTheDocument();
  expect(newTaskAction).toHaveBeenCalledOnce();
  expect(screen.getByLabelText(messages.tasks.goalLabel)).toHaveValue(
    "Summarise the papers",
  );
});
