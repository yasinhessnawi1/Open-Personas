/**
 * Spec HG0: one hologram on one canvas. Loaded on demand, because three.js is
 * large and most pages never show a figure.
 */
import * as THREE from "three";
import type { AgentVisualState } from "@/lib/voice/voice-events";
import type { HologramFigure } from "./figure";
import { createUniforms } from "./material";
import { loadPerson } from "./person";
import { createOak, createRobot, createStar, type Figure } from "./shapes";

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
  figure: HologramFigure;
  /** The persona's identity colour, as sRGB 0 to 1. */
  color: [number, number, number];
  /** One picture instead of movement (reduced motion). */
  still: boolean;
  getLevel?: () => number;
}

const REST_YAW = 0.35;

export function createHologram(
  canvas: HTMLCanvasElement,
  { figure: id, color, still, getLevel }: HologramOptions,
): HologramScene {
  const renderer = new THREE.WebGLRenderer({
    canvas,
    antialias: true,
    alpha: true,
  });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));

  const shared = createUniforms();
  const { h } = new THREE.Color()
    .setRGB(color[0], color[1], color[2], THREE.SRGBColorSpace)
    .getHSL({ h: 0, s: 0, l: 0 }, THREE.SRGBColorSpace);
  shared.tint.value.setHSL(h, 0.8, 0.5);
  shared.edge.value.setHSL(h, 0.9, 0.8);

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(27, 1, 0.1, 20);
  const root = new THREE.Group();
  const base = new THREE.Group();
  for (const radius of [0.42, 0.5, 0.62]) {
    const ring = new THREE.Mesh(
      new THREE.TorusGeometry(radius, 0.004, 6, 120),
      new THREE.MeshBasicMaterial({
        color: shared.tint.value,
        transparent: true,
        opacity: 0.55,
        blending: THREE.AdditiveBlending,
        depthWrite: false,
      }),
    );
    ring.rotation.x = Math.PI / 2;
    base.add(ring);
  }
  base.position.y = -0.74;
  scene.add(root, base);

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
    const target = state === "speaking" ? (getLevel?.() ?? 0) : 0;
    level += (target - level) * Math.min(1, delta * 14);
    shared.time.value = time;
    shared.level.value = level;
    shared.glitch.value *= 0.03 ** delta;
    if (!still && now > restAfter) {
      yaw += (Math.sin(time * 0.35) * 0.38 - yaw) * delta * 1.2;
    }
    root.rotation.y = yaw;
    base.rotation.y = time * 0.2;
    figure?.tick({ time, delta, level, state });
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
    redraw();
  };
  const ready =
    id === "person"
      ? loadPerson(shared, abort.signal).then(show)
      : Promise.resolve(
          show(
            { robot: createRobot, oak: createOak, star: createStar }[id](
              shared,
            ),
          ),
        );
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
      scene.traverse((object) => {
        if (!(object instanceof THREE.Mesh)) return;
        object.geometry.dispose();
        object.material.dispose();
      });
      renderer.dispose();
      // Browsers allow about 16 live contexts; waiting for the garbage
      // collector would take the oldest figure off the screen.
      renderer.forceContextLoss();
    },
  };
}
