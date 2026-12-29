"use client";

import { Combobox } from "@/components/ui/combobox";
import {useEffect, useState} from "react";
import {toast} from "sonner";
import {FormProvider, useFieldArray, useForm, type Resolver} from "react-hook-form";
import {zodResolver} from "@hookform/resolvers/zod";
import {z} from "zod";
import {Button} from "@/components/ui/button";
import {Form, FormControl, FormDescription, FormField, FormItem, FormLabel, FormMessage,} from "@/components/ui/form";
import {Input} from "@/components/ui/input";
import {Checkbox} from "@/components/ui/checkbox";
import {Link, useParams} from "@tanstack/react-router";
import {ArrowLeft} from "lucide-react";

import {useRetrieveProcessWithSteps} from "@/hooks/useRetrieveProcessWithSteps.ts";
import {useCreateProcessWithSteps} from "@/hooks/useCreateProcessWithSteps";
import {useUpdateProcess} from "@/hooks/useUpdateProcessWithSteps";
import {useRetrievePartTypes} from "@/hooks/useRetrievePartTypes";
import StepFields from "@/components/step-fields";
import {useDebounce} from "@/hooks/useDebounce.ts";
import {DocumentUploader} from "@/pages/editors/forms/DocumentUploader.tsx";
import {TrainingRequirementsEditor} from "@/components/training/TrainingRequirementsEditor";
import {RecordHistoryCard} from "@/components/data-management/RecordHistoryCard";
import {parseDurationToMinutes, formatMinutesToDuration} from "@/lib/duration-utils";
import {schemas} from "@/lib/api/generated";
import {isFieldRequired} from "@/lib/zod-config";

// Local schemas for nested form state (not directly in API schema)
const samplingRuleSchema = z.object({
    rule_type: z.string().min(1),
    value: z.union([z.string(), z.number(), z.null()]).optional(),
    order: z.number().min(1).optional(),
});

const stepSchema = z.object({
    id: z.number().optional(),
    name: z.string().min(1).max(255),
    description: z.string().min(1).max(1000),
    expected_duration: z.number().nullable().optional(),
    sampling_rules: z.array(samplingRuleSchema).optional(),
    fallback_rules: z.array(samplingRuleSchema).optional(),
    tighten_after: z.number().nullable().optional(),
    fallback_duration: z.number().nullable().optional(),
});

// Use generated schema for base process fields, extend with form-specific fields
// Note: API uses nodes/edges for process flow, but form uses steps array for simpler editing
const formSchema = schemas.ProcessWithStepsRequest.pick({
    name: true,
    is_remanufactured: true,
    part_type: true,
}).extend({
    // Override part_type to be string (ID value from select)
    part_type: z.string(),
    // Form-specific: controls how many step forms to show
    num_steps: z.number().min(1).max(50),
    // Form-specific: linear step array (transformed to nodes/edges on submit)
    steps: z.array(stepSchema).min(1),
});

// Explicit form values type. We don't use `z.infer<typeof formSchema>` because
// zodios passthrough schemas widen to `objectOutputType<...>` which doesn't
// unify cleanly with react-hook-form's strict generics under
// `exactOptionalPropertyTypes`.
type Step = {
    // Existing step ID (string UUID from API) or temporary negative number for new steps.
    id?: string | number;
    name: string;
    description: string;
    expected_duration?: number | null;
    sampling_rules?: { rule_type: string; value?: string | number | null; order?: number }[];
    fallback_rules?: { rule_type: string; value?: string | number | null; order?: number }[];
    tighten_after?: number | null;
    fallback_duration?: number | null;
};
export type FormSchema = {
    name: string;
    is_remanufactured?: boolean;
    part_type: string;
    num_steps: number;
    steps: Step[];
};

const required = {
    name: isFieldRequired(formSchema.shape.name),
    part_type: isFieldRequired(formSchema.shape.part_type),
    num_steps: isFieldRequired(formSchema.shape.num_steps),
};

export default function ProcessFormPage() {
    const params = useParams({strict: false});
    const mode = params.id ? "edit" : "create";
    const processId = params.id;

    const {
        data, isLoading, isError
    } = useRetrieveProcessWithSteps({params: {id: processId!}}, {enabled: mode === "edit" && !!processId});

    // Set once the edit reset has run, so the fields first render with the process's values.
    const [loaded, setLoaded] = useState(false);
    const [partTypeSearch, setPartTypeSearch] = useState("");
    const debouncedSearch = useDebounce(partTypeSearch, 300);
    const {data: partTypes} = useRetrievePartTypes({search: debouncedSearch});

    const form = useForm<FormSchema, any, FormSchema>({
        resolver: zodResolver(formSchema) as Resolver<FormSchema, any, FormSchema>,
        defaultValues: {
            name: "",
            is_remanufactured: false,
            part_type: "",
            num_steps: 5,
            steps: Array.from({length: 5}, () => ({
                name: "",
                description: "",
                expected_duration: null,
                sampling_rules: [],
                fallback_rules: [],
                tighten_after: null,
                fallback_duration: null,
            })),
        },
    });

    const {control} = form;

    const {fields, replace} = useFieldArray({
        control: form.control, name: "steps",
    });

    const watchedNumSteps = form.watch("num_steps");
    const debouncedNumSteps = useDebounce(watchedNumSteps, 300);

    useEffect(() => {
        if (mode !== "create") return;
        if (debouncedNumSteps < 1) return;

        const currentSteps = form.getValues("steps");
        const currentLength = currentSteps?.length;

        if (debouncedNumSteps !== currentLength) {
            form.setValue("steps", Array.from({length: debouncedNumSteps}, (_, i) => currentSteps[i] ?? {
                name: "", 
                description: "", 
                expected_duration: undefined,
                sampling_rules: [],
                fallback_rules: [],
                tighten_after: undefined,
                fallback_duration: undefined,
            }));
        }
    }, [debouncedNumSteps, form, mode]);

    useEffect(() => {
        if (mode === 'edit' && processId && !isLoading && data && data?.id !== undefined) {
            // Use process_steps (new structure) - each has a nested step object
            const processSteps = Array.isArray(data.process_steps) ? data.process_steps : [];
            const numSteps = processSteps.length || 1;

            // Sort by order and extract step data
            const sortedProcessSteps = [...processSteps].sort((a, b) => (a.order || 0) - (b.order || 0));
            const formattedSteps = sortedProcessSteps.length > 0 ? sortedProcessSteps.map(ps => {
                // Convert duration string to minutes for form
                const durationMinutes = parseDurationToMinutes(ps.step?.expected_duration);
                return {
                    id: ps.step?.id, // Preserve step ID for updates
                    name: ps.step?.name || "",
                    description: ps.step?.description || "",
                    expected_duration: durationMinutes === '' ? null : durationMinutes,
                    sampling_rules: [],
                    fallback_rules: [],
                    tighten_after: null,
                    fallback_duration: null,
                };
            }) : Array.from({length: numSteps}, () => ({
                id: undefined,
                name: "",
                description: "",
                expected_duration: null,
                sampling_rules: [],
                fallback_rules: [],
                tighten_after: null,
                fallback_duration: null,
            }));

            const resetData: Omit<FormSchema, "steps"> = {
                name: data.name ?? "",
                is_remanufactured: data.is_remanufactured ?? false,
                part_type: String(data.part_type ?? ""),
                num_steps: numSteps,
            };

            // Always show what was loaded. This used to validate first and return on a
            // failure (a step with no description), leaving the defaults: a blank form
            // whose save would overwrite the process. Validation belongs to the save.
            form.reset({...resetData, steps: []});  // clear steps first
            replace(formattedSteps as Step[]);        // then replace safely
            setLoaded(true);
        }
    }, [mode, processId, isLoading, data, form, replace]);


    const createProcess = useCreateProcessWithSteps();
    const updateProcess = useUpdateProcess();

    function onSubmit(values: FormSchema) {
        // Convert form steps to backend graph format (nodes + edges)
        // Backend expects: nodes (step data with IDs) and edges (connections)
        // Positive ID = existing step to update, negative ID = new step to create
        const nodes = values.steps.map((step, index) => ({
            id: step.id ?? -(index + 1), // Use real ID or negative temp ID for new steps
            name: step.name,
            description: step.description,
            order: index + 1,
            expected_duration: step.expected_duration ? formatMinutesToDuration(step.expected_duration) : null,
        }));

        // Create sequential edges for linear process (step1 → step2 → step3...)
        const edges = values.steps.slice(0, -1).map((_, index) => ({
            from_step: nodes[index].id,
            to_step: nodes[index + 1].id,
            edge_type: 'DEFAULT',
        }));

        // A new process starts as a simple chain. An existing one keeps its routing: the
        // flow editor owns connections (alternate, decision and escalation paths), and
        // re-sending a chain here flattened them — so edit sends no edges, and the server
        // leaves the routing (and entry points) as they are.
        const processed = {
            name: values.name,
            is_remanufactured: values.is_remanufactured,
            part_type: values.part_type,
            num_steps: values.num_steps,
            nodes,
            ...(mode === "edit" ? {} : { edges }),
        };

        if (mode === "edit" && processId) {
            updateProcess.mutate({id: processId, data: processed}, {
                onSuccess: () => toast.success("Process updated successfully!"), onError: (error) => {
                    console.error("Failed to update process:", error);
                    toast.error("Failed to update the process.");
                },
            });
        } else {
            createProcess.mutate(processed, {
                onSuccess: () => {
                    toast.success("Process created successfully!");
                    form.reset();
                }, onError: (error) => {
                    console.error("Failed to create process:", error);
                    toast.error("Failed to create the process.");
                },
            });
        }
    }

    // Nothing to edit until the process is here: the form's defaults (5 blank steps)
    // looked like the process and saved over it.
    if (mode === "edit" && !loaded && isError) {
        return (
            <div className="mx-auto box-content max-w-3xl px-6 py-10 text-center">
                <p className="text-destructive">Couldn&rsquo;t load this process.</p>
            </div>
        );
    }
    if (mode === "edit" && !loaded) {
        return (
            <div className="mx-auto box-content max-w-3xl px-6 py-10">
                <div className="animate-pulse space-y-4">
                    <div className="h-8 rounded bg-muted" />
                    <div className="h-32 rounded bg-muted" />
                </div>
            </div>
        );
    }

    // Only a DRAFT is edited in place (Process.is_editable; the server refuses the rest).
    const locked = mode === "edit" && data?.status !== undefined && data.status !== "DRAFT";

    return (<FormProvider {...form}>
        <div className="mx-auto box-content max-w-3xl px-6 py-10">
            <div className="mb-8">
                <Link to="/editor/processes"
                    className="mb-4 inline-flex items-center text-sm text-muted-foreground hover:text-foreground">
                    <ArrowLeft className="mr-1 h-4 w-4" /> Processes
                </Link>
                <h1 className="text-3xl font-bold">{mode === "edit" ? "Edit process" : "New process"}</h1>
                {locked && (
                    <p className="mt-2 text-sm text-muted-foreground">
                        This process is {String(data?.status ?? "").toLowerCase().replace(/_/g, " ")}, so it can't be
                        edited here. Change it through a new version in the{" "}
                        <Link to="/process-flow" search={{ id: String(processId) }} className="link">process flow editor</Link>.
                    </p>
                )}
            </div>
            <Form {...form}>
                <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-8">
                    {/* View-only when locked: typing into a form that can't save misleads. */}
                    <fieldset disabled={locked} className="min-w-0 space-y-8">
                    <FormField
                        control={form.control}
                        name="name"
                        render={({field}) => (<FormItem>
                            <FormLabel required={required.name}>Name</FormLabel>
                            <FormControl>
                                <Input placeholder="e.g. Assembly Line 1" {...field} />
                            </FormControl>
                            <FormDescription>Name of the process to make a part</FormDescription>
                            <FormMessage/>
                        </FormItem>)}
                    />

                    <FormField
                        control={form.control}
                        name="is_remanufactured"
                        render={({field}) => (
                            <FormItem className="flex flex-row items-start space-x-3 space-y-0 rounded-md border p-4">
                                <FormControl>
                                    <Checkbox checked={field.value ?? false} onCheckedChange={field.onChange}/>
                                </FormControl>
                                <div className="space-y-1 leading-none">
                                    <FormLabel>Remanufacturing Process</FormLabel>
                                    <FormDescription>Is this process for remanufacturing parts?</FormDescription>
                                </div>
                                <FormMessage/>
                            </FormItem>)}
                    />

                    <FormField
                        control={form.control}
                        name="part_type"
                        render={({field}) => (<FormItem className="flex flex-col">
                            <FormLabel required={required.part_type}>Part Type</FormLabel>
                            <FormControl>
                                <Combobox
                                    value={field.value ?? null}
                                    onChange={(v) => field.onChange(v ?? undefined)}
                                    options={(partTypes?.results ?? []).map((pt) => ({ value: pt.id, label: pt.name }))}
                                    onSearch={setPartTypeSearch}
                                    placeholder="Select part type"
                                    searchPlaceholder="Search part type..."
                                    emptyText="No part type found."
                                />
                            </FormControl>
                            <FormDescription>Select the part type this process is associated with.</FormDescription>
                            <FormMessage/>
                        </FormItem>)}
                    />

                    <FormField
                        control={form.control}
                        name="num_steps"
                        render={({field}) => (<FormItem>
                            <FormLabel required={required.num_steps}>Number of Steps</FormLabel>
                            <FormControl>
                                <Input
                                    type="number"
                                    placeholder="e.g. 10"
                                    min={1}
                                    {...field}
                                    onChange={(e) => field.onChange(parseInt(e.target.value || "0", 10))}
                                />
                            </FormControl>
                            <FormDescription>How many steps should this process have?</FormDescription>
                            <FormMessage/>
                        </FormItem>)}
                    />

                    {fields.map((field, index) => {
                        // Get existing step from process_steps (sorted by order)
                        const sortedProcessSteps = mode === 'edit' && data?.process_steps
                            ? [...data.process_steps].sort((a, b) => (a.order || 0) - (b.order || 0))
                            : [];
                        const existingProcessStep = sortedProcessSteps[index];
                        const existingStep = existingProcessStep?.step;
                        return (
                            <StepFields
                                key={field.id}
                                index={index}
                                control={control}
                                name="steps"
                                existingStepId={existingStep?.id}
                                existingStepName={existingStep?.name}
                            />
                        );
                    })}
                    </fieldset>

                    <div className="flex justify-end gap-2">
                        <Button type="button" variant="outline" asChild>
                            <Link to="/editor/processes">Cancel</Link>
                        </Button>
                        <Button
                            type="submit"
                            disabled={locked || createProcess.isPending || updateProcess.isPending}
                        >
                            {mode === "edit" ? updateProcess.isPending ? "Saving..." : "Save changes" : createProcess.isPending ? "Creating..." : "Create process"}
                        </Button>
                    </div>
                </form>
            </Form>
            {mode === "edit" && processId && (

                <div className="py-6 space-y-6">
                    <div>
                        <h3 className="text-lg font-semibold">Attach Documents</h3>
                        <DocumentUploader objectId={processId} contentType="processes" title=""/>
                    </div>
                    {/* Documents stay attachable on any process; the training it requires
                        is part of the routing, so on a non-draft it changes only through a
                        new version (ruling 12/04; the server refuses it too). */}
                    <TrainingRequirementsEditor
                        scope={{process: processId}}
                        title="Required training (whole process)"
                        description={locked
                            ? "Competencies required across this routing. Locked: this process isn't a draft, so its training changes only through a new version in the process flow editor."
                            : "Competencies required across this routing — applied to every step in it (e.g. ITAR awareness, general safety)."}
                        readOnly={locked}
                    />
                    <RecordHistoryCard endpoint="Processes" id={processId} model="processes" />
                </div>)}
        </div>
    </FormProvider>);
}