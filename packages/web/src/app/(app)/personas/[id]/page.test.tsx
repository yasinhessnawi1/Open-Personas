/** The persona page and its sharing section: none where there is no sharing, never lost to an error. */
import { render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import PersonaDetailPage from "./page";

const share = vi.hoisted(() => vi.fn());

const YAML =
  "schema_version: '1.0'\nidentity: {name: Astrid, role: guide, background: b}\n";
const ANSWERS: Record<string, unknown> = {
  "/v1/personas/{persona_id}": { yaml: YAML, updated_at: "s1" },
  "/v1/tools": [],
  "/v1/skills": [],
  "/v1/mcp-catalog": {
    servers: [],
    capabilities: { per_tenant_runtime: false, gateway: false },
  },
  "/v1/personas/{persona_id}/artifacts": {
    total: 0,
    limit: 50,
    offset: 0,
    items: [],
  },
};

vi.mock("@/lib/api/server", () => ({
  serverApi: () =>
    Promise.resolve({
      GET: (path: string) =>
        path === "/v1/personas/{persona_id}/share"
          ? share()
          : Promise.resolve({ data: ANSWERS[path], response: new Response() }),
    }),
}));
vi.mock("next/navigation", () => ({
  notFound: vi.fn(),
  useRouter: () => ({ push: vi.fn() }),
}));
vi.mock("@/app/(app)/runs/actions", () => ({ startTask: vi.fn() }));
vi.mock("@/app/actions", () => ({ startChat: vi.fn(), startVoice: vi.fn() }));
vi.mock("@/lib/persona-actions", () => ({
  savePersonaInline: vi.fn(),
  setConsent: vi.fn(),
}));
vi.mock("@/lib/api/use-api", () => {
  const api = {
    GET: vi.fn(() => Promise.resolve({ response: new Response() })),
  };
  return { useApi: () => api };
});
vi.mock("@/components/personas/mcp-connections", () => ({
  fetchMcpConnections: () => Promise.resolve([]),
}));
vi.mock("@/components/personas/persona-editor", () => ({
  PersonaEditor: () => null,
}));
vi.mock("@/components/hologram/holograms-provider", () => ({
  useShowHologram: () => vi.fn(),
  useHologramOf: () => null,
}));
vi.mock("@/components/hologram/use-make-hologram", () => ({
  useMakeHologram: () => ({ making: false, problem: null, make: vi.fn() }),
}));
vi.mock("@/components/hologram/persona-hologram", () => ({
  PersonaHologram: () => null,
}));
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

async function open(status: number, data?: unknown) {
  share.mockResolvedValue({ data, response: new Response(null, { status }) });
  const page = await PersonaDetailPage({
    params: Promise.resolve({ id: "p1" }),
  });
  render(
    <NextIntlClientProvider locale="en" messages={messages} timeZone="UTC">
      {page}
    </NextIntlClientProvider>,
  );
  expect(document.querySelector('[data-slot="persona-page"]')).not.toBeNull();
}

const section = () => document.querySelector('[data-slot="share-section"]');

describe("the persona page", () => {
  it("has no sharing section where there is no sharing", async () => {
    await open(404);
    expect(section()).toBeNull();
  });

  it("offers sharing for a persona nobody was invited to", async () => {
    await open(200, { share: null, paused: false, connector_url: null });
    expect(
      screen.getByRole("button", { name: "Share this persona" }),
    ).toBeTruthy();
  });

  it("keeps the section when it did not load, with another try", async () => {
    await open(500);
    expect(section()?.textContent).toMatch(/could not be loaded/);
    expect(screen.getByRole("button", { name: "Try again" })).toBeTruthy();
  });
});
