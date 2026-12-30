# Dashboard Overview

uqmes has several dashboards. Two of them are easy to confuse, because the
**Analytics** page's own heading reads *Quality Dashboard* while a different page
is the Quality dashboard.

## Available Dashboards

| Dashboard | Route | Focus |
|-----------|-------|-------|
| **Analytics** | `/analysis` | Quality KPIs, FPY trend, what needs attention, top defects, downtime. Headed *Quality Dashboard* |
| **Quality dashboard** | `/quality` | **CAPAs** — counts, quick actions, approvals, your tasks |
| **NCR Analysis** | `/quality/ncr-analysis` | NCRs opened and closed, aging, disposition breakdown. Not in the sidebar: reached from Analytics, the Scrap and Rework Rate cards, and Home's NCR aging card. The NCRs themselves are listed at **Quality** > **NCRs** (`/quality/ncrs`) |
| **Defect Analysis** | `/quality/defects` | Defects by type, process, part — with filters and CSV export. See [Defect Analysis](defects.md) |
| **SPC Charts** | `/spc` | Control charts, capability indices. See [SPC](spc.md) |
| **Tracker** | `/tracker` | Order progress |

## Analytics (`/analysis`)

Navigate to **Analytics** in the sidebar.

A status banner at the top sums things up — *Quality on track*, *Some issues
need attention* or *Immediate attention required* — with **View Issues** jumping
to the attention list.

### KPI cards

| KPI | Description | Opens |
|-----|-------------|-------|
| **First Pass Yield** | Passed ÷ decided (passed + failed) over the plant's last 7 calendar days (today and the six before), against a **95%** target. With no decided result in the window it shows *—*, not 0%. Pending results, planned repairs and receiving inspections of purchased lots (incoming quality is on the dock and supplier pages) are left out; the repairs' share is shown as *needed repair*. The arrow compares this week with last, in percentage points (*pts*), counting every result; with fewer than 10 decided results in either week it shows no trend | SPC |
| **Scrap Rate** | Percentage of decided inspections scrapped (pending inspections left out) | NCR Analysis |
| **Rework Rate** | Percentage of decided inspections reworked (pending inspections left out) | NCR Analysis |
| **Open Issues** | Open NCRs plus parts in quarantine | Dispositions |
| **Active CAPAs** | CAPAs not yet closed | CAPAs |
| **Overdue** | CAPAs past their due date | CAPAs |

### Below the cards

- **FPY Trend** — first pass yield over the period, with its average and the
  target line, and a link to SPC
- **Needs Attention** — up to five urgent items, each linking to where it is
  dealt with (*Awaiting disposition decision* opens the NCR list's view of that
  name); *All Clear — No urgent issues* when there are none
- **Top Defects** — the five most frequent error types, with **Full Analysis**
  linking to Defect Analysis
- **Downtime** — hours lost over the period, **By cause** and **By machine**. A
  stop logged twice on the same machine, even under two causes, counts once,
  under the cause of the report that started first — even one that ended before
  the period you view — so
  the cause bars add up to the total. Stops logged against a work centre with no
  machine each count on their own, and two events where one ends exactly as the
  next starts are two stops
- **Explore** links to **NCR Analysis**, **Defect Patterns**, **CAPA
  Management** and **All Reports**

### Period

The page has one control: a period toggle of **30**, **60** or **90 days**, on
the FPY Trend card. It sets the FPY trend, scrap and rework rates, Top Defects
and Downtime; the other cards are current counts.

!!! note "No dimension filters, chart drill-down, export or refresh"
    There is no part type, process, customer or error type filter here, no
    custom date range, nothing to click through from a chart, and no export.
    To see the records behind a number, open the page that owns them: [Defect
    Analysis](defects.md), [NCRs](../workflows/quality/ncrs.md), [Inspection
    Records](../workflows/quality/quality-reports.md), or [SPC](spc.md). For files, see [Exporting Data](exporting.md).

## Quality dashboard (`/quality`)

Navigate to **Quality** > **Dashboard**. This is the **CAPA** dashboard:

| Tile | Counts |
|------|--------|
| **Open CAPAs** | Requiring attention |
| **Overdue** | Past due date |
| **Pending Verification** | Awaiting review |
| **Closed** | Successfully resolved |

Below: **Quick Actions** (*View All CAPAs*, *Create New CAPA*), the items
**requiring your approval**, and **My Tasks** — CAPA tasks assigned to you.

!!! note "No FPY, quarantine count or charts here"
    Yield, scrap and defect charts are on **Analytics**. The *In quarantine*
    count is on **Home**.

## NCR Analysis (`/quality/ncr-analysis`)

Headed *NCR & Disposition Analysis*, with the same **30 / 60 / 90 day** toggle.
Cards for **Total NCRs**, **Open NCRs**, **Avg Age** and **Closure Rate**; then
the **NCR Trend** (NCRs opened against NCRs closed), the **Disposition
Breakdown** — rework, repair, scrap, use as is, return to supplier, not a
nonconformance — the **NCR Aging** buckets and **Summary Statistics**. They all
count [NCRs](../workflows/quality/ncrs.md): a failed load over ten parts is one
NCR. **Open NCRs** is the number open now (*Currently unresolved*), whatever the
window.

**Awaiting a CAPA decision**: *"NCRs nobody has decided on yet: raise a CAPA, or
record why one isn't needed"*, by NCR, what it covers, the finding and when it
opened; each row opens the NCR. When there are none: *Every NCR has a CAPA
decision*. **Open Dispositions** lists the non-conforming parts still being
dispositioned.

**Repeat defects** lists every defect recorded **three or more times on failed
inspection records** in the selected period — the classic CAPA candidate. Each row names
the defect, the part types and steps it turned up on, and the count. See
[Repeat Defects](defects.md#repeat-defects).

## Permissions

| Permission | Allows |
|------------|--------|
| `view_documents` *or* `view_chatsession` | Makes the Analytics link appear in the sidebar |
| `view_qualityreports` | See NCR data |
| `view_capa` | See CAPA data |

!!! note
    There is no dedicated `view_analytics` permission. The Analytics link is
    shown to anyone holding `view_documents` or `view_chatsession`; the data
    each chart shows is then limited by the permissions on the underlying
    records.

## Next Steps

- [SPC Charts](spc.md) - Process control analysis
- [Defect Analysis](defects.md) - Deep dive on defects
- [Exporting Data](exporting.md) - Reports and exports
