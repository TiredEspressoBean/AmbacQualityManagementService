/**
 * AttestationCheckpoint — checkbox confirmation OR inline signature gate.
 * In operator mode the capture is recorded against the substep's response store.
 */
import { formatDateTime } from "@/lib/date-only";
import { useEffect, useRef, useState } from "react";
import { Node, mergeAttributes } from "@tiptap/core";
import {
    NodeViewWrapper,
    ReactNodeViewRenderer,
    type NodeViewProps,
} from "@tiptap/react";
import { CheckSquare, PenLine } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import {
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
} from "@/components/ui/select";
import { NodeCard } from "../shared/NodeCard";
import { AuthoringPopover } from "../shared/AuthoringPopover";
import { useDebouncedAttrs } from "../shared/useDebouncedAttrs";
import { TextAttrRow } from "../shared/AttrInputs";
import { useOperatorResponse } from "../shared/OperatorResponseContext";
import { usePartContext } from "../shared/PartContext";
import { useSignaturePrompt, type SignatureRetry } from "@/components/dwi/useSignaturePrompt";
import { useGateSignatures, useSignGate, useClearGateSignature } from "@/hooks/useGateSignature";
import { apiErrorMessage } from "@/lib/api/describeApiError";
import { toast } from "sonner";
import { useAuthUser } from "@/hooks/useAuthUser";

type Kind = "confirm" | "signature";
type Attrs = {
    node_id: string;
    label: string;
    kind: Kind;
    prompt: string;
    required: boolean;
};

export function AttestationCheckpointEditForm({ node, updateAttributes }: NodeViewProps) {
    const a = node.attrs as Attrs;
    const update = useDebouncedAttrs(updateAttributes, 250);
    return (
        <div className="space-y-3">
            <div className="space-y-1">
                <Label className="text-xs">How it's signed</Label>
                <Select
                    value={a.kind}
                    onValueChange={(v) => updateAttributes({ kind: v })}
                >
                    <SelectTrigger className="h-8 text-sm">
                        <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                        <SelectItem value="confirm">Check off — a tick, under their login</SelectItem>
                        <SelectItem value="signature">Signature + password — they draw and re-enter their own password</SelectItem>
                    </SelectContent>
                </Select>
            </div>
            <TextAttrRow attrName="label" label="Label" initial={a.label} update={update} />
            {a.kind === "confirm" && (
                <TextAttrRow attrName="prompt" label="Prompt" initial={a.prompt} update={update} />
            )}
            <div className="flex items-center justify-between border-t pt-2">
                <Label className="text-xs">Required</Label>
                <Switch
                    checked={a.required}
                    onCheckedChange={(checked) => updateAttributes({ required: checked })}
                />
            </div>
        </div>
    );
}

function View(props: NodeViewProps) {
    const { node, editor } = props;
    const a = node.attrs as Attrs;
    const kind = (a.kind ?? "confirm") as Kind;
    const required = a.required !== false;
    const Icon = kind === "signature" ? PenLine : CheckSquare;
    const isOperator = !editor.isEditable;
    const { value, setValue } = useOperatorResponse(a.node_id);
    const { data: me } = useAuthUser();
    const ctx = usePartContext();

    // A signature block is signed where it sits, before the substep is submitted:
    // the operator draws and re-enters their own password, and the server records it
    // against (execution, substep, node) with this block's label as the meaning. It
    // used to be one unauthenticated click setting a client-side payload, while the
    // catalog entry advertised "Require a signature".
    const scope = {
        stepExecutionId: ctx.step_execution_id ? String(ctx.step_execution_id) : null,
        batchExecutionId: ctx.batch_execution_id ? String(ctx.batch_execution_id) : null,
        substepId: ctx.substep_id ? String(ctx.substep_id) : null,
    };
    const canSign = !!scope.substepId && !!(scope.stepExecutionId || scope.batchExecutionId);
    const { data: gates } = useGateSignatures(scope);
    const signGate = useSignGate(scope);
    const clearGate = useClearGateSignature(scope);
    const signed = (gates ?? []).find((g) => g.node_id === String(a.node_id)) ?? null;

    // The signature is recorded on the server (the gate row), but the substep's
    // completeness check — client and server — and the submitted capture read this
    // node's response. Mirror the recorded signature into it, and clear it on undo, or
    // a signed block reads "Not signed" and the substep can't be confirmed. The server
    // stamps the capture with the submitter and its own clock; it trusts nothing here.
    const signedId = signed?.id ?? null;
    const recordedId = (value && typeof value === "object"
        ? (value as { gate_signature_id?: string }).gate_signature_id
        : undefined) ?? null;
    // setValue's identity changes every render (the runtime passes a fresh callback),
    // so it's read through a ref: as a dependency it re-ran this on every render, and
    // when the value couldn't settle that looped until the page froze.
    const setValueRef = useRef(setValue);
    setValueRef.current = setValue;
    useEffect(() => {
        if (!isOperator || kind !== "signature" || gates === undefined) return;
        if (signedId === recordedId) return;
        setValueRef.current(signed
            ? {
                gate_signature_id: signed.id,
                signer_name: signed.completed_by_name ?? undefined,
                signed_at: signed.completed_at ?? undefined,
            }
            : undefined);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `signed` is derived from gates + signedId; setValue via ref (see above)
    }, [isOperator, kind, gates, signedId, recordedId]);
    const { request, dialog } = useSignaturePrompt();

    // In the editor there is no part and no execution, so a signature has nowhere
    // to go. The controls still work, locally, so the author can see exactly what
    // the operator will face — including the password dialog — and can clear it
    // again. Nothing here is written anywhere.
    const [previewConfirmed, setPreviewConfirmed] = useState(false);
    const [previewSignedAt, setPreviewSignedAt] = useState<string | null>(null);

    // What the card shows, from whichever source applies: the recorded signature on
    // the floor, or the author's local preview in the editor.
    const signedView = isOperator
        ? (signed && {
            by: signed.completed_by_name ?? "you",
            at: signed.completed_at ?? null,
            verified: signed.verification_method === "PASSWORD",
        })
        : (previewSignedAt && {
            by: me?.username ?? "you",
            at: previewSignedAt,
            verified: true,
        });

    // Captured but not signed through this screen's gate (a load reopened, a capture
    // restored): the value holds the signature. It read "Sign — draw and enter your
    // password" beside "Captured ✓" (walk 2026-12-02).
    const capturedSig = isOperator && !signed && value && typeof value === "object"
        ? ((value as { signature?: { signed_at?: string } }).signature ?? null)
        : null;

    const signPreview = async () => {
        const got = await request(a.label || "Sign-off");
        if (!got) return;
        setPreviewSignedAt(new Date().toISOString());
    };

    const sign = async () => {
        if (!isOperator) return signPreview();
        if (!me || !canSign) return;
        const meaning = a.label || "Sign-off";
        let retry: SignatureRetry | undefined;
        for (;;) {
            const got = await request(meaning, retry);
            if (!got) return; // cancelled — nothing is recorded
            try {
                await signGate.mutateAsync({
                    nodeId: String(a.node_id),
                    signature_data: got.signature_data,
                    password: got.password,
                });
                return;
            } catch (e) {
                const msg = apiErrorMessage(e) ?? "";
                // A wrong password re-opens the prompt with the drawing kept and only
                // the password cleared. Anything else (already submitted, already
                // signed) is final — re-asking would just fail again.
                if (!/password/i.test(msg)) {
                    toast.error("Could not sign", { description: msg || undefined });
                    return;
                }
                retry = { signature_data: got.signature_data, reason: msg };
            }
        }
    };

    const card = (
        <NodeCard
            icon={<Icon className="h-4 w-4 text-muted-foreground" />}
            label={a.label || "Attestation"}
            badges={
                <>
                    <Badge variant="outline" className="text-[10px]">
                        {kind === "signature" ? "Signature + password" : "Check off"}
                    </Badge>
                    {required && <Badge variant="secondary" className="text-[10px]">Required</Badge>}
                    {isOperator && value && (
                        <Badge variant="default" className="text-[10px]">Captured ✓</Badge>
                    )}
                </>
            }
        >
            {kind === "confirm" ? (
                // The whole row is the target, at least 44 px tall: a gloved tap on the
                // words checks it as well as one on the box (walk 2026-12-02).
                <label className="flex min-h-11 cursor-pointer items-center gap-3 rounded-md px-1 text-sm hover:bg-muted/40"
                    contentEditable={false}>
                    <input
                        type="checkbox"
                        className="h-6 w-6 shrink-0"
                        checked={isOperator ? Boolean(value) : previewConfirmed}
                        onChange={(e) =>
                            isOperator ? setValue(e.target.checked)
                                       : setPreviewConfirmed(e.target.checked)}
                    />
                    <span>{a.prompt || "Operator confirms"}</span>
                </label>
            ) : (
                <div contentEditable={false}>
                    {!signedView && capturedSig ? (
                        <div className="rounded border border-green-500/40 bg-green-50/40 p-2 text-sm dark:bg-green-950/20">
                            <div className="font-medium">Signed</div>
                            {capturedSig.signed_at && (
                                <div className="text-xs text-muted-foreground">{formatDateTime(capturedSig.signed_at)}</div>
                            )}
                        </div>
                    ) : signedView ? (
                        <div className="rounded border border-green-500/40 bg-green-50/40 dark:bg-green-950/20 p-2 text-xs">
                            <div className="font-medium">
                                Signed by {signedView.by}
                            </div>
                            <div className="text-[10px] text-muted-foreground">
                                {signedView.at ? formatDateTime(signedView.at) : null}
                                {signedView.verified ? " · password verified" : null}
                                {!isOperator ? " · preview, nothing recorded" : null}
                            </div>
                            {/* Provisional until the substep is submitted: the server
                                refuses afterwards, and refuses someone else's signature
                                unless you hold the authority to clear it. */}
                            <button
                                type="button"
                                onClick={() => {
                                    if (!isOperator) {
                                        setPreviewSignedAt(null);
                                        return;
                                    }
                                    if (!signed) return;
                                    clearGate.mutate(signed.id, {
                                        onError: (e) =>
                                            toast.error("Could not undo the signature", {
                                                description: apiErrorMessage(e) ?? undefined,
                                            }),
                                    });
                                }}
                                disabled={clearGate.isPending}
                                className="mt-1 text-[10px] underline text-muted-foreground hover:text-foreground disabled:opacity-50"
                            >
                                {clearGate.isPending ? "Undoing..." : "Undo signature"}
                            </button>
                        </div>
                    ) : (
                        <button
                            type="button"
                            onClick={sign}
                            disabled={isOperator && (!me || signGate.isPending || !canSign)}
                            className="w-full rounded border border-dashed py-3 text-xs text-muted-foreground hover:bg-muted disabled:opacity-50"
                        >
                            {!isOperator
                                ? "Sign — draw and enter your password (preview)"
                                : !me
                                    ? "Sign in to enable signature"
                                    : !canSign
                                        ? "Open this substep on a part to sign"
                                        : signGate.isPending
                                            ? "Signing..."
                                            : "Sign — draw and enter your password"}
                        </button>
                    )}
                    {dialog}
                </div>
            )}
        </NodeCard>
    );

    return (
        <NodeViewWrapper className="my-3 not-prose">
            <AuthoringPopover isEditable={editor.isEditable} nodeId={a.node_id}>
                {card}
            </AuthoringPopover>
        </NodeViewWrapper>
    );
}

export const AttestationCheckpoint = Node.create({
    name: "attestationCheckpoint",
    group: "block",
    atom: true,
    selectable: true,
    draggable: true,
    addAttributes() {
        return {
            node_id: { default: "" },
            label: { default: "" },
            kind: { default: "confirm" },
            prompt: { default: "" },
            required: { default: true },
        };
    },
    parseHTML() {
        return [{ tag: 'div[data-type="attestation-checkpoint"]' }];
    },
    renderHTML({ HTMLAttributes }) {
        return [
            "div",
            mergeAttributes(HTMLAttributes, { "data-type": "attestation-checkpoint" }),
            `[${HTMLAttributes.kind?.toUpperCase() || "CONFIRM"}] ${HTMLAttributes.label || ""}`,
        ];
    },
    addNodeView() {
        return ReactNodeViewRenderer(View);
    },
});

export const SAMPLE_ATTESTATION_CONFIRM = {
    type: "attestationCheckpoint",
    attrs: {
        node_id: "seed-att-confirm-1",
        label: "Verify material cert",
        kind: "confirm",
        prompt: "I have checked the cert against the lot stamp.",
        required: true,
    },
};

export const SAMPLE_ATTESTATION_SIGNATURE = {
    type: "attestationCheckpoint",
    attrs: {
        node_id: "seed-att-sig-1",
        label: "Operator sign-off",
        kind: "signature",
        required: true,
    },
};
