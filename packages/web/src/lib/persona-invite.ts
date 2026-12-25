/**
 * The secret part of an invite link on its way to the page that asks for a yes.
 *
 * A link is `/invite#<token>`. A fragment is never sent to a server, so the token reaches no
 * access log. The invite page moves it into this tab's storage, where it survives signing in,
 * and it is forgotten once the person has answered.
 */
const KEY = "op.personaInvite";
const WAITING = "op.personaInvite.waiting";

/** Where an invite is accepted or declined, behind sign-in. */
export const JOIN_PATH = "/personas/join";

export function inviteLink(origin: string, token: string): string {
  return `${origin}/invite#${encodeURIComponent(token)}`;
}

/** The token in an address's fragment, or null when it holds none. */
export function tokenFromHash(hash: string): string | null {
  try {
    return decodeURIComponent(hash.replace(/^#/, "")).trim() || null;
  } catch {
    return null;
  }
}

export function keepInvite(token: string): void {
  sessionStorage.setItem(KEY, token);
  sessionStorage.setItem(WAITING, "1");
}

/** An invite was opened and nobody has been asked about it yet: signing in came between. */
export function inviteWaiting(): boolean {
  return sessionStorage.getItem(WAITING) !== null;
}

/** The question is on screen; from here on it is not brought up by itself again. */
export function inviteShown(): void {
  sessionStorage.removeItem(WAITING);
}

export function keptInvite(): string | null {
  return sessionStorage.getItem(KEY);
}

export function forgetInvite(): void {
  sessionStorage.removeItem(KEY);
  sessionStorage.removeItem(WAITING);
}
