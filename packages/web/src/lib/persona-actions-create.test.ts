/**
 * R9-430: when a persona was not created, the person reads why. Never a code such as
 * "save_failed" or a technical phrase such as "rate limit exceeded".
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";

const POST = vi.fn();
vi.mock("@/lib/api/server", () => ({
  serverApi: async () => ({ POST, PATCH: vi.fn() }),
}));
vi.mock("next-intl/server", async () => {
  const { createTranslator } =
    await vi.importActual<typeof import("next-intl")>("next-intl");
  return {
    getTranslations: async (namespace: "author") =>
      createTranslator({ locale: "en", messages, namespace }),
  };
});

import { createPersona } from "./persona-actions";

const copy = messages.author;
const refused = (status: number, error?: string, detail?: unknown) => ({
  error: { error, detail },
  response: new Response(null, { status }),
});

describe("createPersona (R9-430)", () => {
  beforeEach(() => {
    POST.mockReset();
    vi.spyOn(console, "error").mockImplementation(() => {});
  });

  it.each([
    [
      "too many requests",
      refused(429, "rate_limit_exceeded", "rate limit exceeded"),
      copy.createTooMany,
    ],
    [
      "a server error",
      refused(500, "internal_error", "an internal error occurred"),
      copy.createFailed,
    ],
    ["an answer with no reason", refused(400), copy.createFailed],
  ])("has its own words for %s", async (_, answer, message) => {
    POST.mockResolvedValue(answer);
    expect(await createPersona("identity: {}")).toEqual({ message });
  });

  it("gives the API's sentence and the way to billing without credits", async () => {
    POST.mockResolvedValue(refused(402, "credits_exhausted", "No credits."));
    expect(await createPersona("identity: {}")).toEqual({
      message: "No credits.",
      see: "billing",
    });
  });

  it("names the fields that the API found wrong", async () => {
    POST.mockResolvedValue(
      refused(422, "validation_error", [
        { loc: ["identity", "name"], msg: "Field required", type: "missing" },
        { loc: ["constraints", 0], msg: "too long", type: "value_error" },
      ]),
    );
    expect((await createPersona("identity: {}"))?.message).toBe(
      "Fix these fields before creating: identity.name, constraints.0",
    );
  });

  it("says that the persona may be there when no answer came", async () => {
    const mayBeThere = { message: copy.createUnknown, see: "personas" };
    POST.mockRejectedValueOnce(new TypeError("fetch failed"));
    expect(await createPersona("identity: {}")).toEqual(mayBeThere);
    POST.mockResolvedValueOnce(refused(504));
    expect(await createPersona("identity: {}")).toEqual(mayBeThere);
  });

  it("goes on to the page of the persona it created", async () => {
    POST.mockResolvedValue({
      data: { id: "p9" },
      response: new Response(null, { status: 201 }),
    });
    await expect(createPersona("identity: {}")).rejects.toMatchObject({
      digest: expect.stringContaining(";/personas/p9;"),
    });
  });
});
