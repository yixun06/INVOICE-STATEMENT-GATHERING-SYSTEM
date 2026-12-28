"""Shopee MY tracking evidence, read alongside the established Full Order parser."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from itertools import combinations
from hashlib import sha256
from io import BytesIO
import json
import warnings

from openpyxl import load_workbook
from openpyxl.styles.numbers import is_datetime

from src.invoice_app.parsers.shopee_full_order_parser import (
    FULL_ORDER_SHEET, ParsedShopeeFullOrder, _find_header, _normalize_header,
    _worksheet_rows,
)
from src.invoice_app.repositories.shopee_full_order_current_repository import shipment_stage
from src.invoice_app.services.shopee_full_order_adapter import FullOrderCurrentItem

MARKET = "shopee_my"
DECLARED_QUANTITY_HEADER = "No of product in order"

EVENT_HEADERS = {
    "order_paid_at": "Order Paid Time",
    "shipped_at": "Ship Time",
    "delivered_at": "Domestic Delivered Date",
    "completed_at": "Order Complete Time",
    "cancelled_at": "Cancel Completed Date",
}
STAGE_EVENT = {1: "shipped_at", 2: "delivered_at", 3: "completed_at", 4: "completed_at"}


def canonical_status(value: str) -> str:
    normalized = " ".join(value.casefold().split())
    if stage := shipment_stage(value):
        return {1: "SHIPPED", 2: "DELIVERED", 3: "ORDER_RECEIVED", 4: "COMPLETED"}[stage]
    return {
        "to ship": "TO_SHIP", "unpaid": "UNPAID", "to pay": "UNPAID",
        "cancel": "CANCELLED", "cancelled": "CANCELLED", "canceled": "CANCELLED",
    }.get(normalized, "UNKNOWN")


STAGE = {"UNPAID": -1, "TO_SHIP": 0, "SHIPPED": 1, "DELIVERED": 2,
         "ORDER_RECEIVED": 3, "COMPLETED": 4}
PENDING_STATUSES = frozenset({"UNPAID", "TO_SHIP"})


@dataclass(frozen=True)
class OrderEvidence:
    events: dict[str, date | datetime | None]
    source_rows: tuple[int, ...] = ()
    issue: str | None = None
    quantity_issue: str | None = None
    declared_quantity: int | None = None


@dataclass(frozen=True)
class ObservationDecision:
    status: str
    reason: str | None = None
    recoverable: bool = False
    blocks_current: bool = False


def _review(reason, *, recoverable=False, blocks_current=True):
    return ObservationDecision("REVIEW", reason, recoverable, blocks_current)


def _event_time(cell) -> date | datetime | None:
    value = cell.value if cell is not None else None
    if value is None or (isinstance(value, str) and value.strip() in {"", "-"}):
        return None
    if isinstance(value, datetime) and value.tzinfo is None:
        if is_datetime(cell.number_format or "") == "date":
            return value.date()
        return value
    if type(value) is date:
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            return date.fromisoformat(text)
        except ValueError:
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is None:
                return parsed
    raise ValueError("Unsupported workbook timestamp")


def _at_common_precision(first, second):
    if type(first) is date or type(second) is date:
        return tuple(value.date() if isinstance(value, datetime) else value
                     for value in (first, second))
    return first, second


def event_matches(first, second):
    if first is None or second is None:
        return first is second
    left, right = _at_common_precision(first, second)
    return left == right


def _before(first, second):
    left, right = _at_common_precision(first, second)
    return left < right


def recorded_event(observation, field):
    date_only = observation["evidence_metadata"].get("date_only", {}).get(field)
    return date.fromisoformat(date_only) if date_only else observation[field]


def _consistent_event(cells):
    values = {_event_time(cell) for cell in cells}
    if len(values) == 1:
        return values.pop()
    precise = [value for value in values if isinstance(value, datetime)]
    if None not in values and len(precise) == 1 and all(
        event_matches(precise[0], value) for value in values
    ):
        return precise[0]
    raise ValueError("Inconsistent event precision or value")


def _declared_order_quantity(values, order_rows):
    # Only the order's declared quantity can corroborate repeated product lines.
    item_facts = {
        (row.parent_sku, row.seller_sku, row.product_name, row.variation,
         row.quantity, row.product_subtotal, row.return_refund_status)
        for row in order_rows
    }
    present = [value for value in values if value is not None and str(value).strip() not in {"", "-"}]
    if not present:
        if len(item_facts) < len(order_rows):
            return None, "Repeated item lines require a verified No of product in order."
        return None, None
    quantities = set()
    for value in present:
        try:
            qty = Decimal(str(value).strip())
            if not qty.is_finite() or not 0 < qty <= 9_223_372_036_854_775_807 or qty != qty.to_integral_value():
                raise InvalidOperation
        except InvalidOperation:
            return None, "No of product in order must be a finite positive whole number."
        quantities.add(int(qty))
    if len(quantities) != 1 or len(present) != len(order_rows):
        return None, "No of product in order is inconsistent or missing across the order's rows."
    declared = quantities.pop()
    actual = sum(row.quantity for row in order_rows)
    if actual != declared:
        return declared, f"Order line quantity totals {actual} but No of product in order declares {declared}."
    return declared, None


def read_order_evidence(source: bytes, parsed: ParsedShopeeFullOrder) -> dict[str, OrderEvidence]:
    by_id = defaultdict(list)
    for row in parsed.rows:
        by_id[row.order_id].append(row)
    with BytesIO(source) as buffer:
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="Workbook contains no default style.*", category=UserWarning)
            workbook = load_workbook(buffer, read_only=True, data_only=True, keep_links=False)
        try:
            worksheet = workbook[FULL_ORDER_SHEET]
            cells = list(worksheet.iter_rows())
            header = _find_header([tuple(cell.value for cell in row) for row in cells])
            if header is None:
                # Reuse the Full Order parser's dimension fallback before reading formats.
                rows, _ = _worksheet_rows(source, worksheet)
                header = _find_header(rows)
                cells = list(worksheet.iter_rows())
        finally:
            workbook.close()
    header_row, _ = header
    labels = [_normalize_header(cell.value) for cell in cells[header_row]]
    positions = {label: index for index, label in enumerate(labels)}
    repeated_quantity_header = labels.count(_normalize_header(DECLARED_QUANTITY_HEADER)) > 1

    def cell_at(row_number, label):
        index = positions.get(_normalize_header(label))
        row = cells[row_number - 1]
        return row[index] if index is not None and index < len(row) else None

    result = {}
    for order_id, order_rows in by_id.items():
        row_numbers = tuple(row.source_row_number for row in order_rows)
        events = {}
        issues = []
        for field, label in EVENT_HEADERS.items():
            event_cells = [cell_at(number, label) for number in row_numbers]
            try:
                events[field] = _consistent_event(event_cells)
            except ValueError as error:
                events[field] = None
                prefix = "Inconsistent" if str(error).startswith("Inconsistent") else "Invalid"
                issues.append(f"{prefix} {label} across item lines")
        timeline = [events[name] for name in ("order_paid_at", "shipped_at", "delivered_at", "completed_at")
                    if events[name] is not None]
        if any(_before(second, first) for first, second in combinations(timeline, 2)):
            issues.append("Shipment and payment event times are out of sequence")
        creation = _event_time(cell_at(row_numbers[0], "Order Creation Date"))
        if creation and any(_before(value, creation) for value in events.values() if value is not None):
            issues.append("Event time precedes order creation")
        paid, cancelled = events["order_paid_at"], events["cancelled_at"]
        if paid and cancelled and _before(cancelled, paid):
            issues.append("Cancellation precedes order payment")
        if repeated_quantity_header:
            declared, quantity_issue = None, "The workbook has multiple No of product in order columns."
        else:
            quantity_cells = [cell_at(number, DECLARED_QUANTITY_HEADER) for number in row_numbers]
            declared, quantity_issue = _declared_order_quantity(
                [cell.value if cell is not None else None for cell in quantity_cells], order_rows,
            )
        result[order_id] = OrderEvidence(events, row_numbers, ". ".join(issues) or None,
                                         quantity_issue, declared)
    return result


def refund_signals(items: tuple[FullOrderCurrentItem, ...]) -> list[str]:
    return sorted({item.return_refund_status.strip() for item in items
                   if item.return_refund_status and item.return_refund_status.strip() not in {"", "-"}})


def item_facts_digest(items: tuple[FullOrderCurrentItem, ...]) -> str:
    """Match quantities, amounts and source product identity independent of row order."""
    facts = sorted((item.source_parent_sku, item.source_seller_sku, item.product_name,
                    item.variation, item.quantity, format(item.product_subtotal, ".2f"))
                   for item in items)
    return sha256(json.dumps(facts, ensure_ascii=False).encode()).hexdigest()


def observation_decision(current, status, evidence, facts, refunds):
    stage = STAGE.get(status)
    events = evidence.events
    prior_stage = STAGE.get(current["canonical_status"]) if current else None
    if evidence.quantity_issue:
        return _review(evidence.quantity_issue, recoverable=True)
    if current and current["canonical_status"] == "CANCELLED":
        if stage is not None and stage <= 0:
            return ObservationDecision("STALE", "Order already has a cancellation")
        if stage is not None and stage > 0:
            return _review("Shipment conflicts with a terminal cancellation")
    if prior_stage is not None and stage is not None and stage < prior_stage:
        if stage <= 0 or (
            events["shipped_at"] and event_matches(events["shipped_at"], recorded_event(current, "shipped_at"))
            and facts == current["item_facts_sha256"] and not refunds and not evidence.issue
        ):
            return ObservationDecision("STALE", "Order already has a later lifecycle status")
        return _review("An earlier shipment status has conflicting evidence")
    if evidence.issue or status == "UNKNOWN":
        return _review(evidence.issue or "Unrecognized order status", recoverable=True)

    required = {
        "TO_SHIP": "order_paid_at", "CANCELLED": "cancelled_at",
    }.get(status, STAGE_EVENT.get(stage))
    if required and not events[required]:
        return _review(f"Missing {EVENT_HEADERS[required]}", recoverable=True)
    if (stage or 0) > 0 and not events["shipped_at"]:
        return _review("Missing Ship Time", recoverable=True)

    cancelled = events["cancelled_at"]
    paid = events["order_paid_at"] or (recorded_event(current, "order_paid_at") if current else None)
    if status == "CANCELLED" and paid and _before(cancelled, paid):
        return _review("Cancellation precedes order payment", recoverable=True)
    if (
        (stage is not None and stage <= 0 and (
            events["shipped_at"] or events["delivered_at"] or events["completed_at"]
            or cancelled or (status == "UNPAID" and events["order_paid_at"])
        ))
        or ((stage or 0) > 0 and cancelled)
        or (stage == 1 and events["delivered_at"])
        or (stage in (1, 2) and events["completed_at"])
        or (status == "CANCELLED" and (events["delivered_at"] or events["completed_at"]))
    ):
        return _review("Lifecycle status conflicts with the observed events", recoverable=True)

    # A verified post-shipment cancellation updates status only; immutable
    # shipped item facts and the original observation remain. POS still needs
    # manual review (including if an older export has already been generated).
    if status == "CANCELLED" and (events["shipped_at"] or (prior_stage or 0) > 0):
        if not current or not (prior_stage or 0) > 0 or facts != current["item_facts_sha256"]:
            return _review("Cancellation after shipment requires POS review: locked item facts or prior shipment differ")
        prior_shipped = recorded_event(current, "shipped_at")
        if any(value and _before(cancelled, value) for value in (prior_shipped, events["shipped_at"])):
            return _review("Cancellation after shipment requires POS review: cancellation precedes shipment")
        if any(value and (previous := recorded_event(current, name)) and not event_matches(value, previous)
               for name, value in events.items()):
            return _review("Cancellation after shipment requires POS review: conflicting event evidence")
        return _review("Cancellation after shipment requires POS review", blocks_current=False)

    # Keep the existing Current import rules for valid refund evidence. It is
    # still a POS hold and cannot clear itself on a later workbook.
    if refunds:
        return _review("Return or refund evidence requires POS review", blocks_current=False)
    if current:
        if facts != current["item_facts_sha256"]:
            if (prior_stage or 0) > 0:
                return _review("Shipped product, quantity or amount differs")
            if (status == current["canonical_status"] and required
                and event_matches(events[required], recorded_event(current, required))):
                return _review("Product, quantity or amount differs for the same lifecycle event")
        for name, value in events.items():
            previous = recorded_event(current, name)
            if value and previous and not event_matches(value, previous):
                return _review(f"{EVENT_HEADERS[name]} differs from prior evidence")
    return ObservationDecision("ACCEPTED")
