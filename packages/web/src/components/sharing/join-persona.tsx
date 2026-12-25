"use client";

import { useRouter } from "next/navigation";
import { useTranslations } from "next-intl";
import { useEffect, useId, useState } from "react";
import { Spinner } from "@/components/patterns/loading";
import { useSensitiveDataReady } from "@/components/profile/sensitive-data-consent-gate";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { ApiError, unwrap } from "@/lib/api/client";
import type { components } from "@/lib/api/schema";
import { useApi } from "@/lib/api/use-api";
import { forgetInvite, inviteShown, keptInvite } from "@/lib/persona-invite";
import { useProfileName } from "./use-profile-name";

type Preview = components["schemas"]["PersonaInvitePreview"];

type State =
  | { step: "loading" }
  | { step: "asking"; token: string; preview: Preview }
  | { step: "joined"; preview: Preview }
  | { step: "declined" }
  | { step: "failed"; message: string };

const FAILURES: Record<string, string> = {
  own_invite: "ownInvite",
  share_limit: "shareFull",
  sensitive_data_answer_required: "answerFirst",
};

/** The message for a refused invite; an unknown, used and expired one read the same. */
function failure(error: unknown): string {
  if (!(error instanceof ApiError)) return "tryAgain";
  if (error.isRateLimited) return "tooManyTries";
  return (
    FAILURES[error.code] ??
    (error.status === 404 ? "inviteInvalid" : "tryAgain")
  );
}

/**
 * One invite: what the persona is, who shares it, what is stored and who sees it, then a yes
 * or a no. Nothing is joined and nobody is told anything before the yes.
 */
export function JoinPersona() {
  const t = useTranslations("sharing");
  const api = useApi();
  const router = useRouter();
  const answered = useSensitiveDataReady();
  const nameId = useId();
  const [name, setName] = useProfileName();
  const [state, setState] = useState<State>({ step: "loading" });
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    const token = keptInvite();
    inviteShown();
    void (async () => {
      try {
        if (!token) {
          setState({ step: "failed", message: "noInvite" });
          return;
        }
        const preview = await unwrap(
          await api.POST("/v1/persona-invites/look", { body: { token } }),
        );
        if (active) setState({ step: "asking", token, preview });
      } catch (error) {
        const message = failure(error);
        if (active) setState({ step: "failed", message });
      }
    })();
    return () => {
      active = false;
    };
  }, [api]);

  async function accept(token: string, preview: Preview) {
    setBusy(true);
    setProblem(null);
    try {
      await unwrap(
        await api.POST("/v1/persona-invites/accept", {
          body: { token, name: name.trim() },
        }),
      );
      forgetInvite();
      setState({ step: "joined", preview });
    } catch (error) {
      setProblem(t(failure(error)));
    } finally {
      setBusy(false);
    }
  }

  function decline() {
    forgetInvite();
    setState({ step: "declined" });
  }

  if (state.step === "loading") return <Spinner label={t("opening")} />;

  if (state.step !== "asking") {
    const text =
      state.step === "failed"
        ? t(state.message)
        : state.step === "declined"
          ? t("declined")
          : t("joined", { name: state.preview.persona_name });
    return (
      <Card className="flex flex-col items-start gap-4 p-5">
        <output className="type-body">{text}</output>
        <Button onClick={() => router.push("/personas")}>
          {t("toPersonas")}
        </Button>
      </Card>
    );
  }

  const { token, preview } = state;
  const who = { name: preview.persona_name, owner: preview.shared_by };
  return (
    <Card className="flex flex-col gap-5 p-5">
      <div>
        <h2 className="type-heading">{preview.persona_name}</h2>
        <p className="type-ui text-muted-foreground">{preview.persona_role}</p>
        <p className="type-body mt-2">{t("sharedByLong", who)}</p>
      </div>
      <ul className="flex list-disc flex-col gap-2 pl-5 type-body">
        <li>{t("explainStored", who)}</li>
        <li>{t("explainOwner", who)}</li>
        <li>{t("explainFollows", who)}</li>
        <li>{t("explainEnd", who)}</li>
        <li>{t("explainWhere")}</li>
      </ul>
      <form
        className="flex flex-col gap-4"
        onSubmit={(event) => {
          event.preventDefault();
          void accept(token, preview);
        }}
      >
        <div className="flex flex-col gap-1.5">
          <label htmlFor={nameId} className="type-ui font-medium">
            {t("yourName", who)}
          </label>
          <Input
            id={nameId}
            value={name}
            maxLength={100}
            autoComplete="name"
            onChange={(event) => setName(event.target.value)}
          />
        </div>
        {problem ? (
          <p role="alert" className="type-ui text-destructive">
            {problem}
          </p>
        ) : null}
        <div className="flex flex-wrap justify-end gap-2">
          <Button
            type="button"
            variant="outline"
            disabled={busy}
            onClick={decline}
          >
            {t("decline")}
          </Button>
          <Button type="submit" disabled={busy || !answered || !name.trim()}>
            {t("join", who)}
          </Button>
        </div>
      </form>
    </Card>
  );
}
