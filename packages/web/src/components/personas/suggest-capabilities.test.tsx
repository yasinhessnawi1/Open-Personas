/**
 * Spec 30 T11 — recommendation → persona-doc mutation mapping.
 *
 * A skill pick lands in the skills list; an MCP pick becomes an `mcp:<name>`
 * tools entry; anything else is a plain tool. All idempotent.
 */

import { fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import {
  applyRecommendation,
  recommendationApplied,
  SuggestCapabilities,
  type ToolRecommendation,
} from "./suggest-capabilities";

vi.mock("@/auth", () => ({
  useAuth: () => ({ getToken: () => Promise.resolve("test-token") }),
}));

const rec = (tool_name: string, provider: string): ToolRecommendation => ({
  tool_name,
  provider,
  rationale: "because",
  confidence: 0.9,
});

const empty = { tools: [] as string[], skills: [] as string[] };

describe("applyRecommendation", () => {
  it("adds a builtin tool to tools", () => {
    expect(applyRecommendation(rec("web_search", "builtin"), empty)).toEqual({
      tools: ["web_search"],
      skills: [],
    });
  });

  it("adds a skill to skills", () => {
    expect(applyRecommendation(rec("web_research", "skill"), empty)).toEqual({
      tools: [],
      skills: ["web_research"],
    });
  });

  it("adds an MCP server as an mcp:<name> tools entry", () => {
    expect(applyRecommendation(rec("weather", "mcp:optional"), empty)).toEqual({
      tools: ["mcp:weather"],
      skills: [],
    });
  });

  it("does not double-prefix an already mcp:-prefixed name", () => {
    expect(
      applyRecommendation(rec("mcp:time", "mcp:builtin"), empty).tools,
    ).toEqual(["mcp:time"]);
  });

  it("is idempotent (returns the same object reference when already present)", () => {
    const current = { tools: ["web_search"], skills: [] };
    expect(applyRecommendation(rec("web_search", "builtin"), current)).toBe(
      current,
    );
  });
});

describe("recommendationApplied", () => {
  it("is true when the capability is already selected", () => {
    expect(
      recommendationApplied(rec("mcp:weather", "mcp:optional"), {
        tools: ["mcp:weather"],
        skills: [],
      }),
    ).toBe(true);
  });

  it("is false when not yet selected", () => {
    expect(recommendationApplied(rec("calculator", "builtin"), empty)).toBe(
      false,
    );
  });
});

describe("SuggestCapabilities when the API refuses (R9-430)", () => {
  afterEach(() => vi.unstubAllGlobals());

  async function askedAndAnswered(status: number, body: object) {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json(body, { status })),
    );
    render(
      <NextIntlClientProvider locale="en" messages={messages}>
        <SuggestCapabilities
          description="a storyteller"
          onApply={vi.fn()}
          isApplied={() => false}
        />
      </NextIntlClientProvider>,
    );
    fireEvent.click(
      screen.getByRole("button", { name: messages.author.suggestCapabilities }),
    );
    return screen.findByRole("alert");
  }

  it("says when the credits have run out, with the way to billing", async () => {
    const said = await askedAndAnswered(402, {
      error: "credits_exhausted",
      detail: "You're out of credits.",
    });
    expect(said).toHaveTextContent("You're out of credits.");
    expect(screen.getByRole("link", { name: /open billing/i })).toHaveAttribute(
      "href",
      "/settings/billing",
    );
  });

  it("keeps its own words for a failure", async () => {
    const said = await askedAndAnswered(503, {
      error: "model_unavailable",
      detail: "model backend is not configured",
    });
    expect(said).toHaveTextContent(messages.author.suggestError);
    expect(screen.queryByRole("link")).toBeNull();
  });
});
