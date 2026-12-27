"use client";

import Link from "next/link";
import { useTranslations } from "next-intl";
import { readHelpLine, readRefusal } from "@/lib/api/refusal";
import { isAnswerDelivered, type TurnError } from "@/lib/chat/turn-error";

/**
 * The line under the conversation when a turn's stream ended in failure.
 *
 * R9-316 / ASK-50: a delivered-but-unsaved turn (`turn_unsaved`) shows the
 * server's own sentence (the answer above was delivered, so there is no need
 * to send it again) in a calm tone, right under the kept
 * streamed text.
 *
 * R9-430: a refused message, and a failed turn whose sentence the server marked
 * as meant for people, say why. Any other failure keeps the generic line, which
 * says that the conversation was reloaded only when it was.
 *
 * R9-493: a refused message that may show distress brings a help line. It stands
 * first and calm, not in the colour of an error.
 */
export function TurnErrorNotice({
  over = false,
  ...failure
}: FailureProps & {
  /** What refused the message is over; its help line is not. */
  over?: boolean;
}) {
  const helpLine = readHelpLine(failure.cause);
  if (!helpLine) return <Reason {...failure} />;
  return (
    <div className="flex flex-col gap-2">
      <p dir="auto" data-slot="help-line" className="text-sm text-foreground">
        {helpLine}
      </p>
      {over && !failure.turnError ? null : (
        <Reason {...failure} cause={over ? undefined : failure.cause} />
      )}
    </div>
  );
}

interface FailureProps {
  turnError: TurnError | null;
  /** What the request threw, when it was refused or broke off. */
  cause?: unknown;
  reloaded?: boolean;
}

function Reason({ turnError, cause, reloaded = false }: FailureProps) {
  const t = useTranslations("chat");
  if (turnError && isAnswerDelivered(turnError)) {
    const text =
      turnError.userFacing && turnError.message
        ? turnError.message
        : t("turnUnsaved");
    return (
      <p
        data-slot="turn-unsaved-notice"
        className="text-sm text-muted-foreground"
      >
        {text}
      </p>
    );
  }
  const refusal =
    turnError?.userFacing && turnError.message
      ? { message: turnError.message }
      : readRefusal(cause, t("tooMany"));
  return (
    <p className="text-sm text-destructive">
      {refusal?.message ?? t(reloaded ? "errorReloaded" : "error")}
      {refusal?.see ? (
        <>
          {" "}
          <Link
            href="/settings/billing"
            target="_blank"
            className="font-medium underline underline-offset-4"
          >
            {t("openBilling")}
          </Link>
        </>
      ) : null}
    </p>
  );
}
