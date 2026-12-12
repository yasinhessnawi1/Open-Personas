/**
 * R9-359: the persona page's save sends the `updated_at` it loaded as
 * `expected_updated_at`, and a 409 is a conflict the editor shows, never a
 * silent overwrite. A 409 caused only by a write that left the YAML as the
 * editor loaded it (its own consent toggle, a new avatar) is retried once with
 * the fresh stamp: the editor's document is then a plain edit of what is stored.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";

const PATCH = vi.fn();
const GET = vi.fn();

vi.mock("@/lib/api/server", () => ({
  serverApi: async () => ({ PATCH, GET }),
}));
vi.mock("next/navigation", () => ({ redirect: vi.fn() }));

import { savePersonaInline } from "./persona-actions";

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
      avatar_url: null,
      expected_updated_at: "2026-12-12T21:00:05.123456Z",
    });
    expect(result).toEqual({
      saved: { yaml: EDITED, updatedAt: "2026-12-12T21:00:09.000001Z" },
    });
  });

  it("sends no stamp when it has none (the save behaves as before)", async () => {
    PATCH.mockResolvedValueOnce(ok(EDITED, "2026-12-12T21:00:09Z"));

    await savePersonaInline("persona_1", EDITED, null, null);

    expect(PATCH.mock.calls[0][1].body).toEqual({
      yaml: EDITED,
      avatar_url: null,
    });
  });

  it("reports a conflict when the persona's YAML changed elsewhere", async () => {
    PATCH.mockResolvedValueOnce(conflict());
    GET.mockResolvedValueOnce(
      ok(`${LOADED.yaml}tools:\n  - datetime\n`, "2026-12-12T21:00:07Z"),
    );

    const result = await savePersonaInline("persona_1", EDITED, null, LOADED);

    expect(PATCH).toHaveBeenCalledTimes(1);
    expect(result).toEqual({
      error: "this persona changed somewhere else after it was loaded",
      conflict: true,
    });
  });

  it("retries once with the fresh stamp when only something besides the YAML changed", async () => {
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
    });
  });

  it("reports a conflict when the retry is refused too", async () => {
    PATCH.mockResolvedValueOnce(conflict()).mockResolvedValueOnce(conflict());
    GET.mockResolvedValueOnce(ok(LOADED.yaml, "2026-12-12T21:00:07Z"));

    const result = await savePersonaInline("persona_1", EDITED, null, LOADED);

    expect(PATCH).toHaveBeenCalledTimes(2);
    expect(result).toMatchObject({ conflict: true });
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
});
