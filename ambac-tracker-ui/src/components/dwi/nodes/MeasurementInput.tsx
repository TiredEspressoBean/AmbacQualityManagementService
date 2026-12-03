/**
 * MeasurementInput — active numeric capture. Engineer authors the spec
 * (nominal/tolerance/unit) or links to a `MeasurementDefinition` via the
 * Linked spec dropdown which autofills the rest. Operator sees a numeric
 * input and a live in-spec / out-of-spec badge.
 */
import { Combobox } from "@/components/ui/combobox";
import { useEffect, useRef } from "react";
import { queryOptions, useQueries } from "@tanstack/react-query";
import { api } from "@/lib/api/generated";
import { Node, mergeAttributes } from "@tiptap/core";
import {
    NodeViewWrapper,
    ReactNodeViewRenderer,
    type NodeViewProps,
} from "@tiptap/react";
import { Ruler } from "lucide-react";
import { toast } from "sonner";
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
import { DecimalAttrInput, TextAttrRow } from "../shared/AttrInputs";
import { useOperatorResponse } from "../shared/OperatorResponseContext";
import { useSubstepAuthoringContext } from "../shared/SubstepAuthoringContext";
import { gaugeUnusableReason } from "../shared/gaugeUse";
import { useRetrieveMeasurementDefinitions } from "@/hooks/useRetrieveMeasurementDefinitions";

type Attrs = {
    node_id: string;
    label: string;
    unit: string;
    nominal: number | null;
    upper_tol: number | null;
    lower_tol: number | null;
    required: boolean;
    characteristic_number: string;
    measurement_definition_id: string | null;
    /** "NUMERIC" → operator types a value; "PASS_FAIL" → operator picks Pass/Fail. */
    measurement_type: string;
    /** Preferred + fallback gauge, copied from the linked MeasurementDefinition.
     *  Both nullable — visual checks use no instrument. The operator picks which
     *  was actually used; the choice is captured on StepExecutionMeasurement.
     *  Equipment status is snapshotted from the definition at authoring time
     *  so the operator picker can hide OUT_OF_SERVICE options; the server also
     *  refuses OUT_OF_SERVICE at write time in case status changed since. */
    default_equipment_id: string | null;
    default_equipment_name: string;
    default_equipment_status: string | null;
    backup_equipment_id: string | null;
    backup_equipment_name: string;
    backup_equipment_status: string | null;
};

type MeasurementDefShape = {
    id: string | number;
    label?: string | null;
    unit?: string | null;
    nominal?: number | null;
    upper_tol?: number | null;
    lower_tol?: number | null;
    type?: string | null;
    characteristic_number?: string | null;
    default_equipment?: string | null;
    default_equipment_name?: string | null;
    default_equipment_status?: string | null;
    backup_equipment?: string | null;
    backup_equipment_name?: string | null;
    backup_equipment_status?: string | null;
};

/** Operator response shape for a measurement node. Tolerates the legacy
 *  bare-string form (value only) from responses captured before equipment
 *  selection existed. */
type MeasResponse = { value: string; equipment_id: string | null };
function readMeasResponse(resp: unknown): MeasResponse {
    if (resp && typeof resp === "object") {
        const r = resp as Partial<MeasResponse>;
        return {
            value: typeof r.value === "string" ? r.value : "",
            equipment_id: r.equipment_id ?? null,
        };
    }
    return { value: typeof resp === "string" ? resp : "", equipment_id: null };
}

// Radix Select can't use an empty-string item value; equipment is optional.
const EQUIP_NONE = "__none__";


const gaugeOptions = (id: string) =>
    queryOptions({
        queryKey: ["equipment", "detail", id] as const,
        queryFn: () => api.api_Equipment_retrieve({ params: { id } }),
        staleTime: 60_000,
    });

export function MeasurementInputEditForm({ node, updateAttributes }: NodeViewProps) {
    const a = node.attrs as Attrs;
    const update = useDebouncedAttrs(updateAttributes, 250);
    const isPassFail = a.measurement_type === "PASS_FAIL";
    // Scope the linked-spec dropdown to the step being authored — a measurement
    // belongs to exactly one step, so offering specs from other steps lets an
    // author wire up the wrong characteristic. (Falls back to unscoped only on
    // the spike page, which has no step context.)
    const { stepId } = useSubstepAuthoringContext();
    const { data: defsResp } = useRetrieveMeasurementDefinitions(
        stepId ? { step: stepId } : undefined,
    );
    const defs = (defsResp?.results ?? []) as MeasurementDefShape[];

    const defLabel = (d: MeasurementDefShape) => d.label ?? `Measurement ${d.id}`;

    const pickDefinition = (id: string) => {
        const def = defs.find((d) => String(d.id) === id);
        if (!def) return;
        // Atomic write — linked-spec picks bypass the debounce so all fields
        // hit the doc in one transaction.
        updateAttributes({
            measurement_definition_id: String(def.id),
            label: def.label ?? "",
            unit: def.unit ?? "",
            nominal: def.nominal ?? null,
            upper_tol: def.upper_tol ?? null,
            lower_tol: def.lower_tol ?? null,
            measurement_type: def.type ?? "NUMERIC",
            characteristic_number: def.characteristic_number ?? "",
            default_equipment_id: def.default_equipment ? String(def.default_equipment) : null,
            default_equipment_name: def.default_equipment_name ?? "",
            default_equipment_status: def.default_equipment_status ?? null,
            backup_equipment_id: def.backup_equipment ? String(def.backup_equipment) : null,
            backup_equipment_name: def.backup_equipment_name ?? "",
            backup_equipment_status: def.backup_equipment_status ?? null,
        });
    };

    return (
        <div className="space-y-3">
            <div className="space-y-1">
                <Label className="text-xs">Linked measurement spec</Label>
                <Combobox
                    className="h-8 text-sm"
                    contentClassName="w-[260px]"
                    value={a.measurement_definition_id || null}
                    onChange={(v) => v && pickDefinition(v)}
                    options={defs.map((d) => ({ value: String(d.id), label: defLabel(d) }))}
                    placeholder="— pick to autofill —"
                    searchPlaceholder="Search measurements…"
                    emptyText="No measurements for this step."
                />
                {a.measurement_definition_id && (
                    <button
                        type="button"
                        onClick={() => updateAttributes({ measurement_definition_id: null })}
                        className="text-[10px] text-muted-foreground hover:underline"
                    >
                        Unlink (keep fields)
                    </button>
                )}
            </div>

            <TextAttrRow attrName="label" label="Label" initial={a.label} update={update} />
            <TextAttrRow attrName="characteristic_number" label="Characteristic" initial={a.characteristic_number} update={update} monospace />

            <div className="flex items-center justify-between">
                <Label className="text-xs">Pass / Fail spec</Label>
                <Switch
                    checked={isPassFail}
                    onCheckedChange={(checked) =>
                        updateAttributes({ measurement_type: checked ? "PASS_FAIL" : "NUMERIC" })
                    }
                />
            </div>

            {!isPassFail && (
                <>
                    <TextAttrRow attrName="unit" label="Unit" initial={a.unit} update={update} />
                    <DecimalAttrInput attrName="nominal" label="Nominal" initial={a.nominal} update={update} />
                    <DecimalAttrInput attrName="upper_tol" label="+ Tol" initial={a.upper_tol} update={update} />
                    <DecimalAttrInput attrName="lower_tol" label="− Tol" initial={a.lower_tol} update={update} />
                </>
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
    const { label, unit, nominal, upper_tol, lower_tol, required, characteristic_number } = a;
    const isPassFail = a.measurement_type === "PASS_FAIL";
    const isOperator = !editor.isEditable;
    const { value, setValue } = useOperatorResponse(a.node_id);

    const resp = readMeasResponse(value);
    const rawValue = resp.value;

    // Equipment the operator may pick from — the spec's default + backup (both
    // optional; visual checks have none). OUT_OF_SERVICE gear (a FAIL calibration
    // flips the status via apply_calibration_result_to_equipment) is hidden from
    // the operator picker; the server also refuses OUT_OF_SERVICE writes in case
    // status changed since authoring. Authoring still shows both as badges so
    // engineers can see the spec they wired.
    const rawEquipmentOptions = [
        a.default_equipment_id
            ? { id: a.default_equipment_id, name: a.default_equipment_name || "Default", status: a.default_equipment_status, tag: "default" as const }
            : null,
        a.backup_equipment_id
            ? { id: a.backup_equipment_id, name: a.backup_equipment_name || "Backup", status: a.backup_equipment_status, tag: "backup" as const }
            : null,
    ].filter((o): o is { id: string; name: string; status: string | null; tag: "default" | "backup" } => o !== null);
    // The gauges' live state on the floor: the authored status is a snapshot, and
    // calibration (overdue / failed) moves on after authoring. A gauge the server
    // refuses at capture — out of service, failed or overdue calibration — is listed
    // greyed with the reason rather than offered and refused on submit.
    const live = useQueries({
        queries: rawEquipmentOptions.map((o) => ({ ...gaugeOptions(o.id), enabled: isOperator })),
        combine: (results) => new Map(results.map((r, i) => [rawEquipmentOptions[i]?.id, r.data])),
    });
    const unusableReason = (o: { id: string; status: string | null }) => {
        const g = live.get(o.id);
        return gaugeUnusableReason({
            status: g?.status ?? o.status,
            calibration_status: g?.calibration_status,
            next_calibration_due: g?.next_calibration_due,
        });
    };
    const unusable = (o: { id: string; status: string | null }) => unusableReason(o) !== null;
    const equipmentOptions = rawEquipmentOptions.filter((o) => !unusable(o));
    // If the configured default is unusable, don't fall through to it —
    // start with no selection so the operator has to pick a live gauge.
    // …and only once its live state is known: before it loads, the authored snapshot
    // can call an overdue gauge fine, and the picker showed it for a moment (re-walk
    // 2026-11-17) — a quick submit could have sent it.
    const defaultKnown = !isOperator || !a.default_equipment_id || live.get(a.default_equipment_id) !== undefined;
    const defaultIsLive = defaultKnown
        && !rawEquipmentOptions.some((o) => o.tag === "default" && unusable(o))
        && a.default_equipment_status !== "OUT_OF_SERVICE";
    // One rule, the picker's: a gauge the server would refuse is never the reading's. A
    // stored choice that has since turned unusable (the live calibration state loads
    // after the authored snapshot) counts as none — and is cleared from the response
    // below, so what's sent is what's shown (walk 2026-11-17: the picker read "None"
    // while the overdue default still rode along).
    const storedUnusable = resp.equipment_id != null
        && rawEquipmentOptions.some((o) => o.id === resp.equipment_id && unusable(o));
    const selectedEquipmentId = (storedUnusable ? null : resp.equipment_id)
        ?? (defaultIsLive ? a.default_equipment_id : null) ?? null;
    useEffect(() => {
        if (storedUnusable) setValue({ value: rawValue, equipment_id: null });
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [storedUnusable]);

    // Always write the structured {value, equipment_id} shape so the chosen
    // gauge rides along with the reading into StepExecutionMeasurement.
    const writeValue = (v: string) => setValue({ value: v, equipment_id: selectedEquipmentId });
    const writeEquipment = (eid: string | null) => setValue({ value: rawValue, equipment_id: eid });
    // in-spec: pass/fail → "PASS" passes; numeric → within nominal ± tolerance.
    let inSpec: boolean | null = null;
    if (isOperator && rawValue) {
        if (isPassFail) {
            inSpec = rawValue === "PASS";
        } else {
            const parsedValue = Number(rawValue);
            inSpec =
                Number.isFinite(parsedValue) && nominal != null
                    ? parsedValue >= nominal - (lower_tol ?? 0) &&
                      parsedValue <= nominal + (upper_tol ?? 0)
                    : null;
        }
    }

    // Flow #3: surface an OOS warning when the operator LEAVES the field
    // (on blur) — NOT per keystroke, which stacked a toast for every
    // intermediate value while typing (1 → 12 → 128). The operator continues;
    // QA dispositions later — we don't disposition here (operators aren't
    // authorized). The ref de-dupes repeated blurs on an unchanged value.
    const lastOOSValueRef = useRef<string | null>(null);
    const handleOperatorBlur = () => {
        if (!isOperator) return;
        if (inSpec === false && rawValue !== lastOOSValueRef.current) {
            lastOOSValueRef.current = rawValue;
            // Not "you can continue": an out-of-spec reading holds the part at the step
            // until QA decides it (services/qms/nonconformance.py).
            toast.warning(`${label || "Measurement"} out of spec — QA will decide it.`, {
                description: "Record the rest; the part stays at this step until QA decides.",
            });
        } else if (inSpec !== false) {
            lastOOSValueRef.current = null;
        }
    };

    const card = (
        <NodeCard
            icon={<Ruler className="h-4 w-4 text-muted-foreground" />}
            label={label || "Measurement Input"}
            badges={
                <>
                    {characteristic_number && (
                        <Badge variant="outline" className="font-mono text-[10px]">
                            {characteristic_number}
                        </Badge>
                    )}
                    {required && <Badge variant="secondary" className="text-[10px]">Required</Badge>}
                    {inSpec === true && (
                        <Badge className="bg-success text-[10px] text-success-foreground">In spec</Badge>
                    )}
                    {inSpec === false && (
                        <Badge variant="destructive" className="text-[10px]">Out of spec</Badge>
                    )}
                </>
            }
            rightSlot={
                isPassFail
                    ? "Pass / Fail"
                    : nominal != null
                        ? `${nominal}${upper_tol != null ? ` +${upper_tol}` : ""}${
                              lower_tol != null ? ` −${lower_tol}` : ""
                          }${unit ? ` ${unit}` : ""}`
                        : "no target"
            }
        >
            <div className="space-y-2" contentEditable={false}>
                <div className="flex items-center gap-2">
                {isPassFail ? (
                    <Select
                        value={rawValue}
                        disabled={!isOperator}
                        onValueChange={(v) => {
                            if (!isOperator) return;
                            writeValue(v);
                            if (v === "FAIL") {
                                toast.warning(
                                    `${label || "Measurement"} failed — flagged for QA review.`,
                                    { description: "You can continue. A QA inspector will disposition." },
                                );
                            }
                        }}
                    >
                        <SelectTrigger className="h-8 w-32 text-sm" aria-label={label || "Measurement"}>
                            <SelectValue placeholder="—" />
                        </SelectTrigger>
                        <SelectContent>
                            <SelectItem value="PASS">Pass</SelectItem>
                            <SelectItem value="FAIL">Fail</SelectItem>
                        </SelectContent>
                    </Select>
                ) : (
                    <>
                        <input
                            type="text"
                            inputMode="decimal"
                            disabled={!isOperator}
                            aria-label={unit ? `${label || "Measurement"} (${unit})` : label || "Measurement"}
                            placeholder="—"
                            value={rawValue}
                            onChange={(e) => isOperator && writeValue(e.target.value)}
                            onBlur={handleOperatorBlur}
                            className="w-32 rounded border bg-background px-2 py-1 text-sm font-mono"
                        />
                        {unit && <span className="text-sm text-muted-foreground">{unit}</span>}
                    </>
                )}
                </div>

                {/* Equipment: operator picks which gauge was used (default
                    pre-selected); authoring shows the configured default/backup. */}
                {(isOperator ? rawEquipmentOptions : equipmentOptions).length > 0 && (
                    <div className="flex items-center gap-2">
                        <span className="text-[11px] uppercase tracking-wide text-muted-foreground">
                            Equipment
                        </span>
                        {isOperator ? (
                            <Select
                                value={selectedEquipmentId ?? EQUIP_NONE}
                                onValueChange={(v) => writeEquipment(v === EQUIP_NONE ? null : v)}
                            >
                                <SelectTrigger className="h-7 w-48 text-xs">
                                    <SelectValue placeholder="—" />
                                </SelectTrigger>
                                <SelectContent>
                                    <SelectItem value={EQUIP_NONE}>None</SelectItem>
                                    {rawEquipmentOptions.map((o) => {
                                        const reason = unusableReason(o);
                                        return (
                                            <SelectItem key={o.id} value={o.id} disabled={reason !== null}>
                                                {o.name}
                                                {o.tag === "default" ? " (default)" : " (backup)"}
                                                {reason ? ` — ${reason}` : ""}
                                            </SelectItem>
                                        );
                                    })}
                                </SelectContent>
                            </Select>
                        ) : (
                            <span className="flex flex-wrap gap-1">
                                {equipmentOptions.map((o) => (
                                    <Badge
                                        key={o.id}
                                        variant={o.tag === "default" ? "secondary" : "outline"}
                                        className="text-[10px]"
                                    >
                                        {o.name}
                                        <span className="ml-1 opacity-60">
                                            {o.tag === "default" ? "default" : "backup"}
                                        </span>
                                    </Badge>
                                ))}
                            </span>
                        )}
                    </div>
                )}
            </div>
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

export const MeasurementInput = Node.create({
    name: "measurementInput",
    group: "block",
    atom: true,
    selectable: true,
    draggable: true,
    addAttributes() {
        return {
            node_id: { default: "" },
            label: { default: "" },
            unit: { default: "" },
            nominal: { default: null },
            upper_tol: { default: null },
            lower_tol: { default: null },
            required: { default: true },
            characteristic_number: { default: "" },
            measurement_definition_id: { default: null },
            measurement_type: { default: "NUMERIC" },
            default_equipment_id: { default: null },
            default_equipment_name: { default: "" },
            default_equipment_status: { default: null },
            backup_equipment_id: { default: null },
            backup_equipment_name: { default: "" },
            backup_equipment_status: { default: null },
        };
    },
    parseHTML() {
        return [{ tag: 'div[data-type="measurement-input"]' }];
    },
    renderHTML({ HTMLAttributes }) {
        return [
            "div",
            mergeAttributes(HTMLAttributes, { "data-type": "measurement-input" }),
            `${HTMLAttributes.label || "Measurement"}: ___ ${HTMLAttributes.unit || ""}`,
        ];
    },
    addNodeView() {
        return ReactNodeViewRenderer(View);
    },
});

export const SAMPLE_MEASUREMENT_INPUT = {
    type: "measurementInput",
    attrs: {
        node_id: "seed-meas-input-1",
        label: "OD measurement (record actual)",
        unit: "in",
        nominal: 1.247,
        upper_tol: 0.002,
        lower_tol: 0.002,
        required: true,
        characteristic_number: "B12",
    },
};
