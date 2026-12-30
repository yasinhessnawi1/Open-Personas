"use client";

import { useState } from "react";
import {
  type Felt,
  PersonaHologram,
} from "@/components/hologram/persona-hologram";
import { Button } from "@/components/ui/button";
import {
  HOLOGRAM_FIGURES,
  type Hologram,
  readHologram,
} from "@/lib/hologram/figure";
import type { Role } from "@/lib/hologram/human/director";
import { FEELINGS } from "@/lib/hologram/human/feelings";
import { PEOPLE } from "@/lib/hologram/look";
import { personaIdentityStyle } from "@/lib/persona-identity";
import type { AgentVisualState } from "@/lib/voice/voice-events";
import { SAMPLES } from "./samples";

const STATES: AgentVisualState[] = ["listening", "thinking", "speaking"];

const BODIES: [string, Role | undefined][] = [
  ["head and shoulders", undefined],
  ["whole body", "whole"],
  ["in a call", "call"],
];

const SHOWN: [string, Hologram][] = [
  ...PEOPLE.map((look, i): [string, Hologram] => [
    `person ${i + 1}`,
    { figure: "human", look },
  ]),
  ...HOLOGRAM_FIGURES.map((figure): [string, Hologram] => [figure, { figure }]),
  ...Object.entries(SAMPLES).flatMap(([name, design]): [string, Hologram][] => {
    const hologram = readHologram({ figure: "made", design });
    return hologram ? [[name, hologram]] : [];
  }),
];

/** A made-up voice: syllables with short pauses. */
function sampleLevel(): number {
  const t = performance.now() / 1000;
  return t % 2.6 > 2.1 ? 0 : Math.abs(Math.sin(t * 9)) * 0.8;
}

export function HologramBoard() {
  const [state, setState] = useState<AgentVisualState>("listening");
  const [body, setBody] = useState<Role | undefined>("call");
  const [felt, setFelt] = useState<Felt | null>(null);
  return (
    <div className="flex flex-col gap-6">
      <h1 className="type-title">Holograms</h1>
      <div className="flex flex-wrap gap-2">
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
        {BODIES.map(([name, value]) => (
          <Button
            key={name}
            type="button"
            size="sm"
            variant={value === body ? "default" : "outline"}
            aria-pressed={value === body}
            onClick={() => setBody(value)}
          >
            {name}
          </Button>
        ))}
        {FEELINGS.map((feeling) => (
          <Button
            key={feeling}
            type="button"
            size="sm"
            variant="outline"
            onClick={() => setFelt({ feeling })}
          >
            {feeling}
          </Button>
        ))}
      </div>
      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        {SHOWN.map(([figure, hologram]) => (
          <figure
            key={figure}
            style={personaIdentityStyle({ id: `reference_${figure}` })}
          >
            <PersonaHologram
              personaId={`reference_${figure}`}
              hologram={hologram}
              label={figure}
              state={state}
              felt={felt}
              body={body}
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
