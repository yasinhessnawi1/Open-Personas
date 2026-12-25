"use client";

import { Trash2, UserPlus, X } from "lucide-react";
import { useFormatter, useTranslations } from "next-intl";
import { useEffect, useId, useRef, useState } from "react";
import { CopyButton } from "@/components/connectors/steps/copy-button";
import { useConfirm } from "@/components/providers/confirm-provider";
import { useNotify } from "@/components/providers/notification-provider";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { ApiError, unwrap } from "@/lib/api/client";
import type { components } from "@/lib/api/schema";
import { useApi } from "@/lib/api/use-api";
import { inviteLink } from "@/lib/persona-invite";
import { sharingAnswer } from "@/lib/sharing";
import { useProfileName } from "./use-profile-name";

export type PersonaShareState = components["schemas"]["PersonaShareState"];

/**
 * Sharing on the owner's persona page: start, one link per person, who joined and when, and
 * the ways to end it. A member's chats, memories and use are not here because the api never
 * says them. While sharing is switched off, only what exists is shown, with the ways to end it.
 */
export function ShareSection({
  personaId,
  personaName,
  initial,
}: {
  readonly personaId: string;
  readonly personaName: string;
  /** `null`: it could not be loaded, which is not the same as not shared. */
  readonly initial: PersonaShareState | null;
}) {
  const t = useTranslations("sharing");
  const format = useFormatter();
  const api = useApi();
  const confirm = useConfirm();
  const { notify } = useNotify();
  const nameId = useId();
  const [name, setName] = useProfileName();
  /** `undefined`: nothing to show any more. */
  const [state, setState] = useState<PersonaShareState | null | undefined>(
    initial,
  );
  const [link, setLink] = useState<{ id: string; url: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const linkField = useRef<HTMLInputElement>(null);
  const linkId = link?.id;
  const path = { persona_id: personaId };
  const day = (at: string) =>
    format.dateTime(new Date(at), { dateStyle: "medium" });
  const moment = (at: string) =>
    format.dateTime(new Date(at), { dateStyle: "medium", timeStyle: "short" });

  // A new link is shown once, so it is where the person goes next.
  useEffect(() => {
    if (linkId) linkField.current?.focus();
  }, [linkId]);

  /** Show what the api says is true now. Whether that worked. */
  async function refresh(): Promise<boolean> {
    try {
      const now = await sharingAnswer(
        api.GET("/v1/personas/{persona_id}/share", { params: { path } }),
      );
      if (now === null) return false;
      setState(now);
      return true;
    } catch {
      return false;
    }
  }

  async function reload() {
    setBusy(true);
    const loaded = await refresh();
    setProblem(loaded ? null : t("shareNotLoaded"));
    setBusy(false);
  }

  /** Run one change, then refresh. The two can fail apart, and are told apart. */
  async function change(work: () => Promise<void>, done?: string) {
    setBusy(true);
    setProblem(null);
    let failed: string | null = null;
    try {
      await work();
      if (done) notify({ level: "success", title: done });
    } catch (error) {
      const full = error instanceof ApiError && error.code === "share_limit";
      failed = t(full ? "limitReached" : "tryAgain");
    }
    const refreshed = await refresh();
    setProblem(failed ?? (refreshed ? null : t("notRefreshed")));
    setBusy(false);
  }

  const start = () =>
    change(async () => {
      await unwrap(
        await api.PUT("/v1/personas/{persona_id}/share", {
          params: { path },
          body: { name: name.trim() },
        }),
      );
    });

  const invite = () =>
    change(async () => {
      const made = await unwrap(
        await api.POST("/v1/personas/{persona_id}/share/invites", {
          params: { path },
        }),
      );
      setLink({
        id: made.id,
        url: inviteLink(window.location.origin, made.token),
      });
    });

  const cancel = (id: string) =>
    change(async () => {
      await unwrap(
        await api.DELETE(
          "/v1/personas/{persona_id}/share/invites/{invite_id}",
          {
            params: { path: { ...path, invite_id: id } },
          },
        ),
      );
      setLink((shown) => (shown?.id === id ? null : shown));
    }, t("inviteCanceled"));

  async function remove(id: string, member: string) {
    const ok = await confirm({
      title: t("removeTitle", { member }),
      description: t("removeBody", { member, name: personaName }),
      confirmLabel: t("remove"),
      tone: "danger",
    });
    if (!ok) return;
    await change(
      async () => {
        await unwrap(
          await api.DELETE(
            "/v1/personas/{persona_id}/share/members/{membership_id}",
            { params: { path: { ...path, membership_id: id } } },
          ),
        );
      },
      t("removed", { member, name: personaName }),
    );
  }

  async function stop() {
    const ok = await confirm({
      title: t("stopTitle", { name: personaName }),
      description: t("stopBody", { name: personaName }),
      confirmLabel: t("stop"),
      tone: "danger",
    });
    if (!ok) return;
    await change(
      async () => {
        await unwrap(
          await api.DELETE("/v1/personas/{persona_id}/share", {
            params: { path },
          }),
        );
        setLink(null);
      },
      t("stopped", { name: personaName }),
    );
  }

  if (state === undefined) return null;
  const share = state?.share ?? null;
  const url = state?.connector_url;
  const steps = url ? t("steps", { name: personaName, url }) : null;

  return (
    <section
      className="rounded-xl border border-border bg-card p-4"
      data-slot="share-section"
    >
      <h3 className="type-caption mb-3 text-muted-foreground">
        {t("heading")}
      </h3>
      {/* Always here, so a screen reader hears what is put in it. */}
      <p role="alert" className="text-destructive text-sm [&:not(:empty)]:mb-3">
        {problem ?? (state === null && !busy ? t("shareNotLoaded") : null)}
      </p>
      {state === null ? (
        <Button variant="outline" disabled={busy} onClick={() => void reload()}>
          {t("again")}
        </Button>
      ) : share === null ? (
        <form
          className="flex flex-col gap-3"
          onSubmit={(event) => {
            event.preventDefault();
            void start();
          }}
        >
          <p className="text-muted-foreground text-sm">
            {t("intro", { name: personaName })}
          </p>
          <label htmlFor={nameId} className="font-medium text-sm">
            {t("ownerName")}
          </label>
          <Input
            id={nameId}
            value={name}
            maxLength={100}
            autoComplete="name"
            onChange={(event) => setName(event.target.value)}
          />
          <Button type="submit" disabled={busy || !name.trim()}>
            {t("start")}
          </Button>
        </form>
      ) : (
        <div className="flex flex-col gap-4">
          {state.paused ? (
            <p className="text-sm">{t("paused", { name: personaName })}</p>
          ) : null}
          <p className="text-muted-foreground text-sm">
            {t("sharedAs", { owner: share.owner_name, name: personaName })}
          </p>
          <p className="text-muted-foreground text-sm">
            {t("ownerPages", { name: personaName })}
          </p>
          {share.members.length > 0 ? (
            <ul className="flex flex-col gap-2" aria-label={t("members")}>
              {share.members.map((member) => (
                <li key={member.id} className="flex items-center gap-2 text-sm">
                  <span className="min-w-0 flex-1">
                    <span className="block truncate">{member.name}</span>
                    <span className="text-muted-foreground">
                      {t("joinedOn", { date: day(member.joined_at) })}
                    </span>
                  </span>
                  <Button
                    variant="ghost"
                    size="icon-sm"
                    disabled={busy}
                    aria-label={t("removeMember", { member: member.name })}
                    onClick={() => void remove(member.id, member.name)}
                  >
                    <X className="size-4" aria-hidden="true" />
                  </Button>
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-sm">
              {t(state.paused ? "nobodyJoined" : "nobodyYet")}
            </p>
          )}
          {link ? (
            <div className="flex flex-col gap-2">
              <Input
                ref={linkField}
                readOnly
                value={link.url}
                aria-label={t("inviteLink")}
                onFocus={(event) => event.target.select()}
              />
              <CopyButton value={link.url} label={t("copyLink")} />
              <p className="text-muted-foreground text-sm">{t("linkNote")}</p>
            </div>
          ) : null}
          {share.invites.length > 0 ? (
            <ul className="flex flex-col gap-2" aria-label={t("openInvites")}>
              {share.invites.map((open) => (
                <li key={open.id} className="flex items-center gap-2 text-sm">
                  <span className="min-w-0 flex-1 text-muted-foreground">
                    <span className="block">
                      {t("inviteMade", { made: moment(open.created_at) })}
                    </span>
                    <span className="block">
                      {t("inviteUntil", { date: day(open.expires_at) })}
                    </span>
                    {open.id === linkId ? (
                      <span className="block text-foreground">
                        {t("inviteOnScreen")}
                      </span>
                    ) : null}
                  </span>
                  <Button
                    variant="ghost"
                    size="sm"
                    disabled={busy}
                    aria-label={t("cancelInviteMade", {
                      made: moment(open.created_at),
                    })}
                    onClick={() => void cancel(open.id)}
                  >
                    {t("cancelInvite")}
                  </Button>
                </li>
              ))}
            </ul>
          ) : null}
          {state.paused ? null : (
            <>
              <Button
                className="gap-1.5"
                disabled={busy}
                onClick={() => void invite()}
              >
                <UserPlus className="size-4" aria-hidden="true" />
                {t("createInvite")}
              </Button>
              {steps ? (
                <div className="flex flex-col gap-2 text-sm">
                  <p>{t("sendSteps", { name: personaName })}</p>
                  <p className="break-words rounded-md bg-muted p-3">{steps}</p>
                  <CopyButton value={steps} label={t("copySteps")} />
                </div>
              ) : (
                <p className="text-sm">
                  {t("connectorOff", { name: personaName })}
                </p>
              )}
            </>
          )}
          <Button
            variant="outline"
            className="gap-1.5"
            disabled={busy}
            onClick={() => void stop()}
          >
            <Trash2 className="size-4" aria-hidden="true" />
            {t("stop")}
          </Button>
        </div>
      )}
    </section>
  );
}
