import * as THREE from "three";
import { addGlow, type HologramUniforms } from "./material";
import type { Mouth } from "./mouth";
import type { Figure } from "./shapes";

const FILE = "/holograms/person.bin";

type Slice = [offset: number, bytes: number];
interface PersonPart {
  name: string;
  gain: number;
  position: Slice;
  normal: Slice;
  index: Slice;
  morphs: { name: string; scale: number; delta: Slice }[];
}

/** The parts of a `person.bin` (format: public/holograms/README.md). */
export function readPerson(file: ArrayBuffer): {
  parts: PersonPart[];
  bytes: (slice: Slice) => ArrayBuffer;
} {
  const length = new DataView(file).getUint32(0, true);
  const header = new TextDecoder().decode(new Uint8Array(file, 4, length));
  return {
    parts: JSON.parse(header) as PersonPart[],
    bytes: ([offset, size]) =>
      file.slice(4 + length + offset, 4 + length + offset + size),
  };
}

/** What the face does this frame, by face shape name. */
function expression(
  time: number,
  level: number,
  state: string,
  mouth: Mouth | undefined,
): Record<string, number> {
  const sinceBlink = time % 4.1;
  const blink = sinceBlink < 0.16 ? Math.sin((sinceBlink / 0.16) * Math.PI) : 0;
  const smile = state === "listening" ? 0.28 : 0.14;
  return {
    // Without a sound to follow, the mouth opens and rounds with the loudness.
    viseme_aa: (mouth?.open ?? level) * 0.7,
    viseme_O: mouth
      ? Math.max(0, -mouth.wide) * 0.7
      : level * 0.25 * (1 + Math.sin(time * 9)),
    jawOpen: (mouth?.open ?? level) * 0.12,
    eyeBlinkLeft: blink,
    eyeBlinkRight: blink,
    mouthSmileLeft: smile,
    mouthSmileRight: smile,
    browInnerUp: state === "thinking" ? 0.55 : level * 0.2,
  };
}

export async function loadPerson(
  shared: HologramUniforms,
  signal: AbortSignal,
): Promise<Figure> {
  const response = await fetch(FILE, { signal });
  if (!response.ok) throw new Error(`hologram figure: ${response.status}`);
  const { parts, bytes } = readPerson(await response.arrayBuffer());
  const object = new THREE.Group();
  const meshes: { influences: number[]; names: string[] }[] = [];
  for (const { name, gain, position, normal, index, morphs } of parts) {
    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute(
      "position",
      new THREE.BufferAttribute(
        Float32Array.from(
          new Int16Array(bytes(position)),
          (v) => (v / 32767) * 2,
        ),
        3,
      ),
    );
    geometry.setAttribute(
      "normal",
      new THREE.BufferAttribute(
        Float32Array.from(new Int8Array(bytes(normal)), (v) => v / 127),
        3,
      ),
    );
    geometry.setIndex(
      new THREE.BufferAttribute(new Uint16Array(bytes(index)), 1),
    );
    if (morphs.length > 0) {
      geometry.morphTargetsRelative = true;
      geometry.morphAttributes.position = morphs.map(
        ({ scale, delta }) =>
          new THREE.BufferAttribute(
            Float32Array.from(
              new Int8Array(bytes(delta)),
              (v) => (v / 127) * scale,
            ),
            3,
          ),
      );
    }
    for (const mesh of addGlow(object, geometry, shared, {
      gain,
      iris: name === "eyes",
    })) {
      mesh.updateMorphTargets();
      if (mesh.morphTargetInfluences) {
        meshes.push({
          influences: mesh.morphTargetInfluences,
          names: morphs.map((morph) => morph.name),
        });
      }
    }
  }
  object.scale.setScalar(1.32);
  object.position.y = 0.13;
  const current: Record<string, number> = {};
  return {
    object,
    tick({ time, delta, level, state, mouth }) {
      for (const [name, target] of Object.entries(
        expression(time, level, state, mouth),
      )) {
        const speed = name.startsWith("eye") ? 40 : 16;
        const from = current[name] ?? 0;
        current[name] = from + (target - from) * Math.min(1, delta * speed);
      }
      for (const { influences, names } of meshes) {
        names.forEach((name, i) => {
          influences[i] = current[name] ?? 0;
        });
      }
      object.rotation.x = Math.sin(time * 0.8) * 0.012 + level * 0.018;
      object.rotation.z =
        (state === "thinking" ? 0.05 : 0) + Math.sin(time * 0.5) * 0.012;
    },
  };
}
