import { render, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { HologramsProvider } from "@/components/hologram/holograms-provider";
import { PEOPLE } from "@/lib/hologram/look";
import { PersonaAvatar } from "./persona-avatar";

const hologramStill = vi.fn(async (..._: unknown[]) => "blob:picture");
vi.mock("@/lib/hologram/still", () => ({
  hologramStill: (...args: unknown[]) => hologramStill(...args),
}));

it.each([
  ["lg", true],
  ["md", false],
  ["sm", false],
] as const)("the %s avatar shows half a body: %s", async (size, half) => {
  hologramStill.mockClear();
  const person = { figure: "human", look: PEOPLE[0] } as const;
  render(
    <HologramsProvider loaded={{ p1: person }}>
      <PersonaAvatar size={size} persona={{ id: "p1", name: "Astrid" }} />
    </HologramsProvider>,
  );
  await waitFor(() => expect(hologramStill).toHaveBeenCalledOnce());
  expect(hologramStill.mock.lastCall?.[0]).toEqual(person);
  expect(hologramStill.mock.lastCall?.[2]).toBe(half);
});
