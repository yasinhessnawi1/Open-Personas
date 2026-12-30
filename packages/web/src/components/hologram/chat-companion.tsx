"use client";

/**
 * Spec HG0: the persona's hologram next to the conversation. It thinks until the
 * first words of a reply arrive and speaks while they keep coming, so its
 * movement follows the real reply; there is no sound to follow in a text chat.
 * What it feels comes from the emoji its feeling marks became.
 */
import { useEffect, useRef, useState } from "react";
import { feelingsIn } from "@/lib/hologram/feeling-emoji";
import type { Hologram } from "@/lib/hologram/figure";
import type { AgentVisualState } from "@/lib/voice/voice-events";
import { type Felt, PersonaHologram } from "./persona-hologram";

/** How long the mouth keeps moving after the last words arrived. */
const TRAILS_OFF_MS = 450;

export function companionState(
  streaming: boolean,
  replyLength: number,
): AgentVisualState {
  if (!streaming) return "listening";
  return replyLength > 0 ? "speaking" : "thinking";
}

/**
 * The newest feeling of a reply, as it is written. Only new words are felt, not a
 * reply that was there before: Retry keeps the old one on screen until its
 * request is out, and puts it back when it was refused.
 */
function useFelt(streaming: boolean, reply: string): Felt | null {
  const [felt, setFelt] = useState<Felt | null>(null);
  const wasStreaming = useRef(false);
  /** The reply from before this one, and whether it still shows. */
  const old = useRef("");
  const showsOld = useRef(false);
  const count = useRef(0);
  useEffect(() => {
    const starts = streaming && !wasStreaming.current;
    // The last words can arrive together with the end of the stream.
    const writes = streaming || wasStreaming.current;
    wasStreaming.current = streaming;
    if (starts) showsOld.current = reply !== "";
    if (starts && reply) old.current = reply;

    const feelings = feelingsIn(reply);
    const before = count.current;
    count.current = feelings.length;
    const grew = reply !== old.current && reply.startsWith(old.current);
    if (showsOld.current && (reply === "" || grew)) showsOld.current = false;
    const isNew = writes && !showsOld.current && reply !== old.current;
    const newest = feelings.at(-1);
    if (isNew && newest && feelings.length > before) {
      setFelt({ feeling: newest });
    }
    // Read again from the server, the old reply can differ a little.
    if (reply && (showsOld.current || !streaming)) old.current = reply;
  }, [streaming, reply]);
  return felt;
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
  const spokeAt = useRef(Number.NEGATIVE_INFINITY);
  useEffect(() => {
    if (streaming && reply) spokeAt.current = performance.now();
  }, [streaming, reply]);
  const felt = useFelt(streaming, reply);
  return (
    <PersonaHologram
      personaId={personaId}
      hologram={hologram}
      label={label}
      state={companionState(streaming, reply.length)}
      felt={felt}
      getLevel={() => {
        const now = performance.now();
        const left = Math.max(0, 1 - (now - spokeAt.current) / TRAILS_OFF_MS);
        return left * (0.25 + 0.6 * Math.abs(Math.sin(now * 0.0095)));
      }}
      className={className}
    />
  );
}
