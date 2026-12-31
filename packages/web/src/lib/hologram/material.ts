import * as THREE from "three";
import type { HologramColors, Tone } from "./colors";
import { FABRIC_GLSL, FABRICS, type Fabric } from "./human/fabric";

/** Values every material of one scene shares, updated once per frame. */
export interface HologramUniforms {
  [name: string]: THREE.IUniform;
  time: THREE.IUniform<number>;
  tint: THREE.IUniform<THREE.Color>;
  edge: THREE.IUniform<THREE.Color>;
  skinTint: THREE.IUniform<THREE.Color>;
  skinEdge: THREE.IUniform<THREE.Color>;
  hairTint: THREE.IUniform<THREE.Color>;
  hairEdge: THREE.IUniform<THREE.Color>;
  level: THREE.IUniform<number>;
  glitch: THREE.IUniform<number>;
  /** How much of the figure has been drawn, from the floor up, 0 to 1. */
  reveal: THREE.IUniform<number>;
  /** How close together the scan lines are; more for a figure seen from afar. */
  fine: THREE.IUniform<number>;
  /** The heights between which the light fades out at the bottom. */
  floor: THREE.IUniform<THREE.Vector2>;
}

export function createUniforms(colors: HologramColors): HologramUniforms {
  // As they are: the shader writes them to the screen without another step.
  const color = (rgb: readonly [number, number, number]) => ({
    value: new THREE.Color().setRGB(...rgb, THREE.LinearSRGBColorSpace),
  });
  return {
    time: { value: 0 },
    // Clothes, objects and the stage; skin and hair have lights of their own.
    tint: color(colors.cloth.tint),
    edge: color(colors.cloth.edge),
    skinTint: color(colors.skin.tint),
    skinEdge: color(colors.skin.edge),
    hairTint: color(colors.hair.tint),
    hairEdge: color(colors.hair.edge),
    level: { value: 0 },
    glitch: { value: 0 },
    reveal: { value: 1 },
    fine: { value: 1 },
    floor: { value: new THREE.Vector2(-0.7, -0.36) },
  };
}

const VERTEX = `#include <morphtarget_pars_vertex>
#include <skinning_pars_vertex>
uniform float time, glitch, sway;
#ifdef SHADED
attribute float shade;
#endif
#ifdef RIBBON
attribute vec3 along, strand;
#endif
varying vec3 vNormalView, vToEye, vNormalObject;
varying float vHeight, vShade, vAlong;
#ifdef FABRIC
attribute float sleeve;
varying vec3 vRest, vView;
varying float vSleeve;
#endif
invariant gl_Position;
void main() {
  vec3 transformed = position;
  #include <morphtarget_vertex>
  vec3 objectNormal = normal;
  #include <skinbase_vertex>
  #include <skinnormal_vertex>
  #include <skinning_vertex>
  vec4 world = modelMatrix * vec4(transformed, 1.0);
  vHeight = world.y;
  vShade = 1.0; vAlong = 0.0;
  #ifdef SHADED
  vShade = shade;
  #endif
  #ifdef RIBBON
  // A flat thread, turned to the camera: strand is half its width, how far along
  // it this is, and how bright it is.
  vec3 thread = normalize(mat3(modelMatrix) * along + vec3(0.0, 1e-5, 0.0));
  world.xyz += normalize(cross(thread, normalize(cameraPosition - world.xyz)))
    * strand.x * length(modelMatrix[0].xyz);
  vAlong = strand.y; vShade = strand.z;
  vNormalObject = vec3(0.0, 1.0, 0.0);
  #else
  vNormalObject = normalize(objectNormal);
  #endif
  world.x += glitch * 0.022 * step(0.93, sin(world.y * 23.0 + time * 31.0))
    + sway * sin(time * 1.1 + world.y * 3.0 + world.x * 2.0) * 0.018 * (world.y + 0.6);
  vec4 view = viewMatrix * world;
  #ifdef RIBBON
  vNormalView = (viewMatrix * vec4(thread, 0.0)).xyz;
  #else
  vNormalView = normalize(normalMatrix * objectNormal);
  #endif
  vToEye = normalize(-view.xyz);
  #ifdef FABRIC
  vRest = position; vView = view.xyz; vSleeve = sleeve * 2.0;
  #endif
  gl_Position = projectionMatrix * view;
}`;

// Alpha is the brightness, never zero where there is light: with zero alpha a
// real graphics card shows nothing at all, while software drawing looks right.
const FRAGMENT = `uniform float time, level, gain, glitch, iris, reveal, fine;
uniform vec2 floor;
uniform vec3 tint, edge;
varying vec3 vNormalView, vToEye, vNormalObject;
varying float vHeight, vShade, vAlong;
#ifdef FABRIC
${FABRIC_GLSL}
#endif
void main() {
  float above = vHeight - mix(-0.85, 1.0, reveal);
  if (reveal < 1.0 && above > 0.0) discard;
  vec3 n = normalize(vNormalView);
  float ink = 1.0;
  #ifdef FABRIC
  n = tailor(n, normalize(vToEye), ink);
  #endif
  vec3 sun = normalize(vec3(-0.45, 0.6, 0.65));
  float scan = 0.88 + 0.12 * sin(vHeight * 210.0 * fine - time * 2.5);
  float band = 1.0 - smoothstep(0.0, 0.06, abs(fract(vHeight * 0.35 - time * 0.11) - 0.5) * 2.0);
  #ifdef RIBBON
  // Light on a thread: brightest where it lies across the light.
  float lies = dot(n, normalize(sun + normalize(vToEye)));
  float shine = pow(max(0.0, 1.0 - lies * lies), 14.0);
  float rim = shine * 0.7;
  float strength = (0.15 + 0.2 * vAlong + shine * 0.62 + band * 0.12) * vShade * scan * gain;
  #else
  float rim = pow(clamp(1.0 - abs(dot(n, normalize(vToEye))), 0.0, 1.0), 2.2);
  float light = max(dot(n, sun), 0.0);
  float strength = (rim * 1.05 + light * 0.62 + 0.09 + band * 0.12)
    * ink * scan * gain * vShade * (1.0 + level * 0.3 - glitch * 0.25);
  #endif
  float front = normalize(vNormalObject).z;
  strength *= 1.0 - iris * (0.3 * smoothstep(0.93, 0.95, front) + 0.6 * smoothstep(0.975, 0.985, front));
  strength *= smoothstep(floor.x, floor.y, vHeight);
  if (reveal < 1.0) strength += 1.6 * smoothstep(-0.05, 0.0, above);
  vec3 c = clamp(mix(tint, edge, clamp(rim * 0.75 + band * 0.2, 0.0, 1.0)) * strength, 0.0, 1.0);
  gl_FragColor = vec4(c, max(c.r, max(c.g, c.b)));
}`;

export interface GlowOptions {
  /** Whose light it is; clothes and objects have the identity colour. */
  tone?: Tone;
  gain?: number;
  /** How much the part moves in the wind. */
  sway?: number;
  /** Draws an iris and a pupil on the front of the shape. */
  iris?: boolean;
  /** The geometry says how bright each point is (`shade`). */
  shaded?: boolean;
  /** The geometry is threads of hair (`along` and `strand`). */
  ribbon?: boolean;
  /** Draws the folds and seams of this cloth. */
  fabric?: Fabric;
  /** The bones that move the geometry (`skinIndex` and `skinWeight`). */
  skeleton?: THREE.Skeleton;
}

/** A glowing part: one pass writes depth, so far sides do not shine through,
 * and one adds light. */
export function addGlow(
  parent: THREE.Object3D,
  geometry: THREE.BufferGeometry,
  shared: HologramUniforms,
  {
    tone = "cloth",
    gain = 1,
    sway = 0,
    iris = false,
    shaded = false,
    ribbon = false,
    skeleton,
    fabric,
  }: GlowOptions = {},
): THREE.Mesh<THREE.BufferGeometry, THREE.ShaderMaterial>[] {
  const uniforms = {
    ...shared,
    ...(tone === "skin" && { tint: shared.skinTint, edge: shared.skinEdge }),
    ...(tone === "hair" && { tint: shared.hairTint, edge: shared.hairEdge }),
    gain: { value: gain },
    sway: { value: sway },
    iris: { value: iris ? 1 : 0 },
  };
  const program = {
    uniforms,
    defines: {
      ...(shaded && { SHADED: 1 }),
      ...(ribbon && { RIBBON: 1 }),
      ...(fabric && { FABRIC: FABRICS[fabric] }),
    },
    vertexShader: VERTEX,
    fragmentShader: FRAGMENT,
    side: THREE.DoubleSide,
  };
  const passes = [
    new THREE.ShaderMaterial({ ...program, colorWrite: false }),
    new THREE.ShaderMaterial({
      ...program,
      transparent: true,
      depthWrite: false,
      blending: THREE.CustomBlending,
      blendSrc: THREE.OneFactor,
      blendDst: THREE.OneFactor,
    }),
  ];
  return passes.map((material, order) => {
    const mesh = skeleton
      ? new THREE.SkinnedMesh(geometry, material)
      : new THREE.Mesh(geometry, material);
    if (skeleton && mesh instanceof THREE.SkinnedMesh) {
      mesh.bind(skeleton, new THREE.Matrix4());
    }
    mesh.renderOrder = order;
    mesh.frustumCulled = false;
    parent.add(mesh);
    return mesh;
  });
}
