/**
 * Spec HG0: one hologram on one canvas. Loaded on demand, because three.js is
 * large and most pages never show a figure.
 */
import * as THREE from "three";
import type { AgentVisualState } from "@/lib/voice/voice-events";
import { buildFigure, disposeTree } from "./build";
import { FIELD, viewOf } from "./camera";
import type { HologramColors } from "./colors";
import type { Hologram } from "./figure";
import { createDirector, type Role, type Shot } from "./human/director";
import { type Feeling, Mood } from "./human/feelings";
import { createUniforms } from "./material";
import type { Mouth } from "./mouth";
import type { Body, Figure } from "./shapes";
import { createStage } from "./stage";

export interface HologramScene {
  /** Resolves once the figure is on the canvas. */
  ready: Promise<void>;
  setState(state: AgentVisualState): void;
  /** Shows a feeling, which fades by itself. A still picture stays calm. */
  feel(feeling: Feeling): void;
  /** Turns the figure by hand, in radians. */
  turn(by: number): void;
  resize(width: number, height: number): void;
  /** Stops drawing while nobody can see it. */
  setVisible(visible: boolean): void;
  dispose(): void;
}

export interface HologramOptions {
  hologram: Hologram;
  colors: HologramColors;
  /** One picture instead of movement (reduced motion). */
  still: boolean;
  /** A person gets a whole body, in this role; without one, head and shoulders. */
  body?: Role;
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
  { hologram, colors, still, body, getLevel, getMouth }: HologramOptions,
): HologramScene {
  const renderer = new THREE.WebGLRenderer({
    canvas,
    antialias: true,
    alpha: true,
  });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));

  const shared = createUniforms(colors);
  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(FIELD, 1, 0.1, 20);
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
  let shot: Shot = "whole";
  const mood = new Mood();
  const direct = body && createDirector(body);
  /** What the camera looks at now. */
  const look = new THREE.Vector3();

  /** Moves the camera a share of the way to where a whole body wants it. */
  const film = ({ face }: Body, shot: Shot, share: number) => {
    const wanted = viewOf(shot, face(), camera.aspect);
    look.lerp(wanted.look, share);
    camera.position.lerp(wanted.from, share);
    camera.lookAt(look);
  };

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
      // From near by it looks at you.
      const sway = shot === "whole" ? Math.sin(time * 0.35) * 0.38 : 0;
      yaw += (sway - yaw) * delta * 1.2;
    }
    root.rotation.y = yaw;
    stage.tick(time);
    if (figure && shared.reveal.value < 1) {
      shared.reveal.value = Math.min(1, shared.reveal.value + delta / REVEAL_S);
    }
    const mouth = (speaking && getMouth?.()) || undefined;
    mood.tick(delta);
    // A still picture looks straight ahead, or it would stop in mid glance.
    const alive = still ? {} : { mood, viewer: camera.position };
    const frame = { time, delta, level, state, mouth, ...alive };
    if (figure?.body && direct && !still) {
      const { goal, gesture, shot: next } = direct(frame);
      shot = next;
      figure.body.act(gesture);
      figure.body.walkTo(...goal);
    }
    figure?.tick(frame);
    if (figure?.body)
      film(figure.body, shot, still ? 1 : Math.min(1, delta * 2.6));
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
    if (next.body) {
      if (body === "chat") shot = "beside";
      stage.stretch();
      film(next.body, shot, 1);
    }
    shared.glitch.value = still ? 0 : 1;
    shared.reveal.value = still ? 1 : 0;
    redraw();
  };
  const ready = buildFigure(
    hologram,
    shared,
    abort.signal,
    window.innerWidth < SMALL_SCREEN ? 0.5 : 1,
    body !== undefined,
  ).then(show);
  run();

  return {
    ready,
    setState(next) {
      state = next;
      redraw();
    },
    feel(feeling) {
      mood.feel(feeling);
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
      // For a whole body the next frame moves the camera.
      if (!figure?.body) {
        // Beside a chat the panel is tall and narrow, so it comes closer.
        const wide = body === "chat" ? 2.5 : 3.1;
        const distance = Math.max(3.55, wide / Math.min(1, camera.aspect));
        camera.position.set(0, 0.06, distance);
        camera.lookAt(0, -0.09, 0);
      }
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
