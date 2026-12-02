import { ChevronDown, Download, FileText, Loader2, Mail } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuLabel,
    DropdownMenuSeparator,
    DropdownMenuSub,
    DropdownMenuSubContent,
    DropdownMenuSubTrigger,
    DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { useReportEmail, type ReportParams, type ReportType } from "@/hooks/useReportEmail";

/**
 * A job's paperwork — the traveler that goes with it, the requisition that draws its
 * material, and the labels for its units. One component so every page that shows a
 * work order offers the same set; the detail and control pages used to offer
 * different halves of it.
 *
 * One "Paperwork" menu, not three buttons: beside the job's own actions they pushed
 * Hold and Cancel off the side of the page (walk 2026-12-02).
 */
export function WorkOrderDocuments({ workOrderId }: { workOrderId: string | undefined }) {
    const { requestReport, downloadReport, isRequesting } = useReportEmail();
    const docs: { type: ReportType; label: string; params: ReportParams | null }[] = [
        { type: "work_order_traveler", label: "Traveler", params: workOrderId ? { id: workOrderId } : null },
        { type: "pick_list", label: "Material requisition", params: workOrderId ? { id: workOrderId } : null },
        { type: "part_id_label_batch", label: "Part labels", params: workOrderId ? { work_order_id: workOrderId } : null },
    ];
    return (
        <DropdownMenu>
            <DropdownMenuTrigger asChild>
                <Button variant="outline" size="sm" disabled={!workOrderId || isRequesting}>
                    {isRequesting ? <Loader2 className="h-4 w-4 animate-spin" /> : <FileText className="h-4 w-4" />}
                    Paperwork
                    <ChevronDown className="h-3.5 w-3.5 opacity-60" />
                </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end" className="w-52">
                <DropdownMenuLabel>Print or email</DropdownMenuLabel>
                <DropdownMenuSeparator />
                {docs.map((d) => (
                    <DropdownMenuSub key={d.type}>
                        <DropdownMenuSubTrigger disabled={!d.params}>{d.label}</DropdownMenuSubTrigger>
                        <DropdownMenuSubContent>
                            <DropdownMenuItem onSelect={() => d.params && void downloadReport(d.type, d.params)}>
                                <Download className="h-4 w-4" /> Download PDF
                            </DropdownMenuItem>
                            <DropdownMenuItem onSelect={() => d.params && void requestReport(d.type, d.params)}>
                                <Mail className="h-4 w-4" /> Email me
                            </DropdownMenuItem>
                        </DropdownMenuSubContent>
                    </DropdownMenuSub>
                ))}
            </DropdownMenuContent>
        </DropdownMenu>
    );
}
