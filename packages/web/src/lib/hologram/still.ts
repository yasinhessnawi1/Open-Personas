/**
 * Spec HG0: a still picture of a hologram, for lists and avatars.
 *
 * One hidden canvas draws them all, one after another, because a browser allows
 * only a few live 3D canvases. A picture is drawn once per visit and kept.
 */
import * as THREE from "three";
import { buildFigure, disposeTree, uniformsFor } from "./build";
import type { Hologram } from "./figure";

/** Sharp up to 96 px on a dense screen. */
const SIZE = 192;
const IDLE_MS = 4000;
const LOAD_MS = 20_000;

const pictures = new Map<string, Promise<string>>();
let queue: Promise<unknown> = Promise.resolve();
let renderer: THREE.WebGLRenderer | null = null;
let idle: ReturnType<typeof setTimeout> | undefined;

function release(): void {
  renderer?.dispose();
  renderer?.forceContextLoss();
  renderer = null;
}

async function draw(
  hologram: Hologram,
  color: [number, number, number],
): Promise<string> {
  clearTimeout(idle);
  const shared = uniformsFor(color);
  const scene = new THREE.Scene();
  try {
    if (!renderer || renderer.getContext().isContextLost()) {
      release();
      renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
      renderer.setSize(SIZE, SIZE, false);
    }
    const { object, tick } = await buildFigure(
      hologram,
      shared,
      // One stalled download must not hold up every later picture.
      AbortSignal.timeout(LOAD_MS),
    );
    tick({ time: 1, delta: 1, level: 0, state: "listening" });
    const turned = new THREE.Group();
    turned.rotation.y = 0.35;
    turned.add(object);
    scene.add(turned);
    // Faces are small on a whole bust, so those come closer.
    const close = hologram.figure === "person" || hologram.figure === "robot";
    const camera = new THREE.PerspectiveCamera(27, 1, 0.1, 20);
    camera.position.set(0, close ? 0.16 : 0, close ? 2 : 3.15);
    camera.lookAt(0, close ? 0.14 : -0.02, 0);
    renderer.render(scene, camera);
    const { domElement } = renderer;
    const blob = await new Promise<Blob | null>((done) =>
      domElement.toBlob(done),
    );
    if (!blob) throw new Error("hologram still: no picture");
    return URL.createObjectURL(blob);
  } finally {
    disposeTree(scene);
    idle = setTimeout(release, IDLE_MS);
  }
}

/** The address of the picture. Rejects on a device without 3D. */
export function hologramStill(
  hologram: Hologram,
  color: [number, number, number],
): Promise<string> {
  const key = JSON.stringify([hologram, color]);
  let picture = pictures.get(key);
  if (!picture) {
    picture = queue.then(() => draw(hologram, color));
    queue = picture.catch(() => {
      // Not remembered, so the next one to ask tries again.
      pictures.delete(key);
    });
    pictures.set(key, picture);
  }
  return picture;
}
