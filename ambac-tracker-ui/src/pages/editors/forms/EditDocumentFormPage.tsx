"use client";
import { useQuery } from "@tanstack/react-query";

import { Combobox } from "@/components/ui/combobox";
import { useEffect, useState } from "react";
import { toast } from "sonner";
import { useForm, type Resolver } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { Link, useNavigate } from "@tanstack/react-router";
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
import { Checkbox } from "@/components/ui/checkbox";
import {
    FileInput,
    FileUploader,
    FileUploaderContent,
    FileUploaderItem,
} from "@/components/ui/file-upload";
import { ArrowLeft, CloudUpload, Paperclip, Loader2, FileType, Download, Eye, Plus } from "lucide-react";
import { useRetrieveParts } from "@/hooks/parts";
import { useRetrieveProcesses } from "@/hooks/useRetrieveProcesses";
import { useRetrieveSteps } from "@/hooks/useRetrieveSteps";
import { useRetrievePartTypes } from "@/hooks/useRetrievePartTypes";
import { useRetrieveOrders } from "@/hooks/useRetrieveOrders";
import { useRetrieveWorkOrders } from "@/hooks/useRetrieveWorkOrders";
import { useRetrieveEquipments } from "@/hooks/useRetrieveEquipments";
import { useRetrieveCompanies } from "@/hooks/useRetrieveCompanies";
import { useRetrieveErrorTypes } from "@/hooks/useRetrieveErrorTypes";
import { useQualityReports } from "@/hooks/useQualityReports";
import { DOCUMENT_MAX_BYTES, DOCUMENT_MAX_LABEL } from "@/lib/upload-limits";
import { useRetrieveQuarantineDispositions } from "@/hooks/useRetrieveQuarantineDispositions";
import { useListCapas } from "@/hooks/useListCapas";
import { listNcrsOptions } from "@/hooks/ncrs";
import { useRetrieveThreeDModels } from "@/hooks/useRetrieveThreeDModels";
import { useRetrieveDocument } from "@/hooks/useRetrieveDocument";
import { useCreateDocument } from "@/hooks/useCreateDocument";
import { useParams } from "@tanstack/react-router";
import { schemas } from "@/lib/api/generated";
import { classificationLabel } from "@/lib/classification";
import {
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
} from "@/components/ui/select";
import { useUpdateDocument } from "@/hooks/useUpdateDocument";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import { useRetrieveContentTypes } from "@/hooks/useRetrieveContentTypes";
import { useRetrieveDocumentTypes } from "@/hooks/useRetrieveDocumentTypes";
import { NewDocumentTypeDialog } from "@/components/documents/NewDocumentTypeDialog";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { isFieldRequired } from "@/lib/zod-config";

const DOCUMENT_CLASSIFICATION = schemas.ClassificationEnum.options;

// Create form schema dynamically based on mode
const createFormSchema = (mode: "create" | "edit") => z.object({
    file: mode === "edit"
        ? z.any().optional()
        : z
            .any()
            .refine(
                (file) => file instanceof File || (Array.isArray(file) && file.length > 0),
                `A file is required - please select a document to upload (up to ${DOCUMENT_MAX_LABEL})`
            ),
    classification: z
        .string()
        .min(1, "Classification level is required - please select the security level for this document"),
    document_type: z.string().nullable().optional(),
    content_type: z.string().optional(),
    object_id: z.string().optional(),
    ai_readable: z.boolean().optional(),
});

type FormValues = z.infer<ReturnType<typeof createFormSchema>>;

// Required field detection for create mode (file required)
const createModeSchema = createFormSchema("create");
const required = {
    classification: isFieldRequired(createModeSchema.shape.classification),
};

// Document Preview Component
function DocumentPreviewCard({ document }: { document: any }) {
    const isImage = document.is_image;
    const isPdf = document.file_name?.toLowerCase().endsWith('.pdf');

    // Build preview URL
    const fileUrl = document.file ?
        (document.file.startsWith('http') ? document.file : `/media/${document.file}`) :
        null;

    return (
        <Card className="mb-6">
            <CardHeader className="pb-3">
                <CardTitle className="text-lg flex items-center gap-2">
                    <Eye className="h-5 w-5" />
                    Current File Preview
                </CardTitle>
            </CardHeader>
            <CardContent>
                {isImage && fileUrl ? (
                    <div className="flex justify-center">
                        <img
                            src={fileUrl}
                            alt={document.file_name}
                            className="max-h-[300px] object-contain rounded-lg border"
                        />
                    </div>
                ) : isPdf && fileUrl ? (
                    <div className="border rounded-lg overflow-hidden">
                        <iframe
                            src={fileUrl}
                            className="w-full h-[400px]"
                            title={document.file_name}
                        />
                    </div>
                ) : (
                    <div className="flex flex-col items-center justify-center py-8 text-muted-foreground">
                        <FileType className="h-12 w-12 mb-3" />
                        <p className="text-base font-medium">{document.file_name}</p>
                        <p className="text-sm mb-3">Preview not available for this file type</p>
                        <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            onClick={() => window.open(`/api/Documents/${document.id}/download/`, '_blank')}
                        >
                            <Download className="h-4 w-4 mr-2" />
                            Download to View
                        </Button>
                    </div>
                )}
            </CardContent>
        </Card>
    );
}

export default function DocumentFormPage() {
    const navigate = useNavigate();
    const [files, setFiles] = useState<File[] | null>(null);
    const [objectSearch, setObjectSearch] = useState("");
    const [rawObjectSearch, setRawObjectSearch] = useState("");
    const [documentTypeSearch, setDocumentTypeSearch] = useState("");
    const [documentTypeDialogOpen, setDocumentTypeDialogOpen] = useState(false);

    const params = useParams({ strict: false });
    const mode = params.id ? "edit" : "create";
    const documentId = params.id;

    const { data: document, isLoading: isLoadingDocument } = useRetrieveDocument(documentId);
    const { data: contentTypesRaw } = useRetrieveContentTypes({});
    const { data: documentTypesData } = useRetrieveDocumentTypes({ search: documentTypeSearch });
    const createDocument = useCreateDocument();
    const updateDocument = useUpdateDocument();

    // The level is chosen freely at upload; changing it afterwards is classify_documents.
    const { has: hasPerm } = usePermissionSet();
    const classificationLocked = mode === "edit" && !hasPerm("classify_documents");

    // Awaiting approval: nothing can change until the request is withdrawn or decided.
    const isUnderReview = mode === "edit" && document?.status === schemas.DocumentsStatusEnum.enum.UNDER_REVIEW;

    // Check if document is approved/released (file changes not allowed)
    const isFileLocked = mode === "edit" && document?.status && (
        document.status === schemas.DocumentsStatusEnum.enum.APPROVED ||
        document.status === schemas.DocumentsStatusEnum.enum.RELEASED
    );

    // Normalize content types - filter to models that have GenericRelation to Documents
    const contentTypesData = Array.isArray(contentTypesRaw) ? contentTypesRaw : [];
    // Django's model names (lowercased class names). 'parttype', 'equipment' and
    // 'errortype' matched no content type, so those three were never offered.
    const validDocumentModels = [
        'parttypes', 'parts', 'orders', 'workorder', 'processes', 'steps',  // MES
        'equipments', 'companies',  // Core
        'qualityerrorslist', 'qualityreports', 'quarantinedisposition', 'ncr', 'capa', 'threedmodel',  // QMS
    ];
    const contentTypeOptions = contentTypesData.filter((ct: { app_label?: string; model?: string; id?: number }) => {
        const appLabelMatch = ct.app_label?.toLowerCase() === 'tracker';
        const modelMatch = ct.model ? validDocumentModels.includes(ct.model.toLowerCase()) : false;
        return appLabelMatch && modelMatch;
    });

    // Document types
    const documentTypes = documentTypesData?.results || [];

    const form = useForm<FormValues, any, FormValues>({
        resolver: zodResolver(createFormSchema(mode)) as Resolver<FormValues, any, FormValues>,
        defaultValues: {
            file: undefined,
            classification: "",
            document_type: null,
            content_type: undefined,
            object_id: undefined,
            ai_readable: false,
        } as FormValues,
    });

    useEffect(() => {
        if (mode === "edit" && document) {
            // reset(), not field-by-field setValue: the record IS the form's starting
            // state. The select showed "Select classification level" over an INTERNAL
            // document, inviting someone to re-pick — and a wrong pick on save changes
            // who may see it.
            form.reset({
                file: undefined,
                classification: document.classification ?? "",
                ai_readable: document.ai_readable ?? false,
                document_type: document.document_type ?? null,
                content_type: document.content_type != null ? String(document.content_type) : undefined,
                object_id: document.object_id != null ? String(document.object_id) : undefined,
            } as FormValues);
        }
    }, [mode, document, form]);

    const selectedContentType = form.watch("content_type");
    const selectedContentTypeModel = contentTypeOptions.find((ct: { id?: number; model?: string }) => String(ct.id) === selectedContentType)?.model;

    // Object search queries - MES models
    const { data: parts } = useRetrieveParts({ search: objectSearch }, undefined, { enabled: selectedContentTypeModel === "parts" });
    const { data: partTypes } = useRetrievePartTypes({ search: objectSearch }, undefined, { enabled: selectedContentTypeModel === "parttypes" });
    const { data: orders } = useRetrieveOrders({ search: objectSearch }, undefined, { enabled: selectedContentTypeModel === "orders" });
    const { data: workOrders } = useRetrieveWorkOrders({ search: objectSearch }, undefined, { enabled: selectedContentTypeModel === "workorder" });
    const { data: processes } = useRetrieveProcesses({ search: objectSearch }, undefined, { enabled: selectedContentTypeModel === "processes" });
    const { data: steps } = useRetrieveSteps({ search: objectSearch }, undefined, { enabled: selectedContentTypeModel === "steps" });
    // Core models
    const { data: equipment } = useRetrieveEquipments({ search: objectSearch }, undefined, { enabled: selectedContentTypeModel === "equipments" });
    const { data: companies } = useRetrieveCompanies({ search: objectSearch }, undefined, { enabled: selectedContentTypeModel === "companies" });
    // QMS models
    const { data: errorTypes } = useRetrieveErrorTypes({ search: objectSearch }, undefined, { enabled: selectedContentTypeModel === "qualityerrorslist" });
    const { data: qualityReports } = useQualityReports({ search: objectSearch }, undefined, { enabled: selectedContentTypeModel === "qualityreports" });
    const { data: dispositions } = useRetrieveQuarantineDispositions({ search: objectSearch }, undefined, { enabled: selectedContentTypeModel === "quarantinedisposition" });
    const { data: capas } = useListCapas({ search: objectSearch }, undefined, { enabled: selectedContentTypeModel === "capa" });
    // NCRs search by number and what's wrong (the NCR list's search fields).
    const { data: ncrs } = useQuery({
        ...listNcrsOptions({ search: objectSearch, limit: 50 }),
        enabled: selectedContentTypeModel === "ncr",
    });
    const { data: threeDModels } = useRetrieveThreeDModels({ search: objectSearch }, undefined, { enabled: selectedContentTypeModel === "threedmodel" });

    // Map content type model to results
    const getObjectsForModel = (model: string | undefined) => {
        switch (model) {
            case "parts": return parts?.results;
            case "parttypes": return partTypes?.results;
            case "orders": return orders?.results;
            case "workorder": return workOrders?.results;
            case "processes": return processes?.results;
            case "steps": return steps?.results;
            case "equipments": return equipment?.results;
            case "companies": return companies?.results;
            case "qualityerrorslist": return errorTypes?.results;
            case "qualityreports": return qualityReports?.results;
            case "quarantinedisposition": return dispositions?.results;
            case "capa": return capas?.results;
            case "ncr": return ncrs?.results;
            case "threedmodel": return threeDModels?.results;
            default: return [];
        }
    };

    const objects = getObjectsForModel(selectedContentTypeModel);

    // Debounce object search
    useEffect(() => {
        const timeout = setTimeout(() => {
            setObjectSearch(rawObjectSearch);
        }, 300);
        return () => clearTimeout(timeout);
    }, [rawObjectSearch]);

    async function onSubmit(values: FormValues) {
        try {
            if (mode === "create" && (!values.file || !(values.file instanceof File))) {
                toast.error("Please select a valid file to upload");
                return;
            }

            const payload: any = {
                // On an edit, classification goes only when it was changed on purpose.
                ...(mode === "create" || form.formState.dirtyFields.classification
                    ? { classification: values.classification } : {}),
                ai_readable: values.ai_readable ?? false,
                ...(values.document_type && { document_type: values.document_type }),
                ...(values.content_type && { content_type: values.content_type }),
                ...(values.object_id && { object_id: values.object_id }),
            };

            if (values.file && values.file instanceof File) {
                payload.file = values.file;
                payload.file_name = values.file.name;
            }

            if (mode === "edit" && documentId) {
                await updateDocument.mutateAsync({ id: documentId, data: payload });
                toast.success("Document updated successfully!");
                navigate({ to: "/documents/$id", params: { id: String(documentId) } });
            } else {
                const result = await createDocument.mutateAsync(payload);
                toast.success("Document created successfully!");
                if (result?.id) {
                    navigate({ to: "/documents/$id", params: { id: String(result.id) } });
                } else {
                    navigate({ to: "/documents/list" });
                }
            }
        } catch (error) {
            // The mutation layer's toast says why (the server's reason); a generic
            // "failed to submit" on top made it two (walk 2026-11-17).
            console.error("Form submission error", error);
        }
    }

    // Helper to get friendly label for content type
    const getContentTypeLabel = (model: string) => {
        const labels: Record<string, string> = {
            // MES
            'parttypes': 'Part Type',
            'parts': 'Part',
            'orders': 'Order',
            'workorder': 'Work Order',
            'processes': 'Process',
            'steps': 'Step',
            // Core
            'equipments': 'Equipment',
            'companies': 'Company',
            // QMS
            'qualityerrorslist': 'Error Type',
            'qualityreports': 'Inspection Record',
            'quarantinedisposition': 'Disposition',
            'ncr': 'NCR',
            'capa': 'CAPA',
            'threedmodel': '3D Model',
        };
        return labels[model] || model;
    };

    // Helper to get display name for an object based on its content type
    const getObjectDisplayName = (obj: any, model: string | undefined) => {
        switch (model) {
            case "steps":
                return `${obj.name} (${obj.process_name || 'No process'})`;
            case "capa":
                return `${obj.capa_number} - ${obj.title}`;
            case "equipments":
                return obj.name || obj.serial_number || `#${obj.id}`;
            case "companies":
                return obj.name || `#${obj.id}`;
            case "qualityerrorslist":
                return obj.error_name || obj.name || `#${obj.id}`;
            case "qualityreports":
                return obj.report_number || `Report #${obj.id}`;
            case "quarantinedisposition":
                return obj.disposition_number || `Disposition #${obj.id}`;
            case "ncr":
                return obj.description ? `${obj.ncr_number} — ${obj.description}` : obj.ncr_number;
            case "threedmodel":
                return obj.name || `Model #${obj.id}`;
            default:
                return obj.ERP_id || obj.name || obj.erp_id || `#${obj.id}`;
        }
    };

    // Show loading state for edit mode
    if (mode === "edit" && isLoadingDocument) {
        return (
            <div className="max-w-3xl mx-auto py-10">
                <div className="flex items-center justify-center">
                    <Loader2 className="h-8 w-8 animate-spin" />
                    <span className="ml-2">Loading document...</span>
                </div>
            </div>
        );
    }

    return (
        <Form {...form}>
            {/* The shared create-form shell: 768px of form, the gutter outside, a back link. */}
            <div className="mx-auto box-content max-w-3xl px-6 py-10">
                <Link to="/documents/list"
                    className="mb-4 inline-flex items-center text-sm text-muted-foreground hover:text-foreground">
                    <ArrowLeft className="mr-1 h-4 w-4" /> Documents
                </Link>
                <h1 className="text-3xl font-bold tracking-tight mb-2">
                    {mode === "edit" ? "Edit document" : "Upload document"}
                </h1>
                {mode === "edit" && document && (
                    <p className="text-muted-foreground mb-6">
                        Editing: {document.file_name} (v{document.version || 1})
                    </p>
                )}

                {/* Said up front rather than refused on Save (walk 2026-10-26). */}
                {isUnderReview && (
                    <div className="mb-6 rounded-lg border border-amber-300 bg-amber-50 p-4 text-sm text-amber-900">
                        <strong>Under review — can&rsquo;t be changed while approvers are looking at it.</strong>{" "}
                        If you asked for the approval, withdraw the request from the document&rsquo;s{" "}
                        <Link to="/documents/$id" params={{ id: String(documentId) }} className="underline">Approval tab</Link>;
                        it goes back to draft, and you can edit it and submit again.
                    </div>
                )}

                {/* Document Preview - Edit Mode Only */}
                {mode === "edit" && document && (
                    <DocumentPreviewCard document={document} />
                )}

                <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-6">
                    {/* File Upload */}
                    <FormField
                        control={form.control}
                        name="file"
                        render={() => (
                            <FormItem>
                                <FormLabel required={mode === "create"}>Document File</FormLabel>
                                {isFileLocked ? (
                                    <div className="rounded-lg border border-yellow-200 bg-yellow-50 p-4">
                                        <p className="text-sm text-yellow-800">
                                            <strong>File locked:</strong> This document has been approved/released.
                                            To change the file, create a new revision from the document detail page.
                                        </p>
                                        {document?.file_name && (
                                            <p className="mt-2 text-sm text-yellow-700">
                                                Current file: <span className="font-medium">{document.file_name}</span>
                                            </p>
                                        )}
                                    </div>
                                ) : (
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
                                            dropzoneOptions={{ maxFiles: 1, maxSize: DOCUMENT_MAX_BYTES }}
                                            className="relative bg-background rounded-lg p-2"
                                        >
                                            <FileInput
                                                id="fileInput"
                                                className="outline-dashed outline-1 outline-slate-500"
                                            >
                                                <div className="flex items-center justify-center flex-col p-8 w-full">
                                                    <CloudUpload className="text-gray-500 w-10 h-10" />
                                                    <p className="mb-1 text-sm text-gray-500 dark:text-gray-400">
                                                        <span className="font-semibold">Click to upload</span> or drag and drop
                                                    </p>
                                                    <p className="text-xs text-gray-500 dark:text-gray-400">
                                                        PDF, Office, images, CAD and text, up to {DOCUMENT_MAX_LABEL}
                                                    </p>
                                                </div>
                                            </FileInput>
                                            <FileUploaderContent>
                                                {files?.map((file, i) => (
                                                    <FileUploaderItem key={i} index={i}>
                                                        <Paperclip className="h-4 w-4 stroke-current" />
                                                        <span>{file.name}</span>
                                                    </FileUploaderItem>
                                                ))}
                                            </FileUploaderContent>
                                        </FileUploader>
                                    </FormControl>
                                )}
                                {!isFileLocked && mode === "edit" && document?.file_name && (
                                    <p className="text-sm text-muted-foreground">
                                        Current file: {document.file_name}
                                    </p>
                                )}
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    {/* Document Type */}
                    <FormField
                        control={form.control}
                        name="document_type"
                        render={({ field }) => {
                            return (
                                <FormItem>
                                    <FormLabel>Document Type</FormLabel>
                                    <FormControl>
                                        <Combobox
                                            contentClassName="w-[400px]"
                                            value={field.value ?? null}
                                            onChange={(v) => form.setValue("document_type", v)}
                                            options={documentTypes.map((dt) => ({ value: dt.id, label: `${dt.name} (${dt.code})` }))}
                                            onSearch={setDocumentTypeSearch}
                                            clearLabel="None"
                                            selectedLabel={(() => {
                                                const info = document?.document_type_info as { name?: string; code?: string } | null | undefined;
                                                return info?.name ? `${info.name}${info.code ? ` (${info.code})` : ""}` : undefined;
                                            })()}
                                            placeholder="Select document type"
                                            searchPlaceholder="Search or type a new name..."
                                            emptyText="No document types match."
                                            action={{
                                                icon: <Plus className="mr-2 h-4 w-4" />,
                                                label: (q) => `Create new document type${q ? ` "${q}"` : ""}`,
                                                onSelect: () => setDocumentTypeDialogOpen(true),
                                            }}
                                        />
                                    </FormControl>
                                    <FormDescription>
                                        Categorize this document (e.g., SOP, Work Instruction, Drawing).
                                        Don't see what you need? Use "Create new" inside the picker.
                                    </FormDescription>
                                    <FormMessage />
                                </FormItem>
                            );
                        }}
                    />
                    <NewDocumentTypeDialog
                        open={documentTypeDialogOpen}
                        onOpenChange={setDocumentTypeDialogOpen}
                        initialName={documentTypeSearch}
                        onCreated={(dt) => {
                            // Auto-select the freshly-created type so the
                            // user lands back on the form with it already
                            // picked — the documentTypes query was
                            // invalidated by the create hook so the list
                            // re-fetches and the new id resolves.
                            form.setValue("document_type", dt.id);
                            setDocumentTypeSearch("");
                        }}
                    />

                    {/* Classification */}
                    <FormField
                        control={form.control}
                        name="classification"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel required={required.classification}>Classification Level</FormLabel>
                                <Select
                                    value={field.value}
                                    onValueChange={field.onChange}
                                    disabled={classificationLocked}
                                >
                                    <FormControl>
                                        <SelectTrigger className="w-full">
                                            <SelectValue placeholder="Select classification level" />
                                        </SelectTrigger>
                                    </FormControl>
                                    <SelectContent>
                                        {DOCUMENT_CLASSIFICATION.map((level) => (
                                            <SelectItem key={level} value={level}>
                                                {classificationLabel(level)}
                                            </SelectItem>
                                        ))}
                                    </SelectContent>
                                </Select>
                                <FormDescription>
                                    {classificationLocked
                                        ? "Changing the level of an existing document needs the classify documents permission"
                                        : "Security level determines who can access this document"}
                                </FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    {/* Link To - Content Type */}
                    <FormField
                        control={form.control}
                        name="content_type"
                        render={({ field }) => {
                            return (
                                <FormItem>
                                    <FormLabel>Link To (Optional)</FormLabel>
                                    <FormControl>
                                        <Combobox
                                            contentClassName="w-[400px]"
                                            value={field.value ?? null}
                                            onChange={(v) => {
                                                form.setValue("content_type", v ?? undefined);
                                                form.setValue("object_id", undefined);
                                            }}
                                            options={contentTypeOptions
                                                .filter((opt: { id?: number }) => opt.id != null)
                                                .map((opt: { id?: number; model?: string }) => ({
                                                    value: String(opt.id), label: getContentTypeLabel(opt.model ?? ""),
                                                }))}
                                            clearLabel="None (standalone document)"
                                            placeholder="Select object type"
                                            searchPlaceholder="Search..."
                                            emptyText="No options found."
                                        />
                                    </FormControl>
                                    <FormDescription>
                                        Attach this document to a specific record
                                    </FormDescription>
                                    <FormMessage />
                                </FormItem>
                            );
                        }}
                    />

                    {/* Link To - Object ID */}
                    {selectedContentType && (
                        <FormField
                            control={form.control}
                            name="object_id"
                            render={({ field }) => {
                                return (
                                    <FormItem>
                                        <FormLabel>Select {getContentTypeLabel(selectedContentTypeModel || "")}</FormLabel>
                                        <FormControl>
                                            <Combobox
                                                contentClassName="w-[400px]"
                                                value={field.value ?? null}
                                                onChange={(v) => v && form.setValue("object_id", v)}
                                                options={(objects ?? []).map((obj: { id: string | number }) => ({
                                                    value: String(obj.id), label: getObjectDisplayName(obj, selectedContentTypeModel),
                                                }))}
                                                onSearch={setRawObjectSearch}
                                                placeholder="Select record"
                                                searchPlaceholder="Search..."
                                                // Undefined until the record type's query returns.
                                                emptyText={objects === undefined ? "Loading…" : "No items found."}
                                            />
                                        </FormControl>
                                        <FormMessage />
                                    </FormItem>
                                );
                            }}
                        />
                    )}

                    {/* AI Readable */}
                    <FormField
                        control={form.control}
                        name="ai_readable"
                        render={({ field }) => (
                            <FormItem className="flex flex-row items-start space-x-3 space-y-0 rounded-md border p-4">
                                <FormControl>
                                    <Checkbox
                                        checked={field.value ?? false}
                                        onCheckedChange={field.onChange}
                                    />
                                </FormControl>
                                <div className="space-y-1 leading-none">
                                    <FormLabel>AI Readable</FormLabel>
                                    <FormDescription>
                                        Allow AI systems to read and analyze this document for search and recommendations
                                    </FormDescription>
                                </div>
                            </FormItem>
                        )}
                    />

                    {/* Submit Button */}
                    <div className="flex justify-end gap-2">
                        <Button
                            type="button"
                            variant="outline"
                            onClick={() => navigate({ to: "/documents/list" })}
                        >
                            Cancel
                        </Button>
                        <Button
                            type="submit"
                            disabled={createDocument.isPending || updateDocument.isPending || isUnderReview}
                        >
                            {createDocument.isPending || updateDocument.isPending ? (
                                <>
                                    <Loader2 className="h-4 w-4 mr-2 animate-spin" />
                                    {mode === "edit" ? "Saving..." : "Uploading..."}
                                </>
                            ) : (
                                mode === "edit" ? "Save changes" : "Upload document"
                            )}
                        </Button>
                    </div>
                </form>
            </div>
        </Form>
    );
}
