"use client";

/**
 * Spec HG0: which hologram each of the user's personas has, for every place that
 * shows one. The app shell loads them once with its sidebar; a page that changes
 * one says so here, and the avatars follow without a reload.
 */
import {
  createContext,
  type ReactNode,
  useCallback,
  useContext,
  useMemo,
  useState,
} from "react";
import type { Hologram } from "@/lib/hologram/figure";

export type Holograms = Readonly<Record<string, Hologram | null>>;

const HologramsContext = createContext<{
  holograms: Holograms;
  show: (personaId: string, hologram: Hologram | null) => void;
}>({ holograms: {}, show: () => {} });

export function HologramsProvider({
  loaded,
  children,
}: {
  loaded: Holograms;
  children: ReactNode;
}) {
  const [changes, setChanges] = useState<{
    over: Holograms;
    changed: Holograms;
  }>({ over: loaded, changed: {} });
  const show = useCallback(
    (personaId: string, hologram: Hologram | null) =>
      setChanges(({ over, changed }) => ({
        over,
        changed: { ...changed, [personaId]: hologram },
      })),
    [],
  );
  // A fresh load from the server is newer than what was changed before it.
  if (changes.over !== loaded) setChanges({ over: loaded, changed: {} });
  const value = useMemo(
    () => ({ holograms: { ...loaded, ...changes.changed }, show }),
    [loaded, changes.changed, show],
  );
  return (
    <HologramsContext.Provider value={value}>
      {children}
    </HologramsContext.Provider>
  );
}

/** The hologram a persona has, or `null` when it has none of its own. */
export function useHologramOf(personaId: string): Hologram | null {
  return useContext(HologramsContext).holograms[personaId] ?? null;
}

export function useShowHologram() {
  return useContext(HologramsContext).show;
}
