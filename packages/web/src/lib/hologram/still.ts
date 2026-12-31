/**
 * Spec HG0: a still picture of a hologram, for lists and avatars.
 *
 * One hidden canvas draws them all, one after another, because a browser allows
 * only a few live 3D canvases. A picture is drawn once per visit and kept.
 */
import * as THREE from "three";
import { buildFigure, disposeTree } from "./build";
import { FIELD, viewOf } from "./camera";
import type { HologramColors } from "./colors";
import type { Hologram } from "./figure";
import { createUniforms } from "./material";

/** Sharp up to 96 px on a dense screen. */
const SIZE = 192;
/** Where to look from. Faces are small on a whole bust, so those come closer. */
const WHOLE = { height: -0.02, distance: 3.15 };
const FACE = { height: 0.14, distance: 2 };
const VIEWS: Partial<Record<Hologram["figure"], typeof WHOLE>> = {
  person: FACE,
  robot: FACE,
  // Room for the hair.
  human: { height: 0.17, distance: 1.85 },
};
/** A picture this small does not show single hairs. */
const HAIR_SHARE = 0.4;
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
  colors: HologramColors,
  half: boolean,
): Promise<string> {
  clearTimeout(idle);
  const shared = createUniforms(colors);
  const scene = new THREE.Scene();
  try {
    if (!renderer || renderer.getContext().isContextLost()) {
      release();
      renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
      renderer.setSize(SIZE, SIZE, false);
    }
    const { object, tick, body } = await buildFigure(
      hologram,
      shared,
      // One stalled download must not hold up every later picture.
      AbortSignal.timeout(LOAD_MS),
      HAIR_SHARE,
      half,
    );
    tick({ time: 1, delta: 1, level: 0, state: "listening" });
    const turned = new THREE.Group();
    turned.rotation.y = hologram.figure === "human" ? 0.22 : 0.35;
    turned.add(object);
    scene.add(turned);
    const camera = new THREE.PerspectiveCamera(FIELD, 1, 0.1, 20);
    if (body) {
      const { from, look } = viewOf("avatar", body.face(), 1);
      camera.position.copy(from);
      camera.lookAt(look);
    } else {
      const { height, distance } = VIEWS[hologram.figure] ?? WHOLE;
      camera.position.set(0, height + 0.02, distance);
      camera.lookAt(0, height, 0);
    }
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

/** The address of the picture. Rejects on a device without 3D. `half` shows a
 * person down to the elbows instead of head and shoulders. */
export function hologramStill(
  hologram: Hologram,
  colors: HologramColors,
  half = false,
): Promise<string> {
  const body = half && hologram.figure === "human";
  const key = JSON.stringify([hologram, colors, body]);
  let picture = pictures.get(key);
  if (!picture) {
    picture = queue.then(() => draw(hologram, colors, body));
    queue = picture.catch(() => {
      // Not remembered, so the next one to ask tries again.
      pictures.delete(key);
    });
    pictures.set(key, picture);
  }
  return picture;
}
