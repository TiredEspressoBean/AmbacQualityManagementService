import type { PendingApproval } from "@/hooks/useMyPendingApprovals";

/** Where an approval is decided: the artifact's own detail page, which hosts the real
 *  approval surface (ApprovalSignaturePanel for change control, DocumentApprovalTab /
 *  CapaApprovalTab elsewhere) — drawn signature + password capture. Nothing approves
 *  inline; it routes. Shared by the Inbox and the home "Needs you" card. */
export function getApprovalReferenceUrl(approval: PendingApproval): string {
    const id = approval.object_id;
    const contentType = approval.content_object_info?.type?.toLowerCase() ?? "";
    const approvalType = approval.approval_type ?? "";

    // Change-control artifacts.
    if (contentType.includes("processchangerequest") || approvalType.startsWith("PCR")) {
        return `/quality/change-control/pcrs/${id}`;
    }
    if (contentType.includes("processchangeorder") || approvalType.startsWith("PCO")) {
        return `/quality/change-control/pcos/${id}`;
    }
    if (contentType.includes("processchangenotice") || approvalType.startsWith("PCN")) {
        return `/quality/change-control/pcns/${id}`;
    }
    // Accepting a receiving lot with its sample unfinished: decided on the lot's page.
    // A life-limit extension: decided on the tool's or part's page (its Life section).
    if (approvalType === "LIFE_LIMIT_EXTENSION" && approval.content_object_info?.page) {
        return approval.content_object_info.page;
    }
    if (approvalType === "RECEIVING_ACCEPT_INCOMPLETE" && approval.content_object_info?.material_lot_id) {
        return `/production/receiving-inspection/${approval.content_object_info.material_lot_id}`;
    }
    // CAPA / Documents.
    if (contentType.includes("capa") || approvalType.includes("CAPA")) {
        return `/quality/capas/${id}`;
    }
    if (contentType.includes("document") || approvalType.includes("DOCUMENT")) {
        return `/documents/${id}`;
    }
    return "#";
}
