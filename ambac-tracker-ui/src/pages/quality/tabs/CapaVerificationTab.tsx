import { format } from "date-fns";
import { formatDate } from "@/lib/date-only";
import { useState } from "react"
import { schemas, type EffectivenessResultEnum } from "@/lib/api/generated"
import { asUserInfo, userName } from "@/lib/extended-types"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Badge } from "@/components/ui/badge"
import { StatusBadge, getStatusIcon } from "@/components/ui/status-badge"
import { Button } from "@/components/ui/button"
import { Label } from "@/components/ui/label"
import { Textarea } from "@/components/ui/textarea"
import { Input } from "@/components/ui/input"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Plus, CheckCircle, User, Calendar, Pencil } from "lucide-react"
import { useCreateCapaVerification } from "@/hooks/useCreateCapaVerification"
import { useUpdateCapaVerification } from "@/hooks/useUpdateCapaVerification"
import { useQueryClient } from "@tanstack/react-query"
import { toast } from "sonner"
import { api } from "@/lib/api/generated"
import { getCookie } from "@/lib/utils"
import { usePermissionSet } from "@/hooks/useMyPermissions"
import { SecondPersonCosignDialog } from "@/components/second-person-cosign-dialog"
import { matchKey } from "@/lib/query-filters";
import { apiErrorMessage } from "@/lib/api/describeApiError";

type CapaVerificationTabProps = {
    capa: any
}


const effectivenessLabels: Record<string, string> = {
    CONFIRMED: "Effective - Confirmed",
    NOT_EFFECTIVE: "Not Effective",
    INCONCLUSIVE: "Inconclusive",
}

type VerificationFormData = {
    verification_method: string
    verification_criteria: string
    verification_date: string
    effectiveness_result: EffectivenessResultEnum | ""
    verification_notes: string
}

const initialFormData: VerificationFormData = {
    verification_method: "",
    verification_criteria: "",
    verification_date: "",
    effectiveness_result: "",
    verification_notes: "",
}

export function CapaVerificationTab({ capa }: CapaVerificationTabProps) {
    const [dialogOpen, setDialogOpen] = useState(false)
    const [editingVerification, setEditingVerification] = useState<any>(null)
    const [formData, setFormData] = useState<VerificationFormData>(initialFormData)
    const [completeDialogOpen, setCompleteDialogOpen] = useState(false)
    const [completingVerification, setCompletingVerification] = useState<any>(null)

    const createVerificationMutation = useCreateCapaVerification()
    const updateVerificationMutation = useUpdateCapaVerification()
    const queryClient = useQueryClient()

    // Recording the effectiveness outcome is an authorized act (verify_capa). A
    // holder verifies directly; a non-holder collects a second-person co-signature.
    const canVerifyCapa = usePermissionSet().has("verify_capa")
    const [cosignOpen, setCosignOpen] = useState(false)
    const [cosignError, setCosignError] = useState<string | null>(null)
    const [cosignPending, setCosignPending] = useState(false)

    // The `verify` action records the outcome via the service (closes/reopens the
    // CAPA + runs the self-verification SoD check); the outcome fields are
    // read-only on the serializer, so this is the only path that sets them.
    const runVerify = (verificationId: string, cosign?: { email: string; password: string }) =>
        api.api_CapaVerifications_verify_create({
            effectiveness_result: formData.effectiveness_result as "CONFIRMED" | "NOT_EFFECTIVE",
            notes: formData.verification_notes || undefined,
            // When it was verified — may be an earlier day (not future, not before the
            // CAPA opened; the server checks). Ignored before: today was stamped.
            verification_date: formData.verification_date || undefined,
            ...(cosign ? { cosign_email: cosign.email, cosign_password: cosign.password } : {}),
        }, {
            params: { id: verificationId },
            headers: { "X-CSRFToken": getCookie("csrftoken") ?? "" },
        })

    if (!capa) {
        return null
    }

    const verifications = capa.verifications || []

    const handleOpenDialog = (verification?: any) => {
        if (verification) {
            setEditingVerification(verification)
            setFormData({
                verification_method: verification.verification_method || "",
                verification_criteria: verification.verification_criteria || "",
                verification_date: verification.verification_date || "",
                effectiveness_result: verification.effectiveness_result || "",
                verification_notes: verification.verification_notes || "",
            })
        } else {
            setEditingVerification(null)
            setFormData(initialFormData)
        }
        setDialogOpen(true)
    }

    const handleSubmit = async () => {
        try {
            const payload: any = {
                capa: capa?.id,
                verification_method: formData.verification_method,
                verification_criteria: formData.verification_criteria,
                verification_date: formData.verification_date || null,
                effectiveness_result: formData.effectiveness_result || null,
                verification_notes: formData.verification_notes || null,
            }

            if (editingVerification) {
                await updateVerificationMutation.mutateAsync({ id: editingVerification.id, data: payload })
                toast.success("Verification updated successfully")
            } else {
                await createVerificationMutation.mutateAsync(payload)
                toast.success("Verification record created successfully")
            }
            queryClient.invalidateQueries(matchKey(["capa", capa?.id]))
            setDialogOpen(false)
        } catch (error) {
            toast.error(editingVerification ? "Failed to update verification" : "Failed to create verification")
            console.error(error)
        }
    }

    const handleOpenCompleteDialog = (verification: any) => {
        setCompletingVerification(verification)
        setFormData({
            verification_method: verification.verification_method || "",
            verification_criteria: verification.verification_criteria || "",
            verification_date: format(new Date(), "yyyy-MM-dd"),  // today here, not in UTC
            effectiveness_result: "",
            verification_notes: "",
        })
        setCompleteDialogOpen(true)
    }

    const handleCompleteVerification = async () => {
        if (!completingVerification || !formData.effectiveness_result) {
            toast.error("Please select an effectiveness result")
            return
        }
        // Can't authorize it yourself → collect a co-signature (the completing
        // verification + chosen result/notes stay in state for the confirm).
        if (!canVerifyCapa) {
            setCosignError(null)
            setCompleteDialogOpen(false)
            setCosignOpen(true)
            return
        }
        try {
            await runVerify(completingVerification.id)
            queryClient.invalidateQueries(matchKey(["capa", capa?.id]))
            toast.success("Verification completed successfully")
            setCompleteDialogOpen(false)
        } catch (error: any) {
            toast.error(apiErrorMessage(error) || "Failed to complete verification")
            console.error(error)
        }
    }

    const handleCosignConfirm = async (creds: { email: string; password: string }) => {
        if (!completingVerification) return
        setCosignPending(true)
        setCosignError(null)
        try {
            await runVerify(completingVerification.id, creds)
            queryClient.invalidateQueries(matchKey(["capa", capa?.id]))
            toast.success("Verification completed")
            setCosignOpen(false)
        } catch (error: any) {
            // Surface the server's own co-sign error verbatim (throttled / wrong
            // person / not permitted / self-verification).
            setCosignError(apiErrorMessage(error) || "Verification failed.")
        } finally {
            setCosignPending(false)
        }
    }

    const updateField = (field: keyof VerificationFormData, value: string) => {
        setFormData((prev) => ({ ...prev, [field]: value }))
    }

    // A JSX value, not a component: a component defined in this body is a new
    // type on every render, so React remounted it per keystroke and typing broke.
    const verificationDialog = (
        <Dialog open={dialogOpen} onOpenChange={setDialogOpen}>
            <DialogContent className="max-w-lg">
                <DialogHeader>
                    <DialogTitle>{editingVerification ? "Edit Verification" : "Add Verification Plan"}</DialogTitle>
                    <DialogDescription>
                        {editingVerification
                            ? "Update verification details"
                            : "Define how you will verify the effectiveness of corrective actions"
                        }
                    </DialogDescription>
                </DialogHeader>

                <div className="space-y-4 py-4">
                    <div className="space-y-2">
                        <Label>Verification Method *</Label>
                        <Textarea
                            value={formData.verification_method}
                            onChange={(e) => updateField("verification_method", e.target.value)}
                            placeholder="How will effectiveness be verified? (e.g., process audit, data review, etc.)"
                            rows={2}
                        />
                    </div>

                    <div className="space-y-2">
                        <Label>Success Criteria *</Label>
                        <Textarea
                            value={formData.verification_criteria}
                            onChange={(e) => updateField("verification_criteria", e.target.value)}
                            placeholder="What defines success? (e.g., zero defects over 30 days, process capability > 1.33)"
                            rows={3}
                        />
                    </div>

                    {editingVerification && (
                        <p className="text-xs text-muted-foreground">
                            The effectiveness outcome is recorded separately via
                            "Complete Verification", which requires verification authority
                            (verify_capa) or a co-signature.
                        </p>
                    )}
                </div>

                <DialogFooter>
                    <Button variant="outline" onClick={() => setDialogOpen(false)}>
                        Cancel
                    </Button>
                    <Button
                        onClick={handleSubmit}
                        disabled={
                            !formData.verification_method ||
                            !formData.verification_criteria ||
                            createVerificationMutation.isPending ||
                            updateVerificationMutation.isPending
                        }
                    >
                        {createVerificationMutation.isPending || updateVerificationMutation.isPending
                            ? "Saving..."
                            : editingVerification ? "Update" : "Create"}
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    )

    const completeVerificationDialog = (
        <Dialog open={completeDialogOpen} onOpenChange={setCompleteDialogOpen}>
            <DialogContent className="max-w-lg">
                <DialogHeader>
                    <DialogTitle>Complete Verification</DialogTitle>
                    <DialogDescription>
                        Record the results of the effectiveness verification
                    </DialogDescription>
                </DialogHeader>

                <div className="space-y-4 py-4">
                    <div className="p-3 bg-muted/50 rounded-lg space-y-2">
                        <p className="text-sm font-medium">Verification Method:</p>
                        <p className="text-sm text-muted-foreground">{completingVerification?.verification_method}</p>
                        <p className="text-sm font-medium mt-2">Success Criteria:</p>
                        <p className="text-sm text-muted-foreground">{completingVerification?.verification_criteria}</p>
                    </div>

                    <div className="space-y-2">
                        <Label>Verification Date</Label>
                        <Input
                            type="date"
                            value={formData.verification_date}
                            max={format(new Date(), "yyyy-MM-dd")}
                            onChange={(e) => updateField("verification_date", e.target.value)}
                        />
                        <p className="text-xs text-muted-foreground">
                            The day the verification was done — earlier than today if it was.
                        </p>
                    </div>

                    <div className="space-y-2">
                        <Label>Effectiveness Result *</Label>
                        <Select
                            value={formData.effectiveness_result}
                            onValueChange={(v) => updateField("effectiveness_result", v)}
                        >
                            <SelectTrigger>
                                <SelectValue placeholder="Select result..." />
                            </SelectTrigger>
                            <SelectContent>
                                {schemas.EffectivenessResultEnum.options.filter((r) => r !== "INCONCLUSIVE").map((result) => {
                                    const Icon = getStatusIcon(result)
                                    const iconColor = result === "CONFIRMED" ? "text-success"
                                        : result === "NOT_EFFECTIVE" ? "text-destructive"
                                        : "text-warning"
                                    return (
                                        <SelectItem key={result} value={result}>
                                            <div className="flex items-center gap-2">
                                                <Icon className={`h-4 w-4 ${iconColor}`} />
                                                {effectivenessLabels[result] ?? result}
                                            </div>
                                        </SelectItem>
                                    )
                                })}
                            </SelectContent>
                        </Select>
                    </div>

                    <div className="space-y-2">
                        <Label>Verification Notes</Label>
                        <Textarea
                            value={formData.verification_notes}
                            onChange={(e) => updateField("verification_notes", e.target.value)}
                            placeholder="Document the verification findings, evidence reviewed, and conclusions..."
                            rows={4}
                        />
                    </div>
                </div>

                <DialogFooter>
                    <Button variant="outline" onClick={() => setCompleteDialogOpen(false)}>
                        Cancel
                    </Button>
                    <Button
                        onClick={handleCompleteVerification}
                        disabled={!formData.effectiveness_result || updateVerificationMutation.isPending}
                    >
                        {updateVerificationMutation.isPending ? "Saving..." : "Complete Verification"}
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    )

    return (
        <>
            <Card>
                <CardHeader className="flex flex-row items-center justify-between">
                    <div>
                        <CardTitle>Effectiveness Verification</CardTitle>
                        <CardDescription>
                            Verify that corrective/preventive actions have been effective
                        </CardDescription>
                    </div>
                    {/* A closed CAPA's effectiveness has been decided: no new plan. */}
                    {capa.status !== "CLOSED" && capa.status !== "CANCELLED" && (
                        <Button onClick={() => handleOpenDialog()}>
                            <Plus className="h-4 w-4 mr-2" />
                            Add Verification
                        </Button>
                    )}
                </CardHeader>
                <CardContent>
                    {verifications.length === 0 ? (
                        <div className="text-center py-8">
                            <p className="text-muted-foreground mb-4">
                                No verifications have been recorded yet.
                            </p>
                            <p className="text-sm text-muted-foreground">
                                Add a verification plan to define how you will measure effectiveness of the corrective actions.
                            </p>
                        </div>
                    ) : (
                        <div className="space-y-4">
                            {verifications.map((verification: any) => {
                                const verifiedByInfo = asUserInfo(verification.verified_by_info)

                                return (
                                    <div key={verification.id} className="p-4 rounded-lg border space-y-4">
                                        <div className="flex items-start justify-between">
                                            <div className="space-y-1">
                                                <h4 className="font-medium">Verification Method</h4>
                                                <p>{verification.verification_method}</p>
                                            </div>
                                            <div className="flex items-center gap-2">
                                                <StatusBadge
                                                    status={verification.effectiveness_result || "PENDING"}
                                                    label={verification.effectiveness_result_display}
                                                />
                                                <Button variant="ghost" size="icon" onClick={() => handleOpenDialog(verification)}>
                                                    <Pencil className="h-4 w-4" />
                                                </Button>
                                            </div>
                                        </div>

                                        <div>
                                            <h4 className="font-medium text-sm text-muted-foreground mb-1">
                                                Success Criteria
                                            </h4>
                                            <p className="text-sm">{verification.verification_criteria}</p>
                                        </div>

                                        {verification.verification_notes && (
                                            <div>
                                                <h4 className="font-medium text-sm text-muted-foreground mb-1">
                                                    Verification Notes
                                                </h4>
                                                <p className="text-sm whitespace-pre-wrap p-2 bg-muted/50 rounded">
                                                    {verification.verification_notes}
                                                </p>
                                            </div>
                                        )}

                                        <div className="flex items-center justify-between pt-2 border-t">
                                            <div className="flex items-center gap-4 text-sm text-muted-foreground">
                                                {verifiedByInfo && (
                                                    <div className="flex items-center gap-1">
                                                        <User className="h-3 w-3" />
                                                        Verified by {userName(verifiedByInfo)}
                                                    </div>
                                                )}
                                                {verification.verification_date && (
                                                    <div className="flex items-center gap-1">
                                                        <Calendar className="h-3 w-3" />
                                                        {formatDate(verification.verification_date)}
                                                    </div>
                                                )}
                                                {verification.self_verified && (
                                                    <Badge variant="secondary" className="text-xs">
                                                        Self-verified
                                                    </Badge>
                                                )}
                                            </div>
                                            {/* Undecided = no result yet OR the INCONCLUSIVE sentinel the
                                                model defaults a plan to. Gating on `!effectiveness_result`
                                                alone hid this button forever (the plan is never empty). */}
                                            {/* Not on a closed or cancelled CAPA: the server refuses it
                                                (a cancelled CAPA was closed or reopened by it). */}
                                            {capa.status !== "CLOSED" && capa.status !== "CANCELLED"
                                                && (!verification.effectiveness_result
                                                || verification.effectiveness_result === "INCONCLUSIVE") && (
                                                <Button size="sm" onClick={() => handleOpenCompleteDialog(verification)}>
                                                    <CheckCircle className="h-4 w-4 mr-2" />
                                                    Complete Verification
                                                </Button>
                                            )}
                                        </div>
                                    </div>
                                )
                            })}
                        </div>
                    )}

                    {/* Self-verification info */}
                    {capa?.allow_self_verification && (
                        <div className="mt-4 p-3 bg-muted/50 rounded-lg">
                            <p className="text-sm text-muted-foreground">
                                <strong>Note:</strong> Self-verification is enabled for this CAPA.
                                The initiator or assignee may verify their own work with justification.
                            </p>
                        </div>
                    )}
                </CardContent>
            </Card>
            {verificationDialog}
            {completeVerificationDialog}
            <SecondPersonCosignDialog
                open={cosignOpen}
                onOpenChange={(v) => {
                    setCosignOpen(v)
                    if (!v) setCosignError(null)
                }}
                title="Authorize effectiveness verification"
                description={`Recording a "${effectivenessLabels[formData.effectiveness_result] ?? formData.effectiveness_result}" outcome needs verification authority. An authorized colleague can co-sign here; the verification is recorded under their name.`}
                emailLabel="Verifier email"
                confirmationText="I verify this CAPA's effectiveness as recorded."
                confirmLabel="Verify"
                error={cosignError}
                pending={cosignPending}
                onConfirm={handleCosignConfirm}
            />
        </>
    )
}
