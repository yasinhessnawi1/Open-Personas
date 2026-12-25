import { fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import { ArtifactGallery, type ArtifactListResponse } from "./artifact-gallery";

const auth = vi.hoisted(() => ({ getToken: async () => null }));
vi.mock("@/auth", () => ({ useAuth: () => auth }));
vi.mock("@/components/providers/confirm-provider", () => ({
  useConfirm: () => vi.fn(),
}));
vi.mock("@/components/providers/notification-provider", () => ({
  useNotify: () => ({ notify: vi.fn() }),
}));

beforeEach(() => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response("bytes")),
  );
});
afterEach(() => {
  vi.unstubAllGlobals();
});

const CREATED = "2026-03-04T15:06:07Z";
const files = {
  items: [
    {
      ref: "uploads/report.zip",
      size_bytes: 10,
      media_type: "application/zip",
      metadata: { created_at: CREATED },
    },
  ],
  total: 1,
} as unknown as ArtifactListResponse;

async function createdDate(locale: string) {
  render(
    <NextIntlClientProvider locale={locale} messages={messages} timeZone="UTC">
      <ArtifactGallery personaId="p1" initial={files} />
    </NextIntlClientProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: /preview/i }));
  return (await screen.findByText("Created")).nextSibling?.textContent;
}

it("writes the created date the way the app's language does (R9-375)", async () => {
  expect(await createdDate("de")).toMatch(/^0?4\.0?3\.2026, \d\d:\d\d$/);
});

it("writes the month as a word in English, so 4 March is not read as 3 April", async () => {
  expect(await createdDate("en")).toMatch(/^Mar 4, 2026, \d{1,2}:\d\d\s[AP]M$/);
});
