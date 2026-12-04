/** Abbreviations kept upper case in a field's label. */
const FIELD_ACRONYMS: Record<string, string> = {
    coc: "CoC", erp: "ERP", id: "ID", ncr: "NCR", capa: "CAPA", aql: "AQL", fpi: "FPI",
    pcr: "PCR", rca: "RCA", osp: "OSP", wo: "WO", url: "URL", api: "API", uom: "UoM",
};

/** A model field's name as a label: "requires_coc_on_shipment" → "Requires CoC on
 *  shipment". Sentence case, the app's, with abbreviations kept (history views read
 *  "Requires Coc On Shipment"). For audit trails, where only the field name is known. */
export function fieldLabel(field: string): string {
    const words = field.split(/[_\s]+/).filter(Boolean)
        .map((w) => FIELD_ACRONYMS[w.toLowerCase()] ?? w.toLowerCase());
    if (words.length === 0) return field;
    const [first, ...rest] = words;
    return [first.charAt(0).toUpperCase() + first.slice(1), ...rest].join(" ");
}
