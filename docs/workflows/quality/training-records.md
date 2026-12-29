# Training Records

A training record says that a person completed a training, and at what level of
competency. Training requirements on a step read these records: someone without an
in-date record at the required level is refused when they start that step, and an
override from a supervisor (Shift Lead, QA Manager, Production Manager or Tenant
Admin) is the only way past.

So a record is operational, not clerical. A person who has been assessed and
signed off is still refused the work until their record exists.

## Record a training

**Quality** > **Training**, then **Record New Training**.

| Field | Set it to |
|-------|-----------|
| **Trainee** | The person who was assessed |
| **Training Type** | The qualification being awarded |
| **Completion Date** | The date of the assessment, not the day you enter it |
| **Competency Level** | The level the person actually demonstrated (below) |
| **Expiration Date** | Usually leave it empty. It is calculated from the training type's validity period; with no validity period, the record never expires. A calculated date is recalculated if you later correct the completion date or the training type; a date you typed in is kept, and clearing it recalculates |
| **Trainer** | Whoever conducted and assessed it |
| **Notes** | What was assessed and how, if your procedure asks for it |

!!! note "Recording your own training"
    You may record your own training, either as the trainee or by naming
    yourself as the trainer. A new system needs this, because nobody is there
    yet to sign off the first trainer. Such a record is marked
    **Self-certified** on screen and on the printed training record, so an
    auditor can see it. The same applies to your own rows in a training
    import. The mark stays once it is set, but editing only a record's notes
    doesn't set it.

### Competency levels

| Level | Means |
|-------|-------|
| **1 — Trainee** | Works supervised |
| **2 — Assisted** | Works alone, but the output is checked |
| **3 — Qualified** | Works independently |
| **4 — Expert** | Works independently, and can train and sign off others |

A step's training requirement names a minimum level. A person's level for a
training is the highest level among their in-date records for it.

!!! note "Level is an assessed result, not attendance"
    The competency level is the evidence of what the person can do (ISO 9001
    7.2). Recording everyone at the same level because they attended the course
    defeats the control, and the training matrix that supervisors plan from
    stops being true.

## See who is qualified

- **Training Matrix** (on **Quality** > **Training**): people against
  trainings, with each person's level and what is expiring.
- **Training Overrides** (on **Quality** > **Training**): every start
  a supervisor authorised for someone who wasn't qualified, with the reason. A
  person who keeps appearing here needs a record, not more overrides.
- **Training Due** (`/quality/training/due`): whose required training is
  **missing**, **below the required level**, **overdue** (and for how long), or
  **expiring** within a window you choose, by person and training. Someone with an
  in-date record at a lower level than the work needs reads *Below required
  level (L1 of L3)*, not missing. An expiring record is only treated as renewed
  by a newer record at the same or a higher level, here and in reminders; for a
  completion-only training, any newer completion renews it (a Level column is
  ignored on import for those). Records of a deleted training type stay in the
  person's history but leave the Expiring/Expired lists and send no reminders. Missing means no in-date record at all. Filter by status. People who record
  training (`change_trainingrecord`: QA Manager, Production Manager, Shift
  Lead, Document Controller, Engineering, Tenant Admin) see everyone. Anyone
  else sees **Your Training Due**: only their own. Suspended people aren't
  listed.

## Training everyone must have

Some training isn't about a step or a machine: harassment prevention, safety
orientation, anything the law or your own policy requires of every employee. Set
these up on the training type:

| Field | |
|-------|--|
| **Required of all staff** | Every active staff member must hold it, whatever their job role. Nobody falls through for lacking a role. It's a switch on the form, and saves as soon as you flip it (*Now required of all staff*) |
| **Completion only** | Done or not done. Records read *Completed* instead of a competency level, and the record form doesn't ask for one. If steps require this training, any in-date record then satisfies them, whatever its level, and the form warns you how many steps that affects: keep levels for training that qualifies people for work |

Deleting a training type removes every version of it and the requirements that
named it, so it no longer gates anyone's work.
| **Days to complete after joining** | A new person isn't counted as *missing* until this many days after they joined. When you add the requirement, everyone already here gets the same number of days from that point |
| **Validity** | How long a completion lasts, as for any training: 730 days for a two-year cycle |

A requirement for all staff (or a job role) is a **register**, not a gate:
nobody is stopped from working for lacking it. Only a requirement on a step,
process or equipment type refuses a start. What keeps people on track is the
**Due** list and the reminders below.

UQMES keeps the record and does the reminding. It doesn't run the course
itself, and which law applies where is for your HR process to decide.

## Reminders

**Quality** > **Training** > **Reminders** (`/quality/training/reminders`) sends
recurring reminders about training that's due, on a schedule you set. Each
reminder has:

- **When**: weekly or monthly, on a day and at a time.
- **Who**: **All active staff** (the default for a new reminder; suspended
  people are left out), or chosen groups and people.
- **How**: **In-app** (the notification feed) and/or **Email**, where email is
  switched on for your deployment.
- **Which training**: one or more training types, or all of them.
- **What counts**: missing, overdue, and/or expiring within N days.
- **Whose list** (training reminders are organisation-wide schedules only; a
  personal or customer schedule can't carry them):
  - **Their own**: each recipient gets only what *they* have due. Someone with
    nothing due gets nothing, so a reminder sent to all staff nags only the
    people who need it, every week, until their record exists.
  - **Everyone's**: the recipient gets the whole list. Send it to HR or a
    supervisor to follow up on whoever is still overdue. Only people who
    record training (the same people who see everyone on **Training Due**) get
    everyone's list. Anyone else it's sent to gets their own instead.

Before you rely on a reminder, use its **Preview**: pick a person and see
exactly what they'd get today, or *Nothing due: no message*. Nothing is sent.

For example:

- *Harassment prevention, weekly, Mondays 7:00, to all active staff, their own list.*
- *Harassment prevention, weekly, to HR, everyone's list, overdue only.*
- *Machine qualifications, monthly, to the Shift Leads, everyone's list,
  expiring within 30 days.*

Managing reminders needs `change_notificationschedule` (QA Manager, Production
Manager, Tenant Admin by default). They are notification schedules, so they also
appear under **Settings** > **Notifications** > **Schedules**.

Separately from reminders, every training record still sends its
**expiring soon** notice (60 and 30 days ahead) and its **expired** notice. See
[Notification Rules](../../admin/setup/notification-rules.md).

## Correcting a record

Edit the record. When the change is to its **outcome, dates, or who or what it
covers** (the competency level, completion or expiry date, trainee, trainer or
training type), the form asks for a **Reason for the correction**, and won't save
without one. The reason is kept beside the field it changed. A change to the notes
alone needs no reason.

Correct the record rather than deleting it and entering a new one: a deleted
record leaves no trace of why the person was or wasn't qualified on a given day.

## An override that shouldn't have been given

An override can't be undone. The step was worked, by that person, on that
authority, and that is what happened. Two things put it right:

- **The work**: if it needs checking, the step's work goes back through QA the
  usual way.
- **The record of it**: on the part's step history, the override line has **Flag
  for QA review**. Flag it with a reason, and it reads *Flagged for QA review* for
  the QA manager's training-override review.

Next time, the right person is assigned, or the person gets their record.
