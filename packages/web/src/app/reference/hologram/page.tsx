/**
 * Spec HG0: every hologram figure, in every state, without signing in.
 *
 * What to look at: each figure is visible on a real graphics card (software
 * drawing hides mistakes in transparency), and the four are clearly different.
 */
import { HologramBoard } from "./board";

export default function HologramReference() {
  return <HologramBoard />;
}
