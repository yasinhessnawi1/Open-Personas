import { fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { useState } from "react";
import { expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import type { Hologram } from "@/lib/hologram/figure";
import { PEOPLE } from "@/lib/hologram/look";
import { HologramPicker } from "./hologram-picker";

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
  expect([pressed("Person 2"), pressed("Your person")]).toEqual([
    "false",
    "true",
  ]);

  press("New face");
  const { look } = seen.mock.lastCall?.[0] ?? {};
  expect(look.face).not.toEqual(PEOPLE[1].face);
  expect([look.hair, look.top]).toEqual(["bun", "hoodie"]);
});

it("offers the first person only to a persona that has her", () => {
  const { unmount } = render(<Picker start={{ figure: "oak" }} />);
  expect(screen.queryByRole("button", { name: "Person" })).toBeNull();
  unmount();
  render(<Picker start={{ figure: "person" }} />);
  expect(pressed("Person")).toBe("true");
});
