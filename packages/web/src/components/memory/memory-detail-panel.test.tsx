/**
 * Spec K11 (T5, D-K11-1 / D-K11-4) — `<MemoryDetailPanel>` delete-flow tests.
 *
 * A concept-node delete now previews cross-persona episodic evidence first
 * (`forget-preview`): candidates open the cross-layer `<ForgetConfirmDialog>`
 * (never the old plain confirm); no candidates — or a preview failure — falls
 * back to the pre-K11 plain-delete confirm + `DELETE /nodes/{id}` (D-K11-4
 * back-compat). Reuses the real `<ForgetConfirmDialog>` (not mocked) so the
 * body it POSTs is proven end-to-end, not just the wiring intent.
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { beforeEach, describe, expect, it, vi } from "vitest";
import en from "@/i18n/messages/en.json";
import type { ForgetCandidate, MemoryNodeDetail } from "@/lib/api";
import { MemoryDetailPanel } from "./memory-detail-panel";

const h = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  del: vi.fn(),
  patch: vi.fn(),
  confirm: vi.fn(async () => true),
  notify: vi.fn(),
  push: vi.fn(),
}));

vi.mock("@/lib/api/use-api", () => {
  // R9-361: one client for every render, as the real `useApi` gives.
  const api = { GET: h.get, POST: h.post, DELETE: h.del, PATCH: h.patch };
  return { useApi: () => api };
});
vi.mock("@/components/providers/confirm-provider", () => ({
  useConfirm: () => h.confirm,
}));
vi.mock("@/components/providers/notification-provider", () => ({
  useNotify: () => ({ notify: h.notify }),
}));
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: h.push }),
}));

const DETAIL: MemoryNodeDetail = {
  id: "n1",
  kind: "fact",
  label: "Balto is a dog",
  content: "Balto is the user's dog.",
  wellbeing_category: null,
  created_at: "2026-01-01T10:00:00Z",
  origin: {
    source: "persona_self",
    persona_id: "astrid",
    persona_name: "Astrid Berg",
    interaction_id: null,
    conversation_id: null,
    written_at: "2026-01-01T10:00:00Z",
  },
  evolution: [],
  links: [],
};

const CANDIDATES: ForgetCandidate[] = [
  {
    persona_id: "astrid",
    persona_name: "Astrid Berg",
    chunk_id: "c1",
    kind: "raw",
    text: "USER: Balto is my dog.",
    score: 0.91,
  },
];

function renderPanel(detail: MemoryNodeDetail = DETAIL) {
  const onDeleted = vi.fn();
  const panel = (shown: MemoryNodeDetail) => (
    <NextIntlClientProvider locale="en" messages={en}>
      <MemoryDetailPanel
        nodeId={shown.id}
        onClose={vi.fn()}
        onTraverse={vi.fn()}
        onDeleted={onDeleted}
        initialDetail={shown}
      />
    </NextIntlClientProvider>
  );
  const { rerender } = render(panel(detail));
  return {
    onDeleted,
    /** Another memory in the same panel, which stays mounted on the page. */
    show: (next: MemoryNodeDetail) => rerender(panel(next)),
  };
}

beforeEach(() => {
  h.get.mockReset();
  h.post.mockReset();
  h.del.mockReset();
  h.patch.mockReset();
  h.confirm.mockReset();
  h.confirm.mockResolvedValue(true);
  h.notify.mockReset();
  h.push.mockReset();
  h.del.mockResolvedValue({ data: {} });
});

describe("MemoryDetailPanel — cross-layer forget (K11-T5)", () => {
  it("no episodic candidates: previews, then falls back to the plain confirm + DELETE", async () => {
    h.post.mockResolvedValueOnce({ data: { candidates: [] } });
    const { onDeleted } = renderPanel();

    fireEvent.click(screen.getByRole("button", { name: /Delete/ }));

    await waitFor(() =>
      expect(h.post).toHaveBeenCalledWith(
        "/v1/memory/nodes/{node_id}/forget-preview",
        expect.objectContaining({ params: { path: { node_id: "n1" } } }),
      ),
    );
    await waitFor(() => expect(h.confirm).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(h.del).toHaveBeenCalledWith(
        "/v1/memory/nodes/{node_id}",
        expect.objectContaining({ params: { path: { node_id: "n1" } } }),
      ),
    );
    await waitFor(() => expect(onDeleted).toHaveBeenCalledWith("n1"));
    // The candidate dialog never appeared for an empty preview.
    expect(screen.queryByText(/Also forget/)).not.toBeInTheDocument();
  });

  it("declining the plain confirm leaves the node intact", async () => {
    h.post.mockResolvedValueOnce({ data: { candidates: [] } });
    h.confirm.mockResolvedValueOnce(false);
    const { onDeleted } = renderPanel();

    fireEvent.click(screen.getByRole("button", { name: /Delete/ }));
    await waitFor(() => expect(h.confirm).toHaveBeenCalledTimes(1));
    expect(h.del).not.toHaveBeenCalled();
    expect(onDeleted).not.toHaveBeenCalled();
  });

  it("candidates found: opens the cross-layer confirm instead of the plain confirm", async () => {
    h.post.mockResolvedValueOnce({ data: { candidates: CANDIDATES } });
    renderPanel();

    fireEvent.click(screen.getByRole("button", { name: /Delete/ }));

    expect(await screen.findByText(/Also forget/)).toBeInTheDocument();
    expect(screen.getByText("Astrid Berg")).toBeInTheDocument();
    // The old plain confirm never fires when there's evidence to review.
    expect(h.confirm).not.toHaveBeenCalled();
    expect(h.del).not.toHaveBeenCalled();
  });

  it("confirming the cross-layer dialog POSTs the kept set and forgets everywhere", async () => {
    h.post.mockResolvedValueOnce({ data: { candidates: CANDIDATES } });
    h.post.mockResolvedValueOnce({ data: {} }); // the forget commit
    const { onDeleted } = renderPanel();

    fireEvent.click(screen.getByRole("button", { name: /Delete/ }));
    await screen.findByText(/Also forget/);
    fireEvent.click(screen.getByRole("button", { name: "Forget everywhere" }));

    await waitFor(() =>
      expect(h.post).toHaveBeenCalledWith(
        "/v1/memory/nodes/{node_id}/forget",
        expect.objectContaining({
          params: { path: { node_id: "n1" } },
          body: { episodic: [{ persona_id: "astrid", chunk_id: "c1" }] },
        }),
      ),
    );
    await waitFor(() => expect(onDeleted).toHaveBeenCalledWith("n1"));
    // The plain DELETE never fires on the cross-layer path.
    expect(h.del).not.toHaveBeenCalled();
  });

  it("cancelling the cross-layer dialog forgets nothing", async () => {
    h.post.mockResolvedValueOnce({ data: { candidates: CANDIDATES } });
    const { onDeleted } = renderPanel();

    fireEvent.click(screen.getByRole("button", { name: /Delete/ }));
    await screen.findByText(/Also forget/);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    expect(screen.queryByText(/Also forget/)).not.toBeInTheDocument();
    expect(h.del).not.toHaveBeenCalled();
    expect(onDeleted).not.toHaveBeenCalled();
    expect(h.post).toHaveBeenCalledTimes(1); // preview only
  });

  it("a preview failure falls back to the plain confirm + DELETE rather than blocking", async () => {
    h.post.mockRejectedValueOnce(new Error("network"));
    const { onDeleted } = renderPanel();

    fireEvent.click(screen.getByRole("button", { name: /Delete/ }));
    await waitFor(() => expect(h.confirm).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(h.del).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(onDeleted).toHaveBeenCalledWith("n1"));
  });
});

describe("MemoryDetailPanel: the next memory after a delete (R9-434)", () => {
  it.each([
    ["on its own", []],
    ["with its moments", CANDIDATES],
  ])("can be corrected and deleted after one deleted %s", async (_, found) => {
    h.post.mockResolvedValueOnce({ data: { candidates: found } });
    h.post.mockResolvedValue({ data: {} });
    const { onDeleted, show } = renderPanel();
    fireEvent.click(screen.getByRole("button", { name: /Delete/ }));
    if (found.length > 0) {
      fireEvent.click(
        await screen.findByRole("button", { name: "Forget everywhere" }),
      );
    }
    await waitFor(() => expect(onDeleted).toHaveBeenCalledWith("n1"));

    show({ ...DETAIL, id: "n2", content: "Lives in Oslo." });
    fireEvent.change(screen.getByRole("textbox"), {
      target: { value: "Lives in Bergen." },
    });
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /Delete/ })).toBeEnabled(),
    );
    expect(
      screen.getByRole("button", { name: en.memory.saveCorrection }),
    ).toBeEnabled();
  });
});

/** A detail whose origin is the given provenance (the rest is DETAIL). */
function withOrigin(
  origin: Partial<MemoryNodeDetail["origin"]>,
): MemoryNodeDetail {
  return { ...DETAIL, origin: { ...DETAIL.origin, ...origin } };
}

describe("MemoryDetailPanel: open the source conversation (R-K5-OPEN-CONV)", () => {
  it("a chat origin opens /chat/{conversation_id}", () => {
    renderPanel(
      withOrigin({ interaction_id: "conv-1", conversation_id: "conv-1" }),
    );

    fireEvent.click(screen.getByRole("button", { name: /Open conversation/ }));

    expect(h.push).toHaveBeenCalledWith("/chat/conv-1");
  });

  it("links by conversation_id, never by the interaction id", () => {
    renderPanel(
      withOrigin({
        interaction_id: "interaction-9",
        conversation_id: "conv-2",
      }),
    );

    fireEvent.click(screen.getByRole("button", { name: /Open conversation/ }));

    expect(h.push).toHaveBeenCalledWith("/chat/conv-2");
    expect(h.push).not.toHaveBeenCalledWith("/chat/interaction-9");
  });

  it("a run-sourced origin shows no conversation link", () => {
    renderPanel(withOrigin({ interaction_id: "run-1", conversation_id: null }));

    expect(
      screen.queryByRole("button", { name: /Open conversation/ }),
    ).not.toBeInTheDocument();
    expect(h.push).not.toHaveBeenCalled();
  });

  it("an origin with no source reference shows no conversation link", () => {
    renderPanel();

    expect(
      screen.queryByRole("button", { name: /Open conversation/ }),
    ).not.toBeInTheDocument();
  });
});

describe("MemoryDetailPanel: open the source by its kind (R9-328)", () => {
  it("a run origin opens its run at /runs/{interaction_id}", () => {
    renderPanel(
      withOrigin({
        interaction_id: "run-1",
        interaction_kind: "agentic_run",
        conversation_id: null,
      }),
    );

    fireEvent.click(screen.getByRole("button", { name: /Open run/ }));

    expect(h.push).toHaveBeenCalledWith("/runs/run-1");
    expect(
      screen.queryByRole("button", { name: /Open conversation/ }),
    ).not.toBeInTheDocument();
  });

  it("a task leg origin opens its task at /activity/tasks/{interaction_id}", () => {
    renderPanel(
      withOrigin({
        interaction_id: "task-9",
        interaction_kind: "task",
        conversation_id: null,
      }),
    );

    fireEvent.click(screen.getByRole("button", { name: /Open task/ }));

    expect(h.push).toHaveBeenCalledWith("/activity/tasks/task-9");
  });

  it("a conversation origin still opens /chat/{conversation_id}", () => {
    renderPanel(
      withOrigin({
        interaction_id: "conv-1",
        interaction_kind: "conversation",
        conversation_id: "conv-1",
      }),
    );

    fireEvent.click(screen.getByRole("button", { name: /Open conversation/ }));

    expect(h.push).toHaveBeenCalledWith("/chat/conv-1");
    expect(
      screen.queryByRole("button", { name: /Open run/ }),
    ).not.toBeInTheDocument();
  });

  it("an id that is not a path segment is encoded, never spliced raw", () => {
    renderPanel(
      withOrigin({
        interaction_id: "run/../x?y",
        interaction_kind: "agentic_run",
        conversation_id: null,
      }),
    );

    fireEvent.click(screen.getByRole("button", { name: /Open run/ }));

    expect(h.push).toHaveBeenCalledWith("/runs/run%2F..%2Fx%3Fy");
  });

  it.each([
    ["an unknown kind", { interaction_id: "x-1", interaction_kind: "voice" }],
    [
      "a run with no id",
      { interaction_id: null, interaction_kind: "agentic_run" },
    ],
    ["a task with no id", { interaction_id: null, interaction_kind: "task" }],
    [
      "a legacy entry with no kind",
      { interaction_id: "x-2", interaction_kind: null },
    ],
  ])("%s shows no source link", (_label, origin) => {
    renderPanel(withOrigin({ ...origin, conversation_id: null }));

    for (const name of [/Open conversation/, /Open run/, /Open task/]) {
      expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
    }
    expect(h.push).not.toHaveBeenCalled();
  });
});
