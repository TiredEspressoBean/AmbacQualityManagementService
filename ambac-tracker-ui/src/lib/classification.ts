/** A document's classification level in words — the model's own choice labels
 *  (Tracker.models.core.ClassificationLevel), so the badge, the dashboard, the
 *  overview and the audit trail (which prints the model's label) read the same.
 *  It was spelled three ways: "INTERNAL", "Internal", "Internal Use". */
export const CLASSIFICATION_LABEL: Record<string, string> = {
    PUBLIC: "Public",
    INTERNAL: "Internal Use",
    CONFIDENTIAL: "Confidential",
    RESTRICTED: "Restricted",
    SECRET: "Secret",
};

export function classificationLabel(value: string | null | undefined): string {
    if (!value) return "—";
    return CLASSIFICATION_LABEL[value.toUpperCase()] ?? value;
}
