"use client";

import { ShieldCheck } from "lucide-react";
import { useTranslations } from "next-intl";
import { useCallback, useEffect, useRef, useState } from "react";

import { useAuth } from "@/auth";
import { Stack } from "@/components/layout";
import { EmptyState } from "@/components/patterns/empty-state";
import { ErrorState } from "@/components/patterns/error-state";
import { SkeletonBlock } from "@/components/patterns/loading";
import { useToast } from "@/components/patterns/toast";
import { Button } from "@/components/ui/button";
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

/** The card's state after a change that has to be confirmed once more. */
const ASKED_AGAIN: CardResolution = {
  outcome: "modify",
  status: "pending",
  note: "reconfirm",
};

/** Whether nothing ran and the action now has a version that this page has not shown. */
function showsNewVersion({ outcome, note }: ApprovalDecisionResult): boolean {
  return note === "changed" || (outcome === "modify" && note === "reconfirm");
}

/** Whether the arguments that were sent are the ones of this version of the action. */
function isUnchanged(
  approval: ApprovalOut,
  { edited_arguments: sent }: ApprovalDecisionRequest,
): boolean {
  return Object.entries(sent ?? {}).every(
    ([key, value]) =>
      JSON.stringify(approval.arguments[key]) === JSON.stringify(value),
  );
}

/** Whether the edit that was just sent is the version the record holds now. */
function holdsEdit(
  recorded: ApprovalOut,
  req: ApprovalDecisionRequest,
): boolean {
  return (
    req.decision === "modify" && recorded.edited && isUnchanged(recorded, req)
  );
}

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
    Record<string, CardResolution | null>
  >({});
  const [busy, setBusy] = useState<Record<string, boolean>>({});
  // The approvals whose answer got lost and whose record could not be read since.
  const [unread, setUnread] = useState<Record<string, boolean>>({});
  // Nothing could be read yet: that is not the same as nothing waiting.
  const [failed, setFailed] = useState(false);

  // Which list read is on screen, and how often the server may have changed an approval for
  // this page. An older list that lands late would bring back a card as it was before.
  const reads = useRef({ begun: 0, shown: 0, changes: 0 });

  const load = useCallback(async () => {
    const seen = reads.current;
    seen.begun += 1;
    const mine = seen.begun;
    try {
      let changes: number;
      let pending: ApprovalOut[];
      let recent: ApprovalOut[];
      do {
        changes = seen.changes;
        const token = await getToken();
        [pending, recent] = await Promise.all([
          fetchApprovals(token),
          fetchHandledApprovals(token),
        ]);
      } while (changes !== seen.changes); // answered meanwhile: read what is true now
      if (mine < seen.shown) return;
      seen.shown = mine;
      setApprovals(pending);
      setHandled(recent);
      setUnread({});
    } catch {
      // What is on screen stays. A first load that failed has a state of its own.
      if (seen.shown === 0) setFailed(true);
      else if (mine > seen.shown) toast.error(t("loadFailed"));
    }
  }, [getToken, toast, t]);

  useEffect(() => {
    void load();
  }, [load]);

  // W8: a task parking on the user (an approval) refetches the durable pending list (A6-R-4).
  useTaskSignal(() => void load());

  // R9-417: a failed request says nothing about the action, because the connection can
  // drop after it ran. The record knows, so it is asked before the person is told anything.
  // R9-431: it may hold the edit that was just sent, waiting for the second yes. When it
  // cannot be read, the card may show an old version, so it takes no answer until a read works.
  const settleLostAnswer = useCallback(
    async (proposalId: string, req: ApprovalDecisionRequest) => {
      let arrived = false;
      reads.current.changes += 1; // perhaps, so no list from before counts any more
      try {
        const recorded = await getApproval(await getToken(), proposalId);
        reads.current.changes += 1;
        setUnread((u) => ({ ...u, [proposalId]: false }));
        setApprovals((list) =>
          (list ?? []).map((a) =>
            a.proposal_id === proposalId ? recorded : a,
          ),
        );
        const again = recorded.status === "pending" && holdsEdit(recorded, req);
        arrived = recorded.status !== "pending" || again;
        if (arrived) {
          setResolutions((r) => ({
            ...r,
            [proposalId]: again ? ASKED_AGAIN : null,
          }));
        } else {
          toast.error(t("decideFailed"));
        }
      } catch {
        setUnread((u) => ({ ...u, [proposalId]: true }));
        toast.error(t("decideUnknown"));
      }
      return arrived;
    },
    [getToken, toast, t],
  );

  const onDecide = useCallback(
    async (approval: ApprovalOut, req: ApprovalDecisionRequest) => {
      const proposalId = approval.proposal_id;
      setBusy((b) => ({ ...b, [proposalId]: true }));
      let result: ApprovalDecisionResult | null = null;
      let arrived = true;
      try {
        result = await decideApproval(await getToken(), proposalId, req);
        reads.current.changes += 1;
        const { outcome, status, note } = result;
        // A material modify stays pending + revises the payload, and so did an edit made in
        // another tab (R9-405): refetch to show the new args before anyone says yes to them.
        if (showsNewVersion(result)) {
          setResolutions((r) => ({
            ...r,
            [proposalId]: { outcome, status, note },
          }));
          const revised = await getApproval(await getToken(), proposalId);
          setApprovals((list) =>
            (list ?? []).map((a) =>
              a.proposal_id === proposalId ? revised : a,
            ),
          );
        } else {
          // approve / deny / already-handled — reflect the DURABLE outcome (A6-D-3), never error.
          // Pressing "Approve with my changes" without a change is a plain approval.
          const edited = result.executed && !isUnchanged(approval, req);
          setResolutions((r) => ({
            ...r,
            [proposalId]: { outcome, status, note, edited },
          }));
          // Re-read the handled half so the same sentence survives the next page load. This
          // is the durable record catching up with the card that is already showing it.
          setHandled(await fetchHandledApprovals(await getToken()));
        }
      } catch {
        // An answer that arrived stands. Only what the page reads after it failed then.
        if (result === null) arrived = await settleLostAnswer(proposalId, req);
        else {
          // The change is stored, but the card still shows the version before it.
          if (showsNewVersion(result))
            setUnread((u) => ({ ...u, [proposalId]: true }));
          await load();
        }
      } finally {
        setBusy((b) => ({ ...b, [proposalId]: false }));
      }
      return arrived;
    },
    [getToken, load, settleLostAnswer],
  );

  if (approvals === null && failed) {
    return (
      <div role="alert">
        <ErrorState
          status="default"
          copy={{
            title: t("loadFailedTitle"),
            description: t("loadFailedBody"),
            action: (
              <Button
                onClick={() => {
                  setFailed(false);
                  void load();
                }}
              >
                {t("retry")}
              </Button>
            ),
          }}
        />
      </div>
    );
  }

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
      unread={unread[approval.proposal_id] ?? false}
      onDecide={(req) =>
        onDecide(approval, { ...req, version: approval.version })
      }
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
