"""
Remanufacturing Add-on Models

Contains models specific to remanufacturing operations:
- Core: Incoming used unit for remanufacturing
- HarvestedComponent: Component extracted from core during disassembly
- DisassemblyBOMLine: Expected components from disassembling a core type

These models enable tracking of:
- Incoming cores from customers, purchases, or warranty returns
- Components harvested during disassembly
- Core credit management
- Component condition grading and disposition
"""

from django.db import models

from .core import FULFILMENT_MODE_CHOICES, SecureModel, User, Companies


class Core(SecureModel):
    """
    Represents an incoming used unit (core) for remanufacturing.

    Cores are complete units that will be disassembled to harvest usable components.
    Common in automotive (engine blocks, transmissions), aerospace (turbine engines),
    and industrial equipment remanufacturing.

    Lifecycle:
    1. Received - Core arrives and is logged
    2. In Disassembly - Core is being taken apart
    3. Disassembled - All components have been harvested
    4. Scrapped - Core deemed not suitable for disassembly
    """
    CONDITION_GRADE_CHOICES = [
        ('A', 'Grade A - Excellent'),
        ('B', 'Grade B - Good'),
        ('C', 'Grade C - Fair'),
        ('SCRAP', 'Scrap - Not Usable'),
    ]

    SOURCE_TYPE_CHOICES = [
        ('CUSTOMER_RETURN', 'Customer Return'),
        ('PURCHASED', 'Purchased Core'),
        ('WARRANTY', 'Warranty Return'),
        ('TRADE_IN', 'Trade-In'),
    ]

    # Where a torn-down unit goes depends on `fulfilment_mode`:
    #  - repair-and-return: it is the customer's, so it is REBUILT and goes back to them
    #    — never harvested.
    #  - exchange: the customer already has a unit from stock, so this one is the
    #    shop's. It is normally rebuilt TO STOCK (the diesel-reman and rotable-exchange
    #    norm), keeping its identity; or, when its body fails or cores are surplus,
    #    HARVESTED for parts. A planner picks which at release.
    CORE_STATUS_CHOICES = [
        ('RECEIVED', 'Received'),
        ('IN_DISASSEMBLY', 'In Disassembly'),
        ('DISASSEMBLED', 'Disassembled'),
        # Repair-and-return path: rebuilt on the SAME work order the teardown ran on,
        # so the unit keeps one traceable thread from arrival to shipment.
        ('IN_REBUILD', 'In Rebuild'),
        ('REBUILT', 'Rebuilt — ready to return'),
        ('RETURNED', 'Returned to customer'),
        # Exchange path, rebuilt: finished reman stock, ready to go out against the next
        # exchange. Same unit, same core number — identity is kept (decided 2026-09-24).
        ('REBUILT_TO_STOCK', 'Rebuilt to stock'),
        # ...and gone out to a customer against an exchange, on a shipment.
        ('SHIPPED', 'Shipped on exchange'),
        # Work paused while the customer decides on scope beyond what was sold. The
        # conversation happens elsewhere (§3.2); this is where the unit waits for it.
        ('AWAITING_AUTHORISATION', 'Awaiting customer authorisation'),
        ('DECLINED', 'Scope declined — to be returned unrepaired'),
        ('RETURNED_UNREPAIRED', 'Returned unrepaired'),
        # Exchange path, harvested: the usable components became stock and the core is
        # consumed.
        ('HARVESTED', 'Harvested to inventory'),
        ('SCRAPPED', 'Scrapped'),
    ]

    # Dispatch back to the customer. A unit leaves on a CustomerShipment like any part
    # (`part.customer_shipment`, services/mes/shipping) so it has a packing list and CoC;
    # these stamp the return on the core itself, `return_reference` being the shipment
    # number. An exchange unit that ships is not a return, and leaves them blank.
    returned_at = models.DateTimeField(null=True, blank=True)
    returned_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='returned_cores',
    )
    return_reference = models.CharField(
        max_length=100, blank=True,
        help_text="Consignment note, tracking number or whatever the shop can trace it "
                  "by in the system that actually shipped it.",
    )

    # Identification
    core_number = models.CharField(
        max_length=100,
        blank=True,
        help_text="Our handle for this unit (unique per tenant). Auto-generated as "
                  "CORE-YYYY-#### when left blank — every other business identifier "
                  "here is (orders, shipments, approvals, quality reports, "
                  "dispositions, qualifications), and cores arrive in batches where "
                  "hand-typing forty unique numbers is both slow and the obvious place "
                  "for a duplicate to creep in. Still writable, for a shop with its own "
                  "tagging scheme. The CUSTOMER's references live elsewhere: "
                  "`source_reference` for an RMA or PO, `serial_number` for the OEM "
                  "serial.",
    )
    serial_number = models.CharField(
        max_length=100,
        blank=True,
        help_text="Original equipment serial number if available"
    )

    # Type and classification
    core_type = models.ForeignKey(
        'Tracker.PartTypes',
        on_delete=models.PROTECT,
        related_name='cores',
        help_text="Type of unit (e.g., Fuel Injector, Turbocharger)"
    )

    # Receipt info
    received_date = models.DateField()
    received_by = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='received_cores'
    )

    # Source tracking
    customer = models.ForeignKey(
        Companies,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='returned_cores',
        help_text="Customer who returned this core"
    )
    source_type = models.CharField(
        max_length=20,
        choices=SOURCE_TYPE_CHOICES,
        default='CUSTOMER_RETURN'
    )
    source_reference = models.CharField(
        max_length=100,
        blank=True,
        help_text="RMA number, PO number, or other reference"
    )

    # Where the unit is GOING, which `source_type` above does not answer — that records
    # where the core came FROM. A customer return can be either: their own unit to repair
    # and send back, or a core surrendered against an exchange.
    #
    # Choices imported from models/core.py, where `Companies` carries the customer's
    # standing arrangement. One definition, so the arrangement and the core's actual
    # mode can never offer different options.
    fulfilment_mode = models.CharField(
        max_length=20,
        choices=FULFILMENT_MODE_CHOICES,
        default='EXCHANGE',
        help_text="Whether this exact unit goes back to the customer, or they receive "
                  "one from stock. Not the same question as source_type, which records "
                  "where the core came from. Drives three things: whether the rebuilt "
                  "unit must keep this core's identity, whether a scope change needs "
                  "the customer's authorisation before work proceeds, and whether "
                  "components harvested from OTHER cores may be built into it.",
    )
    """How this core is fulfilled. Defaults to EXCHANGE because that is the mode with no
    extra obligations — no quoting gate, no serial continuity, free use of the harvest
    pool — so a shop that never configures it gets the simpler behaviour rather than
    silently acquiring a customer-authorisation requirement it does not have."""

    # Condition assessment
    condition_grade = models.CharField(
        max_length=10,
        choices=CONDITION_GRADE_CHOICES,
        help_text="Overall condition grade assigned at receipt"
    )
    condition_notes = models.TextField(
        blank=True,
        help_text="Detailed notes on condition observed at receipt"
    )

    # Status tracking
    # Repairs approved for THIS unit beyond what its process pre-approves: a lead's
    # approval on an exchange unit, or the customer's recorded yes on their own unit
    # (services/reman/repair_routing). Codes, not ids, so a code that versions keeps
    # its approval. Who approved and how is in condition_notes and the audit log.
    approved_repair_codes = models.JSONField(
        default=list, blank=True,
        help_text="Repair codes approved for this unit that its process doesn't "
                  "pre-approve.",
    )
    # The customer's last answer on an authorisation request, as recorded by
    # record_authorisation: who answered, how, and their reference. A declined unit's
    # "returned as received" note prints them (user decision 2026-10-22).
    authorisation_answered_at = models.DateTimeField(null=True, blank=True)
    authorisation_contact = models.CharField(max_length=200, blank=True)
    authorisation_method = models.CharField(max_length=100, blank=True)
    authorisation_reference = models.CharField(max_length=200, blank=True)
    # The codes that answer approved — what a correction of it takes back (user decision
    # 2026-10-26, Corrections #22). Empty for a decline.
    authorisation_codes = models.JSONField(default=list, blank=True)
    # The codes the authorisation request asked about when it went out: what an
    # "approved" approves — exactly those (user ruling 2026-12-16; reman round 5, 8). A
    # code raised after it went out needs its own ask. Null on a request sent before.
    authorisation_asked_codes = models.JSONField(null=True, blank=True)
    # How many findings of each approved code its approval covered ({code: n}): a later
    # finding of the same code needs its own approval (user ruling 2026-12-17). Null on
    # approvals given before — those cover every finding, as they did.
    approved_findings = models.JSONField(null=True, blank=True)
    # Codes the latest answer approved for any further finding on this unit
    # ("covers later findings"): that answer's only — a correction rewrites it, a reopen
    # doesn't carry it (user ruling 2026-12-17).
    authorisation_covers_later = models.JSONField(default=list, blank=True)
    # The optional repairs THAT answer declined — what a correction of it rewrites. The
    # cumulative list below holds every round's; a correction computed from it erased
    # earlier rounds' declines (user ruling 2026-12-15: keep each answer's declines).
    authorisation_declined_codes = models.JSONField(default=list, blank=True)
    # Optional repairs the customer declined while approving the rest: the unit is
    # rebuilt without them, nobody asks again, and its paperwork lists them. (Declining
    # a required repair declines the unit instead.)
    declined_repair_codes = models.JSONField(
        default=list, blank=True,
        help_text="Optional repair codes the customer declined; the unit is rebuilt "
                  "without them.",
    )
    status = models.CharField(
        max_length=30,
        choices=CORE_STATUS_CHOICES,
        default='RECEIVED'
    )
    disassembly_started_at = models.DateTimeField(null=True, blank=True)
    disassembly_completed_at = models.DateTimeField(null=True, blank=True)
    disassembled_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='disassembled_cores'
    )

    # Core credit management
    core_credit_value = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Credit value to be issued for this core"
    )
    core_credit_issued = models.BooleanField(
        default=False,
        help_text="Whether core credit has been issued to customer"
    )
    core_credit_issued_at = models.DateTimeField(null=True, blank=True)

    # Why a scrapped core was scrapped, structured so engineering can find the patterns
    # (user ruling 2026-12-15, batch 34b). Every core scrap carries a category;
    # NONCONFORMANCE and CONTRACT_DESTRUCTION are set by the service, never chosen.
    SCRAP_REASON_CHOICES = [
        ('DAMAGED_AT_TEARDOWN', 'Damaged at teardown'),
        ('CONDITION_NOT_INSPECTED', 'Condition not covered by inspection'),
        ('HANDLING_OR_STORAGE', 'Handling or storage damage'),
        ('NONCONFORMANCE', 'Nonconformance (scrap disposition)'),
        ('CUSTOMER_INSTRUCTION', 'Customer instruction'),
        ('CONTRACT_DESTRUCTION', 'Destroyed per contract'),
        ('OTHER', 'Other'),
    ]
    scrap_reason_category = models.CharField(
        max_length=30, choices=SCRAP_REASON_CHOICES, blank=True, db_index=True)
    scrap_note = models.TextField(blank=True)
    # The nonconformance whose SCRAP disposition scrapped it (category NONCONFORMANCE).
    scrap_ncr = models.ForeignKey(
        'Tracker.NCR', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='scrapped_cores')

    # The customer gave up a declined unit instead of taking it back: who at the
    # customer said so, their reference, and who recorded it when. Ownership passes to
    # us from then (`returns_to_customer` goes False).
    customer_released_at = models.DateTimeField(null=True, blank=True)
    customer_released_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='released_cores')
    customer_release_contact = models.CharField(max_length=200, blank=True)
    customer_release_reference = models.CharField(max_length=200, blank=True)

    # Destruction under the order's contract (Orders.destroy_unreturned_units): how,
    # when, by whom and who witnessed it — what the certificate of destruction prints.
    # A photo goes on the core's attachments.
    DESTRUCTION_METHOD_CHOICES = [
        ('CRUSHED', 'Crushed'),
        ('CUT', 'Cut'),
        ('DRILLED', 'Drilled'),
        ('OTHER', 'Other'),
    ]
    destruction_method = models.CharField(
        max_length=20, choices=DESTRUCTION_METHOD_CHOICES, blank=True)
    destroyed_on = models.DateField(null=True, blank=True)
    destroyed_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='destroyed_cores')
    destruction_witness = models.CharField(max_length=200, blank=True)

    # The unit itself. A core is a PART; "core" is the role it plays, and this row holds
    # the role. Generic machinery — step execution, scheduling, DWI, quality records —
    # runs on the part. See Documents/CORE_AS_PART_DESIGN.md.
    part = models.OneToOneField(
        'Tracker.Parts',
        on_delete=models.PROTECT,
        related_name='core_role',
        help_text="The part this core is. Its part_status is derived from `status`.",
    )
    # The order the unit was received for, kept once it's rebuilt to stock: stock is on no
    # order (its part leaves it, rebuild_execution.complete_rebuild) until it ships against
    # one, but the order it came in on stays on record.
    received_for_order = models.ForeignKey(
        'Tracker.Orders', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
        help_text="The order the unit came in on, kept after it was rebuilt to stock.")

    # Where the unit is — its work order and its current step — belongs to the part, not
    # the role: read `core.part.work_order` / `core.part.step`, and move a core with
    # `move_core`. There is deliberately no read-through here; one made "where is this
    # core" answerable in two places.

    class Meta:
        verbose_name = 'Core'
        verbose_name_plural = 'Cores'
        ordering = ['-received_date']
        indexes = [
            models.Index(fields=['core_number']),
            models.Index(fields=['status', 'received_date']),
            models.Index(fields=['customer', 'received_date']),
            models.Index(fields=['core_type', 'status']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'core_number'],
                name='core_tenant_number_uniq'
            ),
        ]
        permissions = [
            ('start_disassembly', 'Can start core disassembly'),
            # Closing a teardown by hand, outside its route — an override, with a
            # reason (B4, 2026-10-28). Finishing the route closes it without this.
            ('complete_disassembly', 'Can complete core disassembly'),
            ('scrap_core', 'Can scrap a core'),
            # The unit's decisions, split out of change_core so operators keep routine
            # teardown capture without them (user decision 2026-10-28, B5).
            ('request_core_authorisation', 'Can send a unit for customer authorisation'),
            ('release_core', 'Can release a torn-down unit to its exit'),
            # Undoing a scrap or return made by mistake, with a reason: QA Manager
            # (user ruling 2026-12-01).
            ('reopen_core', 'Can reopen a scrapped or returned core'),
        ]

    def save(self, *args, **kwargs):
        # Auto-fill only; the sequence helper takes a row lock so two clerks receiving
        # at once cannot collide (see utils.sequences.generate_next_sequence). Mirrors
        # Orders.save — this is field auto-fill, not business logic in save().
        if not self.core_number:
            self.core_number = self.generate_core_number(self.tenant)
        super().save(*args, **kwargs)

    @classmethod
    def generate_core_number(cls, tenant=None):
        """Next `CORE-YYYY-####` for this tenant, race-safe."""
        from Tracker.services.core.clock import plant_year
        from Tracker.utils.sequences import generate_next_sequence

        return generate_next_sequence(
            queryset=cls.objects,
            number_field='core_number',
            prefix=f"CORE-{plant_year(tenant)}-",   # the plant's year, not UTC's
            padding=4,
            tenant=tenant,
        )

    def __str__(self):
        return f"Core {self.core_number} ({self.core_type.name})"

    def start_disassembly(self, user):
        """Thin wrapper — delegates to `services.reman.core.start_core_disassembly`."""
        from Tracker.services.reman.core import start_core_disassembly
        return start_core_disassembly(self, user)

    def complete_disassembly(self, user):
        """Thin wrapper — delegates to `services.reman.core.complete_core_disassembly`."""
        from Tracker.services.reman.core import complete_core_disassembly
        return complete_core_disassembly(self, user)

    def scrap(self, reason="", **kwargs):
        """Thin wrapper — delegates to `services.reman.core.scrap_core`."""
        from Tracker.services.reman.core import scrap_core
        return scrap_core(self, reason, **kwargs)

    def issue_credit(self):
        """Thin wrapper — delegates to `services.reman.core.issue_core_credit`."""
        from Tracker.services.reman.core import issue_core_credit
        return issue_core_credit(self)

    # ===== FULFILMENT =====

    @property
    def returns_to_customer(self) -> bool:
        """This exact unit goes back to the customer it came from.

        Expressed once, here, rather than re-derived as `mode == 'REPAIR_RETURN'` at
        each call site: three separate rules key off it (identity, authorisation,
        harvest pooling) and a fourth comparison written slightly differently is how
        they drift apart.
        """
        # Until the customer releases it: then it is ours (batch 34b).
        return self.fulfilment_mode == 'REPAIR_RETURN' and self.customer_released_at is None

    @staticmethod
    def returns_to_customer_q(prefix: str = '') -> models.Q:
        """`returns_to_customer` as a filter, for a queryset of cores or (with `prefix`,
        e.g. 'core_role__') of something that reaches one. Kept beside the property."""
        return models.Q(**{f'{prefix}fulfilment_mode': 'REPAIR_RETURN',
                           f'{prefix}customer_released_at__isnull': True})

    @property
    def customer_release_outcome(self) -> str | None:
        """How a unit its customer released ended, for the core record and accounting's
        core-credit list: "released by customer — harvested / scrapped / destroyed per
        contract", or still to decide. None when the customer didn't release it."""
        if self.customer_released_at is None:
            return None
        if self.status == 'HARVESTED':
            return 'harvested'
        if self.status == 'SCRAPPED':
            # Destroyed when the destruction was recorded, whatever the reason (12/15).
            return ('destroyed per contract' if self.destruction_method
                    else 'scrapped')
        return 'awaiting harvest or scrap'

    @property
    def allows_pooled_harvest(self) -> bool:
        """Whether components harvested from OTHER cores may be built into this one.

        False under repair-and-return: the customer's unit keeps its own parts. True for
        an exchange rebuild, where the harvest is stock like any other and the customer
        receives *a* unit rather than theirs.

        What "its own parts" means exactly — every component, or only the serial-bearing
        one — is a customer-commitment question with real cost at the bench, and is
        deliberately not decided here. This answers the coarse question the kit resolver
        needs; a finer rule can narrow it later without moving the concept.
        """
        return not self.returns_to_customer

    @property
    def scope_needs_customer_approval(self) -> bool:
        """Whether findings that widen the rebuild have to be authorised before work.

        Only when the unit is theirs. On an exchange rebuild the shop owns the unit and
        the cost, so scope is an internal planning decision; on repair-and-return a
        wider scope is a bigger bill for someone who has not agreed to it yet — the
        "over-and-above" process every MRO shop runs.

        Nothing consumes this yet: the quoting gate is the repair-and-return half of the
        loop and is not built. It lives here so the rule has one home when it is.
        """
        return self.returns_to_customer

    @property
    def process(self):
        """The process this core's unit is routing through — its part's work order's."""
        work_order = self.part.work_order if self.part_id else None
        return work_order.process if work_order else None

    # The workflow engine that used to follow here (`_check_cycle_limit`, `_get_edge`,
    # `get_next_step`, `advance_step`) mirrored the one on Parts. A core is a part now,
    # so it routes on `self.part` through `services.mes.parts.advance_part_step`, with
    # the reman-specific pieces as hooks in `services/reman/core_steps.py`.

    @property
    def harvested_component_count(self):
        """Number of components harvested from this core (a voided teardown's are
        archived and not counted)."""
        return self.harvested_components.filter(archived=False).count()

    @property
    def usable_component_count(self):
        """Number of harvested components that are usable (not scrapped)."""
        return self.harvested_components.filter(archived=False, is_scrapped=False).count()

    @property
    def pending_finding_count(self):
        """Components found worse during rebuild and waiting on a lead's decision. The
        unit holds at its check until each is applied or dismissed."""
        return (self.harvested_components.filter(archived=False, is_scrapped=False)
                .exclude(proposed_grade='').count())


class HarvestedComponent(SecureModel):
    """
    Represents a component extracted from a core during disassembly.

    Harvested components go through condition assessment and either:
    - Become inventory items (linked to Parts model) for reuse
    - Get scrapped if not suitable for reuse

    This enables full traceability from finished reman product back to
    the original core the component came from.
    """
    CONDITION_GRADE_CHOICES = [
        ('A', 'Grade A - Excellent'),
        ('B', 'Grade B - Good'),
        ('C', 'Grade C - Fair'),
        ('SCRAP', 'Scrap - Not Usable'),
    ]

    # Source
    core = models.ForeignKey(
        Core,
        on_delete=models.PROTECT,
        related_name='harvested_components'
    )

    # Component type
    component_type = models.ForeignKey(
        'Tracker.PartTypes',
        on_delete=models.PROTECT,
        related_name='harvested_as'
    )

    # Linked part (created when component is accepted into inventory)
    component_part = models.OneToOneField(
        'Tracker.Parts',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='harvested_from',
        help_text="The Parts record created for this component (if accepted)"
    )

    # Harvesting info
    disassembled_at = models.DateTimeField(auto_now_add=True)
    disassembled_by = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='harvested_components'
    )

    # Condition assessment
    condition_grade = models.CharField(
        max_length=10,
        choices=CONDITION_GRADE_CHOICES
    )
    condition_notes = models.TextField(blank=True)

    # Disposition
    is_scrapped = models.BooleanField(default=False)
    # Text: a bench finding's whole note lands here (findings.apply_finding), and a
    # CharField(200) overflowed into a 500 (reman round 4, 5).
    scrap_reason = models.TextField(blank=True)
    scrapped_at = models.DateTimeField(null=True, blank=True)
    scrapped_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='scrapped_components'
    )

    # Position/identification within core (optional)
    position = models.CharField(
        max_length=50,
        blank=True,
        help_text="Position within core (e.g., 'Cyl 1', 'Position A')"
    )
    original_part_number = models.CharField(
        max_length=100,
        blank=True,
        help_text="Original part number if readable"
    )

    # A finding raised after teardown — at the bench during rebuild, say — is a PROPOSAL
    # until a lead applies or dismisses it (`services/reman/findings.py`). The grade
    # drives the slot's resolution and so the rebuild's scope, and scope on a
    # repair-and-return unit is the customer's bill: an operator's observation must not
    # change it on its own. One pending finding per component; the record of what was
    # proposed and decided is kept in `condition_notes` and the audit log.
    proposed_grade = models.CharField(
        max_length=10, choices=CONDITION_GRADE_CHOICES, blank=True,
        help_text="A re-grade raised after teardown, awaiting a lead's decision.",
    )
    proposed_finding = models.TextField(
        blank=True, help_text="What was found, in the operator's words.")
    proposed_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='proposed_component_findings',
    )
    proposed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Harvested Component'
        verbose_name_plural = 'Harvested Components'
        ordering = ['-disassembled_at']
        indexes = [
            models.Index(fields=['core', 'component_type']),
            models.Index(fields=['condition_grade', 'is_scrapped']),
            models.Index(fields=['component_type', 'is_scrapped']),
        ]
        permissions = [
            ('grade_component', 'Can grade a harvested component'),
            ('accept_component', 'Can accept a harvested component to inventory'),
            ('reject_component', 'Can reject a harvested component'),
        ]

    def __str__(self):
        status = " (scrapped)" if self.is_scrapped else ""
        return f"{self.component_type.name} from Core {self.core.core_number}{status}"

    def scrap(self, user, reason=""):
        """Thin wrapper — delegates to `services.reman.harvested_component.scrap_component`."""
        from Tracker.services.reman.harvested_component import scrap_component
        return scrap_component(self, user, reason=reason)

    def accept_to_inventory(self, user, erp_id=None, transfer_life=True):
        """Thin wrapper — delegates to `services.reman.harvested_component.accept_component_to_inventory`."""
        from Tracker.services.reman.harvested_component import accept_component_to_inventory
        return accept_component_to_inventory(
            self, user, erp_id=erp_id, transfer_life=transfer_life
        )

    def _transfer_life_tracking(self, part):
        """
        Transfer applicable life tracking from Core to the new Part.

        Only transfers tracking where the definition applies to the component_type
        (via PartTypeLifeLimit).
        """
        from .life_tracking import LifeTracking, PartTypeLifeLimit

        # Get life tracking records from the Core
        core_tracking = LifeTracking.objects.for_object(self.core)

        # Definitions that apply to this component type: live links to unarchived
        # definitions only, as reman_cycles.reman_definitions reads them — a removed
        # link or a retired definition no longer limits (sibling sweep 12/15, 11).
        applicable_definitions = set(
            PartTypeLifeLimit.objects.filter(
                part_type=self.component_type, archived=False, definition__archived=False,
            ).values_list('definition_id', flat=True)
        )

        for ct in core_tracking:
            # Only transfer if this definition applies to the component type
            if ct.definition_id in applicable_definitions:
                LifeTracking.for_object(
                    part,
                    ct.definition,
                    accumulated=ct.accumulated,
                    reference_date=ct.reference_date,
                    source=LifeTracking.Source.TRANSFERRED,
                )


class DisassemblyBOMLine(SecureModel):
    """
    Defines expected components from disassembling a core type.

    This is a "reverse BOM" - instead of defining what goes INTO a product,
    it defines what we expect to get OUT OF a core during disassembly.

    Used for:
    - Setting expectations for disassembly yield
    - Tracking fallout rates by component type
    - Planning component inventory based on expected core volume
    """

    _is_versioned = True  # engineering judgment — reman yield spec

    # The core type being disassembled
    core_type = models.ForeignKey(
        'Tracker.PartTypes',
        on_delete=models.PROTECT,
        related_name='disassembly_bom_lines',
        help_text="The type of core being disassembled"
    )

    # The component type expected
    component_type = models.ForeignKey(
        'Tracker.PartTypes',
        on_delete=models.PROTECT,
        related_name='harvested_from_bom',
        help_text="The type of component expected from disassembly"
    )

    # Expected quantities
    expected_qty = models.PositiveIntegerField(
        default=1,
        help_text="Number of this component expected per core"
    )
    expected_fallout_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=0,
        help_text="Expected percentage of components that won't be usable (0.10 = 10%)"
    )

    # Notes
    notes = models.TextField(
        blank=True,
        help_text="Special handling instructions or notes"
    )

    # Optional ordered position labels (Reman DWI Q4). When populated, the
    # HarvestedComponentCapture node pre-fills each enumerated row's position
    # from positions[row_index]. List length must match expected_qty when both
    # are set. Empty/null = free-text position input (backward compatible).
    positions = models.JSONField(
        default=list,
        blank=True,
        help_text=(
            "Optional ordered list of position labels (e.g., ['Cyl 1', 'Cyl 2', "
            "'Cyl 3', 'Cyl 4']) of length expected_qty. Pre-fills the capture "
            "node's position field per row. Free-text when empty."
        ),
    )

    # Ordering
    line_number = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = 'Disassembly BOM Line'
        verbose_name_plural = 'Disassembly BOM Lines'
        ordering = ['core_type', 'line_number']
        constraints = [
            models.UniqueConstraint(
                fields=['core_type', 'component_type'],
                condition=models.Q(is_current_version=True),
                name='disassemblybomline_coretype_component_uniq',
            ),
        ]

    def __str__(self):
        return f"{self.core_type.name} yields {self.expected_qty}x {self.component_type.name}"

    @property
    def expected_usable_qty(self):
        """Expected usable quantity after fallout."""
        return self.expected_qty * (1 - float(self.expected_fallout_rate))


# Which slot resolution a repair code answers. Mirrors the resolutions in
# `services/reman/rebuild.py` — defined here because the model stores them, and
# imported there rather than duplicated.
REPAIR_CODE_TRIGGER_CHOICES = [
    ('RECONDITION', 'When the recovered component needs work before it goes back'),
    ('REPLACE_POOL', 'When the slot is filled from recovered stock'),
    ('REPLACE_BUY', 'When the slot is filled by a purchase'),
    ('REUSE', 'When the recovered component goes back as-is'),
    ('ALWAYS', 'Always — part of the base scope, whatever the finding'),
    # Raised only by a preset that names it. This is what distinguishes one sold
    # rebuild level from another: "Full overhaul" includes codes "Standard rebuild"
    # does not, and no finding raises them on its own.
    ('PRESET', 'Only when a rebuild level includes it'),
]


class RepairCode(SecureModel):
    """Operations a finding adds to a rebuild.

    A repair code is raised by a SLOT RESOLUTION: "recondition the nozzle" and
    "replace the nozzle" resolve the same slot, but one is work and the other is a
    part. Scope and kit are therefore one decision rather than two passes.

    Where the work happens is a Repair node carrying the code (`Steps.repair_code`),
    branching off the check that finds the need and rejoining the main line
    (services/reman/repair_routing). Codes compose: a core with a worn nozzle and a
    scored valve takes both branches, which is why this is a table of codes rather
    than a set of authored end-to-end routes — N findings would otherwise need 2^N.
    """

    _is_versioned = True  # engineering judgment — what work a finding implies

    code = models.CharField(
        max_length=30,
        help_text="Short identifier the shop uses, e.g. NZL-RECON.",
    )
    name = models.CharField(
        max_length=200,
        help_text="What this code does, in the words the bench would use.",
    )
    component_type = models.ForeignKey(
        'Tracker.PartTypes',
        null=True, blank=True,
        on_delete=models.CASCADE,
        related_name='repair_codes',
        help_text="The component this code applies to. Blank means it applies "
                  "whatever the component — for whole-unit work like final test.",
    )
    trigger = models.CharField(
        max_length=20,
        choices=REPAIR_CODE_TRIGGER_CHOICES,
        default='RECONDITION',
        help_text="Which finding raises this code. ALWAYS means it is part of the "
                  "base scope and is not raised by a finding at all.",
    )
    # Where the work is done is the Repair node carrying this code
    # (`Steps.repair_code`), not a list on the code: see services/reman/repair_routing.
    notes = models.TextField(blank=True)
    # The shop's call, per code: can a customer decline this repair and still have the
    # unit rebuilt? Required (the default, the safe choice) means declining it declines
    # the unit; optional means the unit carries on without it and its paperwork says so.
    required = models.BooleanField(
        default=True,
        help_text="Required for the rebuild: a customer who declines it has the unit "
                  "returned unrepaired. Untick for a repair the unit can ship without.",
    )

    class Meta:
        verbose_name = 'Repair Code'
        verbose_name_plural = 'Repair Codes'
        ordering = ['code']
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'code'],
                condition=models.Q(is_current_version=True),
                name='repaircode_tenant_code_uniq',
            ),
        ]

    def __str__(self):
        return f"{self.code} — {self.name}"


class RebuildScopePreset(SecureModel):
    """A named starting scope for rebuilding a core type.

    The ENTRY scope in the two-layer model (§3.3): what was quoted and sold, before
    anything was found. An engine shop sells "performance restoration"; findings
    then extend it. A shop with three rebuild levels authors three presets and never
    opens the code table; a shop with a dozen uses the same mechanism and lets
    findings do the rest.

    Deliberately a set of CODES rather than a set of steps, so a tier is a
    pre-composed selection of the same primitive rather than a second kind of thing.
    """

    _is_versioned = True  # engineering judgment — what a named rebuild level includes

    core_type = models.ForeignKey(
        'Tracker.PartTypes',
        on_delete=models.CASCADE,
        related_name='rebuild_scope_presets',
        help_text="The core type this preset applies to.",
    )
    name = models.CharField(
        max_length=100,
        help_text="What the shop sells this as, e.g. 'Standard rebuild'.",
    )
    is_default = models.BooleanField(
        default=False,
        help_text="Proposed automatically when a rebuild is planned for this core "
                  "type. At most one per core type.",
    )
    codes = models.ManyToManyField(
        RepairCode,
        blank=True,
        related_name='presets',
        help_text="The codes this level includes before any finding is applied.",
    )
    notes = models.TextField(blank=True)

    class Meta:
        verbose_name = 'Rebuild Scope Preset'
        verbose_name_plural = 'Rebuild Scope Presets'
        ordering = ['core_type', 'name']
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'core_type', 'name'],
                condition=models.Q(is_current_version=True),
                name='rebuildscopepreset_tenant_coretype_name_uniq',
            ),
            # One default per core type. Partial index rather than validation, so two
            # concurrent writers cannot both win — the same reason the versioning
            # constraints above are DB-level.
            models.UniqueConstraint(
                fields=['tenant', 'core_type'],
                condition=models.Q(is_default=True, is_current_version=True),
                name='rebuildscopepreset_one_default_per_coretype',
            ),
        ]

    def __str__(self):
        return f"{self.core_type.name}: {self.name}"


# How a rebuild slot gets filled. Lives here because `RebuildSlotOverride` stores it;
# `services/reman/rebuild.py` imports these rather than keeping a second copy, which is
# how the two would otherwise drift.
SLOT_RESOLUTION_CHOICES = [
    ('REUSE', 'Reuse as-is — the recovered component is serviceable'),
    ('RECONDITION', 'Recondition — work it before it goes back'),
    ('REPLACE_POOL', 'Replace from recovered stock'),
    ('REPLACE_BUY', 'Replace with a purchase'),
]


class RebuildSlotOverride(SecureModel):
    """A planner's decision that differs from the proposed one.

    Stores the DEVIATION, not the slot. The proposal is derived from findings and is
    cheap to recompute, so persisting every slot would mean storing thirty rows a unit
    that mostly agree with the computation — a guess written down as though it were a
    record. What is worth keeping is where a person disagreed, and why.

    `reason` is required for that reason: an override with no reason is indistinguishable
    from a misclick six months later, and this is the row an auditor reads when asking
    why a unit was built the way it was.
    """

    core = models.ForeignKey(
        Core,
        on_delete=models.CASCADE,
        related_name='slot_overrides',
        help_text="The core whose rebuild plan this overrides.",
    )
    bom_line = models.ForeignKey(
        'Tracker.BOMLine',
        on_delete=models.CASCADE,
        related_name='rebuild_slot_overrides',
        help_text="The assembly BOM line the slot came from.",
    )
    position = models.CharField(
        max_length=50,
        blank=True,
        help_text="Which slot on that line — blank for an unpositioned one. Blank rather "
                  "than null on purpose: a unique constraint over a nullable column stops "
                  "preventing anything in Postgres.",
    )
    # Which unpositioned slot of the line (1..N), 0 for a positioned one: the N slots of
    # a quantity-N line with no positions shared (line, blank) and one override rewrote
    # them all (reman hunt round 2, 4).
    slot = models.PositiveSmallIntegerField(
        default=0,
        help_text="Which unpositioned slot of the line (1..N); 0 for a positioned slot.",
    )
    resolution = models.CharField(
        max_length=20,
        choices=SLOT_RESOLUTION_CHOICES,
        help_text="What the planner decided instead.",
    )
    reason = models.TextField(
        help_text="Why the proposal was wrong. Required — an override without one cannot "
                  "be told from a misclick later, and this is the row that answers why a "
                  "unit was built the way it was.",
    )
    overridden_by = models.ForeignKey(
        User,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='rebuild_slot_overrides',
    )

    class Meta:
        verbose_name = 'Rebuild Slot Override'
        verbose_name_plural = 'Rebuild Slot Overrides'
        ordering = ['core', 'bom_line', 'position', 'slot']
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'core', 'bom_line', 'position', 'slot'],
                name='rebuildslotoverride_one_per_slot',
            ),
        ]

    def __str__(self):
        where = self.position or f'unpositioned #{self.slot}'
        return f"{self.core.core_number} {where}: {self.resolution}"
