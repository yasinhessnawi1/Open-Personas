"use client";

/**
 * Spec HG0: the persona's hologram next to the conversation. It thinks until the
 * first words of a reply arrive and then says them at the pace of a voice, with
 * the feelings its marks became (`lib/hologram/spoken.ts`); there is no sound to
 * follow in a text chat.
 */
import { useEffect, useRef, useState } from "react";
import type { Hologram } from "@/lib/hologram/figure";
import { createSpoken, type Said } from "@/lib/hologram/spoken";
import type { AgentVisualState } from "@/lib/voice/voice-events";
import { type Felt, PersonaHologram } from "./persona-hologram";

const STEP_MS = 50;

/** What the figure does with a reply that is being written. */
function useSpoken(streaming: boolean, reply: string) {
  const [spoken] = useState(createSpoken);
  const [state, setState] = useState<AgentVisualState>("listening");
  const [felt, setFelt] = useState<Felt | null>(null);
  const level = useRef(0);
  useEffect(() => {
    spoken.write(reply, streaming);
    const step = (): Said => {
      const said = spoken.tick(performance.now() / 1000);
      level.current = said.level;
      setState(said.state);
      if (said.feeling) setFelt({ feeling: said.feeling });
      return said;
    };
    step();
    const timer = setInterval(() => {
      if (step().state === "listening") clearInterval(timer);
    }, STEP_MS);
    return () => clearInterval(timer);
  }, [spoken, streaming, reply]);
  return { state, felt, getLevel: () => level.current };
}

export interface ChatCompanionProps {
  personaId: string;
  hologram: Hologram;
  label: string;
  streaming: boolean;
  /** The words of the reply that have arrived. */
  reply: string;
  className?: string;
}

export function ChatCompanion({
  personaId,
  hologram,
  label,
  streaming,
  reply,
  className,
}: ChatCompanionProps) {
  const said = useSpoken(streaming, reply);
  return (
    <PersonaHologram
      personaId={personaId}
      hologram={hologram}
      label={label}
      {...said}
      body="chat"
      className={className}
    />
  );
}
