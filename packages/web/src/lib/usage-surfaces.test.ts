import { describe, expect, it } from "vitest";
import {
  aggregateBySurface,
  creditShare,
  type LedgerEntry,
  ledgerRow,
  monthRow,
  SURFACE_ORDER,
  surfaceKey,
  totalsOf,
} from "./usage-surfaces";

function entry(partial: Partial<LedgerEntry> & { reason: string }) {
  return ledgerRow({
    delta: -10,
    cost_cents: 1.0,
    cost_basis: "actual_openrouter",
    created_at: "2026-07-18T00:00:00Z",
    ...partial,
  });
}

describe("surfaceKey", () => {
  it("maps every real backend reason prefix to a bucket", () => {
    // Direct charge sites (grepped from the API/runtime source).
    expect(surfaceKey("chat")).toBe("chat");
    expect(surfaceKey("chat:actual_openrouter")).toBe("chat");
    expect(surfaceKey("persona_authoring")).toBe("authoring");
    expect(surfaceKey("persona_authoring_refine")).toBe("authoring");
    expect(surfaceKey("authoring:estimate_static")).toBe("authoring");
    expect(surfaceKey("image_gen:actual_openrouter")).toBe("image");
    expect(surfaceKey("image_gen_pre")).toBe("image");
    expect(surfaceKey("image_gen_trueup:actual_openrouter")).toBe("image");
    expect(surfaceKey("avatar_gen:estimate_static")).toBe("image");
    expect(surfaceKey("voice:provider_meter")).toBe("voice");
    expect(surfaceKey("voice:infra_flat")).toBe("voice");
    expect(surfaceKey("voice_stt:provider_meter")).toBe("voice");
    expect(surfaceKey("voice_tts:provider_meter")).toBe("voice");
    expect(surfaceKey("voice_transport:infra_flat")).toBe("voice");
    expect(surfaceKey("agentic_run:estimate_static")).toBe("agentic");
    expect(surfaceKey("task_leg:actual_openrouter")).toBe("task");
    expect(surfaceKey("sandbox:infra_flat")).toBe("sandbox");
    // Choosing a new persona's voice is part of making it, not talking to it.
    expect(surfaceKey("voice_pick:estimate_static")).toBe("authoring");
    expect(surfaceKey("episodic_consolidation:estimate_static")).toBe(
      "background",
    );
    expect(surfaceKey("initiative_scan:estimate_static")).toBe("background");
    // An event suggestion is the scan's event analogue (R9-317 item 5).
    expect(surfaceKey("initiative_event_candidate:actual_openrouter")).toBe(
      "background",
    );
    expect(surfaceKey("embeddings:actual_openrouter")).toBe("background");
    expect(surfaceKey("connectors_mcp:infra_flat")).toBe("background");
  });

  it("puts exactly the server's background sources under background (R9-094)", () => {
    // LEDGER_GROUPS in services/background_limit.py: the row must equal the
    // `background_used` the server sums.
    const background = [
      "episodic_consolidation",
      "initiative_deferred_flush",
      "initiative_event_candidate",
      "initiative_scan",
      "synthesis",
      "task_leg_background",
      "title_refresh",
    ];
    const askedFor = {
      agentic_run: "agentic",
      avatar_gen: "image",
      avatar_gen_pre: "image",
      avatar_gen_refund: "image",
      avatar_gen_trueup: "image",
      chat_turn: "chat",
      chat_turn_delegated: "chat",
      file_extract: "files",
      file_extract_sandbox: "files",
      image_chat: "image",
      image_chat_pre: "image",
      image_chat_refund: "image",
      image_chat_trueup: "image",
      image_gen: "image",
      image_gen_pre: "image",
      image_gen_refund: "image",
      image_gen_trueup: "image",
      persona_authoring: "authoring",
      persona_authoring_refine: "authoring",
      persona_capability_recommend: "authoring",
      persona_tool_recommend: "authoring",
      sandbox: "sandbox",
      sms_segments: "messages",
      task_leg: "task",
      voice: "voice",
      voice_pick: "authoring",
    };
    for (const source of background) {
      expect(surfaceKey(source), source).toBe("background");
      expect(surfaceKey(`${source}:estimate_static:shortfall`)).toBe(
        "background",
      );
    }
    for (const [source, surface] of Object.entries(askedFor)) {
      expect(surfaceKey(source), source).toBe(surface);
    }
  });

  it("files an image a persona made in chat under image spend, not chat (R9-308)", () => {
    // The chat generate_image charge: the hold, the true-up, and the refund rows.
    expect(surfaceKey("image_chat_pre")).toBe("image");
    expect(surfaceKey("image_chat:estimate_static")).toBe("image");
    expect(surfaceKey("image_chat:actual_openrouter")).toBe("image");
    expect(surfaceKey("image_chat_trueup:estimate_static")).toBe("image");
    expect(surfaceKey("image_chat_refund:provider_failure")).toBe("image");
    // The turn that made the image stays chat spend.
    expect(surfaceKey("chat_turn:actual_openrouter")).toBe("chat");
  });

  it("nets a chat image's hold and true-up into one image figure", () => {
    const groups = aggregateBySurface([
      entry({ reason: "chat_turn:actual_openrouter", delta: -1 }),
      entry({
        reason: "image_chat_pre",
        delta: -9,
        cost_cents: null,
        cost_basis: null,
      }),
      entry({
        reason: "image_chat_trueup:estimate_static",
        delta: 4,
        cost_cents: 4.2,
        cost_basis: "estimate_static",
      }),
    ]);
    const image = groups.find((g) => g.key === "image");
    const chat = groups.find((g) => g.key === "chat");
    expect(image?.creditsCharged).toBe(5);
    expect(image?.count).toBe(2);
    expect(chat?.creditsCharged).toBe(1);
  });

  it("falls back to 'other' for unknown reasons", () => {
    expect(surfaceKey("something_new:basis")).toBe("other");
    expect(surfaceKey("")).toBe("other");
  });
});

describe("aggregateBySurface", () => {
  it("groups multiple surfaces, ordered, only non-empty ones", () => {
    const groups = aggregateBySurface([
      entry({ reason: "chat:actual_openrouter", delta: -5, cost_cents: 0.5 }),
      entry({ reason: "chat:actual_openrouter", delta: -7, cost_cents: 0.7 }),
      entry({
        reason: "image_gen:actual_openrouter",
        delta: -40,
        cost_cents: 4,
      }),
      entry({ reason: "sandbox:infra_flat", delta: -2, cost_cents: 0 }),
      entry({
        reason: "initiative_scan:estimate_static",
        delta: -1,
        cost_cents: 0.1,
      }),
    ]);

    expect(groups.map((g) => g.key)).toEqual([
      "chat",
      "image",
      "background",
      "sandbox",
    ]);
    const chat = groups.find((g) => g.key === "chat");
    expect(chat?.count).toBe(2);
    expect(chat?.creditsCharged).toBe(12); // 5 + 7
    expect(chat?.costCents).toBeCloseTo(1.2);
    expect(chat?.basis).toBe("actual_openrouter");
  });

  it("nets refunds against charges (positive delta reduces spend)", () => {
    const groups = aggregateBySurface([
      entry({ reason: "image_gen:actual_openrouter", delta: -40 }),
      entry({ reason: "image_gen_refund:backend_failure", delta: 40 }),
    ]);
    expect(groups[0]?.key).toBe("image");
    expect(groups[0]?.creditsCharged).toBe(0);
  });

  it("marks mixed provenance and skips null bases / unpriced cost", () => {
    const groups = aggregateBySurface([
      entry({ reason: "voice:provider_meter", cost_basis: "provider_meter" }),
      entry({ reason: "voice:infra_flat", cost_basis: "infra_flat" }),
      entry({ reason: "chat", cost_basis: null, cost_cents: null }),
    ]);
    const voice = groups.find((g) => g.key === "voice");
    expect(voice?.basis).toBe("mixed");
    const chat = groups.find((g) => g.key === "chat");
    expect(chat?.basis).toBeNull();
    expect(chat?.hasCost).toBe(false);
  });

  it("adds up a month's totals, counting the charges behind each one", () => {
    const groups = aggregateBySurface([
      monthRow({
        source: "task_leg_background",
        credits: 40,
        events: 12,
        cost_cents: 30,
        cost_basis: "actual_openrouter",
      }),
      monthRow({ source: "synthesis", credits: 3, events: 2 }),
      monthRow({ source: "task_leg", credits: 5, events: 1 }),
    ]);
    expect(groups.map((g) => g.key)).toEqual(["task", "background"]);
    expect(groups[1]).toEqual({
      key: "background",
      count: 14,
      creditsCharged: 43,
      costCents: 30,
      hasCost: true,
      basis: "actual_openrouter",
    });
  });

  it("returns [] for an empty ledger (community edition)", () => {
    expect(aggregateBySurface([])).toEqual([]);
  });
});

describe("totalsOf + creditShare", () => {
  it("sums groups and computes a share that guards a zero total", () => {
    const groups = aggregateBySurface([
      entry({ reason: "chat", delta: -30, cost_cents: 3 }),
      entry({ reason: "image_gen", delta: -70, cost_cents: 7 }),
    ]);
    const total = totalsOf(groups);
    expect(total.creditsCharged).toBe(100);
    expect(total.costCents).toBeCloseTo(10);
    expect(total.count).toBe(2);

    const image = groups.find((g) => g.key === "image");
    expect(image && creditShare(image, total)).toBeCloseTo(0.7);

    const zero = totalsOf([]);
    expect(
      creditShare(
        {
          key: "chat",
          count: 0,
          creditsCharged: 0,
          costCents: 0,
          hasCost: false,
          basis: null,
        },
        zero,
      ),
    ).toBe(0);
  });
});

describe("SURFACE_ORDER", () => {
  it("covers every SurfaceKey exactly once", () => {
    expect(new Set(SURFACE_ORDER).size).toBe(SURFACE_ORDER.length);
    expect(SURFACE_ORDER).toHaveLength(11);
  });
});
