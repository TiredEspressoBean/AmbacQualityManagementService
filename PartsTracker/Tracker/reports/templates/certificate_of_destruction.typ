// Certificate of destruction — a customer's unit destroyed under their order's contract.
//
// Context: Tracker/reports/adapters/certificate_of_destruction.py → CertificateOfDestructionContext

#import "_common/frame.typ": *

#let data = json.decode(sys.inputs.at("data"))
#let optd(v) = if v == none { text(fill: muted)[—] } else { str(v) }

#show: doc-frame.with(
  doc-type: "Certificate of Destruction",
  title: data.core_number,
  doc-id: data.core_number,
  kind: "customer",
  subtitle: [Issued #data.issued_date],
  org: data.our_org,
)

#grid(
  columns: (1fr, 1fr), column-gutter: 16pt, row-gutter: 6pt,
  field("Customer", text(weight: "semibold")[#opt(data.customer_name)]),
  field("From", data.our_org),
  field("Unit", data.part_type),
  field("Serial", opt(data.serial)),
  field("Our reference", data.core_number),
  field("Order", opt(data.order)),
)

#divider()

#info-box[
  The unit below was released by the customer and, as their order requires for units
  not returned to them, destroyed. It and the components listed were not returned to
  stock or service.
]

#v(8pt)
#grid(
  columns: (1fr, 1fr), column-gutter: 16pt, row-gutter: 6pt,
  field("Released by customer", optd(data.released_on)),
  field("Released by", opt(data.released_by_contact)),
  field("Customer reference", opt(data.release_reference)),
  field("Method", data.method),
  field("Destroyed on", optd(data.destroyed_on)),
  field("Destroyed by", opt(data.destroyed_by)),
  field("Witness", opt(data.witness)),
)

#if data.note != none [
  #v(4pt)
  #field("Note", data.note)
]

#v(8pt)
#text(weight: "semibold")[Components destroyed with the unit]
#if data.components.len() == 0 [
  #text(fill: muted)[None taken out — the unit was destroyed whole.]
] else [
  #list(..data.components.map(c => [#c.component — #c.identifier]))
]

#v(22pt)

#signature-block(
  ((role: [Destroyed by (#data.our_org)], name: data.destroyed_by, caption: "Name · Signature · Date"),
   (role: [Witness], name: data.witness, caption: "Name · Signature · Date")),
  heading: none,
)
