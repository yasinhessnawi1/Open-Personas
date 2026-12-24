import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { docToYaml, yamlToDoc } from "@/lib/persona-draft";
import {
  chosenHologram,
  HOLOGRAM_FIGURES,
  hologramFor,
  writeHologram,
} from "./figure";
import { readPerson } from "./person";

const doc = (identity: Record<string, unknown>) => ({
  identity: { name: "Astrid", role: "Sailing teacher", ...identity },
});

describe("the figure a persona gets", () => {
  it("is the one its record names", () => {
    for (const figure of HOLOGRAM_FIGURES) {
      expect(hologramFor(doc({ hologram: { figure } }))).toEqual({ figure });
    }
  });

  it("is neutral when the record does not say, whatever the name is", () => {
    for (const name of ["Astrid", "Robot 9", "Old Oak"]) {
      expect(hologramFor(doc({ name }))).toEqual({ figure: "star" });
    }
  });

  it("never shows a woman for a person whose record does not say so", () => {
    const human = (presents: string) =>
      hologramFor(doc({ presentation: { form: "human", presents } })).figure;
    expect(human("feminine")).toBe("person");
    expect(human("masculine")).toBe("star");
    expect(human("unspecified")).toBe("star");
  });

  it("ignores a figure the library does not have", () => {
    const unknown = doc({ hologram: { figure: "dragon" } });
    expect(chosenHologram(unknown)).toBeNull();
    expect(hologramFor(unknown)).toEqual({ figure: "star" });
  });

  it("is written and cleared without touching the rest of the record", () => {
    const start = doc({ voice: { voice_id: "v1" } });
    const oak = yamlToDoc(docToYaml(writeHologram(start, { figure: "oak" })));
    expect(oak).toEqual(
      doc({ voice: { voice_id: "v1" }, hologram: { figure: "oak" } }),
    );
    expect(writeHologram(oak, null)).toEqual(start);
  });
});

describe("person.bin", () => {
  const file = readFileSync("public/holograms/person.bin");
  const { parts, bytes } = readPerson(
    file.buffer.slice(file.byteOffset, file.byteOffset + file.length),
  );

  it("has a face that can speak, blink and smile", () => {
    const skin = parts.find((part) => part.name === "skin");
    const shapes = skin?.morphs.map((morph) => morph.name) ?? [];
    for (const shape of [
      "viseme_aa",
      "viseme_O",
      "jawOpen",
      "eyeBlinkLeft",
      "mouthSmileLeft",
      "browInnerUp",
    ]) {
      expect(shapes).toContain(shape);
    }
  });

  it("points only at vertices it has", () => {
    for (const part of parts) {
      const vertices = bytes(part.position).byteLength / 6;
      expect(bytes(part.normal).byteLength).toBe(vertices * 3);
      expect(Math.max(...new Uint16Array(bytes(part.index)))).toBeLessThan(
        vertices,
      );
      for (const morph of part.morphs) {
        expect(bytes(morph.delta).byteLength).toBe(vertices * 3);
      }
    }
  });
});
