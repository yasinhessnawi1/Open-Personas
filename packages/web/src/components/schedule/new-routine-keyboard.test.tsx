/** The "New routine" form is a dialog the keyboard is in, whichever way it was opened. */
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { beforeEach, expect, it, vi } from "vitest";
import { CommandPalette } from "@/components/shell/command-palette";
import {
  EMPTY_NAV_COUNTS,
  type SidebarData,
} from "@/components/shell/sidebar-data";
import messages from "@/i18n/messages/en.json";
import { CalendarView } from "./calendar-view";

// The address, followed by push and by history.replaceState, as Next does it.
const nav = vi.hoisted(() => {
  const listeners = new Set<() => void>();
  const replace = window.history.replaceState.bind(window.history);
  const go = (href: string) => {
    replace(null, "", href);
    for (const listener of listeners) listener();
  };
  const subscribe = (listener: () => void) => {
    listeners.add(listener);
    return () => void listeners.delete(listener);
  };
  return { go, subscribe, router: { push: go, refresh: () => {} } };
});
vi.mock("next/navigation", async () => {
  const { useSyncExternalStore } = await import("react");
  return {
    useRouter: () => nav.router,
    useSearchParams: () =>
      new URLSearchParams(
        useSyncExternalStore(nav.subscribe, () => window.location.search),
      ),
  };
});
const auth = vi.hoisted(() => ({ getToken: async () => "t" }));
vi.mock("@/auth", () => ({ useAuth: () => auth }));
vi.mock("@/app/actions", () => ({ startChat: vi.fn(), startVoice: vi.fn() }));
vi.mock("@/components/providers/confirm-provider", () => ({
  useConfirm: () => vi.fn(),
}));
vi.mock("@/components/providers/notification-provider", () => ({
  useNotify: () => ({ notify: vi.fn() }),
}));
vi.mock("@/components/hologram/holograms-provider", () => ({
  useHologramOf: () => null,
}));
vi.mock("@/lib/hooks/use-sidebar-refresh", () => ({
  useSidebarRefresh: () => vi.fn(),
}));
vi.mock("@/lib/api/schedule-client", async (importActual) => ({
  ...(await importActual<typeof import("@/lib/api/schedule-client")>()),
  fetchOccurrences: async () => ({
    occurrences: [],
    history: [],
    cadences: {},
    truncated: false,
  }),
}));

const astrid = { id: "astrid", name: "Astrid" };
const data = {
  personas: [{ ...astrid, role: "assistant", avatar_url: null }],
  conversations: [],
  counts: EMPTY_NAV_COUNTS,
  memoryAvailable: false,
} as unknown as SidebarData;

async function openPage() {
  render(
    <NextIntlClientProvider locale="en" messages={messages} timeZone="UTC">
      <CommandPalette data={data} />
      <CalendarView personas={[astrid]} />
    </NextIntlClientProvider>,
  );
  await screen.findByRole("heading", { level: 1 });
}
const subject = () =>
  screen.findByLabelText(messages.schedule.create.subjectLabel);
const form = () => screen.queryByRole("dialog", { name: "New routine" });
const press = (key: string) =>
  fireEvent.keyDown(document.activeElement as Element, { key });
const type = (value: string) =>
  fireEvent.change(document.activeElement as Element, { target: { value } });

beforeEach(() => {
  nav.go("/schedule");
  vi.spyOn(window.history, "replaceState").mockImplementation((_s, _t, url) =>
    act(() => nav.go(String(url))),
  );
});

it("the New routine button: focus goes into the form, Escape gives it back", async () => {
  await openPage();
  const button = screen.getByRole("button", { name: "New routine" });
  button.focus();
  fireEvent.click(button);
  const field = await subject();
  await waitFor(() => expect(field).toHaveFocus());

  press("Escape");

  await waitFor(() => expect(form()).toBeNull());
  await waitFor(() => expect(button).toHaveFocus());
});

it("New routine for a persona in the command palette: focus goes in, and Escape puts it on the page's button", async () => {
  await openPage();
  fireEvent.keyDown(window, { key: "k", ctrlKey: true });
  await waitFor(() => expect(document.activeElement?.tagName).toBe("INPUT"));
  type("astrid");
  press("Enter");
  await screen.findByText("New routine for Astrid");
  type("routine");
  press("Enter");
  const field = await subject();
  await waitFor(() => expect(field).toHaveFocus());

  press("Escape");

  await waitFor(() => expect(form()).toBeNull());
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "New routine" })).toHaveFocus(),
  );
});

it("Escape does not close the form through the persona picker's menu", async () => {
  await openPage();
  fireEvent.click(screen.getByRole("button", { name: "New routine" }));
  fireEvent.click(await screen.findByLabelText("Who should run it?"));
  const item = await screen.findByRole("menuitem", { name: /Astrid/ });
  item.focus();

  fireEvent.keyDown(item, { key: "Escape" });

  await waitFor(() => expect(screen.queryByRole("menuitem")).toBeNull());
  expect(form()).not.toBeNull();
});
