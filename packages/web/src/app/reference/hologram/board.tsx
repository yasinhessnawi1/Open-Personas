"use client";

import { useState } from "react";
import { PersonaHologram } from "@/components/hologram/persona-hologram";
import { Button } from "@/components/ui/button";
import { HOLOGRAM_FIGURES } from "@/lib/hologram/figure";
import { personaIdentityStyle } from "@/lib/persona-identity";
import type { AgentVisualState } from "@/lib/voice/voice-events";

const STATES: AgentVisualState[] = ["listening", "thinking", "speaking"];

/** A made-up voice: syllables with short pauses. */
function sampleLevel(): number {
  const t = performance.now() / 1000;
  return t % 2.6 > 2.1 ? 0 : Math.abs(Math.sin(t * 9)) * 0.8;
}

export function HologramBoard() {
  const [state, setState] = useState<AgentVisualState>("listening");
  return (
    <div className="flex flex-col gap-6">
      <h1 className="type-title">Holograms</h1>
      <div className="flex gap-2">
        {STATES.map((value) => (
          <Button
            key={value}
            type="button"
            size="sm"
            variant={value === state ? "default" : "outline"}
            aria-pressed={value === state}
            onClick={() => setState(value)}
          >
            {value}
          </Button>
        ))}
      </div>
      <div className="grid gap-4 sm:grid-cols-2">
        {HOLOGRAM_FIGURES.map((figure) => (
          <figure
            key={figure}
            style={personaIdentityStyle({ id: `reference_${figure}` })}
          >
            <PersonaHologram
              personaId={`reference_${figure}`}
              figure={figure}
              label={figure}
              state={state}
              getLevel={sampleLevel}
              fallback={<span className="text-white/70">Loading</span>}
              className="h-96 w-full"
            />
            <figcaption className="type-caption mt-2 text-muted-foreground">
              {figure}
            </figcaption>
          </figure>
        ))}
      </div>
    </div>
  );
}
