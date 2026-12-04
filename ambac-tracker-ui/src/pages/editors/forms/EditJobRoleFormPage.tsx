"use client";

import { RecordHistoryCard } from "@/components/data-management/RecordHistoryCard";
import { RecordArchiveCard } from "@/components/data-management/RecordArchiveCard";
import { useEffect } from "react";
import { toast } from "sonner";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { Link, useNavigate, useParams } from "@tanstack/react-router";
import { ArrowLeft } from "lucide-react";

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
import { Textarea } from "@/components/ui/textarea";
import { Switch } from "@/components/ui/switch";

import { useRetrieveJobRole } from "@/hooks/useRetrieveJobRole";
import { useCreateJobRole } from "@/hooks/useCreateJobRole";
import { useUpdateJobRole } from "@/hooks/useUpdateJobRole";
import { TrainingRequirementsEditor } from "@/components/training/TrainingRequirementsEditor";
import { schemas } from "@/lib/api/generated";

const formSchema = schemas.JobRoleRequest.pick({
    name: true,
    description: true,
    active: true,
});

type FormValues = z.infer<typeof formSchema>;

export default function EditJobRoleFormPage() {
    const params = useParams({ strict: false });
    const navigate = useNavigate();
    const roleId = (params as { roleId?: string }).roleId;
    const mode = roleId ? "edit" : "create";

    const { data: role, isLoading } = useRetrieveJobRole(roleId || "");

    const form = useForm<FormValues>({
        resolver: zodResolver(formSchema),
        defaultValues: { name: "", description: "", active: true },
    });

    useEffect(() => {
        if (mode === "edit" && role) {
            form.reset({
                name: role.name ?? "",
                description: role.description ?? "",
                active: role.active ?? true,
            });
        }
    }, [mode, role, form]);

    const createRole = useCreateJobRole();
    const updateRole = useUpdateJobRole();

    function onSubmit(values: FormValues) {
        const submitData = {
            name: values.name,
            description: values.description || undefined,
            active: values.active,
        };
        if (mode === "edit" && roleId) {
            updateRole.mutate({ id: roleId, data: submitData }, {
                onSuccess: () => { toast.success("Job role updated."); navigate({ to: "/quality/training/roles" }); },
                onError: () => toast.error("Failed to update job role."),
            });
        } else {
            createRole.mutate(submitData, {
                onSuccess: () => { toast.success("Job role created."); navigate({ to: "/quality/training/roles" }); },
                onError: () => toast.error("Failed to create job role."),
            });
        }
    }

    if (mode === "edit" && isLoading) {
        return <div className="mx-auto box-content max-w-3xl px-6 py-10 text-muted-foreground">Loading…</div>;
    }

    return (
        <div className="mx-auto box-content max-w-3xl px-6 py-10">
            <div className="mb-8">
                <Link to="/quality/training/roles"
                    className="mb-4 inline-flex items-center text-sm text-muted-foreground hover:text-foreground">
                    <ArrowLeft className="mr-1 h-4 w-4" /> Job roles
                </Link>
                <h1 className="text-3xl font-bold">{mode === "edit" ? "Edit job role" : "New job role"}</h1>
            </div>

            <Form {...form}>
                <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-6">
                    <FormField
                        control={form.control}
                        name="name"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel required>Name</FormLabel>
                                <FormControl>
                                    <Input placeholder="e.g., CMM Inspector" {...field} />
                                </FormControl>
                                <FormDescription>The job role / position (distinct from permission groups).</FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    <FormField
                        control={form.control}
                        name="description"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel>Description</FormLabel>
                                <FormControl>
                                    <Textarea placeholder="What this role does…" {...field} value={field.value ?? ""} />
                                </FormControl>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    <FormField
                        control={form.control}
                        name="active"
                        render={({ field }) => (
                            <FormItem className="flex items-center gap-3">
                                <FormControl>
                                    <Switch checked={field.value ?? true} onCheckedChange={field.onChange} />
                                </FormControl>
                                <FormLabel className="!mt-0">Active</FormLabel>
                            </FormItem>
                        )}
                    />

                    <div className="flex justify-end gap-2">
                        <Button type="button" variant="outline" asChild>
                            <Link to="/quality/training/roles">Cancel</Link>
                        </Button>
                        <Button type="submit" disabled={createRole.isPending || updateRole.isPending}>
                            {createRole.isPending || updateRole.isPending ? "Saving..." : mode === "edit" ? "Save changes" : "Create job role"}
                        </Button>
                    </div>
                </form>
            </Form>

            {mode === "edit" && roleId && (
                <div className="mt-8">
                    <TrainingRequirementsEditor scope={{ job_role: roleId }} />
                </div>
            )}
            {mode === "edit" && roleId && (
                <div className="py-6">
                    <div className="space-y-6"><RecordHistoryCard endpoint="JobRoles" id={roleId} model="jobrole" /><RecordArchiveCard endpoint="JobRoles" id={roleId} model="jobrole" /></div>
                </div>
            )}
        </div>
    );
}
