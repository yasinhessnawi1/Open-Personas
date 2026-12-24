/** Spec HG0: the hologram picker writes the record and nothing else. */
import { fireEvent, render, screen } from "@testing-library/react";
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

function picker(doc: PersonaDoc) {
  const onChange = vi.fn();
  render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <PersonaForm
        doc={doc}
        onChange={onChange}
        tools={[]}
        skills={[]}
        mcpServers={[]}
      />
    </NextIntlClientProvider>,
  );
  const select = screen.getByRole<HTMLSelectElement>("combobox", {
    name: /^Hologram/,
  });
  return { select, onChange };
}

describe("the hologram picker", () => {
  it("offers the automatic choice and every figure", () => {
    const { select } = picker({ identity: BASE });
    expect(select.value).toBe("");
    expect([...select.options].map((option) => option.text)).toEqual([
      "Automatic",
      "Person",
      "Robot",
      "Oak tree",
      "Star",
    ]);
  });

  it("writes the chosen figure", () => {
    const { select, onChange } = picker({ identity: BASE });
    fireEvent.change(select, { target: { value: "oak" } });
    expect(onChange).toHaveBeenCalledWith({
      identity: { ...BASE, hologram: { figure: "oak" } },
    });
  });

  it("shows the stored figure and clears it with Automatic", () => {
    const { select, onChange } = picker({
      identity: { ...BASE, hologram: { figure: "robot" } },
    });
    expect(select.value).toBe("robot");
    fireEvent.change(select, { target: { value: "" } });
    expect(onChange).toHaveBeenCalledWith({ identity: BASE });
  });
});
