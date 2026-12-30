// Edit a work order's schedule-relevant attributes from the Gantt (Phase 4):
// priority, release date, due date, and quantity (adds/cancels parts). Re-solve to apply.
import type { WorkOrderHold } from "@/components/workorders/WorkOrderHoldBanner";
import { ClearHoldDialog } from "@/components/workorders/ClearHoldDialog";
import { useEffect, useState } from "react";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { MakeupPanel } from "@/components/workorders/MakeupPanel";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import {
  useWorkOrder,
  useUpdateWorkOrder,
  useSetWorkOrderQuantity,
  useHoldWorkOrder,
  useReleaseWorkOrder,
  useCancelWorkOrder,
  useReleaseReadiness,
  useReleaseForScheduling,
  useUnreleaseForScheduling,
  useOptimizationConfig,
  type ReleaseCheck,
} from "@/hooks/useScheduling";

type Props = { workOrderId: string | null; onOpenChange: (o: boolean) => void };

const dstr = (v: unknown) => (typeof v === "string" ? v.slice(0, 10) : "");

const PRIORITY_LABEL: Record<number, string> = { 1: "Urgent", 2: "High", 3: "Normal", 4: "Low" };
const priorityName = (p: number) => PRIORITY_LABEL[p] ?? String(p);

const NO_RELEASE = "Releasing work orders is for planners, production managers, shift leads and engineering.";
const NO_CLEAR_HOLD = "Clearing a hold is for shift leads, production managers and QA.";

export function EditWorkOrderDialog({ workOrderId, onOpenChange }: Props) {
  const { data, isLoading } = useWorkOrder(workOrderId);
  const update = useUpdateWorkOrder();
  const setQty = useSetWorkOrderQuantity();
  const hold = useHoldWorkOrder();
  const releaseHold = useReleaseWorkOrder();
  const cancel = useCancelWorkOrder();
  const { data: readiness } = useReleaseReadiness(workOrderId);
  const { data: config } = useOptimizationConfig();
  const release = useReleaseForScheduling();
  const unrelease = useUnreleaseForScheduling();
  const wo = data;
  const onHold = !!wo?.current_hold;
  const released = !!wo?.released_at;
  // Under "auto" the gate never filters, so releasing is bookkeeping the planner
  // doesn't need to see. Only surface the section where it changes the plan.
  const manualRelease = config?.release_mode === "manual";
  // Blockers the backend already refused once. Holding them here is what turns the
  // second click into an informed override rather than a repeat of the same request.
  const [blockers, setBlockers] = useState<ReleaseCheck[]>([]);
  const [overrideReason, setOverrideReason] = useState("");
  const [clearingHold, setClearingHold] = useState(false);

  const doRelease = () => {
    if (!workOrderId) return;
    release.mutate(
      { id: workOrderId, override_reason: overrideReason },
      {
        onSuccess: () => { setBlockers([]); setOverrideReason(""); },
        onError: (e: any) => {
          if (e?.response?.status === 409) setBlockers(e.response.data?.blockers ?? []);
        },
      }
    );
  };

  const [priority, setPriority] = useState("");
  const perms = usePermissionSet();
  const canPrioritise = perms.has("change_workorder_priority");
  // Releasing / withdrawing a release, and clearing a hold, are gated on their own
  // permissions (user rulings 2026-11-16) — shown, but not usable, without them.
  const mayRelease = perms.has("release_workorder");
  const mayClearHold = perms.has("clear_workorder_hold");
  // `expected_start` is the solver's earliest-start bound, NOT the release gate — with
  // a real Release action on this dialog now, calling it "release date" would read as
  // the same thing twice.
  const [earliestStart, setEarliestStart] = useState("");
  const [due, setDue] = useState("");
  const [quantity, setQuantity] = useState("");
  // The server refuses a priority change without a reason (it's recorded with the
  // change), so the dialog asks for one as the work order form does.
  const [priorityReason, setPriorityReason] = useState("");

  useEffect(() => {
    if (!wo) return;
    setPriority(wo.priority != null ? String(wo.priority) : "");
    setEarliestStart(dstr(wo.expected_start));
    setDue(dstr(wo.expected_completion));
    setQuantity(wo.quantity != null ? String(wo.quantity) : "");
    setPriorityReason("");
  }, [wo]);

  const priorityChanged = !!wo && priority.trim() !== "" && Number(priority) !== wo.priority;
  // An empty box is no answer, not 0: Number("") is 0, and saving it cancelled the job.
  const quantityBlank = quantity.trim() === "";

  const save = async () => {
    if (!workOrderId || !wo || quantityBlank) return;
    const q = Number(quantity);
    const quantityChanged = Number.isFinite(q) && q >= 0 && q !== wo.quantity;
    // 0 parts started cancels the work order: asked, never assumed.
    if (quantityChanged && q === 0 && !(await confirmAction({
      title: "Cancel this work order?",
      description: "No parts started means cancelling it: its unstarted parts are cancelled, and any already in work stay on the floor for you to move, rework or scrap.",
      confirmLabel: "Cancel work order",
      cancelLabel: "Keep it",
      destructive: true,
    }))) return;
    const patch: Record<string, unknown> = {};
    if (priorityChanged) {
      patch.priority = Number(priority);
      patch.priority_reason = priorityReason.trim();
    }
    patch.expected_start = earliestStart || null;
    patch.expected_completion = due || null;
    // Close only once the save lands: a refusal toasts, and closing straight away made
    // it easy to miss that nothing was saved.
    update.mutate({ id: workOrderId, ...patch }, {
      onSuccess: () => {
        if (quantityChanged) {
          setQty.mutate({ id: workOrderId, quantity: q });
        }
        onOpenChange(false);
      },
    });
  };

  return (
    <Dialog open={workOrderId != null} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>Edit work order{wo?.ERP_id ? ` · ${wo.ERP_id}` : ""}</DialogTitle>
          <DialogDescription>
            Changes apply to the plan and take effect on the next Solve. Changing parts
            started adds parts (increase) or cancels unstarted parts (decrease); the order
            quantity{wo?.target_good_quantity != null ? ` (${wo.target_good_quantity})` : ""} stays as planned.
          </DialogDescription>
        </DialogHeader>

        {isLoading || !wo ? (
          <p className="text-sm text-muted-foreground">Loading…</p>
        ) : (
          <div className="grid grid-cols-2 gap-3">
            <div className="grid gap-1">
              <Label className="text-xs" title="Lower = higher priority">Priority</Label>
              {/* Reprioritising is planning authority (user ruling 2026-11-12). */}
              <Input type="number" value={priority} onChange={(e) => setPriority(e.target.value)}
                disabled={!canPrioritise}
                title={canPrioritise ? undefined : "Changing priority is a planning call — ask a planner or production manager."} />
            </div>
            <div className="grid gap-1">
              <Label className="text-xs" title="Parts started on this work order">Parts started</Label>
              <Input type="number" min="0" value={quantity} onChange={(e) => setQuantity(e.target.value)}
                aria-invalid={quantityBlank} />
              {quantityBlank && (
                <p className="text-xs text-destructive">Enter the parts started — 0 cancels the work order.</p>
              )}
            </div>
            <div className="grid gap-1">
              <Label className="text-xs" title="The solver won't start this work order before this date">
                Earliest start
              </Label>
              <Input type="date" value={earliestStart}
                     onChange={(e) => setEarliestStart(e.target.value)} />
            </div>
            <div className="grid gap-1">
              <Label className="text-xs">Due date</Label>
              <Input type="date" value={due} onChange={(e) => setDue(e.target.value)} />
            </div>
            {priorityChanged && (
              <div className="col-span-2 grid gap-1">
                <Label className="text-xs" htmlFor="priority-reason">
                  Why change priority from {priorityName(wo.priority ?? 3)} to {priorityName(Number(priority))}?
                </Label>
                <Textarea id="priority-reason" value={priorityReason}
                          placeholder="e.g. Customer line down — committed delivery moved up"
                          onChange={(e) => setPriorityReason(e.target.value)} />
                <p className="text-xs text-muted-foreground">
                  Recorded with the change, so the reason is on file when someone asks later.
                </p>
              </div>
            )}
          </div>
        )}

        {wo && workOrderId && <MakeupPanel workOrderId={workOrderId} />}

        {wo && manualRelease && (
          <div className="rounded-md border p-3 text-sm">
            <div className="flex items-center justify-between gap-2">
              <span className="font-medium">
                {released ? "Released for scheduling" : "Not released"}
              </span>
              {released ? (
                <Button
                  size="sm" variant="outline"
                  onClick={async () => {
                    if (!workOrderId) return;
                    // Under manual release the next solve drops its remaining work from
                    // the plan; with parts already on the floor, say so first.
                    const started = wo.workorder_status === "IN_PROGRESS";
                    const msg = started
                      ? "Work has started on this order. Withdrawing the release takes its remaining work off the plan at the next solve — the parts on the floor stop being scheduled. Release it again to bring them back. Withdraw?"
                      : "Withdraw the release? The next solve takes this order off the plan until it is released again.";
                    if (await confirmAction({ title: "Withdraw the release?", description: msg, confirmLabel: "Withdraw" })) {
                      unrelease.mutate(workOrderId);
                    }
                  }}
                  disabled={unrelease.isPending || !mayRelease}
                  title={mayRelease ? undefined : NO_RELEASE}
                >
                  Withdraw release
                </Button>
              ) : (
                <Button
                  size="sm"
                  onClick={doRelease}
                  // Once refused, the same request without a reason is refused again —
                  // require the justification before re-offering the button.
                  disabled={
                    !mayRelease ||
                    release.isPending ||
                    (blockers.length > 0 && overrideReason.trim() === "")
                  }
                  title={mayRelease ? undefined : NO_RELEASE}
                >
                  {blockers.length ? "Release anyway" : "Release"}
                </Button>
              )}
            </div>

            {released && wo.release_override_reason && (
              <p className="mt-2 text-xs text-warning">
                Released over a failing check: {wo.release_override_reason}
              </p>
            )}

            {!released && readiness && (
              <ul className="mt-2 space-y-1 text-xs">
                {readiness.blockers.map((b) => (
                  <li key={b.code} className="text-destructive">
                    ✕ {b.detail}
                  </li>
                ))}
                {readiness.warnings.map((w) => (
                  <li key={w.code} className="text-warning">
                    ! {w.detail}
                  </li>
                ))}
                {readiness.ok && readiness.warnings.length === 0 && (
                  <li className="text-muted-foreground">Ready to release.</li>
                )}
              </ul>
            )}

            {/* The gate is advisory: a refused release re-offers with a reason box
                rather than a dead end, and the reason is stored on the work order. */}
            {!released && blockers.length > 0 && (
              <div className="mt-2 grid gap-1">
                <Label className="text-xs">Reason for releasing anyway</Label>
                <Input
                  value={overrideReason}
                  placeholder="e.g. routing lands Thursday"
                  onChange={(e) => setOverrideReason(e.target.value)}
                />
              </div>
            )}
          </div>
        )}

        <ClearHoldDialog
          open={clearingHold}
          onOpenChange={setClearingHold}
          hold={(wo?.current_hold as WorkOrderHold | null) ?? null}
          pending={releaseHold.isPending}
          onConfirm={(notes) => workOrderId && releaseHold.mutate(
            { id: workOrderId, notes }, { onSuccess: () => setClearingHold(false) })}
        />
        {wo && (
          <div className="flex flex-wrap gap-2 border-t pt-3">
            {onHold ? (
              <Button
                variant="outline" size="sm"
                onClick={() => setClearingHold(true)}
                disabled={releaseHold.isPending || !mayClearHold}
                title={mayClearHold ? undefined : NO_CLEAR_HOLD}
              >
                Release hold
              </Button>
            ) : (
              <Button
                variant="outline" size="sm"
                onClick={() => workOrderId && hold.mutate({ id: workOrderId, reason: "OTHER" })}
                disabled={hold.isPending}
              >
                Put on hold
              </Button>
            )}
            <Button
              variant="destructive" size="sm"
              onClick={async () => {
                if (workOrderId && await confirmAction({
                  title: "Cancel this work order?",
                  description: "Cancel this work order? It drops from the schedule.",
                  confirmLabel: "Cancel work order",
                  cancelLabel: "Keep it",
                  destructive: true,
                })) {
                  cancel.mutate(workOrderId, { onSuccess: () => onOpenChange(false) });
                }
              }}
              disabled={cancel.isPending}
            >
              Cancel work order
            </Button>
          </div>
        )}

        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>Close</Button>
          <Button onClick={save} disabled={isLoading || !wo || quantityBlank || update.isPending || setQty.isPending || (priorityChanged && !priorityReason.trim())}>
            {update.isPending || setQty.isPending ? "Saving…" : "Save"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
