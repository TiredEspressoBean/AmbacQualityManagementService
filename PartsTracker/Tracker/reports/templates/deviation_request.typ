// Deviation Request / Use-As-Is template.
//
// Context: Tracker/reports/adapters/deviation_request.py → DeviationRequestContext
//
// Layout:
//   1. Title block — disposition number, disposition type badge, severity badge
//   2. Part Identification section
//   3. Nonconformance Description section
//   4. Engineering Justification section (resolution_notes)
//   5. Customer Approval section (conditional — only if requires_customer_approval)
//   6. Signature block — Engineering + Quality (+ Customer if customer approval required)

#import "_common/frame.typ": *

#let data = json.decode(sys.inputs.at("data"))

// ----------------------------------------------------------------------------
// Helpers — shared badge / field / divider come from _common/components.typ
// ----------------------------------------------------------------------------

// Disposition type badge — USE_AS_IS=blue, REPAIR=amber
#let disposition-badge(dtype) = {
  if dtype == "USE_AS_IS" {
    tone-badge("USE AS IS", "accent")
  } else if dtype == "REPAIR" {
    tone-badge("REPAIR", "warn")
  } else {
    tone-badge(dtype, "muted")
  }
}

// Severity badge
#let severity-badge(sev) = {
  if sev == "CRITICAL" { tone-badge("CRITICAL", "bad") }
  else if sev == "MAJOR" { tone-badge("MAJOR", "warn") }
  else if sev == "MINOR" { tone-badge("MINOR", "ok") }
  else { tone-badge(sev, "muted") }
}

// State badge
#let state-badge(state) = {
  if state == "CLOSED" { tone-badge("CLOSED", "ok") }
  else if state == "IN_PROGRESS" { tone-badge("IN PROGRESS", "warn") }
  else { tone-badge("OPEN", "muted") }
}

// ----------------------------------------------------------------------------
// Document
// ----------------------------------------------------------------------------

#show: doc-frame.with(
  doc-type: "Deviation Request",
  title: data.disposition_number,
  doc-id: data.disposition_number,
  kind: "record",
  status: [
    #disposition-badge(data.disposition_type)
      #h(8pt)
      #severity-badge(data.severity)
      #h(8pt)
      #state-badge(data.current_state)
      #v(2pt)
      #text(size: 9pt, fill: muted)[
        Date Opened: #str(data.created_at).slice(0, 10)
      ]
  ],
  org: data.tenant_name,
)

// ── Part Identification ───────────────────────────────────────────────────────

= Part Identification

#set par(justify: false)
#if data.at("lot_number", default: none) != none [
  // A deviation on a material lot: the lot, what it holds, how much, from whom.
  #grid(
    columns: (1fr, 1fr),
    column-gutter: 16pt,
    row-gutter: 6pt,

    field("Lot", data.lot_number),
    field("Material / Part", data.lot_item),

    field("Quantity", data.lot_quantity),
    field("Supplier", data.lot_supplier),

    field("Detected at Step", data.step_name),
    field("MRB Reviewer", data.assigned_to),
  )
] else [
  #grid(
    columns: (1fr, 1fr),
    column-gutter: 16pt,
    row-gutter: 6pt,

    field("Part / Serial Number", data.part_erp_id),
    field("Part Type", data.part_type_name),

    field("Work Order", data.work_order_erp_id),
    field("Detected at Step", data.step_name),

    field("MRB Reviewer", data.assigned_to),
    field("", none),
  )
]

#divider()

// ── Nonconformance Description ────────────────────────────────────────────────

= Nonconformance Description

#text(size: 9pt, fill: muted)[
  Specify the requirement vs. actual condition and the quantity affected.
]
#v(4pt)

#if data.description == "" [
  #text(fill: muted, style: "italic")[No description recorded.]
] else [
  #data.description
]

#divider()

// ── Engineering Justification ─────────────────────────────────────────────────

= Engineering Justification

#text(size: 9pt, fill: muted)[
  Engineering must affirm that the deviation does not adversely affect
  form, fit, or function, and that the product is safe to use as-is
  or in its repaired condition.
]
#v(4pt)

#if data.resolution_notes == "" [
  #text(fill: muted, style: "italic")[No engineering justification recorded.]
] else [
  #data.resolution_notes
]

// ── Customer Approval (conditional) ──────────────────────────────────────────

#if data.requires_customer_approval [
  #divider()

  = Customer Approval

  #set par(justify: false)
  #grid(
    columns: (1fr, 1fr),
    column-gutter: 16pt,
    row-gutter: 6pt,

    [
      #text(fill: muted, font: sans-font, size: 9pt)[*Approval Received*] \
      #v(2pt)
      #if data.customer_approval_received [
        #tone-badge("APPROVED", "ok")
      ] else [
        #tone-badge("PENDING", "warn")
      ]
    ],
    field("Approval Reference", data.customer_approval_reference),

    field(
      "Approval Date",
      if data.customer_approval_date == none { "" } else { str(data.customer_approval_date) },
    ),
    field("", none),
  )
]

#v(20pt)

#signature-block(
  (
    (role: "Engineering", hint: "Technical acceptability"),
    (role: "Quality", hint: "QMS compliance"),
    ..if data.requires_customer_approval { ((role: "Customer", hint: "Contractual approval"),) } else { () },
  ),
  intro: text(size: 9pt, fill: muted)[
    Engineering sign-off is mandatory for all use-as-is and repair dispositions.
    Quality cannot approve alone.
  ],
)

#end-marker([End of Request — #data.disposition_number])
