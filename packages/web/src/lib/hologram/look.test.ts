import { expect, it } from "vitest";
import { docToYaml, yamlToDoc } from "@/lib/persona-draft";
import { chosenHologram, writeHologram } from "./figure";
import { chance, FACE_NUMBERS, newFace, PEOPLE, readLook } from "./look";

const doc = { identity: { name: "Astrid", role: "Sailing teacher" } };

it("comes back from the record exactly as it was picked", () => {
  for (const look of PEOPLE) {
    const stored = writeHologram(doc, { figure: "human", look });
    const read = chosenHologram(yamlToDoc(docToYaml(stored)));
    expect(read).toEqual({ figure: "human", look });
  }
});

it("makes faces the server accepts, and never the same twice", () => {
  for (let i = 0; i < 200; i++) {
    const face = newFace();
    expect(face).toHaveLength(FACE_NUMBERS);
    expect(face.every((v) => Math.abs(v) <= 3)).toBe(true);
  }
  expect(newFace()).not.toEqual(newFace());
  expect(newFace(chance(7))).toEqual(PEOPLE[0].face);
});

it("does not draw a look it cannot trust", () => {
  const good = PEOPLE[0];
  expect(readLook({ ...good, hair: "a famous actor" })).toBeNull();
  expect(readLook({ ...good, top: undefined })).toBeNull();
  expect(readLook({ ...good, face: good.face.slice(1) })).toBeNull();
  expect(readLook({ ...good, face: good.face.map(String) })).toBeNull();
  const wild = readLook({ ...good, face: Array(32).fill(99), shoulders: 9 });
  expect(wild?.face[0]).toBe(3);
  expect(wild?.shoulders).toBe(1.25);
});
