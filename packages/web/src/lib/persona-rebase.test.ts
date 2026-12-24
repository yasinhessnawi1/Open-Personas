/**
 * R9-359: a save refused because the persona changed somewhere else is rebased
 * when the two changes do not touch the same thing. base is the version the
 * editor started from, mine is the editor's document now, theirs is the stored
 * document now. Each path through nested mappings is compared on its own; a
 * list (such as tools) and a scalar are one value each.
 */
import { describe, expect, it } from "vitest";
import { followSaved, rebasePersona } from "./persona-rebase";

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
    expect(result.taken).toEqual([["tools"]]);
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
    expect(result.taken).toEqual([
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

/**
 * What a save stored is applied to the screen in two steps. First what the save
 * actually sent against the screen it was built from: the differences are values
 * from elsewhere, and a clash with an edit made since is a real conflict. Then
 * the server's own rewrite (what was sent against what was stored): on a clash
 * the screen wins, because the server applies its guards again on the next save.
 */
describe("followSaved", () => {
  const doc = (tools: string[]) => ({ identity: { name: "Astrid" }, tools });

  it("lets the screen win over the server putting back a default tool", () => {
    const result = followSaved({
      sentScreen: doc(["calc"]),
      sent: doc(["calc"]),
      stored: doc(["calc", "file_read"]),
      screen: doc(["calc", "web_search"]),
    });

    expect(result.conflicts).toEqual([]);
    expect(result.merged.tools).toEqual(["calc", "web_search"]);
    expect(result.taken).toEqual([]);
  });

  it("takes the server's rewrite where the screen did not change", () => {
    const screen = { ...doc(["calc"]), identity: { name: "Astrid Again" } };
    const result = followSaved({
      sentScreen: doc(["calc"]),
      sent: doc(["calc"]),
      stored: doc(["calc", "file_read"]),
      screen,
    });

    expect(result.conflicts).toEqual([]);
    expect(result.merged).toEqual({
      identity: { name: "Astrid Again" },
      tools: ["calc", "file_read"],
    });
    expect(result.taken).toEqual([["tools"]]);
  });

  it("calls a value from elsewhere that clashes with an edit made since a real conflict", () => {
    const result = followSaved({
      sentScreen: doc([]),
      sent: doc(["web_search"]),
      stored: doc(["web_search"]),
      screen: doc(["datetime"]),
    });

    expect(result.conflicts).toEqual([["tools"]]);
  });

  it("takes values from elsewhere and the server's rewrite together", () => {
    const result = followSaved({
      sentScreen: { identity: { name: "Astrid Renamed" }, tools: [] },
      sent: { identity: { name: "Astrid Renamed" }, tools: ["web_search"] },
      stored: {
        identity: { name: "Astrid Renamed" },
        tools: ["web_search", "file_read"],
      },
      screen: { identity: { name: "Astrid Renamed" }, tools: [] },
    });

    expect(result.conflicts).toEqual([]);
    expect(result.merged.tools).toEqual(["web_search", "file_read"]);
  });
});

describe("a hologram (HG0)", () => {
  const withHologram = (hologram: unknown) => ({
    ...BASE,
    identity: { ...BASE.identity, hologram },
  });
  const made = { figure: "made", design: { name: "an owl", parts: [1, 2, 3] } };

  it("is never mixed from two: the one chosen here wins whole", () => {
    const { merged, conflicts } = rebasePersona(
      withHologram({ figure: "star" }),
      withHologram({ figure: "oak" }),
      withHologram(made),
    );
    expect(merged.identity).toMatchObject({ hologram: { figure: "oak" } });
    expect((merged.identity as { hologram: object }).hologram).toEqual({
      figure: "oak",
    });
    expect(conflicts).toEqual([]);
  });

  it("is taken whole when it was not changed here", () => {
    const star = withHologram({ figure: "star" });
    expect(rebasePersona(star, star, withHologram(made)).merged).toEqual(
      withHologram(made),
    );
  });
});
