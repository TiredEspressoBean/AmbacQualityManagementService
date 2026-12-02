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
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import { Archive, Pencil } from "lucide-react";
import { useNavigate } from "@tanstack/react-router";
import { useState } from "react";
import { useDeleteCalibrationRecord } from "@/hooks/useDeleteCalibrationRecord";
import { toast } from "sonner";
import { usePermissionSet } from "@/hooks/useMyPermissions";

type Props = {
    recordId: string;
};

export function EditCalibrationRecordActionCell({ recordId }: Props) {
    const navigate = useNavigate();
    const [open, setOpen] = useState(false);
    const deleteRecord = useDeleteCalibrationRecord();
    // Archiving is QA Manager and Tenant Admin only (K18); others correct by recording a newer calibration.
    const mayArchive = usePermissionSet().has("delete_calibrationrecord");

    const handleEdit = () => {
        navigate({
            to: "/quality/calibrations/records/$id/edit",
            params: { id: String(recordId) },
        });
    };

    const handleDelete = () => {
        deleteRecord.mutate({ id: recordId }, {
            onSuccess: () => {
                setOpen(false);
                toast.success("Calibration record archived.");
            },
            onError: (error) => {
                console.error("Failed to archive calibration record:", error);
                toast.error("Couldn't archive the calibration record.");
            },
        });
    };

    return (
        <div className="flex items-center gap-1">
            <Button
                variant="ghost"
                size="icon"
                onClick={handleEdit}
                title="Edit Calibration Record"
            >
                <Pencil className="h-4 w-4" />
            </Button>
            {mayArchive && (
            <AlertDialog open={open} onOpenChange={setOpen}>
                <AlertDialogTrigger asChild>
                    <Button
                        variant="ghost"
                        size="icon"
                        className="text-destructive"
                        title="Archive calibration record"
                    >
                        <Archive className="h-4 w-4" />
                    </Button>
                </AlertDialogTrigger>
                <AlertDialogContent>
                    <AlertDialogHeader>
                        <AlertDialogTitle>Archive calibration record?</AlertDialogTitle>
                        <AlertDialogDescription>
                            It&rsquo;s archived, not erased: its history is kept and it can be restored from Data Management.
                        </AlertDialogDescription>
                    </AlertDialogHeader>
                    <AlertDialogFooter>
                        <AlertDialogCancel>Cancel</AlertDialogCancel>
                        <AlertDialogAction
                            onClick={handleDelete}
                            className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
                        >
                            Archive
                        </AlertDialogAction>
                    </AlertDialogFooter>
                </AlertDialogContent>
            </AlertDialog>
            )}
        </div>
    );
}
