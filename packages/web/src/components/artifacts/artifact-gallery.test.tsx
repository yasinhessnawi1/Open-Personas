import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import { ArtifactGallery, type ArtifactListResponse } from "./artifact-gallery";

const { auth, notify } = vi.hoisted(() => ({
  auth: { getToken: async () => null },
  notify: vi.fn(),
}));
vi.mock("@/auth", () => ({ useAuth: () => auth }));
vi.mock("@/components/providers/confirm-provider", () => ({
  useConfirm: () => async () => true,
}));
vi.mock("@/components/providers/notification-provider", () => ({
  useNotify: () => ({ notify }),
}));

beforeEach(() => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response("bytes")),
  );
});
afterEach(() => {
  vi.unstubAllGlobals();
  notify.mockClear();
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

it("shows a file's actions where there is no mouse, big enough to tap (R9-433)", () => {
  render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <ArtifactGallery personaId="p1" initial={files} />
    </NextIntlClientProvider>,
  );
  for (const name of ["Download", "Delete report.zip"]) {
    const button = screen.getByRole("button", { name });
    expect(button).toHaveClass("pointer-coarse:size-11");
    expect(button.parentElement).toHaveClass("reveal-on-hover");
  }
});

describe("deleting a file (R9-434)", () => {
  const tile = () => screen.queryByRole("button", { name: /preview/i });

  function deleteFile(answer: () => Promise<Response>) {
    render(
      <NextIntlClientProvider locale="en" messages={messages}>
        <ArtifactGallery personaId="p1" initial={files} />
      </NextIntlClientProvider>,
    );
    vi.mocked(fetch).mockImplementation(answer);
    fireEvent.click(screen.getByRole("button", { name: "Delete report.zip" }));
  }

  it("takes a deleted file off the screen and says so", async () => {
    deleteFile(async () => new Response(null, { status: 204 }));
    await waitFor(() => expect(tile()).toBeNull());
    expect(notify.mock.calls).toEqual([
      [{ level: "success", title: "report.zip deleted" }],
    ]);
  });

  it.each([
    [
      "refuses",
      async () => Response.json({ error: "rate_limited" }, { status: 429 }),
    ],
    ["does not answer", () => Promise.reject(new TypeError("fetch failed"))],
  ])("keeps the file when the server %s", async (_, answer) => {
    deleteFile(answer);
    await waitFor(() => expect(notify).toHaveBeenCalled());
    expect(notify.mock.calls).toEqual([
      [{ level: "error", title: "Couldn't delete that file. Try again." }],
    ]);
    expect(tile()).toBeInTheDocument();
  });

  it("quietly drops a file that was deleted in another tab", async () => {
    deleteFile(async () =>
      Response.json({ error: "persona_not_found" }, { status: 404 }),
    );
    await waitFor(() => expect(tile()).toBeNull());
    expect(notify).not.toHaveBeenCalled();
  });
});
