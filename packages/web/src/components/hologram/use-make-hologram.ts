"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useApi } from "@/lib/api/use-api";
import { type Hologram, readHologram } from "@/lib/hologram/figure";

const POLL_MS = 3000;
/** A design takes from half a minute to a few minutes. */
const POLL_LIMIT = 120;

export type MakeProblem = "off" | "limit" | "failed" | "slow";

const REFUSALS: Partial<Record<number, MakeProblem>> = {
  429: "limit",
  503: "off",
};

/**
 * Spec HG0: has a hologram made from the persona's identity. The server writes it
 * into the persona, so it also arrives when this page is closed; `onMade` gets it
 * when the page is still here.
 */
export function useMakeHologram({
  personaId,
  pending,
  onMade,
}: {
  personaId: string;
  /** The server is already making one (a new persona). */
  pending: boolean;
  onMade: (hologram: Hologram) => void;
}) {
  const api = useApi();
  const [making, setMaking] = useState(pending);
  const [problem, setProblem] = useState<MakeProblem | null>(null);
  const onMadeRef = useRef(onMade);
  onMadeRef.current = onMade;
  const apiRef = useRef(api);
  apiRef.current = api;

  useEffect(() => {
    if (!making) return;
    let timer: ReturnType<typeof setTimeout>;
    let cancelled = false;
    let polls = 0;
    const end = (why: MakeProblem | null) => {
      setProblem(why);
      setMaking(false);
    };
    const poll = async () => {
      polls += 1;
      const { data } = await apiRef.current
        .GET("/v1/personas/{persona_id}", {
          params: { path: { persona_id: personaId } },
        })
        .catch(() => ({ data: undefined }));
      if (cancelled) return;
      if (data?.hologram_status === "failed") return end("failed");
      if (data && data.hologram_status !== "pending") {
        const hologram = readHologram(data.hologram);
        if (hologram) onMadeRef.current(hologram);
        return end(hologram ? null : "failed");
      }
      if (polls >= POLL_LIMIT) return end("slow");
      timer = setTimeout(() => void poll(), POLL_MS);
    };
    timer = setTimeout(() => void poll(), POLL_MS);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [making, personaId]);

  const make = useCallback(async () => {
    setProblem(null);
    try {
      const { response } = await apiRef.current.POST(
        "/v1/personas/{persona_id}/hologram",
        { params: { path: { persona_id: personaId } } },
      );
      if (response.ok) setMaking(true);
      else setProblem(REFUSALS[response.status] ?? "failed");
    } catch {
      setProblem("failed");
    }
  }, [personaId]);

  return { making, problem, make };
}
