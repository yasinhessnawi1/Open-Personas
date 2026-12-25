/**
 * Shared personas in the web app: an invite is a question that only a yes answers, the owner
 * sees a name and a day, and a copy offers nothing the api refuses.
 */
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import type { ReactElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import en from "@/i18n/messages/en.json";
import {
  forgetInvite,
  inviteLink,
  inviteWaiting,
  keepInvite,
  keptInvite,
  tokenFromHash,
} from "@/lib/persona-invite";
import { JoinPersona } from "./join-persona";
import { OpenInvite } from "./open-invite";
import { ShareSection } from "./share-section";
import { SharedWithYou } from "./shared-with-you";

const h = vi.hoisted(() => ({
  api: { GET: vi.fn(), POST: vi.fn(), PUT: vi.fn(), DELETE: vi.fn() },
  router: { push: vi.fn(), replace: vi.fn() },
  confirm: vi.fn(),
  answered: { value: true },
}));

vi.mock("@/lib/api/use-api", () => ({ useApi: () => h.api }));
vi.mock("next/navigation", () => ({ useRouter: () => h.router }));
vi.mock("@/components/providers/confirm-provider", () => ({
  useConfirm: () => h.confirm,
}));
vi.mock("@/components/profile/sensitive-data-consent-gate", () => ({
  useSensitiveDataReady: () => h.answered.value,
}));
vi.mock("@/components/memory/episodic-manager-modal", () => ({
  EpisodicManagerModal: ({ trigger }: { trigger: ReactElement }) => trigger,
}));

const ok = (data?: unknown, status = 200) => ({
  data,
  response: new Response(null, { status }),
});
const refused = (status: number, error: string) => ({
  error: { error },
  response: new Response(null, { status }),
});
const PREVIEW = {
  persona_name: "Astrid",
  persona_role: "guide",
  shared_by: "Olga",
  already_joined: false,
};
const LOOK = "/v1/persona-invites/look";
const ACCEPT = "/v1/persona-invites/accept";

function show(ui: ReactElement) {
  return render(
    <NextIntlClientProvider locale="en" messages={en} timeZone="UTC">
      {ui}
    </NextIntlClientProvider>,
  );
}

const button = (name: string | RegExp) => screen.getByRole("button", { name });
const paths = (mock: typeof h.api.GET) => mock.mock.calls.map((c) => c[0]);

beforeEach(() => {
  vi.resetAllMocks();
  sessionStorage.clear();
  h.answered.value = true;
  h.confirm.mockResolvedValue(true);
  h.api.GET.mockResolvedValue(ok({ first_name: "Bo", last_name: null }));
  h.api.DELETE.mockResolvedValue(ok(undefined, 204));
});
afterEach(cleanup);

describe("the invite link", () => {
  it("carries the token where no server sees it, and gives it back whole", () => {
    const url = new URL(inviteLink("https://app.example.test", "a-b_c"));
    expect(url.pathname + url.search).toBe("/invite");
    expect(tokenFromHash(url.hash)).toBe("a-b_c");
    expect(tokenFromHash("")).toBeNull();
    expect(tokenFromHash("#%E0%A4%A")).toBeNull();
  });

  it("leaves the address and goes on to the question", async () => {
    window.history.replaceState(null, "", "/invite#tok");
    show(<OpenInvite />);
    await waitFor(() =>
      expect(h.router.replace).toHaveBeenCalledWith("/personas/join"),
    );
    expect(window.location.hash).toBe("");
    expect(keptInvite()).toBe("tok");
  });
});

describe("answering an invite", () => {
  it("says what it is and joins only on a yes", async () => {
    keepInvite("tok");
    h.api.POST.mockResolvedValue(ok(PREVIEW));
    show(<JoinPersona />);
    await screen.findByText("Olga shares Astrid with you.");
    expect(inviteWaiting()).toBe(false);
    expect(paths(h.api.POST)).toEqual([LOOK]);
    expect(screen.getByText(/Olga never sees what you say/)).toBeTruthy();
    await screen.findByDisplayValue("Bo");

    fireEvent.click(button("Join Astrid"));
    await screen.findByText(/You joined/);
    expect(h.api.POST).toHaveBeenLastCalledWith(ACCEPT, {
      body: { token: "tok", name: "Bo" },
    });
    expect(keptInvite()).toBeNull();
  });

  it("declining sends nothing", async () => {
    keepInvite("tok");
    h.api.POST.mockResolvedValue(ok(PREVIEW));
    show(<JoinPersona />);
    fireEvent.click(await screen.findByRole("button", { name: "Decline" }));
    await screen.findByText(/You did not join/);
    expect(paths(h.api.POST)).toEqual([LOOK]);
    expect(keptInvite()).toBeNull();
  });

  it("waits for the answer about sensitive information", async () => {
    h.answered.value = false;
    keepInvite("tok");
    h.api.POST.mockResolvedValue(ok(PREVIEW));
    show(<JoinPersona />);
    await screen.findByDisplayValue("Bo");
    expect(button("Join Astrid")).toHaveProperty("disabled", true);
  });

  it.each([
    [404, "invite_invalid", /used, cancelled or expired/],
    [409, "own_invite", /your own persona/],
    [429, "rate_limited", /too many tries/],
    [409, "share_limit", /No more people can join/],
    [409, "sensitive_data_answer_required", /Reload this page/],
    [500, "error", /Try again in a moment/],
  ])("a %i says what to do next", async (status, code, message) => {
    keepInvite("tok");
    h.api.POST.mockResolvedValue(refused(status, code));
    show(<JoinPersona />);
    expect(await screen.findByText(message)).toBeTruthy();
  });

  it("a person who was signing in is brought to the question once", async () => {
    keepInvite("tok");
    show(<SharedWithYou personas={[]} />);
    expect(h.router.replace).toHaveBeenCalledWith("/personas/join");
    forgetInvite();
    h.router.replace.mockClear();
    cleanup();
    show(<SharedWithYou personas={[]} />);
    expect(h.router.replace).not.toHaveBeenCalled();
  });
});

describe("the owner's section", () => {
  const share = {
    share_id: "share_1",
    owner_name: "Olga",
    members: [
      { id: "member_1", name: "Bo", joined_at: "2026-12-20T10:00:00Z" },
    ],
    invites: [
      {
        id: "invite_1",
        created_at: "2026-12-20T10:00:00Z",
        expires_at: "2026-12-27T10:00:00Z",
      },
    ],
  };
  const section = (initial: typeof share | null) =>
    show(
      <ShareSection
        personaId="p1"
        personaName="Astrid"
        initialShare={initial}
      />,
    );

  it("starts sharing under the name the owner chose", async () => {
    h.api.PUT.mockResolvedValue(ok({ share }));
    section(null);
    fireEvent.change(await screen.findByDisplayValue("Bo"), {
      target: { value: "Olga" },
    });
    h.api.GET.mockResolvedValue(ok({ share }));
    fireEvent.click(button("Share this persona"));
    await screen.findByText(/Shared as Olga/);
    expect(h.api.PUT.mock.calls[0]?.[1].body).toEqual({ name: "Olga" });
  });

  it("shows who joined and when, and a new link once", async () => {
    section(share);
    expect(screen.getByText("Joined Dec 20, 2026")).toBeTruthy();
    h.api.POST.mockResolvedValue(
      ok({ id: "invite_2", token: "tok", expires_at: share.members[0] }),
    );
    h.api.GET.mockResolvedValue(ok({ share }));
    fireEvent.click(button("Create an invite link"));
    const link = await screen.findByLabelText("Invite link");
    expect(link).toHaveProperty(
      "value",
      `${window.location.origin}/invite#tok`,
    );
  });

  it("removes a member only after the owner confirmed", async () => {
    h.confirm.mockResolvedValue(false);
    section(share);
    h.api.GET.mockResolvedValue(ok({ share: { ...share, members: [] } }));
    fireEvent.click(button("Remove Bo"));
    await waitFor(() => expect(h.confirm).toHaveBeenCalledTimes(1));
    expect(h.api.DELETE).not.toHaveBeenCalled();
    h.confirm.mockResolvedValue(true);
    fireEvent.click(button("Remove Bo"));
    await screen.findByText(/Nobody has joined yet/);
    expect(h.api.DELETE.mock.calls[0]?.[1].params.path).toEqual({
      persona_id: "p1",
      membership_id: "member_1",
    });
  });

  it("says when a change did not work", async () => {
    section(share);
    h.api.GET.mockResolvedValue(ok({ share }));
    h.api.POST.mockResolvedValue(refused(409, "share_limit"));
    fireEvent.click(button("Create an invite link"));
    expect((await screen.findByRole("alert")).textContent).toMatch(/limit/);
  });
});

describe("personas shared with you", () => {
  const base = { role: "guide", joined_at: "2026-12-20T10:00:00Z" };
  const active = {
    ...base,
    id: "c1",
    name: "Astrid",
    active: true,
    shared_by: "Olga",
  };
  const ended = {
    ...base,
    id: "c2",
    name: "Kai",
    active: false,
    shared_by: null,
  };

  it("offers only what a copy can do", () => {
    show(<SharedWithYou personas={[active]} />);
    const offered = screen.getAllByRole("button").map((b) => b.textContent);
    expect(offered).toEqual(["See memories", "Leave", "Delete"]);
    expect(screen.queryAllByRole("link")).toEqual([]);
  });

  it("an ended one keeps its memories readable and deletable", async () => {
    show(<SharedWithYou personas={[ended]} />);
    expect(screen.getByText(/No longer shared with you/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Leave" })).toBeNull();
    fireEvent.click(button("Delete"));
    await waitFor(() => expect(screen.queryByText("Kai")).toBeNull());
    expect(paths(h.api.DELETE)).toEqual(["/v1/personas/{persona_id}"]);
  });

  it("leaving is not deleting", async () => {
    show(<SharedWithYou personas={[active]} />);
    fireEvent.click(button("Leave"));
    await screen.findByText(/No longer shared with you/);
    expect(paths(h.api.DELETE)).toEqual([
      "/v1/shared-personas/{persona_id}/membership",
    ]);
  });
});
