"use client";

import { useEffect, useState } from "react";
import { useApi } from "@/lib/api/use-api";

/**
 * A name field that starts with the person's own name, when they gave one. What they type
 * wins over a profile that arrives late.
 */
export function useProfileName(): [string, (name: string) => void] {
  const api = useApi();
  const [profile, setProfile] = useState("");
  const [typed, setTyped] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    void (async () => {
      try {
        const { data } = await api.GET("/v1/me/profile");
        if (!active || !data) return;
        setProfile(
          [data.first_name, data.last_name].filter(Boolean).join(" ").trim(),
        );
      } catch {
        // The field stays empty and the person types a name.
      }
    })();
    return () => {
      active = false;
    };
  }, [api]);

  return [typed ?? profile, setTyped];
}
