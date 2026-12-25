import { act, renderHook } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const toast = vi.hoisted(() => {
  let made = 0;
  return {
    success: vi.fn(),
    error: vi.fn(),
    info: vi.fn(),
    warning: vi.fn(),
    // As sonner does: a new id, or the one that was given.
    loading: vi.fn((_title: string, options?: { id?: string }) => {
      if (options?.id) return options.id;
      made += 1;
      return `toast-${made}`;
    }),
    restart: () => {
      made = 0;
    },
  };
});
const uploadDocument = vi.hoisted(() => vi.fn());

vi.mock("@/auth", () => ({
  useAuth: () => ({ getToken: () => Promise.resolve("test-token") }),
}));
vi.mock("@/components/patterns/toast", () => ({ toast }));
vi.mock("@/lib/upload", () => ({ uploadDocument, uploadImage: vi.fn() }));

import { NotificationProvider } from "@/components/providers/notification-provider";
import messages from "@/i18n/messages/en.json";
import { ApiError } from "@/lib/api/client";
import { useComposerAttachments } from "./use-composer-attachments";

/** One upload that the server has not answered yet. */
interface Open {
  name: string;
  answer: () => void;
  refuse: (error: Error) => void;
  progress: (fraction: number | null) => void;
}
const open: Open[] = [];
const onDocumentAttached = vi.fn();
const onDocumentError = vi.fn();

function wrapper({ children }: { children: ReactNode }) {
  return (
    <NextIntlClientProvider locale="en" messages={messages}>
      <NotificationProvider>{children}</NotificationProvider>
    </NextIntlClientProvider>
  );
}

function attach() {
  return renderHook(
    () =>
      useComposerAttachments({
        conversationId: "conv_1",
        personaId: "persona_a",
        onDocumentAttached,
        onDocumentError,
      }),
    { wrapper },
  ).result;
}

/** Do `work`, and let everything that follows from it at once happen. */
async function settled(work: () => void) {
  await act(async () => {
    work();
    await vi.advanceTimersByTimeAsync(0);
  });
}

/** Let the time pass that a timer waits for. */
function later() {
  act(() => {
    vi.runOnlyPendingTimers();
  });
}

/** Give the files to the composer at once, as a drop does. */
async function drop(...names: string[]) {
  const hook = attach();
  await settled(() => {
    for (const name of names) {
      void hook.current.uploadDocumentFile(new File(["x"], name));
    }
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.clearAllMocks();
  toast.restart();
  open.length = 0;
  uploadDocument.mockImplementation(
    (
      _persona: string,
      _conversation: string,
      file: File,
      options: { onProgress: Open["progress"] },
    ) =>
      new Promise((resolve, reject) => {
        open.push({
          name: file.name,
          answer: () => resolve({ doc_ref: file.name, filename: file.name }),
          refuse: reject,
          progress: options.onProgress,
        });
      }),
  );
});
afterEach(() => vi.useRealTimers());

describe("documents that are attached at once", () => {
  it("are uploaded one after another, and one that fails does not stop the others", async () => {
    await drop("a.pdf", "b.pdf", "c.pdf");

    expect(open.map((o) => o.name)).toEqual(["a.pdf"]);
    expect(toast.loading.mock.calls.map(([title]) => title)).toEqual([
      "Uploading a.pdf\u2026",
      "b.pdf is waiting for the files before it.",
      "c.pdf is waiting for the files before it.",
    ]);

    await settled(() => open[0].answer());
    expect(open.map((o) => o.name)).toEqual(["a.pdf", "b.pdf"]);
    expect(toast.loading).toHaveBeenLastCalledWith("Uploading b.pdf\u2026", {
      id: "toast-2",
    });

    await settled(() =>
      open[1].refuse(
        new ApiError(
          422,
          {
            detail: {
              error: "corrupt_document",
              context: { reason: "encrypted" },
            },
          },
          { limit: null, remaining: null, reset: null, retryAfter: null },
        ),
      ),
    );
    expect(open.map((o) => o.name)).toEqual(["a.pdf", "b.pdf", "c.pdf"]);
    await settled(() => open[2].answer());

    expect(onDocumentAttached.mock.calls.map(([ref]) => ref.filename)).toEqual([
      "a.pdf",
      "c.pdf",
    ]);
    expect(onDocumentError).toHaveBeenCalledTimes(1);
    expect(toast.error).toHaveBeenCalledTimes(1);
    expect(toast.error.mock.calls[0][0]).toContain("b.pdf has a password.");
    expect(toast.error.mock.calls[0][1]).toMatchObject({ id: "toast-2" });
  });
});

describe("a document that is sent and not answered yet", () => {
  const READING = "Still reading a.pdf. Long documents take a while.";

  it("is said to be read, in the same toast", async () => {
    await drop("a.pdf");

    act(() => open[0].progress(0.5));
    later();
    expect(toast.loading).toHaveBeenCalledTimes(1);

    act(() => open[0].progress(1));
    later();
    expect(toast.loading).toHaveBeenLastCalledWith(READING, { id: "toast-1" });
  });

  it("is not said to be read any more when the answer has come", async () => {
    await drop("a.pdf");

    act(() => open[0].progress(1));
    await settled(() => open[0].answer());
    later();

    expect(toast.success).toHaveBeenCalledTimes(1);
    expect(toast.loading).toHaveBeenCalledTimes(1);
  });
});
