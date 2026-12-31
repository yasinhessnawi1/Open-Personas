import { act, fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import { ChatCompanion } from "./chat-companion";
import { ChatCompanionPanel } from "./chat-companion-panel";

let getLevel: () => number = () => 0;
let felt: unknown;
let body: unknown;
vi.mock("./persona-hologram", () => ({
  PersonaHologram: (props: {
    label: string;
    state: string;
    getLevel: () => number;
    felt: unknown;
    body: unknown;
  }) => {
    getLevel = props.getLevel;
    felt = props.felt;
    body = props.body;
    return <p>{`${props.label} ${props.state}`}</p>;
  },
}));

const props = {
  personaId: "p1",
  hologram: { figure: "oak" as const },
  label: "Old Oak",
  streaming: true,
  reply: "",
};

beforeEach(() => {
  vi.useFakeTimers();
  localStorage.clear();
});
afterEach(() => vi.useRealTimers());

const wait = (ms: number) => act(() => void vi.advanceTimersByTime(ms));

it("listens, thinks until the first words, then says them", () => {
  const { rerender } = render(<ChatCompanion {...props} streaming={false} />);
  expect(screen.getByText("Old Oak listening")).toBeInTheDocument();
  expect(body).toBe("chat");
  rerender(<ChatCompanion {...props} />);
  expect(screen.getByText("Old Oak thinking")).toBeInTheDocument();
  rerender(<ChatCompanion {...props} reply="Good morning to you" />);
  expect(screen.getByText("Old Oak speaking")).toBeInTheDocument();
});

it("goes on talking when the whole reply came at once, and then is quiet", () => {
  const { rerender } = render(<ChatCompanion {...props} />);
  const reply = "Good morning to you, and what a morning it is today.";
  rerender(<ChatCompanion {...props} reply={reply} streaming={false} />);
  wait(1500);
  expect(screen.getByText("Old Oak speaking")).toBeInTheDocument();
  expect(getLevel()).toBeGreaterThan(0);
  wait(4000);
  expect(screen.getByText("Old Oak listening")).toBeInTheDocument();
  expect(getLevel()).toBe(0);
  expect(vi.getTimerCount()).toBe(0);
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

it("feels what the reply says, each time as something new", () => {
  const { rerender } = render(<ChatCompanion {...props} />);
  rerender(<ChatCompanion {...props} reply="Wow 😲" streaming={false} />);
  wait(3000);
  const first = felt;
  expect(first).toEqual({ feeling: "surprise" });
  rerender(<ChatCompanion {...props} reply="" />);
  rerender(<ChatCompanion {...props} reply="Wow 😲" streaming={false} />);
  wait(3000);
  expect(felt).toEqual({ feeling: "surprise" });
  expect(felt).not.toBe(first);
});

it("still shows the last feeling when it has said the last word", () => {
  const { rerender } = render(<ChatCompanion {...props} />);
  const reply = "Oh no. 😟 But wow. 😲";
  rerender(<ChatCompanion {...props} reply={reply} streaming={false} />);
  wait(1000);
  expect(felt).toEqual({ feeling: "worry" });
  wait(5000);
  expect(felt).toEqual({ feeling: "surprise" });
  expect(vi.getTimerCount()).toBe(0);
});
