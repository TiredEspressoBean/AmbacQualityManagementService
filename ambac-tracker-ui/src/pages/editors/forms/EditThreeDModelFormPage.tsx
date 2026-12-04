import { RecordHistoryCard } from "@/components/data-management/RecordHistoryCard";
import { RecordArchiveCard } from "@/components/data-management/RecordArchiveCard";
import { Combobox } from "@/components/ui/combobox";
import { useEffect, useState } from "react";
import { toast } from "sonner";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";

import { Button } from "@/components/ui/button";
import {
    Form,
    FormControl,
    FormDescription,
    FormField,
    FormItem,
    FormLabel,
    FormMessage,
} from "@/components/ui/form";
import { Input } from "@/components/ui/input";
import {
    FileInput,
    FileUploader,
    FileUploaderContent,
    FileUploaderItem,
} from "@/components/ui/file-upload";
import { ArrowLeft, CloudUpload, Paperclip } from "lucide-react";
import { Link, useParams } from "@tanstack/react-router";

import { useRetrieveThreeDModel } from "@/hooks/useRetrieveThreeDModel";
import { useCreateThreeDModel } from "@/hooks/useCreateThreeDModel";
import { useUpdateThreeDModel } from "@/hooks/useUpdateThreeDModel";
import { useRetrievePartTypes } from "@/hooks/useRetrievePartTypes";
import { useRetrievePartType } from "@/hooks/useRetrievePartType";
import { useRetrieveSteps } from "@/hooks/useRetrieveSteps";
import { useRetrieveStep } from "@/hooks/useRetrieveStep";
import { schemas } from "@/lib/api/generated";
import { isFieldRequired } from "@/lib/zod-config";

// Use generated schema with custom file handling
const formSchema = schemas.ThreeDModelRequest.pick({
    name: true,
    part_type: true,
    step: true,
}).extend({
    // Override file to be optional for edit mode
    file: z.any().optional(),
});

type FormValues = z.infer<typeof formSchema>;

// Pre-compute required fields for labels
const required = {
    name: isFieldRequired(formSchema.shape.name),
    part_type: isFieldRequired(formSchema.shape.part_type),
    step: isFieldRequired(formSchema.shape.step),
};

export default function ThreeDModelFormPage() {
    const params = useParams({ strict: false });
    const mode = params.id ? "edit" : "create";
    const modelId = params.id;

    const [files, setFiles] = useState<File[] | null>(null);
    const [partTypeSearch, setPartTypeSearch] = useState("");
    const [rawPartTypeSearch, setRawPartTypeSearch] = useState("");
    const [stepSearch, setStepSearch] = useState("");
    const [rawStepSearch, setRawStepSearch] = useState("");

    const { data: model, isLoading: isLoadingModel } = useRetrieveThreeDModel(modelId!);

    // Fetch the specific part type and step if they exist on the model
    const { data: selectedPartTypeData } = useRetrievePartType(
        { params: { id: model?.part_type ?? "" } },
        { enabled: !!model?.part_type }
    );
    const { data: selectedStepData } = useRetrieveStep(
        { params: { id: model?.step ?? "" } },
        { enabled: !!model?.step }
    );

    // Debounce part type search
    useEffect(() => {
        const timeout = setTimeout(() => {
            setPartTypeSearch(rawPartTypeSearch);
        }, 300);
        return () => clearTimeout(timeout);
    }, [rawPartTypeSearch]);

    // Debounce step search
    useEffect(() => {
        const timeout = setTimeout(() => {
            setStepSearch(rawStepSearch);
        }, 300);
        return () => clearTimeout(timeout);
    }, [rawStepSearch]);

    const form = useForm<FormValues>({
        resolver: zodResolver(formSchema),
        defaultValues: {
            name: "",
            part_type: "",
            step: "",
        },
    });

    const selectedPartType = form.watch("part_type");

    const { data: partTypesData } = useRetrievePartTypes({
        limit: 1000, search: partTypeSearch,
    });

    const { data: stepsData } = useRetrieveSteps({
        limit: 1000,
        search: stepSearch,
        process_memberships__process__part_type: selectedPartType || undefined
    });

    // Reset form when model data loads
    useEffect(() => {
        if (mode === "edit" && model) {
            form.reset({
                name: model.name || "",
                part_type: model.part_type ? String(model.part_type) : "",
                step: model.step ? String(model.step) : "",
            });
        }
    }, [mode, model, form]);

    // Clear step selection when part type changes
    useEffect(() => {
        if (selectedPartType) {
            // Only clear if there's a current step selected
            const currentStep = form.getValues("step");
            if (currentStep) {
                form.setValue("step", "");
            }
        }
    }, [selectedPartType, form]);

    const createModel = useCreateThreeDModel();
    const updateModel = useUpdateThreeDModel();

    async function onSubmit(values: FormValues) {
        try {
            // Validate file exists for create mode
            if (mode === "create" && (!values.file || !(values.file instanceof File))) {
                toast.error("Please select a valid 3D model file to upload");
                return;
            }

            // Build payload as plain object - zodios converts to form-data
            const payload: any = {
                name: values.name,
                part_type: values.part_type,
                ...(values.step && values.step.trim() !== "" && { step: values.step }),
            };

            // Only include file if one was selected
            if (values.file && values.file instanceof File) {
                payload.file = values.file;
            }

            if (mode === "edit" && modelId) {
                await updateModel.mutateAsync({ id: modelId, data: payload });
                toast.success("3D Model updated successfully!");
            } else {
                await createModel.mutateAsync(payload);
                toast.success("3D Model created successfully!");
                form.reset();
                setFiles(null);
            }
        } catch (error) {
            // The mutation layer's toast says why; no generic second one.
            console.error("Form submission error", error);
        }
    }

    // Show loading state
    if (mode === "edit" && isLoadingModel) {
        return (
            <div className="mx-auto box-content max-w-3xl px-6 py-10">
                <div className="animate-pulse">
                    <div className="h-8 bg-muted rounded mb-4"></div>
                    <div className="h-4 bg-muted rounded mb-8"></div>
                    <div className="h-32 bg-muted rounded"></div>
                </div>
            </div>
        );
    }

    return (
        <div className="mx-auto box-content max-w-3xl px-6 py-10">
        <Form {...form}>
            <div className="mb-8">
                <Link to="/editor/3d-models"
                    className="mb-4 inline-flex items-center text-sm text-muted-foreground hover:text-foreground">
                    <ArrowLeft className="mr-1 h-4 w-4" /> 3D models
                </Link>
                <h1 className="text-3xl font-bold">
                    {mode === "edit" ? "Edit 3D model" : "Upload 3D model"}
                </h1>
            </div>
            <form
                onSubmit={form.handleSubmit(onSubmit)}
                className="space-y-8"
            >
                    <FormField
                        control={form.control}
                        name="name"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel required={required.name}>Model Name</FormLabel>
                                <FormControl>
                                    <Input
                                        placeholder="e.g. Part Assembly v1.0"
                                        {...field}
                                    />
                                </FormControl>
                                <FormDescription>
                                    A descriptive name for this 3D model
                                </FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    <FormField
                        control={form.control}
                        name="file"
                        render={() => (
                            <FormItem>
                                <FormLabel required={mode === "create"}>
                                    3D Model File
                                </FormLabel>
                                <FormControl>
                                    <FileUploader
                                        value={files}
                                        onValueChange={(newFiles) => {
                                            setFiles(newFiles);
                                            if (newFiles && newFiles.length > 0) {
                                                form.setValue("file", newFiles[0]);
                                            } else {
                                                form.setValue("file", undefined);
                                            }
                                        }}
                                        dropzoneOptions={{
                                            maxFiles: 1,
                                            maxSize: 1024 * 1024 * 50,
                                            // What services/model_processor.py converts to GLB.
                                            // Matched by extension as well as type: browsers often
                                            // report no MIME type for CAD and mesh files.
                                            accept: {
                                                'application/step': ['.step', '.stp'],
                                                'model/iges': ['.iges', '.igs'],
                                                'model/stl': ['.stl'],
                                                'model/obj': ['.obj'],
                                                'model/ply': ['.ply'],
                                                'model/gltf-binary': ['.glb'],
                                                'model/gltf+json': ['.gltf'],
                                            }
                                        }}
                                        className="relative bg-background rounded-lg p-2"
                                    >
                                        <FileInput
                                            id="fileInput"
                                            className="rounded-lg border-2 border-dashed border-muted-foreground"
                                        >
                                            <div className="flex items-center justify-center flex-col p-8 w-full">
                                                <CloudUpload className="text-muted-foreground w-10 h-10"/>
                                                <p className="mb-1 text-sm text-muted-foreground">
                                                    <span className="font-semibold">Click to upload</span> or drag and drop
                                                </p>
                                                <p className="text-xs text-muted-foreground">
                                                    STEP, IGES, STL, OBJ, PLY, GLB or glTF, up to 50MB
                                                </p>
                                            </div>
                                        </FileInput>
                                        <FileUploaderContent>
                                            {files?.map((file, i) => (
                                                <FileUploaderItem key={i} index={i}>
                                                    <Paperclip className="h-4 w-4 stroke-current"/>
                                                    <span>{file.name}</span>
                                                </FileUploaderItem>
                                            ))}
                                        </FileUploaderContent>
                                    </FileUploader>
                                </FormControl>
                                <FormDescription>
                                    {mode === "edit"
                                        ? "Upload a new file to replace the current model (optional). "
                                        : "Attach your 3D model file. "}
                                    It's converted to GLB for the viewer. CAD files (STEP, IGES)
                                    are meshed; an IGES file without closed solids can show gaps.
                                    A glTF must be self-contained (use GLB if it has separate
                                    texture or .bin files), and an OBJ's materials aren't kept.
                                    The model is used exactly as exported — orientation and
                                    scale can't be adjusted here, so export it the right way up.
                                </FormDescription>
                                {mode === "edit" && model?.file && (
                                    <p className="text-sm text-muted-foreground">
                                        Current file: {model.file.split("/").pop()}
                                    </p>
                                )}
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    <FormField
                        control={form.control}
                        name="part_type"
                        render={({ field }) => {
                            return (
                                <FormItem>
                                    <FormLabel required={required.part_type}>Part Type</FormLabel>
                                    <FormControl>
                                        <Combobox
                                            className="w-[300px]"
                                            value={field.value || null}
                                            onChange={(v) => form.setValue("part_type", v ?? "")}
                                            options={(partTypesData?.results ?? []).map((pt) => ({ value: String(pt.id), label: pt.name }))}
                                            onSearch={setRawPartTypeSearch}
                                            clearLabel="None"
                                            selectedLabel={selectedPartTypeData?.name ?? undefined}
                                            placeholder="Select part type"
                                            searchPlaceholder="Search part types..."
                                            emptyText="No part types found."
                                        />
                                    </FormControl>
                                    <FormDescription>
                                        Required for traceability - links this 3D model to a part type for quality inspection
                                    </FormDescription>
                                    <FormMessage />
                                </FormItem>
                            );
                        }}
                    />

                    <FormField
                        control={form.control}
                        name="step"
                        render={({ field }) => {
                            return (
                                <FormItem>
                                    <FormLabel required={required.step}>Step</FormLabel>
                                    <FormControl>
                                        <Combobox
                                            className="w-[300px]"
                                            value={field.value || null}
                                            onChange={(v) => form.setValue("step", v ?? "")}
                                            options={(stepsData?.results ?? []).map((s) => ({ value: String(s.id), label: s.name }))}
                                            onSearch={setRawStepSearch}
                                            clearLabel="None"
                                            selectedLabel={selectedStepData?.name ?? undefined}
                                            placeholder="Select step"
                                            searchPlaceholder="Search steps..."
                                            emptyText="No steps found."
                                        />
                                    </FormControl>
                                    <FormDescription>
                                        Associate this model with a specific step in a process
                                    </FormDescription>
                                    <FormMessage />
                                </FormItem>
                            );
                        }}
                    />

                    <div className="flex justify-end gap-2">
                        <Button type="button" variant="outline" asChild>
                            <Link to="/editor/3d-models">Cancel</Link>
                        </Button>
                        <Button
                            type="submit"
                            disabled={createModel.isPending || updateModel.isPending}
                        >
                            {mode === "edit"
                                ? updateModel.isPending
                                    ? "Saving..."
                                    : "Save changes"
                                : createModel.isPending
                                    ? "Uploading..."
                                    : "Upload model"}
                        </Button>
                    </div>
                </form>
                {mode === "edit" && modelId && (
                    <div className="py-6">
                        <div className="space-y-6"><RecordHistoryCard endpoint="ThreeDModels" id={modelId} model="threedmodel" /><RecordArchiveCard endpoint="ThreeDModels" id={modelId} model="threedmodel" /></div>
                    </div>
                )}
            </Form>
        </div>
    );
}
