import { readFileSync } from "node:fs";
import { expect, it } from "vitest";
import { FEELING_OF_EMOJI, feelingsIn as find } from "./feeling-emoji";
import { FEELINGS } from "./human/feelings";

const feelingsIn = (text: string) => find(text).map(({ feeling }) => feeling);

it("knows every feeling mark the server turns into an emoji, and no other", () => {
  const source = readFileSync(
    "../runtime/src/persona_runtime/emotional/vocabulary.py",
    "utf8",
  );
  const table = source.match(/^_FEELING_TAGS[^{]*\{([\s\S]*?)^\}/m)?.[1] ?? "";
  const emoji = Array.from(
    table.matchAll(/^\s+"\w+": "(.+)",$/gm),
    ([, found]) => found,
  );
  expect(emoji.length).toBeGreaterThan(20);
  expect(Object.keys(FEELING_OF_EMOJI).sort()).toEqual(emoji.sort());
});

it("can show every feeling", () => {
  expect(new Set(Object.values(FEELING_OF_EMOJI))).toEqual(new Set(FEELINGS));
});

it("reads the feelings of a text in order", () => {
  expect(feelingsIn("Oh no 😟, but you did it 👏☺️")).toEqual([
    "worry",
    "pride",
    "warmth",
  ]);
});

it("stays calm for anything it does not know", () => {
  expect(feelingsIn("")).toEqual([]);
  expect(feelingsIn("Just words, {{#happy}} and 🦊 or 😡.")).toEqual([]);
});

it("reads an emoji that lost its variation selector", () => {
  expect(feelingsIn("Dear you \u263A")).toEqual(["warmth"]);
  expect(feelingsIn("Dear you \u263A\uFE0F")).toEqual(["warmth"]);
});

it("takes an emoji in code for an example", () => {
  expect(feelingsIn("Type `😢` or\n```\nprint('😟')\n```\nDone 👏")).toEqual([
    "pride",
  ]);
  // Its end is still to be written.
  expect(feelingsIn("Look:\n```py\nx = '😢'\n")).toEqual([]);
  expect(feelingsIn("Look: `😢")).toEqual([]);
});

it("says where a feeling stands, also behind code", () => {
  const text = "Run `ls` ☺️ then 😢";
  expect(find(text).map(({ at }) => text.slice(at, at + 1))).toEqual([
    "☺",
    "😢"[0],
  ]);
});
