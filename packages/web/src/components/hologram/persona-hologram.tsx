"use client";

/**
 * Spec HG0: the persona's hologram, drawn live on this device.
 *
 * `fallback` shows until the figure is on the canvas and stays when 3D is not
 * available; without one the whole stage goes away then. So nothing a person
 * needs may live only here. Reduced motion gets one still picture. Drawing stops
 * while the figure is off screen.
 */
import { type ReactNode, useEffect, useRef, useState } from "react";
import { oklchToSrgb } from "@/lib/contrast";
import type { Hologram } from "@/lib/hologram/figure";
import type { Role } from "@/lib/hologram/human/director";
import type { Feeling } from "@/lib/hologram/human/feelings";
import type { Mouth } from "@/lib/hologram/mouth";
import type { HologramScene } from "@/lib/hologram/scene";
import { derivePersonaIdentityColor } from "@/lib/persona-identity";
import { cn } from "@/lib/utils";
import type { AgentVisualState } from "@/lib/voice/voice-events";
import { HOLOGRAM_BACKDROP } from "./hologram-still";

/** Something the persona felt just now. Each new object is felt once, so the same
 * feeling can come twice. */
export interface Felt {
  feeling: Feeling;
}

/** Radians per pixel dragged. */
const DRAG_SPEED = 0.009;
/** A lost graphics connection is usually a driver restart: try again, not for ever. */
const MAX_RESTARTS = 2;
/** A figure that ran this long was fine, so the count starts over. */
const STABLE_MS = 30_000;

export function PersonaHologram({
  personaId,
  hologram,
  label,
  state = "listening",
  felt = null,
  body,
  getLevel,
  getMouth,
  fallback = null,
  className,
}: {
  personaId: string;
  hologram: Hologram;
  /** What the picture is, for people who do not see it. */
  label: string;
  state?: AgentVisualState;
  /** The newest feeling. Only people show it. */
  felt?: Felt | null;
  /** Shows a person's whole body, in this role; without one, head and shoulders. */
  body?: Role;
  /** Poll how loud the persona is, 0 to 1. */
  getLevel?: () => number;
  /** Poll the mouth of the sound playing now; `null` when nothing plays. */
  getMouth?: () => Mouth | null;
  fallback?: ReactNode;
  className?: string;
}) {
  const stageRef = useRef<HTMLDivElement>(null);
  const sceneRef = useRef<HologramScene | null>(null);
  const stateRef = useRef(state);
  /** Whether the figure is there to feel something, and what came before it was. */
  const isReadyRef = useRef(false);
  const earlyRef = useRef<Feeling | null>(null);
  const levelRef = useRef(getLevel);
  const mouthRef = useRef(getMouth);
  const [status, setStatus] = useState<"loading" | "shown" | "failed">(
    "loading",
  );
  const [start, setStart] = useState({ restarts: 0 });
  // Null until the device has answered, so the figure is not started twice.
  const [still, setStill] = useState<boolean | null>(null);
  levelRef.current = getLevel;
  mouthRef.current = getMouth;
  // The same hologram read again from the record must not start over.
  const key = JSON.stringify(hologram);

  useEffect(() => {
    const motion = window.matchMedia("(prefers-reduced-motion: reduce)");
    const onChange = () => setStill(motion.matches);
    onChange();
    motion.addEventListener("change", onChange);
    return () => motion.removeEventListener("change", onChange);
  }, []);

  useEffect(() => {
    stateRef.current = state;
    sceneRef.current?.setState(state);
  }, [state]);

  useEffect(() => {
    if (!felt) return;
    if (isReadyRef.current) sceneRef.current?.feel(felt.feeling);
    else earlyRef.current = felt.feeling;
  }, [felt]);

  useEffect(() => {
    const stage = stageRef.current;
    if (!stage || still === null) return;
    setStatus("loading");
    let cancelled = false;
    let shownAt = Number.POSITIVE_INFINITY;
    let scene: HologramScene | null = null;
    const observers: { disconnect(): void }[] = [];
    // A new canvas each time: a disposed one has lost its drawing context.
    const canvas = document.createElement("canvas");
    canvas.className = "absolute inset-0 size-full";
    const release = () => {
      cancelled = true;
      for (const observer of observers) observer.disconnect();
      if (sceneRef.current === scene) {
        sceneRef.current = null;
        isReadyRef.current = false;
      }
      scene?.dispose();
      scene = null;
      canvas.remove();
    };
    canvas.addEventListener("webglcontextlost", () => {
      if (cancelled) return; // our own release does this too
      release();
      const stable = performance.now() - shownAt > STABLE_MS;
      const restarts = stable ? 0 : start.restarts;
      if (restarts < MAX_RESTARTS) setStart({ restarts: restarts + 1 });
      else setStatus("failed");
    });
    const color = oklchToSrgb(derivePersonaIdentityColor({ id: personaId }));

    void (async () => {
      const { createHologram } = await import("@/lib/hologram/scene");
      if (cancelled) return;
      scene = createHologram(canvas, {
        hologram: JSON.parse(key),
        color: [color.r, color.g, color.b],
        still,
        body,
        getLevel: () => levelRef.current?.() ?? 0,
        getMouth: () => mouthRef.current?.() ?? null,
      });
      sceneRef.current = scene;
      scene.setState(stateRef.current);
      const live = scene;
      const fit = () => live.resize(stage.clientWidth, stage.clientHeight);
      fit();
      const sizes = new ResizeObserver(fit);
      sizes.observe(stage);
      const views = new IntersectionObserver(([entry]) =>
        live.setVisible(entry.isIntersecting),
      );
      views.observe(stage);
      observers.push(sizes, views);
      await scene.ready;
      if (cancelled) return;
      isReadyRef.current = true;
      if (earlyRef.current) scene.feel(earlyRef.current);
      earlyRef.current = null;
      stage.prepend(canvas);
      shownAt = performance.now();
      setStatus("shown");
    })().catch(() => {
      // No WebGL, or the figure's file did not load.
      if (cancelled) return;
      release();
      setStatus("failed");
    });

    return release;
  }, [personaId, key, still, start, body]);

  return (
    <div
      ref={stageRef}
      role="img"
      aria-label={label}
      data-slot="persona-hologram"
      data-figure={hologram.figure}
      data-shown={status === "shown"}
      hidden={status === "failed" && !fallback}
      className={cn(
        // Its own dark stage in both themes: light needs something dark behind it.
        "relative cursor-grab touch-pan-y overflow-hidden rounded-xl active:cursor-grabbing",
        HOLOGRAM_BACKDROP,
        className,
      )}
      onPointerDown={(event) =>
        event.currentTarget.setPointerCapture(event.pointerId)
      }
      onPointerMove={(event) => {
        if (event.currentTarget.hasPointerCapture(event.pointerId)) {
          sceneRef.current?.turn(event.movementX * DRAG_SPEED);
        }
      }}
    >
      {status === "shown" ? null : (
        <div className="absolute inset-0 grid place-items-center">
          {fallback}
        </div>
      )}
    </div>
  );
}
