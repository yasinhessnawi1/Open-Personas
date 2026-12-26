import { useState } from "react";
import type { Hologram } from "@/lib/hologram/figure";
import {
  type HologramLook,
  PEOPLE,
  sameFace,
  sameLook,
} from "@/lib/hologram/look";

/** Tiles for the newest faces; more would push the list off the screen. */
const KEPT = 6;

export interface TriedPeople {
  /** The people made here, oldest first, each with its newest hair and top. */
  own: HologramLook[];
  /** The persona has, or had, the first person we made. */
  hadPerson: boolean;
}

/**
 * The people a user made while choosing a hologram. A face made here cannot be
 * made again, so it stays to be picked while others are tried. Call it where it
 * outlives the picker: a dialog forgets what is inside it when it closes.
 */
export function useTriedPeople(value: Hologram | null): TriedPeople {
  const [tried, setTried] = useState<TriedPeople>({
    own: [],
    hadPerson: false,
  });
  if (value?.figure === "person" && !tried.hadPerson) {
    setTried({ ...tried, hadPerson: true });
  }
  if (value?.figure === "human") {
    const { look } = value;
    if (![...PEOPLE, ...tried.own].some((known) => sameLook(known, look))) {
      const at = tried.own.findIndex((known) => sameFace(known, look));
      const own =
        at < 0
          ? [...tried.own, look].slice(-KEPT)
          : tried.own.map((known, i) => (i === at ? look : known));
      setTried({ ...tried, own });
    }
  }
  return tried;
}
