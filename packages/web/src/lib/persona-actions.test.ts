/**
 * R9-359: the persona page's save sends the `updated_at` it loaded as
 * `expected_updated_at`. A 409 `persona_changed_elsewhere` is rebased onto the
 * stored version when the two changes do not touch the same thing, and saved
 * once more with the fresh stamp; otherwise it is a conflict the editor shows,
 * never a silent overwrite. Any other 409 is a plain error.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";

const PATCH = vi.fn();
const GET = vi.fn();

vi.mock("@/lib/api/server", () => ({
  serverApi: async () => ({ PATCH, GET }),
}));
vi.mock("next/navigation", () => ({ redirect: vi.fn() }));

import { savePersonaInline } from "./persona-actions";
import { yamlToDoc } from "./persona-draft";

const LOADED = {
  yaml: "identity:\n  name: Astrid\n",
  updatedAt: "2026-12-12T21:00:05.123456Z",
};
const EDITED = "identity:\n  name: Astrid Renamed\n";

function ok(yaml: string, updatedAt: string) {
  return {
    data: { yaml, updated_at: updatedAt },
    error: undefined,
    response: new Response(null, { status: 200 }),
  };
}

function conflict() {
  return {
    data: undefined,
    error: {
      error: "persona_changed_elsewhere",
      detail: "this persona changed somewhere else after it was loaded",
    },
    response: new Response(null, { status: 409 }),
  };
}

describe("savePersonaInline (R9-359)", () => {
  beforeEach(() => {
    PATCH.mockReset();
    GET.mockReset();
  });

  it("sends the loaded stamp, exactly as it was given, and returns the saved one", async () => {
    PATCH.mockResolvedValueOnce(ok(EDITED, "2026-12-12T21:00:09.000001Z"));

    const result = await savePersonaInline("persona_1", EDITED, null, LOADED);

    expect(PATCH).toHaveBeenCalledTimes(1);
    expect(PATCH.mock.calls[0][1].body).toEqual({
      yaml: EDITED,
      expected_updated_at: "2026-12-12T21:00:05.123456Z",
    });
    expect(result).toEqual({
      saved: { yaml: EDITED, updatedAt: "2026-12-12T21:00:09.000001Z" },
      sent: EDITED,
    });
  });

  it("sends no stamp when it has none (the save behaves as before)", async () => {
    PATCH.mockResolvedValueOnce(ok(EDITED, "2026-12-12T21:00:09Z"));

    await savePersonaInline("persona_1", EDITED, null, null);

    expect(PATCH.mock.calls[0][1].body).toEqual({ yaml: EDITED });
  });

  it("rebases a grant made elsewhere under a name edited here, and saves once more", async () => {
    const granted = `${LOADED.yaml}tools:\n  - datetime\n`;
    PATCH.mockResolvedValueOnce(conflict()).mockImplementationOnce(
      async (_path: string, init: { body: { yaml: string } }) =>
        ok(init.body.yaml, "2026-12-12T21:00:09Z"),
    );
    GET.mockResolvedValueOnce(ok(granted, "2026-12-12T21:00:07.5Z"));

    const result = await savePersonaInline("persona_1", EDITED, null, LOADED);

    expect(PATCH).toHaveBeenCalledTimes(2);
    const retry = PATCH.mock.calls[1][1].body;
    expect(retry.expected_updated_at).toBe("2026-12-12T21:00:07.5Z");
    expect(yamlToDoc(retry.yaml)).toEqual({
      identity: { name: "Astrid Renamed" },
      tools: ["datetime"],
    });
    // What the save actually sent comes back, so the editor can tell values
    // taken from elsewhere from the server's own rewrite.
    expect(result).toEqual({
      saved: { yaml: retry.yaml, updatedAt: "2026-12-12T21:00:09Z" },
      sent: retry.yaml,
    });
  });

  it("retries with the fresh stamp when only something besides the YAML changed", async () => {
    PATCH.mockResolvedValueOnce(conflict()).mockResolvedValueOnce(
      ok(EDITED, "2026-12-12T21:00:09Z"),
    );
    GET.mockResolvedValueOnce(ok(LOADED.yaml, "2026-12-12T21:00:07.5Z"));

    const result = await savePersonaInline("persona_1", EDITED, null, LOADED);

    expect(PATCH).toHaveBeenCalledTimes(2);
    expect(PATCH.mock.calls[1][1].body.expected_updated_at).toBe(
      "2026-12-12T21:00:07.5Z",
    );
    expect(result).toEqual({
      saved: { yaml: EDITED, updatedAt: "2026-12-12T21:00:09Z" },
      sent: EDITED,
    });
  });

  it("reports a conflict, and saves nothing, when the same field changed on both sides", async () => {
    PATCH.mockResolvedValueOnce(conflict());
    GET.mockResolvedValueOnce(
      ok("identity:\n  name: Astrid Elsewhere\n", "2026-12-12T21:00:07Z"),
    );

    const result = await savePersonaInline("persona_1", EDITED, null, LOADED);

    expect(PATCH).toHaveBeenCalledTimes(1);
    expect(result).toEqual({
      error: "this persona changed somewhere else after it was loaded",
      conflict: true,
    });
  });

  it("reports a race, not a conflict, when the retry is refused too, and does not loop", async () => {
    PATCH.mockResolvedValue(conflict());
    GET.mockResolvedValue(ok(LOADED.yaml, "2026-12-12T21:00:07Z"));

    const result = await savePersonaInline("persona_1", EDITED, null, LOADED);

    expect(PATCH).toHaveBeenCalledTimes(2);
    expect(GET).toHaveBeenCalledTimes(1);
    expect(result).toEqual({
      error: "this persona changed somewhere else after it was loaded",
      raced: true,
    });
  });

  it("a failed read of the stored version is a race the editor retries, never a conflict", async () => {
    PATCH.mockResolvedValueOnce(conflict());
    GET.mockResolvedValueOnce({
      data: undefined,
      error: { error: "unavailable", detail: "try again" },
      response: new Response(null, { status: 503 }),
    });

    const result = await savePersonaInline("persona_1", EDITED, null, LOADED);

    expect(PATCH).toHaveBeenCalledTimes(1);
    expect(result).toEqual({
      error: "this persona changed somewhere else after it was loaded",
      raced: true,
    });
  });

  it("a stored version that does not parse is a race the editor retries, never a conflict", async () => {
    PATCH.mockResolvedValueOnce(conflict());
    GET.mockResolvedValueOnce(
      ok("identity: [unclosed\n", "2026-12-12T21:00:07Z"),
    );

    const result = await savePersonaInline("persona_1", EDITED, null, LOADED);

    expect(PATCH).toHaveBeenCalledTimes(1);
    expect(result).toEqual({
      error: "this persona changed somewhere else after it was loaded",
      raced: true,
    });
  });

  it("does not take a validation 422 that only mentions the stamp's name for an old API", async () => {
    PATCH.mockResolvedValueOnce({
      data: undefined,
      error: {
        error: "validation_error",
        detail: [
          {
            type: "value_error",
            loc: ["body", "yaml"],
            msg: "bad yaml",
            input: "identity:\n  name: expected_updated_at\n",
          },
        ],
      },
      response: new Response(null, { status: 422 }),
    });

    const result = await savePersonaInline("persona_1", EDITED, null, LOADED);

    expect(PATCH).toHaveBeenCalledTimes(1);
    expect(result).toEqual({ error: "bad yaml" });
  });

  it("treats only persona_changed_elsewhere as this conflict, not every 409", async () => {
    PATCH.mockResolvedValueOnce({
      data: undefined,
      error: {
        error: "turn_already_active",
        detail: "a turn is already running",
      },
      response: new Response(null, { status: 409 }),
    });

    const result = await savePersonaInline("persona_1", EDITED, null, LOADED);

    expect(result).toEqual({ error: "a turn is already running" });
    expect(PATCH).toHaveBeenCalledTimes(1);
    expect(GET).not.toHaveBeenCalled();
  });

  it("keeps other errors as they were", async () => {
    PATCH.mockResolvedValueOnce({
      data: undefined,
      error: { error: "validation_error", detail: [{ msg: "bad field" }] },
      response: new Response(null, { status: 422 }),
    });

    const result = await savePersonaInline("persona_1", EDITED, null, LOADED);

    expect(result).toEqual({ error: "bad field" });
    expect(GET).not.toHaveBeenCalled();
  });

  it("sends the avatar only when given, and leaves it out otherwise", async () => {
    PATCH.mockResolvedValue(ok(EDITED, "2026-12-12T21:00:09Z"));

    await savePersonaInline("persona_1", EDITED, "workspace/new.png", null);
    await savePersonaInline("persona_1", EDITED, null, null);

    expect(PATCH.mock.calls[0][1].body.avatar_url).toBe("workspace/new.png");
    expect("avatar_url" in PATCH.mock.calls[1][1].body).toBe(false);
  });

  it("an API from before the version check: saves once more without the stamp and says so", async () => {
    PATCH.mockResolvedValueOnce({
      data: undefined,
      error: {
        error: "validation_error",
        detail: [
          {
            type: "extra_forbidden",
            loc: ["body", "expected_updated_at"],
            msg: "Extra inputs are not permitted",
          },
        ],
      },
      response: new Response(null, { status: 422 }),
    });
    PATCH.mockResolvedValueOnce(ok(EDITED, "2026-12-12T21:00:09Z"));

    const result = await savePersonaInline("persona_1", EDITED, null, LOADED);

    expect(PATCH).toHaveBeenCalledTimes(2);
    expect(PATCH.mock.calls[1][1].body).toEqual({ yaml: EDITED });
    expect(result).toEqual({
      saved: { yaml: EDITED, updatedAt: "2026-12-12T21:00:09Z" },
      sent: EDITED,
      unversioned: true,
    });
  });
});
