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
const ANY = new RegExp(Object.keys(FEELING_OF_EMOJI).join("|"), "gu");

/** The feelings in a text, in the order they were written. */
export function feelingsIn(text: string): Feeling[] {
  return Array.from(text.matchAll(ANY), ([emoji]) => FEELING_OF_EMOJI[emoji]);
}
