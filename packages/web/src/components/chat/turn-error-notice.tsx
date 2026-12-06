"use client";

import { useTranslations } from "next-intl";
import { isAnswerDelivered, type TurnError } from "@/lib/chat/turn-error";

/**
 * The line under the conversation when a turn's stream ended in failure.
 *
 * R9-316 / ASK-50: a delivered-but-unsaved turn (`turn_unsaved`) shows the
 * server's own sentence (the answer above was delivered and charged once, so
 * there is no need to send it again) in a calm tone, right under the kept
 * streamed text. Any other failure, or a transport failure with no frame, keeps
 * the generic error line.
 */
export function TurnErrorNotice({
  turnError,
}: {
  turnError: TurnError | null;
}) {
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
  return <p className="text-sm text-destructive">{t("error")}</p>;
}
