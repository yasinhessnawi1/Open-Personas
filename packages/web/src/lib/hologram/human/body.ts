import * as THREE from "three";
import type { HologramLook } from "../look";
import { addGlow, type HologramUniforms } from "../material";
import type { Body, Figure, FigureFrame } from "../shapes";
import { dress } from "./dress";
import type { Fabric } from "./fabric";
import { type Bearing, CALM } from "./feelings";
import { createHead, PIVOT } from "./human";
import { untilAborted } from "./packed";
import {
  type Arm,
  type Gesture,
  gesture,
  type Pose,
  REST,
  STRIDE,
  toward,
  walk,
} from "./pose";
import { Bones, loadBody, type Side } from "./skeleton";

/** From metres to the stage, where a person of 1.7 m just fits. */
const SCALE = 0.92;
const FLOOR = -0.8;
/** The same for head and shoulders, which fill the picture. */
const BUST_SCALE = 2.7;
const BUST_BASE = -0.6;
/** Metres per second: a stroll. */
const WALK_SPEED = 0.62;
/** From the top of the neck to the middle of the face. */
const FACE = 0.13;
/** Further round than this, it is easier to step backwards. */
const BACKWARDS = 2.2;

/** Walks to a goal: where the body is, which way it faces, how far a step is. */
function walker() {
  const goal = new THREE.Vector2();
  const place = new THREE.Vector2();
  let going = 0;
  let phase = 0;
  let yaw = 0;
  return {
    goal,
    step(delta: number) {
      const left = goal.clone().sub(place);
      const far = left.length();
      const pace = far > 0.04 ? Math.min(1, far * 2.5) : 0;
      going += (pace - going) * Math.min(1, delta * 4);
      const step = Math.min(far, WALK_SPEED * going * delta);
      const facing = far > 0.06 ? Math.atan2(left.x, left.y) : 0;
      if (far > 1e-4) place.add(left.multiplyScalar(step / far));
      // Straight back it steps backwards, so the face stays in view.
      const back = Math.abs(facing) > BACKWARDS;
      const want = back ? facing - Math.sign(facing) * Math.PI : facing;
      yaw += (want - yaw) * Math.min(1, delta * 4);
      phase += (step / STRIDE) * Math.PI * 2 * (back ? -1 : 1);
      return { place, yaw, phase, going };
    },
  };
}

/** The whole pose wanted now: the walk under it, a gesture over it. */
function wantedPose(
  { time, level, state }: FigureFrame,
  { phase, going }: { phase: number; going: number },
  doing: Partial<Pose>,
  { lean, tilt, side, open }: Bearing,
): Pose {
  const { swing, ...legs } = walk(phase, Math.min(1, going * 1.15));
  const elbow = 0.2 + going * 0.2;
  // Hanging arms: open is out and back, closed is in and to the front.
  const hanging = (arm: Arm, swing: number): Arm => ({
    ...arm,
    out: arm.out + open * 0.05,
    forward: 0.03 + swing - open * 0.07,
    turn: arm.turn - open * 0.28,
    elbow,
  });
  return {
    ...legs,
    right: hanging(REST.right, -swing),
    left: hanging(REST.left, swing),
    ...doing,
    tilt: (doing.tilt ?? 0) + tilt + side * 0.15,
    twist: legs.twist + Math.sin(time * 0.4) * 0.03,
    weight: Math.sin(time * 0.31) * (1 - going),
    lean:
      legs.lean +
      (doing.lean ?? 0) +
      (state === "speaking" ? level * 0.04 : 0) +
      lean,
  };
}

function applyPose(bones: Bones, pose: Pose, breath: number) {
  const { bone, at } = bones;
  const { lean, twist, tilt, weight } = pose;
  const roll = weight * 0.035;
  bones.arm("right", pose.right);
  bones.arm("left", pose.left);
  bones.leg("right", pose.rightLeg, roll + 0.065);
  bones.leg("left", pose.leftLeg, roll - 0.065);
  bone.hips.rotation.set(0, -twist * 0.6, -roll * 0.6);
  bone.hips.position.x = at.hips.x + weight * 0.028;
  bone.spine_1.rotation.set(lean * 0.4, twist * 0.5, tilt * 0.5);
  bone.spine_2.rotation.set(
    lean * 0.3 + breath,
    twist * 0.5,
    tilt * 0.5 + roll,
  );
  bone.spine_3.rotation.set(lean * 0.3 - breath, twist * 0.4, 0);
}

/** Opens or closes the chest, and raises the shoulders, over a pose. */
function applyBearing(
  { bone }: Bones,
  shoulders: Record<Side, THREE.Vector3>,
  { open, lift }: Bearing,
) {
  bone.spine_3.rotation.x -= open * 0.05;
  for (const side of ["right", "left"] as const) {
    const { x, y, z } = shoulders[side];
    bone[`${side}_arm`].position.set(x, y + lift, z - open * 0.01);
  }
}

/** A person from head to shoes, who stands, walks and makes gestures. */
export async function createWhole(
  look: HologramLook,
  shared: HologramUniforms,
  signal: AbortSignal,
  detail = 1,
  /** Only head and shoulders are looked at: nearer, and it stays in its place. */
  bust = false,
): Promise<Figure & { body: Body }> {
  const [model, head] = await Promise.all([
    untilAborted(loadBody(), signal),
    createHead(look, shared, signal, detail),
  ]);
  const bones = new Bones(model);
  const { bone, at } = bones;
  const person = new THREE.Group();
  person.add(bones.root);
  const { skeleton } = bones;
  const wear = (name: string, gain: number, fabric?: Fabric) =>
    addGlow(person, model.parts[name], shared, { gain, fabric, skeleton });
  const bare = (name: string) =>
    addGlow(person, model.parts[name], shared, { tone: "skin", skeleton });
  addGlow(person, dress(model.parts.top, look.top), shared, {
    gain: 0.78,
    fabric: look.top,
    skeleton,
  });
  if (!bust) {
    wear("legs", 0.56, "legs");
    wear("shoes", 0.8, "shoes");
    bare("hands");
  }
  if (look.top === "round") bare("arms");
  if (look.top in model.parts) wear(look.top, 0.9, "plain");
  head.object.position
    .copy(model.shift)
    .add(new THREE.Vector3(0, PIVOT, 0))
    .sub(at.neck);
  bone.neck.add(head.object);
  const wider = (look.shoulders - 1) * 0.16;
  bone.right_arm.position.x -= wider;
  bone.left_arm.position.x += wider;
  const shoulders = {
    right: bone.right_arm.position.clone(),
    left: bone.left_arm.position.clone(),
  };

  const object = new THREE.Group();
  object.add(person);
  const scale = bust ? BUST_SCALE : SCALE;
  object.scale.setScalar(scale);
  object.position.y = bust ? BUST_BASE - model.shift.y * BUST_SCALE : FLOOR;
  if (!bust) {
    // Nothing fades out above the floor, and the lines are finer from afar.
    shared.floor.value.set(FLOOR - 0.2, FLOOR - 0.1);
    shared.fine.value = 2.4;
  }

  const feet = walker();
  const ankle = Math.min(at.right_foot.y, at.left_foot.y);
  const place = new THREE.Vector3();
  const heightOf = (name: string) =>
    person.worldToLocal(bone[name].getWorldPosition(place)).y;
  let pose: Pose = REST;
  let doing: Gesture = "none";
  let since = 0;
  return {
    object,
    body: {
      walkTo: (x, z) => {
        feet.goal.set(x, z);
      },
      act(next) {
        if (next !== doing) since = 0;
        doing = next;
      },
      face: () =>
        head.object
          .getWorldPosition(new THREE.Vector3())
          .add(new THREE.Vector3(0, FACE * scale, 0)),
    },
    tick(frame) {
      const { time, delta, mood } = frame;
      const bearing = mood?.bearing ?? CALM;
      since += delta;
      const steps = feet.step(delta);
      const wanted = wantedPose(frame, steps, gesture(doing, since), bearing);
      // The legs follow the steps exactly, or the feet would slide.
      if (bust) wanted.weight = 0;
      const { rightLeg, leftLeg } = wanted;
      const share = Math.min(1, delta * 7);
      pose = { ...toward(pose, wanted, share), rightLeg, leftLeg };
      const breath = Math.sin((mood?.clock ?? time) * 1.5) * 0.012;
      applyPose(bones, pose, breath);
      applyBearing(bones, shoulders, bearing);
      head.tick(frame);
      head.object.rotation.x -= pose.lean * 0.5;
      head.object.rotation.y -= pose.twist * 0.7;
      person.position.set(steps.place.x, 0, steps.place.y);
      person.rotation.y = steps.yaw;
      // The lower foot stands on the floor.
      bone.hips.position.y = at.hips.y;
      object.updateWorldMatrix(true, true);
      const low = Math.min(heightOf("right_foot"), heightOf("left_foot"));
      bone.hips.position.y += ankle - low;
      object.updateWorldMatrix(false, true);
    },
  };
}

/** Head and shoulders of the same person, who stays in place. */
export async function createBust(
  ...[look, shared, signal, detail]: Parameters<typeof createWhole>
): Promise<Figure> {
  const { object, tick } = await createWhole(
    look,
    shared,
    signal,
    detail,
    true,
  );
  return { object, tick };
}

/** The head in the same place, for when the body does not load. */
export async function createHeadAlone(
  ...[look, shared, signal, detail]: Parameters<typeof createWhole>
): Promise<Figure> {
  const head = await createHead(look, shared, signal, detail);
  head.object.position.y = PIVOT;
  const object = new THREE.Group();
  object.add(head.object);
  object.scale.setScalar(BUST_SCALE);
  object.position.y = BUST_BASE;
  return { object, tick: head.tick };
}
