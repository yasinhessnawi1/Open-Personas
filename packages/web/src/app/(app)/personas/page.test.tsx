/**
 * The personas page and "Shared with you": nothing where there is no sharing, and a failure that
 * is told apart from an empty list.
 */
import { render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import type { ReactElement } from "react";
import { describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import PersonasPage from "./page";

const shared = vi.hoisted(() => vi.fn());

vi.mock("@/lib/api/server", () => ({
  serverApi: () =>
    Promise.resolve({
      GET: (path: string) =>
        path === "/v1/shared-personas"
          ? shared()
          : Promise.resolve({ data: [], response: new Response() }),
    }),
}));
vi.mock("next-intl/server", () => ({
  getTranslations: () => Promise.resolve((key: string) => key),
}));
vi.mock("@/components/persona/persona-library", () => ({
  PersonaLibrary: () => null,
}));
vi.mock("@/components/memory/episodic-manager-modal", () => ({
  EpisodicManagerModal: ({ trigger }: { trigger: ReactElement }) => trigger,
}));
vi.mock("@/components/providers/confirm-provider", () => ({
  useConfirm: () => vi.fn(),
}));
vi.mock("@/components/providers/notification-provider", () => ({
  useNotify: () => ({ notify: vi.fn() }),
}));
vi.mock("@/lib/api/use-api", () => ({ useApi: () => ({ GET: vi.fn() }) }));

const COPY = {
  id: "c1",
  name: "Astrid",
  role: "guide",
  active: true,
  paused: false,
  shared_by: "Olga",
  joined_at: "2026-12-20T10:00:00Z",
};

async function open(status: number, data?: unknown) {
  shared.mockResolvedValue({ data, response: new Response(null, { status }) });
  render(
    <NextIntlClientProvider locale="en" messages={messages} timeZone="UTC">
      {await PersonasPage()}
    </NextIntlClientProvider>,
  );
}

const section = () => document.querySelector('[data-slot="shared-with-you"]');

describe("the personas page", () => {
  it.each([
    ["there is no sharing", 404, undefined],
    ["nobody shared anything", 200, []],
  ])("says nothing about sharing when %s", async (_when, status, data) => {
    await open(status, data);
    expect(section()).toBeNull();
  });

  it("lists what was shared", async () => {
    await open(200, [COPY]);
    expect(section()).not.toBeNull();
    expect(screen.getByText("Shared by Olga")).toBeTruthy();
  });

  it("says when the list did not load, and offers another try", async () => {
    await open(500);
    expect(screen.getByRole("alert").textContent).toMatch(
      /could not be loaded/,
    );
    expect(screen.getByRole("button", { name: "Try again" })).toBeTruthy();
  });
});
