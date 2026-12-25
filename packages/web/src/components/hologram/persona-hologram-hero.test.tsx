import { fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import { PersonaHologramHero } from "./persona-hologram-hero";

vi.mock("./use-make-hologram", () => ({
  useMakeHologram: () => ({ making: false, problem: "failed", make: vi.fn() }),
}));
vi.mock("./persona-hologram", () => ({ PersonaHologram: () => null }));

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
