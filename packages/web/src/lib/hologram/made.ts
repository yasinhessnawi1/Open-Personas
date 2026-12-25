import * as THREE from "three";
import { RoundedBoxGeometry } from "three/examples/jsm/geometries/RoundedBoxGeometry.js";
import { mergeGeometries } from "three/examples/jsm/utils/BufferGeometryUtils.js";
import type { DesignPart, HologramDesign, PartMove } from "./design";
import { addGlow, type HologramUniforms } from "./material";
import type { Figure, FigureFrame } from "./shapes";

/** The room a figure gets on the stage; every design is scaled to fill it. */
const WIDTH = 1.24;
const HEIGHT = 1.36;
const FLOOR = -0.7;
/** The most solids one figure may draw. A design within its limits can ask for
 * 1,280, which is more than a phone can hold. */
const MOST_COPIES = 240;
/** From here on every solid gets fewer corners. */
const MANY_COPIES = 60;

function solid(
  { shape, size: [w, h, d], profile, path, thick }: DesignPart,
  many: boolean,
): THREE.BufferGeometry {
  const round = many ? 14 : 36;
  switch (shape) {
    case "ball":
      return new THREE.SphereGeometry(0.5, round, round * 0.6).scale(w, h, d);
    case "box":
      return new RoundedBoxGeometry(w, h, d, 3, Math.min(w, h, d) * 0.16);
    case "cylinder":
      return new THREE.CylinderGeometry(0.5, 0.5, 1, round).scale(w, h, d);
    case "cone":
      return new THREE.ConeGeometry(0.5, 1, round).scale(w, h, d);
    case "ring": {
      const tube = Math.min(h, w * 0.6) / 2;
      const radius = w / 2 - tube;
      return new THREE.TorusGeometry(radius, tube, 10, round * 2)
        .rotateX(Math.PI / 2)
        .scale(1, 1, d / w);
    }
    case "lathe":
      return new THREE.LatheGeometry(
        profile.map(([radius, y]) => new THREE.Vector2(radius, y)),
        round,
      );
    case "tube": {
      const points = path.map((point) => new THREE.Vector3(...point));
      const pieces = [
        new THREE.TubeGeometry(
          new THREE.CatmullRomCurve3(points),
          path.length * (many ? 3 : 6),
          thick,
          many ? 5 : 8,
        ),
        ...[points[0], points[points.length - 1]].map((end) =>
          new THREE.SphereGeometry(thick, 8, 6).translate(end.x, end.y, end.z),
        ),
      ];
      const joined = mergeGeometries(pieces);
      for (const piece of pieces) piece.dispose();
      return joined;
    }
  }
}

/** Where each copy of a part goes, and which way its movement runs. */
function placements(
  part: DesignPart,
): { matrix: THREE.Matrix4; way: number }[] {
  const [rx, ry, rz] = part.turn.map(THREE.MathUtils.degToRad);
  const place = new THREE.Matrix4()
    .makeRotationFromEuler(new THREE.Euler(rx, ry, rz))
    .setPosition(...part.at);
  const copies: { matrix: THREE.Matrix4; way: number }[] = [];
  for (let i = 0; i < part.around; i++) {
    const matrix = new THREE.Matrix4()
      .makeRotationY((i / part.around) * 2 * Math.PI)
      .multiply(place);
    copies.push({ matrix, way: 1 });
    if (part.mirror) {
      copies.push({
        matrix: new THREE.Matrix4().makeScale(-1, 1, 1).multiply(matrix),
        way: -1,
      });
    }
  }
  return copies;
}

/** The point a moving part turns around: a wing at the body, grass at its foot. */
function pivotOf(
  move: PartMove,
  geometry: THREE.BufferGeometry,
): THREE.Vector3 {
  geometry.computeBoundingBox();
  const box = geometry.boundingBox as THREE.Box3;
  const pivot = box.getCenter(new THREE.Vector3());
  if (move === "sway") pivot.y = box.min.y;
  if (move === "flap") {
    pivot.x = Math.abs(box.min.x) < Math.abs(box.max.x) ? box.min.x : box.max.x;
  }
  return pivot;
}

interface Mover {
  move: PartMove;
  way: number;
  /** So parts that move alike do not move together. */
  phase: number;
  home: THREE.Vector3;
  axis: THREE.Vector3;
  glow: number;
  group: THREE.Group;
  meshes: ReturnType<typeof addGlow>;
}

function animate(mover: Mover, { time, level, state }: FigureFrame): void {
  const { move, way, phase, home, group } = mover;
  const beat = Math.sin(time * 1.6 + phase);
  switch (move) {
    case "spin":
      group.setRotationFromAxisAngle(
        mover.axis,
        time * (state === "thinking" ? 1.8 : 0.5) * way,
      );
      break;
    case "sway":
      group.rotation.z = beat * 0.06 * way;
      break;
    case "bob":
      group.position.y = home.y + beat * 0.018;
      break;
    case "flap":
      group.rotation.z =
        (Math.max(0, Math.sin(time * 0.9)) ** 6 * Math.sin(time * 9) * 0.16 +
          level * 0.14) *
        way;
      break;
    case "pulse":
      group.scale.setScalar(1 + beat * 0.05);
      break;
    case "talk":
      group.scale.set(1 + level * 0.08, 1 + level * 0.55, 1 + level * 0.08);
      for (const mesh of mover.meshes) {
        mesh.material.uniforms.gain.value = mover.glow * (1 + level * 1.1);
      }
      break;
  }
}

/** Builds the figure a design describes. */
export function createMade(
  design: HologramDesign,
  shared: HologramUniforms,
): Figure {
  const object = new THREE.Group();
  const movers: Mover[] = [];
  const all = new THREE.Box3();
  const still = new Map<number, THREE.BufferGeometry[]>();

  const asked = design.parts.reduce(
    (sum, part) => sum + part.around * (part.mirror ? 2 : 1),
    0,
  );
  let left = MOST_COPIES;
  design.parts.forEach((part, index) => {
    const copies = placements(part).slice(0, left);
    left -= copies.length;
    if (copies.length === 0) return;
    const raw = solid(part, part.around > 4 || asked > MANY_COPIES);
    const shape = raw.index ? raw.toNonIndexed() : raw;
    if (shape !== raw) raw.dispose();
    shape.deleteAttribute("uv");
    for (const { matrix, way } of copies) {
      const copy = shape.clone().applyMatrix4(matrix);
      copy.computeBoundingBox();
      all.union(copy.boundingBox as THREE.Box3);
      if (!part.move) {
        still.set(part.glow, [...(still.get(part.glow) ?? []), copy]);
        continue;
      }
      const home = pivotOf(part.move, copy);
      copy.translate(-home.x, -home.y, -home.z);
      const group = new THREE.Group();
      group.position.copy(home);
      object.add(group);
      movers.push({
        move: part.move,
        way,
        phase: index * 1.3,
        home,
        axis: new THREE.Vector3(0, 1, 0).transformDirection(matrix),
        glow: part.glow,
        group,
        meshes: addGlow(group, copy, shared, { gain: part.glow }),
      });
    }
    shape.dispose();
  });
  // Everything that stands still is drawn together, one mesh per brightness.
  for (const [gain, pieces] of still) {
    addGlow(object, mergeGeometries(pieces), shared, { gain });
    for (const piece of pieces) piece.dispose();
  }

  const size = all.getSize(new THREE.Vector3());
  const middle = all.getCenter(new THREE.Vector3());
  const scale = Math.min(
    HEIGHT / size.y,
    WIDTH / Math.max(size.x, size.z * 0.9),
  );
  object.scale.setScalar(scale);
  // Low, wide figures float in the middle; everything else stands on the floor.
  const top = size.y * scale;
  const lift = Math.max(0, (HEIGHT - top) * 0.42);
  object.position.set(
    -middle.x * scale,
    FLOOR + lift - all.min.y * scale,
    -middle.z * scale,
  );
  return {
    object,
    tick(frame) {
      for (const mover of movers) animate(mover, frame);
    },
  };
}
