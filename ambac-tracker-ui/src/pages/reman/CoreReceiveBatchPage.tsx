import { useCallback, useMemo, useRef, useState } from "react";
import { Link, useBlocker, useNavigate } from "@tanstack/react-router";
import { toast } from "sonner";
import { ArrowLeft, ClipboardPaste, Package, Plus, Trash2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { Input } from "@/components/ui/input";
import {
    Card,
    CardContent,
    CardDescription,
    CardHeader,
    CardTitle,
} from "@/components/ui/card";
import {
    Table,
    TableBody,
    TableCell,
    TableHead,
    TableHeader,
    TableRow,
} from "@/components/ui/table";
import {
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
} from "@/components/ui/select";
import {
    Tooltip,
    TooltipContent,
    TooltipProvider,
    TooltipTrigger,
} from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";

import { useRetrievePartTypes } from "@/hooks/useRetrievePartTypes";
import { useRetrieveCompanies } from "@/hooks/useRetrieveCompanies";
import { useBulkCreateCores, type BulkCoreRow } from "@/hooks/useBulkCreateCores";
import { CoreOrderSelect, ORDER_NONE } from "@/components/reman/CoreOrderSelect";
import { DatePicker } from "@/components/ui/date-picker";
import { todayLocal } from "@/lib/date-only";

type Row = {
    core_number: string;
    core_type: string;
    serial_number: string;
    customer: string;
    source_type: string;
    source_reference: string;
    condition_grade: string;
    condition_notes: string;
    core_credit_value: string;
    received_date: string;
    /** "" = follow the customer's standing arrangement. A chosen value overrides it. */
    fulfilment_mode: "" | "EXCHANGE" | "REPAIR_RETURN";
    /** The customer order the unit is here for. Required when it goes back to them. */
    order: string;
};

type RowErrors = Partial<Record<keyof Row, string>>;

const SOURCE_OPTIONS = [
    { value: "CUSTOMER_RETURN", label: "Customer Return" },
    { value: "PURCHASED", label: "Purchased" },
    { value: "WARRANTY", label: "Warranty" },
    { value: "TRADE_IN", label: "Trade-In" },
];

const GRADE_OPTIONS = [
    { value: "A", label: "Grade A" },
    { value: "B", label: "Grade B" },
    { value: "C", label: "Grade C" },
    { value: "SCRAP", label: "Scrap" },
];

const CUSTOMER_NONE = "__none__";

function emptyRow(): Row {
    return {
        core_number: "",
        core_type: "",
        serial_number: "",
        customer: CUSTOMER_NONE,
        source_type: "CUSTOMER_RETURN",
        source_reference: "",
        condition_grade: "B",
        condition_notes: "",
        core_credit_value: "",
        received_date: todayLocal(),
        fulfilment_mode: "",
        order: ORDER_NONE,
    };
}

function validateRow(row: Row): RowErrors {
    const errs: RowErrors = {};
    // Core number isn't required: a blank is auto-numbered CORE-YYYY-#### server-side.

    if (!row.core_type) errs.core_type = "Required";
    if (!row.received_date) errs.received_date = "Required";
    if (!row.condition_grade) errs.condition_grade = "Required";
    if (row.core_credit_value && Number.isNaN(parseFloat(row.core_credit_value))) {
        errs.core_credit_value = "Invalid number";
    }
    return errs;
}

function toApiRow(row: Row): BulkCoreRow {
    const out: BulkCoreRow = {
        core_type: row.core_type,
        received_date: row.received_date,
        source_type: row.source_type,
        condition_grade: row.condition_grade,
    };
    if (row.core_number.trim()) out.core_number = row.core_number.trim();
    if (row.fulfilment_mode) out.fulfilment_mode = row.fulfilment_mode;
    if (row.serial_number.trim()) out.serial_number = row.serial_number.trim();
    if (row.source_reference.trim()) out.source_reference = row.source_reference.trim();
    if (row.condition_notes.trim()) out.condition_notes = row.condition_notes.trim();
    if (row.customer && row.customer !== CUSTOMER_NONE) out.customer = row.customer;
    if (row.core_credit_value.trim()) out.core_credit_value = row.core_credit_value.trim();
    if (row.order && row.order !== ORDER_NONE) out.order = row.order;
    return out;
}

// The grid's column order, less For order (picked per row, never pasted). The mapping
// for a paste with no header row, and the help text is built from it, so the two can't
// drift (the hint listed an old order and a Notes column the grid doesn't have).
const COLUMN_KEYS: (keyof Row)[] = [
    "core_type", "condition_grade", "received_date", "core_number", "serial_number",
    "customer", "source_type", "source_reference", "fulfilment_mode", "core_credit_value",
];

// What each pasteable column is called in the grid's header.
const COLUMN_LABELS: Partial<Record<keyof Row, string>> = {
    core_type: "Core Type", condition_grade: "Grade", received_date: "Received",
    core_number: "Core Number", serial_number: "Serial", customer: "Customer",
    source_type: "Source", source_reference: "Source Ref", fulfilment_mode: "Fulfilment",
    core_credit_value: "Credit",
};
const PASTE_ORDER_HINT = COLUMN_KEYS.map((k) => COLUMN_LABELS[k] ?? k).join(", ");

// Accepted header aliases per column. Case- and punctuation-insensitive —
// normalized via normalizeHeader() before lookup.
const HEADER_ALIASES: Record<keyof Row, string[]> = {
    core_number: ["core_number", "corenumber", "core", "core_id", "coreid"],
    core_type: ["core_type", "coretype", "type", "parttype", "part_type"],
    serial_number: ["serial_number", "serialnumber", "serial", "sn"],
    // The grid's own headers too, so a sheet copied from it pastes back.
    customer: ["customer", "customer_name", "customername", "customer / bought from", "bought_from"],
    source_type: ["source_type", "sourcetype", "source"],
    source_reference: ["source_reference", "sourceref", "reference", "rma", "po"],
    condition_grade: ["condition_grade", "grade", "condition"],
    condition_notes: ["condition_notes", "notes"],
    core_credit_value: ["core_credit_value", "credit", "creditvalue", "credit_value", "credit ($)"],
    received_date: ["received_date", "receiveddate", "received", "date", "receive_date"],
    // A pasted sheet can carry it. Spelt both ways because both are in the wild, and a
    // receiving sheet exported from someone else's system will use whichever it uses.
    fulfilment_mode: ["fulfilment_mode", "fulfilment", "fulfillment_mode", "fulfillment",
                      "mode", "exchange"],
    // Picked per row from the customer's open orders, not pasted: an order number in a
    // sheet can't be trusted to be that customer's, open, or spelt the way we spell it.
    order: [],
};

function normalizeHeader(s: string): string {
    return s.toLowerCase().replace(/[^a-z0-9]/g, "");
}

const ALIAS_TO_KEY: Map<string, keyof Row> = (() => {
    const m = new Map<string, keyof Row>();
    for (const [key, aliases] of Object.entries(HEADER_ALIASES) as [keyof Row, string[]][]) {
        for (const alias of aliases) m.set(normalizeHeader(alias), key);
    }
    return m;
})();

// Split a clipboard paste into rows/cells. Handles spreadsheet-paste TSV and
// falls back to commas for CSV pastes.
export function parsePastedTable(text: string): string[][] {
    const lines = text.replace(/\r\n/g, "\n").split("\n");
    return lines
        .filter((l) => l.length > 0)
        .map((line) => {
            if (line.includes("\t")) return line.split("\t");
            return line.split(",");
        });
}

// If the first cell row looks like a header (every cell maps to a known
// column alias), return the column→key mapping and signal that the first
// data row starts at index 1. Otherwise return null and signal index 0.
export function detectHeaderMapping(firstRow: string[]): {
    columnKeys: (keyof Row | null)[];
    isHeader: boolean;
} {
    const mapped = firstRow.map((cell) => ALIAS_TO_KEY.get(normalizeHeader(cell)) ?? null);
    // Need at least core_number AND core_type recognized to call it a header
    // — keeps a row like "CORE-001,FuelInjector" from being misread.
    const recognized = mapped.filter((k) => k !== null).length;
    const looksLikeHeader =
        recognized === firstRow.length &&
        mapped.includes("core_number") &&
        mapped.includes("core_type");
    return looksLikeHeader
        ? { columnKeys: mapped, isHeader: true }
        : { columnKeys: COLUMN_KEYS.map((k) => k as keyof Row | null), isHeader: false };
}

function rowHasContent(r: Row): boolean {
    return !!(r.core_number.trim() || r.core_type);
}

/** A row nobody has typed in yet: its missing fields aren't marked until it's edited
 *  or a submit is tried. */
const PRISTINE = JSON.stringify(emptyRow());
function isPristine(r: Row): boolean {
    return JSON.stringify(r) === PRISTINE;
}

export function CoreReceiveBatchPage() {
    const navigate = useNavigate();
    const [rows, setRows] = useState<Row[]>([emptyRow()]);
    const [serverErrors, setServerErrors] = useState<Record<number, unknown>>({});

    // A typed or pasted batch was dropped without a word on the back arrow (walk
    // 2026-12-03): ask first, as the substep editor does. Not after a successful
    // receive, which navigates on its own.
    const received = useRef(false);
    const hasEntries = rows.some(rowHasContent);
    useBlocker({
        shouldBlockFn: async () => {
            if (!hasEntries || received.current) return false;
            return !(await confirmAction({
                title: "Discard this batch?",
                description: "The rows you've entered haven't been received. Leave this page and discard them?",
                confirmLabel: "Leave and discard",
                cancelLabel: "Stay",
                destructive: true,
            }));
        },
        enableBeforeUnload: () => hasEntries && !received.current,
    });

    const { data: partTypesData } = useRetrievePartTypes({ limit: 200 });
    const partTypes = useMemo(
        () => (partTypesData?.results ?? []) as Array<{ id: string; name: string }>,
        [partTypesData],
    );
    // Companies (Core.customer is an FK to Companies), narrowed per row by source below.
    const { data: companiesData } = useRetrieveCompanies({ limit: 200 });
    const customers = useMemo(
        () => (companiesData?.results ?? []).map((c) => ({
            id: String(c.id),
            name: c.name,
            // The customer's standing arrangement, so a pasted batch inherits it per
            // row rather than taking one mode for the whole paste.
            arrangement: c.default_core_fulfilment_mode ?? null,
            isCustomer: c.is_customer ?? true,
            isSupplier: c.is_supplier ?? true,
        })),
        [companiesData],
    );

    // The mode a row will actually be received with: its own, else its customer's
    // standing arrangement, else stock — as the server resolves it.
    const effectiveMode = useCallback((row: Row) =>
        row.fulfilment_mode || customers.find((c) => c.id === row.customer)?.arrangement || "EXCHANGE",
    [customers]);
    const rowErrors = useMemo(() => rows.map((r): RowErrors => {
        const errs = validateRow(r);
        if (effectiveMode(r) === "REPAIR_RETURN" && (!r.order || r.order === ORDER_NONE)) {
            errs.order = "Pick the order this unit is repaired against";
        }
        return errs;
    }), [rows, effectiveMode]);
    const hasClientErrors = rowErrors.some((e) => Object.keys(e).length > 0);
    const [attempted, setAttempted] = useState(false);

    // ID sets used to detect cells where a pasted name didn't resolve to a
    // real PartType / Customer — surfaced in the UI as a red trigger with a
    // tooltip explaining the operator needs to re-pick from the dropdown.
    const partTypeIds = useMemo(() => new Set(partTypes.map((p) => p.id)), [partTypes]);
    // Who a core can come from follows how it came, per ROW: a purchased core was bought
    // from a supplier (a core broker); every other source is a customer's own unit. All
    // companies are loaded once and narrowed per row, since a paste mixes sources. A
    // supplier-only company taken as a customer would drive the row's exchange /
    // repair-and-return default — and could send a customer's parts into harvest.
    const companiesFor = (sourceType: string) =>
        customers.filter((c) => (sourceType === "PURCHASED" ? c.isSupplier : c.isCustomer));

    function coreTypeUnresolved(row: Row): boolean {
        return !!row.core_type && !partTypeIds.has(row.core_type);
    }
    function customerUnresolved(row: Row): boolean {
        return row.customer !== CUSTOMER_NONE && !!row.customer
            && !companiesFor(row.source_type).some((c) => c.id === row.customer);
    }
    const hasUnresolvedCustomer = rows.some(customerUnresolved);

    const mutation = useBulkCreateCores();

    function updateCell(rowIdx: number, key: keyof Row, value: string) {
        // An order belongs to one customer: re-picking the customer drops it.
        setRows((prev) => prev.map((r, i) => (i !== rowIdx ? r
            : key === "customer" ? { ...r, customer: value, order: ORDER_NONE } : { ...r, [key]: value })));
        // Clear server-side error for this row when the operator edits it.
        setServerErrors((prev) => {
            if (!(rowIdx in prev)) return prev;
            const next = { ...prev };
            delete next[rowIdx];
            return next;
        });
    }

    function addRow() {
        setRows((prev) => [...prev, emptyRow()]);
    }

    function removeRow(idx: number) {
        setRows((prev) => (prev.length === 1 ? prev : prev.filter((_, i) => i !== idx)));
        setServerErrors((prev) => {
            if (!(idx in prev)) return prev;
            const next: Record<number, unknown> = {};
            for (const [k, v] of Object.entries(prev)) {
                const ki = Number(k);
                if (ki < idx) next[ki] = v;
                else if (ki > idx) next[ki - 1] = v;
            }
            return next;
        });
    }

    function clearAll() {
        setRows([emptyRow()]);
        setServerErrors({});
    }

    async function handlePaste(e: React.ClipboardEvent<HTMLElement>) {
        const text = e.clipboardData.getData("text/plain");
        if (!text.includes("\t") && !text.includes("\n")) return; // ordinary paste

        e.preventDefault();
        const cells = parsePastedTable(text);
        if (cells.length === 0) return;

        // If existing rows have data, ask before clobbering.
        const existingFilled = rows.some(rowHasContent);
        if (existingFilled) {
            const ok = await confirmAction({
                title: "Replace the rows?",
                description:
                    `Replace ${rows.length} existing row${rows.length === 1 ? "" : "s"} ` +
                    `with ${cells.length} pasted row${cells.length === 1 ? "" : "s"}?`,
                confirmLabel: "Replace",
                destructive: true,
            });
            if (!ok) return;
        }

        const firstRow = cells[0] ?? [];
        const { columnKeys, isHeader } = detectHeaderMapping(firstRow);
        const dataRows = isHeader ? cells.slice(1) : cells;

        // PartType / customer pastes come in as names; map to IDs when we can.
        // Defensively skip entries without a string name — the /api/Customers/
        // payload omits `name` for some rows in current demo data.
        const partTypeByName = new Map(
            partTypes
                .filter((p) => typeof p.name === "string" && p.name.length > 0)
                .map((p) => [p.name.toLowerCase(), p.id]),
        );
        const customerByName = new Map(
            customers
                .filter((c) => typeof c.name === "string" && c.name.length > 0)
                .map((c) => [c.name.toLowerCase(), c.id]),
        );

        let unresolved = 0;
        const newRows: Row[] = dataRows.map((cellRow) => {
            const base = emptyRow();
            cellRow.forEach((val, colIdx) => {
                const key = columnKeys[colIdx];
                if (!key) return;
                const v = val.trim();
                if (!v) return;
                if (key === "core_type") {
                    const id = partTypeByName.get(v.toLowerCase());
                    if (id) base.core_type = id;
                    else { base.core_type = v; unresolved++; }
                } else if (key === "customer") {
                    const id = customerByName.get(v.toLowerCase());
                    if (id) base.customer = id;
                    else if (v) { base.customer = v; unresolved++; }
                } else if (key === "fulfilment_mode") {
                    // Accept the enum or plain English, since a pasted sheet will say
                    // "exchange" or "return" long before it says REPAIR_RETURN. Anything
                    // unrecognised stays blank, which means "inherit" rather than a
                    // wrong guess about where somebody's unit is going.
                    const raw = v.trim().toLowerCase();
                    base.fulfilment_mode =
                        /^(repair_return|repair|return|repair & return)$/.test(raw) ? "REPAIR_RETURN"
                        : /^(exchange|stock|swap)$/.test(raw) ? "EXCHANGE"
                        : "";
                } else {
                    base[key] = v;
                }
            });
            return base;
        });

        if (newRows.length === 0) {
            toast.error("Paste contained only a header row with no data");
            return;
        }

        setRows(newRows);
        setServerErrors({});
        const headerNote = isHeader ? " (matched header row)" : "";
        const unresolvedNote = unresolved > 0
            ? ` · ${unresolved} cell${unresolved === 1 ? "" : "s"} need attention`
            : "";
        toast.success(
            `Pasted ${newRows.length} row${newRows.length === 1 ? "" : "s"}${headerNote}${unresolvedNote}`,
        );
    }

    function submit() {
        setAttempted(true);
        if (hasClientErrors) {
            toast.error("Fix invalid rows before submitting");
            return;
        }
        if (hasUnresolvedCustomer) {
            toast.error("Re-pick the customers marked in red before submitting");
            return;
        }
        const payload = rows.map(toApiRow);
        mutation.mutate(
            { cores: payload },
            {
                onSuccess: (data) => {
                    const count = (data as { count?: number })?.count ?? payload.length;
                    toast.success(`Received ${count} core${count === 1 ? "" : "s"}`);
                    received.current = true; // saved: the leave guard stands down
                    const today = todayLocal();
                    navigate({
                        to: "/reman/cores",
                        search: { received_date: today },
                    });
                },
                onError: (err) => {
                    // Backend returns { detail, errors: [{ index, errors }] }.
                    const body =
                        (err as { response?: { data?: { errors?: Array<{ index: number; errors: unknown }> } } })
                            .response?.data;
                    const list = body?.errors ?? [];
                    const map: Record<number, unknown> = {};
                    for (const entry of list) {
                        if (typeof entry.index === "number" && entry.index >= 0) {
                            map[entry.index] = entry.errors;
                        }
                    }
                    setServerErrors(map);
                    toast.error(`Bulk receive failed (${list.length || 1} issue${list.length === 1 ? "" : "s"})`);
                },
            },
        );
    }

    return (
        <TooltipProvider>
        {/* A table intake: full width, as receiving material lots. */}
        <div className="space-y-6 p-6">
            <div className="flex items-center gap-4">
                <Button variant="ghost" size="icon" className="-ml-2.5" asChild>
                    <Link to="/reman/cores" aria-label="Back to cores">
                        <ArrowLeft className="h-4 w-4" />
                    </Link>
                </Button>
                <div>
                    <h1 className="text-2xl font-bold flex items-center gap-2">
                        <Package className="h-6 w-6" />
                        Receive Cores
                    </h1>
                    <p className="text-muted-foreground">
                        Paste from a spreadsheet or enter rows manually. All rows are saved together.
                    </p>
                </div>
            </div>

            <Card>
                <CardHeader>
                    <CardTitle>Batch Entry</CardTitle>
                    <CardDescription>
                        Required: Core Type, Grade and Received — and For order when the unit
                        goes back to its customer. To paste from a spreadsheet, put its columns
                        in this order, or head them with these names: {PASTE_ORDER_HINT}.
                        For order is picked per row after pasting.
                    </CardDescription>
                </CardHeader>
                <CardContent className="space-y-3">
                    <div
                        tabIndex={0}
                        onPaste={handlePaste}
                        className={cn(
                            "rounded-md border-2 border-dashed border-muted-foreground/30 bg-muted/20 px-4 py-3",
                            "flex flex-col items-center justify-center gap-1 text-xs text-muted-foreground",
                            "outline-none focus-visible:border-primary focus-visible:bg-primary/5 focus-visible:text-foreground",
                            "cursor-text transition-colors",
                        )}
                        aria-label="Spreadsheet paste target — click to focus then Ctrl/Cmd+V"
                    >
                        <div className="flex items-center gap-1.5">
                            <ClipboardPaste className="h-3.5 w-3.5" />
                            <span className="font-medium">Click here, then Ctrl/Cmd+V to paste rows from a spreadsheet.</span>
                        </div>
                        <span>
                            First row is treated as a header if every cell matches a column name; otherwise we'll
                            map by position.
                        </span>
                    </div>

                    <div className="flex items-center gap-2">
                        <Button size="sm" variant="outline" onClick={addRow}>
                            <Plus className="mr-1 h-4 w-4" />
                            Add Row
                        </Button>
                        <Button size="sm" variant="outline" onClick={clearAll}>
                            Clear All
                        </Button>
                    </div>

                    <div className="overflow-x-auto rounded-md border">
                        <Table>
                            <TableHeader>
                                <TableRow>
                                    {/* Required columns first, so they're in view without
                                        scrolling the table sideways. */}
                                    <TableHead className="w-10">#</TableHead>
                                    <TableHead>Core Type *</TableHead>
                                    <TableHead>Grade *</TableHead>
                                    <TableHead>Received *</TableHead>
                                    <TableHead>Core Number</TableHead>
                                    <TableHead>Serial</TableHead>
                                    <TableHead>Customer / bought from</TableHead>
                                    <TableHead>Source</TableHead>
                                    <TableHead>Source Ref</TableHead>
                                    <TableHead>Fulfilment</TableHead>
                                    <TableHead>For order</TableHead>
                                    <TableHead>Credit ($)</TableHead>
                                    <TableHead className="w-10" />
                                </TableRow>
                            </TableHeader>
                            <TableBody>
                                {rows.map((row, idx) => {
                                    const errs = attempted || !isPristine(row) ? rowErrors[idx] : {};
                                    const srvErr = serverErrors[idx];
                                    return (
                                        <TableRow key={idx} className={srvErr ? "bg-destructive/5" : undefined}>
                                            <TableCell className="text-xs text-muted-foreground">{idx + 1}</TableCell>
                                            <TableCell>
                                                {(() => {
                                                    const unresolved = coreTypeUnresolved(row);
                                                    const trigger = (
                                                        <SelectTrigger
                                                            className={cn(
                                                                "h-8 w-44",
                                                                (errs.core_type || unresolved) && "border-destructive",
                                                            )}
                                                        >
                                                            {unresolved ? (
                                                                <span className="truncate text-destructive">
                                                                    {row.core_type}
                                                                </span>
                                                            ) : (
                                                                <SelectValue placeholder="Select…" />
                                                            )}
                                                        </SelectTrigger>
                                                    );
                                                    const select = (
                                                        <Select
                                                            value={unresolved ? "" : row.core_type}
                                                            onValueChange={(v) => updateCell(idx, "core_type", v)}
                                                        >
                                                            {unresolved ? (
                                                                <Tooltip>
                                                                    <TooltipTrigger asChild>{trigger}</TooltipTrigger>
                                                                    <TooltipContent>
                                                                        "{row.core_type}" doesn't match any Part Type — pick one
                                                                    </TooltipContent>
                                                                </Tooltip>
                                                            ) : (
                                                                trigger
                                                            )}
                                                            <SelectContent>
                                                                {partTypes.map((p) => (
                                                                    <SelectItem key={p.id} value={p.id}>
                                                                        {p.name}
                                                                    </SelectItem>
                                                                ))}
                                                            </SelectContent>
                                                        </Select>
                                                    );
                                                    return select;
                                                })()}
                                            </TableCell>
                                            <TableCell>
                                                <Select
                                                    value={row.condition_grade}
                                                    onValueChange={(v) => updateCell(idx, "condition_grade", v)}
                                                >
                                                    <SelectTrigger className={cn("h-8 w-28", errs.condition_grade && "border-destructive")}>
                                                        <SelectValue />
                                                    </SelectTrigger>
                                                    <SelectContent>
                                                        {GRADE_OPTIONS.map((o) => (
                                                            <SelectItem key={o.value} value={o.value}>
                                                                {o.label}
                                                            </SelectItem>
                                                        ))}
                                                    </SelectContent>
                                                </Select>
                                            </TableCell>
                                            <TableCell>
                                                <DatePicker
                                                    value={row.received_date}
                                                    onChange={(v) => updateCell(idx, "received_date", v)}
                                                    aria-label="Received"
                                                    aria-invalid={!!errs.received_date}
                                                    className={cn("h-8 w-40", errs.received_date && "border-destructive")}
                                                />
                                            </TableCell>
                                            <TableCell>
                                                <Input
                                                    value={row.core_number}
                                                    onChange={(e) => updateCell(idx, "core_number", e.target.value)}
                                                    placeholder="Assigned on save"
                                                    aria-label="Core number"
                                                    className={cn("h-8 w-40", errs.core_number && "border-destructive")}
                                                />
                                            </TableCell>
                                            <TableCell>
                                                <Input
                                                    value={row.serial_number}
                                                    onChange={(e) => updateCell(idx, "serial_number", e.target.value)}
                                                    aria-label="Serial"
                                                    className="h-8 w-36"
                                                />
                                            </TableCell>
                                            <TableCell>
                                                {(() => {
                                                    const unresolved = customerUnresolved(row);
                                                    const purchased = row.source_type === "PURCHASED";
                                                    // A known company in the wrong role shows by
                                                    // name; an unmatched paste shows as typed.
                                                    const known = customers.find((c) => c.id === row.customer);
                                                    const trigger = (
                                                        <SelectTrigger
                                                            className={cn(
                                                                "h-8 w-44",
                                                                unresolved && "border-destructive",
                                                            )}
                                                        >
                                                            {unresolved ? (
                                                                <span className="truncate text-destructive">
                                                                    {known?.name ?? row.customer}
                                                                </span>
                                                            ) : (
                                                                <SelectValue />
                                                            )}
                                                        </SelectTrigger>
                                                    );
                                                    return (
                                                        <Select
                                                            value={unresolved ? CUSTOMER_NONE : row.customer}
                                                            onValueChange={(v) => updateCell(idx, "customer", v)}
                                                        >
                                                            {unresolved ? (
                                                                <Tooltip>
                                                                    <TooltipTrigger asChild>{trigger}</TooltipTrigger>
                                                                    <TooltipContent>
                                                                        {known
                                                                            ? `${known.name} isn't set up as a ${purchased ? "supplier" : "customer"} — pick another or set "${purchased ? "No supplier" : "No customer"}"`
                                                                            : `"${row.customer}" doesn't match any ${purchased ? "supplier" : "customer"} — pick one or set "${purchased ? "No supplier" : "No customer"}"`}
                                                                    </TooltipContent>
                                                                </Tooltip>
                                                            ) : (
                                                                trigger
                                                            )}
                                                            <SelectContent>
                                                                <SelectItem value={CUSTOMER_NONE}>
                                                                    {purchased ? "No supplier" : "No customer"}
                                                                </SelectItem>
                                                                {companiesFor(row.source_type).map((c) => (
                                                                    <SelectItem key={c.id} value={c.id}>
                                                                        {c.name}
                                                                    </SelectItem>
                                                                ))}
                                                            </SelectContent>
                                                        </Select>
                                                    );
                                                })()}
                                            </TableCell>
                                            <TableCell>
                                                <Select
                                                    value={row.source_type}
                                                    onValueChange={(v) => updateCell(idx, "source_type", v)}
                                                >
                                                    <SelectTrigger className="h-8 w-44">
                                                        <SelectValue />
                                                    </SelectTrigger>
                                                    <SelectContent>
                                                        {SOURCE_OPTIONS.map((o) => (
                                                            <SelectItem key={o.value} value={o.value}>
                                                                {o.label}
                                                            </SelectItem>
                                                        ))}
                                                    </SelectContent>
                                                </Select>
                                            </TableCell>
                                            <TableCell>
                                                <Input
                                                    value={row.source_reference}
                                                    onChange={(e) => updateCell(idx, "source_reference", e.target.value)}
                                                    className="h-8 w-28"
                                                />
                                            </TableCell>
                                            <TableCell>
                                                {(() => {
                                                    // Blank follows the customer's standing
                                                    // arrangement, per ROW — a paste routinely
                                                    // mixes them, and one mode for forty cores
                                                    // is how a repair-and-return unit gets
                                                    // pooled into stock.
                                                    const arrangement = customers.find(
                                                        (c) => c.id === row.customer,
                                                    )?.arrangement ?? null;
                                                    const effective = row.fulfilment_mode || arrangement || "EXCHANGE";
                                                    const inherited = !row.fulfilment_mode;
                                                    return (
                                                        <Select
                                                            value={effective}
                                                            onValueChange={(v) => updateCell(idx, "fulfilment_mode", v)}
                                                        >
                                                            <SelectTrigger
                                                                className={cn("h-8 w-44",
                                                                    inherited && "text-muted-foreground")}
                                                                title={inherited
                                                                    ? (arrangement
                                                                        ? "From this customer's standing arrangement"
                                                                        : "No arrangement on record — defaulting to stock")
                                                                    : "Overridden for this row"}
                                                            >
                                                                <SelectValue />
                                                            </SelectTrigger>
                                                            <SelectContent>
                                                                <SelectItem value="EXCHANGE">
                                                                    Unit from stock
                                                                </SelectItem>
                                                                <SelectItem value="REPAIR_RETURN">
                                                                    Goes back to them
                                                                </SelectItem>
                                                            </SelectContent>
                                                        </Select>
                                                    );
                                                })()}
                                            </TableCell>
                                            <TableCell title={errs.order}>
                                                <CoreOrderSelect
                                                    companyId={row.customer && row.customer !== CUSTOMER_NONE
                                                        && !customerUnresolved(row) ? row.customer : null}
                                                    value={row.order}
                                                    onChange={(v) => updateCell(idx, "order", v)}
                                                    required={effectiveMode(row) === "REPAIR_RETURN"}
                                                    className="h-8 w-56"
                                                />
                                            </TableCell>
                                            <TableCell>
                                                <Input
                                                    type="number"
                                                    step="0.01"
                                                    value={row.core_credit_value}
                                                    onChange={(e) => updateCell(idx, "core_credit_value", e.target.value)}
                                                    className={cn("h-8 w-24", errs.core_credit_value && "border-destructive")}
                                                    placeholder="0.00"
                                                />
                                            </TableCell>
                                            <TableCell>
                                                <Button
                                                    size="icon"
                                                    variant="ghost"
                                                    onClick={() => removeRow(idx)}
                                                    disabled={rows.length === 1}
                                                    aria-label="Remove row"
                                                >
                                                    <Trash2 className="h-4 w-4" />
                                                </Button>
                                            </TableCell>
                                        </TableRow>
                                    );
                                })}
                            </TableBody>
                        </Table>
                    </div>

                    {Object.entries(serverErrors).length > 0 && (
                        <div className="rounded-md border border-destructive bg-destructive/5 p-3 text-sm">
                            <div className="font-medium text-destructive mb-2">Server validation errors</div>
                            <ul className="space-y-1 text-xs text-destructive">
                                {Object.entries(serverErrors).map(([idx, errs]) => (
                                    <li key={idx} className="font-mono">
                                        Row {Number(idx) + 1}: {JSON.stringify(errs)}
                                    </li>
                                ))}
                            </ul>
                        </div>
                    )}

                    <div className="flex justify-end gap-2 pt-2">
                        <Button variant="outline" asChild>
                            <Link to="/reman/cores">Cancel</Link>
                        </Button>
                        {/* Enabled with missing fields, so a submit marks them; submit()
                            refuses until they're filled. */}
                        <Button onClick={submit} disabled={mutation.isPending || hasUnresolvedCustomer}>
                            {mutation.isPending ? "Submitting…" : `Submit ${rows.length} core${rows.length === 1 ? "" : "s"}`}
                        </Button>
                    </div>
                </CardContent>
            </Card>
        </div>
        </TooltipProvider>
    );
}

export default CoreReceiveBatchPage;