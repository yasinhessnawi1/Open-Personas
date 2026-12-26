/**
 * Spec HG0: one hologram on one canvas. Loaded on demand, because three.js is
 * large and most pages never show a figure.
 */
import * as THREE from "three";
import type { AgentVisualState } from "@/lib/voice/voice-events";
import { buildFigure, disposeTree, uniformsFor } from "./build";
import type { Hologram } from "./figure";
import type { Mouth } from "./mouth";
import type { Figure } from "./shapes";
import { createStage } from "./stage";

export interface HologramScene {
  /** Resolves once the figure is on the canvas. */
  ready: Promise<void>;
  setState(state: AgentVisualState): void;
  /** Turns the figure by hand, in radians. */
  turn(by: number): void;
  resize(width: number, height: number): void;
  /** Stops drawing while nobody can see it. */
  setVisible(visible: boolean): void;
  dispose(): void;
}

export interface HologramOptions {
  hologram: Hologram;
  /** The persona's identity colour, as sRGB 0 to 1. */
  color: [number, number, number];
  /** One picture instead of movement (reduced motion). */
  still: boolean;
  getLevel?: () => number;
  /** The mouth of the sound playing now, or `null` when nothing plays. */
  getMouth?: () => Mouth | null;
}

const REST_YAW = 0.35;
/** Seconds a figure takes to build up from the floor. */
const REVEAL_S = 1.1;
/** Under this width, in pixels, half the hair is enough. */
const SMALL_SCREEN = 768;

export function createHologram(
  canvas: HTMLCanvasElement,
  { hologram, color, still, getLevel, getMouth }: HologramOptions,
): HologramScene {
  const renderer = new THREE.WebGLRenderer({
    canvas,
    antialias: true,
    alpha: true,
  });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));

  const shared = uniformsFor(color);
  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(27, 1, 0.1, 20);
  const root = new THREE.Group();
  const stage = createStage(shared);
  scene.add(root, stage.object);

  let figure: Figure | null = null;
  let state: AgentVisualState = "listening";
  let visible = true;
  let disposed = false;
  let yaw = REST_YAW;
  let restAfter = 0;
  let time = 0;
  let last = 0;
  let level = 0;

  const draw = (now: number) => {
    if (disposed) return;
    const delta = Math.min(0.05, Math.max(0, (now - last) / 1000));
    last = now;
    time += delta;
    // A still picture would keep whatever shape the mouth had just then.
    const speaking = state === "speaking" && !still;
    const target = speaking ? (getLevel?.() ?? 0) : 0;
    level += (target - level) * Math.min(1, delta * 14);
    shared.time.value = time;
    shared.level.value = level;
    shared.glitch.value *= 0.03 ** delta;
    if (!still && now > restAfter) {
      yaw += (Math.sin(time * 0.35) * 0.38 - yaw) * delta * 1.2;
    }
    root.rotation.y = yaw;
    stage.tick(time);
    if (figure && shared.reveal.value < 1) {
      shared.reveal.value = Math.min(1, shared.reveal.value + delta / REVEAL_S);
    }
    const mouth = (speaking && getMouth?.()) || undefined;
    figure?.tick({ time, delta, level, state, mouth });
    renderer.render(scene, camera);
  };
  const redraw = () => {
    if (still) draw(performance.now());
  };
  const run = () => {
    renderer.setAnimationLoop(!still && visible && !disposed ? draw : null);
  };

  const abort = new AbortController();
  const show = (next: Figure) => {
    if (disposed) return;
    figure = next;
    root.add(next.object);
    shared.glitch.value = still ? 0 : 1;
    shared.reveal.value = still ? 1 : 0;
    redraw();
  };
  const ready = buildFigure(
    hologram,
    shared,
    abort.signal,
    window.innerWidth < SMALL_SCREEN ? 0.5 : 1,
  ).then(show);
  run();

  return {
    ready,
    setState(next) {
      state = next;
      redraw();
    },
    turn(by) {
      yaw += by;
      restAfter = performance.now() + 4000;
      redraw();
    },
    resize(width, height) {
      if (width === 0 || height === 0) return;
      renderer.setSize(width, height, false);
      camera.aspect = width / height;
      const distance = Math.max(3.55, 3.1 / Math.min(1, camera.aspect));
      camera.position.set(0, 0.06, distance);
      camera.lookAt(0, -0.09, 0);
      camera.updateProjectionMatrix();
      redraw();
    },
    setVisible(next) {
      if (next === visible) return;
      visible = next;
      last = performance.now();
      run();
    },
    dispose() {
      disposed = true;
      abort.abort();
      renderer.setAnimationLoop(null);
      disposeTree(scene);
      renderer.dispose();
      // Browsers allow about 16 live contexts; waiting for the garbage
      // collector would take the oldest figure off the screen.
      renderer.forceContextLoss();
    },
  };
}
