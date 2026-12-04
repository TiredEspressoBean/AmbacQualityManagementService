# Frequently Asked Questions

Common questions about using uqmes.

!!! tip "Practising on example records"
    The [training program](../training/index.md) walks each role's workflows on a
    training instance, with records made for practising.

## General

### What browsers are supported?
Chrome, Firefox, Edge, and Safari (latest versions). Chrome is recommended for best performance.

### Can I use uqmes on mobile?
Yes, the interface is responsive and works on tablets and phones. For complex tasks, desktop is recommended.

### How do I change my password?
Open the user menu at the bottom of the sidebar, choose **Profile**, and use the **Change Password** card there. If you sign in with SSO, your password is managed by your identity provider, not here.

### Can I change my email address?
Contact your administrator. Your **username** is your login identifier, not
your email, so changing one does not change the other.

### How do I switch between organizations?
Click the organization name at the **top of the sidebar** and select from the
menu (if you belong to multiple).

## Orders & Parts

### How do I find an order?
There is **no application-wide search bar**. Open the list page for what you
want — **Tracker** for orders, or **Data management** > **Orders** — and use
that page's own search and filters.

### How do I add parts to an existing order?
Not from the order page, which is read-only. Parts are added against the **work
order**: **Production** > **WO control center**, tick exactly one work order,
then **Add Parts** in the bulk bar. See
[Adding Parts](../workflows/orders/adding-parts.md).

### Why can't I move parts forward?
You don't move parts — they advance on their own once the step's requirements
are met. The most common reason one appears stuck is **lot cohesion**: parts
that haven't been split advance together, so an unfinished part elsewhere in the
lot holds yours. Also check for a pending First Piece Inspection, missing
captures, quarantine, or a training gap. See
[Common Issues](common-issues.md#parts-stuck-at-step).

### What happens when I delete a part?
Parts are soft-deleted (archived). They're hidden from active views but retained for audit compliance.

### How do I view part history?
Open the part detail. The **Activity History** section on that page shows the audit trail; inspection records and dispositions have their own sections. See [Part History](../workflows/tracking/part-history.md).

## Quality

### How do I record an inspection?
**Quality** > **Inspection records** > **Record Inspection**, pick the part on the form, fill in the details and click **Record inspection**. There is no button for it on a part. An inspection step also writes one. See [Inspection Records](../workflows/quality/quality-reports.md).

### How do I raise an NCR?
A failed inspection raises one by itself: a **Fail** puts the part on its open NCR, or a new one. To put several parts on one NCR, **Quality** > **NCRs** > **Raise NCR**, or tick the parts on the work order's control page and press **Raise NCR**. See [NCRs](../workflows/quality/ncrs.md).

### What's the difference between Minor, Major, and Critical?
- **Minor**: Cosmetic, no functional impact
- **Major**: Out of spec, affects function
- **Critical**: Safety or regulatory concern

Each defect carries one; the NCR's severity follows the worst of them until anything on it is decided. A Critical or Major NCR needs its containment recorded before any decision under it can close. See [NCRs](../workflows/quality/ncrs.md#whats-wrong).

### When should I create a CAPA?
For recurring issues, major/critical NCRs, customer complaints, or audit findings.

### How do I close a CAPA?
Complete all its tasks, then record an **Effective - Confirmed** verification: that closes the CAPA there and then. There is no separate closure request or closure approval. Recording the verification needs `verify_capa`. See [Verification](../workflows/capa/verification.md).

## Documents

### How do I upload a document?
Navigate to **Documents**, click **Upload Document**, select file, enter metadata, and click **Upload document**.

### Why is my document stuck in "Draft"?
Controlled document types require approval. Click **Submit for Approval** to start the workflow.

### How do I create a new revision?
Open the document, click **Create Revision**, upload new file, and submit for approval.

### Who can see my documents?
Visibility depends on the document's classification — **Public, Internal,
Confidential, Restricted** or **Secret** — and on your permissions. Note that
Confidential and Restricted are by default held by every staff role: **Secret** is the only
tier that keeps a document from most of the shop. See [Classification
Levels](../workflows/documents/library.md#classification-levels).

## Administration

### How do I add a new user?
Navigate to **Admin** > **User management**, click **Add user**, fill in the details, then **Create user**.

### How do I reset someone's password?
If using SSO, this is handled by your identity provider. Otherwise, **Create reset link** on their row in **User management** and give them the link. See [Forgotten passwords](../admin/users/adding.md#forgotten-passwords).

### How do I change user permissions?
Edit the user, modify group membership. Groups determine permissions.

### How do I create a new process?
Navigate to **Production** > **Processes**, click **New Process**, add steps, configure.

## Technical

### What's the difference between Order and Work Order?
**Order**: Customer request (what they ordered)
**Work Order**: Production assignment (how we make it)

### What's the difference between FPI and FAI?
**FPI (First Piece Inspection)**: Setup verification, done each run
**FAI (First Article Inspection)**: Full qualification, done once

### What does "archived" mean?
Soft-deleted. Record is hidden from active views but retained for compliance.

### Why do I see different data than my colleague?
Check: same tenant selected, same filters applied, permission differences.

## Compliance

### Is my data backed up?
**That depends on your deployment, and it is not configured in uqmes.** Backup
schedule and retention are properties of the database and hosting your
organisation runs — there is no backup setting in the application. Ask whoever
operates it what the policy is; do not assume one exists.

### How long are records kept?
Per your organization's retention policy, typically 7+ years for quality records.

### Can audit logs be modified?
No. PostgreSQL triggers reject UPDATE and DELETE on the audit tables, and they
apply to superusers too — so this holds even for someone connecting directly
to the database, not just through the application.

Where pgAudit is present it additionally logs write, DDL and role statements,
so an attempt to remove a trigger would itself be recorded — **but it is not
part of every deployment.** It comes from the custom Postgres image, so a
managed or templated database may not have it, while the triggers travel with
every deployment. Confirm which layers you actually have before describing them
to an assessor. See [Audit
Trails](../compliance/audit-trails.md#immutability).

### How do I export data for an audit?
It depends what you need.

**Audit log data** — filter **Admin** > **Audit log** to the audit scope, then
**Export** as Excel or CSV. That needs `export_auditlog`, by default Tenant
Admin and Document Controller. See
[Audit Trails](../compliance/audit-trails.md#export-for-auditors).

**Other data** — wherever a list's toolbar offers **Export**, it exports CSV or
Excel. If a list has no Export button, that model cannot be exported; it is not
a permissions problem. PDF is not an export format for list data.

## Troubleshooting

### The page won't load
Try: refresh, clear cache, different browser, check internet connection.

### I'm seeing an error message
Note the exact message and what you were doing, then check [Common Issues](common-issues.md) — the docs quote real error text, so searching the words on screen often lands on the answer.

### Changes aren't saving
Check internet connection, refresh page, ensure you clicked Save.

### Export isn't working
Exports download directly in the browser rather than arriving by email. A
large one holds the request open while it builds, so leave the tab open and
narrow the filters or date range if it times out.

## Getting Help

### Who do I contact when something is broken?
Whoever administers uqmes for your organization — nothing in the system raises a
request for you. See [Getting Help](help.md) for what to try first and what to
include.

### How do I report a bug?
Raise it with whoever maintains the deployment, with: steps to reproduce, expected vs actual behaviour, and the exact error text. See [Writing a report worth reading](help.md#writing-a-report-worth-reading).

### How do I request a feature?
Raise it with whoever maintains uqmes for your organization. There is no
vendor intake process.
