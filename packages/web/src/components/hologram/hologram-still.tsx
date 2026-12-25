"use client";

import { type ReactNode, useEffect, useState } from "react";
import { oklchToSrgb } from "@/lib/contrast";
import type { Hologram } from "@/lib/hologram/figure";
import {
  derivePersonaIdentityColor,
  personaIdentityStyle,
} from "@/lib/persona-identity";
import { cn } from "@/lib/utils";
import { useHologramOf } from "./holograms-provider";

/** The dark background every hologram stands on, in both themes. */
export const HOLOGRAM_BACKDROP =
  "bg-[radial-gradient(70%_60%_at_50%_45%,oklch(0.3_0.05_var(--identity-h)),oklch(0.17_0.01_60))]";

/** A still picture of a hologram. `fallback` shows until it is drawn, and stays
 * on a device without 3D. */
export function HologramStill({
  personaId,
  hologram,
  label,
  fallback,
  className,
}: {
  personaId: string;
  hologram: Hologram;
  label: string;
  fallback: ReactNode;
  className?: string;
}) {
  const [picture, setPicture] = useState<string | null>(null);
  // The same hologram read again must not be asked for again.
  const key = JSON.stringify(hologram);
  useEffect(() => {
    let cancelled = false;
    const { r, g, b } = oklchToSrgb(
      derivePersonaIdentityColor({ id: personaId }),
    );
    import("@/lib/hologram/still")
      .then(({ hologramStill }) => hologramStill(JSON.parse(key), [r, g, b]))
      .then(
        (url) => !cancelled && setPicture(url),
        () => !cancelled && setPicture(null),
      );
    return () => {
      cancelled = true;
    };
  }, [personaId, key]);

  if (!picture) return fallback;
  return (
    <span
      style={personaIdentityStyle({ id: personaId })}
      className={cn(
        "inline-block overflow-hidden",
        HOLOGRAM_BACKDROP,
        className,
      )}
    >
      {/* biome-ignore lint/performance/noImgElement: a picture drawn on this device; there is nothing to optimise. */}
      <img
        src={picture}
        alt={label}
        draggable={false}
        className="size-full object-cover"
      />
    </span>
  );
}

/** The persona's own hologram as its avatar; `fallback` when it has none. */
export function HologramAvatar({
  personaId,
  name,
  fallback,
  className,
}: {
  personaId: string;
  name: string;
  fallback: ReactNode;
  className?: string;
}) {
  const hologram = useHologramOf(personaId);
  if (!hologram) return fallback;
  return (
    <HologramStill
      personaId={personaId}
      hologram={hologram}
      label={name}
      fallback={fallback}
      className={cn("rounded-full", className)}
    />
  );
}
