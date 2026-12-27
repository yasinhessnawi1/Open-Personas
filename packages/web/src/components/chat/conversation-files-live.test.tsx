/**
 * The open Files preview follows the file it shows (Spec FV0): the real panel, list hook,
 * event subscriber and renderers over a fake server, driven by live-channel events. Only
 * pdf.js is replaced: its stand-in shows the text of the bytes it was given.
 */

import { act, render, screen, waitFor } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { FileVersionRefresh } from "@/components/providers/file-version-refresh";
import type { MeEventHandler } from "@/components/providers/me-events-provider";
import en from "@/i18n/messages/en.json";

const auth = vi.hoisted(() => ({
  getToken: () => Promise.resolve("test-token"),
}));
vi.mock("@/auth", () => ({ useAuth: () => auth }));

// The latest handler of each subscriber, as the real provider keeps it.
const channel = vi.hoisted(() => ({
  subscribers: new Set<{ type: string; handler: MeEventHandler }>(),
}));
vi.mock("@/components/providers/me-events-provider", async () => {
  const { useEffect, useRef } = await import("react");
  return {
    useMeEvent: (type: string, handler: MeEventHandler) => {
      const latest = useRef(handler);
      latest.current = handler;
      useEffect(() => {
        const entry = {
          type,
          handler: (data: Record<string, unknown>) => latest.current(data),
        };
        channel.subscribers.add(entry);
        return () => {
          channel.subscribers.delete(entry);
        };
      }, [type]);
    },
  };
});
async function fire(type: string, data: Record<string, unknown> = {}) {
  await act(async () => {
    for (const s of [...channel.subscribers])
      if (s.type === type) s.handler(data);
  });
}

/** The bytes behind each object URL. */
const blobs = vi.hoisted(() => new Map<string, Blob>());
vi.mock("react-pdf", async () => {
  const { useEffect, useState } = await import("react");
  return {
    pdfjs: { version: "0", GlobalWorkerOptions: {} },
    Page: () => null,
    Document: ({ file }: { file: string }) => {
      const [text, setText] = useState("");
      useEffect(() => {
        const reader = new FileReader();
        reader.onload = () => setText(String(reader.result));
        reader.readAsText(blobs.get(file) ?? new Blob(["REVOKED"]));
      }, [file]);
      return <p>{text}</p>;
    },
  };
});

import { clearAuthedImageCache } from "@/lib/authed-image-cache";
import { ConversationFiles } from "./conversation-files";

const OLD_REF = "files/11111111111111111111111111111111/notes.txt";
const NEW_REF = "files/22222222222222222222222222222222/notes.txt";
const DOC_REF = "conversations/c1/documents/lease-1.txt";
const PDF_REF = "conversations/c1/documents/form-1.pdf";

/** The server: what is listed, the bytes at each ref, and the file every ref belongs to. */
const server = {
  listed: [] as string[],
  bytes: {} as Record<string, string>,
  files: {} as Record<
    string,
    { head: string; refs: string[]; documentRef: string | null }
  >,
  asked: [] as string[],
};

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function fileRef(id: string) {
  return {
    file_id: id,
    persona_id: "p1",
    conversation_id: "c1",
    document_ref: server.files[id].documentRef,
  };
}

function answer(url: URL): Response {
  const path = decodeURIComponent(url.pathname);
  server.asked.push(path);
  if (path === "/v1/personas/p1/artifacts") {
    const items = server.listed.map((ref) => ({
      ref,
      size_bytes: server.bytes[ref].length,
      media_type: ref.endsWith(".pdf") ? "application/pdf" : "text/plain",
      metadata: null,
    }));
    return json({ total: items.length, limit: 50, offset: 0, items });
  }
  if (path === "/v1/personas/p1/files/resolve") {
    const ref = url.searchParams.get("ref") ?? "";
    const id = Object.keys(server.files).find((f) =>
      server.files[f].refs.includes(ref),
    );
    return id
      ? json({ file: fileRef(id), version: 1 })
      : json({ error: "not_found" }, 404);
  }
  if (path.startsWith("/v1/personas/p1/files/")) {
    const id = path.split("/").pop() ?? "";
    if (!server.files[id]) return json({ error: "not_found" }, 404);
    const head = server.files[id].head;
    return json({
      file: fileRef(id),
      head: { workspace_path: head, size_bytes: 1 },
    });
  }
  const ref = path.replace("/v1/personas/p1/uploads/", "");
  if (!(ref in server.bytes)) return new Response("", { status: 404 });
  const res = new Response(server.bytes[ref]);
  // jsdom's object URLs and FileReader take its own Blob, not the one of fetch.
  const blob = new Blob([server.bytes[ref]]);
  Object.defineProperty(res, "blob", { value: async () => blob });
  return res;
}

beforeEach(() => {
  server.listed = [];
  server.bytes = {};
  server.files = {};
  server.asked = [];
  channel.subscribers.clear();
  clearAuthedImageCache();
  blobs.clear();
  let minted = 0;
  URL.createObjectURL = vi.fn((blob: Blob) => {
    minted += 1;
    blobs.set(`blob:${minted}`, blob);
    return `blob:${minted}`;
  }) as typeof URL.createObjectURL;
  URL.revokeObjectURL = vi.fn((url: string) => {
    blobs.delete(url);
  });
  globalThis.fetch = vi.fn(async (input: RequestInfo | URL) =>
    answer(new URL(input instanceof Request ? input.url : String(input))),
  ) as unknown as typeof fetch;
});

function renderPanel() {
  return render(
    <NextIntlClientProvider locale="en" messages={en}>
      <FileVersionRefresh />
      <ConversationFiles
        personaId="p1"
        conversationId="c1"
        personaName="Mara"
        open
        onOpenChange={() => {}}
      />
    </NextIntlClientProvider>,
  );
}

const EDITED = {
  v: 1,
  type: "file.version",
  version: 2,
  persona_id: "p1",
  conversation_id: "c1",
};

function produced() {
  server.listed = [OLD_REF];
  server.bytes = { [OLD_REF]: "OLD TEXT" };
  server.files = { f1: { head: OLD_REF, refs: [OLD_REF], documentRef: null } };
}
function editProduced() {
  server.listed = [NEW_REF];
  server.bytes[NEW_REF] = "NEW TEXT";
  server.files.f1 = {
    head: NEW_REF,
    refs: [OLD_REF, NEW_REF],
    documentRef: null,
  };
}
function attached() {
  server.listed = [DOC_REF];
  server.bytes = { [DOC_REF]: "OLD TEXT" };
  server.files = {
    d1: { head: "files/33/lease.txt", refs: [DOC_REF], documentRef: "lease-1" },
    other: { head: NEW_REF, refs: [NEW_REF], documentRef: null },
  };
}
function attachedPdf() {
  server.listed = [PDF_REF];
  server.bytes = { [PDF_REF]: "OLD TEXT" };
  server.files = {
    d1: { head: "files/44/form.pdf", refs: [PDF_REF], documentRef: "form-1" },
  };
}
const contentReads = () =>
  server.asked.filter((p) => p.includes("/uploads/")).length;

describe("the open Files preview", () => {
  it("shows the new version of a produced file, which has a new ref", async () => {
    produced();
    renderPanel();
    await screen.findByText("OLD TEXT");

    editProduced();
    await fire("file.version", { ...EDITED, file_id: "f1" });

    await screen.findByText("NEW TEXT");
    expect(screen.queryByText("OLD TEXT")).toBeNull();
    expect(screen.queryByText(en.chat.files.selectPrompt)).toBeNull();
  });

  it("shows the new text of an attached document, which keeps its ref", async () => {
    attached();
    renderPanel();
    await screen.findByText("OLD TEXT");

    server.bytes[DOC_REF] = "NEW TEXT";
    await fire("file.version", { ...EDITED, file_id: "d1" });

    await screen.findByText("NEW TEXT");
    expect(screen.queryByText("OLD TEXT")).toBeNull();
    // Past the browser cache: the address is the one of the old text.
    expect(globalThis.fetch).toHaveBeenCalledWith(
      expect.stringContaining(DOC_REF),
      expect.objectContaining({ cache: "no-store" }),
    );
  });

  it("shows the new version of an attached PDF, which keeps its ref", async () => {
    attachedPdf();
    renderPanel();
    await screen.findByText("OLD TEXT");

    server.bytes[PDF_REF] = "NEW TEXT";
    await fire("file.version", { ...EDITED, file_id: "d1" });

    await screen.findByText("NEW TEXT");
    expect(screen.queryByText("OLD TEXT")).toBeNull();
  });

  it("shows the new version of a PDF edited while the panel was closed", async () => {
    attachedPdf();
    const first = renderPanel();
    await screen.findByText("OLD TEXT");
    first.unmount();

    server.bytes[PDF_REF] = "NEW TEXT";
    renderPanel();

    await screen.findByText("NEW TEXT");
  });

  it("is not loaded again when another file changed", async () => {
    attached();
    renderPanel();
    await screen.findByText("OLD TEXT");
    const reads = contentReads();
    expect(reads).toBeGreaterThan(0);

    await fire("file.version", { ...EDITED, file_id: "other" });

    await waitFor(() =>
      expect(server.asked).toContain("/v1/personas/p1/files/other"),
    );
    await act(async () => {});
    expect(contentReads()).toBe(reads);
  });

  it.each([
    ["a produced file", produced, editProduced],
    [
      "an attached document",
      attached,
      () => {
        server.bytes[DOC_REF] = "NEW TEXT";
      },
    ],
    [
      "an attached PDF",
      attachedPdf,
      () => {
        server.bytes[PDF_REF] = "NEW TEXT";
      },
    ],
  ])(
    "catches up on %s after the channel lost events",
    async (_name, before, edit) => {
      before();
      renderPanel();
      await screen.findByText("OLD TEXT");

      edit();
      await fire("resync");

      await screen.findByText("NEW TEXT");
    },
  );

  it("asks for a file when the one it showed was deleted", async () => {
    produced();
    renderPanel();
    await screen.findByText("OLD TEXT");

    server.listed = [];
    server.bytes = {};
    server.files = {};
    await fire("sidebar.changed");

    await screen.findByText(en.chat.files.selectPrompt);
    expect(screen.queryByText("OLD TEXT")).toBeNull();
  });
});
