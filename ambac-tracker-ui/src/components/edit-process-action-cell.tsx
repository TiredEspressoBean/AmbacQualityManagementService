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
import {Button} from "@/components/ui/button";
import {Delete, Workflow} from "lucide-react";
import {useNavigate} from "@tanstack/react-router";
import {useState} from "react";
import {useDeleteProcesses} from "@/hooks/useDeleteProcess.ts";
import {toast} from "sonner";

type Props = {
    processId: string;
    /** Only a draft is archived from the list: an approved or deprecated routing is
     *  retired by deprecating it (a red delete on Approved rows, walk 2026-12-02). */
    status?: string | null;
};

export function EditProcessActionsCell({processId, status}: Props) {
    const navigate = useNavigate();
    const [open, setOpen] = useState(false);
    const deleteProcess = useDeleteProcesses();

    const handleEditFlow = () => {
        navigate({
            to: "/process-flow",
            search: { id: processId },
        });
    };

    const deletingProcess = () => {
        deleteProcess.mutate(processId, {
            onSuccess: () => {
                setOpen(false);
                toast.success("Process archived.");
            }, onError: (error) => {
                console.error("Failed to delete process:", error);
            },
        });
    };

    return (<div className="flex items-center gap-1">
        <Button
            variant="ghost"
            size="icon"
            onClick={handleEditFlow}
            title="Open the process flow"
        >
            <Workflow className="h-4 w-4"/>
        </Button>
        {(status ?? "DRAFT") === "DRAFT" && <AlertDialog open={open} onOpenChange={setOpen}>
            <AlertDialogTrigger asChild>
                <Button
                    variant="ghost"
                    size="icon"
                    className="text-destructive"
                    title="Archive this draft"
                >
                    <Delete className="h-4 w-4"/>
                </Button>
            </AlertDialogTrigger>
            <AlertDialogContent>
                <AlertDialogHeader>
                    <AlertDialogTitle>
                        Archive this draft process?
                    </AlertDialogTitle>
                    <AlertDialogDescription>
                        It&rsquo;s archived, not erased: its history is kept, but it leaves the process list and
                        can&rsquo;t be brought back from there. To retire a routing that&rsquo;s in use, deprecate it instead.
                    </AlertDialogDescription>
                </AlertDialogHeader>
                <AlertDialogFooter>
                    <AlertDialogCancel>Cancel</AlertDialogCancel>
                    <AlertDialogAction
                        onClick={deletingProcess}
                        className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
                    >
                        Archive
                    </AlertDialogAction>
                </AlertDialogFooter>
            </AlertDialogContent>
        </AlertDialog>}
    </div>);
}
