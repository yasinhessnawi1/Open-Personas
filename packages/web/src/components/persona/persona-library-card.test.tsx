/**
 * Spec F5 T09 — structural tests for <PersonaLibraryCard>.
 *
 * Verifies the action menu surface (View / Edit / Duplicate / Delete), that
 * the wrapper composes `<PersonaCard>` with the `glass-card` class, and what
 * Delete and Duplicate say about the server's answer (R9-434).
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { beforeEach, describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import { PersonaLibraryCard } from "./persona-library-card";

const h = vi.hoisted(() => ({
  push: vi.fn(),
  refresh: vi.fn(),
  requestCall: vi.fn(() => "started" as "started" | "current" | "switch"),
  get: vi.fn(),
  post: vi.fn(),
  del: vi.fn(),
  notify: vi.fn(),
}));

vi.mock("@clerk/nextjs", () => ({
  useAuth: () => ({ getToken: async () => null }),
}));
vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: h.refresh, push: h.push }),
}));
vi.mock("@/app/actions", () => ({
  startChat: vi.fn(),
  startVoice: vi.fn(),
}));
vi.mock("@/lib/api/use-api", () => {
  // R9-361: one client for every render, as the real `useApi` gives.
  const api = { POST: h.post, GET: h.get, DELETE: h.del };
  return { useApi: () => api };
});
vi.mock("@/components/providers/confirm-provider", () => ({
  useConfirm: () => async () => true,
}));
vi.mock("@/components/providers/notification-provider", () => ({
  useNotify: () => ({ notify: h.notify }),
}));
vi.mock("@/lib/voice/call-session-context", () => ({
  useCallSession: () => ({ requestCall: h.requestCall }),
}));

const FIXTURE = {
  id: "astrid",
  name: "Astrid",
  role: "Tenancy law",
  language: "no",
  tools_count: 3,
  skills_count: 1,
  constraints_count: 2,
  conversation_count: 5,
};

function renderCard() {
  return render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <PersonaLibraryCard persona={FIXTURE} />
    </NextIntlClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  h.requestCall.mockReturnValue("started");
  h.post.mockResolvedValue({ data: { id: "new-conv" } });
});

describe("PersonaLibraryCard — T09 structural surface", () => {
  it("call entry routes through the session (mints a conversation → requestCall → navigate)", async () => {
    renderCard();
    fireEvent.click(screen.getByRole("button", { name: "Voice call" }));
    await waitFor(() => expect(h.post).toHaveBeenCalledTimes(1));
    expect(h.requestCall).toHaveBeenCalledWith(
      expect.objectContaining({
        personaId: "astrid",
        conversationId: "new-conv",
        personaName: "Astrid",
      }),
    );
    expect(h.push).toHaveBeenCalledWith("/chat/new-conv/voice");
  });

  it("call entry does NOT navigate when a switch confirm is pending (no bypass)", async () => {
    h.requestCall.mockReturnValue("switch");
    renderCard();
    fireEvent.click(screen.getByRole("button", { name: "Voice call" }));
    await waitFor(() => expect(h.requestCall).toHaveBeenCalled());
    expect(h.push).not.toHaveBeenCalled();
  });

  it("renders the menu trigger with persona-named aria-label", () => {
    renderCard();
    const trigger = screen.getByLabelText("Actions for Astrid");
    expect(trigger).toBeInTheDocument();
  });

  it("renders the capability glance + chat count from the summary (Spec 35)", () => {
    renderCard();
    // language chip, apps&tools (folds MCP), and the chat count — all free.
    expect(screen.getByText("no")).toBeInTheDocument();
    expect(screen.getByTitle("3 apps & tools")).toBeInTheDocument();
    expect(screen.getByText("5 chats")).toBeInTheDocument();
  });

  it("renders the identity .v-card surface (Spec 35 restyle)", () => {
    const { container } = renderCard();
    // The library card is now the editorial identity card, not the glass card.
    const card = container.querySelector(
      '[data-slot="persona-library-card"].v-card',
    );
    expect(card).toBeInTheDocument();
  });

  it("renders a card-body Link href pointing to the detail route", () => {
    renderCard();
    const links = screen.getAllByRole("link");
    // At least one link points at /personas/astrid (the card body wrapping).
    expect(
      links.some((a) => a.getAttribute("href") === "/personas/astrid"),
    ).toBe(true);
  });
});

describe("PersonaLibraryCard: what the server answered (R9-434)", () => {
  const ok = (status: number, data?: unknown) => ({
    data,
    response: new Response(null, { status }),
  });
  const refused = (status: number) => ({
    error: { error: "refused" },
    response: new Response(null, { status }),
  });

  async function choose(item: "Delete" | "Duplicate as template") {
    renderCard();
    fireEvent.click(screen.getByLabelText("Actions for Astrid"));
    fireEvent.click(await screen.findByRole("menuitem", { name: item }));
    await waitFor(() => expect(h.notify).toHaveBeenCalled());
  }

  it("says a deleted persona is gone and reads the list again", async () => {
    h.del.mockResolvedValue(ok(202, { erasure_id: "e1" }));
    await choose("Delete");
    expect(h.notify.mock.calls).toEqual([
      [{ level: "success", title: "Astrid deleted" }],
    ]);
    expect(h.refresh).toHaveBeenCalledOnce();
  });

  it.each([
    ["refuses", () => Promise.resolve(refused(429))],
    ["does not answer", () => Promise.reject(new TypeError("fetch failed"))],
  ])("never says deleted when the server %s", async (_, answer) => {
    h.del.mockImplementation(answer);
    await choose("Delete");
    expect(h.notify.mock.calls).toEqual([
      [{ level: "error", title: "Couldn't delete. Try again." }],
    ]);
    expect(h.refresh).not.toHaveBeenCalled();
  });

  it("only reads the list again when it was deleted in another tab", async () => {
    h.del.mockResolvedValue(refused(404));
    renderCard();
    fireEvent.click(screen.getByLabelText("Actions for Astrid"));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Delete" }));
    await waitFor(() => expect(h.refresh).toHaveBeenCalledOnce());
    expect(h.notify).not.toHaveBeenCalled();
  });

  it("says a duplicated persona is there", async () => {
    h.get.mockResolvedValue(ok(200, { yaml: "identity:\n  name: Astrid\n" }));
    h.post.mockResolvedValue(ok(201, { id: "p2" }));
    await choose("Duplicate as template");
    expect(h.notify.mock.calls).toEqual([
      [{ level: "success", title: "Astrid duplicated" }],
    ]);
    expect(h.refresh).toHaveBeenCalledOnce();
  });

  it.each([
    ["cannot read the original", refused(500), ok(201, { id: "p2" })],
    [
      "refuses the copy",
      ok(200, { yaml: "identity:\n  name: Astrid\n" }),
      refused(429),
    ],
  ])("never says duplicated when the server %s", async (_, read, made) => {
    h.get.mockResolvedValue(read);
    h.post.mockResolvedValue(made);
    await choose("Duplicate as template");
    expect(h.notify.mock.calls).toEqual([
      [{ level: "error", title: "Couldn't duplicate. Try again." }],
    ]);
    expect(h.refresh).not.toHaveBeenCalled();
  });

  it.each([
    ["the connection breaks", () => Promise.reject(new TypeError("no answer"))],
    ["a proxy gives up waiting", () => Promise.resolve(refused(504))],
  ])("says the copy may be there when %s", async (_, answer) => {
    h.get.mockResolvedValue(ok(200, { yaml: "identity:\n  name: Astrid\n" }));
    h.post.mockImplementation(answer);
    await choose("Duplicate as template");
    expect(h.notify.mock.calls).toEqual([
      [{ level: "error", title: messages.personaPage.duplicateUnknown }],
    ]);
    expect(h.refresh).toHaveBeenCalledOnce();
  });

  it("knows that no copy was made when the original could not be read", async () => {
    h.get.mockRejectedValue(new TypeError("no answer"));
    await choose("Duplicate as template");
    expect(h.notify.mock.calls).toEqual([
      [{ level: "error", title: "Couldn't duplicate. Try again." }],
    ]);
    expect(h.post).not.toHaveBeenCalled();
  });
});
