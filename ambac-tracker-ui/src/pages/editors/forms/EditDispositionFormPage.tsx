"use client"

import { useListCustomerReturns } from "@/hooks/customerReturns";
import { DECISION_LABEL } from "@/lib/quality-labels"
import { ReasonActionButton } from "@/components/common/ReasonActionButton";
import { MultiPicker } from "@/components/ui/multi-picker";
import { Combobox } from "@/components/ui/combobox";
import { useMemo, useState } from "react"
import { toast } from "sonner"
import { useForm, type Resolver } from "react-hook-form"
import { zodResolver } from "@hookform/resolvers/zod"
import { enumLabel, formatDate } from "@/lib/date-only"
import { StatusBadge } from "@/components/ui/status-badge"
import { useParams, useNavigate, Link } from "@tanstack/react-router"
import { useInfiniteQuery, infiniteQueryOptions, useQueryClient, useQueries, useQuery, queryOptions } from "@tanstack/react-query"

import { getCookie } from "@/lib/utils"
import { api, type PaginatedUserSelectList } from "@/lib/api/generated"
import { Button } from "@/components/ui/button"
import {
    Form,
    FormControl,
    FormField,
    FormItem,
    FormLabel,
    FormMessage,
} from "@/components/ui/form"
import { Textarea } from "@/components/ui/textarea"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Separator } from "@/components/ui/separator"
import { ArrowLeft, Loader2, AlertTriangle, ExternalLink, CheckCircle, FileText, Boxes } from "lucide-react"

import { ReportButton } from "@/components/reports/ReportButton"
import { SecondPersonCosignDialog } from "@/components/second-person-cosign-dialog"
import { ScrapConfirmDialog } from "@/components/quality/ScrapConfirmDialog"
import { ConcessionFields } from "@/components/quality/ConcessionFields"
import { usePermissionSet } from "@/hooks/useMyPermissions"
import { useRetrieveDisposition } from "@/hooks/useRetrieveDisposition"
import { invalidateAfterNcrChange } from "@/hooks/ncrs"
import { EntityDocumentsEditor } from "@/components/documents/EntityDocumentsEditor"
import { useRetrievePart } from "@/hooks/parts"
import { useQualityReports } from "@/hooks/useQualityReports"
import { useRetrieveContentTypes } from "@/hooks/useRetrieveContentTypes"
import { DocumentUploader } from "@/pages/editors/forms/DocumentUploader"
import { schemas } from "@/lib/api/generated"
import type { Schema } from "@/lib/api/types"
import { isFieldRequired } from "@/lib/zod-config"
import { apiErrorMessage } from "@/lib/api/describeApiError";
import {
    CoreScrapFields, coreScrapBody, coreScrapReady, emptyCoreScrap, type CoreScrapValue,
} from "@/components/reman/CoreScrapFields";

// Use generated schema - error messages handled by global error map
const formSchema = schemas.QuarantineDispositionRequest.pick({
    current_state: true,
    disposition_type: true,
    severity: true,
    assigned_to: true,
    description: true,
    resolution_notes: true,
    resolution_performed_by: true,
    containment_action: true,
    containment_completed: true,
    containment_performed_by: true,
    requires_customer_approval: true,
    customer_approval_received: true,
    customer_approval_reference: true,
    customer_approval_date: true,
    part: true,
    quality_reports: true,
})

// Use strict OpenAPI request type (zodios passthrough widens fields to unknown)
type FormValues = Pick<
    Schema<"QuarantineDispositionRequest">,
    | "current_state"
    | "disposition_type"
    | "severity"
    | "assigned_to"
    | "description"
    | "resolution_notes"
    | "resolution_performed_by"
    | "containment_action"
    | "containment_completed"
    | "containment_performed_by"
    | "requires_customer_approval"
    | "customer_approval_received"
    | "customer_approval_reference"
    | "customer_approval_date"
    | "part"
    | "quality_reports"
>

// Pre-compute required fields for labels
const required = {
    current_state: isFieldRequired(formSchema.shape.current_state),
    disposition_type: isFieldRequired(formSchema.shape.disposition_type),
    severity: isFieldRequired(formSchema.shape.severity),
    assigned_to: isFieldRequired(formSchema.shape.assigned_to),
    description: isFieldRequired(formSchema.shape.description),
    resolution_notes: isFieldRequired(formSchema.shape.resolution_notes),
    part: isFieldRequired(formSchema.shape.part),
    quality_reports: isFieldRequired(formSchema.shape.quality_reports),
}

// Label maps for enums with custom display text
const currentStateLabels: Record<string, string> = {
    OPEN: "Open",
    IN_PROGRESS: "In Progress",
    CLOSED: "Closed",
}

const dispositionTypeLabels: Record<string, string> = DECISION_LABEL

const employeeOptionsInfinite = () =>
    infiniteQueryOptions<PaginatedUserSelectList, Error>({
        queryKey: ["employee-options"],
        queryFn: ({ pageParam = 0 }) => api.api_Employees_Options_list({ queries: { offset: pageParam as number } }),
        getNextPageParam: (lastPage, pages) => lastPage.results.length === 100 ? pages.length * 100 : undefined,
        initialPageParam: 0,
    });

const dispositionReportOptions = (id: string) =>
    queryOptions({
        queryKey: ["quality-reports", "detail", id] as const,
        queryFn: () => api.api_QualityReports_retrieve({ params: { id } }),
    })

const dispositionPartOptions = (id: string) =>
    queryOptions({
        queryKey: ["parts", "detail", id] as const,
        queryFn: () => api.api_Parts_retrieve({ params: { id } }),
    })

export default function EditDispositionFormPage() {
    const params = useParams({ strict: false })
    const navigate = useNavigate()
    const queryClient = useQueryClient()

    // Edit only: a decision is opened under an NCR (Raise NCR), never here (R3).
    const dispositionId = params.id

    const { data: disposition, isLoading: dispositionLoading } = useRetrieveDisposition(dispositionId)
    const partId = disposition?.part
    // "Return to customer unrepaired" is offered only on a customer's returned unit.
    const { data: asReturn } = useListCustomerReturns(
        partId ? { returned_part: String(partId) } : undefined, !!partId);
    const isReturnedUnit = (asReturn?.results?.length ?? 0) > 0;

    // Fetch part data for context panel
    const { data: part } = useRetrievePart(
        { params: { id: partId! } },
        { enabled: !!partId }
    )

    // Fetch employees for dropdowns
    const { data: employeePages, isLoading: employeesLoading } = useInfiniteQuery(employeeOptionsInfinite())
    const employees = employeePages?.pages.flatMap((p) => p.results) ?? []

    // Fetch content types for document upload
    const { data: contentTypes } = useRetrieveContentTypes({})
    const dispositionContentType = contentTypes?.find(
        (ct: any) => ct.model === "quarantinedisposition" && ct.app_label === "Tracker"
    )

    // Inspection records for the picker
    const [qualityReportSearch, setQualityReportSearch] = useState("")
    const { data: qualityReportsData } = useQualityReports({ limit: 100, search: qualityReportSearch })
    // The picker searches the first 100 records, so the disposition's own report(s) may
    // not be among them — and then their labels fell back to raw ids. Fetch them by id
    // and merge, so they always show by number.
    const ownReportIds: string[] = (disposition?.quality_reports ?? []).map(String)
    const ownReports = useQueries({
        queries: ownReportIds.map((id) => dispositionReportOptions(id)),
        combine: (results) => results.map((r) => r.data).filter((r): r is NonNullable<typeof r> => !!r),
    })
    const qualityReports = ownReports.concat(
        (qualityReportsData?.results ?? []).filter((r) => !ownReportIds.includes(r.id)))
    const { data: ownPart } = useQuery({
        ...dispositionPartOptions(disposition?.part ? String(disposition.part) : ""),
        enabled: !!disposition?.part,
    })

    // Popover states

    // Search states for employee filtering


    // Values derived from loaded disposition (edit mode). Feeding these to
    // useForm via the `values` prop is what makes shadcn/Radix <Select>s
    // reflect the loaded value — form.reset() inside a useEffect races with
    // the controlled Select's initial mount and leaves the trigger stuck on
    // its placeholder even though RHF state is correct.
    const editValues = useMemo<FormValues | undefined>(() => {
        if (!disposition) return undefined
        return {
            part: disposition.part ?? null,
            current_state: disposition.current_state ?? "OPEN",
            disposition_type: disposition.disposition_type,
            severity: disposition.severity ?? "MAJOR",
            assigned_to: disposition.assigned_to,
            description: disposition.description ?? "",
            resolution_notes: disposition.resolution_notes ?? "",
            resolution_performed_by: disposition.resolution_performed_by ?? null,
            containment_action: disposition.containment_action ?? "",
            containment_completed: false,
            containment_performed_by: disposition.containment_performed_by ?? null,
            requires_customer_approval: disposition.requires_customer_approval ?? false,
            customer_approval_received: disposition.customer_approval_received ?? false,
            customer_approval_reference: disposition.customer_approval_reference ?? "",
            customer_approval_date: disposition.customer_approval_date,
            quality_reports: disposition.quality_reports ?? [],
        } as FormValues
    }, [disposition])

    // Form setup
    const form = useForm<FormValues, any, FormValues>({
        resolver: zodResolver(formSchema) as Resolver<FormValues, any, FormValues>,
        // eslint-disable-next-line local/no-double-cast-via-unknown -- RHF defaultValues: required enum fields must start unset; cast needed to satisfy strict FormValues type
        defaultValues: {
            part: null,
            current_state: "OPEN",
            disposition_type: undefined,
            severity: "MAJOR",
            assigned_to: undefined,
            description: "",
            resolution_notes: "",
            resolution_performed_by: null,
            containment_action: "",
            containment_completed: false,
            containment_performed_by: null,
            requires_customer_approval: false,
            customer_approval_received: false,
            customer_approval_reference: "",
            customer_approval_date: undefined,
            quality_reports: [],
        } as unknown as FormValues,
        values: editValues,
    })

    const { control, handleSubmit, formState: { isSubmitting }, watch } = form
    const watchDispositionType = watch("disposition_type")
    // Scrapping a core whose order requires destruction records how (user ruling
    // 2026-12-15); a disposition's scrap is a nonconformance, so no reason picker.
    const [coreScrap, setCoreScrap] = useState<CoreScrapValue>(emptyCoreScrap)
    const askDestruction = watchDispositionType === "SCRAP"
        && watchDispositionType !== disposition?.disposition_type && !!disposition?.core_destroy_required
    const showCustomerApproval = watchDispositionType === "USE_AS_IS" || watchDispositionType === "REPAIR"
    // What a decision rests on doesn't change after it (the server refuses it): the
    // concession, unless a new decision is being made with its own.
    const isDecided = !!disposition?.disposition_type
    const concessionLocked = isDecided && watchDispositionType === disposition?.disposition_type

    // Display label for an employee. Prefer the server-computed full_name
    // (which already falls back to username/email), so users without a
    // first/last name set don't render as blank rows.
    const empLabel = (emp: typeof employees[number]) =>
        emp.full_name?.trim() || `${emp.first_name ?? ""} ${emp.last_name ?? ""}`.trim() || emp.email || emp.username || "Unknown"



    // Changing the disposition_type on an existing disposition is an AUTHORIZED
    // decision (AS9100/ISO 8.7, 21 CFR 820.90) — it goes through the co-signable
    // `decide` action, not a bare PATCH (the field is read-only on update). A
    // caller who holds approve_disposition authorizes directly; otherwise they
    // collect a second-person co-signature.
    const canApproveDisposition = usePermissionSet().has("approve_disposition")
    // A decision carried out, on a part or a lot, is final: Change isn't offered; a QA
    // manager may correct a wrong entry (the server refuses where it can't come back).
    const decisionFinal = !!disposition?.decision_final
    const [correctTo, setCorrectTo] = useState<"" | (typeof schemas.DispositionTypeEnum.options)[number]>("")
    const [correctRef, setCorrectRef] = useState("")
    // A correction to Scrap on a destroy order records the destruction, as a decision does.
    const [correctScrap, setCorrectScrap] = useState<CoreScrapValue>(emptyCoreScrap)
    const [cosignOpen, setCosignOpen] = useState(false)
    const [docsOpen, setDocsOpen] = useState(false)
    const [cosignError, setCosignError] = useState<string | null>(null)
    const [cosignPending, setCosignPending] = useState(false)
    const [pendingDecision, setPendingDecision] = useState<FormValues | null>(null)

    const csrf = () => ({ "X-CSRFToken": getCookie("csrftoken") ?? "" })
    const extractError = (err: any) =>
        apiErrorMessage(err) || err?.response?.data?.message || err?.message || "Failed to update disposition"

    // Everything except the decision and the state: those move only through
    // `decide` and `close` (the approval lock refuses them on a plain edit). After
    // a decide, the form's current_state is stale, so it is never echoed back.
    // Once decided, the concession is Decide's (it records the reference with the
    // decision) and isn't echoed back either.
    const savePatch = async (values: FormValues) => {
        // What is wrong — description, severity, containment — is the NCR's, edited on
        // its page; an edit here sends only the disposition's own fields.
        const {
            disposition_type, current_state, description: _desc, severity: _sev,
            containment_action: _ca, containment_completed: _cc, containment_performed_by: _cp, ...all
        } = values
        const {
            requires_customer_approval: _r, customer_approval_received: _c,
            customer_approval_reference: _ref, customer_approval_date: _d, ...undecided
        } = all
        const rest = disposition_type ? undecided : all
        await api.api_QuarantineDispositions_partial_update(rest, {
            params: { id: dispositionId! },
            headers: csrf(),
        })
        if (current_state === "CLOSED" && disposition?.current_state !== "CLOSED") {
            await api.api_QuarantineDispositions_close_create(undefined, {
                params: { id: dispositionId! },
                headers: csrf(),
            })
        }
    }

    // The NCR's other parts — this disposition's own part is the page itself.
    const alsoOnNcr = (disposition?.affected_parts ?? []).filter((p) => String(p.id) !== String(disposition?.part ?? ""))

    // Authorize the disposition_type decision via the co-signable `decide` action.
    const authorizeDecision = async (values: FormValues, cosign?: { email: string; password: string }, note?: string) => {
        // `decide` requires a real disposition type; the form's field allows ""
        // and undefined. Both call sites are already behind `typeChanged`, which
        // tests `!!values.disposition_type` -- this states that invariant instead
        // of casting it away, so a future caller that skips the guard fails
        // loudly rather than having the request rejected client-side.
        const dispositionType = values.disposition_type
        if (!dispositionType) {
            throw new Error("authorizeDecision called without a disposition_type")
        }
        return api.api_QuarantineDispositions_decide_create({
            disposition_type: dispositionType,
            customer_approval_reference: values.customer_approval_reference || undefined,
            customer_approval_date: values.customer_approval_date || undefined,
            ...(askDestruction ? coreScrapBody(coreScrap, { category: false, destruction: true }) : {}),
            ...(note ? { notes: note } : {}),
            ...(cosign ? { cosign_email: cosign.email, cosign_password: cosign.password } : {}),
        }, { params: { id: dispositionId! }, headers: csrf() })
    }

    // Scrap can't be taken back casually, so it confirms.
    const [decisionGate, setDecisionGate] = useState<{ values: FormValues; kind: "scrap" } | null>(null)
    const [pendingNote, setPendingNote] = useState<string | undefined>(undefined)

    const onSubmit = async (values: FormValues) => {
        const changing = !!values.disposition_type
            && values.disposition_type !== disposition?.disposition_type
        if (changing && values.disposition_type === "SCRAP") {
            if (askDestruction && !coreScrapReady(coreScrap, { category: false, destruction: true })) {
                toast.error("Record how the unit was destroyed — its order requires it.")
                return
            }
            setDecisionGate({ values, kind: "scrap" })
            return
        }
        // A carried-out Scrap or Return isn't changed here: it is final, corrected by a QA
        // manager (Correct decision below; user ruling 2026-12-15).
        await proceed(values)
    }

    // Form submission (after any confirm above)
    const proceed = async (values: FormValues, note?: string) => {
        // Closing is checked by the server, which names every blocker at once (decision,
        // containment, annotations). A client check for one of them pre-empted that, so
        // the inspector fixed one thing, tried again, and met the next.

        const typeChanged =
            !!values.disposition_type
            && values.disposition_type !== disposition?.disposition_type

        // Can't authorize it yourself → collect a co-signature, then replay.
        if (typeChanged && !canApproveDisposition) {
            setPendingDecision(values)
            setPendingNote(note)
            setCosignError(null)
            setCosignOpen(true)
            return
        }

        try {
            if (!dispositionId) return
            const decided = typeChanged ? await authorizeDecision(values, undefined, note) : null
            // A decision that closes the record (Not a nonconformance) leaves nothing
            // to edit — the lock refuses the follow-up save, which showed a
            // successful close as an error (walk 2026-10-22).
            if (decided?.current_state !== "CLOSED") await savePatch(values)
            toast.success(decided?.current_state === "CLOSED" ? "Disposition closed" : "Disposition updated")
            void invalidateAfterNcrChange(queryClient)  // the decision is its NCR's too
        } catch (err: any) {
            console.error("API Error:", err)
            toast.error(extractError(err))
        }
    }

    // A co-signer authorized the decision → run decide with their credentials,
    // then save the rest of the form.
    const handleCosignConfirm = async (creds: { email: string; password: string }) => {
        if (!pendingDecision || !dispositionId) return
        setCosignPending(true)
        setCosignError(null)
        try {
            const decided = await authorizeDecision(pendingDecision, creds, pendingNote)
            if (decided?.current_state !== "CLOSED") await savePatch(pendingDecision)
            setCosignOpen(false)
            setPendingDecision(null)
            toast.success("Disposition updated")
            void invalidateAfterNcrChange(queryClient)  // the decision is its NCR's too
        } catch (err: any) {
            // Surface the server's own co-sign error (throttled / wrong person /
            // not permitted / missing concession) verbatim.
            setCosignError(extractError(err))
        } finally {
            setCosignPending(false)
        }
    }

    // Loading state
    if (dispositionLoading || employeesLoading) {
        return (
            <div className="flex h-full items-center justify-center p-6">
                <Loader2 className="h-4 w-4 animate-spin mr-2" />
                <p className="text-sm text-muted-foreground">Loading disposition...</p>
            </div>
        )
    }

    return (
        <div className="min-h-screen bg-background">
            {/* Header */}
            <div className="border-b bg-background/95 backdrop-blur supports-[backdrop-filter]:bg-background/60">
                <div className="container flex h-14 items-center gap-4 px-4 md:px-6">
                    <Button variant="ghost" size="sm" onClick={() => navigate({ to: "/production/dispositions" })}>
                        <ArrowLeft className="h-4 w-4 mr-2" />
                        Back
                    </Button>
                    <Separator orientation="vertical" className="h-6" />
                    <div className="flex items-center gap-2">
                        <h1 className="text-lg font-semibold">
                            {`Disposition ${disposition?.disposition_number ?? ""}`.trim()}
                        </h1>
                        {disposition && (
                            <>
                                <StatusBadge status={disposition.current_state ?? ""} label={enumLabel(disposition.current_state)} />
                                {disposition.severity && (
                                    <StatusBadge status={disposition.severity}
                                        label={disposition.severity_display ?? enumLabel(disposition.severity)} />
                                )}
                                {disposition.current_state === "CLOSED" && canApproveDisposition && (
                                    <ReasonActionButton
                                        label="Reopen"
                                        title={`Reopen ${disposition.disposition_number ?? "this disposition"}`}
                                        description={<>Closed by mistake: it is in progress again, to be re-decided or completed
                                            again. The decision stands until then — a scrapped part stays scrapped unless you
                                            re-decide it. Your reason is kept on the record and in the notes.</>}
                                        placeholder="Why — e.g. closed the wrong NCR"
                                        done="Disposition reopened."
                                        run={(reason) => api.api_QuarantineDispositions_reopen_create({ reason }, { params: { id: String(disposition.id) } })}
                                    />
                                )}
                            </>
                        )}
                    </div>
                    {dispositionId && (
                        <div className="ml-auto flex items-center gap-2">
                            {/* The report is the NCR's; a decision on no NCR has none to print. */}
                            {disposition?.ncr && (
                                <ReportButton
                                    reportType="ncr_report"
                                    label="NCR Report"
                                    params={{ id: String(disposition.ncr) }}
                                />
                            )}
                            {/* The removable tag for the held part itself (ISO 9001 8.7.1);
                                its permanent label carries no status. */}
                            {ownPart && ["QUARANTINED", "ON_HOLD", "REWORK_NEEDED", "SCRAPPED"]
                                .includes(String(ownPart.part_status)) && (
                                <ReportButton
                                    reportType="hold_tag"
                                    label="Hold tag"
                                    params={{ part_id: String(ownPart.id) }}
                                />
                            )}
                            {/* The report accepts only use-as-is and repair dispositions. */}
                            {(disposition?.disposition_type === "USE_AS_IS" ||
                              disposition?.disposition_type === "REPAIR") && (
                                <ReportButton
                                    reportType="deviation_request"
                                    label="Deviation Request"
                                    params={{ id: dispositionId }}
                                />
                            )}
                        </div>
                    )}
                </div>
            </div>

            {/* Main Content - Split Layout */}
            <div className="container py-8 px-4 md:px-6">
                <div className="grid gap-8 lg:grid-cols-3">
                    {/* Form Section (2/3 width) */}
                    <div className="lg:col-span-2">
                        <Card>
                            <CardHeader>
                                <CardTitle>Disposition Details</CardTitle>
                            </CardHeader>
                            <CardContent>
                                <Form {...form}>
                                    <form onSubmit={handleSubmit(onSubmit)} className="space-y-6">
                                        {/* Annotation status alert */}
                                        {disposition?.annotation_status?.has_pending && (
                                            <Alert variant="destructive">
                                                <AlertTriangle className="h-4 w-4" />
                                                <AlertTitle>3D Annotations Required</AlertTitle>
                                                <AlertDescription className="space-y-2">
                                                    <p>
                                                        {disposition.annotation_status.pending_count} inspection record(s) require 3D annotations
                                                        before this disposition can be closed.
                                                    </p>
                                                    <Link to="/annotator" search={{ reports: (disposition.quality_reports ?? []).map(String).join(",") || undefined }}>
                                                        <Button variant="outline" size="sm" className="gap-2">
                                                            <ExternalLink className="h-4 w-4" />
                                                            Go to Annotator
                                                        </Button>
                                                    </Link>
                                                </AlertDescription>
                                            </Alert>
                                        )}

                                        {/* State & Type Row */}
                                        <div className="grid gap-4 md:grid-cols-2">
                                            <FormField
                                                control={control}
                                                name="current_state"
                                                render={({ field }) => (
                                                    <FormItem>
                                                        <FormLabel required={required.current_state}>Current State</FormLabel>
                                                        <Select key={field.value ?? "empty"} onValueChange={field.onChange} value={field.value ?? ""}>
                                                            <FormControl>
                                                                <SelectTrigger>
                                                                    <SelectValue placeholder="Select state" />
                                                                </SelectTrigger>
                                                            </FormControl>
                                                            <SelectContent>
                                                                {schemas.CurrentStateEnum.options.map((state) => (
                                                                    <SelectItem key={state} value={state}>
                                                                        {currentStateLabels[state] ?? state}
                                                                    </SelectItem>
                                                                ))}
                                                            </SelectContent>
                                                        </Select>
                                                        <FormMessage />
                                                    </FormItem>
                                                )}
                                            />

                                            <FormField
                                                control={control}
                                                name="disposition_type"
                                                render={({ field }) => (
                                                    <FormItem>
                                                        <FormLabel required={required.disposition_type}>Disposition Type</FormLabel>
                                                        <Select key={(field.value as string | undefined) ?? "empty"} onValueChange={field.onChange} value={(field.value as string | undefined) ?? ""}
                                                                disabled={decisionFinal}>
                                                            <FormControl>
                                                                <SelectTrigger>
                                                                    <SelectValue placeholder="Select type" />
                                                                </SelectTrigger>
                                                            </FormControl>
                                                            <SelectContent>
                                                                {schemas.DispositionTypeEnum.options
                                                                    .filter((type) => type !== "RETURN_TO_CUSTOMER" || isReturnedUnit
                                                                        || field.value === "RETURN_TO_CUSTOMER")
                                                                    .map((type) => (
                                                                    <SelectItem key={type} value={type}>
                                                                        {dispositionTypeLabels[type] ?? type}
                                                                    </SelectItem>
                                                                ))}
                                                            </SelectContent>
                                                        </Select>
                                                        {decisionFinal && (
                                                            <p className="text-xs text-muted-foreground">
                                                                Carried out on {disposition?.material_lot_number
                                                                    ? `lot ${disposition.material_lot_number}`
                                                                    : disposition?.part_erp_id ?? "the part"}. To change it,
                                                                raise a new disposition.
                                                            </p>
                                                        )}
                                                        {disposition?.supplier_caused != null && (
                                                            <p className="text-xs text-muted-foreground">
                                                                Rejected after acceptance — supplier-caused:{" "}
                                                                <span className="font-medium text-foreground">
                                                                    {disposition.supplier_caused ? "Yes" : "No"}
                                                                </span>
                                                                {disposition.supplier_caused
                                                                    ? " (counts on the supplier's scorecard)."
                                                                    : " (not counted against the supplier)."}
                                                            </p>
                                                        )}
                                                        <FormMessage />
                                                    </FormItem>
                                                )}
                                            />
                                        </div>

                                        {/* A wrong entry: the QA manager's correction. */}
                                        {decisionFinal && canApproveDisposition && disposition && (
                                            <div className="flex flex-wrap items-end gap-2 rounded-md border p-3">
                                                <div className="space-y-1">
                                                    <span className="text-sm font-medium">Correct decision to</span>
                                                    <Select value={correctTo} onValueChange={(v) => setCorrectTo(v as typeof correctTo)}>
                                                        <SelectTrigger className="w-56"><SelectValue placeholder="Choose" /></SelectTrigger>
                                                        <SelectContent>
                                                            {(disposition.material_lot
                                                                ? (["USE_AS_IS", "SCRAP", "RETURN_TO_SUPPLIER"] as const)
                                                                : (["REWORK", "REPAIR", "USE_AS_IS", "SCRAP", "RETURN_TO_SUPPLIER",
                                                                    ...(isReturnedUnit ? ["RETURN_TO_CUSTOMER"] as const : [])] as const))
                                                                .filter((t) => t !== disposition.disposition_type)
                                                                .map((t) => (
                                                                    <SelectItem key={t} value={t}>{dispositionTypeLabels[t] ?? t}</SelectItem>
                                                                ))}
                                                        </SelectContent>
                                                    </Select>
                                                </div>
                                                {(correctTo === "USE_AS_IS" || correctTo === "REPAIR") && (
                                                    <div className="space-y-1">
                                                        <span className="text-sm font-medium">Concession reference</span>
                                                        <Textarea rows={1} className="w-56" value={correctRef}
                                                                  onChange={(e) => setCorrectRef(e.target.value)} />
                                                    </div>
                                                )}
                                                {correctTo === "SCRAP" && disposition.core_destroy_required && (
                                                    <CoreScrapFields value={correctScrap} onChange={setCorrectScrap}
                                                                     category={false} destruction idPrefix="correct-destroy" />
                                                )}
                                                {correctTo && (
                                                    <ReasonActionButton
                                                        label="Correct decision"
                                                        title={`Correct ${disposition.disposition_number ?? "this decision"}`}
                                                        description={<>The first decision is undone on the lot and the new one
                                                            applied. Allowed only while nothing has happened to the lot since;
                                                            kept on the record as a correction, with your reason.</>}
                                                        placeholder="Why — e.g. picked the wrong outcome"
                                                        done="Decision corrected."
                                                        run={(reason) => api.api_QuarantineDispositions_correct_decision_create(
                                                            { disposition_type: correctTo, reason,
                                                              customer_approval_reference: correctRef,
                                                              ...(correctTo === "SCRAP" && disposition.core_destroy_required
                                                                  ? coreScrapBody(correctScrap, { category: false, destruction: true })
                                                                  : {}) },
                                                            { params: { id: String(disposition.id) } })}
                                                    />
                                                )}
                                            </div>
                                        )}

                                        {/* The NCR this decides part of: what's wrong is said there. */}
                                        {disposition?.ncr && (
                                            <div className="rounded-md border bg-muted/30 p-3 text-sm space-y-1">
                                                <div className="flex items-center gap-2">
                                                    <span className="font-medium">Decides part of</span>
                                                    <Link to="/quality/ncrs/$ncrId" params={{ ncrId: String(disposition.ncr) }}
                                                          search={{ from_disposition: String(disposition.id) }}
                                                          className="font-mono link">
                                                        {disposition.ncr_number}
                                                    </Link>
                                                    {disposition.severity && (
                                                        <StatusBadge status={disposition.severity} label={disposition.severity_display ?? enumLabel(disposition.severity)} />
                                                    )}
                                                </div>
                                                {disposition.description && (
                                                    <p className="whitespace-pre-wrap text-muted-foreground">{disposition.description}</p>
                                                )}
                                                <p className="text-xs text-muted-foreground">
                                                    {disposition.containment_completed_at
                                                        ? `Containment recorded by ${disposition.containment_completed_by_name || "—"}.`
                                                        : "Containment not recorded yet."}
                                                    {" "}What's wrong, its severity and containment are edited on the NCR.
                                                </p>
                                            </div>
                                        )}

                                        {/* Assigned To */}
                                        <FormField
                                            control={control}
                                            name="assigned_to"
                                            render={({ field }) => (
                                                <FormItem className="flex flex-col">
                                                    <FormLabel required={required.assigned_to}>Assigned To</FormLabel>
                                                    <FormControl>
                                                        <Combobox
                                                            value={field.value == null ? null : String(field.value)}
                                                            onChange={(v) => v && field.onChange(Number(v))}
                                                            options={employees.map((emp) => ({ value: String(emp.id), label: empLabel(emp) }))}
                                                            placeholder="Select employee"
                                                            searchPlaceholder="Search..."
                                                            emptyText="No employees found."
                                                        />
                                                    </FormControl>
                                                    <FormMessage />
                                                </FormItem>
                                            )}
                                        />

                                        {/* The concession (one pattern with NCR decide). */}
                                        {showCustomerApproval && (
                                            <div className="space-y-3">
                                                <ConcessionFields
                                                    decision={String(watchDispositionType)}
                                                    reference={watch("customer_approval_reference") ?? ""}
                                                    onReference={(v) => form.setValue("customer_approval_reference", v, { shouldDirty: true })}
                                                    date={watch("customer_approval_date")}
                                                    onDate={(v) => form.setValue("customer_approval_date", v, { shouldDirty: true })}
                                                    locked={concessionLocked}
                                                />
                                                {/* Document upload for customer approval evidence */}
                                                {dispositionId && dispositionContentType && (
                                                    <div className="pt-2 border-t">
                                                        <DocumentUploader
                                                            objectId={dispositionId}
                                                            contentType={String(dispositionContentType.id)}
                                                            documentTypeCode="CUST_APPR"
                                                            title="Attach Approval Evidence"
                                                            compact
                                                        />
                                                    </div>
                                                )}
                                            </div>
                                        )}

                                        {askDestruction && (
                                            <CoreScrapFields value={coreScrap} onChange={setCoreScrap}
                                                             category={false} destruction idPrefix="disposition-destroy" />
                                        )}

                                        {/* Resolution Notes */}
                                        <FormField
                                            control={control}
                                            name="resolution_notes"
                                            render={({ field }) => (
                                                <FormItem>
                                                    <FormLabel required={required.resolution_notes}>Resolution Notes</FormLabel>
                                                    <FormControl>
                                                        <Textarea placeholder="Add resolution notes..." className="resize-none" {...field} />
                                                    </FormControl>
                                                    <FormMessage />
                                                </FormItem>
                                            )}
                                        />

                                        {/* Resolution: who did the work (optional); who recorded it is stamped on close */}
                                        <div className="grid gap-4 md:grid-cols-2">
                                            <FormField
                                                control={control}
                                                name="resolution_performed_by"
                                                render={({ field }) => (
                                                    <FormItem className="flex flex-col">
                                                        <FormLabel>Resolution performed by <span className="text-muted-foreground">(if not you)</span></FormLabel>
                                                        <FormControl>
                                                            <Combobox
                                                                value={field.value == null ? null : String(field.value)}
                                                                onChange={(v) => field.onChange(v ? Number(v) : null)}
                                                                options={employees.map((emp) => ({ value: String(emp.id), label: empLabel(emp) }))}
                                                                placeholder="Select employee"
                                                                searchPlaceholder="Search..."
                                                                emptyText="No employees found."
                                                                clearLabel="Nobody else"
                                                            />
                                                        </FormControl>
                                                        <FormMessage />
                                                    </FormItem>
                                                )}
                                            />
                                            <div className="flex flex-col justify-end text-sm text-muted-foreground">
                                                {disposition?.resolution_completed_at
                                                    ? `Resolution recorded on ${formatDate(disposition.resolution_completed_at)}`
                                                    : "Closing the disposition records who resolved it, and when."}
                                            </div>
                                        </div>

                                        {/* Quality Reports */}
                                        <FormField
                                            control={control}
                                            name="quality_reports"
                                            render={({ field }) => (
                                                <FormItem className="flex flex-col">
                                                    <FormLabel required={required.quality_reports}>Inspection Records</FormLabel>
                                                    <MultiPicker
                                                        label="Inspection records"
                                                        hideLabel
                                                        items={qualityReports.map((qr) => ({
                                                            id: qr.id,
                                                            label: qr.report_number ?? "Report",
                                                            description: [
                                                                qr.part_display || null,
                                                                qr.created_at ? formatDate(qr.created_at) : null,
                                                                qr.status,
                                                            ].filter(Boolean).join(" · "),
                                                        }))}
                                                        selected={field.value ?? []}
                                                        onChange={field.onChange}
                                                        onSearch={setQualityReportSearch}
                                                        placeholder="Select inspection records"
                                                        searchPlaceholder="Search inspection records..."
                                                        emptyHint="No inspection records found."
                                                    />
                                                    <FormMessage />
                                                </FormItem>
                                            )}
                                        />

                                        {/* Submit Button */}
                                        <div className="flex justify-end gap-2 pt-4 border-t">
                                            <Button type="button" variant="outline" onClick={() => navigate({ to: "/production/dispositions" })}>
                                                Cancel
                                            </Button>
                                            <Button type="submit" disabled={isSubmitting}>
                                                {isSubmitting ? (
                                                    <>
                                                        <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                                                        Updating...
                                                    </>
                                                ) : (
                                                    "Update Disposition"
                                                )}
                                            </Button>
                                        </div>
                                    </form>
                                </Form>
                            </CardContent>
                        </Card>
                    </div>

                    {/* Context Panel (1/3 width) */}
                    <div className="space-y-4">
                        {/* Part Information Card */}
                        {part && (
                            <Card>
                                <CardHeader className="pb-2">
                                    <CardTitle className="text-sm">Part Information</CardTitle>
                                </CardHeader>
                                <CardContent className="space-y-2 text-sm">
                                    <div className="flex justify-between">
                                        <span className="text-muted-foreground">ERP ID:</span>
                                        <span className="font-mono">{part.ERP_id}</span>
                                    </div>
                                    <div className="flex justify-between">
                                        <span className="text-muted-foreground">Type:</span>
                                        <span>{part.part_type_name}</span>
                                    </div>
                                    <div className="flex justify-between">
                                        <span className="text-muted-foreground">Status:</span>
                                        <StatusBadge status={part.part_status ?? ""} label={enumLabel(part.part_status)} />
                                    </div>
                                    {part.order_name && (
                                        <div className="flex justify-between">
                                            <span className="text-muted-foreground">Order:</span>
                                            <span>{part.order_name}</span>
                                        </div>
                                    )}
                                </CardContent>
                            </Card>
                        )}

                        {/* The other parts on this disposition's NCR, each with its own decision. */}
                        {alsoOnNcr.length > 0 && (
                            <Card>
                                <CardHeader className="pb-2">
                                    <CardTitle className="text-sm flex items-center gap-2">
                                        <Boxes className="h-4 w-4" />
                                        Also on {disposition?.ncr_number}
                                    </CardTitle>
                                </CardHeader>
                                <CardContent className="space-y-1 text-sm">
                                    {alsoOnNcr.map((p) => (
                                        <div key={p.id} className="flex justify-between items-center gap-2 rounded bg-muted/40 px-2 py-1">
                                            {/* IDs stay whole ("INJ-ESC-" / "002" broke mid-ID). */}
                                            <span className="whitespace-nowrap font-mono text-xs">{p.erp_id}</span>
                                            <div className="flex items-center gap-1.5">
                                                {p.disposition_id && (
                                                    <Link
                                                        to="/production/dispositions/$id/edit"
                                                        params={{ id: String(p.disposition_id) }}
                                                        className="whitespace-nowrap text-xs underline-offset-2 hover:underline"
                                                    >
                                                        {p.disposition_number}
                                                        {p.disposition_type ? ` · ${dispositionTypeLabels[p.disposition_type] ?? p.disposition_type}` : ""}
                                                    </Link>
                                                )}
                                                {/* The part's own status, labelled: the chips alternated
                                                    red and outline with no visible reason. */}
                                                {p.awaiting_decision ? (
                                                    <StatusBadge status="PENDING" label="Awaiting decision" />
                                                ) : (
                                                    <StatusBadge status={p.part_status ?? ""} label={enumLabel(p.part_status)} />
                                                )}
                                            </div>
                                        </div>
                                    ))}
                                </CardContent>
                            </Card>
                        )}

                        {/* Quality Reports Card */}
                        {disposition?.quality_reports && disposition.quality_reports.length > 0 && (
                            <Card>
                                <CardHeader className="pb-2">
                                    <CardTitle className="text-sm">Inspection Records ({disposition.quality_reports.length})</CardTitle>
                                </CardHeader>
                                <CardContent className="space-y-2">
                                    {disposition.quality_reports.map((qrId: string) => {
                                        const qr = qualityReports.find((r) => r.id === qrId)
                                        // Prefer the human report number (QR-2026-…) over the raw
                                        // UUID; the UUID is all we have if the QR isn't in the
                                        // currently-loaded (search-limited) list, but we can still
                                        // link by id.
                                        const label = qr?.report_number ?? "Inspection record"
                                        return (
                                            <Link
                                                key={qrId}
                                                to="/details/$model/$id"
                                                params={{ model: "QualityReports", id: qrId }}
                                                className="flex justify-between items-center gap-2 rounded-md border p-2 text-sm hover:bg-muted/50"
                                            >
                                                <span className="flex items-center gap-1.5 font-mono text-primary">
                                                    <ExternalLink className="h-3.5 w-3.5 shrink-0" />
                                                    {label}
                                                </span>
                                                {qr && (
                                                    <StatusBadge status={qr.status ?? ""} label={enumLabel(qr.status)} />
                                                )}
                                            </Link>
                                        )
                                    })}
                                </CardContent>
                            </Card>
                        )}

                        {/* 3D Annotation Status Card */}
                        {disposition && (
                            <Card>
                                <CardHeader className="pb-2">
                                    <CardTitle className="text-sm">3D Annotations</CardTitle>
                                </CardHeader>
                                <CardContent>
                                    {disposition.annotation_status?.has_pending ? (
                                        <div className="space-y-2">
                                            <div className="flex items-center gap-2 text-destructive">
                                                <AlertTriangle className="h-4 w-4" />
                                                <span className="text-sm">{disposition.annotation_status.pending_count} pending</span>
                                            </div>
                                            <Link to="/annotator" search={{ reports: (disposition.quality_reports ?? []).map(String).join(",") || undefined }}>
                                                <Button size="sm" variant="outline" className="w-full gap-2">
                                                    <ExternalLink className="h-4 w-4" />
                                                    Go to Annotator
                                                </Button>
                                            </Link>
                                        </div>
                                    ) : (
                                        <div className="flex items-center gap-2 text-success">
                                            <CheckCircle className="h-4 w-4" />
                                            <span className="text-sm">All complete</span>
                                        </div>
                                    )}
                                </CardContent>
                            </Card>
                        )}

                        {/* Documents Card — read through the shared editor (the disposition
                            payload carries no documents; this card used to test a field the
                            API never sent, so it never rendered). */}
                        {dispositionId && (
                            <Card>
                                <CardHeader className="pb-2">
                                    <CardTitle className="text-sm">Documents</CardTitle>
                                </CardHeader>
                                <CardContent>
                                    <Button type="button" variant="outline" size="sm" className="w-full"
                                            onClick={() => setDocsOpen(true)}>
                                        <FileText className="h-4 w-4 mr-2" />
                                        View or attach documents
                                    </Button>
                                    <EntityDocumentsEditor
                                        contentTypeModel="quarantinedisposition"
                                        objectId={dispositionId}
                                        label={disposition?.disposition_number ?? "Disposition"}
                                        description="Evidence for this disposition: photos, rework records, customer concessions."
                                        open={docsOpen}
                                        onOpenChange={setDocsOpen}
                                    />
                                </CardContent>
                            </Card>
                        )}

                    </div>
                </div>
            </div>

            {/* Scrap ends the part's life here — confirm it. */}
            <ScrapConfirmDialog
                open={decisionGate?.kind === "scrap"}
                onOpenChange={(o) => { if (!o) setDecisionGate(null) }}
                what={disposition?.part_erp_id ?? "this part"}
                onConfirm={() => {
                    const v = decisionGate?.values
                    setDecisionGate(null)
                    if (v) void proceed(v)
                }}
            />

            <SecondPersonCosignDialog
                open={cosignOpen}
                onOpenChange={(v) => {
                    setCosignOpen(v)
                    if (!v) { setCosignError(null); setPendingDecision(null) }
                }}
                title="Authorize disposition decision"
                description={
                    pendingDecision?.disposition_type
                        ? `Recording a "${dispositionTypeLabels[pendingDecision.disposition_type] ?? pendingDecision.disposition_type}" disposition needs approval authority. An authorized colleague can co-sign here; the decision is recorded under their name.`
                        : "This disposition decision needs approval authority."
                }
                emailLabel="Approver email"
                confirmationText="I authorize this disposition decision."
                confirmLabel="Authorize"
                error={cosignError}
                pending={cosignPending}
                onConfirm={handleCosignConfirm}
            />
        </div>
    )
}
