/**
 * How cloth looks close up: folds, ribs, seams, buttons and where it is cut.
 *
 * All of it is worked out per pixel from the place on the body before it moves
 * (`vRest`, metres), so edges stay sharp and nothing is downloaded for it.
 * `vSleeve` is 0 on the body, 1 at the elbow and 2 at the wrist.
 */
export const FABRICS = {
  round: 0,
  roll: 1,
  shirt: 2,
  hoodie: 3,
  legs: 4,
  shoes: 5,
  /** A collar or a hood on top of the cloth. */
  plain: 6,
} as const;
export type Fabric = keyof typeof FABRICS;

/** `tailor` says how high the cloth lies at a place (metres), how bright it is, and
 * whether there is cloth at all. */
export const FABRIC_GLSL = `
varying vec3 vRest, vView;
varying float vSleeve;
float hash(vec3 p) {
  p = fract(p * 0.3183099 + 0.1) * 17.0;
  return fract(p.x * p.y * p.z * (p.x + p.y + p.z));
}
float noise(vec3 x) {
  vec3 f = fract(x), i = round(x - f); // floor() is taken: one of our uniforms has that name
  f = f * f * (3.0 - 2.0 * f);
  vec2 o = vec2(0.0, 1.0);
  return mix(
    mix(mix(hash(i), hash(i + o.yxx), f.x), mix(hash(i + o.xyx), hash(i + o.yyx), f.x), f.y),
    mix(mix(hash(i + o.xxy), hash(i + o.yxy), f.x), mix(hash(i + o.xyy), hash(i + o.yyy), f.x), f.y), f.z);
}
/** Long soft ridges, 0 to 1. */
float fold(vec3 p) {
  p += (noise(p * 0.7 + 4.0) - 0.5) * 1.4;
  // Round on top: a sharp crease would show as a jagged line.
  float a = (noise(p) - 0.5) * 4.5, b = (noise(p * 1.9 + 7.0) - 0.5) * 4.5;
  return exp(-a * a) + 0.35 * exp(-b * b);
}
float bump(float x, float at, float wide) {
  float far = (x - at) / wide;
  return exp(-far * far);
}
/** A sewn line: 1 on it. */
float seam(float distance) {
  // Never thinner than the screen can show; then it is fainter instead.
  float wide = max(0.0026, fwidth(distance) * 1.6);
  return (1.0 - smoothstep(0.3 * wide, wide, abs(distance))) * min(1.0, 0.004 / wide);
}
/** Knitted ribs, which fade out before they are too fine for the screen. */
float ribs(float turns) {
  return (0.5 + 0.5 * sin(turns * 6.2832)) * (1.0 - smoothstep(0.15, 0.45, fwidth(turns)));
}
float sideOf(float x) { return x < 0.0 ? -1.0 : 1.0; }

void tailorTop(vec3 p, float s, inout float high, inout float ink, inout bool cut) {
  float x = abs(p.x), front = step(0.0, p.z), n = p.y + 0.23 * p.z, body = 1.0 - smoothstep(0.02, 0.14, s);
  float turn = atan(p.x, p.z - 0.01) / 6.2832;
  bool knit = FABRIC == 1 || FABRIC == 3;
  // Folds: from the armpits, across the waist, at the elbow and above the cuff.
  float soft = FABRIC == 2 ? 1.15 : FABRIC == 3 ? 1.25 : 1.0;
  // The same on both sides, without a kink in the middle.
  float wide = sqrt(p.x * p.x + 0.0016), other = p.x * 3.0;
  float pull = bump(x, 0.15, 0.06) * bump(p.y, 1.27, 0.09);
  high += soft * body * fold(vec3(wide * 9.0 + other, p.y * 14.0 - wide * 15.0, p.z * 8.0)) * (0.0035 + 0.008 * pull);
  high += soft * body * fold(vec3(p.x * 6.0, p.y * 24.0 + p.x * 5.0, p.z * 7.0)) * 0.009 * bump(p.y, 0.97, 0.085);
  float sleeve = smoothstep(0.1, 0.35, s);
  high += soft * sleeve * fold(vec3(s * 6.5 + p.z * 22.0, p.z * 14.0, sideOf(p.x) * 3.0))
    * (0.003 + 0.0045 * bump(s, 1.0, 0.25) + 0.004 * bump(s, 1.6, 0.16));
  // The seam where the sleeve is set in.
  float set = seam((s - 0.1) * 0.26) * step(1.2, p.y);
  high -= set * 0.0012; ink *= 1.0 - 0.3 * set;
  float hem = p.y - 0.915, cuff = 1.74 - s;
  if (knit) {
    float band = max((1.0 - smoothstep(-0.002, 0.002, hem)) * body,
      1.0 - smoothstep(-0.004, 0.004, cuff));
    float line = max(seam(hem) * body, seam(cuff * 0.24));
    float around = s > 0.3 ? p.z * 150.0 + p.y * 60.0 : turn * 150.0;
    high += band * ribs(around) * 0.0016 - line * 0.0025;
    ink *= (1.0 - 0.35 * line) * (1.0 - 0.18 * band);
    if (FABRIC == 1) high += (1.0 - band) * ribs(s > 0.3 ? around * 0.5 : turn * 96.0) * 0.0008;
  } else {
    float line = max(seam(p.y - 0.888) * body, FABRIC == 2 ? seam(cuff * 0.24) : 0.0);
    high -= line * 0.0012; ink *= 1.0 - 0.28 * line;
  }
  if (FABRIC == 0) {
    cut = n > 1.462 || s > 0.74;
    float neck = smoothstep(1.4445, 1.4465, n);
    high += neck * (0.0012 + ribs(turn * 120.0) * 0.001);
    ink *= 1.0 - 0.35 * seam(n - 1.4445);
    float end = seam((s - 0.68) * 0.26);
    high -= end * 0.0012; ink *= 1.0 - 0.3 * end;
    ink *= 1.0 + 0.7 * max(smoothstep(1.4585, 1.462, n), smoothstep(0.725, 0.74, s));
  }
  if (FABRIC == 1) {
    cut = n > 1.4995;
    float roll = smoothstep(1.462, 1.466, n);
    high += roll * ribs(turn * 70.0) * 0.0014;
    ink *= 1.0 - 0.45 * bump(n, 1.463, 0.0022);
    ink *= 1.0 + 0.5 * smoothstep(1.495, 1.4995, n);
  }
  if (FABRIC == 2) {
    float open = (n - 1.418) * 0.62;
    cut = n > 1.474 || (front > 0.5 && x < open);
    float placket = front * (1.0 - smoothstep(0.0135, 0.0155, x));
    high += placket * 0.0018;
    ink *= 1.0 - 0.32 * front * seam(x - 0.0148);
    ink *= 1.0 + 0.6 * front * (1.0 - smoothstep(0.0, 0.003, x - open)) * step(1.418, n);
    float place = (p.y - 0.915) / 0.083, near = (fract(place) - 0.5) * 0.083;
    float button = front * step(p.y, 1.42) * (1.0 - smoothstep(0.0045, 0.0062, length(vec2(p.x, near))));
    high += button * 0.0022; ink *= 1.0 + 1.1 * button;
    // A pocket on the chest, on the side of the heart.
    vec2 pocket = abs(vec2(p.x - 0.083, p.y - 1.245 + abs(p.x - 0.083) * -0.12)) - vec2(0.036, 0.044);
    float rim = front * seam(max(pocket.x, pocket.y)) * body;
    high -= rim * 0.0014; ink *= 1.0 - 0.34 * rim;
  }
  if (FABRIC == 3) {
    cut = n > 1.464;
    ink *= 1.0 + 0.5 * smoothstep(1.459, 1.464, n);
    // The pouch: straight at the top and the bottom, slanted where the hands go in.
    float slant = mix(0.128, 0.078, smoothstep(0.96, 1.075, p.y));
    float inside = max(x - slant, max(p.y - 1.085, 0.918 - p.y));
    float pouch = front * (1.0 - smoothstep(-0.002, 0.002, inside));
    high += pouch * 0.0035;
    ink *= 1.0 - 0.42 * front * seam(inside);
  }
}

void tailorLegs(vec3 p, inout float high, inout float ink) {
  float side = sideOf(p.x), t = clamp((0.87 - p.y) / 0.79, 0.0, 1.0);
  vec2 middle = vec2(side * (0.105 + 0.068 * t), 0.012 - 0.035 * smoothstep(0.3, 1.0, t));
  float turn = atan((p.x - middle.x) * side, p.z - middle.y);
  high += fold(vec3(p.x * 9.0 + side, p.y * 13.0 + p.z * 9.0, p.z * 9.0))
    * (0.002 + 0.0065 * bump(p.y, 0.47, 0.07) + 0.008 * bump(p.y, 0.10, 0.05) + 0.006 * bump(p.y, 0.80, 0.06));
  float outer = seam((turn - 1.62) * 0.08) * step(p.y, 0.80);
  float hem = seam(p.y - 0.066);
  // Pockets: a slanted line from the waist to the outside of the hip.
  float pocket = seam((p.x * side - 0.093 - (0.90 - p.y) * 0.62) * 0.85) * step(0.0, p.z) * step(0.79, p.y);
  float line = max(max(outer, hem), pocket);
  high -= line * 0.0014; ink *= 1.0 - 0.34 * line;
}

void tailorShoes(vec3 p, inout float high, inout float ink) {
  float side = sideOf(p.x);
  // Feet point a little outwards; this is a place on a foot that points ahead.
  vec2 q = mat2(0.978, side * 0.208, -side * 0.208, 0.978) * vec2(p.x - side * 0.178, p.z + 0.02);
  float sole = 1.0 - smoothstep(0.017, 0.019, p.y);
  ink *= mix(0.72, 1.5, sole) * (1.0 - 0.5 * seam(p.y - 0.019));
  high += sole * 0.003;
  float cap = seam((q.y - 0.105 + abs(q.x) * 0.3)) * (1.0 - sole);
  high -= cap * 0.0012; ink *= 1.0 - 0.35 * cap;
  float tongue = (1.0 - smoothstep(0.017, 0.020, abs(q.x))) * smoothstep(0.018, 0.026, q.y) * (1.0 - smoothstep(0.090, 0.098, q.y)) * step(0.04, p.y);
  float lace = smoothstep(0.25, 0.75, sin(q.y * 440.0) * 0.5 + 0.5) * tongue;
  high += lace * 0.0022; ink *= 1.0 + 0.85 * lace - 0.25 * tongue * (1.0 - lace);
}

/** The normal, tilted by the slope of the cloth on the screen. */
vec3 tailor(vec3 n, vec3 toEye, inout float ink) {
  if (dot(n, toEye) < 0.0) n = -n; // the inside of a sleeve or a collar
  float high = 0.0;
  bool cut = false;
  #if FABRIC < 4
  tailorTop(vRest, vSleeve, high, ink, cut);
  #elif FABRIC == 4
  tailorLegs(vRest, high, ink);
  #elif FABRIC == 5
  tailorShoes(vRest, high, ink);
  #else
  high += fold(vRest * vec3(16.0, 26.0, 16.0)) * 0.002;
  #endif
  vec3 dx = dFdx(vView), dy = dFdy(vView);
  vec3 a = cross(dy, n), b = cross(n, dx);
  float size = dot(dx, a);
  vec3 slope = sign(size) * (dFdx(high) * a + dFdy(high) * b);
  // Only now: the slope of a pixel needs its neighbours.
  if (cut) discard;
  // Seen exactly from the side there is no slope to tell.
  return abs(size) < 1e-12 ? n : normalize(abs(size) * n - slope * 1.25);
}`;
