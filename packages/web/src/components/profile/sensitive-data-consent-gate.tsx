"use client";

import {
  createContext,
  type ReactNode,
  useContext,
  useEffect,
  useState,
} from "react";
import { unwrap } from "@/lib/api/client";
import { useApi } from "@/lib/api/use-api";
import {
  needsSensitiveDataAnswer,
  subscribeSensitiveDataAnswer,
} from "@/lib/sensitive-data-consent";
import { SensitiveDataConsentDialog } from "./sensitive-data-consent-dialog";

/**
 * Whether a message may be sent yet. `true` outside a gate (the community edition, and any
 * surface the gate does not wrap), so nothing is held where nothing asks.
 */
const ReadyContext = createContext(true);

/** The composer's question: is the sensitive-data answer known, so a message may go? */
export function useSensitiveDataReady(): boolean {
  return useContext(ReadyContext);
}

type Phase = "loading" | "asking" | "answered";

/**
 * The first-message gate for the sensitive-data question (D-OWNER-12-10-b, ruling 8).
 *
 * Mounted once in the app shell, `enabled` on the hosted service only. It reads the profile;
 * until the answer is known nothing may be sent (`useSensitiveDataReady()` is false), so a
 * slow read cannot let a first message out unasked. No answer, or one given to older
 * wording, opens the dialog; a failed read opens it too, because asking is the safe side.
 * An answer recorded anywhere in the session (this dialog, or the Settings card) is
 * published, and the gate opens on it. Only the web asks. Chat channels never block on the
 * answer; the Claude connector sends a person who never answered here, where personas can be
 * shared.
 */
export function SensitiveDataConsentGate({
  enabled,
  children,
}: {
  readonly enabled: boolean;
  readonly children: ReactNode;
}) {
  return enabled ? <AskingGate>{children}</AskingGate> : children;
}

function AskingGate({ children }: { readonly children: ReactNode }) {
  const api = useApi();
  const [phase, setPhase] = useState<Phase>("loading");

  useEffect(() => {
    let active = true;
    void (async () => {
      try {
        const profile = await unwrap(await api.GET("/v1/me/profile"));
        if (active) {
          setPhase(needsSensitiveDataAnswer(profile) ? "asking" : "answered");
        }
      } catch {
        // Nothing is known about the answer, so ask: the safe side.
        if (active) setPhase("asking");
      }
    })();
    return () => {
      active = false;
    };
  }, [api]);

  useEffect(
    () =>
      subscribeSensitiveDataAnswer((record) =>
        setPhase(needsSensitiveDataAnswer(record) ? "asking" : "answered"),
      ),
    [],
  );

  return (
    <ReadyContext.Provider value={phase === "answered"}>
      {children}
      <SensitiveDataConsentDialog open={phase === "asking"} />
    </ReadyContext.Provider>
  );
}
