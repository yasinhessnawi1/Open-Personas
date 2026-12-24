"use client";

/**
 * Spec HG0: the persona's hologram next to the conversation. It thinks until the
 * first words of a reply arrive and speaks while they keep coming, so its
 * movement follows the real reply; there is no sound to follow in a text chat.
 */
import { useEffect, useRef } from "react";
import type { Hologram } from "@/lib/hologram/figure";
import type { AgentVisualState } from "@/lib/voice/voice-events";
import { PersonaHologram } from "./persona-hologram";

/** How long the mouth keeps moving after the last words arrived. */
const TRAILS_OFF_MS = 450;

export function companionState(
  streaming: boolean,
  replyLength: number,
): AgentVisualState {
  if (!streaming) return "listening";
  return replyLength > 0 ? "speaking" : "thinking";
}

export interface ChatCompanionProps {
  personaId: string;
  hologram: Hologram;
  label: string;
  streaming: boolean;
  /** How many characters of the reply have arrived. */
  replyLength: number;
  className?: string;
}

export function ChatCompanion({
  personaId,
  hologram,
  label,
  streaming,
  replyLength,
  className,
}: ChatCompanionProps) {
  const spokeAt = useRef(Number.NEGATIVE_INFINITY);
  useEffect(() => {
    if (streaming && replyLength > 0) spokeAt.current = performance.now();
  }, [streaming, replyLength]);
  return (
    <PersonaHologram
      personaId={personaId}
      hologram={hologram}
      label={label}
      state={companionState(streaming, replyLength)}
      getLevel={() => {
        const now = performance.now();
        const left = Math.max(0, 1 - (now - spokeAt.current) / TRAILS_OFF_MS);
        return left * (0.25 + 0.6 * Math.abs(Math.sin(now * 0.0095)));
      }}
      className={className}
    />
  );
}
