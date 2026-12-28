# Notification Rules

Notification rules decide **who gets told when something happens**. They are
declarative: an event occurs, matching rules fire, and the people each rule
names are notified on the channels it lists.

**Admin** > **Settings** > **Notifications** (`/settings/notification-rules`)

The page has two tabs:

- **Rules** — event-driven. Something happened, tell someone.
- **Schedules** — recurring digests on a timetable.

## Scopes

Every rule belongs to one of three scopes, shown as tabs:

| Scope | Authored by | Fires for |
|-------|-------------|-----------|
| **Staff** | Tenant Admin, QA Manager, Production Manager | Any matching event across the organization |
| **Customers** | Tenant Admin, QA Manager, Production Manager | Events concerning one specific customer |
| **Personal** | The individual user | That user's own notifications |

All three are evaluated for a given event, so a staff rule and someone's
personal rule can both fire on the same thing.

### Who can change what

Every staff member can see the **Staff** and **Customers** rules. Changing them
takes the notification-management permissions the three roles above hold:

- Without them, **New rule** is hidden on those tabs, and each rule is
  read-only: its **Active** switch is disabled and it has no Edit or Delete
  button.
- **Personal** rules are the owner's own. The **Personal** tab lists yours, and
  you can always add, switch, edit and delete them.

Schedules work the same way: without the permissions, **New schedule** is
hidden and each schedule's switch is disabled, with no Edit or Delete.

## Anatomy of a rule

| Field | What it does |
|-------|--------------|
| **Name** | How the rule appears in the list |
| **Event** | Which event it listens for |
| **Condition** | An optional condition tested against the event — shown in words in the list's **When** column, as `always` when there is none |
| **Recipients** | Users, groups, or (customer scope only) external contacts. Only people currently working here receive anything: someone suspended or switched off gets nothing, and their own personal rules stop. A portal customer hears only about records they can open |
| **Channels** | Where the notification goes — for example in-app, email. Email goes out only where email is switched on for this deployment; otherwise in-app still arrives and the email is skipped |
| **Active** | Whether it fires at all |

A rule also stores a **priority** and a **minimum gap** (which suppresses repeat
notifications from the same rule inside a time window), but the rule editor has
no control for either. A rule created here, a personal subscription, and every
starter rule has a minimum gap of 0 — no suppression.

An event that is off by default reaches nobody unless a rule asks for it; a rule
that asks for it always delivers, on every channel it names, unless someone's own
notification preferences turn a channel off.

Times in notifications are shown on the plant's clock (for example *Dec 27, 2026
19:30 EST*).

Email links open the record at your organisation's full web address. External
contacts are emailed at their own address; they have no in-app feed. Deleting a
contact removes it from every rule and schedule that named it.

Turning a rule off, deleting it, or switching its escalation off also stops any
escalation already under way for it.

### Conditions

The **When** column is `always` for an unconditional rule. A conditional rule
carries an expression evaluated against the event's data, so you can route (for
example) only high-priority work orders, or only one customer's orders, without
creating a separate event.

The **When** column says a condition in words, such as *Gate equals equipment
down*, with the expression itself on hover. A condition written under
**Advanced condition** that the **Simple** builder can't read shows as the
expression.

## Starter rules

!!! warning "Nothing here is guaranteed"
    These are **seeded defaults, not behaviour**. Every one can be edited,
    disabled, or deleted, and most deployments do change them. Delivery is
    driven entirely by the rules that exist in *this* tenant right now — so
    never assume a notification went out because a document says it should
    have.

    If it matters that somebody was told, check the rule.

A tenant is seeded in two passes when it is created.

**Hand-picked rules**, chosen because the routing is obvious:

| Event | Routes to |
|-------|-----------|
| NCR opened — once per NCR, however many parts it covers | QA Manager |
| Step failure | QA Manager and QA Inspector |
| CAPA assigned or reassigned | The assignee |
| CAPA ready for effectiveness verification | QA Manager |
| Work order overdue — from the day after its expected completion date, on the plant's clock; once a day per work order | Production Manager |
| Work order held too long — once a day per hold | Production Manager |
| Training expiring soon | QA Manager, Production Manager, and the operator |
| Training expired | QA Manager, Production Manager, and the operator |
| Shift note posted | The note's audience |

The *NCR opened* notification reads *[MAJOR] NCR-2026-000001 on &lt;part&gt;*,
where the part is a serial, *N parts* or *Lot X*. A condition can route on
`payload.severity` (for example `== "CRITICAL"`). A part that fails again and
joins its open NCR sends nothing new. See [NCRs](../../workflows/quality/ncrs.md#notifications).

**A start refused by a step's gate** gets a rule per gate, each named *Start
refused (&lt;gate&gt;) - call &lt;groups&gt;* and conditional on that gate. A machine
past its calibration gets a second rule as well:

| Gate | Routes to |
|------|-----------|
| Work order workable | Production Manager |
| Deviation in date | Engineering, Document Controller |
| Part not quarantined | QA Manager, QA Inspector |
| Part not on hold | Shift Lead, Production Manager |
| Customer authorisation | Production Manager |
| Machine in service | Shift Lead, Production Manager |
| Machine in service, machine past its calibration | QA Manager, in addition to the rule above |
| Life limit | Engineering, QA Manager |
| Tool life | Engineering, Shift Lead |

The notification reads *Can't start &lt;part&gt;: waiting on &lt;who&gt;* and links to
the work order. The same part refused by the same gate is notified once an hour
at most, whatever the rule's gap. The **Part not quarantined** rule also fires
when a part is held at **Complete** waiting on its disposition, so QA is called
either way. That call reads *Held at &lt;step&gt;: &lt;part&gt; — waiting on the part's
disposition*, and it isn't sent if the part was decided before it went out. A first-piece refusal has no rule: QA is
already called by *First Piece Waiting*. Refusals a supervisor clears on the
spot (training, repeat visits, someone else's work) notify nobody.

**Everything else** is filled in from each event's own default recipient
groups — this is where rules like *First Piece Waiting* and *Unapproved Part
Receipt* come from. An event that declares no defaults gets **no rule at all**,
and so notifies nobody until someone writes one.

!!! note "Re-seeding restores a renamed starter rule"
    Seeding skips a starter rule when a rule with the same event and the same
    name already exists — and a deleted rule still counts, because delete
    archives it rather than removing it. So deleting or disabling a starter rule
    retires it for good. **Renaming** one does not: the next time seeding runs,
    the original name is missing and the starter rule is created again beside
    yours.

!!! tip "Backfilling existing tenants"
    Tenants created before the starter set existed can be backfilled by an
    administrator running `setup_notification_rules`.

## Creating a rule

1. Go to **Admin** > **Settings** > **Notifications**
2. Choose the scope tab you're authoring in
3. Click **New rule**
4. Pick the event, set any condition, choose recipients and channels
5. Click **Create rule**

Editing a rule saves with **Save changes**. Leaving the editor with unsaved
changes asks first: **Stay** keeps you on the rule, **Leave and discard**
drops the changes. A schedule is created with **Create schedule**.

## Schedules

The **Schedules** tab handles recurring digests rather than event reactions —
a weekly or monthly summary sent on a timetable. A schedule delivers **in-app**
(the notification feed), by **email** where email is switched on, or both.
Training reminders are schedules too, and are easier to set up from **Quality**
> **Training** > **Reminders** (see [Training
Records](../../workflows/quality/training-records.md#reminders)). Schedules have two scope tabs,
**Staff** and **Customers**. A person's own digest is set up from
**My Notifications** instead (see [below](#your-own-notifications)).

!!! note "Schedules don't deliver reports"
    Notification schedules send notification digests. They do not generate or
    email PDF reports — report scheduling is a separate, still-planned feature.
    See [Compliance Reports](../../compliance/reports.md).

## Your own notifications

Individual users manage their personal rules and preferences from **My
Notifications** in the sidebar profile menu (`/profile/notifications`), not from
this page.

A **customer** user's personal rules only notify them about records they can
open: their own company's orders and what belongs to them.

A **customer** user can also schedule a weekly digest of their own company's
active orders there (**Schedule a digest**). It lists only their own company's
orders, links to their order tracker, and shows your organisation's support
email. It arrives in their notification
feed, and by email where email is switched on. Staff aren't offered it: they
have no "my orders". Training reminders can't be personal schedules, because
they list other people's training; set them up under **Quality** >
**Training** > **Reminders**.

## Next Steps

- **[Change Control](../../workflows/change-control/overview.md)** - PCN release routing uses these rules
- **[Administrator Guide](../../roles/administrator.md)** - The rest of system configuration
