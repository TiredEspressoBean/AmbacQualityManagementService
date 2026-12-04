# Navigation Tour

This guide introduces the uqmes interface and helps you find your way around.

## Interface Overview

The uqmes interface consists of three main areas:

```
┌──────────────┬──────────────────────────────────────────┐
│ Organization │  Header (sidebar toggle, notifications,  │
│   selector   │          theme)                          │
├──────────────┼──────────────────────────────────────────┤
│              │                                          │
│   Sidebar    │           Main Content Area              │
│  Navigation  │    (Pages, Forms, Tables, Charts)        │
│              │                                          │
├──────────────┤                                          │
│ Your profile │                                          │
└──────────────┴──────────────────────────────────────────┘
```

The organization selector sits at the **top of the sidebar**, and your profile
menu at the **bottom of the sidebar** — not in the header bar.

## Sidebar Navigation

The sidebar on the left is your main navigation. Sections you lack permission
for are hidden entirely, so your sidebar may be shorter than what follows.

Three links sit at the top with no section header:

- **Home** - Your role-aware landing page
- **Help & Docs** - This documentation
- **Tracker** - Order status and progress

### Personal
- **Inbox** - everything waiting on you, grouped by due date: approvals, CAPA tasks, dispositions, and the other items on your Home page's **Needs you** card (held lots, lots to inspect, late deliveries, your own training due). Work on the floor comes from your queue, not the Inbox

### Production
- **Orders** - The order book (shown to those who can view orders)
- **Work orders** - Active work orders and their status
- **WO control center** - Shop-floor control view across work orders
- **Processes** - Manufacturing workflow definitions

### Scheduling
- **Schedule board** - The planning board (Gantt)
- **Requirements** - Sourcing and production requirements
- **Calendar** - Working windows and shifts
- **Capacity** - Coarse long-range capacity
- **Staging** - Kits staged for upcoming jobs
- **Operator hours** - Labor hours reporting

### Supply
- **Incoming inspection** - Receiving inspection queue
- **Outside processing** - Parts out at outside vendors
- **Materials** - Material lots by lifecycle status
- **Cycle counts** - What's due for counting, and the counts themselves; the badge is the number due
- **Receiving metrics** - Dock-to-stock time and supplier delivery
- **Shipping** - What is ready to go out, and what has gone
- **Locations** - Where everything is
- **Receiving inspection plans** - Inspection plans applied on receipt
- **Supplier quality** - Supplier performance and issues
- **Approved suppliers** - Supplier qualifications
- **Part approvals** - Part approval records

### Remanufacturing
- **Dashboard** - Reman overview
- **Cores** - Core receiving and tracking
- **Core lots** - Cores received in bulk, not yet identified
- **Ready to rebuild** - The rebuild queue
- **Components** - Harvested components

### Quality
- **Dashboard** - CAPA counts, your approvals and your CAPA tasks (yield and defect KPIs are on **Analytics**)
- **NCRs** - Nonconformances: what's wrong, containment, and each part's decision
- **Customer returns** - Returns from customers (RMAs)
- **CAPAs** - Corrective and Preventive Actions
- **Inspection records** - Pass/fail inspection results, the evidence behind an NCR
- **Change control** - Process change requests, orders, and notices
- **Quarantined parts** - Quarantine and disposition management
- **Training** - Training records and compliance
- **Calibrations** - Equipment calibration tracking
- **Heat map** - Visual defect analysis

### Approvals
- **Overview** - Pending items requiring your approval
- **History** - Past approval decisions

### Tools
- **Documents** - Document library and management
- **Analytics** - Dashboards, trends, and analysis
- **AI chat** - AI assistant for data exploration

### Admin
- **Settings** - Organization and system configuration
- **User management** - Users, invitations, and roles
- **Data management** - Every shared-configuration table, including work centers
- **Audit log** - The audit trail across records — by default for Tenant Admin, QA Manager, Document Controller and Auditor

!!! info "Section Visibility"
    You'll only see sections you have permission to access. If a section is missing, contact your administrator about your role assignments.

## Header Bar

The header bar at the top is deliberately sparse. It contains:

- **Toggle Sidebar** - Collapse the sidebar to icons (also `Ctrl`/`Cmd` + `B`)
- **Notifications** - Your notification feed
- **Toggle theme** - Switch between light and dark

### Organization Selector
At the **top of the sidebar**, click your organization name to:

- See the current organization
- Open **Organization settings**
- Switch between organizations (if you belong to multiple)

### Profile Menu
At the **bottom of the sidebar**, click your name to access:

- **Profile** - Your account settings
- **My Notifications** - Notification preferences
- **Help & Docs** - This documentation
- **Log out** - Sign out of uqmes

!!! note "No global search"
    uqmes has no application-wide search bar. Each list page has its own search
    and filter controls. The Home page has a lookup box — *"Look up a work order,
    serial, lot or location…"*, or *"Scan or type…"* for floor roles — which
    takes any of those, typed or scanned.

## Page Types

You'll encounter several types of pages:

### List Pages (Editors)
Tables showing multiple records with:

- **Search** - Filter by text
- **Filters** - Narrow by status, date, etc.
- **Sorting** - Click column headers
- **Pagination** - Navigate through large datasets
- **Actions** - Edit, delete, or perform actions on rows

### Detail Pages
View a single record with:

- **Header** - Key information and status
- **Sections** - Cards or tabs, depending on the page. A CAPA, for example, has
  tabs for its overview, root cause, tasks, verification, approval, documents
  and history
- **Related Items** - Links to associated records
- **Actions** - Buttons for available operations

### Form Pages
Create or edit records with:

- **Fields** - Input areas for data
- **Validation** - Red highlights for errors
- **Cancel** and a named action - A create form ends with **Cancel** and a
  button naming what it does (**Create work order**, **Create company**,
  **Record inspection**, **Upload document**…); an edit form ends with
  **Cancel** and **Save changes**

Confirmations, such as leaving a form with unsaved work, open in a dialog whose
buttons say what each choice does — for example **Stay** and **Leave and
discard**.

### Dashboard Pages
Visual summaries with:

- **KPI Cards** - Key metrics at a glance
- **Charts** - Trends and distributions
- **Tables** - Recent or important items

## Common Actions

### Creating Records
Most list pages have a **New &lt;record type&gt;** button in the top right - for
example **New Order** on the Orders editor, **New CAPA** on the CAPA list.
Click it to create a new record.

### Editing Records
Click a row to view details, then click **Edit** or use the action menu (three dots) on the row.

### Filtering Data
On a wide screen, a **Filter** panel sits to the right of the table: *By
&lt;field&gt;* groups of choices, the current one in bold, with a **Clear** link.
Narrower screens show the same filters as dropdowns in the toolbar. A choice
applies as soon as you pick it — there is no Apply button.

### Exporting Data
Many list pages support export. Click the **Export** menu and choose:

- **Export as Excel** (`.xlsx`) - includes reference sheets and formatting
- **Export as CSV** - plain data

Exports respect the filters, search, and sorting currently applied to the
table. For a model that can be imported, the same menu has **Import Template**
(**Excel Template**, **CSV Template**), and the **Import** dialog offers them too
— see [Import & Export](../admin/data/import-export.md#templates).

## Keyboard Shortcuts

| Shortcut | Action |
|----------|--------|
| `Ctrl`/`Cmd` + `B` | Toggle the sidebar |
| `Esc` | Close modal or cancel |
| `Enter` | Submit form or confirm |

Some pages add their own shortcuts — the 3D model viewer, heat map viewer, and
operator step runtime each bind keys while open.

## Mobile Access

uqmes works on tablets and mobile devices:

- Sidebar collapses to a menu icon
- Tables scroll horizontally
- Touch-friendly buttons and controls

For the best experience with data-heavy pages, we recommend using a desktop or laptop.

## Next Steps

Now that you know your way around:

- **[Your First Order](first-order.md)** - Create and track an order
- **[Glossary](glossary.md)** - Reference for terms
