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
import { docToYaml, yamlToDoc } from "./persona-draft";
import { type SaveBase, versionedSaver } from "./persona-save-version";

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
    expect(result).toEqual({
      saved: { yaml: retry.yaml, updatedAt: "2026-12-12T21:00:09Z" },
      taken: [{ path: ["tools"], value: ["datetime"] }],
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
      taken: [],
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

  it("reports a conflict when the retry is refused too, and does not loop", async () => {
    PATCH.mockResolvedValue(conflict());
    GET.mockResolvedValue(ok(LOADED.yaml, "2026-12-12T21:00:07Z"));

    const result = await savePersonaInline("persona_1", EDITED, null, LOADED);

    expect(PATCH).toHaveBeenCalledTimes(2);
    expect(GET).toHaveBeenCalledTimes(1);
    expect(result).toMatchObject({ conflict: true });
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
});

/**
 * R9-359, the save queue and the save together, against a stand-in API that keeps a
 * stamp and refuses a stale one, as the real route does. The probe: the editor has
 * tools [] and a name edit; a tool is granted elsewhere; save 1 is refused, rebased
 * and writes tools [web_search] with the name. While it is in flight the user types
 * again, and save 2 is queued with the editor's document as it was then (tools []).
 * Save 2 must still carry the grant, never write it away.
 */
describe("versionedSaver with savePersonaInline (R9-359)", () => {
  type Stored = { yaml: string; stamp: number };
  const doc = (name: string, tools: string[]) =>
    docToYaml({ identity: { name }, tools });

  function fakeApi(initial: Stored) {
    const stored = { ...initial };
    const history: Array<Record<string, unknown>> = [];
    let hold: Promise<void> | null = null;
    PATCH.mockImplementation(
      async (
        _path: string,
        init: { body: { yaml: string; expected_updated_at?: string } },
      ) => {
        const gate = hold;
        hold = null;
        if (gate) await gate;
        const { yaml, expected_updated_at } = init.body;
        if (
          expected_updated_at !== undefined &&
          expected_updated_at !== `s${stored.stamp}`
        ) {
          return conflict();
        }
        history.push(yamlToDoc(yaml));
        stored.yaml = yaml;
        stored.stamp += 1;
        return ok(yaml, `s${stored.stamp}`);
      },
    );
    GET.mockImplementation(async () => ok(stored.yaml, `s${stored.stamp}`));
    return {
      stored,
      history,
      /** The next PATCH waits for the returned release. */
      holdNext(): () => void {
        let release: () => void = () => {};
        hold = new Promise<void>((resolve) => {
          release = resolve;
        });
        return release;
      },
    };
  }

  beforeEach(() => {
    PATCH.mockReset();
    GET.mockReset();
  });

  function saver(loaded: SaveBase) {
    return versionedSaver(
      (yaml, avatar, base) =>
        savePersonaInline("persona_1", yaml, avatar, base),
      loaded,
    );
  }

  it("a save queued behind a rebased save keeps the grant the rebase took", async () => {
    const loaded = { yaml: doc("Astrid", []), updatedAt: "s0" };
    const api = fakeApi({ yaml: loaded.yaml, stamp: 0 });
    // A tool is granted in chat: the stored version moves on.
    api.stored.yaml = doc("Astrid", ["web_search"]);
    api.stored.stamp = 1;
    const onSave = saver(loaded);

    // Save 1 is refused, rebased, and its second PATCH is held in flight.
    PATCH.mockImplementationOnce(async () => conflict());
    const release = api.holdNext();
    const first = onSave(doc("Astrid Renamed", []), null);
    // The user typed again meanwhile; save 2 has the editor's tools as they were.
    const second = onSave(doc("Astrid Renamed Again", []), null);
    await vi.waitFor(() => expect(GET).toHaveBeenCalledTimes(1));
    release();
    const [one, two] = await Promise.all([first, second]);

    expect(api.history).toEqual([
      { identity: { name: "Astrid Renamed" }, tools: ["web_search"] },
      { identity: { name: "Astrid Renamed Again" }, tools: ["web_search"] },
    ]);
    expect(yamlToDoc(api.stored.yaml)).toEqual({
      identity: { name: "Astrid Renamed Again" },
      tools: ["web_search"],
    });
    expect(one).toMatchObject({ taken: [{ path: ["tools"] }] });
    expect(two).toMatchObject({ taken: [{ path: ["tools"] }] });
  });

  it("a removal the user makes after the grant is on screen is kept, not undone", async () => {
    const loaded = { yaml: doc("Astrid", []), updatedAt: "s0" };
    const api = fakeApi({ yaml: doc("Astrid", ["web_search"]), stamp: 1 });
    const onSave = saver(loaded);
    PATCH.mockImplementationOnce(async () => conflict());

    const first = await onSave(doc("Astrid Renamed", []), null);
    if (!first || !("taken" in first)) throw new Error("expected a rebase");
    // The editor showed the grant, the user removed it again: a later lineage.
    await onSave(doc("Astrid Renamed", []), null, first.lineage);

    expect(yamlToDoc(api.stored.yaml)).toEqual({
      identity: { name: "Astrid Renamed" },
      tools: [],
    });
  });

  it("a queued save that changed the same thing differently is a conflict, and nothing is sent", async () => {
    const loaded = { yaml: doc("Astrid", []), updatedAt: "s0" };
    const api = fakeApi({ yaml: doc("Astrid", ["web_search"]), stamp: 1 });
    const onSave = saver(loaded);
    PATCH.mockImplementationOnce(async () => conflict());

    const first = onSave(doc("Astrid Renamed", []), null);
    const second = onSave(doc("Astrid Renamed", ["datetime"]), null);
    await first;
    const sentBefore = PATCH.mock.calls.length;

    await expect(second).resolves.toMatchObject({ conflict: true });
    expect(PATCH.mock.calls.length).toBe(sentBefore);
    expect(yamlToDoc(api.stored.yaml).tools).toEqual(["web_search"]);
  });
});
