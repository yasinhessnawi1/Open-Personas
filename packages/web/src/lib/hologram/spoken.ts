/**
 * Spec HG0: a written reply, said at the pace of a voice.
 *
 * A model writes a reply in a second or two. A person who moves that fast looks
 * hurried, and what they feel is over before anybody has read it. So the figure
 * says the words in its own time: it starts with the first ones, takes a breath
 * between sentences, and shows a feeling with the sentence it belongs to.
 */
import type { AgentVisualState } from "@/lib/voice/voice-events";
import { feelingsIn } from "./feeling-emoji";
import type { Feeling } from "./human/feelings";

/** Letters a second: a calm voice. */
const PACE = 17;
/** The longest it goes on after the reply is complete, in seconds. It speeds up
 * a little for a long one, and then lets the rest be read. */
const LONGEST_S = 14;
const FASTEST = PACE * 1.5;
const BREATH_S = 0.35;
/** One feeling is seen before the next one comes, in seconds. */
const BETWEEN_S = 2.5;

const VOWEL = /[aeiouyæøåäöüàáâéèêëíìîóòôúùû]/i;
const LETTER = /[\p{L}\p{N}]/u;
const STOP = /[.!?…\n]/;

export interface Said {
  state: AgentVisualState;
  /** How open the mouth is, 0 to 1. */
  level: number;
  /** A feeling that comes now. */
  feeling: Feeling | null;
  /** Nothing more comes until something new is written. */
  isDone: boolean;
}

/** Where the sentence around `at` begins. */
function sentenceOf(text: string, at: number): number {
  // An emoji often stands behind the full stop of the sentence it is about.
  let i = at - 1;
  while (i >= 0 && !LETTER.test(text[i])) i--;
  while (i >= 0 && !STOP.test(text[i])) i--;
  return i + 1;
}

export function createSpoken() {
  let text = "";
  let streaming = false;
  /** The reply that stood there when this one was asked for, as after Retry. */
  let old = "";
  let isOldShown = false;
  /** What was on the page last, or `null` when it was just opened. */
  let shown: string | null = null;
  let place = 0;
  let felt = 0;
  let last: number | null = null;
  let feltAt = Number.NEGATIVE_INFINITY;
  let breathesUntil = 0;
  let endedAt: number | null = null;

  const restart = () => {
    text = "";
    place = 0;
    felt = 0;
    endedAt = null;
    breathesUntil = 0;
  };

  return {
    /** What is on the page now. */
    write(reply: string, isStreaming: boolean): void {
      const starts = isStreaming && !streaming;
      const isWriting = isStreaming || streaming;
      streaming = isStreaming;
      const page = shown;
      shown = reply;
      if (starts) {
        restart();
        // The first words can come together with the start.
        const isOld = page === null || reply === page;
        old = isOld ? reply : "";
        isOldShown = old !== "";
      }
      // Nobody writes: it was there when the chat was opened, or it is the same
      // reply read again from the server.
      if (!isWriting && text === "") return;
      if (reply === old && (isOldShown || !isStreaming)) {
        // Still the old one, or the old one put back.
        restart();
        return;
      }
      if (isOldShown && reply.startsWith(old)) {
        // The page came back in the middle of a reply: go on from there.
        place = old.length;
        felt = feelingsIn(old).length;
      }
      isOldShown = false;
      text = reply;
      place = Math.min(place, text.length);
    },

    /** Goes on to this moment, in seconds. */
    tick(now: number): Said {
      const delta = last === null ? 0 : Math.min(0.25, Math.max(0, now - last));
      last = now;
      if (streaming) endedAt = null;
      else if (text && endedAt === null) endedAt = now;

      if (endedAt !== null && now - endedAt > LONGEST_S) place = text.length;
      if (place < text.length && now >= breathesUntil) {
        const rest = (text.length - place) / LONGEST_S;
        const pace =
          endedAt === null ? PACE : Math.min(FASTEST, Math.max(PACE, rest));
        const from = Math.floor(place);
        place = Math.min(text.length, place + pace * delta);
        const passed = text.slice(from, Math.floor(place));
        if (STOP.test(passed)) breathesUntil = now + BREATH_S;
      }

      let feeling: Feeling | null = null;
      const all = feelingsIn(text);
      if (now - feltAt >= BETWEEN_S) {
        const due = all.slice(felt);
        for (const next of due) {
          if (place < sentenceOf(text, next.at)) break;
          feeling = next.feeling;
          felt += 1;
        }
        if (feeling) feltAt = now;
      }

      const speaks = place < text.length;
      const sign = speaks ? text[Math.floor(place)] : "";
      const isOpen = speaks && now >= breathesUntil && LETTER.test(sign);
      return {
        state: speaks ? "speaking" : streaming ? "thinking" : "listening",
        level: isOpen ? (VOWEL.test(sign) ? 0.75 : 0.3) : 0,
        feeling,
        isDone: !speaks && !streaming && felt >= all.length,
      };
    },
  };
}
