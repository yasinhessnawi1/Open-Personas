import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { useState } from "react";
import { expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import type { Hologram } from "@/lib/hologram/figure";
import { PersonaHologramHero } from "./persona-hologram-hero";

vi.mock("./use-make-hologram", () => ({
  useMakeHologram: () => ({ making: false, problem: "failed", make: vi.fn() }),
}));
vi.mock("@/lib/hologram/still", () => ({
  hologramStill: () => new Promise(() => {}),
}));
const drawn = vi.fn();
vi.mock("./persona-hologram", () => ({
  PersonaHologram: (props: unknown) => {
    drawn(props);
    return null;
  },
}));

it("announces a problem with making one while the dialog covers the page", () => {
  render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <PersonaHologramHero
        personaId="p1"
        name="Old Oak"
        hologram={{ figure: "oak" }}
        made={null}
        pending={false}
        saving={false}
        onChange={vi.fn()}
        onMade={vi.fn()}
      />
    </NextIntlClientProvider>,
  );
  const problem = messages.hologram.problems.failed;
  expect(screen.getByRole("status")).toHaveTextContent(problem);

  fireEvent.click(screen.getByRole("button", { name: "Change" }));

  // The page's own message is hidden from a screen reader now.
  expect(screen.queryByRole("status")).toBeNull();
  expect(screen.getByRole("alert")).toHaveTextContent(problem);
});

function Hero() {
  const [hologram, setHologram] = useState<Hologram>({ figure: "oak" });
  return (
    <NextIntlClientProvider locale="en" messages={messages}>
      <PersonaHologramHero
        personaId="p1"
        name="Old Oak"
        hologram={hologram}
        made={null}
        pending={false}
        saving={false}
        onChange={setHologram}
        onMade={vi.fn()}
      />
    </NextIntlClientProvider>
  );
}

it("still has a person made here after the dialog was closed", async () => {
  render(<Hero />);
  const press = (name: string) =>
    fireEvent.click(screen.getByRole("button", { name }));
  press("Change");
  press("Person 1");
  press("New face");
  press("Robot");
  press("Done");
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  press("Change");
  press("Your person 1");
  expect(screen.getByRole("button", { name: "Your person 1" })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
});

it("shows the persona from head to shoes", () => {
  render(<Hero />);
  expect(drawn).toHaveBeenLastCalledWith(
    expect.objectContaining({ body: "whole" }),
  );
});
