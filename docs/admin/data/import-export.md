# Data Import & Export

Import and export data in bulk using CSV or Excel files.

## Overview

The import/export system provides:

- **Export**: Download filtered data as CSV or Excel
- **Import**: Upload data files to create or update records
- **Templates**: Download pre-formatted templates for data entry
- **Excel Features**: Reference sheets, dropdowns, and auto-calculated fields

## What supports it, and where the buttons are

**The buttons appear only where the model actually supports them, and Import only
for someone who can add its records.** If a list's toolbar has no **Import**,
either that model cannot be imported or you don't hold `add_<model>` for it —
check the table below before reporting it.

1. Navigate to a data editor (e.g., **Admin** > **Data management** > **Parts**)
2. The toolbar shows **Import** and **Export** where they apply
3. Any active search/filter is applied to exports

### What can be imported and exported

| Area | Models |
|------|--------|
| **Production** | Parts, Orders, Work Orders, Part Types, Cores |
| **Materials & tooling** | Material, Fixture |
| **Calendars** | Plant calendar exceptions (holidays/closures), labour calendar blocks (a person's leave), overtime windows |
| **Capacity** | Work centres, Shifts |
| **Training** | Job roles, Training types, Training requirements, **Training records** (added, never rewritten) |
| **Calibration** | Calibration records (**create only** — no update) |
| **Equipment** | Equipment, Equipment types, Companies |
| **Quality reference** | Error types (the defect catalogue), Measurement definitions, Sampling rules, Life limit definitions, Part-type life limits, External contacts, Repair codes |
| **Scheduling setup** | Step timings, Step equipment affinities, Work-centre changeovers |
| **Structure** | Bills of material — see [Bills of material](#bills-of-material) |
| **Inventory** | Storage locations |

**Sampling rules** import as rules, each naming its rule set; rule sets themselves
have no Import. **Order milestones** have no Import button on any page — load them
through the [Master workbook](#loading-a-whole-plant-the-master-workbook).

### Where to find the buttons

**Start at [Data management](data-management.md) (`/admin/data-management`).** It lists every
shared-config table with its **Import** and **Export** links, so it is the
shortest route to any of them and shows only the tables you can see.

The table below says where each one's buttons live on its own page. A few are in
a **section header** rather than a page toolbar — those export only the scope you
are in:

| Model | Where |
|-------|-------|
| **Job roles** | `/quality/training/roles` |
| **Training types** | `/quality/training/types` |
| **Calibration records** | `/quality/calibrations/records` |
| **Training requirements** | The **Required competencies** section, on a job role, an equipment type, a process, or the process-flow step panel. Exports just that role/step/process/equipment type; import rows name their own scope. Hidden when the section is read-only. A row naming an approved process or step is refused: change those through a new version or change request |
| **Measurement definitions** | `/quality/measurement-definitions` for the whole list, or the per-step **Measurements** header (process-flow step panel, receiving plan step, step or process edit form) to export just that step. Editing and versioning stay in the step editor. |
| **Plant closures** | `/production/calendar`, *Plant closures* card |
| **Recurring labour blocks** | `/production/calendar`, *Recurring blocks* card |
| **Overtime windows** | `/production/calendar`, *Overtime / extra shifts* card |
| **Work centres** | `/admin/work-centers`, page header |
| **Shifts** | `/editor/shifts` |
| **Life limit definitions** | `/editor/life-limit-definitions` |
| **External contacts** | `/settings/notifications/external-contacts` |
| **Bills of material** | The **Bill of Materials** card on a part type |

!!! note "One-off absences have no buttons of their own"
    They share a file with recurring blocks, but only the *Recurring blocks*
    card carries the toolbar — import both through that one.

    Which **life limits apply to a part type** is set on the part type's own
    form; `/editor/life-limit-definitions` is the catalogue of limits available
    to pick from.

On the calendar cards, **Import** appears only for users who can plan; on work
centres it needs `add_workcenter`.

## Exporting Data

### Export Formats

| Format | Best For | Features |
|--------|----------|----------|
| **Excel (.xlsx)** | Data review & editing | Reference sheets, dropdowns, formulas |
| **CSV** | Simple data transfer | Universal compatibility, smaller files |

### How to Export

1. Navigate to the data editor
2. Apply any filters or search (optional)
3. Click the **Export** dropdown
4. Select **Export as Excel** or **Export as CSV**
5. File downloads automatically

### Excel Export Features

Excel exports include advanced features for easier data management:

#### Multiple Worksheets

| Sheet | Purpose |
|-------|---------|
| **Instructions** | Field documentation, types, and requirements |
| **Data** | Your exported records |
| **[Reference Sheets]** | Lookup tables for foreign key relationships |

#### Reference Sheets

For fields that link to other records (e.g., Part Type, Order), the export includes reference sheets with valid values:

```
Sheet: PartTypes
| ID             | Name             |
|----------------|------------------|
| <part type id> | <part type name> |
| <part type id> | <part type name> |
```

#### Dropdown Validation

Columns with constrained values have dropdown lists:

- **Foreign Key fields**: Select from reference sheet values
- **Status fields**: Select from the statuses that import can set. The code
  (`IN_PROGRESS`) or the label as shown on screen (*In progress*) both work. A
  value that is neither is refused, never quietly set to a default.
- **Boolean fields**: Select True or False
- **Whole-number fields**: refuse a fraction (*'2.5' isn't a whole number.*)
  rather than round it

#### File encoding

Save CSV files as **CSV UTF-8 (Comma delimited)** from Excel. A plain *CSV
(Comma delimited)* file also reads correctly, including Ø, ½, ° and µ. A file
whose text can't be read cleanly is refused, with *This file's text encoding
couldn't be read cleanly*, and nothing is imported.

#### Linked records: an ID and a name

A field that links to another record exports as two columns side by side: the
linked record's **ID**, stored as a plain value, and its **name**, which carries
the dropdown. Nothing on the sheet is a formula.

On import, the **name decides**. Change the name to point the row at a different
record; leave it alone and the row keeps the exact record its ID names — which
matters for versioned records, where a name on its own finds the current version
and the ID keeps a link to an older one where it was.

#### Required Fields

Required fields are marked with an asterisk (`*`) in the column header. Empty required fields are highlighted in yellow.

### Filtered Exports

Exports respect your current filters:

1. Use the search box to filter records
2. Apply dropdown filters (status, type, etc.)
3. Export - only matching records are included

This allows you to export subsets like:
- All parts with status "IN_PROGRESS"
- All orders for a specific customer
- Records created in a date range

## Importing Data

### Import Modes

| Mode | Creates New | Updates Existing | Deletes Missing |
|------|-------------|-----------------|-----------------|
| **Create or Update (Recommended)** — the default | Yes | Yes | No |
| **Create Only** | Yes | No (error if it exists) | No |
| **Update Only** | No (error if not found) | Yes | No |

!!! warning "Import Does Not Delete"
    Records that exist in the database but are NOT in your import file are left untouched. Import only creates and/or updates - it never deletes records.

### How to Import

1. Navigate to the data editor
2. Click the **Import** button
3. Download a template (optional but recommended)
4. Drag & drop your file or click to browse
5. Review the column mapping preview
6. Adjust mappings if needed
7. Select import mode
8. Click **Import**

### Import Process

#### Step 1: File Upload

Supported formats:
- CSV (.csv)
- Excel (.xlsx, .xls)

Maximum file size: **10 MB**, and **10,000 rows** per import. Exports cap at
**50,000 rows**. Split a bigger job into several files.

#### Step 2: Column Mapping

The system automatically maps columns based on:
- Exact name matches (high confidence), ignoring case and a template's `*`
  marking, so a downloaded template maps itself unchanged
- Similar names (medium confidence)
- Custom mappings you configure

For each column, you can:
- Accept the suggested mapping
- Select a different target field
- Skip the column (won't be imported)

#### Step 3: Preview & Import

Review:
- Total rows to process
- Mapped columns
- Sample data

Then click **Import** to process.

### Import Results

After import, you'll see:

| Metric | Description |
|--------|-------------|
| **Total** | Rows processed |
| **Created** | New records created |
| **Updated** | Existing records updated |
| **No change** | Rows that matched what was already there |
| **Errors** | Rows that failed |

!!! tip "No change is how you tell a clean round trip"
    Re-import an export you didn't edit and every row should report **No change**,
    not Updated. If rows come back as Updated, something is being rewritten —
    usually a date or time being reinterpreted on the way in.

Error details show:
- Row number
- Error message
- Which field caused the issue

### Large Imports

For files with 100+ rows:
- Import runs in the background
- You'll receive a task ID
- Check progress via the status indicator, which counts rows as the import runs
- You can close the dialog and continue working

## Templates

### Downloading Templates

Two places offer the same templates:

- the **Import** dialog: *Download template: **Excel (.xlsx)** | **CSV***
- the **Export** menu, under **Import Template**: **Excel Template** or **CSV
  Template** — on list pages and on [Data management](data-management.md), for
  any model that can be imported. This one needs no add permission, so it is
  there even when **Import** is not.

A template carries all importable columns, reference sheets and dropdown
validation (Excel only). Columns that genuinely need an answer are marked `*` —
yes/no columns and ones with a default are not, since leaving them blank is a
valid choice rather than an omission.

!!! note "Templates have no example rows"
    An empty-looking template is the correct one. The guidance lives where it
    cannot be mistaken for content: as **comments on the header cells**, and on
    the **Instructions** sheet. Hover a header for the hint.

### Best Practices for Templates

1. **Start with a template** - Ensures correct column names and format
2. **Keep the header row** - Column names must match exactly
3. **Use dropdowns** - Prevents invalid values
4. **Fill required fields** - Marked with asterisk

## Loading a whole plant: the Master workbook

**Admin** > **Master workbook** (`/admin/master-workbook`), also linked from a
**Master workbook** panel on [Data management](data-management.md).

*"Load a plant from one spreadsheet: a sheet per table, in load order. Every
upload is checked first, and nothing is kept until every row loads."*

Where per-table import loads one thing, this loads a **plant**: **34 sheets in
load order**, running Users → Companies → External Contacts → Storage Locations
→ Part Types → Materials → BOMs → equipment and tooling → work centres, shifts
and plant closures → changeovers, step timings, machine eligibility →
measurements and sampling → error types, repair codes, life limits → order
milestones → training (job roles, types, requirements, records) → calibration
records → Orders → Work Orders → Parts → Cores → **Stock on Hand** → **On
Order**.

!!! note "Machine eligibility onto approved processes, during setup only"
    A step's machines are part of the process, so on an approved process they
    normally change only through a process change. The workbook's **Machine
    Eligibility** sheet is the exception while the plant is being set up: it
    can load eligibility onto approved processes until the first work is
    started in UQMES. Each row loaded that way is recorded in the history as
    loaded by the setup workbook, and the result row says *loaded during setup
    (no process change)*. After the first start, those rows are refused like
    any other edit to an approved process. The per-table import never has the
    exception.

    The Tooling sheet has no steps column: the tooling a step needs is set on
    the step.

!!! tip "The Cores sheet loads reman cores already in the building"
    They arrive at **Received**. A row needs a **core type** and a **condition
    grade**. The customer has to exist as a **customer** — or as a **supplier**,
    for a PURCHASED core — and **fulfilment** follows that customer's standing
    arrangement when you leave it blank.

    See [Receiving Cores](../../workflows/reman/receiving.md) for what those
    fields mean.

### Stock that isn't cleared to use

**Stock on Hand** loads each lot as accepted stock, ready to use, unless its
**Needs Inspection** column says **Yes**. A lot marked Yes arrives as a fresh
delivery and goes through its item's inspection plan, exactly as if it had just
come off the truck. Mark anything not yet inspected, and anything set aside
waiting for a decision: the inspection is where that decision is recorded.

A lot marked Yes picks up whatever holds the item calls for, and can carry several:

| Hold | When |
|------|------|
| **Awaiting CoC** | The item requires a certificate of conformance. Always, for a loaded lot, since nothing is attached yet; it clears when the CoC is uploaded |
| **Awaiting heat number** | The item requires one and the row's **Heat Number** is blank; it clears when entered |
| **Unqualified supplier** | The item requires a qualified supplier and this one isn't |
| **Unapproved part** | A bought part needing part approval, with none active for this supplier |
| **Shelf life expired** | Its **Expiration Date** has already passed |

With no hold it waits in **Awaiting inspection**.

- **Yes** needs the item to have an inspection plan. Without one the row is
  refused: *"&lt;item&gt; has no inspection plan, so it would go straight to stock.
  Give it a plan, or leave Needs inspection blank"*.
- Inspection is decided at the first load. A **Yes** on a lot already loaded as
  accepted is refused: *"Already loaded as accepted stock; to stop it being used,
  place a hold on the lot's page"*.
- **Rejected stock waiting to go back to its supplier isn't loaded.** Its return
  is already under way outside UQMES.

### Uploading Stock on Hand again

Each lot remembers the row it was loaded from.

- **The same row again** reads *no change*, whatever has happened to the lot in
  UQMES since: moved, inspected, given a heat number.
- **A changed row** updates only **accepted** stock that nothing has been done
  to in UQMES since it was loaded. A lot already drawn from is left alone (*in
  use — left alone*), and one changed in UQMES since is refused: *changed in
  UQMES since it was loaded — edit it there*. Once something has been done to a
  lot in UQMES, the sheet can't change it any more, even if a later upload
  agrees with it.
- **Only lots the sheet loaded** can be changed by it. A lot received in UQMES
  (a walk-in delivery, say) or split off another lot is UQMES's record, and the
  sheet leaves it alone.
- **A lot still at receiving** (loaded with Needs Inspection) is changed on its
  receiving inspection, not by the sheet. Accepted stock put on hold since is
  refused with *edit it there*.
- **Needs Inspection = Yes** on a lot already loaded as accepted is refused:
  *"Already loaded as accepted stock; to stop it being used, place a hold on
  the lot's page"*.
- A lot's item can be switched between a part type and a material.
- A new location for an untouched lot is recorded as a move.
- **A blank cell never clears a value.** A heat number typed in after loading
  survives a sheet that leaves it empty, and a blank Unit leaves the unit as it
  is.
- A row naming a **deleted** storage location is refused; the location is not
  brought back. A lot already sitting in an **inactive** location can still be
  updated there, but nothing moves into one.

### On Order: one row per delivery

The **On Order** sheet has one row per delivery: a **PO**, **line** and
**release**. **Filled in** writes each delivery's open quantity in total and its
earliest promised date, even if the delivery has been split into several lots in
UQMES. Uploading it back:

- a changed quantity lands on the delivery's **newest** open lot (the
  remainder); the older lots keep what they say. A total below what the older
  lots already hold is refused;
- a changed promised date moves every open lot of the delivery.

PO, line and release match ignoring case and surrounding spaces.

The ERP **Receipts** sheet lists what was received into stock in UQMES, so a lot
accepted **use-as-is** under a concession reads as accepted there. Lots loaded by
**Stock on Hand** aren't on it: they are opening balances the ERP already holds. The supplier's
scorecard and sampling switching still count it as a reject.

!!! important "A column a sheet doesn't read stops the load"
    Every sheet refuses a column it doesn't recognise, so nothing typed into the
    workbook is quietly dropped. A *Status* column on Stock on Hand fails the
    check: *"Stock on Hand: column 'Status' isn't one this sheet reads. Remove
    it, or see the sheet's columns."*

### Two ways to start

| Button | Gives you |
|--------|-----------|
| **Blank** | An empty workbook to fill in |
| **Filled in** | *"Filled in with what's in UQMES now — edit it and upload it back"* |

**Filled in** is the one to reach for on a system that already has data: it makes
the workbook a round-trip editing tool rather than only a migration one. It
contains each sheet **you may view**, and uploading it back unchanged adds
nothing.

!!! note "A filled-in download is recorded"
    It is an export of your operating data, so it goes in the access log like any
    other.

### Check it, then load it

1. Download **Blank** or **Filled in**
2. Fill it in or edit it
3. **Upload**, then **Check it** — a **dry run that keeps nothing**, reporting per
   sheet: new / updated / no change / errors, with **spreadsheet row numbers**
4. **Load it** — enabled only after a check with **no errors**

!!! important "Loading is all or nothing"
    A clean check is the gate, and the load then applies every sheet or none. You
    cannot half-load a plant and be left guessing which half.

    Re-uploading **updates** rather than duplicating, and **nothing is ever
    deleted** — so the workbook is safe to iterate on until it is right.

!!! note "Processes and steps are not on it"
    Build those in the process editor first — the page says so. Everything that
    hangs off a step (timings, measurements, sampling) then has something to
    attach to.

    Sheets you don't need can be left empty.

The sheet list shows a **lock** on sheets you lack permission for.

!!! note "Loading users does not invite them"
    The **Users** sheet creates people without sending anything. At go-live, use
    **Invite N not yet invited** on **User Management** — it appears only when
    someone has never been invited, never signed in and has no password, which is
    exactly who the workbook loads. It lists the addresses and confirms before
    sending, and never includes suspended users.

    **Filled in** lists every member of the organisation on the Users sheet,
    including people whose home organisation is another one. Anyone suspended
    here reads **Inactive**, so uploading it back keeps them suspended.

    That separation is deliberate: loading a plant is not the same event as
    opening it to its staff, and a migration you run three times should not mail
    everyone three times.

## Writing a spreadsheet

The conventions below apply to every import, and getting them wrong is the usual
cause of a rejected row.

### Naming another record

| You are pointing at | Write |
|---------------------|-------|
| Most records (supplier, part type, machine) | Its **name**, or its **ERP id / serial number / code** |
| A person | Their **email address** |
| A process step | **`Process > Step`** — e.g. `Pump Build > Assembly` |

A bare step name works only when exactly one step in the tenant has it. "Assembly"
exists in most processes, so qualify it.

Both forms read the **current** version of the process and its steps. A step
that exists only in a draft (a change request's copy, or a step new to the draft)
is written by its id in exports, so it imports back to the same step. A step's
id, as an export writes it, stays exact, since a process may use an older
version of a step on purpose.

### Text that looks like "nothing"

Only an **empty cell** is blank. Text such as `NA`, `N/A`, `None` or `null` is
kept as written. In a number column, `nan` is refused as not a number.

### Several values in one column

Separate them with a **semicolon and a space**: `Mill 1; Mill 2`.

### Dates and times

Write dates as **`YYYY-MM-DD`**. It is the only unambiguous form.

!!! warning "03/04/2026 is read month-first"
    A slash-separated date where both numbers are 12 or under could be read
    either way round. The import reads it **month first** — 4 March, not 3 April
    — and flags the row with a warning. Check those warnings, or avoid the
    format.

Times are in the tenant's shop-floor clock (the organisation's default
timezone), on the way in and the way out. A time you export is the time you
import.

### A part's status

A Parts import loads a part's **current state** only. `part_status` takes
**Pending**, **In Progress**, **In Stock** or **Awaiting Pickup**. Every other
status is set by its own action: a step, an NCR, a shipment. A row that asks
for one is refused with the action that sets it, for example *"Scrapped is set
by its own action (Scrap, or a disposition decision), not by hand."*

An import that updates an existing part can't take it out of one of those
statuses either. Re-importing an exported file is fine, because a part's
current status, read back unchanged, changes nothing. The other refusals:

- a status nobody has: *"'X' isn't a part status."* It is refused, not loaded
  as Pending;
- In Progress with no step: *"In Progress needs a step."*, or on a finished
  work order: *"&lt;work order&gt; is complete; a unit can't go back to work on
  it. Rework it through an NCR or a new work order."*;
- Pending for a part whose step is under way: *"&lt;part&gt; has started its
  step; finish it or roll it back rather than set it to Pending."*;
- a part with an open disposition: *"&lt;part&gt; has an open disposition
  (&lt;DISP-…&gt;); its status changes through that disposition."*

A reman core's status follows its stage, so an import can't set it.

### Moving a part to a step

A Parts import can set `step`, within the process of the part's **own work
order** — give the `work_order` too if the part hasn't got one. The step must
belong to that process.

It's recorded as a move: the part's history shows *"Placed at &lt;step&gt; by
import"*, by whoever imported it. A visit left open at the part's old step is
closed as cancelled, and nothing is recorded as done at the steps it skipped.
Importing the same step again changes nothing.

!!! note "A reman core is refused"
    > This part is a reman core; its step follows its stage. Move it with the
    > core's teardown and rebuild actions instead.

    A core's position is derived from its stage, so setting it directly would put
    the two out of step. Re-importing a core at the step it is already on changes
    nothing and is not refused.

## Bills of material

BOMs import and export from the **Bill of Materials** card on a part type
(`/editor/part-types/$id/edit`). They work differently enough from the rest to be
worth their own rules.

### One sheet, many BOMs

Every row names its own BOM — **part_type**, **revision**, **bom_type** — so one
file can carry several. The remaining columns are the line:

`line_number`, `component_type` (a part) **or** `material` (a raw material),
`quantity`, `unit_of_measure`, `source` (MAKE/BUY), `consumed_at_step`
(`Process > Step`), `find_number`, `reference_designator`, `is_optional`,
`usage_percent` (optional lines only), `allow_harvested`, `notes`.

The BOM's part type, and its components and materials, are written by their
**part number / ERP id**, which is what the export writes; the sampling sheet
writes its part type the same way. Rows naming the same part type in different
ways (`PUMP-100` and `Pump`) belong to the same BOM.

A `usage_percent` under 1 needs its **% sign**: `0.5%` is half a percent, while
a bare `0.25` is refused — *did you mean 25%?* — because Excel stores a cell
formatted as 25% as 0.25. The export writes the % sign, so it imports back as
it is.

!!! warning "The file replaces the BOM, it does not merge into it"
    The rows for a given BOM are its **complete line list**. A line you leave out
    is a line you removed. Export first and edit that, rather than writing a
    partial file.

### An import never releases a BOM

| What you import onto | What happens |
|----------------------|--------------|
| A **released** BOM | A new **draft** revision is created |
| A **draft** BOM | Edited in place |
| A part with **no** BOM | A new draft |

Release stays a person's approval — there is no file you can write that puts a
BOM into production. An unchanged file changes nothing at all, a draft included.

Creating a new draft needs the add permission; replacing a draft that already
exists needs the change permission. The same goes for sampling rulesets.

### One bad line fails its own BOM

A line that doesn't validate fails **that whole BOM**, and every row belonging to
it reports why. Other BOMs in the same file still import.

That is the right granularity: a BOM half-applied is worse than one not applied,
but there is no reason for a bad line on one part to block twenty others.

Lines are validated exactly as the edit form validates them — a raw material
cannot be `MAKE`, for instance.

!!! note "The export is the template"
    Exporting writes the same sheet (current BOMs only) and imports straight
    back. For a structure this shaped, round-tripping the export beats filling a
    blank template.

## Round trip

Export a list, edit it in Excel, import it back as **update**. Rows you didn't
touch change nothing.

Columns the system manages — created and updated timestamps, read-only fields —
are ignored, with a warning rather than an error, so an unedited export imports
cleanly.

An **update** row needs only the columns it changes, plus something that
identifies the record: its id, or its natural key (code, name, serial number).

## Versioned records

Part types, equipment, companies, the defect catalogue, measurement definitions
and others are versioned. **An import edits them exactly as the edit form does:**

- a change to **content** creates a **new version**
- a change to **status or a flag** saves in place
- on a part type, a change to **sourcing** — preferred supplier, lead time,
  safety stock, cycle-count class — saves in place too, since it describes how you
  buy and count the thing rather than what it is

Shifts version on a **content** edit; turning one active or inactive saves in
place without making a version, since availability is not a change to what the
shift *is*.

So a bulk import of part types is not a shortcut around versioning — it produces
the same version history as editing each one by hand, which is the point.

### What survives a new version

Editing a machine, supplier, part type, work centre or shift **keeps everything
attached to it** — calibrations, downtime history, approvals, qualifications,
processes, BOMs, machine eligibility. A new version is the same thing, updated,
not a replacement that starts empty.

Revising a **step** inside a process revision copies that step's machine
eligibility, changeovers and fixtures onto the new step, and the step currently
in force keeps its own until the revision is approved.

!!! tip "This is why an edit is safe"
    The reason to say so plainly: people avoid editing versioned master data for
    fear of orphaning its history. You don't have to. Edit the record.

## Field types

### Choice / enum fields

Values must match exactly, and they are case-sensitive. Use the dropdown in an
Excel export to see what is valid for a column.

### Boolean fields

`True` / `False` in any case, and also `1` / `0`, `yes` / `no`, `y` / `n` and
`on` / `off`. A blank cell is skipped, like any blank cell: a new record gets the
field's default and an existing one keeps its value.

### Text fields

Plain text. Watch for leading and trailing spaces; special characters are fine.

## Troubleshooting

### Common Import Errors

| Error | Cause | Solution |
|-------|-------|----------|
| "This field is required" | A new record's required column is empty | Fill in the required value |
| "No &lt;record type&gt; matches '&lt;value&gt;'." | The name, code or ID names no record | Check the reference sheet for valid values |
| "'&lt;value&gt;' matches more than one &lt;record type&gt; by &lt;field&gt;. Use its ID to say which." | Two records share that name | Give the record's ID instead |
| "Record already exists (matched by lookup fields)" | **Create Only**, and the row matches an existing record | Use **Create or Update**, or remove the row |
| "Record not found (no match for lookup fields)" | **Update Only**, and the row matches nothing | Use **Create or Update**, or check the ID or key |
| "Can't be imported — the API doesn't accept this field." | The column names no field the record accepts — usually a typo in the header — or tries to change a system field | Fix the header, or skip the column in the mapping step |

### Export Issues

| Issue | Solution |
|-------|----------|
| Export is empty | Check your filters - may be too restrictive |
| Missing columns | Not all fields are exported by default |

## Permissions

| Permission | Allows |
|------------|--------|
| `view_[model]` | Export data, and download a template from the Export menu |
| `add_[model]` | See the **Import** button, and import with **Create Only** |
| `add_[model]` + `change_[model]` | Import with **Create or Update** or **Update Only** |

Without `change_[model]`, an update or create-or-update import is refused before
any row is read:

> Mode '&lt;mode&gt;' updates existing records, which needs the
> '&lt;permission&gt;' permission. Use mode 'create' to add new ones only.

## API Access

For programmatic import/export, see the [API Documentation](../../integrations/api.md).

### Export Endpoint
```
GET /api/{Model}/export/csv/
GET /api/{Model}/export/xlsx/
```

Query parameters:
- `fields`: Comma-separated field names
- `filename`: Custom filename
- `search`: Search filter
- Any filter parameters

### Import Endpoint
```
POST /api/{Model}/import/
```

Form data:
- `file`: CSV or Excel file
- `mode`: `create`, `update`, or `upsert`
- `column_mapping`: JSON mapping of columns

### Template Endpoint
```
GET /api/{Model}/import-template/csv/
GET /api/{Model}/import-template/xlsx/
```

## Next Steps

- [API Documentation](../../integrations/api.md) - Programmatic access
- [Audit Trail](../../analysis/audit-trail.md) - Track import/export activity
- [User Permissions](../users/permissions.md) - Configure access
