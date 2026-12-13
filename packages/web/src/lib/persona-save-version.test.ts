/**
 * R9-359: the persona page's saves carry the stamp of the version they edit.
 * The first save sends the stamp the page loaded; each later one sends the
 * stamp the previous save returned, and the editor gets the YAML it stored.
 */
import { describe, expect, it, vi } from "vitest";
import type { InlineSaveResult, SaveBase } from "./persona-save-version";
import { versionedSaver } from "./persona-save-version";

const LOADED: SaveBase = { yaml: "a", updatedAt: "2026-12-12T21:00:05.123456" };

type Save = (
  yaml: string,
  avatar: string | null,
  base: SaveBase | null,
) => Promise<InlineSaveResult>;

describe("versionedSaver", () => {
  it("sends the loaded stamp first and the saved stamp after, and hands back what was stored", async () => {
    const save = vi.fn<Save>(async (yaml) => ({
      saved: { yaml: `${yaml}+stored`, updatedAt: `stamp-${yaml}` },
      sent: `${yaml}+sent`,
    }));
    const onSave = versionedSaver(save, LOADED);

    await expect(onSave("b", null)).resolves.toEqual({
      stored: "b+stored",
      sent: "b+sent",
    });
    await onSave("c", null);

    expect(save.mock.calls[0][2]).toEqual(LOADED);
    expect(save.mock.calls[1][2]).toEqual({
      yaml: "b+stored",
      updatedAt: "stamp-b",
    });
  });

  it("passes a conflict through and keeps the stamp it had", async () => {
    const save = vi
      .fn<Save>()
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

  it("passes a race through and keeps the stamp it had", async () => {
    const save = vi
      .fn<Save>()
      .mockResolvedValueOnce({ error: "changed", raced: true })
      .mockResolvedValueOnce({
        saved: { yaml: "c", updatedAt: "s" },
        sent: "c",
      });
    const onSave = versionedSaver(save, LOADED);

    await expect(onSave("b", null)).resolves.toEqual({
      error: "changed",
      raced: true,
    });
    await onSave("c", null);

    expect(save.mock.calls[1][2]).toEqual(LOADED);
  });

  it("keeps the stamp after a save that threw", async () => {
    const save = vi
      .fn<Save>()
      .mockRejectedValueOnce(new Error("network"))
      .mockResolvedValueOnce({
        saved: { yaml: "c", updatedAt: "s" },
        sent: "c",
      });
    const onSave = versionedSaver(save, LOADED);

    await expect(onSave("b", null)).rejects.toThrow("network");
    await expect(onSave("c", null)).resolves.toEqual({
      stored: "c",
      sent: "c",
    });
    expect(save.mock.calls[1][2]).toEqual(LOADED);
  });

  it("stops sending the stamp once the API took a save only without it", async () => {
    const save = vi
      .fn<Save>()
      .mockResolvedValueOnce({
        saved: { yaml: "b", updatedAt: "s1" },
        sent: "b",
        unversioned: true,
      })
      .mockResolvedValueOnce({
        saved: { yaml: "c", updatedAt: "s2" },
        sent: "c",
      });
    const onSave = versionedSaver(save, LOADED);

    await onSave("b", null);
    await onSave("c", null);

    expect(save.mock.calls[0][2]).toEqual(LOADED);
    expect(save.mock.calls[1][2]).toBeNull();
  });

  it("passes the avatar through", async () => {
    const save = vi.fn<Save>(async (yaml) => ({
      saved: { yaml, updatedAt: "s" },
      sent: yaml,
    }));
    const onSave = versionedSaver(save, LOADED);

    await onSave("b", "workspace/new.png");
    await onSave("c");

    expect(save.mock.calls[0][1]).toBe("workspace/new.png");
    expect(save.mock.calls[1][1]).toBeNull();
  });
});
