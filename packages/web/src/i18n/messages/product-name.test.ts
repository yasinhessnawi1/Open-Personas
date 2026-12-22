/**
 * The product is called "Open Personas", plural. This pins the name in the two places a
 * person reads it first: every message catalogue and the web app manifest. A singular
 * "Open Persona" (not followed by an "s") fails here.
 */

import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import manifest from "@/app/manifest";

const SINGULAR = /open persona(?!s)/i;
const messagesDir = __dirname;
const catalogues = readdirSync(messagesDir).filter((f) => f.endsWith(".json"));

describe("product name", () => {
  it("finds at least one message catalogue", () => {
    expect(catalogues.length).toBeGreaterThan(0);
  });

  it.each(catalogues)("%s never says Open Persona without the s", (file) => {
    const text = readFileSync(join(messagesDir, file), "utf8");
    expect(text).not.toMatch(SINGULAR);
    expect(text).toContain("Open Personas");
  });

  it("the manifest never says Open Persona without the s", () => {
    const text = JSON.stringify(manifest());
    expect(text).not.toMatch(SINGULAR);
    expect(manifest().name).toBe("Open Personas");
    expect(manifest().short_name).toBe("Open Personas");
  });
});
