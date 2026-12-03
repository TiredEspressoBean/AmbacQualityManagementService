import { useState } from "react"
import { useParams, Link } from "@tanstack/react-router"
import { useRetrieveDocument } from "@/hooks/useRetrieveDocument"
import { isNotFound } from "@/lib/api/describeApiError"
import { classificationLabel } from "@/lib/classification"
import { usePermissionSet } from "@/hooks/useMyPermissions"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { Button } from "@/components/ui/button"
import { Badge } from "@/components/ui/badge"
import { StatusBadge } from "@/components/ui/status-badge"
import {
    ArrowLeft,
    Download,
    Edit,
    Loader2,
    FileText,
    History,
    ShieldCheck,
    ScrollText,
    FilePlus2,
} from "lucide-react"
import { DocumentOverviewTab } from "./tabs/DocumentOverviewTab"
import { DocumentVersionsTab } from "./tabs/DocumentVersionsTab"
import { DocumentApprovalTab } from "./tabs/DocumentApprovalTab"
import { DocumentAuditTab } from "./tabs/DocumentAuditTab"
import { DocumentRevisionModal } from "@/components/document-revision-modal"
import { DocumentLifecycleActions } from "@/components/documents/DocumentLifecycleActions"

export function DocumentDetailPage() {
    const { id } = useParams({ from: "/documents/$id" })
    const documentId = id
    const { data: document, isLoading, error, refetch } = useRetrieveDocument(documentId)
    const [showRevisionModal, setShowRevisionModal] = useState(false)

    const { has: hasPerm } = usePermissionSet()
    // Can create revision if document is current version — and the reader may write
    // documents (a view-only auditor saw both buttons, and the server refused them).
    // Not while it awaits approval: the server refuses, as a revision would strand the request.
    const canCreateRevision = document?.is_current_version !== false && hasPerm("add_documents")
        && document?.status !== "UNDER_REVIEW"
    const canEdit = hasPerm("change_documents")

    if (isLoading) {
        return (
            <div className="container mx-auto p-6 flex items-center justify-center min-h-[400px]">
                <Loader2 className="h-8 w-8 animate-spin" />
            </div>
        )
    }

    // A failed load is not a missing document: during an outage this said "not found".
    if (error && !isNotFound(error)) {
        return (
            <div className="container mx-auto p-6">
                <div className="text-center py-12">
                    <h2 className="text-xl font-semibold mb-2">Couldn&rsquo;t load this document</h2>
                    <p className="text-muted-foreground mb-4">
                        The server didn&rsquo;t answer. Try again in a moment.
                    </p>
                    <Button variant="outline" onClick={() => void refetch()}>Try again</Button>
                </div>
            </div>
        )
    }

    if (error || !document) {
        return (
            <div className="container mx-auto p-6">
                <div className="text-center py-12">
                    <h2 className="text-xl font-semibold mb-2">Document Not Found</h2>
                    <p className="text-muted-foreground mb-4">
                        The document you're looking for doesn't exist or you don't have access.
                    </p>
                    <Link to="/documents">
                        <Button variant="outline">
                            <ArrowLeft className="h-4 w-4 mr-2" />
                            Back to Documents
                        </Button>
                    </Link>
                </div>
            </div>
        )
    }

    const handleDownload = () => {
        // Open download URL in new tab
        window.open(`/api/Documents/${documentId}/download/`, '_blank')
    }

    return (
        <div className="container mx-auto p-6">
            {/* Header */}
            <div className="mb-6">
                <div className="flex items-center gap-2 text-sm text-muted-foreground mb-2">
                    <Link to="/documents" className="hover:text-foreground">
                        Documents
                    </Link>
                    <span>/</span>
                    <span>{document.file_name}</span>
                </div>

                <div className="flex items-start justify-between">
                    <div>
                        <div className="flex items-center gap-3 mb-2">
                            <FileText className="h-8 w-8 text-muted-foreground" />
                            <h1 className="text-2xl font-bold">{document.file_name}</h1>
                        </div>
                        <div className="flex items-center gap-2">
                            {document.document_type_info?.code != null && (
                                <Badge variant="outline" className="font-mono">
                                    {String(document.document_type_info.code)}
                                </Badge>
                            )}
                            <Badge variant="outline">
                                v{document.version || 1}
                            </Badge>
                            <StatusBadge
                                status={document.status}
                                label={document.superseded_by_version
                                    ? `Superseded by v${document.superseded_by_version}`
                                    : document.status_display || document.status}
                            />
                            <StatusBadge
                                status={document.classification?.toUpperCase()}
                                label={classificationLabel(document.classification)}
                            />
                        </div>
                    </div>

                    <div className="flex items-center gap-2">
                        <DocumentLifecycleActions document={document} />
                        <Button variant="outline" onClick={handleDownload}>
                            <Download className="h-4 w-4 mr-2" />
                            Download
                        </Button>
                        {canCreateRevision && (
                            <Button variant="outline" onClick={() => setShowRevisionModal(true)}>
                                <FilePlus2 className="h-4 w-4 mr-2" />
                                Create Revision
                            </Button>
                        )}
                        {canEdit && (
                            <Link to="/documents/$id/edit" params={{ id: String(documentId) }}>
                                <Button variant="outline">
                                    <Edit className="h-4 w-4 mr-2" />
                                    Edit
                                </Button>
                            </Link>
                        )}
                    </div>
                </div>
            </div>

            {/* Tabs */}
            <Tabs defaultValue="overview" className="space-y-4">
                <TabsList>
                    <TabsTrigger value="overview" className="gap-2">
                        <FileText className="h-4 w-4" />
                        Overview
                    </TabsTrigger>
                    <TabsTrigger value="versions" className="gap-2">
                        <History className="h-4 w-4" />
                        Versions
                    </TabsTrigger>
                    <TabsTrigger value="approval" className="gap-2">
                        <ShieldCheck className="h-4 w-4" />
                        Approval
                    </TabsTrigger>
                    <TabsTrigger value="audit" className="gap-2">
                        <ScrollText className="h-4 w-4" />
                        Audit Trail
                    </TabsTrigger>
                </TabsList>

                <TabsContent value="overview">
                    <DocumentOverviewTab document={document} />
                </TabsContent>

                <TabsContent value="versions">
                    <DocumentVersionsTab document={document} />
                </TabsContent>

                <TabsContent value="approval">
                    <DocumentApprovalTab document={document} />
                </TabsContent>

                <TabsContent value="audit">
                    <DocumentAuditTab document={document} />
                </TabsContent>
            </Tabs>

            {/* Revision Modal */}
            <DocumentRevisionModal
                documentId={documentId}
                documentName={document.file_name}
                isOpen={showRevisionModal}
                onClose={() => setShowRevisionModal(false)}
            />
        </div>
    )
}
