import { Button } from "@/components/ui/button"
import { schemas } from "@/lib/api/generated"
import { z } from "zod"
import { usePartOpenDisposition } from "@/hooks/usePartOpenDisposition"
import { Link } from "@tanstack/react-router"
import { ExternalLink, Loader2 } from "lucide-react"
import { ReportButton } from "@/components/reports/ReportButton"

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

    // Lookup resolved: link to edit if a disposition exists, else create.
    return (
        <div className="flex flex-wrap gap-2">
            {activeDisposition ? (
                <Link to="/production/dispositions/$id/edit" params={{ id: String(activeDisposition.id) }}>
                    <Button size="sm" className="gap-2">
                        <ExternalLink className="h-3 w-3" />
                        Edit Disposition
                    </Button>
                </Link>
            ) : (
                <Link to="/quality/ncrs/new" search={{ parts: String(part.id) }}>
                    <Button size="sm" variant="outline" className="gap-2">
                        <ExternalLink className="h-3 w-3" />
                        Raise NCR
                    </Button>
                </Link>
            )}
            {/* The removable tag for the unit itself (ISO 9001 8.7.1). */}
            {TAGGABLE.includes(String(part.part_status)) && (
                <ReportButton reportType="hold_tag" label="Hold tag" params={{ part_id: String(part.id) }} />
            )}
        </div>
    )
}
