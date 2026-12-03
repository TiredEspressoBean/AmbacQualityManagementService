/** A work center's kind in words. Shown as a neutral badge: the kinds are categories,
 *  not states, so a status tone would mislabel them (Receiving read as a warning). */
export type WorkCenterKind = "PRODUCTION" | "INSPECTION" | "RECEIVING" | "OSP";

export const WORK_CENTER_KIND_LABEL: Record<WorkCenterKind, string> = {
    PRODUCTION: "Production",
    INSPECTION: "Inspection",
    RECEIVING: "Receiving",
    OSP: "OSP",
};

export function workCenterKindLabel(kind: string | null | undefined): string {
    if (!kind) return "—";
    return WORK_CENTER_KIND_LABEL[kind as WorkCenterKind] ?? kind;
}
