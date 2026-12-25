/**
 * All-surface usage grouping (Spec M3, R9-094).
 *
 * Two reads feed it. `GET /v1/me/usage/month` returns one {@link MonthSpend} per
 * source for the whole month; `GET /v1/me/usage/ledger` returns one
 * {@link LedgerEntry} per charge, newest first, whose `reason` is
 * `"<surface>[:<basis>]"`. Both become {@link UsageRow}s, and this module folds
 * those into the ordered per-surface breakdown the settings page renders.
 *
 * `background` holds exactly the sources the server counts as background work
 * (`LEDGER_GROUPS` in `services/background_limit.py`), so the row and the server's
 * `background_used` are the same amount. Everything else is work somebody asked
 * for, and a source nobody taught this file ends in `other`.
 *
 * Pure + framework-free so it is unit-testable without a render.
 */
import type { components } from "@/lib/api/schema";

export type LedgerEntry = components["schemas"]["LedgerEntry"];
export type MonthSpend = components["schemas"]["MonthSpend"];

/** One amount to fold: a single charge, or a source's total for the month. */
export interface UsageRow {
  /** The ledger reason, with or without its price basis. */
  readonly reason: string;
  /** Credits spent; a refund is negative. */
  readonly credits: number;
  /** How many charges the row stands for. */
  readonly events: number;
  readonly costCents: number | null;
  readonly basis: string | null;
}

/** A charge is a negative `delta`, so spending is its opposite. */
export function ledgerRow(entry: LedgerEntry): UsageRow {
  return {
    reason: entry.reason,
    credits: -entry.delta,
    events: 1,
    costCents: entry.cost_cents ?? null,
    basis: entry.cost_basis ?? null,
  };
}

export function monthRow(spend: MonthSpend): UsageRow {
  return {
    reason: spend.source,
    credits: spend.credits,
    events: spend.events,
    costCents: spend.cost_cents ?? null,
    basis: spend.cost_basis ?? null,
  };
}

export type SurfaceKey =
  | "chat"
  | "authoring"
  | "image"
  | "voice"
  | "agentic"
  | "task"
  | "files"
  | "messages"
  | "background"
  | "sandbox"
  | "other";

/** Fixed display order — the order surfaces appear in the breakdown. */
export const SURFACE_ORDER: readonly SurfaceKey[] = [
  "chat",
  "authoring",
  "image",
  "voice",
  "agentic",
  "task",
  "files",
  "messages",
  "background",
  "sandbox",
  "other",
] as const;

/**
 * Map a ledger `reason` to its user-facing surface bucket.
 *
 * Matches on the surface segment (the part before the first `:` — the basis is
 * stripped). Order is significant: a step that ran by itself
 * (`task_leg_background`) is checked before the steps somebody asked for, and
 * choosing a voice for a new persona (`voice_pick`) before talking to it.
 */
export function surfaceKey(reason: string): SurfaceKey {
  const head = reason.split(":", 1)[0] ?? "";
  if (head === "task_leg_background") return "background";
  if (head.startsWith("chat")) return "chat";
  // Making a persona: writing it, and choosing its tools, abilities and voice.
  if (
    head.includes("authoring") ||
    head.startsWith("persona_") ||
    head === "voice_pick"
  ) {
    return "authoring";
  }
  if (head.startsWith("agentic")) return "agentic";
  if (head.startsWith("task")) return "task";
  if (head.startsWith("sandbox")) return "sandbox";
  if (head.startsWith("image") || head.startsWith("avatar")) return "image";
  if (head.startsWith("voice")) return "voice";
  if (head.startsWith("file_extract")) return "files";
  if (head.startsWith("sms")) return "messages";
  if (
    head.startsWith("episodic") ||
    head.startsWith("initiative") ||
    head === "synthesis" ||
    head === "title_refresh" ||
    head.startsWith("embeddings") ||
    head.startsWith("connectors") ||
    head.startsWith("background")
  ) {
    return "background";
  }
  return "other";
}

export interface SurfaceGroup {
  readonly key: SurfaceKey;
  /** Number of charges folded into this surface. */
  readonly count: number;
  /**
   * Net credits spent, summed across the surface's rows; a refund takes its
   * amount off again.
   */
  readonly creditsCharged: number;
  /** Summed provider cost in cents across rows that carried one. */
  readonly costCents: number;
  /** True if ANY row carried a cost (distinguishes a real `0` from unpriced). */
  readonly hasCost: boolean;
  /**
   * The provenance basis: the single basis when every row agrees,
   * `"mixed"` when they differ, or `null` when every row is legacy (no basis).
   */
  readonly basis: string | null;
}

export interface LedgerTotals {
  readonly creditsCharged: number;
  readonly costCents: number;
  readonly hasCost: boolean;
  readonly count: number;
}

interface Acc {
  count: number;
  credits: number;
  cost: number;
  hasCost: boolean;
  bases: Set<string>;
}

/**
 * Fold rows into ordered per-surface groups. Only surfaces that actually have
 * charges appear, returned in {@link SURFACE_ORDER}.
 */
export function aggregateBySurface(rows: readonly UsageRow[]): SurfaceGroup[] {
  const acc = new Map<SurfaceKey, Acc>();
  for (const row of rows) {
    const key = surfaceKey(row.reason);
    const g: Acc = acc.get(key) ?? {
      count: 0,
      credits: 0,
      cost: 0,
      hasCost: false,
      bases: new Set<string>(),
    };
    g.count += row.events;
    g.credits += row.credits;
    if (row.costCents != null) {
      g.cost += row.costCents;
      g.hasCost = true;
    }
    if (row.basis) {
      g.bases.add(row.basis);
    }
    acc.set(key, g);
  }

  const groups: SurfaceGroup[] = [];
  for (const key of SURFACE_ORDER) {
    const g = acc.get(key);
    if (!g) {
      continue;
    }
    const basis =
      g.bases.size === 0
        ? null
        : g.bases.size === 1
          ? [...g.bases][0]
          : "mixed";
    groups.push({
      key,
      count: g.count,
      creditsCharged: g.credits,
      costCents: g.cost,
      hasCost: g.hasCost,
      basis: basis ?? null,
    });
  }
  return groups;
}

/** Sum a set of surface groups into one row of totals. */
export function totalsOf(groups: readonly SurfaceGroup[]): LedgerTotals {
  return groups.reduce<LedgerTotals>(
    (t, g) => ({
      creditsCharged: t.creditsCharged + g.creditsCharged,
      costCents: t.costCents + g.costCents,
      hasCost: t.hasCost || g.hasCost,
      count: t.count + g.count,
    }),
    { creditsCharged: 0, costCents: 0, hasCost: false, count: 0 },
  );
}

/**
 * The relative share (0–1) of a surface's credits against the total — the width
 * driver for the breakdown's proportional spend bar. Guards a zero total.
 */
export function creditShare(group: SurfaceGroup, total: LedgerTotals): number {
  if (total.creditsCharged <= 0) {
    return 0;
  }
  return Math.max(0, group.creditsCharged) / total.creditsCharged;
}
