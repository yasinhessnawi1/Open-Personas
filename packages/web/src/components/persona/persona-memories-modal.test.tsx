/**
 * R9-331: the persona Memories modal links each memory to its source the way the Memory
 * panel does (R9-328). A conversation opens its chat by `conversation_id`, a run its run
 * viewer and a task leg its task by `interaction_id` and `interaction_kind`; any other
 * source shows no link, and every id is encoded as one path segment.
 */
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { beforeEach, describe, expect, it, vi } from "vitest";
import en from "@/i18n/messages/en.json";
import type { components } from "@/lib/api/schema";
import { PersonaMemoriesModal } from "./persona-memories-modal";

type MemoryItem = components["schemas"]["PersonaMemoryItem"];

const h = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("@/lib/api/use-api", () => {
  // R9-361: one client for every render, as the real `useApi` gives.
  const api = { GET: h.get };
  return { useApi: () => api };
});

function item(id: string, origin: Partial<MemoryItem>): MemoryItem {
  return {
    id,
    name: `Memory ${id}`,
    content: `about ${id}`,
    created_at: "2026-12-01T10:00:00Z",
    conversation_id: null,
    interaction_id: null,
    interaction_kind: null,
    ...origin,
  };
}

async function openWith(items: MemoryItem[]) {
  h.get.mockResolvedValue({
    data: { available: true, total: items.length, items },
  });
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <PersonaMemoriesModal
        personaId="p1"
        count={items.length}
        trigger={<button type="button">Memories</button>}
      />
    </NextIntlClientProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Memories" }));
  await screen.findByText(`Memory ${items[0]?.id}`);
}

function rowOf(id: string): HTMLElement {
  const row = screen.getByText(`Memory ${id}`).closest("li");
  if (!row) throw new Error(`no row for ${id}`);
  return row;
}

const MODAL = en.personaPage.memoriesModal;

describe("PersonaMemoriesModal source links (R9-331)", () => {
  beforeEach(() => {
    h.get.mockReset();
  });

  it("opens a conversation memory at its chat, by conversation_id", async () => {
    await openWith([
      item("chat", {
        conversation_id: "conv_1",
        interaction_id: "conv_1",
        interaction_kind: "conversation",
      }),
    ]);

    const link = within(rowOf("chat")).getByRole("link", {
      name: MODAL.openConversation,
    });
    expect(link.getAttribute("href")).toBe("/chat/conv_1");
  });

  it("opens a run memory at its run", async () => {
    await openWith([
      item("run", { interaction_id: "run_7", interaction_kind: "agentic_run" }),
    ]);

    const link = within(rowOf("run")).getByRole("link", {
      name: MODAL.openRun,
    });
    expect(link.getAttribute("href")).toBe("/runs/run_7");
  });

  it("opens a task-leg memory at its task", async () => {
    await openWith([
      item("task", { interaction_id: "task_9", interaction_kind: "task" }),
    ]);

    const link = within(rowOf("task")).getByRole("link", {
      name: MODAL.openTask,
    });
    expect(link.getAttribute("href")).toBe("/activity/tasks/task_9");
  });

  it("shows no source link when the origin has no page", async () => {
    await openWith([
      item("voice", { interaction_id: "v_1", interaction_kind: "voice" }),
      item("none", {}),
    ]);

    expect(within(rowOf("voice")).queryByRole("link")).toBeNull();
    expect(within(rowOf("none")).queryByRole("link")).toBeNull();
  });

  it("reads the memories once per opening", async () => {
    // R9-361: the real `useApi` keeps one client, so a re-render while the read is still
    // in flight does not cancel and repeat it. The read is held open until the dialog has
    // re-rendered; a mock that built a new client per render would issue a second read.
    let release: (value: unknown) => void = () => undefined;
    h.get.mockReturnValue(
      new Promise((resolve) => {
        release = resolve;
      }),
    );
    const one = [item("one", {})];
    const tree = () => (
      <NextIntlClientProvider locale="en" messages={en}>
        <PersonaMemoriesModal
          personaId="p1"
          count={one.length}
          trigger={<button type="button">Memories</button>}
        />
      </NextIntlClientProvider>
    );
    const { rerender } = render(tree());
    fireEvent.click(screen.getByRole("button", { name: "Memories" }));
    await waitFor(() => expect(h.get).toHaveBeenCalled());
    rerender(tree());
    rerender(tree());
    await act(async () => {
      release({ data: { available: true, total: one.length, items: one } });
    });
    await screen.findByText("Memory one");
    expect(h.get).toHaveBeenCalledTimes(1);
  });

  it("encodes the id as one path segment", async () => {
    await openWith([
      item("odd", {
        conversation_id: "a/b?c#d",
        interaction_id: "a/b?c#d",
        interaction_kind: "conversation",
      }),
    ]);

    const link = within(rowOf("odd")).getByRole("link", {
      name: MODAL.openConversation,
    });
    expect(link.getAttribute("href")).toBe(
      `/chat/${encodeURIComponent("a/b?c#d")}`,
    );
  });
});
