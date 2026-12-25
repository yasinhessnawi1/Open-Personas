/**
 * What this browser keeps for one account, such as the notices in the bell (R9-435).
 *
 * Every key carries the account's id, so the next person to sign in on the same browser
 * does not get them, even when the earlier session only ran out. Signing out removes them.
 */

const PREFIX = "open-persona:account:";

export function accountKey(accountId: string, name: string): string {
  return `${PREFIX}${accountId}:${name}`;
}

export function clearAccountStorage(): void {
  for (const kind of ["localStorage", "sessionStorage"] as const) {
    try {
      const store = window[kind];
      for (const key of Object.keys(store)) {
        if (key.startsWith(PREFIX)) store.removeItem(key);
      }
    } catch {
      // This browser blocks storage, so nothing was kept.
    }
  }
}
