/**
 * Spec HG0, section 15: the feelings a persona wrote into a chat. While it
 * writes, the server turns each feeling mark into one emoji
 * (`FEELING_TAGS` in persona_runtime/emotional/vocabulary.py); this reads them
 * back. A test fails when the two lists differ.
 */
import type { Feeling } from "./human/feelings";

export const FEELING_OF_EMOJI: Readonly<Record<string, Feeling>> = {
  "😊": "joy", // happy
  "😄": "joy", // joyful
  "😁": "joy", // delighted
  "😆": "joy", // amused
  "😜": "joy", // playful
  "🤩": "joy", // excited
  "🤗": "warmth", // warm
  "🙏": "warmth", // grateful
  "☺️": "warmth", // fond
  "🥰": "warmth", // affectionate
  "🙂": "warmth", // pleased
  "🤞": "warmth", // hopeful
  "🙌": "warmth", // encouraging
  "😌": "pride", // proud_of_you
  "👏": "pride", // impressed
  "🤔": "curiosity", // curious
  "✨": "curiosity", // eager
  "🧐": "curiosity", // intrigued
  "💪": "care", // supportive
  "🫂": "care", // sympathetic
  "🤝": "care", // reassuring
  "😟": "worry", // concerned
  "😰": "worry", // worried
  "😢": "sadness", // sad
  "😔": "sadness", // wistful
  "😮": "surprise", // surprised
  "😲": "surprise", // amazed
  "💭": "thoughtful", // thoughtful
};
/** Asks for the coloured picture of a sign. Text can lose it on its way. */
const COLOURED = "\uFE0F";
const FEELINGS = new Map(
  Object.entries(FEELING_OF_EMOJI).map(([emoji, feeling]) => [
    emoji.replace(COLOURED, ""),
    feeling,
  ]),
);
const ANY = new RegExp([...FEELINGS.keys()].join("|"), "gu");
/** Code, also while its end is still to be written. */
const CODE = /```[\s\S]*?(?:```|$)|`[^`\n]*(?:`|$)/g;

/** The feelings in a text and where they stand, in the order they were written.
 * An emoji in code is an example and not a feeling. */
export function feelingsIn(text: string): { at: number; feeling: Feeling }[] {
  // As long as before, so the places stay right.
  const words = text.replace(CODE, (code) => " ".repeat(code.length));
  return Array.from(words.matchAll(ANY)).flatMap(({ 0: emoji, index }) => {
    const feeling = FEELINGS.get(emoji);
    return feeling ? [{ at: index, feeling }] : [];
  });
}
