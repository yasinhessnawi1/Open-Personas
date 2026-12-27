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
import { type ReactElement, useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import en from "@/i18n/messages/en.json";
import {
  inviteLink,
  inviteWaiting,
  keepInvite,
  keptInvite,
  tokenFromHash,
} from "@/lib/persona-invite";
import { InviteForwarder } from "./invite-forwarder";
import { JoinPersona } from "./join-persona";
import { OpenInvite } from "./open-invite";
import { ShareSection } from "./share-section";
import { SharedWithYou } from "./shared-with-you";
import { useSharedDeleteWarning } from "./use-shared-delete-warning";

const h = vi.hoisted(() => ({
  api: { GET: vi.fn(), POST: vi.fn(), PUT: vi.fn(), DELETE: vi.fn() },
  router: { push: vi.fn(), replace: vi.fn() },
  path: { value: "/activity" },
  confirm: vi.fn(),
  notify: vi.fn(),
  answered: { value: true },
}));

vi.mock("@/lib/api/use-api", () => ({ useApi: () => h.api }));
vi.mock("next/navigation", () => ({
  useRouter: () => h.router,
  usePathname: () => h.path.value,
}));
vi.mock("@/components/providers/notification-provider", () => ({
  useNotify: () => ({ notify: h.notify }),
}));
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
const noticed = () => h.notify.mock.calls.map((c) => c[0].title);

beforeEach(() => {
  vi.resetAllMocks();
  sessionStorage.clear();
  h.answered.value = true;
  h.path.value = "/activity";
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
    expect(
      screen.getByText(/Open Personas never shows Olga what you say/),
    ).toBeTruthy();
    expect(screen.getByText(/the maker of that page decides/)).toBeTruthy();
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
    [404, "sharing_off", /Your link keeps working/],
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

  it("asks nothing of a person who already joined", async () => {
    keepInvite("tok");
    h.api.POST.mockResolvedValue(ok({ ...PREVIEW, already_joined: true }));
    show(<JoinPersona />);
    await screen.findByText(/You already joined Astrid/);
    const offered = screen.getAllByRole("button").map((b) => b.textContent);
    expect(offered).toEqual(["Go to your personas"]);
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(keptInvite()).toBeNull();
    fireEvent.click(button("Go to your personas"));
    expect(h.router.push).toHaveBeenCalledWith("/personas");
  });

  it.each([
    [404, "invite_invalid", /used, cancelled or expired/],
    [409, "share_limit", /No more people can join/],
  ])(
    "a yes that fails with a %i says so above the buttons",
    async (status, code, message) => {
      keepInvite("tok");
      h.api.POST.mockResolvedValueOnce(ok(PREVIEW));
      h.api.POST.mockResolvedValueOnce(refused(status, code));
      show(<JoinPersona />);
      await screen.findByDisplayValue("Bo");
      fireEvent.click(button("Join Astrid"));
      await screen.findByText(message);
      expect(screen.getByRole("alert").textContent).toMatch(message);
      expect(screen.queryByText(/You joined/)).toBeNull();
      expect(keptInvite()).toBe("tok");
    },
  );

  it.each([
    [500, "error"],
    [429, "rate_limited"],
    [404, "sharing_off"],
  ])("looks again after a %i, which can pass", async (status, code) => {
    keepInvite("tok");
    h.api.POST.mockResolvedValueOnce(refused(status, code));
    h.api.POST.mockResolvedValueOnce(ok(PREVIEW));
    show(<JoinPersona />);
    fireEvent.click(await screen.findByRole("button", { name: "Try again" }));
    await screen.findByText("Olga shares Astrid with you.");
    expect(paths(h.api.POST)).toEqual([LOOK, LOOK]);
  });

  it("offers no second look at an invite that is gone", async () => {
    keepInvite("tok");
    h.api.POST.mockResolvedValue(refused(404, "invite_invalid"));
    show(<JoinPersona />);
    await screen.findByText(/used, cancelled or expired/);
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  });
});

describe("coming back from signing in", () => {
  it("brings the person to the question from any page", () => {
    keepInvite("tok");
    show(<InviteForwarder />);
    expect(h.router.replace).toHaveBeenCalledWith("/personas/join");
  });

  it("leaves the question itself, and a person without an invite, alone", () => {
    show(<InviteForwarder />);
    keepInvite("tok");
    h.path.value = "/personas/join";
    show(<InviteForwarder />);
    expect(h.router.replace).not.toHaveBeenCalled();
  });

  it("does not bring it up again once it was on screen", async () => {
    keepInvite("tok");
    h.api.POST.mockResolvedValue(ok(PREVIEW));
    show(<JoinPersona />);
    await screen.findByText("Olga shares Astrid with you.");
    show(<InviteForwarder />);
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
  const ADDRESS = "https://api.example.test/mcp";
  const section = (
    initial: typeof share | null,
    rest: { paused?: boolean; connector_url?: string | null } = {},
  ) =>
    show(
      <ShareSection
        personaId="p1"
        personaName="Astrid"
        initial={{
          share: initial,
          paused: false,
          connector_url: ADDRESS,
          ...rest,
        }}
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
    // The focus moves just after the element appears.
    await waitFor(() => expect(document.activeElement).toBe(link));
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
    expect(noticed()).toEqual(["Bo can no longer talk to Astrid."]);
  });

  it("says when a change did not work", async () => {
    section(share);
    h.api.GET.mockResolvedValue(ok({ share }));
    h.api.POST.mockResolvedValue(refused(409, "share_limit"));
    fireEvent.click(button("Create an invite link"));
    await screen.findByText(/reached the limit/);
    expect(screen.getByRole("alert").textContent).toMatch(/limit/);
  });

  it("tells a change that worked from a list that did not refresh", async () => {
    section(share);
    h.api.GET.mockResolvedValue(refused(500, "error"));
    fireEvent.click(button("Remove Bo"));
    await screen.findByText(/^Done, but this list/);
    expect(screen.queryByText(/did not work/)).toBeNull();
    expect(screen.getByText("Bo")).toBeTruthy();
  });

  it("cancels the link of that row", async () => {
    const other = {
      ...share.invites[0],
      id: "invite_9",
      created_at: "2026-12-21T10:00:00Z",
    };
    section({ ...share, invites: [share.invites[0], other] });
    h.api.GET.mockResolvedValue(ok({ share }));
    fireEvent.click(button(/^Cancel the link made Dec 21, 2026/));
    await waitFor(() =>
      expect(
        screen.queryByRole("button", { name: /made Dec 21, 2026/ }),
      ).toBeNull(),
    );
    expect(paths(h.api.DELETE)).toEqual([
      "/v1/personas/{persona_id}/share/invites/{invite_id}",
    ]);
    expect(h.api.DELETE.mock.calls[0]?.[1].params.path).toEqual({
      persona_id: "p1",
      invite_id: "invite_9",
    });
  });

  it("marks the open link that is on screen", async () => {
    section({ ...share, invites: [] });
    h.api.POST.mockResolvedValue(ok({ id: "invite_1", token: "tok" }));
    h.api.GET.mockResolvedValue(ok({ share }));
    fireEvent.click(button("Create an invite link"));
    expect(
      await screen.findByText("This is the link shown above."),
    ).toBeTruthy();
  });

  it("stops only after the owner confirmed", async () => {
    h.confirm.mockResolvedValue(false);
    section(share);
    fireEvent.click(button("Stop sharing"));
    await waitFor(() => expect(h.confirm).toHaveBeenCalledTimes(1));
    expect(h.api.DELETE).not.toHaveBeenCalled();
    h.confirm.mockResolvedValue(true);
    h.api.GET.mockResolvedValue(ok({ share: null }));
    fireEvent.click(button("Stop sharing"));
    await screen.findByRole("button", { name: "Share this persona" });
    expect(paths(h.api.DELETE)).toEqual(["/v1/personas/{persona_id}/share"]);
    expect(noticed()).toEqual(["Astrid is no longer shared."]);
  });

  it("gives the owner the steps to pass on, with the address", () => {
    section(share);
    expect(
      screen.getByText(/add a custom connector in Claude/).textContent,
    ).toContain(ADDRESS);
    expect(button("Copy the steps")).toBeTruthy();
    expect(screen.getByText(/the maker of that page decides/)).toBeTruthy();
  });

  it("says so when the connector is switched off", () => {
    section(share, { connector_url: null });
    expect(screen.getByText(/The connector is switched off/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Copy the steps" })).toBeNull();
  });

  it("while sharing is off, offers only the ways to end it", async () => {
    section(share, { paused: true });
    expect(screen.getByText(/Sharing is switched off/)).toBeTruthy();
    const offered = screen
      .getAllByRole("button")
      .map((b) => b.getAttribute("aria-label") ?? b.textContent);
    expect(offered).toEqual([
      "Remove Bo",
      expect.stringMatching(/^Cancel the link made/),
      "Stop sharing",
    ]);
    // Ended while off: the api has nothing more to show, and neither has the page.
    h.api.GET.mockResolvedValue(refused(404, "error"));
    fireEvent.click(button("Stop sharing"));
    await waitFor(() => expect(screen.queryByText("Sharing")).toBeNull());
  });

  it("does not call a section it could not load unshared", async () => {
    show(<ShareSection personaId="p1" personaName="Astrid" initial={null} />);
    expect(screen.getByRole("alert").textContent).toMatch(
      /could not be loaded/,
    );
    expect(
      screen.queryByRole("button", { name: "Share this persona" }),
    ).toBeNull();
    h.api.GET.mockResolvedValue(ok({ share }));
    fireEvent.click(button("Try again"));
    await screen.findByText(/Shared as Olga/);
  });
});

describe("personas shared with you", () => {
  const base = { role: "guide", joined_at: "2026-12-20T10:00:00Z" };
  const active = {
    ...base,
    id: "c1",
    name: "Astrid",
    active: true,
    paused: false,
    shared_by: "Olga",
  };
  const ended = {
    ...base,
    id: "c2",
    name: "Kai",
    active: false,
    paused: false,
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
    expect(noticed()).toEqual([
      "You left Kai. Its memories of you are being deleted.",
    ]);
  });

  it.each(["Leave", "Delete"])("%s does nothing after a no", async (how) => {
    h.confirm.mockResolvedValue(false);
    show(<SharedWithYou personas={[active]} />);
    fireEvent.click(button(how));
    await waitFor(() => expect(h.confirm).toHaveBeenCalledTimes(1));
    expect(h.api.DELETE).not.toHaveBeenCalled();
    expect(screen.getByText("Shared by Olga")).toBeTruthy();
    expect(h.notify).not.toHaveBeenCalled();
  });

  it("while sharing is off, says why and keeps every way out", () => {
    show(<SharedWithYou personas={[{ ...active, paused: true }]} />);
    expect(screen.getByText(/switched off at the moment/)).toBeTruthy();
    expect(screen.queryByText(/You talk to a shared persona/)).toBeNull();
    const offered = screen.getAllByRole("button").map((b) => b.textContent);
    expect(offered).toEqual(["See memories", "Leave", "Delete"]);
  });

  it("a list that did not load can be asked for again", async () => {
    show(<SharedWithYou personas={null} />);
    expect(screen.getByRole("alert").textContent).toMatch(
      /could not be loaded/,
    );
    h.api.GET.mockResolvedValue(ok([active]));
    fireEvent.click(button("Try again"));
    expect(await screen.findByText("Astrid")).toBeTruthy();
    expect(screen.getByRole("alert").textContent).toBe("");
  });

  it("nobody shared anything: nothing is said", () => {
    const { container } = show(<SharedWithYou personas={[]} />);
    expect(container.textContent).toBe("");
  });

  it("leaving is not deleting", async () => {
    show(<SharedWithYou personas={[active]} />);
    fireEvent.click(button("Leave"));
    await screen.findByText(/No longer shared with you/);
    expect(paths(h.api.DELETE)).toEqual([
      "/v1/shared-personas/{persona_id}/membership",
    ]);
    expect(noticed()).toEqual(["You left Astrid."]);
  });
});

describe("the question before a persona is deleted", () => {
  function Ask() {
    const warn = useSharedDeleteWarning();
    const [said, setSaid] = useState<string | null>(null);
    return (
      <>
        <button type="button" onClick={() => void warn("p1").then(setSaid)}>
          Ask
        </button>
        {said === null ? null : <output>{`[${said}]`}</output>}
      </>
    );
  }
  async function said(answer: unknown): Promise<string | null> {
    h.api.GET.mockResolvedValue(answer);
    show(<Ask />);
    fireEvent.click(button("Ask"));
    return (await screen.findByRole("status")).textContent;
  }
  const joined = (...names: string[]) =>
    ok({ share: { members: names.map((name) => ({ id: name, name })) } });

  it("names the people it ends for", async () => {
    expect(await said(joined("Bo", "Cy"))).toContain(
      "you shared it with: Bo and Cy.",
    );
  });

  it("counts the rest of a long list", async () => {
    expect(
      await said(joined("Al", "Bo", "Cy", "Di", "Ed", "Fay", "Gus")),
    ).toContain("Al, Bo, Cy, Di, Ed, and 2 more people.");
  });

  it.each([
    ["nobody joined", joined()],
    ["it is not shared", ok({ share: null })],
    ["there is no sharing here", refused(404, "error")],
  ])("says nothing when %s", async (_when, answer) => {
    expect(await said(answer)).toBe("[]");
  });

  it("still warns when it cannot know", async () => {
    expect(await said(refused(500, "error"))).toContain("If you shared it");
  });
});
