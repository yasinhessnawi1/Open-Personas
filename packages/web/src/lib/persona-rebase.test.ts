/**
 * R9-359: a save refused because the persona changed somewhere else is rebased
 * when the two changes do not touch the same thing. base is the version the
 * editor started from, mine is the editor's document now, theirs is the stored
 * document now. Each path through nested mappings is compared on its own; a
 * list (such as tools) and a scalar are one value each.
 */
import { describe, expect, it } from "vitest";
import { applyTheirs, rebasePersona } from "./persona-rebase";

const BASE = {
  schema_version: "1.0",
  identity: {
    name: "Astrid",
    role: "assistant",
    description: "A helper.",
    voice: "cartesia:c-loaded",
  },
  tools: ["web_search", "calculator"],
};

function clone<T>(value: T): T {
  return structuredClone(value);
}

describe("rebasePersona", () => {
  it("merges a grant made elsewhere with a name edited here, keeping both", () => {
    const mine = clone(BASE);
    mine.identity.name = "Astrid Renamed";
    const theirs = clone(BASE);
    theirs.tools = ["web_search", "calculator", "datetime"];

    const result = rebasePersona(BASE, mine, theirs);

    expect(result.conflicts).toEqual([]);
    expect(result.merged.identity).toMatchObject({ name: "Astrid Renamed" });
    expect(result.merged.tools).toEqual([
      "web_search",
      "calculator",
      "datetime",
    ]);
    expect(result.taken).toEqual([
      {
        path: ["tools"],
        value: ["web_search", "calculator", "datetime"],
        was: ["web_search", "calculator"],
      },
    ]);
  });

  it("merges a voice set elsewhere with a description edited here", () => {
    const mine = clone(BASE);
    mine.identity.description = "A careful helper.";
    const theirs = {
      ...clone(BASE),
      identity: {
        ...clone(BASE.identity),
        voice: "cartesia:c-new",
        voice_by_provider: { cartesia: "c-new" },
      },
    };

    const result = rebasePersona(BASE, mine, theirs);

    expect(result.conflicts).toEqual([]);
    expect(result.merged.identity).toEqual({
      name: "Astrid",
      role: "assistant",
      description: "A careful helper.",
      voice: "cartesia:c-new",
      voice_by_provider: { cartesia: "c-new" },
    });
    expect(result.taken.map((t) => t.path)).toEqual([
      ["identity", "voice"],
      ["identity", "voice_by_provider"],
    ]);
  });

  it("calls a tool removed here and a tool granted elsewhere a real conflict", () => {
    const mine = clone(BASE);
    mine.tools = ["web_search"];
    const theirs = clone(BASE);
    theirs.tools = ["web_search", "calculator", "datetime"];

    const result = rebasePersona(BASE, mine, theirs);

    expect(result.conflicts).toEqual([["tools"]]);
  });

  it("finds no conflict when both sides made the same change", () => {
    const mine = clone(BASE);
    mine.tools = ["web_search", "calculator", "datetime"];
    mine.identity.name = "Astrid Renamed";
    const theirs = clone(BASE);
    theirs.tools = ["web_search", "calculator", "datetime"];

    const result = rebasePersona(BASE, mine, theirs);

    expect(result.conflicts).toEqual([]);
    expect(result.merged.tools).toEqual([
      "web_search",
      "calculator",
      "datetime",
    ]);
    expect(result.merged.identity).toMatchObject({ name: "Astrid Renamed" });
    expect(result.taken).toEqual([]);
  });

  it("calls the same field changed two different ways a real conflict", () => {
    const mine = clone(BASE);
    mine.identity.voice = "cartesia:c-mine";
    const theirs = clone(BASE);
    theirs.identity.voice = "cartesia:c-theirs";

    expect(rebasePersona(BASE, mine, theirs).conflicts).toEqual([
      ["identity", "voice"],
    ]);
  });

  it("drops a key removed on one side and untouched on the other", () => {
    const mine = clone(BASE) as Record<string, unknown>;
    mine.identity = { ...BASE.identity, name: "Astrid Renamed" };
    const theirs = clone(BASE) as Record<string, unknown>;
    delete theirs.schema_version;

    const result = rebasePersona(BASE, mine, theirs);

    expect(result.conflicts).toEqual([]);
    expect("schema_version" in result.merged).toBe(false);
  });
});

describe("applyTheirs", () => {
  it("puts the values taken from elsewhere on screen and leaves the rest", () => {
    const now = clone(BASE);
    now.identity.name = "Astrid Typing";

    const next = applyTheirs(now, [
      {
        path: ["tools"],
        value: ["web_search", "calculator", "datetime"],
        was: ["web_search", "calculator"],
      },
    ]);

    expect(next.tools).toEqual(["web_search", "calculator", "datetime"]);
    expect(next.identity).toMatchObject({ name: "Astrid Typing" });
    expect(now.tools).toEqual(["web_search", "calculator"]); // not mutated
  });

  it("does not touch a field the user changed since the save", () => {
    const now = clone(BASE);
    now.identity.voice = "cartesia:c-picked-just-now";

    const next = applyTheirs(now, [
      {
        path: ["identity", "voice"],
        value: "cartesia:c-new",
        was: "cartesia:c-loaded",
      },
    ]);

    expect(next.identity).toMatchObject({
      voice: "cartesia:c-picked-just-now",
    });
  });
});
