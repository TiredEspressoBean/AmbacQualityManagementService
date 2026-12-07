"use client"

import { queryOptions, useQueries, useQuery } from "@tanstack/react-query"
import { api } from "@/lib/api/generated"
import { MultiPicker } from "@/components/ui/multi-picker";
import { Combobox } from "@/components/ui/combobox";
import { useState, useEffect } from "react"
import { toast } from "sonner"
import { useForm } from "react-hook-form"
import { zodResolver } from "@hookform/resolvers/zod"
import { z } from "zod"
import { format } from "date-fns"
import { useNavigate, useSearch } from "@tanstack/react-router"
import { ncrOptions } from "@/hooks/ncrs"

import { cn } from "@/lib/utils"
import { Button } from "@/components/ui/button"
import {
    Form,
    FormControl,
    FormDescription,
    FormField,
    FormItem,
    FormLabel,
    FormMessage,
} from "@/components/ui/form"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Textarea } from "@/components/ui/textarea"
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover"
import { Calendar as CalendarIcon, ArrowLeft } from "lucide-react"
import { Calendar } from "@/components/ui/calendar"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Checkbox } from "@/components/ui/checkbox"
import { Separator } from "@/components/ui/separator"
import { Link } from "@tanstack/react-router"

import { usePermissionSet } from "@/hooks/useMyPermissions"
import { useCreateCapa } from "@/hooks/useCreateCapa"
import { useCreateRcaRecord } from "@/hooks/useCreateRcaRecord"
import { useRetrieveUsers } from "@/hooks/useRetrieveUsers"
import { useRetrieveParts } from "@/hooks/parts"
import { useRetrieveSteps } from "@/hooks/useRetrieveSteps"
import { useRetrieveWorkOrders } from "@/hooks/useRetrieveWorkOrders"
import { useQualityReports } from "@/hooks/useQualityReports"
import { useRetrieveQuarantineDispositions } from "@/hooks/useRetrieveQuarantineDispositions"
import { schemas } from "@/lib/api/generated"
import { isFieldRequired } from "@/lib/zod-config"
import { ChevronDown, ChevronUp } from "lucide-react"
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible"
import { Input } from "@/components/ui/input"

// Get options from generated schemas, then create fresh enums for form validation
const CAPA_TYPE_OPTIONS = schemas.CapaTypeEnum.options
const CAPA_SEVERITY_OPTIONS = schemas.SeverityEnum.options
// Only supporting these two RCA methods for now (subset of schemas.RcaMethodEnum.options).
// Hard-coded as a tuple so z.enum() has a provably non-empty input. If the backend ever
// drops one of these from RcaMethodEnum, the assertion below fails at module load time
// instead of the form silently accepting stale values.
const RCA_METHOD_OPTIONS = ["FIVE_WHYS", "FISHBONE"] as const;
if (RCA_METHOD_OPTIONS.some(m => !schemas.RcaMethodEnum.options.includes(m))) {
    throw new Error("RCA_METHOD_OPTIONS drifted from schemas.RcaMethodEnum.options");
}

// Fresh zod enums to avoid type mismatch with Select component
const capaTypeEnum = z.enum(CAPA_TYPE_OPTIONS)
const capaSeverityEnum = z.enum(CAPA_SEVERITY_OPTIONS)
const rcaMethodEnum = z.enum(RCA_METHOD_OPTIONS)

const capaTypeLabels: Record<string, string> = {
    CORRECTIVE: "Corrective Action",
    PREVENTIVE: "Preventive Action",
    CUSTOMER_COMPLAINT: "Customer Complaint",
    INTERNAL_AUDIT: "Internal Audit Finding",
    SUPPLIER: "Supplier Issue",
}

const severityLabels: Record<string, string> = {
    CRITICAL: "Critical",
    MAJOR: "Major",
    MINOR: "Minor",
}

const rcaMethodLabels: Record<string, string> = {
    FIVE_WHYS: "5 Whys Analysis",
    FISHBONE: "Fishbone (Ishikawa) Diagram",
}

const formSchema = z.object({
    capa_type: capaTypeEnum,
    severity: capaSeverityEnum,
    problem_statement: z.string().min(1, "Problem statement is required"),
    immediate_action: z.string().nullish(),
    assigned_to: z.number().int().nullish(),
    due_date: z.date().nullish(),
    allow_self_verification: z.boolean().optional(),
    part: z.string().nullish(),
    step: z.string().nullish(),
    work_order: z.string().nullish(),
    quality_reports: z.array(z.string()).optional(),
    dispositions: z.array(z.string()).optional(),
    ncrs: z.array(z.string()).optional(),
    // RCA fields
    rca_method: rcaMethodEnum.nullish(),
    rca_problem_description: z.string().nullish(),
    // 5 Whys fields
    why_1_question: z.string().nullish(),
    why_1_answer: z.string().nullish(),
    why_2_question: z.string().nullish(),
    why_2_answer: z.string().nullish(),
    why_3_question: z.string().nullish(),
    why_3_answer: z.string().nullish(),
    why_4_question: z.string().nullish(),
    why_4_answer: z.string().nullish(),
    why_5_question: z.string().nullish(),
    why_5_answer: z.string().nullish(),
    identified_root_cause: z.string().nullish(),
    // Fishbone fields
    fishbone_problem_statement: z.string().nullish(),
    man_causes: z.string().nullish(),
    machine_causes: z.string().nullish(),
    material_causes: z.string().nullish(),
    method_causes: z.string().nullish(),
    measurement_causes: z.string().nullish(),
    environment_causes: z.string().nullish(),
    fishbone_root_cause: z.string().nullish(),
})

type FormValues = z.infer<typeof formSchema>

const required = {
    capa_type: isFieldRequired(formSchema.shape.capa_type),
    severity: isFieldRequired(formSchema.shape.severity),
    problem_statement: isFieldRequired(formSchema.shape.problem_statement),
}

// Search params type for URL query parameters
type CreateCapaSearchParams = {
    quality_reports?: string
    /** NCR ids (comma-separated) this CAPA is raised for. */
    ncrs?: string
    /** A drafted problem statement (Defect Records' Create CAPA). */
    problem?: string
}

// Simple debounce hook
function useDebounce<T>(value: T, delay: number): T {
    const [debouncedValue, setDebouncedValue] = useState<T>(value)

    useEffect(() => {
        const timer = setTimeout(() => setDebouncedValue(value), delay)
        return () => clearTimeout(timer)
    }, [value, delay])

    return debouncedValue
}

/** Permission backstop for every route into the create form.
 *
 *  Formally raising a CAPA requires `initiate_capa`, enforced server-side by
 *  `CAPAViewSet.action_permissions['create']`. Several pages link straight to
 *  /quality/capas/new (list page, quality dashboard, SPC page, detail-page
 *  field configs), so gating here rather than at each call site means a new
 *  entry point can't reintroduce the "fill in the whole form, eat a 403 on
 *  submit" path. Individual buttons are hidden too where it's cheap. */
const linkedReportOptions = (id: string) =>
    queryOptions({
        queryKey: ["quality-reports", "detail", id] as const,
        queryFn: () => api.api_QualityReports_retrieve({ params: { id } }),
    })

export function CreateCapaPage() {
    const { has, isLoading } = usePermissionSet()

    if (isLoading) return null
    if (!has("initiate_capa")) {
        return (
            <div className="mx-auto box-content max-w-3xl px-6 py-10">
                <Card>
                    <CardHeader>
                        <CardTitle>Not authorized</CardTitle>
                        <CardDescription>
                            Raising a CAPA requires the <b>initiate_capa</b> permission.
                            Formal CAPA initiation is limited to QA staff and
                            supervisors. Ask a QA Manager to raise it, or to grant
                            you the permission if this is part of your role.
                        </CardDescription>
                    </CardHeader>
                    <CardContent>
                        <Link to="/quality/capas">
                            <Button variant="outline" className="gap-2">
                                <ArrowLeft className="h-4 w-4" /> Back to CAPAs
                            </Button>
                        </Link>
                    </CardContent>
                </Card>
            </div>
        )
    }
    return <CreateCapaForm />
}

function CreateCapaForm() {
    const navigate = useNavigate()
    const { has } = usePermissionSet()
    const searchParams = useSearch({ strict: false }) as CreateCapaSearchParams

    // Immediate search values (what the user types)
    const [userSearch, setUserSearch] = useState("")
    const [partSearch, setPartSearch] = useState("")
    const [stepSearch, setStepSearch] = useState("")
    const [workOrderSearch, setWorkOrderSearch] = useState("")
    const [qualityReportSearch, setQualityReportSearch] = useState("")
    const [dispositionSearch, setDispositionSearch] = useState("")

    // Debounced search values (what hits the API) - 300ms delay
    const debouncedUserSearch = useDebounce(userSearch, 300)
    const debouncedPartSearch = useDebounce(partSearch, 300)
    const debouncedStepSearch = useDebounce(stepSearch, 300)
    const debouncedWorkOrderSearch = useDebounce(workOrderSearch, 300)
    const debouncedQualityReportSearch = useDebounce(qualityReportSearch, 300)
    const debouncedDispositionSearch = useDebounce(dispositionSearch, 300)

    // Parse quality_reports from URL query param (can be single ID or comma-separated IDs)
    const parseQualityReports = (): string[] => {
        const qr = searchParams.quality_reports
        if (!qr) return []
        // Handle if it's already an array (some routers do this)
        if (Array.isArray(qr)) {
            return qr.map(id => String(id)).filter(id => id.length > 0)
        }
        // Handle string (single ID or comma-separated)
        if (typeof qr === 'string') {
            return qr.split(',').map(id => id.trim()).filter(id => id.length > 0)
        }
        // Handle single value
        if (typeof qr === 'number' || typeof qr === 'string') {
            return [String(qr)]
        }
        return []
    }
    const initialQualityReports = parseQualityReports()

    // Use debounced values for API calls to avoid excessive requests
    const { data: users } = useRetrieveUsers({ search: debouncedUserSearch, limit: 50, user_type: "INTERNAL", is_active: true })
    const { data: parts } = useRetrieveParts({ search: debouncedPartSearch, limit: 50 })
    const { data: steps } = useRetrieveSteps({ search: debouncedStepSearch, limit: 50 })
    const { data: workOrders } = useRetrieveWorkOrders({ search: debouncedWorkOrderSearch, limit: 50 })
    const { data: qualityReports } = useQualityReports({ search: debouncedQualityReportSearch, limit: 50 })
    // Reports linked from ?quality_reports= may not be in the first page of search
    // results; fetched by id so their chips read by number, not a raw id.
    const linkedReports = useQueries({
        queries: (initialQualityReports ?? []).map((id) => linkedReportOptions(id)),
        combine: (results) => results.map((r) => r.data).filter((r): r is NonNullable<typeof r> => !!r),
    })
    const { data: dispositions } = useRetrieveQuarantineDispositions({ search: debouncedDispositionSearch, limit: 50 })
    const createCapa = useCreateCapa()
    const createRcaRecord = useCreateRcaRecord()

    // RCA section state
    const [rcaOpen, setRcaOpen] = useState(false)

    const form = useForm<FormValues>({
        resolver: zodResolver(formSchema),
        defaultValues: {
            capa_type: undefined,
            severity: undefined,
            problem_statement: searchParams.problem ?? "",
            immediate_action: null,
            assigned_to: null,
            due_date: null,
            allow_self_verification: false,
            part: null,
            step: null,
            work_order: null,
            quality_reports: initialQualityReports,
            dispositions: [],
            ncrs: (searchParams.ncrs ?? "").split(",").map((id) => id.trim()).filter(Boolean),
            // RCA defaults
            rca_method: null,
            rca_problem_description: null,
            why_1_question: null,
            why_1_answer: null,
            why_2_question: null,
            why_2_answer: null,
            why_3_question: null,
            why_3_answer: null,
            why_4_question: null,
            why_4_answer: null,
            why_5_question: null,
            why_5_answer: null,
            identified_root_cause: null,
            fishbone_problem_statement: null,
            man_causes: null,
            machine_causes: null,
            material_causes: null,
            method_causes: null,
            measurement_causes: null,
            environment_causes: null,
            fishbone_root_cause: null,
        },
    })

    // Watch RCA method for conditional rendering
    const rcaMethod = form.watch("rca_method")

    // Update quality_reports if URL param changes
    useEffect(() => {
        if (initialQualityReports.length > 0) {
            form.setValue("quality_reports", initialQualityReports)
        }
    }, [searchParams.quality_reports, form, initialQualityReports])

    // Raised from an NCR: start from what the NCR already says. Only empty fields are
    // filled, once, so nothing typed is overwritten.
    const ncrIds = (searchParams.ncrs ?? "").split(",").map((id) => id.trim()).filter(Boolean)
    // Not useNcr: that one is quiet because the NCR page shows its own error. Here a
    // failed prefill would show nothing at all, so the global toast says why.
    const { data: sourceNcr } = useQuery({ ...ncrOptions(ncrIds[0] ?? ""), enabled: ncrIds.length === 1 })
    // Its one part, held or not (an escape's shipped part isn't held).
    const ncrPart = sourceNcr?.members.filter((m) => m.part_id)
    const ncrPartId = ncrPart?.length === 1 ? String(ncrPart[0]!.part_id) : null
    useEffect(() => {
        if (!sourceNcr) return
        const empty = (k: "problem_statement" | "severity" | "immediate_action" | "work_order" | "step" | "part") =>
            !form.getValues(k)
        if (sourceNcr.description && empty("problem_statement")) form.setValue("problem_statement", sourceNcr.description)
        if (sourceNcr.severity && empty("severity")) form.setValue("severity", sourceNcr.severity as FormValues["severity"])
        if (sourceNcr.containment_action && empty("immediate_action")) form.setValue("immediate_action", sourceNcr.containment_action)
        if (sourceNcr.work_order && empty("work_order")) form.setValue("work_order", String(sourceNcr.work_order))
        if (sourceNcr.step && empty("step")) form.setValue("step", String(sourceNcr.step))
        if (ncrPartId && empty("part")) form.setValue("part", ncrPartId)
        // eslint-disable-next-line react-hooks/exhaustive-deps -- once per NCR loaded
    }, [sourceNcr?.id])

    // Check for pre-filled problem statement from SPC page — reads a one-time session value on mount
    useEffect(() => {
        const spcProblemStatement = sessionStorage.getItem('spc_capa_problem_statement')
        if (spcProblemStatement) {
            form.setValue("problem_statement", spcProblemStatement)
            form.setValue("capa_type", "CORRECTIVE")
            sessionStorage.removeItem('spc_capa_problem_statement')
        }
    }, [form])

    function onSubmit(values: z.infer<typeof formSchema>) {
        // Extract RCA-specific fields from the form values
        const {
            rca_method,
            rca_problem_description,
            why_1_question, why_1_answer,
            why_2_question, why_2_answer,
            why_3_question, why_3_answer,
            why_4_question, why_4_answer,
            why_5_question, why_5_answer,
            identified_root_cause,
            fishbone_problem_statement,
            man_causes, machine_causes, material_causes,
            method_causes, measurement_causes, environment_causes,
            fishbone_root_cause,
            ...capaFields
        } = values

        const capaPayload = {
            ...capaFields,
            due_date: capaFields.due_date ? format(capaFields.due_date, "yyyy-MM-dd") : null,
            immediate_action: capaFields.immediate_action || null,
            assigned_to: capaFields.assigned_to || null,
        }

        createCapa.mutate(capaPayload, {
            onSuccess: (capaData) => {
                // If RCA method is selected, create the RCA record
                if (rca_method) {
                    const rcaPayload: Record<string, unknown> = {
                        capa: capaData.id,
                        rca_method: rca_method,
                        problem_description: rca_problem_description || values.problem_statement,
                    }

                    // Add Five Whys data if method is FIVE_WHYS
                    if (rca_method === "FIVE_WHYS") {
                        rcaPayload.five_whys_data = {
                            why_1_question: why_1_question || null,
                            why_1_answer: why_1_answer || null,
                            why_2_question: why_2_question || null,
                            why_2_answer: why_2_answer || null,
                            why_3_question: why_3_question || null,
                            why_3_answer: why_3_answer || null,
                            why_4_question: why_4_question || null,
                            why_4_answer: why_4_answer || null,
                            why_5_question: why_5_question || null,
                            why_5_answer: why_5_answer || null,
                            identified_root_cause: identified_root_cause || null,
                        }
                    }

                    // Add Fishbone data if method is FISHBONE
                    if (rca_method === "FISHBONE") {
                        rcaPayload.fishbone_data = {
                            problem_statement: fishbone_problem_statement || null,
                            man_causes: man_causes || null,
                            machine_causes: machine_causes || null,
                            material_causes: material_causes || null,
                            method_causes: method_causes || null,
                            measurement_causes: measurement_causes || null,
                            environment_causes: environment_causes || null,
                            identified_root_cause: fishbone_root_cause || null,
                        }
                    }

                    createRcaRecord.mutate(rcaPayload as Parameters<typeof createRcaRecord.mutate>[0], {
                        onSuccess: () => {
                            toast.success("CAPA and RCA created successfully!")
                            navigate({ to: "/quality/capas/$id", params: { id: String(capaData.id) } })
                        },
                        onError: (error) => {
                            // CAPA was created but RCA failed - still navigate but warn
                            toast.warning("CAPA created, but RCA creation failed. You can add RCA from the detail page.")
                            console.error("Create RCA error:", error)
                            navigate({ to: "/quality/capas/$id", params: { id: String(capaData.id) } })
                        },
                    })
                } else {
                    toast.success("CAPA created successfully!")
                    navigate({ to: "/quality/capas/$id", params: { id: String(capaData.id) } })
                }
            },
            onError: (error) => {
                toast.error("Failed to create CAPA")
                console.error("Create CAPA error:", error)
            },
        })
    }

    return (
        // The shared create-form shell, as the editor forms.
        <div className="mx-auto box-content max-w-3xl px-6 py-10">
            <div className="mb-8">
                <Link to="/quality/capas"
                    className="mb-4 inline-flex items-center text-sm text-muted-foreground hover:text-foreground">
                    <ArrowLeft className="mr-1 h-4 w-4" /> CAPAs
                </Link>
                <h1 className="text-3xl font-bold">New CAPA</h1>
                <p className="text-muted-foreground">
                    A Corrective and Preventive Action to address a quality issue.
                </p>
                {sourceNcr && (
                    <p className="mt-2 text-sm font-medium">
                        Raised for{" "}
                        <Link to="/quality/ncrs/$ncrId" params={{ ncrId: String(sourceNcr.id) }}
                              className="font-mono link">
                            {sourceNcr.ncr_number}
                        </Link>
                        {" "}— started from what it says; change anything that's wrong.
                    </p>
                )}
            </div>

                    <Form {...form}>
                        <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-8">
                            {/* Type and Severity Row. items-start: stretched to the taller
                                column (Severity's two-line hint), a FormItem's own grid
                                spread its rows and dropped Type's select ~7px. */}
                            <div className="grid grid-cols-1 items-start md:grid-cols-2 gap-6">
                                <FormField
                                    control={form.control}
                                    name="capa_type"
                                    render={({ field }) => (
                                        <FormItem>
                                            <FormLabel required={required.capa_type}>CAPA Type</FormLabel>
                                            <Select onValueChange={field.onChange} value={field.value}>
                                                <FormControl>
                                                    <SelectTrigger className="w-full">
                                                        <SelectValue placeholder="Select type" />
                                                    </SelectTrigger>
                                                </FormControl>
                                                <SelectContent>
                                                    {CAPA_TYPE_OPTIONS.map((type) => (
                                                        <SelectItem key={type} value={type}>
                                                            {capaTypeLabels[type] || type}
                                                        </SelectItem>
                                                    ))}
                                                </SelectContent>
                                            </Select>
                                            <FormDescription>
                                                What type of action is this?
                                            </FormDescription>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />

                                <FormField
                                    control={form.control}
                                    name="severity"
                                    render={({ field }) => (
                                        <FormItem>
                                            <FormLabel required={required.severity}>Severity</FormLabel>
                                            <Select onValueChange={field.onChange} value={field.value}>
                                                <FormControl>
                                                    <SelectTrigger className="w-full">
                                                        <SelectValue placeholder="Select severity" />
                                                    </SelectTrigger>
                                                </FormControl>
                                                <SelectContent>
                                                    {CAPA_SEVERITY_OPTIONS.map((severity) => (
                                                        <SelectItem key={severity} value={severity}>
                                                            {severityLabels[severity] || severity}
                                                        </SelectItem>
                                                    ))}
                                                </SelectContent>
                                            </Select>
                                            <FormDescription>
                                                Critical/Major: a QA Manager approves the plan before work beyond containment begins
                                            </FormDescription>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />
                            </div>

                            {/* Problem Statement */}
                            <FormField
                                control={form.control}
                                name="problem_statement"
                                render={({ field }) => (
                                    <FormItem>
                                        <FormLabel required={required.problem_statement}>Problem Statement</FormLabel>
                                        <FormControl>
                                            <Textarea
                                                placeholder="Clearly describe the problem or issue that needs to be addressed..."
                                                className="min-h-[120px] resize-y"
                                                {...field}
                                            />
                                        </FormControl>
                                        <FormDescription>
                                            Be specific: What happened? When? Where? What is the impact?
                                        </FormDescription>
                                        <FormMessage />
                                    </FormItem>
                                )}
                            />

                            {/* Immediate Action */}
                            <FormField
                                control={form.control}
                                name="immediate_action"
                                render={({ field }) => (
                                    <FormItem>
                                        <FormLabel>Immediate/Containment Action</FormLabel>
                                        <FormControl>
                                            <Textarea
                                                placeholder="What actions were taken immediately to contain the issue? (optional)"
                                                className="min-h-[80px] resize-y"
                                                {...field}
                                                value={field.value || ""}
                                            />
                                        </FormControl>
                                        <FormDescription>
                                            Document any immediate containment actions already taken
                                        </FormDescription>
                                        <FormMessage />
                                    </FormItem>
                                )}
                            />

                            <Separator />

                            {/* Assignment Row */}
                            <div className="grid grid-cols-1 items-start md:grid-cols-2 gap-6">
                                <FormField
                                    control={form.control}
                                    name="assigned_to"
                                    render={({ field }) => {
                                        return (
                                            <FormItem>
                                                <FormLabel>Assigned To</FormLabel>
                                                <FormControl>
                                                    <Combobox
                                                        value={field.value == null ? null : String(field.value)}
                                                        onChange={(v) => v && form.setValue("assigned_to", Number(v))}
                                                        options={(users?.results ?? []).map((u) => ({
                                                            value: String(u.id),
                                                            // Internal staff only (a customer portal user can't own a CAPA), by name.
                                                            label: `${u.first_name ?? ""} ${u.last_name ?? ""}`.trim() || u.username || u.email || "User",
                                                        }))}
                                                        onSearch={setUserSearch}
                                                        placeholder="Select assignee (optional)"
                                                        searchPlaceholder="Search users..."
                                                        emptyText="No users found."
                                                    />
                                                </FormControl>
                                                <FormDescription>
                                                    Who is responsible for this CAPA?
                                                </FormDescription>
                                                <FormMessage />
                                            </FormItem>
                                        )
                                    }}
                                />

                                <FormField
                                    control={form.control}
                                    name="due_date"
                                    render={({ field }) => (
                                        <FormItem>
                                            <FormLabel>Due Date</FormLabel>
                                            <Popover>
                                                <PopoverTrigger asChild>
                                                    <FormControl>
                                                        <Button
                                                            variant="outline"
                                                            className={cn(
                                                                "pl-3 text-left font-normal",
                                                                !field.value && "text-muted-foreground"
                                                            )}
                                                        >
                                                            {field.value ? format(field.value, "PPP") : "Select due date (optional)"}
                                                            <CalendarIcon className="ml-auto h-4 w-4 opacity-50" />
                                                        </Button>
                                                    </FormControl>
                                                </PopoverTrigger>
                                                <PopoverContent className="w-auto p-0" align="start">
                                                    <Calendar
                                                        mode="single"
                                                        selected={field.value || undefined}
                                                        onSelect={field.onChange}
                                                        disabled={(date) => date < new Date()}
                                                        initialFocus
                                                    />
                                                </PopoverContent>
                                            </Popover>
                                            <FormDescription>
                                                When should this CAPA be completed?
                                            </FormDescription>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />
                            </div>

                            <Separator />

                            {/* Related Items Section */}
                            <div className="space-y-4">
                                <div>
                                    <h3 className="text-lg font-medium">Related Items</h3>
                                    <p className="text-sm text-muted-foreground">
                                        Link this CAPA to specific parts, process steps, or work orders (all optional)
                                    </p>
                                </div>

                                <div className="grid grid-cols-1 items-start md:grid-cols-3 gap-6">
                                    {/* Part */}
                                    <FormField
                                        control={form.control}
                                        name="part"
                                        render={({ field }) => {
                                            return (
                                                <FormItem>
                                                    <FormLabel>Part</FormLabel>
                                                    <FormControl>
                                                        <Combobox
                                                            value={field.value || null}
                                                            onChange={(v) => v && form.setValue("part", v)}
                                                            options={(parts?.results ?? []).map((p) => ({ value: p.id, label: p.ERP_id }))}
                                                            selectedLabel={field.value && field.value === ncrPartId
                                                                ? (ncrPart?.[0]?.erp_id ?? undefined) : undefined}
                                                            onSearch={setPartSearch}
                                                            placeholder="Select part"
                                                            searchPlaceholder="Search parts by ERP ID..."
                                                            emptyText="No parts found."
                                                        />
                                                    </FormControl>
                                                    <FormMessage />
                                                </FormItem>
                                            )
                                        }}
                                    />

                                    {/* Step */}
                                    <FormField
                                        control={form.control}
                                        name="step"
                                        render={({ field }) => {
                                            return (
                                                <FormItem>
                                                    <FormLabel>Process Step</FormLabel>
                                                    <FormControl>
                                                        <Combobox
                                                            value={field.value || null}
                                                            onChange={(v) => v && form.setValue("step", v)}
                                                            options={(steps?.results ?? []).map((s) => ({ value: s.id, label: s.name }))}
                                                            onSearch={setStepSearch}
                                                            placeholder="Select step"
                                                            searchPlaceholder="Search steps..."
                                                            emptyText="No steps found."
                                                        />
                                                    </FormControl>
                                                    <FormMessage />
                                                </FormItem>
                                            )
                                        }}
                                    />

                                    {/* Work Order */}
                                    <FormField
                                        control={form.control}
                                        name="work_order"
                                        render={({ field }) => {
                                            return (
                                                <FormItem>
                                                    <FormLabel>Work Order</FormLabel>
                                                    <FormControl>
                                                        <Combobox
                                                            value={field.value || null}
                                                            onChange={(v) => v && form.setValue("work_order", v)}
                                                            options={(workOrders?.results ?? []).map((w) => ({ value: w.id, label: w.ERP_id }))}
                                                            selectedLabel={field.value && sourceNcr && field.value === String(sourceNcr.work_order)
                                                                ? (sourceNcr.work_order_erp_id ?? undefined) : undefined}
                                                            onSearch={setWorkOrderSearch}
                                                            placeholder="Select work order"
                                                            searchPlaceholder="Search work orders..."
                                                            emptyText="No work orders found."
                                                        />
                                                    </FormControl>
                                                    <FormMessage />
                                                </FormItem>
                                            )
                                        }}
                                    />
                                </div>
                            </div>

                            <Separator />

                            {/* Raised from an NCR: it's linked, and its CAPA decision becomes "CAPA raised". */}
                            {(form.watch("ncrs") ?? []).length > 0 && (
                                <p className="text-sm text-muted-foreground">
                                    {(form.watch("ncrs") ?? []).length === 1
                                        ? "Raised for an NCR: it's linked to the CAPA when you create it."
                                        : `Raised for ${(form.watch("ncrs") ?? []).length} NCRs: they're linked to the CAPA when you create it.`}
                                </p>
                            )}

                            {/* Inspection records section */}
                            <FormField
                                control={form.control}
                                name="quality_reports"
                                render={({ field }) => {
                                    return (
                                        <FormItem className="space-y-4">
                                            <div>
                                                <FormLabel className="text-lg font-medium">Linked Inspection Records</FormLabel>
                                                <FormDescription>
                                                    Link NCRs and quality reports to this CAPA
                                                </FormDescription>
                                            </div>

                                            <MultiPicker
                                                label="Quality reports"
                                                hideLabel
                                                items={linkedReports.concat((qualityReports?.results ?? [])
                                                    .filter((r) => !linkedReports.some((l) => l.id === r.id))).map((r) => ({
                                                    id: r.id,
                                                    label: `${r.report_number ?? "Quality report"} · ${r.status}`,
                                                    ...(r.description ? { description: r.description.length > 50 ? `${r.description.slice(0, 50)}…` : r.description } : {}),
                                                }))}
                                                selected={field.value ?? []}
                                                onChange={(ids) => form.setValue("quality_reports", ids)}
                                                onSearch={setQualityReportSearch}
                                                placeholder="Search and add quality reports..."
                                                searchPlaceholder="Search quality reports by ID, status, or description..."
                                                emptyHint="No quality reports found."
                                            />
                                            <FormMessage />
                                        </FormItem>
                                    )
                                }}
                            />

                            <Separator />

                            {/* Dispositions Section */}
                            <FormField
                                control={form.control}
                                name="dispositions"
                                render={({ field }) => {
                                    return (
                                        <FormItem className="space-y-4">
                                            <div>
                                                <FormLabel className="text-lg font-medium">Linked Dispositions</FormLabel>
                                                <FormDescription>
                                                    Link quarantine dispositions to this CAPA
                                                </FormDescription>
                                            </div>

                                            <MultiPicker
                                                label="Dispositions"
                                                hideLabel
                                                items={(dispositions?.results ?? []).map((d) => ({
                                                    id: d.id,
                                                    label: `Disposition #${d.id}`,
                                                    ...(d.disposition_type ? { description: `Type: ${d.disposition_type}` } : {}),
                                                }))}
                                                selected={field.value ?? []}
                                                onChange={(ids) => form.setValue("dispositions", ids)}
                                                onSearch={setDispositionSearch}
                                                placeholder="Search and add dispositions..."
                                                searchPlaceholder="Search dispositions..."
                                                emptyHint="No dispositions found."
                                            />
                                            <FormMessage />
                                        </FormItem>
                                    )
                                }}
                            />

                            <Separator />

                            {/* Initial Root Cause Analysis Section */}
                            <Collapsible open={rcaOpen} onOpenChange={setRcaOpen}>
                                <CollapsibleTrigger asChild>
                                    {/* Flush left like the other section headings (p-4 indented it). */}
                                    <Button variant="ghost" className="h-auto w-full justify-between px-0 py-2 hover:bg-transparent">
                                        <div className="text-left">
                                            <h3 className="text-lg font-medium">Initial Root Cause Analysis</h3>
                                            <p className="text-sm text-muted-foreground font-normal">
                                                Optionally start your RCA now using 5 Whys or Fishbone analysis
                                            </p>
                                        </div>
                                        {rcaOpen ? (
                                            <ChevronUp className="h-5 w-5 text-muted-foreground" />
                                        ) : (
                                            <ChevronDown className="h-5 w-5 text-muted-foreground" />
                                        )}
                                    </Button>
                                </CollapsibleTrigger>
                                <CollapsibleContent className="space-y-6 pt-4">
                                    {/* RCA Method Selection */}
                                    <FormField
                                        control={form.control}
                                        name="rca_method"
                                        render={({ field }) => (
                                            <FormItem>
                                                <FormLabel>RCA Method</FormLabel>
                                                <Select
                                                    onValueChange={field.onChange}
                                                    value={field.value || undefined}
                                                >
                                                    <FormControl>
                                                        <SelectTrigger className="w-full">
                                                            <SelectValue placeholder="Select analysis method" />
                                                        </SelectTrigger>
                                                    </FormControl>
                                                    <SelectContent>
                                                        {RCA_METHOD_OPTIONS.map((method) => (
                                                            <SelectItem key={method} value={method}>
                                                                {rcaMethodLabels[method] || method}
                                                            </SelectItem>
                                                        ))}
                                                    </SelectContent>
                                                </Select>
                                                <FormDescription>
                                                    Choose your root cause analysis methodology
                                                </FormDescription>
                                                <FormMessage />
                                            </FormItem>
                                        )}
                                    />

                                    {/* Problem Description for RCA */}
                                    {rcaMethod && (
                                        <FormField
                                            control={form.control}
                                            name="rca_problem_description"
                                            render={({ field }) => (
                                                <FormItem>
                                                    <FormLabel>Problem Description for RCA</FormLabel>
                                                    <FormControl>
                                                        <Textarea
                                                            placeholder="Describe the problem to be analyzed..."
                                                            className="min-h-[80px] resize-y"
                                                            {...field}
                                                            value={field.value || ""}
                                                        />
                                                    </FormControl>
                                                    <FormDescription>
                                                        Specific problem statement for root cause analysis (can differ from the CAPA problem statement)
                                                    </FormDescription>
                                                    <FormMessage />
                                                </FormItem>
                                            )}
                                        />
                                    )}

                                    {/* 5 Whys Fields */}
                                    {rcaMethod === "FIVE_WHYS" && (
                                        <div className="space-y-4 pl-4 border-l-2 border-primary/20">
                                            <h4 className="font-medium text-sm text-muted-foreground">5 Whys Analysis</h4>

                                            {[1, 2, 3, 4, 5].map((num) => (
                                                <div key={num} className="space-y-2 p-3 rounded-lg bg-muted/30">
                                                    <div className="flex items-center gap-2">
                                                        <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-full bg-primary text-primary-foreground text-xs font-medium">
                                                            {num}
                                                        </span>
                                                        <span className="text-sm font-medium">Why #{num}</span>
                                                    </div>
                                                    <FormField
                                                        control={form.control}
                                                        name={`why_${num}_question` as keyof FormValues}
                                                        render={({ field }) => (
                                                            <FormItem>
                                                                <FormControl>
                                                                    <Input
                                                                        placeholder={num === 1 ? "Why did this happen?" : "Why? (follow up from previous answer)"}
                                                                        {...field}
                                                                        value={(field.value as string) || ""}
                                                                    />
                                                                </FormControl>
                                                            </FormItem>
                                                        )}
                                                    />
                                                    <FormField
                                                        control={form.control}
                                                        name={`why_${num}_answer` as keyof FormValues}
                                                        render={({ field }) => (
                                                            <FormItem>
                                                                <FormControl>
                                                                    <Textarea
                                                                        placeholder="Answer..."
                                                                        className="min-h-[60px] resize-y"
                                                                        {...field}
                                                                        value={(field.value as string) || ""}
                                                                    />
                                                                </FormControl>
                                                            </FormItem>
                                                        )}
                                                    />
                                                </div>
                                            ))}

                                            <FormField
                                                control={form.control}
                                                name="identified_root_cause"
                                                render={({ field }) => (
                                                    <FormItem>
                                                        <FormLabel>Identified Root Cause</FormLabel>
                                                        <FormControl>
                                                            <Textarea
                                                                placeholder="Based on the 5 Whys analysis, what is the root cause?"
                                                                className="min-h-[80px] resize-y"
                                                                {...field}
                                                                value={field.value || ""}
                                                            />
                                                        </FormControl>
                                                        <FormMessage />
                                                    </FormItem>
                                                )}
                                            />
                                        </div>
                                    )}

                                    {/* Fishbone Fields */}
                                    {rcaMethod === "FISHBONE" && (
                                        <div className="space-y-4">
                                            <h4 className="font-medium text-sm text-muted-foreground">Fishbone (Ishikawa) Diagram - 6M Categories</h4>

                                            <FormField
                                                control={form.control}
                                                name="fishbone_problem_statement"
                                                render={({ field }) => (
                                                    <FormItem>
                                                        <FormLabel>Problem Statement (Head of Fish)</FormLabel>
                                                        <FormControl>
                                                            <Input
                                                                placeholder="The effect/problem to analyze"
                                                                {...field}
                                                                value={field.value || ""}
                                                            />
                                                        </FormControl>
                                                        <FormMessage />
                                                    </FormItem>
                                                )}
                                            />

                                            <p className="text-xs text-muted-foreground mb-2">
                                                Enter potential causes for each category. Separate multiple causes with new lines or commas.
                                            </p>
                                            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                                                {[
                                                    { name: "man_causes", label: "Man (People)", placeholder: "Insufficient training\nOperator fatigue\nCommunication gaps" },
                                                    { name: "machine_causes", label: "Machine (Equipment)", placeholder: "Out of calibration\nWorn tooling\nInsufficient maintenance" },
                                                    { name: "material_causes", label: "Material", placeholder: "Out of spec material\nSupplier quality issue\nImproper storage" },
                                                    { name: "method_causes", label: "Method (Process)", placeholder: "Unclear work instructions\nProcess not followed\nNo standard procedure" },
                                                    { name: "measurement_causes", label: "Measurement", placeholder: "Gauge not calibrated\nWrong measurement method\nInspection skipped" },
                                                    { name: "environment_causes", label: "Environment", placeholder: "Temperature fluctuation\nContamination\nPoor lighting" },
                                                ].map(({ name, label, placeholder }) => (
                                                    <FormField
                                                        key={name}
                                                        control={form.control}
                                                        name={name as keyof FormValues}
                                                        render={({ field }) => (
                                                            <FormItem>
                                                                <FormLabel>{label}</FormLabel>
                                                                <FormControl>
                                                                    <Textarea
                                                                        placeholder={placeholder}
                                                                        className="min-h-[80px] resize-y"
                                                                        {...field}
                                                                        value={(field.value as string) || ""}
                                                                    />
                                                                </FormControl>
                                                            </FormItem>
                                                        )}
                                                    />
                                                ))}
                                            </div>

                                            <FormField
                                                control={form.control}
                                                name="fishbone_root_cause"
                                                render={({ field }) => (
                                                    <FormItem>
                                                        <FormLabel>Identified Root Cause</FormLabel>
                                                        <FormControl>
                                                            <Textarea
                                                                placeholder="Based on the fishbone analysis, what is the root cause?"
                                                                className="min-h-[80px] resize-y"
                                                                {...field}
                                                                value={field.value || ""}
                                                            />
                                                        </FormControl>
                                                        <FormMessage />
                                                    </FormItem>
                                                )}
                                            />
                                        </div>
                                    )}
                                </CollapsibleContent>
                            </Collapsible>

                            <Separator />

                            {/* Options Section */}
                            <div className="space-y-4">
                                <div>
                                    <h3 className="text-lg font-medium">Options</h3>
                                    <p className="text-sm text-muted-foreground">
                                        Configure verification and approval settings
                                    </p>
                                </div>

                                <FormField
                                    control={form.control}
                                    name="allow_self_verification"
                                    render={({ field }) => (
                                        <FormItem className="flex flex-row items-start space-x-3 space-y-0 rounded-md border p-4">
                                            <FormControl>
                                                <Checkbox
                                                    checked={field.value}
                                                    onCheckedChange={field.onChange}
                                                    disabled={!has("verify_capa")}
                                                />
                                            </FormControl>
                                            <div className="space-y-1 leading-none">
                                                <FormLabel>
                                                    Allow Self-Verification
                                                </FormLabel>
                                                <FormDescription>
                                                    When enabled, the initiator or assignee may verify their own work.
                                                    Use for minor issues or when independent verification is not required.
                                                    {!has("verify_capa") && " Only QA (who can verify CAPAs) can turn this on."}
                                                </FormDescription>
                                            </div>
                                        </FormItem>
                                    )}
                                />
                            </div>

                            {/* Submit */}
                            <div className="flex justify-end gap-2">
                                <Button type="button" variant="outline" asChild>
                                    <Link to="/quality/capas">Cancel</Link>
                                </Button>
                                <Button type="submit" disabled={createCapa.isPending || createRcaRecord.isPending}>
                                    {createCapa.isPending || createRcaRecord.isPending ? "Creating..." : "Create CAPA"}
                                </Button>
                            </div>
                        </form>
                    </Form>
        </div>
    )
}