"use client";

import { useTranslations } from "next-intl";
import { useCallback, useEffect, useState } from "react";
import { Card } from "@/components/ui/card";
import { unwrap } from "@/lib/api/client";
import type { components } from "@/lib/api/schema";
import { useApi } from "@/lib/api/use-api";
import { usdFromCredits } from "@/lib/money";
import { takeBalanceBeforePayment } from "./balance-before-payment";

type Wallet = components["schemas"]["WalletResponse"];

/**
 * Spec M5 (T2c) — the caller's wallet on the billing page (D-M5-12).
 *
 * Reads `GET /v1/me/wallet`, the endpoint M4 built for this page and that had zero web
 * consumers until now (§1c.8). It carries everything the page needs about THIS user, so
 * the page never recomputes anything the server already decided — in particular
 * `low_balance` and `low_balance_threshold` come from the API (the wallet applies the
 * per-plan 20% rule), never from a client-side comparison that would drift the moment the
 * rule changes (D-M5-11).
 *
 * **Post-checkout re-poll (D-M5-2).** On `?checkout=success` Stripe has redirected the
 * browser back, but the credit GRANT happens in the webhook, which may not have landed
 * yet. So this bounded-re-polls the wallet until the balance is above what it was BEFORE
 * the payment (R9-436: often it already is on the first read), then shows the real number.
 * It never renders a fabricated or optimistic balance: before the grant lands the page
 * says the payment is confirmed and the balance is on its way, which is true, rather than
 * asserting credits that are not there yet (the R9-050 honest-loading rule). When no
 * balance was kept there is nothing to compare with, so the same bounded re-poll keeps the
 * number fresh and says nothing. A reload finds a clean address and is a normal visit.
 *
 * The poll is bounded on both axes — a fixed interval and a hard attempt ceiling — so a
 * webhook that never lands degrades to "it is taking longer than usual" instead of
 * spinning forever. Cleared on unmount; no zombie tick.
 */

/** Poll cadence + ceiling: ~30s total, enough for a webhook round trip without hanging. */
const POLL_INTERVAL_MS = 2000;
const POLL_MAX_ATTEMPTS = 15;

export interface BillingWalletProps {
  /** True on the `?checkout=success` return, which arms the bounded re-poll. */
  readonly awaitingGrant?: boolean;
  /** Whose wallet this is: the balance from before a payment is kept per account. */
  readonly accountId?: string | null;
  /** Injected in tests so the poll runs without real timers. */
  readonly pollIntervalMs?: number;
}

export function BillingWallet({
  awaitingGrant = false,
  accountId = null,
  pollIntervalMs = POLL_INTERVAL_MS,
}: BillingWalletProps) {
  const t = useTranslations("billing");
  const api = useApi();
  const [wallet, setWallet] = useState<Wallet | null>(null);
  const [failed, setFailed] = useState(false);
  // Null when nothing is awaited: on a normal visit, and after a reload.
  const [balanceBefore, setBalanceBefore] = useState<number | null>(null);
  const [pollExhausted, setPollExhausted] = useState(false);

  useEffect(() => {
    if (!accountId) return;
    const kept = takeBalanceBeforePayment(accountId);
    if (awaitingGrant && kept !== null) setBalanceBefore(kept);
  }, [accountId, awaitingGrant]);

  const load = useCallback(async () => {
    try {
      setWallet(await unwrap(await api.GET("/v1/me/wallet")));
      setFailed(false);
    } catch {
      setFailed(true);
    }
  }, [api]);

  useEffect(() => {
    void load();
  }, [load]);

  // A payment only adds, and work that runs meanwhile only takes away. So the grant has
  // landed when there is MORE than before: an observed balance, never an assumption.
  const missing =
    balanceBefore !== null &&
    (wallet === null || wallet.total_balance <= balanceBefore);
  const pending = missing && !pollExhausted;
  // Back from Stripe without a kept balance: the credits may still be on their way.
  const polling =
    pending || (awaitingGrant && balanceBefore === null && !pollExhausted);

  useEffect(() => {
    if (!polling) return;
    let attempts = 0;
    const id = setInterval(() => {
      attempts += 1;
      const last = attempts >= POLL_MAX_ATTEMPTS;
      if (last) clearInterval(id);
      void load().then(() => {
        if (last) setPollExhausted(true);
      });
    }, pollIntervalMs);
    return () => clearInterval(id);
  }, [polling, load, pollIntervalMs]);

  // Once nothing is awaited any more the address forgets the payment, so a reload is a
  // normal visit.
  const settled = awaitingGrant && wallet !== null && !pending;
  useEffect(() => {
    if (settled) {
      window.history.replaceState(null, "", window.location.pathname);
    }
  }, [settled]);

  if (failed && wallet === null) {
    return (
      <Card className="p-6" data-slot="billing-wallet-error">
        <p className="type-body text-muted-foreground">
          {t("walletUnavailable")}
        </p>
      </Card>
    );
  }

  if (wallet === null) {
    return (
      <Card className="p-6" data-slot="billing-wallet-loading">
        <p className="type-body text-muted-foreground">{t("walletLoading")}</p>
      </Card>
    );
  }

  return (
    <Card
      className="p-6"
      data-slot="billing-wallet"
      data-pending-grant={String(pending)}
    >
      <h2 className="type-caption font-mono uppercase text-muted-foreground">
        {t("balanceLabel")}
      </h2>
      <p className="type-display mt-2" data-slot="billing-wallet-balance">
        {usdFromCredits(wallet.total_balance)}
      </p>
      <p className="type-caption mt-1 text-muted-foreground">
        {t("balanceHint", {
          allowance: usdFromCredits(wallet.allowance_balance),
          payg: usdFromCredits(wallet.total_balance - wallet.allowance_balance),
        })}
      </p>

      {pending ? (
        <p className="type-body mt-3" data-slot="billing-wallet-pending">
          {t("grantPending")}
        </p>
      ) : null}
      {missing && pollExhausted ? (
        <p className="type-body mt-3" data-slot="billing-wallet-slow">
          {t("grantSlow")}
        </p>
      ) : null}

      {wallet.low_balance && wallet.total_balance > 0 ? (
        <p className="type-body mt-3" data-slot="billing-wallet-low">
          {t("lowBalance")}
        </p>
      ) : null}
    </Card>
  );
}
