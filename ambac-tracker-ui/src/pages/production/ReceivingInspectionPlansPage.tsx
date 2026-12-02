import { useState } from "react";
import { queryOptions, useQuery } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { toast } from "sonner";
import { ModelEditorPage, createColumnHelper } from "@/pages/editors/ModelEditorPage";
import { api } from "@/lib/api/generated";
import type { Schema } from "@/lib/api/types";
import type { components } from "@/lib/api/generated-types";
import { Button } from "@/components/ui/button";
import { Label } from "@/components/ui/label";
import {
  Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription, DialogFooter,
} from "@/components/ui/dialog";
import { PackagePlus, Settings } from "lucide-react";
import { useCreateReceivingPlan } from "@/hooks/useReceivingPlans";
import { StockItemCombobox, stockItemFields, useStockItems } from "@/components/receiving/StockItemCombobox";

const receivingPlansOptions = (queries: Record<string, unknown>) =>
  queryOptions({
    queryKey: ["receiving-plans", queries] as const,
    queryFn: () =>
      api.api_Steps_list({ queries }) as Promise<components["schemas"]["PaginatedStepsList"]>,
  });

const col = createColumnHelper<Schema<"Steps">>();

/**
 * Receiving Inspection Plans (RIPs) — purchased-material incoming inspection, for a
 * bought part type or a raw material, process-free. Each row is a standalone RECEIVING step; configuring it
 * opens the same characteristics + sampling editors as the flow canvas. In-process
 * RECEIVING steps belong to their process and are excluded server-side.
 *
 * Lists via the paginated `Steps/receiving_plans` endpoint through ModelEditorPage,
 * so paging / search / sort behave like every other list in the app.
 */
function useReceivingPlansList(params: { offset: number; limit: number; ordering?: string; search?: string }) {
  // Standalone (process-free) RECEIVING steps via the standard, auto-paginated Steps
  // list endpoint — `standalone=true` + `step_type=RECEIVING` (no custom action).
  const queries: Record<string, unknown> = {
    offset: params.offset, limit: params.limit, step_type: "RECEIVING", standalone: true,
  };
  if (params.ordering) queries.ordering = params.ordering;
  if (params.search) queries.search = params.search;
  return useQuery(receivingPlansOptions(queries));
}

export function ReceivingInspectionPlansPage() {
  const navigate = useNavigate();
  const createPlan = useCreateReceivingPlan();
  const [dialogOpen, setDialogOpen] = useState(false);
  // "m:<id>" / "p:<id>" — a raw material or a bought part (StockItemCombobox's encoding).
  const [item, setItem] = useState<string>("");
  const stockItems = useStockItems();

  const handleCreate = () => {
    if (!item) return;
    const { material, material_type } = stockItemFields(item);
    createPlan.mutate(
      material ? { material } : { part_type: material_type },
      {
        onSuccess: (step: { id?: string }) => {
          toast.success("Receiving plan created");
          setDialogOpen(false);
          setItem("");
          if (step?.id) navigate({ to: "/production/receiving-plans/$stepId", params: { stepId: String(step.id) } });
        },
        onError: () => toast.error("Could not create receiving plan"),
      },
    );
  };

  return (
    <>
      <ModelEditorPage
        title="Receiving Inspection Plans"
        modelName="Steps"
        useList={useReceivingPlansList}
        extraToolbarContent={
          <Button aria-haspopup="dialog" size="sm" onClick={() => setDialogOpen(true)}>
            <PackagePlus className="h-4 w-4 mr-1" /> New Plan
          </Button>
        }
        sortOptions={[
          { label: "Name (A–Z)", value: "name" },
          { label: "Part type", value: "part_type__name" },
          { label: "Material", value: "material__name" },
        ]}
        columns={[
          col({ header: "Plan", renderCell: (s) => <span className="font-medium">{s.name}</span> }),
          // A plan inspects a bought part or a raw material — never both.
          col({
            header: "Inspects",
            renderCell: (s) => s.part_type_name
              ?? (s.material_name ? <span>{s.material_name} <span className="text-xs text-muted-foreground">material</span></span> : "—"),
          }),
        ]}
        renderActions={(s) => (
          <Button
            variant="outline"
            size="sm"
            onClick={() => navigate({ to: "/production/receiving-plans/$stepId", params: { stepId: String(s.id) } })}
          >
            <Settings className="h-4 w-4 mr-1" /> Configure
          </Button>
        )}
        showDetailsLink={false}
        // The list is hard-scoped to standalone RECEIVING steps in useList, so the
        // generic Steps filter dropdowns (step_type / standalone) would be redundant
        // and confusing — suppress the metadata-driven filter UI.
        disableMetadata
      />

      <Dialog open={dialogOpen} onOpenChange={setDialogOpen}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>New Receiving Inspection Plan</DialogTitle>
            <DialogDescription>
              Pick what this plan inspects on receipt — a bought part, or a raw material such as bar
              stock or seals.
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-1.5 py-1">
            <Label htmlFor="rip-item">Material or part</Label>
            <StockItemCombobox id="rip-item" items={stockItems} value={item || null}
              onChange={(v) => setItem(v ?? "")} />
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setDialogOpen(false)}>Cancel</Button>
            <Button disabled={!item || createPlan.isPending} onClick={handleCreate}>
              {createPlan.isPending ? "Creating…" : "Create"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
