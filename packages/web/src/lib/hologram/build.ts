import * as THREE from "three";
import type { Hologram } from "./figure";
import { createBust, createHeadAlone, createWhole } from "./human/body";
import { createMade } from "./made";
import { createUniforms, type HologramUniforms } from "./material";
import { loadPerson } from "./person";
import { createOak, createRobot, createStar, type Figure } from "./shapes";

export async function buildFigure(
  hologram: Hologram,
  shared: HologramUniforms,
  signal: AbortSignal,
  /** The share of the hair to draw; less for small pictures and screens. */
  detail = 1,
  /** A person gets a whole body instead of head and shoulders. */
  whole = false,
): Promise<Figure> {
  switch (hologram.figure) {
    case "made":
      // A whole object stands on the floor; the others fade out below the chest.
      shared.floor.value.set(-0.78, -0.69);
      return createMade(hologram.design, shared);
    case "human":
      try {
        const create = whole ? createWhole : createBust;
        return await create(hologram.look, shared, signal, detail);
      } catch {
        // The body did not load: a head is better than nothing.
        signal.throwIfAborted();
        return createHeadAlone(hologram.look, shared, signal, detail);
      }
    case "person":
      return loadPerson(shared, signal);
    case "robot":
      return createRobot(shared);
    case "oak":
      return createOak(shared);
    case "star":
      return createStar(shared);
  }
}

/** The persona's colour as light: `color` is sRGB, 0 to 1. */
export function uniformsFor([r, g, b]: [number, number, number]) {
  const shared = createUniforms();
  const { h } = new THREE.Color()
    .setRGB(r, g, b, THREE.SRGBColorSpace)
    .getHSL({ h: 0, s: 0, l: 0 }, THREE.SRGBColorSpace);
  shared.tint.value.setHSL(h, 0.8, 0.5);
  shared.edge.value.setHSL(h, 0.9, 0.8);
  return shared;
}

export function disposeTree(root: THREE.Object3D): void {
  root.traverse((object) => {
    if (!(object instanceof THREE.Mesh || object instanceof THREE.Points)) {
      return;
    }
    if (object instanceof THREE.SkinnedMesh) object.skeleton.dispose();
    object.geometry.dispose();
    object.material.dispose();
  });
}
