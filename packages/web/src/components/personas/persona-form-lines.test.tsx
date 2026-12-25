/** R9-433: a line of the persona form can be removed without a mouse too. */
import { render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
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

it("gives every remove button a target big enough to tap", () => {
  render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <PersonaForm
        doc={{
          identity: { name: "Old Oak", constraints: ["Never shouts."] },
          self_facts: [{ fact: "Is 400 years old.", confidence: 1 }],
          worldview: [{ claim: "Storms pass." }],
        }}
        onChange={vi.fn()}
        tools={[]}
        skills={[]}
        mcpServers={[]}
        openAll
      />
    </NextIntlClientProvider>,
  );
  const buttons = screen.getAllByRole("button", { name: /^remove$/i });
  expect(buttons).toHaveLength(3);
  for (const button of buttons) {
    expect(button).toHaveClass("pointer-coarse:size-11");
  }
});
