/**
 * Search contracts for the routes that read query params.
 *
 * Each of these pages previously called `useSearch({ strict: false })` and cast
 * the result to a hand-written type. That cast asserts a shape over content the
 * user controls — the URL — so a malformed or hand-edited param reached page
 * code typed as something it isn't, and failed later at whatever consumed it.
 * These declare the shape once, on the route, so the router validates before the
 * component mounts and `useSearch` returns a genuinely typed object.
 *
 * Same strict/lenient split as `operator-runtime-search`: ids are `.uuid()` and
 * throw, because a wrong id means acting on the wrong record; free-text and
 * cosmetic filters use `.catch(undefined)` so a damaged link degrades to the
 * unfiltered view rather than an error page.
 *
 * No `.default()` anywhere — the router serialises defaults back into the URL,
 * which would start appending params to links that don't carry them today.
 */
import { z } from "zod";
import { schemas } from "@/lib/api/generated";

/** `/production/dispositions/new` — an old link's part, carried to Raise NCR as it redirects. */
export const DispositionSearch = z.object({
    partId: z.string().uuid().optional(),
});
export type DispositionSearchParams = z.infer<typeof DispositionSearch>;

/** `/quality/capas/new` — comma-separated QualityReport ids to attach.
 *  Left as a plain string: the page splits and filters it, and one bad id in a
 *  list shouldn't block raising the CAPA. */
export const CreateCapaSearch = z.object({
    quality_reports: z.string().optional(),
    /** Comma-separated NCR ids the CAPA is raised for — an NCR's Raise CAPA links it. */
    ncrs: z.string().optional().catch(undefined),
    /** A drafted problem statement — Defect Records fills it from the view it was opened on. */
    problem: z.string().optional().catch(undefined),
});
export type CreateCapaSearchParams = z.infer<typeof CreateCapaSearch>;

/** Work order page — `?start=<part>` opens Start Work with that part ticked: how a
 *  scanned part serial lands (user decision 2026-10-20). */
export const WorkOrderDetailSearch = z.object({
    start: z.string().uuid().optional().catch(undefined),
});
export type WorkOrderDetailSearchParams = z.infer<typeof WorkOrderDetailSearch>;

/** Work order control — `?step=` opens it filtered to one step's parts (how the QA
 *  inbox's operation and first-piece rows land on the work, not the bare order). */
export const WorkOrderControlSearch = z.object({
    step: z.string().uuid().optional().catch(undefined),
});
export type WorkOrderControlSearchParams = z.infer<typeof WorkOrderControlSearch>;

/** Annotator — `?reports=<id,id>` opens it scoped to those quality reports (how a
 *  disposition's "Go to Annotator" lands on its own reports, not the tenant's). */
export const AnnotatorSearch = z.object({
    reports: z.string().optional().catch(undefined),
});
export type AnnotatorSearchParams = z.infer<typeof AnnotatorSearch>;

/** Process flow viewer — `?id=` selects the process to render. */
export const ProcessFlowSearch = z.object({
    id: z.string().uuid().optional(),
    /** A step to open in the side panel — how Data Management's step rows land here. */
    step: z.string().uuid().optional().catch(undefined),
});
export type ProcessFlowSearchParams = z.infer<typeof ProcessFlowSearch>;

/** `/quality/ncrs/new` — parts to raise it over, comma-separated ids (WO control's
 *  "Raise NCR" passes the parts it has selected). */
export const CreateNcrSearch = z.object({
    parts: z.string().optional().catch(undefined),
    /** Where Cancel goes back to — an in-app path (WO control passes its own). */
    from: z.string().regex(/^\/(?!\/)/).optional().catch(undefined),
});
export type CreateNcrSearchParams = z.infer<typeof CreateNcrSearch>;

/** `/quality/ncrs/$ncrId` — arrived from one of its decisions: the page offers the way back. */
export const NcrDetailSearch = z.object({
    from_disposition: z.string().uuid().optional().catch(undefined),
});

/** `/quality/ncrs` — the view (Open / Awaiting CAPA decision / All); any other key is a
 *  list filter the editor seeds from the URL (`state`, `created_at__lt`, …), kept as is. */
export const NcrListSearch = z.object({
    view: z.enum(["open", "mine", "decision", "capa", "all"]).optional().catch(undefined),
}).passthrough();
export type NcrListSearchParams = z.infer<typeof NcrListSearch>;

/** `/quality/capas` — list filters arriving from a supplier or dashboard link.
 *
 *  `supplier` is `.uuid()` *and* `.catch(undefined)`: the endpoint declares a
 *  uuid, so a malformed one has to be dropped here or it is forwarded into a 400
 *  and the page renders "Couldn't load capas" over a filter the user never
 *  typed. Catching turns a stale link into the unfiltered list, which is what a
 *  list filter should degrade to.
 *
 *  `capa_type` validates against the generated enum rather than a copy of the
 *  choice list -- the schema now carries one, so there is nothing to duplicate
 *  and nothing to go stale. A value outside it is dropped instead of forwarded
 *  into a 400 that renders as "Couldn't load capas" over a filter the user
 *  never typed. */
export const CapaListSearch = z.object({
    supplier: z.string().uuid().optional().catch(undefined),
    capa_type: schemas.CapaTypeEnum.optional().catch(undefined),
});
export type CapaListSearchParams = z.infer<typeof CapaListSearch>;

/** `/signup` — invitation token. Opaque (not a UUID), and an invalid one has to
 *  reach the page so it can show "this invite is no longer valid". */
export const SignupSearch = z.object({
    token: z.string().optional(),
});
export type SignupSearchParams = z.infer<typeof SignupSearch>;

/** `/approvals/history` — deep links from dashboards preselect a status tab.
 *
 *  `status` validates against the generated enum, so a renamed or stale status
 *  in a saved link falls back to "all" instead of being handed to the API.
 *  Replaces a hand-rolled validator that did `search.status as string`. */
export const ApprovalsHistorySearch = z.object({
    status: schemas.ApprovalStatusEnum.optional().catch(undefined),
    myRequests: z.coerce.boolean().optional().catch(undefined),
});
export type ApprovalsHistorySearchParams = z.infer<typeof ApprovalsHistorySearch>;

/** New calibration record — `?equipment=` opens it on that gauge (from the calibration
 *  dashboard's overdue / due-soon rows). */
export const CalibrationRecordNewSearch = z.object({
    equipment: z.string().uuid().optional().catch(undefined),
});

/** New quality report — `?part=&step=` opens it on that part at that step (the operator
 *  home's "Flag" on the step they just finished). */
export const QualityReportNewSearch = z.object({
    part: z.string().uuid().optional().catch(undefined),
    step: z.string().uuid().optional().catch(undefined),
});

/** Capacity — `?tab=simulator&part_type=&quantity=&due=` opens "Could we take this
 *  order?" prefilled (from an order line's Check capacity). */
/** Documents list — `?needsMyApproval=true` opens it on what waits for the viewer, as
 *  the documents dashboard's banner links it. */
export const DocumentsListSearch = z.object({
    needsMyApproval: z.boolean().optional().catch(undefined),
});

export const CapacitySearch = z.object({
    tab: z.enum(["heatmap", "releases", "simulator"]).optional().catch(undefined),
    part_type: z.string().uuid().optional().catch(undefined),
    quantity: z.coerce.number().int().positive().optional().catch(undefined),
    due: z.string().regex(/^\d{4}-\d{2}-\d{2}$/).optional().catch(undefined),
    /** Horizon to open on — Purchasing's "Material outlook" link asks for 24. */
    months: z.coerce.number().int().optional().catch(undefined),
});

