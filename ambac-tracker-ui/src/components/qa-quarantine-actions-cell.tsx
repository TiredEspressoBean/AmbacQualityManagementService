import { Button } from "@/components/ui/button"
import { schemas } from "@/lib/api/generated"
import { z } from "zod"
import { usePartOpenDisposition } from "@/hooks/usePartOpenDisposition"
import { Link } from "@tanstack/react-router"
import { ChevronDown, Download, ExternalLink, Loader2, Mail } from "lucide-react"
import {
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuLabel,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { useReportEmail } from "@/hooks/useReportEmail"

/** Part statuses the hold tag prints for — the adapter refuses any other. */
const TAGGABLE = ["QUARANTINED", "ON_HOLD", "REWORK_NEEDED", "SCRAPPED"]

type PartType = z.infer<typeof schemas.Parts>

interface PartActionsCellProps {
    part: PartType
    onPass?: (part: PartType) => void
    onError?: (part: PartType) => void
    onArchive?: (part: PartType) => void
}

export function QaQuarantineActionsCell({ part }: PartActionsCellProps) {
    // The part's open disposition (auto-created when a QR fails), looked up with the
    // other rows on the page in one request.
    const { data: activeDisposition, isLoading, isError } = usePartOpenDisposition(String(part.id))

    // Wait for the lookup before offering an action. Rendering the "create"
    // button while the query is still in flight (data === undefined) would let
    // someone raise an NCR for a part that ALREADY has an open
    // disposition — a duplicate NCR. Show a spinner until we actually know.
    if (isLoading) {
        return (
            <div className="flex flex-wrap gap-2">
                <Button size="sm" variant="outline" className="gap-2" disabled>
                    <Loader2 className="h-3 w-3 animate-spin" />
                    Checking…
                </Button>
            </div>
        )
    }

    // On error we also can't safely offer "create" (we don't know if one
    // exists) — surface a disabled state rather than risk a duplicate.
    if (isError) {
        return (
            <div className="flex flex-wrap gap-2">
                <Button size="sm" variant="outline" disabled>
                    Unavailable
                </Button>
            </div>
        )
    }

    // Lookup resolved: edit the disposition if one exists, else raise an NCR. One
    // menu per row: two stacked buttons made every row 89px tall (walk 2026-12-03).
    return <ActionsMenu part={part} dispositionId={activeDisposition ? String(activeDisposition.id) : null} />
}

function ActionsMenu({ part, dispositionId }: { part: PartType; dispositionId: string | null }) {
    const { requestReport, downloadReport, isRequesting } = useReportEmail()
    const tagParams = { part_id: String(part.id) }
    return (
        <DropdownMenu>
            <DropdownMenuTrigger asChild>
                <Button size="sm" variant={dispositionId ? "default" : "outline"} className="gap-1">
                    {isRequesting ? <Loader2 className="h-3 w-3 animate-spin" /> : null}
                    Actions
                    <ChevronDown className="h-3 w-3" />
                </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end" className="w-48">
                {dispositionId ? (
                    <DropdownMenuItem asChild>
                        <Link to="/production/dispositions/$id/edit" params={{ id: dispositionId }}>
                            <ExternalLink className="h-4 w-4" />
                            Edit disposition
                        </Link>
                    </DropdownMenuItem>
                ) : (
                    <DropdownMenuItem asChild>
                        <Link to="/quality/ncrs/new" search={{ parts: String(part.id) }}>
                            <ExternalLink className="h-4 w-4" />
                            Raise NCR
                        </Link>
                    </DropdownMenuItem>
                )}
                {/* The removable tag for the unit itself (ISO 9001 8.7.1). */}
                {TAGGABLE.includes(String(part.part_status)) && (
                    <>
                        <DropdownMenuSeparator />
                        <DropdownMenuLabel>Hold tag</DropdownMenuLabel>
                        <DropdownMenuItem disabled={isRequesting} onSelect={() => void downloadReport("hold_tag", tagParams)}>
                            <Download className="h-4 w-4" />
                            Download PDF
                        </DropdownMenuItem>
                        <DropdownMenuItem disabled={isRequesting} onSelect={() => void requestReport("hold_tag", tagParams)}>
                            <Mail className="h-4 w-4" />
                            Email me
                        </DropdownMenuItem>
                    </>
                )}
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
