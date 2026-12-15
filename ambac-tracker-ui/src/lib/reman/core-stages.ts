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

type ScrapRouted = { scrap_route?: "DIRECT" | "NONCONFORMANCE" | null } | null | undefined;

/** Whether the unit is scrapped directly (Scrap…) — the server's rule (`scrap_route` on
 * the core, from services/reman/core.scrap_route). A rebuilt unit is scrapped only
 * through a nonconformance (`scrapsByNonconformance`); a gone one not at all. Read from
 * the core rather than a list kept here. Both the core's page and the cores list ask. */
export function isScrappable(core: ScrapRouted): boolean {
    return core?.scrap_route === "DIRECT";
}

/** A finished unit: scrapped only by a nonconformance's SCRAP disposition. */
export function scrapsByNonconformance(core: ScrapRouted): boolean {
    return core?.scrap_route === "NONCONFORMANCE";
}

/** Why a core was scrapped — the categories a person may choose. NONCONFORMANCE and
 * CONTRACT_DESTRUCTION are set by the server. */
export const SCRAP_REASON_CHOICES = [
    { value: "DAMAGED_AT_TEARDOWN", label: "Damaged at teardown" },
    { value: "CONDITION_NOT_INSPECTED", label: "Condition not covered by inspection" },
    { value: "HANDLING_OR_STORAGE", label: "Handling or storage damage" },
    { value: "CUSTOMER_INSTRUCTION", label: "Customer instruction" },
    { value: "OTHER", label: "Other" },
] as const;

/** Every category's label, the server-set ones too — for display and the list filter. */
export const SCRAP_REASON_LABEL: Record<string, string> = {
    ...Object.fromEntries(SCRAP_REASON_CHOICES.map((c) => [c.value, c.label])),
    NONCONFORMANCE: "Nonconformance (scrap disposition)",
    CONTRACT_DESTRUCTION: "Destroyed per contract",
};

/** Categories whose note must say what. */
export const SCRAP_NOTE_REQUIRED = new Set(["OTHER", "CONDITION_NOT_INSPECTED"]);

export const DESTRUCTION_METHODS = [
    { value: "CRUSHED", label: "Crushed" },
    { value: "CUT", label: "Cut" },
    { value: "DRILLED", label: "Drilled" },
    { value: "OTHER", label: "Other" },
] as const;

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
