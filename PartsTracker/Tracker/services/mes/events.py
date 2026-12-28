"""MES notification event registrations.

Imported by TrackerConfig.ready() so registration runs at startup.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from Tracker.services.core.notifications import EventType, register_event


# =============================================================================
# workorder.held — fired from scan_work_order_holds_and_overdue beat task
# =============================================================================

@dataclass(frozen=True)
class WorkOrderHeldPayload:
    """Payload for `workorder.held`. Replaces the legacy WORK_ORDER_HELD_TOO_LONG
    event_type. Tenant rules can route on work_order_id / reason via CEL."""

    id: str                          # WorkOrder id; correlation id source
    tenant_id: str
    work_order_id: str
    work_order_number: str
    hold_id: str
    reason: str
    placed_at: datetime | None
    hours_open: float | None

    @classmethod
    def sample(cls) -> 'WorkOrderHeldPayload':
        return cls(
            id='00000000-0000-0000-0000-000000000007',
            tenant_id='00000000-0000-0000-0000-000000000000',
            work_order_id='00000000-0000-0000-0000-000000000007',
            work_order_number='WO-2026-0007',
            hold_id='00000000-0000-0000-0000-000000000077',
            reason='Awaiting material',
            placed_at=datetime(2026, 5, 1, 8, 0),
            hours_open=72.5,
        )


register_event(EventType(
    code='workorder.held',
    source_model='Tracker.WorkOrder',
    label='Work Order Held Too Long',
    domain='Orders',
    payload_schema=WorkOrderHeldPayload,
    default_channels=['in_app', 'email'],
    default_recipient_groups=['Production Manager'],
    default_on=False,
    transactional=False,
    description='A work order has been on hold past the configured threshold.',
    external_routable=False,
))


# =============================================================================
# workorder.overdue — fired from scan_work_order_holds_and_overdue beat task
# =============================================================================

@dataclass(frozen=True)
class WorkOrderOverduePayload:
    """Payload for `workorder.overdue`. Replaces the legacy WORK_ORDER_OVERDUE
    event_type."""

    id: str                          # WorkOrder id; correlation id source
    tenant_id: str
    work_order_id: str
    work_order_number: str
    expected_completion: str | None  # ISO date string

    @classmethod
    def sample(cls) -> 'WorkOrderOverduePayload':
        return cls(
            id='00000000-0000-0000-0000-000000000007',
            tenant_id='00000000-0000-0000-0000-000000000000',
            work_order_id='00000000-0000-0000-0000-000000000007',
            work_order_number='WO-2026-0007',
            expected_completion='2026-05-10',
        )


register_event(EventType(
    code='workorder.overdue',
    source_model='Tracker.WorkOrder',
    label='Work Order Overdue',
    domain='Orders',
    payload_schema=WorkOrderOverduePayload,
    default_channels=['in_app', 'email'],
    default_recipient_groups=['Production Manager'],
    default_on=True,
    transactional=False,
    description='A work order is past its expected completion date.',
    external_routable=False,
))


# =============================================================================
# order.shipped — outbound ASN-style notification to customer contacts
# =============================================================================

@dataclass(frozen=True)
class OrderShippedPayload:
    """Payload for `order.shipped`. `customer_id` enables customer-scope
    rule matching for outbound ASN notifications."""

    id: str                          # Order id; correlation id source
    tenant_id: str
    order_number: str
    customer_id: str | None          # nullable — internal orders may not have a customer
    customer_name: str
    shipped_at: datetime
    carrier: str
    tracking_number: str
    expected_delivery: str | None    # ISO date string

    @classmethod
    def sample(cls) -> 'OrderShippedPayload':
        return cls(
            id='00000000-0000-0000-0000-000000000009',
            tenant_id='00000000-0000-0000-0000-000000000000',
            order_number='ORD-2026-0009',
            customer_id='00000000-0000-0000-0000-000000000abc',
            customer_name='Acme Aero',
            shipped_at=datetime(2026, 5, 12, 14, 30),
            carrier='UPS',
            tracking_number='1Z999AA10123456784',
            expected_delivery='2026-05-15',
        )


register_event(EventType(
    code='order.shipped',
    source_model='Tracker.Orders',
    label='Order Shipped',
    domain='Orders',
    payload_schema=OrderShippedPayload,
    default_channels=['email'],
    default_recipient_groups=[],
    default_on=False,
    transactional=True,
    description='Shipment dispatched. Customer-scoped rules can route to ExternalContacts.',
    external_routable=True,
))


# =============================================================================
# shift_note.published — fired when a lead publishes a floor handoff note.
# Recipients are the note's audience (resolved at publish time), routed via
# `recipient_strategy='from_payload'` reading `recipient_user_ids`.
# =============================================================================


@dataclass(frozen=True)
class ShiftNotePublishedPayload:
    """Payload for `shift_note.published`. `recipient_user_ids` carries the
    note's resolved audience for from_payload routing."""

    id: str                              # ShiftNote id (source GFK / correlation)
    tenant_id: str
    author_name: str
    body_preview: str
    work_order_erp_id: str
    priority: str                        # 'NORMAL' / 'HIGH'
    recipient_user_ids: list[int]

    @classmethod
    def sample(cls) -> 'ShiftNotePublishedPayload':
        return cls(
            id='00000000-0000-0000-0000-0000000000f1',
            tenant_id='00000000-0000-0000-0000-000000000000',
            author_name='Luis Ramirez (Shift Lead)',
            body_preview='Prioritize WO-2024-0042 before lunch - customer pickup at 2pm.',
            work_order_erp_id='WO-2024-0042',
            priority='HIGH',
            recipient_user_ids=[42],
        )


register_event(EventType(
    code='shift_note.published',
    source_model='Tracker.ShiftNote',
    label='Shift Note Published',
    domain='Production',
    payload_schema=ShiftNotePublishedPayload,
    default_channels=['in_app'],
    default_recipient_groups=[],          # routing is per-note via payload.recipient_user_ids
    default_on=True,
    transactional=True,
    description=(
        'A lead published a shift-handoff note. Recipients are the note\'s '
        'audience, routed via payload.recipient_user_ids.'
    ),
    external_routable=False,
))


# =============================================================================
# tool_life.warning — a tool reached its soft life limit (services/life_tracking/
# tool_life.py). Its owners plan the refurbishment before the hard limit stops work.
# =============================================================================

@dataclass(frozen=True)
class ToolLifeWarningPayload:
    """Payload for `tool_life.warning`."""

    id: str                       # LifeTracking id; correlation id source
    tenant_id: str
    equipment_id: str
    equipment_name: str
    limit_name: str
    current: str
    soft_limit: str
    hard_limit: str

    @classmethod
    def sample(cls) -> 'ToolLifeWarningPayload':
        return cls(
            id='00000000-0000-0000-0000-0000000000a1',
            tenant_id='00000000-0000-0000-0000-000000000000',
            equipment_id='00000000-0000-0000-0000-0000000000a2',
            equipment_name='Nozzle press die #2',
            limit_name='Die strokes',
            current='45000',
            soft_limit='45000',
            hard_limit='50000',
        )


register_event(EventType(
    code='tool_life.warning',
    source_model='Tracker.LifeTracking',
    label='Tool Near Its Life Limit',
    domain='Production',
    payload_schema=ToolLifeWarningPayload,
    default_channels=['in_app'],
    default_recipient_groups=['Production Manager', 'Engineering'],
    default_on=True,
    transactional=False,
    description='A tool or fixture reached its soft life limit: plan its refurbishment '
                'before the hard limit stops the work that needs it.',
    external_routable=False,
))


# =============================================================================
# start.refused — the andon (user decision 2026-11-11). A start gate nobody on the
# floor can override refused a start: whoever clears it is called. Routed per gate
# by the starter rules (one per gate code). Emitted outside the refused request's
# transaction (services/mes/andon.py), de-duplicated per part and gate per hour.
# =============================================================================

@dataclass(frozen=True)
class StartRefusedPayload:
    """Payload for `start.refused`."""

    id: str                       # "<part or step>:<gate>" — correlation id source
    tenant_id: str
    gate: str                     # services.mes.gates.GateCode value — rules route on it
    waiting_on: str               # what the floor waits for, in words
    message: str
    part_id: str | None
    part_number: str
    step_id: str | None
    step_name: str
    work_order_id: str | None
    work_order_number: str
    # '' or why, where one gate has two ('calibration') — rules route on it. Defaulted:
    # a call queued in the older shape (no cause) must still deliver.
    cause: str = ''

    @classmethod
    def sample(cls) -> 'StartRefusedPayload':
        return cls(
            id='00000000-0000-0000-0000-0000000000b1:work_order_not_workable',
            tenant_id='00000000-0000-0000-0000-000000000000',
            gate='work_order_not_workable',
            waiting_on="the work order's hold to clear",
            cause='',
            message='WO-2026-0007 is on hold (Material) — clear the hold before starting work.',
            part_id='00000000-0000-0000-0000-0000000000b1',
            part_number='WO-2026-0007-001',
            step_id='00000000-0000-0000-0000-000000000003',
            step_name='Bore',
            work_order_id='00000000-0000-0000-0000-000000000007',
            work_order_number='WO-2026-0007',
        )


register_event(EventType(
    code='start.refused',
    label='Work Refused at Start',
    domain='Production',
    payload_schema=StartRefusedPayload,
    default_channels=['in_app'],
    default_recipient_groups=[],       # routed per gate by the starter rules
    default_on=True,
    transactional=False,
    description='A start was refused by a gate nobody on the floor can clear (a hold, a '
                'machine down, a life limit…): a machine and operator may be idle until '
                'whoever clears it acts.',
    external_routable=False,
))
