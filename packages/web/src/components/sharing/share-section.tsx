"use client";

import { Trash2, UserPlus, X } from "lucide-react";
import { useFormatter, useTranslations } from "next-intl";
import { useId, useState } from "react";
import { CopyButton } from "@/components/connectors/steps/copy-button";
import { useConfirm } from "@/components/providers/confirm-provider";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { ApiError, unwrap } from "@/lib/api/client";
import type { components } from "@/lib/api/schema";
import { useApi } from "@/lib/api/use-api";
import { inviteLink } from "@/lib/persona-invite";
import { useProfileName } from "./use-profile-name";

export type PersonaShare = components["schemas"]["PersonaShare"];

/**
 * Sharing on the owner's persona page: start, one link per person, who joined and when, and
 * the ways to end it. A member's chats, memories and use are not here because the api never
 * says them.
 */
export function ShareSection({
  personaId,
  personaName,
  initialShare,
}: {
  readonly personaId: string;
  readonly personaName: string;
  readonly initialShare: PersonaShare | null;
}) {
  const t = useTranslations("sharing");
  const format = useFormatter();
  const api = useApi();
  const confirm = useConfirm();
  const nameId = useId();
  const [name, setName] = useProfileName();
  const [share, setShare] = useState(initialShare);
  const [link, setLink] = useState<{ id: string; url: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const path = { persona_id: personaId };
  const day = (at: string) =>
    format.dateTime(new Date(at), { dateStyle: "medium" });

  /** Run one change, then show what the api says is true now. */
  async function change(work: () => Promise<void>) {
    setBusy(true);
    setProblem(null);
    try {
      await work();
    } catch (error) {
      const full = error instanceof ApiError && error.code === "share_limit";
      setProblem(t(full ? "limitReached" : "tryAgain"));
    }
    try {
      const now = await unwrap(
        await api.GET("/v1/personas/{persona_id}/share", { params: { path } }),
      );
      setShare(now.share);
    } catch {
      setProblem(t("tryAgain"));
    } finally {
      setBusy(false);
    }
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
    });

  async function remove(id: string, member: string) {
    const ok = await confirm({
      title: t("removeTitle", { member }),
      description: t("removeBody", { member, name: personaName }),
      confirmLabel: t("remove"),
      tone: "danger",
    });
    if (!ok) return;
    await change(async () => {
      await unwrap(
        await api.DELETE(
          "/v1/personas/{persona_id}/share/members/{membership_id}",
          { params: { path: { ...path, membership_id: id } } },
        ),
      );
    });
  }

  async function stop() {
    const ok = await confirm({
      title: t("stopTitle", { name: personaName }),
      description: t("stopBody", { name: personaName }),
      confirmLabel: t("stop"),
      tone: "danger",
    });
    if (!ok) return;
    await change(async () => {
      await unwrap(
        await api.DELETE("/v1/personas/{persona_id}/share", {
          params: { path },
        }),
      );
      setLink(null);
    });
  }

  return (
    <section
      className="rounded-xl border border-border bg-card p-4"
      data-slot="share-section"
    >
      <h3 className="type-caption mb-3 text-muted-foreground">
        {t("heading")}
      </h3>
      {problem ? (
        <p role="alert" className="mb-3 text-destructive text-sm">
          {problem}
        </p>
      ) : null}
      {share === null ? (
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
          <p className="text-muted-foreground text-sm">
            {t("sharedAs", { owner: share.owner_name, name: personaName })}
          </p>
          {share.members.length === 0 ? (
            <p className="text-sm">{t("nobodyYet")}</p>
          ) : (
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
          )}
          {link ? (
            <div className="flex flex-col gap-2">
              <Input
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
                    {t("inviteUntil", { date: day(open.expires_at) })}
                  </span>
                  <Button
                    variant="ghost"
                    size="sm"
                    disabled={busy}
                    onClick={() => void cancel(open.id)}
                  >
                    {t("cancelInvite")}
                  </Button>
                </li>
              ))}
            </ul>
          ) : null}
          <Button
            className="gap-1.5"
            disabled={busy}
            onClick={() => void invite()}
          >
            <UserPlus className="size-4" aria-hidden="true" />
            {t("createInvite")}
          </Button>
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
