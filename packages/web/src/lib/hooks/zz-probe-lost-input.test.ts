import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useChat } from "./use-chat";

vi.mock("@clerk/nextjs", () => ({
  useAuth: () => ({ getToken: () => Promise.resolve("jwt") }),
}));

const PRIOR = [
  { id: "u0", role: "user", content: "earlier", events: null },
  {
    id: "a0",
    role: "assistant",
    content: "earlier reply",
    events: [
      { kind: "text", delta: "earlier reply" },
      { kind: "turn_outcome", code: "turn_unsaved" },
    ],
  },
];

describe("probe: POST never reached the turn (e.g. gateway error without CORS)", () => {
  const original = globalThis.fetch;
  afterEach(() => {
    globalThis.fetch = original;
  });
  it("keeps the user's unsent message on screen", async () => {
    globalThis.fetch = vi.fn(
      async (url: string | URL | Request, init?: RequestInit) => {
        const u = url.toString();
        if (u.endsWith("/active-turn"))
          return new Response("{}", { status: 404 });
        if (init?.method === "POST" && u.endsWith("/messages"))
          throw new TypeError("Failed to fetch");
        return new Response(
          JSON.stringify({
            id: "c",
            persona_id: "p",
            title: "t",
            messages: PRIOR,
            created_at: "2026-01-01T00:00:00Z",
            updated_at: "2026-01-01T00:00:00Z",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      },
    ) as unknown as typeof fetch;
    const { result } = renderHook(() =>
      useChat(
        "c",
        [
          { id: "u0", role: "user", content: "earlier" },
          { id: "a0", role: "assistant", content: "earlier reply" },
        ],
        "p",
      ),
    );
    await act(async () => {
      await result.current.send("my long carefully typed question");
    });
    await new Promise((r) => setTimeout(r, 50));
    console.log(
      "PROBE2",
      result.current.turnError?.code,
      JSON.stringify(
        result.current.messages.map((m) => [
          m.id.slice(0, 8),
          m.role,
          m.content,
        ]),
      ),
      "error=",
      result.current.error,
    );
    expect(
      result.current.messages.some(
        (m) => m.content === "my long carefully typed question",
      ),
    ).toBe(true);
  });
});
