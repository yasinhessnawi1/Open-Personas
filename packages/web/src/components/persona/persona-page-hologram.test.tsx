/** Spec HG0: the persona page shows the record's figure and follows the picker. */
import { act, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import type { PersonaDoc } from "@/lib/persona-draft";
import { PersonaPage } from "./persona-page";

let onDocChange: (doc: PersonaDoc) => void = () => {};
vi.mock("@/components/personas/persona-editor", () => ({
  PersonaEditor: (props: { onDocChange: typeof onDocChange }) => {
    onDocChange = props.onDocChange;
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
vi.mock("@/lib/api/use-api", () => ({ useApi: () => ({}) }));
vi.mock("@/components/providers/confirm-provider", () => ({
  useConfirm: () => vi.fn(),
}));
vi.mock("@/components/providers/notification-provider", () => ({
  useNotify: () => ({ notify: vi.fn() }),
}));
vi.mock("@/components/persona/avatar-modal", () => ({
  AvatarModal: () => null,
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

describe("PersonaPage hologram", () => {
  it("shows the neutral figure, then the one just picked", () => {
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
            } as unknown as Parameters<
              typeof PersonaPage
            >[0]["initialArtifacts"]
          }
          newTaskAction={vi.fn()}
        />
      </NextIntlClientProvider>,
    );
    expect(screen.getByText("Hologram of Old Oak: a star")).toBeInTheDocument();
    act(() => onDocChange(doc("oak")));
    expect(
      screen.getByText("Hologram of Old Oak: an oak tree"),
    ).toBeInTheDocument();
  });
});
