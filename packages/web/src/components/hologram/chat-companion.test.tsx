import { act, fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import { ChatCompanion, companionState } from "./chat-companion";
import { ChatCompanionPanel } from "./chat-companion-panel";

let getLevel: () => number = () => 0;
let felt: unknown;
vi.mock("./persona-hologram", () => ({
  PersonaHologram: (props: {
    label: string;
    state: string;
    getLevel: () => number;
    felt: unknown;
  }) => {
    getLevel = props.getLevel;
    felt = props.felt;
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

it("listens, thinks until the first words, then speaks", () => {
  expect(companionState(false, 120)).toBe("listening");
  expect(companionState(true, 0)).toBe("thinking");
  expect(companionState(true, 5)).toBe("speaking");
});

it("moves its mouth while words arrive and closes it when they stop", () => {
  const { rerender } = render(<ChatCompanion {...props} />);
  expect(getLevel()).toBe(0);
  rerender(<ChatCompanion {...props} reply="Good morning" />);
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

it("feels what the reply says, once for each feeling", () => {
  const { rerender } = render(<ChatCompanion {...props} />);
  rerender(<ChatCompanion {...props} reply="Well done 👏" />);
  expect(felt).toEqual({ feeling: "pride" });
  const first = felt;
  rerender(<ChatCompanion {...props} reply="Well done 👏 and" />);
  expect(felt).toBe(first);
  rerender(
    <ChatCompanion
      {...props}
      reply="Well done 👏 and wow 😲"
      streaming={false}
    />,
  );
  expect(felt).toEqual({ feeling: "surprise" });
  rerender(<ChatCompanion {...props} reply="" />);
  rerender(<ChatCompanion {...props} reply="Again 😲" />);
  expect(felt).toEqual({ feeling: "surprise" });
});

it("does not feel an old reply again when the chat is opened", () => {
  const { rerender } = render(
    <ChatCompanion {...props} streaming={false} reply="So sad 😢" />,
  );
  expect(felt).toBeNull();
  rerender(<ChatCompanion {...props} reply="" />);
  expect(felt).toBeNull();
  rerender(<ChatCompanion {...props} reply="Better 😊" />);
  expect(felt).toEqual({ feeling: "joy" });
});

it("goes on feeling a reply that grows after the page came back to it", () => {
  const { rerender } = render(<ChatCompanion {...props} reply="So sad 😢" />);
  expect(felt).toBeNull();
  rerender(<ChatCompanion {...props} reply="So sad 😢 but look 😲" />);
  expect(felt).toEqual({ feeling: "surprise" });
});

it("feels a short reply that arrives together with its end", () => {
  const { rerender } = render(<ChatCompanion {...props} />);
  rerender(<ChatCompanion {...props} streaming={false} reply="Yes 😊" />);
  expect(felt).toEqual({ feeling: "joy" });
});
