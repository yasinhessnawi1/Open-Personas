/**
 * Issue #16 - the Start-now door reads the attached files back off the form.
 *
 * The dialog posts the landed workspace refs as one hidden field, because a server action
 * receives a FormData and nothing else. If this half were missing, the chips would look
 * right and the persona would still get nothing, which is the exact shape of defect this
 * project keeps finding. The POST body is the assertion.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";

const post = vi.hoisted(() => vi.fn());
const redirect = vi.hoisted(() => vi.fn());

vi.mock("next/navigation", async (importOriginal) => ({
  ...(await importOriginal<typeof import("next/navigation")>()),
  redirect,
}));
vi.mock("next-intl/server", () => ({
  getTranslations: async (ns: "tasks") => (key: "dispatchError") =>
    messages[ns][key],
}));
vi.mock("@/lib/api/server", () => ({
  serverApi: async () => ({ POST: post }),
}));

import { startTask } from "./actions";

function form(fields: Record<string, string>): FormData {
  const fd = new FormData();
  for (const [k, v] of Object.entries(fields)) fd.append(k, v);
  return fd;
}

const REF = {
  ref: "uploads/9f2c0a.md",
  filename: "brief.md",
  media_type: "text/markdown",
};

/** What the API client gives back for an accepted and for a refused task. */
const started = (task_id: string) => ({ data: { task_id } });
const refused = (status: number, error: string, detail: string) => ({
  error: { error, detail },
  response: new Response(null, { status }),
});

beforeEach(() => {
  vi.clearAllMocks();
});

describe("startTask", () => {
  it("sends the attached refs with the task", async () => {
    post.mockResolvedValue(started("t_new"));
    await startTask(
      form({
        persona_id: "kai",
        task: "summarise these",
        attachments: JSON.stringify([REF]),
      }),
    );
    expect(post.mock.calls[0][1].body).toEqual({
      task: "summarise these",
      attachments: [REF],
    });
    expect(redirect).toHaveBeenCalledWith("/activity/tasks/t_new");
  });

  it("sends an empty list when nothing was attached", async () => {
    post.mockResolvedValue(started("t2"));
    await startTask(form({ persona_id: "kai", task: "just think" }));
    expect(post.mock.calls[0][1].body).toEqual({
      task: "just think",
      attachments: [],
    });
  });

  it("drops a field it did not write rather than losing the goal", async () => {
    // A truncated or tampered value is not a reason to refuse the task the person typed.
    post.mockResolvedValue(started("t3"));
    await startTask(
      form({ persona_id: "kai", task: "carry on", attachments: "{not json" }),
    );
    expect(post.mock.calls[0][1].body).toEqual({
      task: "carry on",
      attachments: [],
    });
  });

  it("hands back the API's sentence when no worker is running (R9-363)", async () => {
    post.mockResolvedValue(
      refused(
        503,
        "background_work_unavailable",
        "Background work can't run right now.",
      ),
    );
    const said = await startTask(form({ persona_id: "kai", task: "carry on" }));
    expect(said?.message).toBe("Background work can't run right now.");
    expect(redirect).not.toHaveBeenCalled();
  });

  it("ignores entries with no ref", async () => {
    post.mockResolvedValue(started("t4"));
    await startTask(
      form({
        persona_id: "kai",
        task: "carry on",
        attachments: JSON.stringify([{ filename: "ghost.md" }, REF]),
      }),
    );
    expect(post.mock.calls[0][1].body.attachments).toEqual([REF]);
  });
});

describe("startTask when no task was started (R9-430)", () => {
  const carryOn = () => form({ persona_id: "kai", task: "carry on" });

  it("hands back that the credits have run out", async () => {
    const sentence = "You're out of credits. Upgrade your plan to keep going.";
    post.mockResolvedValue(refused(402, "credits_exhausted", sentence));
    expect(await startTask(carryOn())).toEqual({
      message: sentence,
      see: "billing",
    });
    expect(redirect).not.toHaveBeenCalled();
  });

  it("asks to wait a minute after too many tasks", async () => {
    post.mockResolvedValue(
      refused(429, "rate_limit_exceeded", "rate limit exceeded"),
    );
    expect(await startTask(carryOn())).toEqual({
      message: messages.tasks.dispatchTooMany,
    });
  });

  it("says it did not start when the API fails, and that it may have when no answer came", async () => {
    const logged = vi.spyOn(console, "error").mockImplementation(() => {});
    post.mockResolvedValue(refused(500, "internal_error", "internal error"));
    expect((await startTask(carryOn()))?.message).toBe(
      messages.tasks.dispatchError,
    );
    const mayHaveStarted = {
      message: messages.tasks.dispatchUnknown,
      see: "tasks",
    };
    post.mockRejectedValue(new TypeError("fetch failed"));
    expect(await startTask(carryOn())).toEqual(mayHaveStarted);
    // A proxy that gave up waiting does not know either.
    for (const status of [502, 504]) {
      post.mockResolvedValue(refused(status, "bad_gateway", ""));
      expect(await startTask(carryOn())).toEqual(mayHaveStarted);
    }
    expect(logged).toHaveBeenCalledTimes(4);
    logged.mockRestore();
  });

  it("lets a redirect through: an erased account goes to its goodbye page", async () => {
    const next =
      await vi.importActual<typeof import("next/navigation")>(
        "next/navigation",
      );
    post.mockImplementation(async () => next.redirect("/account-deleted"));
    await expect(startTask(carryOn())).rejects.toThrow("NEXT_REDIRECT");
  });
});
