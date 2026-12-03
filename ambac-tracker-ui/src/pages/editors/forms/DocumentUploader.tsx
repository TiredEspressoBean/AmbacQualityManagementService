import { useState } from "react";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";

import {
    Form,
    FormField,
    FormItem,
    FormLabel,
    FormControl,
    FormMessage,
} from "@/components/ui/form";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
    Select,
    SelectTrigger,
    SelectValue,
    SelectContent,
    SelectItem,
} from "@/components/ui/select";

import { useCreateDocument } from "@/hooks/useCreateDocument";
import { useRetrieveContentTypes } from "@/hooks/useRetrieveContentTypes";
import { schemas } from "@/lib/api/generated.ts";
import { classificationLabel } from "@/lib/classification";
import { DOCUMENT_MAX_BYTES, DOCUMENT_MAX_LABEL } from "@/lib/upload-limits";

const formSchema = z.object({
    file: z.instanceof(File).refine((f) => f.size <= DOCUMENT_MAX_BYTES,
        `File too large — documents can be up to ${DOCUMENT_MAX_LABEL}.`),
    classification: schemas.ClassificationEnum,
});

type FormValues = z.infer<typeof formSchema>;

export function DocumentUploader({
                                     objectId,
                                     contentType,
                                     documentTypeCode,
                                     title = "Attach Document",
                                     compact = false,
                                 }: {
    objectId: string | number;
    // A content type id, or a Tracker model name ("orders", "workorder") resolved to one.
    contentType: string;
    documentTypeCode?: string; // e.g., "CUST_APPR" for customer approval evidence
    title?: string;
    compact?: boolean;
}) {
    const [fileInputKey, setFileInputKey] = useState(Date.now());

    const form = useForm<FormValues>({
        resolver: zodResolver(formSchema),
        defaultValues: {
            classification: "INTERNAL",
        },
    });

    const { mutate: uploadDocument, isPending, isSuccess } = useCreateDocument();

    const isModelName = !/^\d+$/.test(contentType);
    const { data: contentTypes } = useRetrieveContentTypes({}, undefined, { enabled: isModelName });
    const contentTypeId = isModelName
        ? contentTypes?.find((ct) => ct.app_label === "Tracker" && ct.model === contentType)?.id
        : Number(contentType);

    function onSubmit(values: FormValues) {
        if (contentTypeId === undefined) return;
        // A plain object, not a hand-rolled FormData: api_Documents_create is
        // generated with requestFormat "form-data", so the client builds the
        // multipart body itself and validates the object first. A FormData
        // instance fails that validation ("Input not instance of File", plus a
        // missing file_name), so the upload was rejected client-side and no
        // request was ever sent -- this uploader could not attach anything.
        uploadDocument({
            file: values.file,
            file_name: values.file.name,
            classification: values.classification,
            object_id: String(objectId),
            content_type: contentTypeId,
            ...(documentTypeCode ? { document_type_code: documentTypeCode } : {}),
        }, {
            onSuccess: () => {
                form.reset();
                setFileInputKey(Date.now()); // reset file input
            },
        });
    }

    return (
        // With no title the page's own heading sits right above: keep the gap the h4 gave.
        <div className={compact ? "space-y-2" : title ? "space-y-4" : "mt-4 space-y-4"}>
            {/* title="" when the page already heads the section ("Attach Documents"). */}
            {!compact && title && <h4 className="font-medium">{title}</h4>}
            <Form {...form}>
                <form onSubmit={form.handleSubmit(onSubmit)} className={compact ? "flex items-end gap-2" : "space-y-4"}>
                    <FormField
                        control={form.control}
                        name="file"
                        render={({ field: { onChange } }) => (
                            <FormItem>
                                <FormLabel>File</FormLabel>
                                <FormControl>
                                    <Input
                                        key={fileInputKey}
                                        type="file"
                                        accept="*/*"
                                        onChange={(e) => onChange(e.target.files?.[0])}
                                    />
                                </FormControl>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    <FormField
                        control={form.control}
                        name="classification"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel>Classification</FormLabel>
                                {/* FormControl on the trigger: Select's root renders no element,
                                    so the label's id/htmlFor never reached the combobox. */}
                                    <Select onValueChange={field.onChange} value={field.value}>
                                        <FormControl>
                                        <SelectTrigger>
                                            <SelectValue placeholder="Select classification" />
                                        </SelectTrigger>
                                        </FormControl>
                                        <SelectContent>
                                            {schemas.ClassificationEnum.options.map((level) => (
                                                <SelectItem key={level} value={level}>
                                                    {classificationLabel(level)}
                                                </SelectItem>
                                            ))}
                                        </SelectContent>
                                    </Select>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    <Button type="submit" disabled={isPending || contentTypeId === undefined}>
                        {isPending ? "Uploading..." : "Upload"}
                    </Button>
                </form>
            </Form>
            {isSuccess && (
                <p className="text-green-600 text-sm">Upload successful!</p>
            )}
        </div>
    );
}
