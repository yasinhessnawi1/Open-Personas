import type { Metadata } from "next";
import { OpenInvite } from "@/components/sharing/open-invite";

export const metadata: Metadata = {
  robots: { index: false, follow: false },
  referrer: "no-referrer",
};

/** Where an invite link lands. Public: signing in comes after it, and keeps the invite. */
export default function InvitePage() {
  return <OpenInvite />;
}
