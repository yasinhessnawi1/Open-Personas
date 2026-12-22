/**
 * The product is called "Open Personas", plural. This pins the name in every message
 * catalogue, the web app manifest and the names written straight into a component. A
 * singular "Open Persona" (not followed by an "s") fails here.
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
    // A home screen label: longer than 12 characters is cut, back to the singular.
    expect(manifest().short_name).toBe("Personas");
  });

  it("no component writes Open Persona without the s", () => {
    const src = join(messagesDir, "..", "..");
    const components = readdirSync(src, {
      recursive: true,
      encoding: "utf8",
    }).filter((f) => f.endsWith(".tsx"));
    const text = (f: string) => readFileSync(join(src, f), "utf8");
    expect(components.some((f) => text(f).includes("Open Personas"))).toBe(
      true,
    );
    expect(components.filter((f) => SINGULAR.test(text(f)))).toEqual([]);
  });
});
