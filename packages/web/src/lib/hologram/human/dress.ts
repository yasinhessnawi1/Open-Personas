import * as THREE from "three";
import type { Top } from "../look";
import { smooth } from "./model";

/** How far this top lies from the one that was downloaded, in metres. */
function fit(top: Top, [x, y, z]: number[], sleeve: number): number {
  const collar = y + 0.23 * z;
  const cuff = smooth(sleeve, 1.68, 1.78);
  const hem = sleeve > 0.2 ? 0 : smooth(-y, -0.925, -0.905);
  const wide = Math.abs(x) > 0.02 ? 1 : 0.8;
  switch (top) {
    case "round":
      // Short sleeves stand off the arm.
      return 0.005 * smooth(sleeve, 0.3, 0.74);
    case "roll": {
      // The collar is folded over: thickest in the middle.
      const roll = smooth(collar, 1.459, 1.468);
      return roll * (0.006 + 0.003 * wide) - 0.006 * cuff - 0.007 * hem;
    }
    case "shirt":
      return 0.002 * smooth(sleeve, 1.3, 1.6);
    case "hoodie":
      return (
        0.007 * smooth(-collar, -1.46, -1.4) * (1 - cuff) * (1 - hem) -
        0.004 * (cuff + hem)
      );
  }
}

/** The downloaded top, cut and filled out into this one. */
export function dress(base: THREE.BufferGeometry, top: Top) {
  const geometry = new THREE.BufferGeometry();
  geometry.setIndex(base.index);
  for (const name of ["skinIndex", "skinWeight", "sleeve"]) {
    geometry.setAttribute(name, base.getAttribute(name));
  }
  const at = base.getAttribute("position");
  const normal = base.getAttribute("normal");
  const sleeve = base.getAttribute("sleeve");
  const points = new Float32Array(at.array);
  for (let i = 0; i < at.count; i++) {
    const place = [at.getX(i), at.getY(i), at.getZ(i)];
    const out = fit(top, place, sleeve.getX(i) * 2);
    points[i * 3] += normal.getX(i) * out;
    points[i * 3 + 1] += normal.getY(i) * out;
    points[i * 3 + 2] += normal.getZ(i) * out;
  }
  geometry.setAttribute("position", new THREE.BufferAttribute(points, 3));
  geometry.computeVertexNormals();
  return geometry;
}
