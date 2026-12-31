import * as THREE from "three";
import { mergeVertices } from "three/examples/jsm/utils/BufferGeometryUtils.js";
import type { AgentVisualState } from "@/lib/voice/voice-events";
import type { Mood } from "./human/feelings";
import type { Gesture } from "./human/pose";
import { addGlow, type GlowOptions, type HologramUniforms } from "./material";
import type { Mouth } from "./mouth";

export interface FigureFrame {
  /** Seconds since the scene started. */
  time: number;
  /** Seconds since the last frame. */
  delta: number;
  /** How loud the persona is, 0 to 1. */
  level: number;
  state: AgentVisualState;
  /** The mouth of the sound playing now, when there is one to follow. */
  mouth?: Mouth;
  /** Where the other person looks from, in the scene. Without it the eyes stay
   * straight ahead. */
  viewer?: THREE.Vector3;
  mood?: Mood;
}

/** What a whole body can be asked to do. */
export interface Body {
  /** Where to go, in metres from the middle of the stage; `z` is nearer. */
  walkTo(x: number, z: number): void;
  act(gesture: Gesture): void;
  /** Where the face is now, in the scene. */
  face(): THREE.Vector3;
}

export interface Figure {
  object: THREE.Object3D;
  tick(frame: FigureFrame): void;
  /** Only for a person with a whole body. */
  body?: Body;
}

function part(
  parent: THREE.Object3D,
  geometry: THREE.BufferGeometry,
  [x, y, z]: [number, number, number],
  shared: HologramUniforms,
  options?: GlowOptions,
): THREE.Group {
  const group = new THREE.Group();
  group.position.set(x, y, z);
  addGlow(group, geometry, shared, options);
  parent.add(group);
  return group;
}

function roundedBox(
  width: number,
  height: number,
  depth: number,
  radius: number,
): THREE.BufferGeometry {
  const x = width / 2 - radius;
  const y = height / 2 - radius;
  const turn = Math.PI / 2;
  const outline = new THREE.Shape();
  outline.absarc(x, y, radius, 0, turn);
  outline.absarc(-x, y, radius, turn, 2 * turn);
  outline.absarc(-x, -y, radius, 2 * turn, 3 * turn);
  outline.absarc(x, -y, radius, 3 * turn, 4 * turn);
  const geometry = new THREE.ExtrudeGeometry(outline, {
    depth,
    bevelEnabled: true,
    bevelSize: 0.03,
    bevelThickness: 0.03,
    bevelSegments: 4,
    curveSegments: 10,
  });
  geometry.translate(0, 0, -depth / 2);
  return geometry;
}

export function createRobot(shared: HologramUniforms): Figure {
  const object = new THREE.Group();
  const head = new THREE.Group();
  object.add(head);
  part(head, roundedBox(0.62, 0.46, 0.42, 0.1), [0, 0.12, 0], shared);
  const eyes = [-0.15, 0.15].map((x) =>
    part(
      head,
      new THREE.SphereGeometry(0.068, 24, 18),
      [x, 0.17, 0.25],
      shared,
      { gain: 2.6 },
    ),
  );
  part(
    head,
    new THREE.CylinderGeometry(0.012, 0.012, 0.16, 10),
    [0, 0.46, 0],
    shared,
  );
  const tip = part(
    head,
    new THREE.SphereGeometry(0.035, 16, 12),
    [0, 0.56, 0],
    shared,
    { gain: 2.4 },
  );
  for (const x of [-0.37, 0.37]) {
    const ear = part(
      head,
      new THREE.CylinderGeometry(0.08, 0.08, 0.06, 24),
      [x, 0.13, 0],
      shared,
    );
    ear.rotation.z = Math.PI / 2;
  }
  const mouth = [-2, -1, 0, 1, 2].map((i) =>
    part(
      head,
      new THREE.BoxGeometry(0.034, 0.1, 0.02),
      [i * 0.055, -0.03, 0.26],
      shared,
      { gain: 2.4 },
    ),
  );
  part(
    object,
    new THREE.CylinderGeometry(0.09, 0.11, 0.14, 24),
    [0, -0.22, 0],
    shared,
  );
  part(object, roundedBox(0.86, 0.42, 0.34, 0.14), [0, -0.52, 0], shared);
  part(
    object,
    new THREE.TorusGeometry(0.075, 0.014, 10, 32),
    [0, -0.43, 0.22],
    shared,
    { gain: 2.2 },
  );
  return {
    object,
    tick({ time, level, state }) {
      mouth.forEach((bar, i) => {
        bar.scale.y =
          0.18 + level * (0.7 + 0.7 * Math.abs(Math.sin(time * 13 + i * 1.7)));
      });
      const open = time % 4.3 < 0.12 ? 0.1 : 1;
      for (const eye of eyes) eye.scale.y = open;
      tip.scale.setScalar(1 + 0.35 * Math.sin(time * 3));
      head.rotation.z =
        Math.sin(time * 0.7) * 0.03 + (state === "thinking" ? 0.12 : 0);
    },
  };
}

export function createOak(shared: HologramUniforms): Figure {
  const object = new THREE.Group();
  // The same tree every time: a seeded sequence, not Math.random.
  let seed = 7;
  const random = () => {
    seed = (seed * 16807) % 2147483647;
    return seed / 2147483647;
  };
  const tips: THREE.Vector3[] = [];
  const grow = (
    from: THREE.Vector3,
    direction: THREE.Vector3,
    length: number,
    radius: number,
    splits: number,
  ) => {
    const to = from.clone().addScaledVector(direction, length);
    const bend = from
      .clone()
      .lerp(to, 0.5)
      .add(
        new THREE.Vector3(
          (random() - 0.5) * length * 0.3,
          0,
          (random() - 0.5) * length * 0.3,
        ),
      );
    addGlow(
      object,
      new THREE.TubeGeometry(
        new THREE.QuadraticBezierCurve3(from, bend, to),
        6,
        radius,
        7,
      ),
      shared,
      { gain: 0.85 },
    );
    if (splits === 0) {
      tips.push(to);
      return;
    }
    const count = splits > 2 ? 4 : 3;
    for (let i = 0; i < count; i++) {
      const angle = (i / count) * 2 * Math.PI + random() * 1.2;
      const spread = 0.55 + random() * 0.35;
      const next = direction
        .clone()
        .multiplyScalar(0.75)
        .add(
          new THREE.Vector3(
            Math.cos(angle) * spread,
            0.12 + random() * 0.2,
            Math.sin(angle) * spread,
          ),
        )
        .normalize();
      grow(
        to,
        next,
        length * (0.62 + random() * 0.14),
        radius * 0.58,
        splits - 1,
      );
    }
  };
  grow(
    new THREE.Vector3(0, -0.72, 0),
    new THREE.Vector3(0, 1, 0),
    0.5,
    0.085,
    3,
  );
  for (let i = 0; i < 6; i++) {
    const x = Math.cos(i * 1.05);
    const z = Math.sin(i * 1.05);
    const root = new THREE.QuadraticBezierCurve3(
      new THREE.Vector3(0, -0.5, 0),
      new THREE.Vector3(x * 0.1, -0.62, z * 0.1),
      new THREE.Vector3(x * 0.3, -0.66, z * 0.3),
    );
    addGlow(object, new THREE.TubeGeometry(root, 6, 0.028, 7), shared, {
      gain: 0.85,
    });
  }

  const leaf = new THREE.OctahedronGeometry(0.02, 0);
  leaf.scale(1, 0.45, 1.5);
  const leafPosition = leaf.attributes.position;
  const leafNormal = leaf.attributes.normal;
  const positions: number[] = [];
  const normals: number[] = [];
  const turn = new THREE.Matrix4();
  const point = new THREE.Vector3();
  for (const tip of tips) {
    for (let n = 0; n < 16; n++) {
      turn.makeRotationFromEuler(
        new THREE.Euler(random() * 6, random() * 6, random() * 6),
      );
      const x = tip.x + (random() - 0.5) * 0.26;
      const y = tip.y + (random() - 0.4) * 0.2;
      const z = tip.z + (random() - 0.5) * 0.26;
      for (let k = 0; k < leafPosition.count; k++) {
        point.fromBufferAttribute(leafPosition, k).applyMatrix4(turn);
        positions.push(point.x + x, point.y + y, point.z + z);
        point.fromBufferAttribute(leafNormal, k).applyMatrix4(turn);
        normals.push(point.x, point.y, point.z);
      }
    }
  }
  leaf.dispose();
  const leaves = new THREE.BufferGeometry();
  leaves.setAttribute(
    "position",
    new THREE.Float32BufferAttribute(positions, 3),
  );
  leaves.setAttribute("normal", new THREE.Float32BufferAttribute(normals, 3));
  const crown = addGlow(object, leaves, shared, { gain: 1.1, sway: 1 });
  object.position.y = 0.06;
  object.scale.setScalar(0.95);
  return {
    object,
    tick({ level }) {
      for (const mesh of crown) {
        mesh.scale.set(1 + level * 0.07, 1 + level * 0.05, 1 + level * 0.07);
        mesh.material.uniforms.gain.value = 1.05 + level * 1.1;
      }
    },
  };
}

export function createStar(shared: HologramUniforms): Figure {
  const object = new THREE.Group();
  // Shared vertices: less work per frame, and a smooth surface.
  const facets = new THREE.IcosahedronGeometry(0.3, 24);
  facets.deleteAttribute("uv");
  facets.deleteAttribute("normal");
  const core = mergeVertices(facets);
  core.computeVertexNormals();
  facets.dispose();
  const position = core.attributes.position as THREE.BufferAttribute;
  const rest = position.array.slice();
  addGlow(object, core, shared, { gain: 1.25 });
  const rings = [
    { radius: 0.46, tilt: 0.25 },
    { radius: 0.58, tilt: -0.35 },
    { radius: 0.7, tilt: 0.575 },
  ].map(({ radius, tilt }) => {
    const ring = part(
      object,
      new THREE.TorusGeometry(radius, 0.0055, 8, 120),
      [0, 0, 0],
      shared,
      { gain: 2 },
    );
    ring.rotation.x = Math.PI / 2 + tilt;
    part(
      ring,
      new THREE.SphereGeometry(0.024, 14, 10),
      [radius, 0, 0],
      shared,
      { gain: 2.6 },
    );
    return ring;
  });
  object.position.y = 0.02;
  return {
    object,
    tick({ time, level, state }) {
      for (let i = 0; i < position.count; i++) {
        const x = rest[i * 3];
        const y = rest[i * 3 + 1];
        const z = rest[i * 3 + 2];
        const swell =
          1 +
          (0.05 + level * 0.22) *
            (Math.sin(x * 13 + time * 1.7) * Math.sin(y * 12 - time * 1.3) +
              0.5 * Math.sin(z * 21 + time * 3.1));
        position.setXYZ(i, x * swell, y * swell, z * swell);
      }
      position.needsUpdate = true;
      core.computeVertexNormals();
      const speed = state === "thinking" ? 1.5 : 0.35;
      rings.forEach((ring, i) => {
        ring.rotation.z = time * speed * (i % 2 ? -1 : 1) + i;
      });
    },
  };
}
