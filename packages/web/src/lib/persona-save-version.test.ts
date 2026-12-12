/**
 * R9-359: the persona page's saves carry the stamp of the version they edit.
 * The first save sends the stamp the page loaded; each later one sends the
 * stamp the previous save returned. Saves run one after another, so an
 * autosave never races the page's own earlier save into a false conflict.
 */
import { describe, expect, it, vi } from "vitest";
import { yamlToDoc } from "./persona-draft";
import type { InlineSaveResult, SaveBase } from "./persona-save-version";
import { versionedSaver } from "./persona-save-version";

const LOADED: SaveBase = { yaml: "a", updatedAt: "2026-12-12T21:00:05.123456" };

describe("versionedSaver", () => {
  it("sends the loaded stamp first and the saved stamp after", async () => {
    const save = vi.fn(
      async (
        yaml: string,
        _avatar: string | null,
        _base: SaveBase | null,
      ): Promise<InlineSaveResult> => ({
        saved: { yaml, updatedAt: `stamp-${yaml}` },
      }),
    );
    const onSave = versionedSaver(save, LOADED);

    await expect(onSave("b", null)).resolves.toBeUndefined();
    await onSave("c", null);

    expect(save.mock.calls[0][2]).toEqual(LOADED);
    expect(save.mock.calls[1][2]).toEqual({ yaml: "b", updatedAt: "stamp-b" });
  });

  it("runs overlapping saves one after another", async () => {
    let release: () => void = () => {};
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    const save = vi.fn(
      async (
        yaml: string,
        _avatar: string | null,
        _base: SaveBase | null,
      ): Promise<InlineSaveResult> => {
        if (yaml === "b") await gate;
        return { saved: { yaml, updatedAt: `stamp-${yaml}` } };
      },
    );
    const onSave = versionedSaver(save, LOADED);

    const first = onSave("b", null);
    const second = onSave("c", null);
    await Promise.resolve();
    expect(save).toHaveBeenCalledTimes(1);
    release();
    await Promise.all([first, second]);

    expect(save.mock.calls[1][2]).toEqual({ yaml: "b", updatedAt: "stamp-b" });
  });

  it("passes a conflict through and keeps the stamp it had", async () => {
    const save = vi
      .fn<
        (
          y: string,
          a: string | null,
          b: SaveBase | null,
        ) => Promise<InlineSaveResult>
      >()
      .mockResolvedValueOnce({ error: "changed", conflict: true })
      .mockResolvedValueOnce({ error: "changed", conflict: true });
    const onSave = versionedSaver(save, LOADED);

    await expect(onSave("b", null)).resolves.toEqual({
      error: "changed",
      conflict: true,
    });
    await onSave("c", null);

    expect(save.mock.calls[1][2]).toEqual(LOADED);
  });

  it("keeps going after a save that threw", async () => {
    const save = vi
      .fn<
        (
          y: string,
          a: string | null,
          b: SaveBase | null,
        ) => Promise<InlineSaveResult>
      >()
      .mockRejectedValueOnce(new Error("network"))
      .mockResolvedValueOnce({ saved: { yaml: "c", updatedAt: "s" } });
    const onSave = versionedSaver(save, LOADED);

    await expect(onSave("b", null)).rejects.toThrow("network");
    await expect(onSave("c", null)).resolves.toBeUndefined();
  });

  it("hands the editor the values a rebased save took, and moves to its stamp", async () => {
    const loaded = { yaml: "name: A\ntools: []\n", updatedAt: "s1" };
    const merged = "name: B\ntools:\n  - datetime\n";
    const taken = [{ path: ["tools"], value: ["datetime"], was: [] }];
    const save = vi
      .fn<
        (
          y: string,
          a: string | null,
          b: SaveBase | null,
        ) => Promise<InlineSaveResult>
      >()
      .mockResolvedValueOnce({
        saved: { yaml: merged, updatedAt: "s2" },
        taken,
      })
      .mockResolvedValueOnce({ saved: { yaml: "c", updatedAt: "s3" } });
    const onSave = versionedSaver(save, loaded);

    const first = await onSave("name: B\ntools: []\n", null);
    expect(first).toEqual({ taken, stored: merged, lineage: 1 });
    // The editor took the values: its next document is on the new lineage.
    await onSave("name: C\ntools:\n  - datetime\n", null, 1);

    expect(save.mock.calls[1][0]).toBe("name: C\ntools:\n  - datetime\n");
    expect(save.mock.calls[1][2]).toEqual({ yaml: merged, updatedAt: "s2" });
  });

  it("rebases a save built before the editor took the values, so it keeps them", async () => {
    const loaded = { yaml: "name: A\ntools: []\n", updatedAt: "s1" };
    const merged = "name: B\ntools:\n  - datetime\n";
    const save = vi
      .fn<
        (
          y: string,
          a: string | null,
          b: SaveBase | null,
        ) => Promise<InlineSaveResult>
      >()
      .mockResolvedValueOnce({
        saved: { yaml: merged, updatedAt: "s2" },
        taken: [{ path: ["tools"], value: ["datetime"], was: [] }],
      })
      .mockImplementationOnce(async (yaml) => ({
        saved: { yaml, updatedAt: "s3" },
      }));
    const onSave = versionedSaver(save, loaded);

    const first = onSave("name: B\ntools: []\n", null);
    const second = onSave("name: C\ntools: []\n", null);
    await first;

    await expect(second).resolves.toMatchObject({
      taken: [{ path: ["tools"], value: ["datetime"] }],
      lineage: 2,
    });
    expect(yamlToDoc(save.mock.calls[1][0])).toEqual({
      name: "C",
      tools: ["datetime"],
    });
  });

  it("refuses, without sending, a queued save that changed the taken path differently", async () => {
    const loaded = { yaml: "name: A\ntools: []\n", updatedAt: "s1" };
    const save = vi
      .fn<
        (
          y: string,
          a: string | null,
          b: SaveBase | null,
        ) => Promise<InlineSaveResult>
      >()
      .mockResolvedValueOnce({
        saved: { yaml: "name: B\ntools:\n  - datetime\n", updatedAt: "s2" },
        taken: [{ path: ["tools"], value: ["datetime"], was: [] }],
      });
    const onSave = versionedSaver(save, loaded);

    void onSave("name: B\ntools: []\n", null);
    const second = onSave("name: B\ntools:\n  - web_fetch\n", null);

    await expect(second).resolves.toEqual({
      error: "persona_changed_elsewhere",
      conflict: true,
    });
    expect(save).toHaveBeenCalledTimes(1);
  });
});
