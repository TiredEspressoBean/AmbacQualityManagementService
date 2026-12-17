// Certificate of Conformance — for everything on one outbound shipment.
//
// Context: Tracker/reports/adapters/shipment_documents.py → ShipmentDocumentContext
//
// States that the listed items were made and inspected to the order's requirements,
// with the serials so the customer can match each unit. Signed by whoever issues it.

#import "_common/frame.typ": *

#let data = json.decode(sys.inputs.at("data"))

#show: doc-frame.with(
  doc-type: "Certificate of Conformance",
  title: data.shipment_number,
  doc-id: data.shipment_number,
  kind: "customer",
  subtitle: [Issued #data.issued_date],
  org: data.our_org,
)

#grid(
  columns: (1fr, 1fr), column-gutter: 16pt, row-gutter: 6pt,
  field("Customer", text(weight: "semibold")[#data.customer_name]),
  field("Supplier", data.our_org),
  field("Order(s)", if data.orders.len() == 0 { text(fill: muted)[—] } else { data.orders.join(", ") }),
  field("Shipment", data.shipment_number),
  field("Shipped", str(data.shipped_date)),
  field("Reference", opt(data.reference)),
)

#divider()

#let declined = data.at("declined_work", default: ())
#let supplied = data.at("supplied", default: ())

// What we built or worked on (CoC1).
#if data.items.len() > 0 [
= Items certified

#report-table(
  (auto, 1fr, auto),
  ("Order · line", "Item · serials", "Qty"),
  data.items.map(i => (
    [#opt(i.order)#if i.line != none [ · #i.line]],
    [#text(weight: "semibold")[#i.part_type] \ #text(size: 8.5pt, fill: muted)[#i.serials.join(", ")]],
    i.quantity,
  )),
  aligns: (left, left, right),
)
]

#if data.items.len() > 0 and declined.len() > 0 [
  #v(10pt)
  = Work declined by the customer

  #text(size: 9.5pt)[These units were repaired without the work below, at the customer's request.]
  #v(4pt)
  #report-table(
    (1fr, 1.4fr),
    ("Unit", "Repair not done"),
    declined.map(d => (d.unit, [#text(font: mono-font, size: 8.5pt)[#d.code]#if d.name != none [ — #d.name]])),
  )
]

// Units shipped under an approved concession: each conforms except as its decision
// permits (CoC ruling 2026-12-17).
#let concessions = data.at("concessions", default: ())
#if concessions.len() > 0 [
  #v(10pt)
  #text(size: 9.5pt)[These units conform except as permitted by the approved concession shown.]
  #v(4pt)
  #report-table(
    (1fr, 2fr),
    ("Unit", "Conforms except as permitted by"),
    concessions.map(c => (c.unit, c.permitted_by)),
  )
]

#if data.items.len() > 0 [
#v(10pt)

#info-box[
  We certify that the items listed above were #data.work_done, inspected and tested in
  accordance with the requirements of the order(s) referenced, and conform to those
  requirements#if declined.len() > 0 [, except for the work declined by the customer
  listed above]#if concessions.len() > 0 [, and except as permitted by the concessions
  listed above]. Records supporting this certification are retained by #data.our_org
  and are available on request.
]
]

// Bought-in stock shipped as it came (CoC2): certified as supplied, never as made here.
#if supplied.len() > 0 [
#v(10pt)
= Supplied — not manufactured by #data.our_org

#report-table(
  (1fr, 1fr, auto, auto),
  ("Item · lot", "Supplier · their lot", "Supplier CoC", "Qty"),
  supplied.map(s => (
    [#text(weight: "semibold")[#s.item] \ #text(size: 8.5pt, fill: muted)[Lot #s.lot#if s.heat != none [ · heat #s.heat]]],
    [#opt(s.supplier)#if s.source != none [ \ #text(size: 8.5pt, fill: muted)[#s.source]]#if s.supplier_lot != none [ \ #text(size: 8.5pt, fill: muted)[Lot #s.supplier_lot]]],
    if s.supplier_coc [On file] else [#text(fill: muted)[Not on file]],
    s.quantity,
  )),
  aligns: (left, left, left, right),
)

#v(6pt)
#info-box[
  We certify that the material listed above was received, inspected and shipped as
  supplied, and is traceable to the supplier and lot shown. It was not manufactured or
  processed by #data.our_org; its conformance to specification rests on the supplier's
  certification, retained by #data.our_org and available on request.
]
]

#v(22pt)

#signature-block(
  // Signed by quality, never by whoever happened to issue it: blank for a QA signature
  // unless the issuer holds that authority.
  ((role: [Authorized by (#data.our_org)], name: data.authorized_by, caption: "Quality · Signature · Date"), none),
  heading: none,
)
