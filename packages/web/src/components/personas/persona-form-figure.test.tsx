/** Spec HG0: the hologram picker writes the record and nothing else. */
import { fireEvent, render, screen, within } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import type { PersonaDoc } from "@/lib/persona-draft";
import { PersonaForm } from "./persona-form";

vi.mock("@clerk/nextjs", () => ({
  useAuth: () => ({ getToken: async () => null }),
}));
vi.mock("@/lib/voice/voices", () => ({
  fetchVoices: async () => ({ provider: null, voices: [] }),
}));
vi.mock("@/lib/specialities/specialities", () => ({
  fetchSpecialities: async () => [],
  recordSpecialityConsent: async () => ({}),
}));

const BASE = { name: "Old Oak", role: "Storyteller", background: "b" };

function picker(doc: PersonaDoc, personaId?: string) {
  const onChange = vi.fn();
  render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <PersonaForm
        doc={doc}
        onChange={onChange}
        tools={[]}
        skills={[]}
        mcpServers={[]}
        personaId={personaId}
      />
    </NextIntlClientProvider>,
  );
  return onChange;
}
const tile = (name: string) => screen.getByRole("button", { name });

describe("the hologram picker", () => {
  it("offers the automatic choice and every figure", () => {
    picker({ identity: BASE });
    const group = screen.getByRole("group", { name: "Choose a hologram" });
    const names = within(group)
      .getAllByRole("button")
      .map((button) => button.textContent);
    expect(names).toEqual([
      "Automatic",
      ...[1, 2, 3, 4, 5, 6].map((number) => `Person ${number}`),
      "Robot",
      "Oak tree",
      "Star",
    ]);
    expect(tile("Automatic")).toHaveAttribute("aria-pressed", "true");
  });

  it("writes the chosen figure", () => {
    const onChange = picker({ identity: BASE });
    fireEvent.click(tile("Oak tree"));
    expect(onChange).toHaveBeenCalledWith({
      identity: { ...BASE, hologram: { figure: "oak" } },
    });
  });

  it("shows the stored figure and clears it with Automatic", () => {
    const onChange = picker({
      identity: { ...BASE, hologram: { figure: "robot" } },
    });
    expect(tile("Robot")).toHaveAttribute("aria-pressed", "true");
    expect(tile("Automatic")).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(tile("Automatic"));
    expect(onChange).toHaveBeenCalledWith({ identity: BASE });
  });

  it("is left to the page of a saved persona", () => {
    picker({ identity: BASE }, "p1");
    expect(screen.queryByRole("group", { name: "Choose a hologram" })).toBe(
      null,
    );
  });
});
