"use client";

/**
 * Spec HG0: the persona's hologram, drawn live on this device.
 *
 * `fallback` shows until the figure is on the canvas and stays when 3D is not
 * available, so nothing a person needs may live only here. Reduced motion gets
 * one still picture. Drawing stops while the figure is off screen.
 */
import { type ReactNode, useEffect, useRef, useState } from "react";
import { oklchToSrgb } from "@/lib/contrast";
import type { HologramFigure } from "@/lib/hologram/figure";
import type { HologramScene } from "@/lib/hologram/scene";
import { derivePersonaIdentityColor } from "@/lib/persona-identity";
import { cn } from "@/lib/utils";
import type { AgentVisualState } from "@/lib/voice/voice-events";

/** Radians per pixel dragged. */
const DRAG_SPEED = 0.009;

export function PersonaHologram({
  personaId,
  figure,
  label,
  state = "listening",
  getLevel,
  fallback = null,
  className,
}: {
  personaId: string;
  figure: HologramFigure;
  /** What the picture is, for people who do not see it. */
  label: string;
  state?: AgentVisualState;
  /** Poll how loud the persona is, 0 to 1. */
  getLevel?: () => number;
  fallback?: ReactNode;
  className?: string;
}) {
  const stageRef = useRef<HTMLDivElement>(null);
  const sceneRef = useRef<HologramScene | null>(null);
  const stateRef = useRef(state);
  const levelRef = useRef(getLevel);
  const [shown, setShown] = useState(false);
  levelRef.current = getLevel;

  useEffect(() => {
    stateRef.current = state;
    sceneRef.current?.setState(state);
  }, [state]);

  useEffect(() => {
    const stage = stageRef.current;
    if (!stage) return;
    setShown(false);
    let cancelled = false;
    let scene: HologramScene | null = null;
    const observers: { disconnect(): void }[] = [];
    // A new canvas each time: a disposed one has lost its drawing context.
    const canvas = document.createElement("canvas");
    canvas.className = "absolute inset-0 size-full";
    const color = oklchToSrgb(derivePersonaIdentityColor({ id: personaId }));

    void (async () => {
      const { createHologram } = await import("@/lib/hologram/scene");
      if (cancelled) return;
      scene = createHologram(canvas, {
        figure,
        color: [color.r, color.g, color.b],
        still: window.matchMedia("(prefers-reduced-motion: reduce)").matches,
        getLevel: () => levelRef.current?.() ?? 0,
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
      stage.prepend(canvas);
      setShown(true);
    })().catch(() => {
      // No WebGL, a blocked file or a lost connection: the fallback stays.
      scene?.dispose();
      scene = null;
      sceneRef.current = null;
    });

    return () => {
      cancelled = true;
      for (const observer of observers) observer.disconnect();
      scene?.dispose();
      sceneRef.current = null;
      canvas.remove();
    };
  }, [personaId, figure]);

  return (
    <div
      ref={stageRef}
      role="img"
      aria-label={label}
      data-slot="persona-hologram"
      data-figure={figure}
      data-shown={shown}
      className={cn(
        // Its own dark stage in both themes: light needs something dark behind it.
        "relative cursor-grab touch-pan-y overflow-hidden rounded-xl bg-[radial-gradient(70%_60%_at_50%_45%,oklch(0.3_0.05_var(--identity-h)),oklch(0.17_0.01_60))] active:cursor-grabbing",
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
      {shown ? null : (
        <div className="absolute inset-0 grid place-items-center">
          {fallback}
        </div>
      )}
    </div>
  );
}
