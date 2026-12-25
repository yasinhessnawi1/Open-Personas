/**
 * R9-433: a control that waits for the mouse is there without one too.
 *
 * Tailwind's hover variants sit inside `@media (hover: hover)`, which a phone never
 * matches. `opacity-0 group-hover:opacity-100` therefore hides a control there for good,
 * while a tap still presses it. `reveal-on-hover` (globals.css) is the one way to do it.
 */
import { readdirSync, readFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { describe, expect, it } from "vitest";

const SRC = resolve(__dirname, "..");
const read = (file: string) => readFileSync(join(SRC, file), "utf-8");

describe("controls that appear on hover (R9-433)", () => {
  it("are hidden, and out of reach of a tap, only where there is a mouse", () => {
    const utility = /@utility reveal-on-hover \{[\s\S]*?\n\}/.exec(
      read("app/globals.css"),
    );
    const [always, withMouse] = (utility?.[0] ?? "").split(
      "@media (hover: hover) and (pointer: fine) {",
    );
    expect(always).not.toMatch(/opacity: 0|pointer-events/);
    expect(withMouse).toMatch(/opacity: 0;\s*pointer-events: none;/);
  });

  it("all use the shared class", () => {
    const own = readdirSync(SRC, { recursive: true, encoding: "utf-8" })
      .filter((file) => file.endsWith(".tsx") && !file.includes(".test."))
      .flatMap((file) =>
        read(file)
          .split("\n")
          .filter((line) =>
            /\bopacity-0\b.*hover(\/[\w-]+)?:opacity-/.test(line),
          )
          .map((line) => `${file}: ${line.trim()}`),
      );
    expect(own).toEqual([]);
  });
});
