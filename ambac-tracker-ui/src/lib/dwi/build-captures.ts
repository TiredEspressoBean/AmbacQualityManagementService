/**
 * Maps a substep's `body_blocks` + the operator's `OperatorResponseContext`
 * payload into the array of `captures` the backend's
 * `POST /api/Substeps/{id}/submit/` endpoint expects.
 *
 * The backend doesn't introspect the TipTap doc — the frontend already
 * knows which node type each `node_id` belongs to, so we translate here
 * and the backend just routes by `kind`.
 *
 * Why split this out: the operator runtime page would otherwise have to
 * know every capture-node shape. Centralizing the mapping makes adding
 * new structured-capture nodes a single-file change.
 */
import type { OperatorResponses } from "@/components/dwi/shared/OperatorResponseContext";

// ---------------------------------------------------------------------------
// Required-field validation
// ---------------------------------------------------------------------------

export type MissingRequired = {
    node_id: string;
    type: string;
    label: string;
    reason: string;
};

/** Walk the substep's body and return the list of required capture nodes
 *  that have no satisfactory response yet. Used by the operator runtime
 *  to block "Confirm & next" until the operator has filled what the
 *  engineer marked required.
 *
 *  "Satisfactory" is per-kind:
 *  - text / choice / scan / photo / file: non-empty string
 *  - measurement: non-empty value
 *  - timer: a captured response (operator actually ran the timer)
 *  - computed: every declared variable has an input value
 *  - attestation (confirm): boolean true
 *  - attestation (signature): a SignaturePayload object
 *  - status: non-empty string
 *  - equipment_roles / personnel_roles / defects: array with at least one row
 *  - signatures: at minimum the `detected` slot when require_detected=true
 *  - part_annotation: counted as filled if the node exists (PartAnnotator
 *    persists side-channel; we don't see it in OperatorResponseContext)
 */
export function findMissingRequired(
    body: object | undefined,
    responses: OperatorResponses,
): MissingRequired[] {
    const nodes = collectCaptureNodes(body);
    const out: MissingRequired[] = [];
    for (const { type, attrs } of nodes) {
        const required = attrs.required === true;
        const requireDetected = attrs.require_detected === true; // signatures
        const isSignatures = type === "inspectionSignatures";
        // Strict teardown capture binds even when the node is not "required": if the
        // author asked for every expected component, a partial record is not allowed.
        const strictHarvest = type === "harvestedComponentCapture"
            && attrs.strict_enumeration === true;
        // Skip nodes that are neither required nor have a sub-required flag.
        if (!required && !(isSignatures && requireDetected) && !strictHarvest) continue;

        const node_id = attrs.node_id as string;
        const label = (attrs.label as string) || type;
        const response = responses[node_id];
        const reason = checkSatisfied(type, attrs, response);
        if (reason !== null) {
            out.push({ node_id, type, label, reason });
        }
    }
    return out;
}

function findingRows(response: unknown): { harvested_id: string; grade: string; finding: string }[] {
    const rows = (response as { rows?: unknown } | undefined)?.rows;
    return Array.isArray(rows) ? (rows as { harvested_id: string; grade: string; finding: string }[]) : [];
}

function checkSatisfied(
    type: string,
    attrs: Record<string, unknown>,
    response: unknown,
): string | null {
    switch (type) {
        case "componentInstallCapture": {
            const rows = (response as { rows?: unknown } | undefined)?.rows;
            return Array.isArray(rows) && rows.length > 0 ? null : "No components recorded as fitted";
        }

        case "optionalPartUsed": {
            // Mirrors the server's optional_usage.answer_problem.
            const a = (response ?? {}) as { used?: unknown; quantity?: unknown };
            if (typeof a.used !== "boolean") return "Say whether it was used";
            if (a.used && !(Number(a.quantity) > 0)) return "Say how many were used";
            return null;
        }

        case "rebuildFindingCapture": {
            const rows = findingRows(response);
            if (rows.some((r) => !r.grade || !r.finding.trim())) return "A finding needs a new grade and what was found";
            return rows.length > 0 ? null : "No finding recorded";
        }

        case "harvestedComponentCapture": {
            const rows = harvestRows(response);
            const recorded = rows.filter(isRecordedHarvestRow);
            if (attrs.strict_enumeration === true) {
                const open = rows.length - recorded.length;
                return rows.length > 0 && open === 0
                    ? null
                    : open > 0
                        ? `${open} component${open === 1 ? "" : "s"} not graded or marked missing`
                        : "No components recorded";
            }
            return recorded.length > 0 ? null : "No components recorded";
        }

        case "textInput":
        case "choiceInput":
        case "scanInput":
            return typeof response === "string" && response.trim() !== ""
                ? null
                : "No value captured";

        case "photoCapture":
        case "fileCapture": {
            // Satisfied by either a non-empty legacy filename string or
            // an upload response object carrying `document_id` / `file_name`.
            if (typeof response === "string") {
                return response.trim() !== "" ? null : "No file uploaded";
            }
            if (response && typeof response === "object") {
                const r = response as { document_id?: string; file_name?: string };
                return r.document_id || (r.file_name && r.file_name.trim() !== "")
                    ? null
                    : "No file uploaded";
            }
            return "No file uploaded";
        }

        case "measurementInput": {
            // Response is either a legacy bare string or {value, equipment_id}.
            const v =
                response && typeof response === "object"
                    ? (response as { value?: unknown }).value
                    : response;
            return typeof v === "string" && v.trim() !== ""
                ? null
                : "No measurement recorded";
        }

        case "timer": {
            // Operator must have actually run the timer (captured response).
            return response && typeof response === "object" ? null : "Timer not run";
        }

        case "computedValue": {
            const variables = (attrs.variables as Array<{ name: string }> | undefined) ?? [];
            const inputs =
                (response as { inputs?: Record<string, string> } | undefined)?.inputs ?? {};
            const missing = variables.filter(
                (v) => !(v.name in inputs) || inputs[v.name] === "",
            );
            return missing.length === 0
                ? null
                : `Missing variables: ${missing.map((v) => v.name).join(", ")}`;
        }

        case "attestationCheckpoint": {
            const kind = attrs.kind as string | undefined;
            if (kind === "signature") {
                return response && typeof response === "object"
                    ? null
                    : "Not signed";
            }
            return response === true ? null : "Not confirmed";
        }

        case "qualityStatusField":
            return typeof response === "string" && response !== ""
                ? null
                : "Status not picked";

        case "equipmentRolesField":
        case "personnelRolesField":
        case "errorTypesField": {
            const minRows = (attrs.min_rows as number | undefined) ?? 1;
            const rows = Array.isArray(response) ? response : [];
            return rows.length >= minRows
                ? null
                : `Needs at least ${minRows} row${minRows === 1 ? "" : "s"}`;
        }

        case "inspectionSignatures": {
            const requireDetected = attrs.require_detected === true;
            const requireVerified = attrs.require_verified === true;
            const r = (response as { detected?: unknown; verified?: unknown } | undefined) ?? {};
            if (requireDetected && !r.detected) return "Detected-by signature missing";
            if (requireVerified && !r.verified) return "Verified-by signature missing";
            return null;
        }

        case "partAnnotation":
            // PartAnnotator persists side-channel; treat as filled if the
            // node exists. Operator-runtime polish for "annotation count >= N"
            // is follow-up work.
            return null;

        default:
            return null;
    }
}

// ---------------------------------------------------------------------------
// Human-readable summary for the review screen
// ---------------------------------------------------------------------------

export type CaptureSummary = {
    node_id: string;
    type: string;
    label: string;
    /** One-line, operator-readable rendering of the recorded value. */
    display: string;
    /** True when the operator has no response for this capture node. */
    empty: boolean;
    /** A reading outside its spec (the review's "OUT OF SPEC" mark). */
    outOfSpec?: boolean;
    /** The result the operator picked, on a quality-status node ("PASS", "FAIL", …). */
    qualityResult?: string;
};

function trimVal(s: string, max = 80): string {
    if (s.length <= max) return s;
    return s.slice(0, max - 1) + "…";
}

function summarizeOne(
    type: string,
    attrs: Record<string, unknown>,
    response: unknown,
): string {
    if (response === undefined || response === null || response === "") {
        return "—";
    }
    switch (type) {
        case "textInput":
        case "choiceInput":
        case "scanInput":
            return typeof response === "string" ? trimVal(response) : "—";

        case "photoCapture":
        case "fileCapture": {
            const icon = type === "photoCapture" ? "📷" : "📎";
            if (typeof response === "string") {
                return response ? `${icon} ${trimVal(response, 60)}` : "—";
            }
            if (response && typeof response === "object") {
                const r = response as { document_id?: string; file_name?: string };
                if (r.file_name) return `${icon} ${trimVal(r.file_name, 60)}`;
                if (r.document_id) return `${icon} document ${r.document_id.slice(0, 8)}…`;
            }
            return "—";
        }

        case "measurementInput": {
            const unit = (attrs.unit as string) || "";
            const isObj = response !== null && typeof response === "object";
            const v = isObj ? (response as { value?: unknown }).value : response;
            const eqId = isObj ? (response as { equipment_id?: unknown }).equipment_id : null;
            const eqName =
                eqId && eqId === attrs.default_equipment_id
                    ? (attrs.default_equipment_name as string) || ""
                    : eqId && eqId === attrs.backup_equipment_id
                        ? (attrs.backup_equipment_name as string) || ""
                        : "";
            const eqSuffix = eqName ? ` · ${eqName}` : "";
            if (v === "PASS" || v === "FAIL") return `${v}${eqSuffix}`;
            if (typeof v !== "string" || v === "") return "—";
            // The same in-spec rule the capture node shows (nominal ± tolerance), so the
            // review doesn't drop the out-of-spec mark the inspector saw while capturing.
            const n = Number(v);
            const nominal = typeof attrs.nominal === "number" ? attrs.nominal : null;
            const lo = typeof attrs.lower_tol === "number" ? attrs.lower_tol : 0;
            const hi = typeof attrs.upper_tol === "number" ? attrs.upper_tol : 0;
            const spec = Number.isFinite(n) && nominal != null
                ? (n >= nominal - lo && n <= nominal + hi ? " · in spec" : " · OUT OF SPEC")
                : "";
            return `${v}${unit ? " " + unit : ""}${spec}${eqSuffix}`;
        }

        case "timer": {
            const r = response as {
                elapsed_seconds?: number;
                direction?: string;
            };
            if (typeof r.elapsed_seconds !== "number") return "—";
            const m = Math.floor(r.elapsed_seconds / 60);
            const s = Math.round(r.elapsed_seconds % 60);
            const mmss = `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
            return r.direction ? `${mmss} (${r.direction})` : mmss;
        }

        case "computedValue": {
            const r = response as {
                result?: number | null;
                in_spec?: boolean | null;
                inputs?: Record<string, string>;
            };
            const unit = (attrs.result_unit as string) || "";
            const precision = Number.isFinite(attrs.display_precision)
                ? Math.max(0, Math.min(10, Number(attrs.display_precision)))
                : 4;
            const resultStr =
                typeof r.result === "number"
                    ? `${r.result.toFixed(precision)}${unit ? " " + unit : ""}`
                    : "—";
            const spec =
                r.in_spec === true
                    ? " · in spec"
                    : r.in_spec === false
                        ? " · OUT OF SPEC"
                        : "";
            return `${resultStr}${spec}`;
        }

        case "attestationCheckpoint": {
            const kindAttr = attrs.kind as string | undefined;
            if (kindAttr === "signature") {
                const r = response as { signer_name?: string; signed_at?: string };
                return r.signer_name
                    ? `Signed by ${r.signer_name}`
                    : "Signed";
            }
            return response === true ? "Confirmed" : "—";
        }

        case "qualityStatusField":
            return typeof response === "string" ? response : "—";

        case "equipmentRolesField":
        case "personnelRolesField":
        case "errorTypesField": {
            const rows = Array.isArray(response) ? response : [];
            if (rows.length === 0) return "—";
            const noun =
                type === "equipmentRolesField"
                    ? "equipment"
                    : type === "personnelRolesField"
                        ? "person"
                        : "defect";
            return `${rows.length} ${noun}${rows.length === 1 ? "" : "s"} recorded`;
        }

        case "inspectionSignatures": {
            const r = response as { detected?: unknown; verified?: unknown };
            const parts: string[] = [];
            if (r.detected) parts.push("detected ✓");
            if (r.verified) parts.push("verified ✓");
            return parts.length ? parts.join(" · ") : "—";
        }

        case "harvestedComponentCapture": {
            // The grades, so the operator can check them before completing (it read
            // "(captured)"): "Injector Body A · Nozzle C · Valve missing".
            const rows = harvestRows(response).filter(isRecordedHarvestRow);
            if (rows.length === 0) return "—";
            return rows.map((r) => {
                const name = (typeof r.component_type_name === "string" && r.component_type_name) || "Component";
                const where = typeof r.position === "string" && r.position ? ` (${r.position})` : "";
                return `${name}${where} ${r.is_missing ? "missing" : r.condition_grade}`;
            }).join(" · ");
        }

        case "partAnnotation":
            return "Annotation recorded";

        default:
            // Best-effort fallback for unknown capture kinds.
            if (typeof response === "string") return trimVal(response);
            if (typeof response === "number" || typeof response === "boolean")
                return String(response);
            return "(captured)";
    }
}

/** Walks the substep body and produces one row per capture node, with a
 *  human-readable rendering of the operator's response. The review screen
 *  uses this to surface actual values instead of just a count. */
export function summarizeResponses(
    body: object | undefined,
    responses: OperatorResponses,
): CaptureSummary[] {
    const nodes = collectCaptureNodes(body);
    return nodes.map(({ type, attrs }) => {
        const node_id = attrs.node_id as string;
        const label = (attrs.label as string) || type;
        const response = responses[node_id];
        const empty = response === undefined || response === null || response === "";
        const display = summarizeOne(type, attrs, response);
        return {
            node_id,
            type,
            label,
            display,
            empty,
            outOfSpec: display.includes("OUT OF SPEC"),
            qualityResult: type === "qualityStatusField" && typeof response === "string" ? response : undefined,
        };
    });
}

type TipTapNode = {
    type?: string;
    attrs?: Record<string, unknown> & { node_id?: string };
    content?: TipTapNode[];
};

type Capture = Record<string, unknown> & { node_id: string; kind: string };

/** Walks the doc collecting nodes that have a `node_id` attr. */
function collectCaptureNodes(root: TipTapNode | object | undefined): Array<{
    type: string;
    attrs: Record<string, unknown>;
}> {
    const out: Array<{ type: string; attrs: Record<string, unknown> }> = [];
    const walk = (n: TipTapNode | undefined) => {
        if (!n || typeof n !== "object") return;
        const attrs = n.attrs;
        if (attrs && typeof attrs.node_id === "string" && n.type) {
            out.push({ type: n.type, attrs: attrs as Record<string, unknown> });
        }
        if (Array.isArray(n.content)) n.content.forEach(walk);
    };
    walk(root as TipTapNode);
    return out;
}

/** Capture nodes that must know their inspection report's id while the operator
 *  works (the 3D annotator links each finding to it). Every other capture is
 *  written at Confirm, which finds-or-creates the report itself. */
const NEEDS_BOUND_REPORT = new Set(["partAnnotation"]);

/** Whether a substep's body has a node that needs its report up front. */
export function needsBoundReport(body: object | undefined): boolean {
    return collectCaptureNodes(body).some((n) => NEEDS_BOUND_REPORT.has(n.type));
}

export function buildCaptures(
    body: object | undefined,
    responses: OperatorResponses,
): Capture[] {
    const nodes = collectCaptureNodes(body);
    const captures: Capture[] = [];

    for (const { type, attrs } of nodes) {
        const node_id = attrs.node_id as string;
        const response = responses[node_id];
        if (response === undefined || response === null) continue;

        switch (type) {
            case "rebuildFindingCapture": {
                // Only complete rows: a component switched to "found worse" but not yet
                // described is still being written, and the server would refuse it.
                const rows = findingRows(response).filter((r) => r.grade && r.finding.trim());
                if (rows.length > 0) captures.push({ node_id, kind: "rebuild_finding", rows });
                break;
            }

            case "optionalPartUsed": {
                // Used or not, how many, and the lots named — the draw is made from this
                // when the unit leaves the step.
                const a = (response ?? {}) as { used?: unknown; quantity?: unknown; lots?: unknown };
                if (typeof a.used === "boolean") {
                    const lots = Array.isArray(a.lots)
                        ? (a.lots as { lot_id?: string }[]).filter((l) => l.lot_id) : [];
                    captures.push({ node_id, kind: "optional_part_used", used: a.used,
                                    quantity: a.used ? String(a.quantity ?? "") : "0", lots });
                }
                break;
            }

            case "componentInstallCapture": {
                // One row per slot the operator confirmed as fitted.
                const rows = (response as { rows?: unknown } | undefined)?.rows;
                if (Array.isArray(rows) && rows.length > 0) {
                    captures.push({ node_id, kind: "component_install", rows });
                }
                break;
            }

            case "harvestedComponentCapture": {
                // Only what the operator actually recorded — a grade, or "missing". An
                // expected row left blank is not a finding, and the service would refuse
                // it as a row with no grade.
                const rows = harvestRows(response).filter(isRecordedHarvestRow);
                if (rows.length > 0) {
                    captures.push({ node_id, kind: "harvested_components", rows });
                }
                break;
            }

            case "textInput":
            case "choiceInput":
            case "scanInput": {
                if (typeof response !== "string") break;
                const kind =
                    type === "textInput"
                        ? "text"
                        : type === "choiceInput"
                            ? "choice"
                            : "scan";
                captures.push({ node_id, kind, value_text: response });
                break;
            }

            case "photoCapture":
            case "fileCapture": {
                // Operator response is either a legacy filename string OR
                // an object `{ document_id, file_name }` once the file has
                // been uploaded to `/api/Documents/`. Send `document_id`
                // when present so the SubstepResponse FK lands on a real
                // Documents row; fall back to `value_text` for the legacy
                // case (used while an upload is in flight).
                const kind = type === "photoCapture" ? "photo" : "file";
                if (typeof response === "string") {
                    captures.push({ node_id, kind, value_text: response });
                } else if (response && typeof response === "object") {
                    const r = response as { document_id?: string; file_name?: string };
                    captures.push({
                        node_id,
                        kind,
                        ...(r.document_id ? { document_id: r.document_id } : {}),
                        ...(r.file_name ? { value_text: r.file_name } : {}),
                    });
                }
                break;
            }

            case "timer":
            case "computedValue": {
                if (typeof response !== "object") break;
                captures.push({
                    node_id,
                    kind: type === "timer" ? "timer" : "computed",
                    value_json: response as Record<string, unknown>,
                });
                break;
            }

            case "attestationCheckpoint": {
                const kindAttr = attrs.kind as string | undefined;
                if (kindAttr === "signature") {
                    if (typeof response !== "object") break;
                    captures.push({
                        node_id,
                        kind: "attestation",
                        signature: response as Record<string, unknown>,
                    });
                } else {
                    captures.push({
                        node_id,
                        kind: "attestation",
                        confirm: Boolean(response),
                    });
                }
                break;
            }

            case "measurementInput": {
                // Response is either a legacy bare string (value only) or the
                // structured { value, equipment_id } shape.
                const isObj = response !== null && typeof response === "object";
                const val = isObj ? (response as { value?: unknown }).value : response;
                if (typeof val !== "string") break;
                const equipmentId = isObj
                    ? ((response as { equipment_id?: unknown }).equipment_id ?? null)
                    : null;
                const md_id = attrs.measurement_definition_id;
                const parsed = val === "" ? null : Number(val);
                const isPassFail = val === "PASS" || val === "FAIL";
                captures.push({
                    node_id,
                    kind: "measurement",
                    measurement_definition_id: md_id ?? null,
                    value_numeric:
                        parsed != null && Number.isFinite(parsed) ? parsed : null,
                    value_string: isPassFail ? val : "",
                    // Exactly the gauge the picker shows. The node writes its selection
                    // with every reading (the default when it is live) and clears one
                    // the server would refuse, so `null` means the operator sees "None".
                    // Filling the default back in here sent an overdue gauge they never
                    // saw selected, and the refusal named it (DWI walk 2026-12-09). Only
                    // a legacy bare-string reading, which carries no gauge, takes the
                    // default.
                    equipment_id: isObj
                        ? ((equipmentId as string | null) ?? null)
                        : ((attrs.default_equipment_id as string | null) ?? null),
                });
                break;
            }

            case "qualityStatusField": {
                if (typeof response !== "string") break;
                captures.push({ node_id, kind: "status", status: response });
                break;
            }

            case "equipmentRolesField": {
                if (!Array.isArray(response)) break;
                captures.push({ node_id, kind: "equipment_roles", rows: response });
                break;
            }

            case "personnelRolesField": {
                if (!Array.isArray(response)) break;
                captures.push({ node_id, kind: "personnel_roles", rows: response });
                break;
            }

            case "inspectionSignatures": {
                if (typeof response !== "object") break;
                const r = response as { detected?: unknown; verified?: unknown };
                captures.push({
                    node_id,
                    kind: "signatures",
                    detected: r.detected ?? null,
                    verified: r.verified ?? null,
                });
                break;
            }

            case "errorTypesField": {
                if (!Array.isArray(response)) break;
                captures.push({ node_id, kind: "defects", rows: response });
                break;
            }

            case "partAnnotation": {
                // PartAnnotator persists HeatMapAnnotation rows directly,
                // so this is just a marker that the capture happened. The
                // OperatorResponseContext for this node may not even have
                // a value — we still surface the node so the SubstepResponse
                // row records the engineer's intent.
                captures.push({
                    node_id,
                    kind: "annotation",
                    model_id: attrs.model_id,
                });
                break;
            }
        }
    }

    return captures;
}

// --- HarvestedComponentCapture (reman teardown) ------------------------------------
// This node's rows used to be captured and never sent: nothing here emitted the
// `harvested_components` kind the backend routes on, so DWI teardown capture never
// reached `create_harvested_components_from_capture`.

type HarvestRow = { condition_grade?: string; is_missing?: boolean } & Record<string, unknown>;

function harvestRows(response: unknown): HarvestRow[] {
    const rows = (response as { rows?: unknown } | undefined)?.rows;
    return Array.isArray(rows) ? (rows as HarvestRow[]) : [];
}

function isRecordedHarvestRow(row: HarvestRow): boolean {
    return row.is_missing === true || (typeof row.condition_grade === "string" && row.condition_grade !== "");
}
