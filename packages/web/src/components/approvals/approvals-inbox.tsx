"use client";

import { ShieldCheck } from "lucide-react";
import { useTranslations } from "next-intl";
import { useCallback, useEffect, useState } from "react";

import { useAuth } from "@/auth";
import { Stack } from "@/components/layout";
import { EmptyState } from "@/components/patterns/empty-state";
import { SkeletonBlock } from "@/components/patterns/loading";
import { useToast } from "@/components/patterns/toast";
import {
  type ApprovalDecisionRequest,
  type ApprovalDecisionResult,
  type ApprovalOut,
  decideApproval,
  fetchApprovals,
  fetchHandledApprovals,
  getApproval,
} from "@/lib/api/approvals-client";
import { useTaskSignal } from "@/lib/task-signal";

import { ApprovalCard, type CardResolution } from "./approval-card";

/** persona_id → display name (from the server-fetched persona list; falls back to the id). */
export type PersonaNames = Record<string, string>;

export function ApprovalsInbox({
  personaNames,
}: {
  personaNames: PersonaNames;
}) {
  const t = useTranslations("approvals");
  const { getToken } = useAuth();
  const toast = useToast();
  const [approvals, setApprovals] = useState<ApprovalOut[] | null>(null);
  const [handled, setHandled] = useState<ApprovalOut[]>([]);
  const [resolutions, setResolutions] = useState<
    Record<string, CardResolution>
  >({});
  const [busy, setBusy] = useState<Record<string, boolean>>({});

  const load = useCallback(async () => {
    try {
      const token = await getToken();
      const [pending, recent] = await Promise.all([
        fetchApprovals(token),
        fetchHandledApprovals(token),
      ]);
      setApprovals(pending);
      setHandled(recent);
    } catch {
      setApprovals([]);
      toast.error(t("loadFailed"));
    }
  }, [getToken, toast, t]);

  useEffect(() => {
    void load();
  }, [load]);

  // W8: a task parking on the user (an approval) refetches the durable pending list (A6-R-4).
  useTaskSignal(() => void load());

  // R9-417: a failed request says nothing about the action, because the connection can
  // drop after it ran. The record knows, so it is asked before the person is told anything.
  const settleLostAnswer = useCallback(
    async (proposalId: string) => {
      try {
        const recorded = await getApproval(await getToken(), proposalId);
        setApprovals((list) =>
          (list ?? []).map((a) =>
            a.proposal_id === proposalId ? recorded : a,
          ),
        );
        if (recorded.status === "pending") toast.error(t("decideFailed"));
      } catch {
        toast.error(t("decideUnknown"));
      }
    },
    [getToken, toast, t],
  );

  const onDecide = useCallback(
    async (proposalId: string, req: ApprovalDecisionRequest) => {
      setBusy((b) => ({ ...b, [proposalId]: true }));
      let result: ApprovalDecisionResult | null = null;
      try {
        result = await decideApproval(await getToken(), proposalId, req);
        const { outcome, status, note } = result;
        // A material modify stays pending + revises the payload — refetch to show the new args.
        if (outcome === "modify" && note === "reconfirm") {
          const revised = await getApproval(await getToken(), proposalId);
          setApprovals((list) =>
            (list ?? []).map((a) =>
              a.proposal_id === proposalId ? revised : a,
            ),
          );
          setResolutions((r) => ({
            ...r,
            [proposalId]: { outcome, status, note },
          }));
        } else {
          // approve / deny / already-handled — reflect the DURABLE outcome (A6-D-3), never error.
          setResolutions((r) => ({
            ...r,
            [proposalId]: { outcome, status, note },
          }));
          // Re-read the handled half so the same sentence survives the next page load. This
          // is the durable record catching up with the card that is already showing it.
          setHandled(await fetchHandledApprovals(await getToken()));
        }
      } catch {
        // An answer that arrived stands. Only what the page reads after it failed then.
        await (result === null ? settleLostAnswer(proposalId) : load());
      } finally {
        setBusy((b) => ({ ...b, [proposalId]: false }));
      }
    },
    [getToken, load, settleLostAnswer],
  );

  if (approvals === null) {
    return (
      <Stack gap={3}>
        <SkeletonBlock className="h-24" />
        <SkeletonBlock className="h-24" />
      </Stack>
    );
  }

  // A proposal decided in this session is still in the pending list we loaded; the handled
  // list has it too. Show it once, in the pending slot, so the card does not jump on answer.
  const pendingIds = new Set(approvals.map((a) => a.proposal_id));
  const recent = handled.filter((a) => !pendingIds.has(a.proposal_id));

  const card = (approval: ApprovalOut) => (
    <ApprovalCard
      key={approval.proposal_id}
      approval={approval}
      personaName={personaNames[approval.persona_id] ?? approval.persona_id}
      resolution={resolutions[approval.proposal_id] ?? null}
      busy={busy[approval.proposal_id] ?? false}
      onDecide={(req) => onDecide(approval.proposal_id, req)}
    />
  );

  return (
    <Stack gap={6}>
      {approvals.length === 0 ? (
        <EmptyState
          icon={<ShieldCheck className="size-6" />}
          title={t("emptyTitle")}
          description={t("emptyBody")}
        />
      ) : (
        <Stack gap={3}>{approvals.map(card)}</Stack>
      )}

      {recent.length > 0 ? (
        <Stack gap={3}>
          <div>
            <h2 className="type-heading">{t("handledTitle")}</h2>
            <p className="type-caption text-muted-foreground">
              {t("handledBody")}
            </p>
          </div>
          {recent.map(card)}
        </Stack>
      ) : null}
    </Stack>
  );
}
