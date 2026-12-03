/** A core's reman stages — the one place the UI names them.
 *
 * Labels mirror `Core.CORE_STATUS_CHOICES` (PartsTracker/Tracker/models/reman.py), the
 * source of truth. Every page that names a stage reads it from here, so a stage missing
 * here renders as its raw enum everywhere. Add a stage there and here, nowhere else.
 */

export const CORE_STAGE_LABEL: Record<string, string> = {
    RECEIVED: "Received",
    IN_DISASSEMBLY: "In Disassembly",
    DISASSEMBLED: "Disassembled",
    IN_REBUILD: "In Rebuild",
    REBUILT: "Rebuilt — ready to return",
    RETURNED: "Returned to customer",
    REBUILT_TO_STOCK: "Rebuilt to stock",
    SHIPPED: "Shipped on exchange",
    AWAITING_AUTHORISATION: "Awaiting customer authorisation",
    DECLINED: "Scope declined — to be returned unrepaired",
    RETURNED_UNREPAIRED: "Returned unrepaired",
    HARVESTED: "Harvested to inventory",
    SCRAPPED: "Scrapped",
};

/** The stage's label; an unknown value is shown as-is rather than hidden. */
export function coreStageLabel(stage: string | null | undefined): string {
    if (!stage) return "—";
    return CORE_STAGE_LABEL[stage] ?? stage;
}

/** Shorter forms for a list's badge, where the full label would set the column's
 *  width. The list shows the full label as the badge's title. */
const CORE_STAGE_SHORT_LABEL: Record<string, string> = {
    REBUILT: "Rebuilt",
    RETURNED: "Returned",
    SHIPPED: "Shipped",
    AWAITING_AUTHORISATION: "Awaiting authorisation",
    DECLINED: "Scope declined",
    HARVESTED: "Harvested",
};

/** The stage's short label for lists; the full label where there is no short one. */
export function coreStageShortLabel(stage: string | null | undefined): string {
    if (!stage) return "—";
    return CORE_STAGE_SHORT_LABEL[stage] ?? coreStageLabel(stage);
}

/** Stages at which the unit is still here to scrap.
 *
 * `scrap_core` accepts any stage but SCRAPPED — a core is as often found beyond use
 * DURING teardown or rebuild as at receipt — but a unit that has already left or been
 * consumed has nothing to scrap. Kept here rather than in a component because both the
 * core's page and the cores list offer the action and must agree.
 */
export const SCRAPPABLE_STAGES = new Set([
    "RECEIVED", "IN_DISASSEMBLY", "DISASSEMBLED", "IN_REBUILD", "AWAITING_AUTHORISATION",
]);

/** Whether the unit can still be scrapped at this stage. */
export function isScrappable(stage: string | null | undefined): boolean {
    return !!stage && SCRAPPABLE_STAGES.has(stage);
}

type Variant = "success" | "warning" | "info" | "danger" | "muted";

/** Badge tone: the soft tone variants every status uses (walk 2026-12-03: core stages
 *  were solid variants beside tinted statuses, two looks for one idea). Danger for
 *  scrapped, warning for what waits on someone (a decision outstanding, declined),
 *  info for work under way, success when rebuilt, muted for the rest. */
export function coreStageVariant(stage: string | null | undefined): Variant {
    switch (stage) {
        case "SCRAPPED":
            return "danger";
        case "DECLINED":
        case "AWAITING_AUTHORISATION":
            return "warning";
        case "IN_DISASSEMBLY":
        case "IN_REBUILD":
            return "info";
        case "REBUILT":
            return "success";
        default:
            return "muted";
    }
}

/** Extra badge classes for a stage; the tone variants now carry every stage. */
export function coreStageClassName(_stage: string | null | undefined): string | undefined {
    return undefined;
}
