import * as THREE from "three";
import type { Hologram } from "./figure";
import { createBust, createHeadAlone, createWhole } from "./human/body";
import { loadModel } from "./human/model";
import { untilAborted } from "./human/packed";
import { loadBody } from "./human/skeleton";
import { createMade } from "./made";
import type { HologramUniforms } from "./material";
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
    case "human": {
      // Both at once. Without a body a head is better than nothing; without a
      // head there is no person.
      const [hasBody] = await untilAborted(
        Promise.all([
          loadBody().then(
            () => true,
            () => false,
          ),
          loadModel(),
        ]),
        signal,
      );
      const create = !hasBody
        ? createHeadAlone
        : whole
          ? createWhole
          : createBust;
      return create(hologram.look, shared, signal, detail);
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
