import * as THREE from "three";
import type { HologramUniforms } from "./material";

/** The height the figure stands on. */
const FLOOR = -0.74;
const MOTES = 90;

/** Adds light, and writes alpha with it: see the note in material.ts. */
const LIGHT = {
  transparent: true,
  depthWrite: false,
  blending: THREE.CustomBlending,
  blendSrc: THREE.OneFactor,
  blendDst: THREE.OneFactor,
} as const;

const OUT = `float a = clamp(strength, 0.0, 1.0);
  gl_FragColor = vec4(tint * a, a * 0.8);`;

/** The projector a figure stands on: rings, a beam and dust in its light. */
export function createStage(shared: HologramUniforms): {
  object: THREE.Group;
  tick(time: number): void;
  /** Room for a person who walks about. */
  stretch(): void;
} {
  const object = new THREE.Group();
  const disc = new THREE.Mesh(
    new THREE.PlaneGeometry(1.9, 1.9),
    new THREE.ShaderMaterial({
      ...LIGHT,
      uniforms: shared,
      side: THREE.DoubleSide,
      vertexShader: `varying vec2 p;
void main() { p = position.xy; gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0); }`,
      // Rings by distance, a ring of ticks that turns, and one that runs out
      // from the middle with the voice.
      fragmentShader: `uniform float time, level; uniform vec3 tint; varying vec2 p;
float line(float r, float at, float w) { return 1.0 - smoothstep(0.0, w, abs(r - at)); }
void main() {
  float r = length(p), angle = atan(p.y, p.x) + time * 0.15;
  float ticks = step(0.55, fract(angle * 11.459)) * line(r, 0.7, 0.022);
  float wave = fract(time * 0.9);
  float strength = line(r, 0.5, 0.008) * 0.9 + line(r, 0.62, 0.005) * 0.5 + ticks * 0.45
    + 0.3 * exp(-r * r * 9.0) + level * line(r, 0.2 + wave * 0.65, 0.03) * (1.0 - wave);
  strength *= 1.0 - smoothstep(0.8, 0.93, r);
  ${OUT}
}`,
    }),
  );
  disc.rotation.x = -Math.PI / 2;
  disc.position.y = FLOOR;

  const beam = new THREE.Mesh(
    new THREE.CylinderGeometry(0.78, 0.46, 1.5, 48, 1, true),
    new THREE.ShaderMaterial({
      ...LIGHT,
      uniforms: shared,
      // Only the far half: the near one drew its edge across the figure.
      side: THREE.BackSide,
      vertexShader: `varying float h; varying float facing;
void main() { h = uv.y; vec4 v = modelViewMatrix * vec4(position, 1.0);
  facing = abs(dot(normalize(normalMatrix * normal), normalize(v.xyz))); gl_Position = projectionMatrix * v; }`,
      fragmentShader: `uniform float level; uniform vec3 tint; varying float h; varying float facing;
void main() {
  float strength = pow(1.0 - h, 2.2) * (0.22 + level * 0.18) * smoothstep(0.0, 0.5, facing);
  ${OUT}
}`,
    }),
  );
  beam.position.y = FLOOR + 0.75;

  const place = new Float32Array(MOTES * 3);
  for (let i = 0; i < MOTES; i++) {
    // Spread evenly without chance, so a still picture is the same every time.
    const angle = i * 2.39996;
    const radius = 0.25 + 0.5 * Math.sqrt(((i * 7) % MOTES) / MOTES);
    place.set(
      [Math.cos(angle) * radius, i / MOTES, Math.sin(angle) * radius],
      i * 3,
    );
  }
  const dust = new THREE.BufferGeometry();
  dust.setAttribute("position", new THREE.BufferAttribute(place, 3));
  const motes = new THREE.Points(
    dust,
    new THREE.ShaderMaterial({
      ...LIGHT,
      uniforms: { ...shared, scale: { value: 1 } },
      vertexShader: `uniform float time, scale; varying float life;
void main() {
  life = fract(position.y + time * (0.02 + 0.03 * fract(position.y * 37.0)));
  vec4 v = modelViewMatrix * vec4(position.x, ${FLOOR.toFixed(2)} + life * 1.6, position.z, 1.0);
  gl_PointSize = scale * (1.2 + 1.8 * fract(position.y * 91.0));
  gl_Position = projectionMatrix * v;
}`,
      fragmentShader: `uniform vec3 tint; varying float life;
void main() {
  float strength = (1.0 - smoothstep(0.2, 0.5, length(gl_PointCoord - 0.5))) * sin(life * 3.14159) * 0.55;
  ${OUT}
}`,
    }),
  );
  motes.frustumCulled = false;
  object.add(disc, beam, motes);
  return {
    object,
    stretch() {
      object.scale.set(1.25, 1, 1.25);
      object.position.y = -0.06;
    },
    tick(time) {
      motes.rotation.y = time * 0.05;
      motes.material.uniforms.scale.value = Math.min(
        window.devicePixelRatio,
        2,
      );
    },
  };
}
