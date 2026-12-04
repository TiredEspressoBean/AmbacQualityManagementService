"use client"

import { Combobox } from "@/components/ui/combobox";
import { RecordHistoryCard } from "@/components/data-management/RecordHistoryCard";
import { RecordArchiveCard } from "@/components/data-management/RecordArchiveCard";
import { useEffect, useState } from "react"
import { toast } from "sonner"
import { useForm, type Resolver } from "react-hook-form"
import { zodResolver } from "@hookform/resolvers/zod"
import { z } from "zod"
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
import { Input } from "@/components/ui/input"
import { Textarea } from "@/components/ui/textarea"
import { useRetrievePartTypes } from "@/hooks/useRetrievePartTypes"
import { useCreateStep } from "@/hooks/useCreateStep"
import { useRetrieveStepWithSamplingRules } from "@/hooks/useRetrieveStepWithSamplingRules"
import { useUpdateStep } from "@/hooks/useUpdateStep"
import { Link, useParams } from "@tanstack/react-router"
import SamplingRulesEditor from "@/components/SamplingRulesEditor.tsx";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import {useUpdateStepSamplingRules} from "@/hooks/useUpdateStepSamplingRules.ts";
import {DocumentUploader} from "@/pages/editors/forms/DocumentUploader.tsx";
import MeasurementDefinitionsManager from "@/components/measurement-definitions-manager";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { StepTimingFields } from "@/components/scheduling/StepTimingFields"
import { MachineEligibilityTable } from "@/components/scheduling/MachineEligibilityTable"
import { useRetrieveStep } from "@/hooks/useRetrieveStep"
import { ArrowLeft, Workflow } from "lucide-react"
import { schemas } from "@/lib/api/generated";
import type { Schema } from "@/lib/api/types";
import { isFieldRequired } from "@/lib/zod-config";
import { api } from "@/lib/api/generated";
import { FLOOR_GATES, StepGatesField, type StepGate } from "@/components/flow/StepGatesField";

// part_type is nullable on the API only for a raw material's receiving plan, which this
// form never edits — here it is always a chosen part type.
type FormValues = Pick<Schema<"StepsRequest">, "name" | "description" | "gates" | "operation_number"> & {
    part_type: string

    rules: { rule_type: string; value: string | number | null; order: number }[]
    fallback_rules?: { rule_type: string; value: string | number | null; order: number }[]
    tighten_after?: number
    fallback_duration?: number
};

// Local schema for sampling rules (not in generated API schema)
const samplingRuleSchema = z.object({
    rule_type: z.string().min(1),
    value: z.union([z.string(), z.number(), z.null()]),
    order: z.number().min(0),
});

// Use generated schema for step fields, extend with sampling rules for local form state
const formSchema = schemas.StepsRequest.pick({
    name: true,
    description: true,
    part_type: true,
    gates: true,
    operation_number: true,
}).extend({
    // Override part_type to be string (ID value from select)
    part_type: z.string(),
    // Sampling rules are managed separately via useUpdateStepSamplingRules
    rules: z.array(samplingRuleSchema),
    fallback_rules: z.array(samplingRuleSchema).optional(),
    tighten_after: z.number().optional(),
    fallback_duration: z.number().optional(),
});

const required = {
    name: isFieldRequired(formSchema.shape.name),
    description: isFieldRequired(formSchema.shape.description),
    part_type: isFieldRequired(formSchema.shape.part_type),
};

export default function StepFormPage() {
    const params = useParams({ strict: false })
    const mode = params.id ? "edit" : "create"
    const stepId = params.id

    const [partTypeSearch, setPartTypeSearch] = useState("")

    const { data: partTypes } = useRetrievePartTypes({ search: partTypeSearch })
    const { data: step } = useRetrieveStepWithSamplingRules(
        { params: { id: stepId! } },
        { enabled: mode === "edit" && !!stepId }
    )

    // The processes using this step row. A row is shared by a process, its later
    // versions and its copies, so its content is edited in a process — which
    // versions it for that process alone. Saved here, with no process, the edit
    // made a version nothing used. Timing and machines below stay editable: they
    // are scheduling data on the row, not the controlled content.
    const { data: stepRow } = useRetrieveStep(
        { params: { id: stepId! } },
        { enabled: mode === "edit" && !!stepId }
    )
    const owners = stepRow?.processes ?? []
    const lockedToProcess = mode === "edit" && owners.length > 0
    // Machines are controlled content (10b): a step an approved process owns changes them
    // through a process change. A draft's own copy is still edited here.
    const machinesLocked = owners.some((p) => p.status !== "DRAFT")

    const createStep = useCreateStep()
    const updateStep = useUpdateStep()
    const updateSamplingRules = useUpdateStepSamplingRules()
    // The sampling save is gated on these (update_sampling_rules, 2026-10-29).
    const perms = usePermissionSet()
    const canAuthorSampling = perms.has("add_samplingruleset") && perms.has("change_samplingruleset")

    const form = useForm<FormValues>({
        resolver: zodResolver(formSchema) as Resolver<FormValues>,
        // eslint-disable-next-line local/no-double-cast-via-unknown -- RHF defaultValues: required enum/tuple fields must start unset; cast needed to satisfy strict FormValues type
        defaultValues: ({
            name: "",
            description: "",
            part_type: "",
            // A new step starts with the floor; the engineer adds or removes gates.
            gates: FLOOR_GATES.map((gate, order) => ({ gate, order })),
            operation_number: "",
            rules: [],
            fallback_rules: [],
            tighten_after: undefined,
            fallback_duration: undefined,
        }) as unknown as FormValues,
    })

    // The gates come from the step row: the resolved-rules endpoint doesn't carry them,
    // and a form reset to no gates saved as "remove every gate". Wait for both. A
    // refetch (window focus) doesn't reset a form being edited: that lost unsaved edits.
    useEffect(() => {
        if (mode === "edit" && step && stepRow && !form.formState.isDirty) {
            const stepWithRules = step as typeof step & {
                operation_number?: string
                active_ruleset?: { rules?: FormValues["rules"]; tighten_after?: number; fallback_duration?: number }
                fallback_ruleset?: { rules?: FormValues["rules"] }
            }
            // eslint-disable-next-line local/no-double-cast-via-unknown -- RHF reset: ruleset fields are optional at runtime but required in strict FormValues; undefined entries are valid
            form.reset({
                name: step.name ?? "",
                description: step.description ?? "",
                part_type: step.part_type ?? "",
                gates: (stepRow.gates ?? []) as FormValues["gates"],
                operation_number: stepWithRules.operation_number ?? "",
                rules: stepWithRules.active_ruleset?.rules ?? [],
                fallback_rules: stepWithRules.fallback_ruleset?.rules ?? [],
                tighten_after: stepWithRules.active_ruleset?.tighten_after ?? undefined,
                fallback_duration: stepWithRules.active_ruleset?.fallback_duration ?? undefined,
            } as unknown as FormValues)
        }
    }, [mode, step, stepRow, form])

    // Return type comes from the endpoint. Written by hand it allowed `value` as
    // a string where the contract types it as a number, and the `as never` on
    // the call sites hid the difference. Latent rather than live: the rule
    // editor's own schema (sampling-rule-form) parses value as a number, so
    // what actually reached the wire was fine. The coercion below closes the
    // gap the outer form schema still permits.
    type SamplingRulePayload = NonNullable<
        Parameters<typeof api.api_Steps_update_sampling_rules_create>[0]["rules"]
    >[number];

    function normalizeRules(
        rules: { rule_type: string; value: string | number | null | undefined }[]
    ): SamplingRulePayload[] {
        return rules.map((rule, index) => ({
            rule_type: rule.rule_type as SamplingRulePayload["rule_type"],
            value: rule.value === null || rule.value === undefined || rule.value === ""
                ? null
                : Number(rule.value),
            order: index + 1,          // 1-based indexing
        }));
    }

    function onSubmit(values: z.infer<typeof formSchema>) {
        // Sampling is saved separately, behind the sampling permissions (QA). Only send
        // it when it changed and the user may author it — sending it on every save made
        // each save by anyone else report "rules failed".
        const dirty = form.formState.dirtyFields as Record<string, unknown>;
        const samplingChanged = ["rules", "fallback_rules", "tighten_after", "fallback_duration"]
            .some((k) => k in dirty);
        const {
            rules,
            fallback_rules,
            tighten_after,
            fallback_duration,
            ...stepData
        } = values;

        const normalizedRules = normalizeRules(rules);
        const normalizedFallbackRules = normalizeRules(fallback_rules ?? []);

        if (mode === "edit" && stepId) {
            updateStep.mutate(
                { id: stepId, data: stepData },
                {
                    onSuccess: () => {
                        if (!(samplingChanged && canAuthorSampling)) {
                            toast.success("Step updated.");
                            return;
                        }
                        updateSamplingRules.mutate(
                            {
                                id: stepId,
                                data: {
                                    rules: normalizedRules,
                                    fallback_rules: normalizedFallbackRules,
                                    tighten_after,
                                    fallback_duration,
                                },
                            },
                            {
                                onSuccess: () => toast.success("Step + rules updated."),
                                onError: (err) => {
                                    console.error("❌ updateSamplingRules failed:", err);
                                    toast.error("Step updated, but rules failed.");
                                },
                            }
                        );
                    },
                    onError: (err) => {
                        console.error("❌ updateStep failed:", err);
                        toast.error("Failed to update step.");
                    },
                }
            );
        } else {
            createStep.mutate(stepData, {
                onSuccess: (createdStep) => {
                    toast.success("Step created.");

                    if (createdStep?.id && canAuthorSampling
                        && (normalizedRules.length > 0 || normalizedFallbackRules.length > 0)) {
                        updateSamplingRules.mutate(
                            {
                                id: createdStep.id,
                                data: {
                                    rules: normalizedRules,
                                    fallback_rules: normalizedFallbackRules,
                                    tighten_after,
                                    fallback_duration,
                                },
                            },
                            {
                                onError: (err) => {
                                    console.error("❌ updateSamplingRules (after create) failed:", err);
                                    toast.error("Step created, but rules failed.");
                                },
                            }
                        );
                    }

                    form.reset();
                },
                onError: (err) => {
                    console.error("❌ createStep failed:", err);
                    toast.error("Failed to create step.");
                },
            });
        }
    }



    return (
        <div className="mx-auto box-content max-w-3xl px-6 py-10">
            <Form {...form}>
                <Link to="/editor/steps"
                    className="mb-4 inline-flex items-center text-sm text-muted-foreground hover:text-foreground">
                    <ArrowLeft className="mr-1 h-4 w-4" /> Steps
                </Link>
                <h1 className="text-3xl font-bold">
                    {lockedToProcess ? "Step" : mode === "edit" ? "Edit step" : "New step"}
                </h1>
                {lockedToProcess && (
                    <div className="max-w-3xl mx-auto mt-6 rounded-md border bg-muted/40 p-4 space-y-3">
                        <p className="text-sm">
                            This step is part of {owners.length === 1 ? "a process" : `${owners.length} processes`}.
                            Its content is edited there, so every other version of the process keeps the
                            step as it was. Timing can be changed below; machines change
                            through a process change.
                        </p>
                        <div className="flex flex-wrap gap-2">
                            {owners.map((p) => (
                                <Button key={p.id} asChild size="sm" variant={p.is_current_version ? "default" : "outline"}>
                                    <Link to="/process-flow" search={{ id: p.id, step: stepId }}>
                                        <Workflow className="mr-1 h-4 w-4" />
                                        Edit in {p.name} · v{p.version}{p.is_current_version ? "" : " (superseded)"}
                                    </Link>
                                </Button>
                            ))}
                        </div>
                    </div>
                )}
                <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-8 py-6">
                    <fieldset disabled={lockedToProcess} className="contents">

                    <FormField
                        control={form.control}
                        name="name"
                        render={({field}) => (
                            <FormItem>
                                <FormLabel required={required.name}>Step Name</FormLabel>
                                <FormControl>
                                    <Input placeholder="e.g. Machining, Assembly, Quality Check" {...field} />
                                </FormControl>
                                <FormDescription>A descriptive name for this step</FormDescription>
                                <FormMessage/>
                            </FormItem>
                        )}
                    />

                    <FormField
                        control={form.control}
                        name="operation_number"
                        render={({field}) => (
                            <FormItem>
                                <FormLabel>Operation number</FormLabel>
                                <FormControl>
                                    <Input placeholder="e.g. 10" {...field} value={field.value ?? ""} />
                                </FormControl>
                                <FormDescription>Optional operation number for this step</FormDescription>
                                <FormMessage/>
                            </FormItem>
                        )}
                    />

                    <FormField
                        control={form.control}
                        name="description"
                        render={({field}) => (
                            <FormItem>
                                <FormLabel required={required.description}>Description</FormLabel>
                                <FormControl>
                                    <Textarea className="resize-none" {...field} value={field.value ?? ""} />
                                </FormControl>
                                <FormDescription>Details about what happens in this step</FormDescription>
                                <FormMessage/>
                            </FormItem>
                        )}
                    />

                    <FormField
                        control={form.control}
                        name="part_type"
                        render={({field}) => {
                            return (
                                <FormItem className="flex flex-col">
                                    <FormLabel required={required.part_type}>Part Type</FormLabel>
                                    <FormControl>
                                        <Combobox
                                            className="w-[300px]"
                                            value={field.value || null}
                                            onChange={(v) => field.onChange(v ?? "")}
                                            options={(partTypes?.results ?? []).map((pt) => ({ value: pt.id, label: pt.name }))}
                                            onSearch={setPartTypeSearch}
                                            selectedLabel={step?.part_type_info?.name as string | undefined}
                                            placeholder="Select a part type"
                                            searchPlaceholder="Search part types..."
                                            emptyText="No part types found."
                                        />
                                    </FormControl>
                                    <FormDescription>Choose the part type this step belongs to</FormDescription>
                                    <FormMessage/>
                                </FormItem>
                            )
                        }}
                    />

                    <FormField
                        control={form.control}
                        name="gates"
                        render={({ field }) => (
                            <FormItem className="rounded-md border p-4">
                                <StepGatesField
                                    gates={(field.value ?? []) as StepGate[]}
                                    editable={!lockedToProcess}
                                    onChange={field.onChange}
                                />
                            </FormItem>
                        )}
                    />

                    <div className="space-y-4">
                        <FormLabel>Sampling Rules</FormLabel>
                        <FormDescription>
                            Define rules for when quality checks should occur during this step.
                        </FormDescription>
                        <SamplingRulesEditor name="rules" readOnly={!canAuthorSampling}/>
                    </div>

                    <SamplingRulesEditor name="fallback_rules" label="Fallback Rules" readOnly={!canAuthorSampling}/>
                    {!canAuthorSampling && (
                        <p className="text-xs text-muted-foreground">
                            Sampling is set by QA — you need the sampling rule permissions to change it.
                        </p>
                    )}

                    {mode === "edit" && stepId && (
                        <div className="space-y-4">
                            <FormLabel>Measurement Definitions</FormLabel>
                            <FormDescription>
                                Define what measurements need to be taken during this step.
                            </FormDescription>
                            <MeasurementDefinitionsManager
                                stepId={stepId}
                            />
                        </div>
                    )}

                    <FormField
                        control={form.control}
                        name="tighten_after"
                        render={({field}) => (
                            <FormItem>
                                <FormLabel>Fallback Threshold</FormLabel>
                                <FormControl>
                                    <Input
                                        type="number"
                                        value={field.value ?? ""}
                                        onChange={(e) => {
                                            const parsed = parseInt(e.target.value);
                                            field.onChange(isNaN(parsed) ? null : parsed);
                                        }}
                                    />
                                </FormControl>
                                <FormMessage/>
                            </FormItem>
                        )}
                    />

                    <FormField
                        control={form.control}
                        name="fallback_duration"
                        render={({field}) => (
                            <FormItem>
                                <FormLabel>Fallback Duration (number of correct parts)</FormLabel>
                                <FormControl>
                                    <Input
                                        type="number"
                                        value={field.value ?? ""}
                                        onChange={(e) => {
                                            const parsed = parseInt(e.target.value);
                                            field.onChange(isNaN(parsed) ? null : parsed);
                                        }}
                                    />
                                </FormControl>
                                <FormMessage/>
                            </FormItem>
                        )}
                    />

                    </fieldset>
                    {!lockedToProcess && (
                        <div className="flex justify-end gap-2">
                            <Button type="button" variant="outline" asChild>
                                <Link to="/editor/steps">Cancel</Link>
                            </Button>
                            <Button type="submit" disabled={createStep.isPending || updateStep.isPending}>
                                {mode === "edit"
                                    ? updateStep.isPending
                                        ? "Saving..."
                                        : "Save changes"
                                    : createStep.isPending
                                        ? "Creating..."
                                        : "Create step"}
                            </Button>
                        </div>
                    )}
                </form>
            </Form>

            {mode === "edit" && stepId && (
                <div className="max-w-3xl mx-auto py-6 space-y-6">
                    <Card>
                        <CardHeader>
                            <CardTitle className="text-lg">Timing</CardTitle>
                            <CardDescription>
                                Standard times the scheduler and rough-cut capacity size this step from.
                            </CardDescription>
                        </CardHeader>
                        <CardContent><StepTimingFields stepId={stepId} /></CardContent>
                    </Card>
                    <Card>
                        <CardHeader>
                            <CardTitle className="text-lg">Machines</CardTitle>
                            <CardDescription>
                                The machines that can run this step, and how well.
                            </CardDescription>
                        </CardHeader>
                        <CardContent>
                            {machinesLocked && (
                                <p className="mb-3 text-sm text-muted-foreground">
                                    This step belongs to an approved process: change its machines through a
                                    process change (the process flow editor, on a draft).
                                </p>
                            )}
                            <MachineEligibilityTable owner={{ step: stepId }} readOnly={machinesLocked} />
                        </CardContent>
                    </Card>
                </div>)}
            {mode === "edit" && stepId && (
                <div className="max-w-3xl mx-auto py-6">
                    <h3 className="text-lg font-semibold">Attach Documents</h3>
                    <DocumentUploader objectId={stepId} contentType="steps" title=""/>
                </div>)}
            {mode === "edit" && stepId && (
                <div className="max-w-3xl mx-auto py-6">
                    <div className="space-y-6"><RecordHistoryCard endpoint="Steps" id={stepId} model="steps" />{/* A step in a process is removed there: archiving the row would pull it out of every version sharing it. */}{!lockedToProcess && <RecordArchiveCard endpoint="Steps" id={stepId} model="steps" />}</div>
                </div>
            )}
        </div>
    )
}
