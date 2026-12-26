import { fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { useState } from "react";
import { expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import type { Hologram } from "@/lib/hologram/figure";
import { PEOPLE } from "@/lib/hologram/look";
import { HologramPicker } from "./hologram-picker";
import { useTriedPeople } from "./use-tried-people";

vi.mock("@/lib/hologram/still", () => ({
  hologramStill: () => new Promise(() => {}),
}));

const seen = vi.fn();
function Picker({ start }: { start: Hologram | null }) {
  const [value, setValue] = useState(start);
  return (
    <NextIntlClientProvider locale="en" messages={messages}>
      <HologramPicker
        personaId="p1"
        made={null}
        tried={useTriedPeople(value)}
        value={value}
        onChange={(next) => {
          seen(next);
          setValue(next);
        }}
      />
    </NextIntlClientProvider>
  );
}
const pressed = (name: string) =>
  screen.getByRole("button", { name }).getAttribute("aria-pressed");
const press = (name: string) =>
  fireEvent.click(screen.getByRole("button", { name }));

it("picks a person, then changes the hair, the top and the face", () => {
  render(<Picker start={{ figure: "star" }} />);
  expect(screen.queryByText("Hair")).toBeNull();
  press("Person 2");
  expect(seen).toHaveBeenLastCalledWith({ figure: "human", look: PEOPLE[1] });
  expect([pressed("Person 2"), pressed("Person 1"), pressed("Star")]).toEqual([
    "true",
    "false",
    "false",
  ]);

  press("Bun");
  press("Hoodie");
  expect(seen).toHaveBeenLastCalledWith({
    figure: "human",
    look: { ...PEOPLE[1], hair: "bun", top: "hoodie" },
  });
  // It is nobody from the list any more, and it has a place of its own.
  expect([pressed("Person 2"), pressed("Your person 1")]).toEqual([
    "false",
    "true",
  ]);

  press("New face");
  const { look } = seen.mock.lastCall?.[0] ?? {};
  expect(look.face).not.toEqual(PEOPLE[1].face);
  expect([look.hair, look.top]).toEqual(["bun", "hoodie"]);
});

it("keeps a person made here while others are tried", () => {
  render(<Picker start={{ figure: "human", look: PEOPLE[0] }} />);
  const first = screen.getByRole("button", { name: "Person 1" });
  press("New face");
  const mine = seen.mock.lastCall?.[0];
  press("Robot");
  expect(pressed("Robot")).toBe("true");
  // The same buttons, so the keyboard keeps its place.
  expect(screen.getByRole("button", { name: "Person 1" })).toBe(first);
  // Another person with other hair is one more, not the first one's end.
  press("Person 2");
  press("Bun");
  expect(pressed("Your person 2")).toBe("true");
  press("Your person 1");
  expect(seen).toHaveBeenLastCalledWith(mine);
});

it("never drops the face the persona came with", () => {
  const mine = { ...PEOPLE[0], face: PEOPLE[0].face.map((v) => -v) };
  render(<Picker start={{ figure: "human", look: mine }} />);
  for (let i = 0; i < 9; i++) press("New face");
  expect(screen.getAllByRole("button", { name: /^Your person/ })).toHaveLength(
    6,
  );
  press("Your person 1");
  expect(seen).toHaveBeenLastCalledWith({ figure: "human", look: mine });
});

it("offers the first person only to a persona that has her", () => {
  const { unmount } = render(<Picker start={{ figure: "oak" }} />);
  expect(screen.queryByRole("button", { name: "Person" })).toBeNull();
  unmount();
  render(<Picker start={{ figure: "person" }} />);
  expect(pressed("Person")).toBe("true");
  press("Oak tree");
  expect(pressed("Person")).toBe("false");
});
