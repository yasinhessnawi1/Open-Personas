/**
 * The companion on the real `useChat`: which feelings Retry shows. React draws
 * each step by itself here, as in a browser; inside `act()` the steps are drawn
 * together and the old reply never shows while the new one is awaited.
 */
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { useChat } from "@/lib/hooks/use-chat";
import { ChatCompanion } from "./chat-companion";

vi.mock("@clerk/nextjs", () => ({
  useAuth: () => ({ getToken: () => Promise.resolve("test-token") }),
}));
const seen: unknown[] = [];
vi.mock("./persona-hologram", () => ({
  PersonaHologram: ({ felt }: { felt: unknown }) => {
    if (felt && seen.at(-1) !== felt) seen.push(felt);
    return null;
  },
}));

const OLD = "I am sorry 😢";
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const pause = () => new Promise((done) => setTimeout(done, 20));

/** The server: it keeps `reply`, and answers Retry with `next`, or refuses. */
function serve(next: string | null) {
  let reply = OLD;
  vi.stubGlobal("fetch", async (url: string | URL | Request) => {
    await pause();
    const path = String(url instanceof Request ? url.url : url);
    if (path.endsWith("/active-turn")) {
      return json({ error: "turn_not_active" }, 404);
    }
    if (path.endsWith("/regenerate")) {
      if (next === null) return json({ error: "insufficient_credits" }, 402);
      reply = next;
      const chunk = JSON.stringify({ delta: next, is_final: false });
      const done = JSON.stringify({ tier: "mid", usage: {}, format_hints: {} });
      return new Response(
        `event: chunk\ndata: ${chunk}\n\nevent: done\ndata: ${done}\n\n`,
        { headers: { "Content-Type": "text/event-stream" } },
      );
    }
    return json({
      id: "c",
      persona_id: "p",
      title: "t",
      messages: [
        { id: "u1", role: "user", content: "hi" },
        { id: "m1", role: "assistant", content: reply },
      ],
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
    });
  });
}

let chat: ReturnType<typeof useChat>;
const steps: string[] = [];
const START = [
  { id: "u1", role: "user" as const, content: "hi" },
  { id: "m1", role: "assistant" as const, content: OLD },
];
function Chat() {
  chat = useChat("c", START, "p");
  const reply = chat.messages.at(-1)?.content ?? "";
  steps.push(`${chat.streaming} ${reply}`);
  return (
    <ChatCompanion
      personaId="p"
      hologram={{ figure: "robot" }}
      label="Ada"
      streaming={chat.streaming}
      reply={reply}
    />
  );
}

let root: Root;
beforeEach(async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", false);
  seen.length = 0;
  steps.length = 0;
  root = createRoot(document.createElement("div"));
});
afterEach(async () => {
  root.unmount();
  await pause();
  vi.unstubAllGlobals();
});

async function retry() {
  root.render(<Chat />);
  await pause();
  await pause();
  await chat.regenerate("m1");
  await pause();
  // The step that `act()` hides: waiting, with the old reply on screen.
  expect(steps).toContain(`true ${OLD}`);
}

it("feels the new answer after Retry, and not the old one", async () => {
  serve("Good news 😄");
  await retry();
  expect(seen).toEqual([{ feeling: "joy" }]);
});

it("feels nothing when Retry is refused and the old answer comes back", async () => {
  serve(null);
  await retry();
  expect(steps.at(-1)).toBe(`false ${OLD}`);
  expect(seen).toEqual([]);
});
