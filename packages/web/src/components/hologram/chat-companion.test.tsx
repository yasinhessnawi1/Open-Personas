import { act, fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import { ChatCompanion, companionState } from "./chat-companion";
import { ChatCompanionPanel } from "./chat-companion-panel";

let getLevel: () => number = () => 0;
vi.mock("./persona-hologram", () => ({
  PersonaHologram: (props: {
    label: string;
    state: string;
    getLevel: () => number;
  }) => {
    getLevel = props.getLevel;
    return <p>{`${props.label} ${props.state}`}</p>;
  },
}));

const props = {
  personaId: "p1",
  hologram: { figure: "oak" as const },
  label: "Old Oak",
  streaming: true,
  replyLength: 0,
};

beforeEach(() => {
  vi.useFakeTimers();
  localStorage.clear();
});
afterEach(() => vi.useRealTimers());

it("listens, thinks until the first words, then speaks", () => {
  expect(companionState(false, 120)).toBe("listening");
  expect(companionState(true, 0)).toBe("thinking");
  expect(companionState(true, 5)).toBe("speaking");
});

it("moves its mouth while words arrive and closes it when they stop", () => {
  const { rerender } = render(<ChatCompanion {...props} />);
  expect(getLevel()).toBe(0);
  rerender(<ChatCompanion {...props} replyLength={12} />);
  expect(getLevel()).toBeGreaterThan(0.2);
  act(() => void vi.advanceTimersByTime(1000));
  expect(getLevel()).toBe(0);
});

it("remembers that it was hidden", () => {
  const panel = (
    <NextIntlClientProvider locale="en" messages={messages}>
      <ChatCompanionPanel {...props} />
    </NextIntlClientProvider>
  );
  const first = render(panel);
  fireEvent.click(screen.getByRole("button", { name: "Hide hologram" }));
  expect(screen.queryByText(/Old Oak/)).toBeNull();
  first.unmount();
  render(panel);
  expect(screen.queryByText(/Old Oak/)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Show hologram" }));
  expect(screen.getByText(/Old Oak/)).toBeInTheDocument();
});
