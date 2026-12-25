import { accountKey } from "@/lib/account-storage";

/**
 * The balance from before a payment (R9-436).
 *
 * It is kept in this tab when the buyer leaves for Stripe and taken when they come back:
 * a balance above it means the credits have arrived. It can be taken only once, so after
 * a reload the page waits for nothing.
 */

const key = (accountId: string) =>
  accountKey(accountId, "balance-before-payment");

export function keepBalanceBeforePayment(
  accountId: string,
  credits: number,
): void {
  try {
    window.sessionStorage.setItem(key(accountId), String(credits));
  } catch {
    // This browser blocks storage: the page will show the balance and wait for nothing.
  }
}

export function takeBalanceBeforePayment(accountId: string): number | null {
  try {
    const kept = window.sessionStorage.getItem(key(accountId));
    window.sessionStorage.removeItem(key(accountId));
    return kept === null ? null : Number(kept);
  } catch {
    return null;
  }
}
