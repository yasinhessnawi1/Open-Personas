"use client";

import { useRouter } from "next/navigation";
import { useFormatter, useTranslations } from "next-intl";
import { useEffect, useId, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { unwrap } from "@/lib/api/client";
import type { components } from "@/lib/api/schema";
import { useApi } from "@/lib/api/use-api";
import { usdFromCredits } from "@/lib/money";

type Purchase = components["schemas"]["PurchaseOut"];

/**
 * Billing: withdraw from a purchase of the last 14 days (R9-456).
 *
 * Each purchase says what would be refunded now. The button opens a second step that says what
 * happens, and only its button sends the request. From then on the row shows what the server
 * stored, never what was pressed. When an answer got lost the purchases are read again, since
 * the request can be stored although nobody told us; the server stores it once in any case.
 *
 * ``initial`` is null when the purchases could not be read. That is said, because a right that
 * silently disappears looks like one that does not exist.
 */
export function WithdrawalCard({
  initial,
}: {
  readonly initial: readonly Purchase[] | null;
}) {
  const t = useTranslations("billing");
  const [list, setList] = useState(initial);
  useEffect(() => setList(initial), [initial]);

  if (list !== null && list.length === 0) return null;

  return (
    <Card className="p-6" data-slot="withdrawals">
      <h2 className="type-caption font-mono uppercase text-muted-foreground">
        {t("withdrawLabel")}
      </h2>
      {list === null ? (
        <p className="type-body mt-2" data-slot="withdrawals-unavailable">
          {t("withdrawUnavailable")}
        </p>
      ) : (
        <>
          <p className="type-caption mt-2 max-w-prose text-muted-foreground">
            {t("withdrawHint")}
          </p>
          <ul className="mt-4 flex flex-col gap-4">
            {list.map((purchase) => (
              <PurchaseRow
                key={purchase.id}
                purchase={purchase}
                onList={setList}
              />
            ))}
          </ul>
        </>
      )}
    </Card>
  );
}

function PurchaseRow({
  purchase,
  onList,
}: {
  readonly purchase: Purchase;
  readonly onList: (
    next: (shown: readonly Purchase[] | null) => readonly Purchase[] | null,
  ) => void;
}) {
  const t = useTranslations("billing");
  const format = useFormatter();
  const api = useApi();
  const router = useRouter();
  const nameId = useId();
  const stepRef = useRef<HTMLDivElement>(null);
  const [asking, setAsking] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<
    "withdrawFailed" | "withdrawUnknown" | null
  >(null);
  // Null until an answer says it: after a lost answer, or a repeated request, nobody knows.
  const [emailed, setEmailed] = useState<boolean | null>(null);

  const requestedAt = purchase.requested_at ?? null;
  const refund = usdFromCredits(purchase.refund_cents);

  // The pressed button goes away, so the keyboard goes to what came in its place.
  const step = requestedAt ? "done" : asking ? "asking" : "start";
  const shownStep = useRef(step);
  useEffect(() => {
    if (shownStep.current === step) return;
    shownStep.current = step;
    if (step !== "start") stepRef.current?.focus();
  }, [step]);

  // The server counts the days in UTC, so they are shown in UTC.
  const day = (at: string | number) =>
    format.dateTime(new Date(at), {
      year: "numeric",
      month: "long",
      day: "numeric",
      timeZone: "UTC",
    });

  function show(stored: Purchase) {
    onList(
      (shown) => shown?.map((p) => (p.id === stored.id ? stored : p)) ?? null,
    );
    // The balance, the packs and automatic top-up on this page changed with it.
    router.refresh();
  }

  async function withdraw() {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      const answer = await unwrap(
        await api.POST("/v1/billing/purchases/{purchase_id}/withdraw", {
          params: { path: { purchase_id: purchase.id } },
        }),
      );
      setEmailed(answer.emailed ?? null);
      show(answer.purchase);
    } catch {
      const stored = await api
        .GET("/v1/billing/purchases")
        .then(unwrap)
        .then((r) => r.purchases.find((p) => p.id === purchase.id) ?? null)
        .catch(() => undefined);
      if (stored?.requested_at) show(stored);
      else
        setError(stored === undefined ? "withdrawUnknown" : "withdrawFailed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <li
      className="flex flex-col gap-2 border-b pb-4 last:border-b-0 last:pb-0"
      data-slot="withdrawal-purchase"
      data-step={step}
      aria-busy={busy}
    >
      <p id={nameId} className="type-body font-medium">
        {purchase.kind === "pack"
          ? t("withdrawPack", {
              amount: usdFromCredits(purchase.price_credits),
            })
          : t("withdrawPlan", {
              plan: t("planName", { plan: purchase.product }),
            })}
      </p>
      <p className="type-caption text-muted-foreground">
        {t("withdrawBought", { date: day(purchase.purchased_at) })}
      </p>

      {step === "start" ? (
        <>
          <p className="type-caption text-muted-foreground">
            {t("withdrawOffer", {
              // The last moment that is still in time, not the first that is too late.
              date: day(Date.parse(purchase.withdraw_until) - 1),
              refund,
            })}
          </p>
          <div>
            <Button
              type="button"
              size="sm"
              variant="outline"
              aria-describedby={nameId}
              onClick={() => setAsking(true)}
            >
              {t("withdrawStart")}
            </Button>
          </div>
        </>
      ) : (
        <div
          ref={stepRef}
          tabIndex={-1}
          className="flex max-w-prose flex-col gap-2 outline-none"
        >
          {step === "asking" ? (
            <>
              <p className="type-body">
                {purchase.refund_cents === 0
                  ? t("withdrawAskNothing")
                  : t("withdrawAsk", { refund })}
              </p>
              {purchase.kind === "plan" ? (
                <p className="type-body">{t("withdrawAskPlan")}</p>
              ) : purchase.refund_cents > 0 ? (
                <p className="type-body">{t("withdrawAskPack")}</p>
              ) : null}
              <div className="flex flex-wrap gap-2">
                <Button
                  type="button"
                  size="sm"
                  aria-describedby={nameId}
                  aria-disabled={busy}
                  className="aria-disabled:opacity-50"
                  onClick={withdraw}
                >
                  {t(busy ? "withdrawWorking" : "withdrawConfirm")}
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  disabled={busy}
                  onClick={() => {
                    setAsking(false);
                    setError(null);
                  }}
                >
                  {t("withdrawKeep")}
                </Button>
              </div>
            </>
          ) : (
            <>
              <p className="type-body">
                {t("withdrawDone", { date: day(requestedAt ?? 0) })}
              </p>
              <p className="type-body" data-slot="withdrawal-refund">
                {purchase.refund_cents === 0
                  ? t("withdrawNothing")
                  : purchase.refunded_at
                    ? t("withdrawRefunded", {
                        refund,
                        date: day(purchase.refunded_at),
                      })
                    : t("withdrawRefund", { refund })}
              </p>
              {emailed !== null ? (
                <p className="type-caption">
                  {t(emailed ? "withdrawEmailed" : "withdrawNotEmailed")}
                </p>
              ) : null}
            </>
          )}
        </div>
      )}
      {error !== null ? (
        <p role="alert" className="type-caption text-destructive">
          {t(error)}
        </p>
      ) : null}
    </li>
  );
}
