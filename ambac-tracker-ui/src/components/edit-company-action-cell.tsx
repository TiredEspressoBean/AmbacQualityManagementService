import {
    AlertDialog,
    AlertDialogTrigger,
    AlertDialogContent,
    AlertDialogHeader,
    AlertDialogFooter,
    AlertDialogTitle,
    AlertDialogDescription,
    AlertDialogCancel,
    AlertDialogAction
} from "@/components/ui/alert-dialog.tsx";
import { Button } from "@/components/ui/button.tsx";
import { Archive, Pencil } from "lucide-react";
import { useNavigate } from "@tanstack/react-router";
import { useState } from "react";
import { useDeleteCompany } from "@/hooks/useDeleteCompany.ts";
import { toast } from "sonner";

type Props = {
    companyId: string;
    companyName?: string;
};

// "Archive", not "Delete": the API archives (restorable from Data Management), and the
// red x-tag icon read as erase (D7, walk 2026-12-02).
export function EditCompanyActionsCell({ companyId, companyName }: Props) {
    const label = companyName || "this company";
    const navigate = useNavigate();
    const [open, setOpen] = useState(false);
    const deleteCompany = useDeleteCompany();

    const handleEditCompany = () => {
        navigate({
            to: "/editor/companies/$id/edit",
            params: { id: String(companyId) },
        });
    };

    const handleDelete = () => {
        deleteCompany.mutate(companyId, {
            onSuccess: () => {
                setOpen(false);
                toast.success(`${companyName || "Company"} archived.`);
            },
            onError: (error) => {
                console.error("Failed to archive company:", error);
                toast.error("Couldn't archive the company.");
            },
        });
    };

    return (
        <div className="flex items-center gap-1">
            <Button
                variant="ghost"
                size="icon"
                onClick={handleEditCompany}
                title={`Edit ${label}`}
                aria-label={`Edit ${label}`}
            >
                <Pencil className="h-4 w-4" />
            </Button>
            <AlertDialog open={open} onOpenChange={setOpen}>
                <AlertDialogTrigger asChild>
                    <Button
                        variant="ghost"
                        size="icon"
                        title={`Archive ${label}`}
                        aria-label={`Archive ${label}`}
                    >
                        <Archive className="h-4 w-4" />
                    </Button>
                </AlertDialogTrigger>
                <AlertDialogContent>
                    <AlertDialogHeader>
                        <AlertDialogTitle>
                            Archive {label}?
                        </AlertDialogTitle>
                        <AlertDialogDescription>
                            It leaves the lists and pickers, but nothing is erased: its history is kept, and
                            &ldquo;Show archived&rdquo; on the list can restore it.
                        </AlertDialogDescription>
                    </AlertDialogHeader>
                    <AlertDialogFooter>
                        <AlertDialogCancel>Cancel</AlertDialogCancel>
                        <AlertDialogAction onClick={handleDelete}>
                            Archive
                        </AlertDialogAction>
                    </AlertDialogFooter>
                </AlertDialogContent>
            </AlertDialog>
        </div>
    );
}