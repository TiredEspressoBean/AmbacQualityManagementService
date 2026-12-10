// CAPA Report template.
//
// Context: Tracker/reports/adapters/capa_report.py → CapaReportContext
//
// Layout:
//   1. Title block — CAPA number prominent, status + severity badges
//   2. Problem Description section
//   3. Immediate Action section (if present)
//   4. Root Cause Analysis section
//      - Method + summary
//      - 5-Why Q&A pairs (if method == FIVE_WHYS)
//      - Fishbone 6M categories (if method == FISHBONE)
//   5. Action Items table grouped by type
//      Columns: Description | Owner | Due | Completed | Status
//   6. Effectiveness Verification section (if present)
//   7. Approval section
//   8. Signature block — Initiator | Quality Manager | Approver

#import "_common/frame.typ": *

#let data = json.decode(sys.inputs.at("data"))

// ----------------------------------------------------------------------------
// Helpers — shared badge / field / divider come from _common/components.typ
// ----------------------------------------------------------------------------

// Status badge (custom OPEN/CLOSED/PENDING_VERIFICATION mapping — kept local)
#let status-badge(s) = {
  if s == "OPEN"                  { tone-badge("OPEN", "accent") }
  else if s == "IN_PROGRESS"      { tone-badge("IN PROGRESS", "warn") }
  else if s == "PENDING_VERIFICATION" { tone-badge("PENDING VERIFICATION", "warn") }
  else if s == "CLOSED"           { tone-badge("CLOSED", "ok") }
  else if s == "CANCELLED"        { tone-badge("CANCELLED", "muted") }
  else                            { tone-badge(s, "muted") }
}

// Severity badge
#let severity-badge(s) = {
  if s == "CRITICAL" { tone-badge("CRITICAL", "bad") }
  else if s == "MAJOR"   { tone-badge("MAJOR", "warn") }
  else if s == "MINOR"   { tone-badge("MINOR", "ok") }
  else                   { tone-badge(s, "muted") }
}

// Task status badge
#let task-badge(s) = {
  if s == "COMPLETED"     { tone-badge("COMPLETED", "ok") }
  else if s == "IN_PROGRESS" { tone-badge("IN PROGRESS", "warn") }
  else if s == "NOT_STARTED" { tone-badge("NOT STARTED", "muted") }
  else if s == "CANCELLED" { tone-badge("CANCELLED", "muted") }
  else                    { tone-badge(s, "muted") }
}

// Effectiveness result badge
#let effectiveness-badge(r) = {
  if r == "CONFIRMED"       { tone-badge("CONFIRMED EFFECTIVE", "ok") }
  else if r == "NOT_EFFECTIVE" { tone-badge("NOT EFFECTIVE", "bad") }
  else if r == "INCONCLUSIVE" { tone-badge("INCONCLUSIVE", "warn") }
  else if r == "UNDECIDED"  { text(fill: muted, style: "italic")[Not yet decided] }
  else                      { tone-badge(r, "muted") }
}

// Approval status badge
#let approval-badge(s) = {
  if s == "APPROVED"      { tone-badge("APPROVED", "ok") }
  else if s == "REJECTED" { tone-badge("REJECTED", "bad") }
  else if s == "PENDING"  { tone-badge("PENDING", "warn") }
  else                    { tone-badge("NOT REQUIRED", "muted") }
}

// Format a date string or none → em-dash
#let fmt-date(d) = if d == none or d == "" [ #text(fill: muted, style: "italic")[—] ] else [ #fmt-dt(d) ]

// Render human label for task type
#let task-type-label(t) = {
  if t == "CONTAINMENT"  [ Containment ]
  else if t == "CORRECTIVE"  [ Corrective ]
  else if t == "PREVENTIVE"  [ Preventive ]
  else [ #t ]
}

// Render human label for RCA method
#let rca-method-label(m) = {
  if m == "FIVE_WHYS"   [ 5 Whys ]
  else if m == "FISHBONE"   [ Fishbone (Ishikawa) ]
  else if m == "FAULT_TREE" [ Fault Tree Analysis ]
  else if m == "PARETO"     [ Pareto Analysis ]
  else [ #m ]
}

// ----------------------------------------------------------------------------
// Document
// ----------------------------------------------------------------------------

#show: doc-frame.with(
  doc-type: "Corrective & Preventive Action Report",
  title: data.capa_number,
  doc-id: data.capa_number,
  kind: "record",
  status: [
    #status-badge(data.status)
      #h(6pt)
      #severity-badge(data.severity)
  ],
  org: data.tenant_name,
)

// ── CAPA header ──────────────────────────────────────────────────────────────

= CAPA Header

#grid(
  columns: (1fr, 1fr),
  column-gutter: 16pt,
  row-gutter: 6pt,

  // The model's label (C1): a hand-kept list here drifted from the choices.
  field("CAPA Type",      if data.at("capa_type_label", default: "") != "" { data.capa_type_label } else { data.capa_type }),
  field("Severity",       severity-badge(data.severity)),

  field("Initiated By",   data.initiated_by),
  field("Assigned To",    data.assigned_to),

  field("Date Opened",    fmt-date(data.initiated_date)),
  field("Due Date",       fmt-date(data.due_date)),

  field("Completed Date", fmt-date(data.completed_date)),
  field("Status",         status-badge(data.status)),
)

#divider()

// ── Problem Description ───────────────────────────────────────────────────────

= Problem Description

#data.problem_statement

// ── Immediate Action ─────────────────────────────────────────────────────────

#if data.immediate_action != "" and data.immediate_action != none [
  #divider()

  = Immediate / Containment Action

  #data.immediate_action
]

#divider()

// ── Root Cause Analysis ───────────────────────────────────────────────────────

= Root Cause Analysis

#if data.rca == none [
  #text(fill: muted, style: "italic")[No root cause analysis recorded.]
] else [
  #grid(
    columns: (1fr, 1fr),
    column-gutter: 16pt,
    row-gutter: 6pt,

    field("Method",       rca-method-label(data.rca.method)),
    field("Conducted By", data.rca.conducted_by),

    field("Date",         fmt-date(data.rca.conducted_date)),
    field("",             none),
  )

  #v(6pt)
  #text(fill: muted, font: sans-font, size: 9pt)[*Root Cause Summary*]
  #v(2pt)
  #if data.rca.root_cause_summary == "" or data.rca.root_cause_summary == none [
    #text(fill: muted, style: "italic")[Not yet documented.]
  ] else [
    #data.rca.root_cause_summary
  ]

  // 5-Why sub-section
  #if data.rca.five_whys != none and data.rca.five_whys.whys.len() > 0 [
    #v(10pt)
    #text(weight: "semibold", font: sans-font, size: 10pt)[5-Why Analysis]
    #v(4pt)

    #set par(justify: false)
    #for (idx, pair) in data.rca.five_whys.whys.enumerate() [
      #block(
        fill: if calc.rem(idx, 2) == 0 { panel } else { white },
        stroke: 0.7pt + rule,
        inset: (x: 8pt, y: 6pt),
        width: 100%,
        radius: 3pt,
      )[
        #grid(
          columns: (auto, 1fr),
          column-gutter: 8pt,
          row-gutter: 4pt,
          text(size: 9pt, weight: "semibold", fill: accent, font: sans-font)[Why #str(idx + 1)],
          text(size: 9pt, fill: muted, font: sans-font)[#pair.question],
          [],
          text(size: 9.5pt)[#pair.answer],
        )
      ]
      #v(3pt)
    ]

    #if data.rca.five_whys.identified_root_cause != "" [
      #v(4pt)
      #block(
        fill: ok-tint,
        stroke: 0.5pt + ok,
        inset: (x: 8pt, y: 6pt),
        width: 100%,
        radius: 3pt,
      )[
        #text(size: 9pt, weight: "semibold", fill: ok, font: sans-font)[Identified Root Cause] \
        #v(2pt)
        #data.rca.five_whys.identified_root_cause
      ]
    ]
  ]

  // Fishbone sub-section
  #if data.rca.fishbone != none [
    #v(10pt)
    #text(weight: "semibold", font: sans-font, size: 10pt)[Fishbone / Ishikawa — 6M Categories]
    #v(4pt)

    #let fishbone = data.rca.fishbone
    #let categories = (
      ("Man (People)",   fishbone.man_causes),
      ("Machine",        fishbone.machine_causes),
      ("Material",       fishbone.material_causes),
      ("Method",         fishbone.method_causes),
      ("Measurement",    fishbone.measurement_causes),
      ("Environment",    fishbone.environment_causes),
    )

    #set par(justify: false)
    #grid(
      columns: (1fr, 1fr),
      column-gutter: 10pt,
      row-gutter: 8pt,
      ..for (label, causes) in categories {
        (
          block(
            fill: panel,
            stroke: 0.7pt + rule,
            inset: (x: 8pt, y: 6pt),
            width: 100%,
            radius: 3pt,
          )[
            #text(size: 9pt, weight: "semibold", fill: muted, font: sans-font)[#label]
            #if causes.len() == 0 [
              #v(2pt)
              #text(size: 9pt, fill: muted, style: "italic")[—]
            ] else [
              #for c in causes [
                #v(2pt)
                #text(size: 9pt)[• #c]
              ]
            ]
          ],
        )
      }
    )

    #if fishbone.identified_root_cause != "" [
      #v(4pt)
      #block(
        fill: ok-tint,
        stroke: 0.5pt + ok,
        inset: (x: 8pt, y: 6pt),
        width: 100%,
        radius: 3pt,
      )[
        #text(size: 9pt, weight: "semibold", fill: ok, font: sans-font)[Identified Root Cause] \
        #v(2pt)
        #fishbone.identified_root_cause
      ]
    ]
  ]
]

#divider()

// ── Action Items table ────────────────────────────────────────────────────────

= Action Items

#if data.tasks.len() == 0 [
  #text(fill: muted, style: "italic")[No action items recorded.]
] else [
  #let task-types = ("CONTAINMENT", "CORRECTIVE", "PREVENTIVE")

  #for task-type in task-types {
    let group = data.tasks.filter(t => t.task_type == task-type)
    if group.len() > 0 {
      v(6pt)
      block[
        #text(size: 10pt, weight: "semibold", font: sans-font)[
          #task-type-label(task-type) Actions
        ]
      ]
      v(4pt)

      set text(size: 9pt)
      set par(justify: false)

      report-table(
        (3fr, 1.5fr, 1fr, 1fr, 1.2fr),
        ([Description], [Owner], [Due], [Completed], [Status]),
        group.map(task => (
          {
            text(font: sans-font, size: 8pt, fill: muted)[#task.task_number]
            linebreak()
            v(1pt)
            task.description
          },
          if task.owner == none or task.owner == "" {
            text(fill: muted, style: "italic")[—]
          } else {
            task.owner
          },
          fmt-date(task.due_date),
          fmt-date(task.completed_date),
          task-badge(task.status),
        )),
        column-gutter: 6pt,
        aligns: (left, left, left, left, center),
      )

      v(10pt)
    }
  }
]

#divider()

// ── Effectiveness Verification ────────────────────────────────────────────────

= Effectiveness Verification

#if data.verification == none [
  #text(fill: muted, style: "italic")[
    No effectiveness verification recorded. CAPA cannot be closed until
    verification is documented with evidence showing the problem has not
    recurred over the defined monitoring period.
  ]
] else [
  #let v-data = data.verification

  #grid(
    columns: (1fr, 1fr),
    column-gutter: 16pt,
    row-gutter: 6pt,

    field("Verified By",     v-data.verified_by),
    field("Verification Date", fmt-date(v-data.verification_date)),

    field("Result",          effectiveness-badge(v-data.effectiveness_result)),
    field("",                none),
  )

  #v(8pt)
  #text(fill: muted, font: sans-font, size: 9pt)[*Verification Method*]
  #v(2pt)
  #if v-data.verification_method == "" [
    #text(fill: muted, style: "italic")[—]
  ] else [
    #v-data.verification_method
  ]

  #v(6pt)
  #text(fill: muted, font: sans-font, size: 9pt)[*Success Criteria*]
  #v(2pt)
  #if v-data.verification_criteria == "" [
    #text(fill: muted, style: "italic")[—]
  ] else [
    #v-data.verification_criteria
  ]

  #if v-data.verification_notes != "" and v-data.verification_notes != none [
    #v(6pt)
    #text(fill: muted, font: sans-font, size: 9pt)[*Verification Notes*]
    #v(2pt)
    #v-data.verification_notes
  ]
]

#divider()

// ── Approval section ──────────────────────────────────────────────────────────

= Approval

#if data.approval.approval_status == "REJECTED" [
  // Rejection clears approval_required, so this printed "not required" (C2).
  #notice[
    *Plan rejected*
    #if data.approval.at("rejected_by", default: none) != none [ by #data.approval.rejected_by ]
    #if data.approval.at("rejected_at", default: none) != none [ on #fmt-date(data.approval.rejected_at) ]
    #if data.approval.at("rejection_note", default: "") != "" [
      #linebreak()
      Reason: #data.approval.rejection_note
    ]
  ]
] else if not data.approval.approval_required [
  #text(fill: muted, style: "italic")[
    Management approval is not required for this CAPA.
  ]
] else [
  #grid(
    columns: (1fr, 1fr),
    column-gutter: 16pt,
    row-gutter: 6pt,

    // Required but not asked for (never, or withdrawn): said in words, not "NOT REQUIRED"
    // (CAPA.approval_status_label, R7).
    field("Approval Status", if data.approval.approval_status == "NOT_REQUIRED" {
      text(fill: warn, weight: "semibold")[#data.approval.at("approval_status_label", default: "Approval required — not yet requested")]
    } else { approval-badge(data.approval.approval_status) }),
    field("Approved By",     data.approval.approved_by),

    field("Approved Date",   fmt-date(data.approval.approved_at)),
    field("",                none),
  )
  // Said on paper, not just on screen: an auditor reading this copy must see that
  // the approver and the requester were the same person, and why.
  #if data.approval.self_approved [
    #v(6pt)
    #notice[
      *Self-approved* — the requester approved their own request; nobody else was
      eligible to approve it.
      #if data.approval.self_approval_note != "" [
        #linebreak()
        Justification: #data.approval.self_approval_note
      ]
    ]
  ]
]

#v(20pt)

#signature-block((
  (role: "Initiator", name: data.initiated_by),
  "Quality Manager",
  "Approver / QRB",
))

#end-marker([End of Report — #data.capa_number],
  note: [This CAPA may not be closed until effectiveness verification is documented
    with evidence that the problem has not recurred over the monitoring period.])
