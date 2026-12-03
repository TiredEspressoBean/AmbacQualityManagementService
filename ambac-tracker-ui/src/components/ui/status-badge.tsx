import { cn } from "@/lib/utils";
import { Badge } from "@/components/ui/badge";
import {
    Clock,
    CheckCircle2,
    XCircle,
    AlertTriangle,
    PlayCircle,
    PauseCircle,
    FileEdit,
    Send,
    Archive,
    Ban,
    UserPlus,
    ShieldCheck,
    ShieldX,
    Wrench,
    Gauge,
    CircleDot,
    CircleSlash,
    HelpCircle,
    Package,
    Warehouse,
    RotateCcw,
    Eye,
    Truck,
    Search,
    Inbox,
    type LucideIcon,
} from "lucide-react";

/**
 * Status configuration with colors, icons, and labels.
 * Colors use Tailwind classes with dark mode variants.
 */
interface StatusConfig {
    icon: LucideIcon;
    colorClass: string;
    label: string;
}

/**
 * Semantic color mappings - these define the visual meaning.
 * All colors include dark mode support.
 */
// Theme tokens, one rule for every status badge (ruling 2026-12-02): a tint and a
// border in the meaning's colour, the text in the foreground colour so it reads in both
// themes, and the icon in the meaning's colour. The palette classes with dark: variants
// put two different yellows side by side with token badges (walk 2026-12-03). Written
// out in full: Tailwind only sees class names that appear whole in the source.
const COLORS = {
    // Success states
    success: "bg-success/15 text-foreground border-success/40 [&_svg]:text-success",
    successLight: "bg-success/10 text-foreground border-success/30 [&_svg]:text-success",

    // Warning states
    warning: "bg-warning/15 text-foreground border-warning/40 [&_svg]:text-warning",
    warningLight: "bg-warning/10 text-foreground border-warning/30 [&_svg]:text-warning",

    // Danger/Error states
    danger: "bg-destructive/15 text-foreground border-destructive/40 [&_svg]:text-destructive",
    dangerLight: "bg-destructive/10 text-foreground border-destructive/30 [&_svg]:text-destructive",

    // Info/Active states
    info: "bg-info/15 text-foreground border-info/40 [&_svg]:text-info",
    infoLight: "bg-info/10 text-foreground border-info/30 [&_svg]:text-info",

    // Verification / review: info's hue (no separate purple token)
    purple: "bg-info/15 text-foreground border-info/40 [&_svg]:text-info",
    purpleLight: "bg-info/10 text-foreground border-info/30 [&_svg]:text-info",

    // Hold, containment: warning's hue
    orange: "bg-warning/20 text-foreground border-warning/50 [&_svg]:text-warning",

    // Neutral
    neutral: "bg-muted text-foreground border-border [&_svg]:text-muted-foreground",
    neutralLight: "bg-muted/60 text-muted-foreground border-border",
} as const;

/**
 * Master status configuration.
 * Keys are normalized to UPPERCASE for consistent lookup.
 */
const STATUS_CONFIG: Record<string, StatusConfig> = {
    // ═══════════════════════════════════════════════════════════════
    // APPROVAL STATUSES
    // ═══════════════════════════════════════════════════════════════
    APPROVED: { icon: CheckCircle2, colorClass: COLORS.success, label: "Approved" },
    REJECTED: { icon: XCircle, colorClass: COLORS.danger, label: "Rejected" },
    DELEGATED: { icon: UserPlus, colorClass: COLORS.info, label: "Delegated" },
    NOT_REQUIRED: { icon: CircleSlash, colorClass: COLORS.neutral, label: "Not Required" },

    // ═══════════════════════════════════════════════════════════════
    // DOCUMENT STATUSES
    // ═══════════════════════════════════════════════════════════════
    DRAFT: { icon: FileEdit, colorClass: COLORS.neutral, label: "Draft" },
    UNDER_REVIEW: { icon: Clock, colorClass: COLORS.warning, label: "Under Review" },
    RELEASED: { icon: Send, colorClass: COLORS.info, label: "Released" },
    OBSOLETE: { icon: Archive, colorClass: COLORS.danger, label: "Obsolete" },

    // ═══════════════════════════════════════════════════════════════
    // WORKFLOW/TASK STATUSES
    // ═══════════════════════════════════════════════════════════════
    PENDING: { icon: Clock, colorClass: COLORS.warning, label: "Pending" },
    IN_PROGRESS: { icon: PlayCircle, colorClass: COLORS.info, label: "In Progress" },
    COMPLETED: { icon: CheckCircle2, colorClass: COLORS.success, label: "Completed" },
    ON_HOLD: { icon: PauseCircle, colorClass: COLORS.orange, label: "On Hold" },
    CANCELLED: { icon: Ban, colorClass: COLORS.neutral, label: "Cancelled" },
    BLOCKED: { icon: XCircle, colorClass: COLORS.danger, label: "Blocked" },
    NOT_STARTED: { icon: CircleDot, colorClass: COLORS.neutral, label: "Not Started" },

    // ═══════════════════════════════════════════════════════════════
    // ORDER STATUSES
    // ═══════════════════════════════════════════════════════════════
    RFI: { icon: HelpCircle, colorClass: COLORS.neutral, label: "RFI" },

    // ═══════════════════════════════════════════════════════════════
    // CAPA STATUSES
    // ═══════════════════════════════════════════════════════════════
    OPEN: { icon: CircleDot, colorClass: COLORS.info, label: "Open" },
    PENDING_VERIFICATION: { icon: ShieldCheck, colorClass: COLORS.purple, label: "Pending Verification" },
    CLOSED: { icon: CheckCircle2, colorClass: COLORS.success, label: "Closed" },

    // ═══════════════════════════════════════════════════════════════
    // VERIFICATION STATUSES
    // ═══════════════════════════════════════════════════════════════
    UNVERIFIED: { icon: ShieldX, colorClass: COLORS.neutral, label: "Unverified" },
    VERIFIED: { icon: ShieldCheck, colorClass: COLORS.success, label: "Verified" },
    DISPUTED: { icon: AlertTriangle, colorClass: COLORS.danger, label: "Disputed" },

    // ═══════════════════════════════════════════════════════════════
    // EFFECTIVENESS RESULTS
    // ═══════════════════════════════════════════════════════════════
    CONFIRMED: { icon: CheckCircle2, colorClass: COLORS.success, label: "Effective" },
    NOT_EFFECTIVE: { icon: XCircle, colorClass: COLORS.danger, label: "Not Effective" },
    INCONCLUSIVE: { icon: HelpCircle, colorClass: COLORS.warning, label: "Inconclusive" },

    // ═══════════════════════════════════════════════════════════════
    // QUALITY REPORT STATUSES
    // ═══════════════════════════════════════════════════════════════
    PASS: { icon: CheckCircle2, colorClass: COLORS.success, label: "Pass" },
    PASSED: { icon: CheckCircle2, colorClass: COLORS.success, label: "Passed" },
    FAIL: { icon: XCircle, colorClass: COLORS.danger, label: "Fail" },
    FAILED: { icon: XCircle, colorClass: COLORS.danger, label: "Failed" },

    // ═══════════════════════════════════════════════════════════════
    // PART STATUSES
    // ═══════════════════════════════════════════════════════════════
    AWAITING_QA: { icon: Eye, colorClass: COLORS.purple, label: "Awaiting QA" },
    REWORK_NEEDED: { icon: RotateCcw, colorClass: COLORS.orange, label: "Rework Needed" },
    REWORK_IN_PROGRESS: { icon: RotateCcw, colorClass: COLORS.info, label: "Rework In Progress" },
    QUARANTINED: { icon: AlertTriangle, colorClass: COLORS.danger, label: "Quarantined" },
    READY_FOR_NEXT_STEP: { icon: CheckCircle2, colorClass: COLORS.successLight, label: "Ready for Next Step" },
    IN_STOCK: { icon: Warehouse, colorClass: COLORS.neutral, label: "In Stock" },
    SCRAPPED: { icon: XCircle, colorClass: COLORS.danger, label: "Scrapped" },
    AT_OUTSIDE_PROCESS: { icon: Truck, colorClass: COLORS.info, label: "At Outside Process" },

    // ═══════════════════════════════════════════════════════════════
    // TERMINAL / SHIPPING STATUSES
    // ═══════════════════════════════════════════════════════════════
    SHIPPED: { icon: Package, colorClass: COLORS.success, label: "Shipped" },
    STOCK: { icon: Warehouse, colorClass: COLORS.neutral, label: "In Stock" },
    RETURNED: { icon: RotateCcw, colorClass: COLORS.warning, label: "Returned" },
    AWAITING_PICKUP: { icon: Truck, colorClass: COLORS.warning, label: "Awaiting Pickup" },
    CORE_BANKED: { icon: Warehouse, colorClass: COLORS.neutral, label: "Core Banked" },
    RMA_CLOSED: { icon: CheckCircle2, colorClass: COLORS.success, label: "RMA Closed" },
    // Reman: taken apart, its components now parts of their own. Neutral, not success —
    // it was not built.
    DISMANTLED: { icon: Package, colorClass: COLORS.neutral, label: "Dismantled" },

    // ═══════════════════════════════════════════════════════════════
    // MATERIAL LOT STATUSES
    // ═══════════════════════════════════════════════════════════════
    RECEIVED: { icon: Inbox, colorClass: COLORS.info, label: "Received" },
    IN_USE: { icon: PlayCircle, colorClass: COLORS.info, label: "In Use" },
    CONSUMED: { icon: CheckCircle2, colorClass: COLORS.neutral, label: "Consumed" },
    QUARANTINE: { icon: AlertTriangle, colorClass: COLORS.danger, label: "Quarantine" },

    // Reman core stages are NOT here: several share names with lot and part statuses
    // (RECEIVED, RETURNED, SCRAPPED) and mean different things. Their labels live in
    // src/lib/reman/core-stages.ts. (A DISASSEMBLY_COMPLETE entry here named a stage
    // that never existed.)

    // ═══════════════════════════════════════════════════════════════
    // SCHEDULE SLOT STATUSES
    // ═══════════════════════════════════════════════════════════════
    SCHEDULED: { icon: Clock, colorClass: COLORS.info, label: "Scheduled" },

    // ═══════════════════════════════════════════════════════════════
    // PROCESS STATUSES
    // ═══════════════════════════════════════════════════════════════
    PENDING_APPROVAL: { icon: Clock, colorClass: COLORS.warning, label: "Pending Approval" },
    DEPRECATED: { icon: Archive, colorClass: COLORS.neutral, label: "Deprecated" },

    // ═══════════════════════════════════════════════════════════════
    // FPI STATUSES
    // ═══════════════════════════════════════════════════════════════
    WAIVED: { icon: CircleSlash, colorClass: COLORS.neutral, label: "Waived" },

    // ═══════════════════════════════════════════════════════════════
    // EXECUTION STATUSES
    // ═══════════════════════════════════════════════════════════════
    CLAIMED: { icon: UserPlus, colorClass: COLORS.info, label: "Claimed" },
    SKIPPED: { icon: CircleSlash, colorClass: COLORS.neutral, label: "Skipped" },
    ROLLED_BACK: { icon: RotateCcw, colorClass: COLORS.warning, label: "Rolled Back" },

    // ═══════════════════════════════════════════════════════════════
    // ORDER STATUSES
    // ═══════════════════════════════════════════════════════════════
    READY_FOR_QA: { icon: Search, colorClass: COLORS.purple, label: "Ready for QA" },

    // ═══════════════════════════════════════════════════════════════
    // EQUIPMENT STATUSES
    // ═══════════════════════════════════════════════════════════════
    IN_SERVICE: { icon: CheckCircle2, colorClass: COLORS.success, label: "In Service" },
    OUT_OF_SERVICE: { icon: XCircle, colorClass: COLORS.danger, label: "Out of Service" },
    IN_CALIBRATION: { icon: Gauge, colorClass: COLORS.info, label: "In Calibration" },
    IN_MAINTENANCE: { icon: Wrench, colorClass: COLORS.warning, label: "In Maintenance" },
    RETIRED: { icon: Archive, colorClass: COLORS.neutral, label: "Retired" },

    // ═══════════════════════════════════════════════════════════════
    // TRAINING STATUSES
    // ═══════════════════════════════════════════════════════════════
    VALID: { icon: CheckCircle2, colorClass: COLORS.success, label: "Valid" },
    EXPIRING_SOON: { icon: Clock, colorClass: COLORS.warning, label: "Expiring Soon" },
    EXPIRED: { icon: XCircle, colorClass: COLORS.danger, label: "Expired" },

    // ═══════════════════════════════════════════════════════════════
    // CALIBRATION STATUSES & RESULTS
    // ═══════════════════════════════════════════════════════════════
    CURRENT: { icon: CheckCircle2, colorClass: COLORS.success, label: "Current" },
    DUE_SOON: { icon: Clock, colorClass: COLORS.warning, label: "Due Soon" },
    OVERDUE: { icon: XCircle, colorClass: COLORS.danger, label: "Overdue" },
    // An older calibration of a gauge that has a newer one: history, not in force.
    SUPERSEDED: { icon: Clock, colorClass: COLORS.neutral, label: "Superseded" },
    IN_TOLERANCE: { icon: CheckCircle2, colorClass: COLORS.success, label: "In Tolerance" },
    OUT_OF_TOLERANCE: { icon: XCircle, colorClass: COLORS.danger, label: "Out of Tolerance" },
    ADJUSTED: { icon: Wrench, colorClass: COLORS.warning, label: "Adjusted" },
    LIMITED: { icon: AlertTriangle, colorClass: COLORS.warning, label: "Limited Use" },

    // ═══════════════════════════════════════════════════════════════
    // SEVERITY LEVELS
    // ═══════════════════════════════════════════════════════════════
    CRITICAL: { icon: AlertTriangle, colorClass: COLORS.danger, label: "Critical" },
    MAJOR: { icon: AlertTriangle, colorClass: COLORS.orange, label: "Major" },
    MINOR: { icon: CircleDot, colorClass: COLORS.warning, label: "Minor" },

    // ═══════════════════════════════════════════════════════════════
    // PRIORITY LEVELS
    // ═══════════════════════════════════════════════════════════════
    LOW: { icon: CircleDot, colorClass: COLORS.neutral, label: "Low" },
    NORMAL: { icon: CircleDot, colorClass: COLORS.info, label: "Normal" },
    HIGH: { icon: AlertTriangle, colorClass: COLORS.orange, label: "High" },
    URGENT: { icon: AlertTriangle, colorClass: COLORS.danger, label: "Urgent" },

    // ═══════════════════════════════════════════════════════════════
    // TASK TYPES
    // ═══════════════════════════════════════════════════════════════
    CONTAINMENT: { icon: PauseCircle, colorClass: COLORS.orange, label: "Containment" },
    CORRECTIVE: { icon: Wrench, colorClass: COLORS.info, label: "Corrective" },
    PREVENTIVE: { icon: ShieldCheck, colorClass: COLORS.purple, label: "Preventive" },

    // ═══════════════════════════════════════════════════════════════
    // CLASSIFICATION LEVELS
    // ═══════════════════════════════════════════════════════════════
    PUBLIC: { icon: CircleDot, colorClass: COLORS.success, label: "Public" },
    INTERNAL: { icon: CircleDot, colorClass: COLORS.info, label: "Internal" },
    CONFIDENTIAL: { icon: ShieldCheck, colorClass: COLORS.danger, label: "Confidential" },

    // ═══════════════════════════════════════════════════════════════
    // NUMERIC ENUMS (from backend)
    // ═══════════════════════════════════════════════════════════════
    // Priority: 1=Urgent, 2=High, 3=Normal, 4=Low
    "1": { icon: AlertTriangle, colorClass: COLORS.danger, label: "Urgent" },
    "2": { icon: AlertTriangle, colorClass: COLORS.orange, label: "High" },
    "3": { icon: CircleDot, colorClass: COLORS.info, label: "Normal" },
    "4": { icon: CircleDot, colorClass: COLORS.neutral, label: "Low" },

    // Action: 0=Create, 1=Update, 2=Delete, 3=Access (audit log)
    "0": { icon: CircleDot, colorClass: COLORS.success, label: "Create" },
    // "1" already mapped to Urgent above - audit uses action_display instead
    // "2" would conflict - audit uses action_display instead
    // "3" would conflict - audit uses action_display instead
};

// Default fallback for unknown statuses
const DEFAULT_CONFIG: StatusConfig = {
    icon: HelpCircle,
    colorClass: COLORS.neutral,
    label: "",  // Empty so unmapped statuses fall through to formatted string display
};

/**
 * Normalizes status string for lookup.
 * Converts to uppercase and replaces spaces/hyphens with underscores.
 * Handles non-string inputs gracefully.
 */
function normalizeStatus(status: unknown): string {
    if (status == null) return "UNKNOWN";
    const str = typeof status === "string" ? status : String(status);
    return str.toUpperCase().replace(/[\s-]/g, "_");
}

export interface StatusBadgeProps {
    /** The status value (case-insensitive, supports snake_case, SCREAMING_CASE, or spaces). Accepts non-string values which are converted to strings. */
    status: string | number | null | undefined;
    /** Optional display label override. If not provided, uses the configured label or formats the status. */
    label?: string;
    /** Whether to show the icon. Defaults to true. */
    showIcon?: boolean;
    /** Size variant */
    size?: "sm" | "default";
    /** Additional className */
    className?: string;
}

/**
 * Unified status badge component with consistent styling across the app.
 *
 * @example
 * // Basic usage
 * <StatusBadge status="APPROVED" />
 * <StatusBadge status="pending" />
 * <StatusBadge status="in_progress" />
 *
 * @example
 * // With custom label
 * <StatusBadge status="IN_PROGRESS" label="Working..." />
 *
 * @example
 * // Without icon
 * <StatusBadge status="COMPLETED" showIcon={false} />
 *
 * @example
 * // Small size
 * <StatusBadge status="APPROVED" size="sm" />
 */
export function StatusBadge({
    status,
    label,
    showIcon = true,
    size = "default",
    className,
}: StatusBadgeProps) {
    const normalizedStatus = normalizeStatus(status);
    const config = STATUS_CONFIG[normalizedStatus] || DEFAULT_CONFIG;

    // Use provided label, configured label, or format the status string
    const statusStr = status == null ? "Unknown" : String(status);
    // Lower-cased first, or an unmapped code stayed in caps ("AT OUTSIDE PROCESS").
    const displayLabel = label || config.label || statusStr.replace(/_/g, " ").toLowerCase().replace(/\b\w/g, c => c.toUpperCase());

    const Icon = config.icon;

    const sizeClasses = size === "sm"
        ? "text-xs px-1.5 py-0.5 gap-1"
        : "text-xs px-2 py-1 gap-1.5";

    const iconSize = size === "sm" ? "h-3 w-3" : "h-3.5 w-3.5";

    return (
        <Badge
            variant="outline"
            className={cn(
                "inline-flex items-center font-medium",
                sizeClasses,
                config.colorClass,
                className
            )}
        >
            {showIcon && <Icon className={cn(iconSize, "shrink-0")} />}
            <span>{displayLabel}</span>
        </Badge>
    );
}

/**
 * Helper to get just the color classes for a status (useful for custom rendering).
 */
export function getStatusColors(status: string): string {
    const normalizedStatus = normalizeStatus(status);
    return STATUS_CONFIG[normalizedStatus]?.colorClass ?? COLORS.neutral;
}

/**
 * The words a status reads as ("Ready for Next Step"), the same the badge shows —
 * for a select or a sentence that names a status.
 */
export function getStatusLabel(status: string): string {
    return STATUS_CONFIG[normalizeStatus(status)]?.label
        ?? status.replace(/_/g, " ").toLowerCase().replace(/\b\w/g, c => c.toUpperCase());
}

/**
 * Helper to get the icon component for a status.
 */
export function getStatusIcon(status: string): LucideIcon {
    const normalizedStatus = normalizeStatus(status);
    return STATUS_CONFIG[normalizedStatus]?.icon ?? HelpCircle;
}

/**
 * Export the color constants for custom usage.
 */
export { COLORS as STATUS_COLORS };
