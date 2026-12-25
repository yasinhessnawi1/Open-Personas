"use client";

import { usePathname, useRouter } from "next/navigation";
import { useEffect } from "react";
import { inviteWaiting, JOIN_PATH } from "@/lib/persona-invite";

/**
 * Signing in from an invite link can end on any page of the app. Mounted once in the shell, so
 * the person is brought to the question from wherever that is. Once: the question clears it.
 */
export function InviteForwarder() {
  const router = useRouter();
  const pathname = usePathname();

  useEffect(() => {
    if (pathname !== JOIN_PATH && inviteWaiting()) router.replace(JOIN_PATH);
  }, [router, pathname]);

  return null;
}
