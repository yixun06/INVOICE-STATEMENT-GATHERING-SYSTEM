"""Concrete mutable-current Google Sheets repository for Shopee Full Order."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
import re
from typing import Any, Mapping, Sequence

from src.invoice_app.repositories.google_sheets_historical_invoice_repository import (
    GoogleSheetsHistoricalInvoiceGateway,
    HistoricalInvoiceStorageError,
)
from src.invoice_app.services.application_commit_lock import (
    APPLICATION_COMMIT_LOCK,
    ApplicationCommitLock,
)
from src.invoice_app.services.market_context import MarketKey
from src.invoice_app.services.resolve_sku import ResolveSkuParseStatus, parse_resolve_sku
from src.invoice_app.services.shopee_full_order_adapter import (
    FullOrderCurrentBatch,
    FullOrderCurrentItem,
    FullOrderCurrentOrder,
    full_order_snapshot_hash,
)
from src.invoice_app.services.uat2_persistence_schema import (
    SHOPEE_FULL_ORDER_CURRENT_ITEMS_HEADERS,
    SHOPEE_FULL_ORDER_CURRENT_ITEMS_TAB,
    SHOPEE_FULL_ORDER_CURRENT_ORDERS_HEADERS,
    SHOPEE_FULL_ORDER_CURRENT_ORDERS_TAB,
)


class FullOrderSyncStatus(str, Enum):
    NEW = "NEW"
    UPDATED = "UPDATED"
    STATUS_ONLY = "STATUS_ONLY"
    UNCHANGED = "UNCHANGED"
    CONFLICT = "CONFLICT"
    RETAINED = "RETAINED"


@dataclass(frozen=True)
class FullOrderSyncDecision:
    market: str
    order_id: str
    status: FullOrderSyncStatus
    current_status: str = ""
    incoming_status: str = ""
    review_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class FullOrderSyncResult:
    decisions: tuple[FullOrderSyncDecision, ...]

    @property
    def new_count(self) -> int:
        return sum(item.status is FullOrderSyncStatus.NEW for item in self.decisions)

    @property
    def updated_count(self) -> int:
        return sum(item.status is FullOrderSyncStatus.UPDATED for item in self.decisions)

    @property
    def status_only_count(self) -> int:
        return sum(item.status is FullOrderSyncStatus.STATUS_ONLY for item in self.decisions)

    @property
    def unchanged_count(self) -> int:
        return sum(item.status is FullOrderSyncStatus.UNCHANGED for item in self.decisions)

    @property
    def conflicts(self) -> tuple[FullOrderSyncDecision, ...]:
        return tuple(item for item in self.decisions if item.review_reasons)

    @property
    def has_writes(self) -> bool:
        return bool(self.new_count or self.updated_count or self.status_only_count)

    @property
    def retained_count(self) -> int:
        """Orders deliberately left untouched by a historical missing-only sync."""

        return sum(item.status is FullOrderSyncStatus.RETAINED for item in self.decisions)


@dataclass(frozen=True)
class FullOrderCurrentSnapshot:
    orders: tuple[FullOrderCurrentOrder, ...]
    items: tuple[FullOrderCurrentItem, ...]

    def items_by_identity(self) -> dict[tuple[str, str], tuple[FullOrderCurrentItem, ...]]:
        grouped: dict[tuple[str, str], list[FullOrderCurrentItem]] = {}
        for item in self.items:
            grouped.setdefault((item.market, item.order_id), []).append(item)
        return {
            identity: tuple(sorted(values, key=lambda value: value.item_index))
            for identity, values in grouped.items()
        }


class ShopeeFullOrderCurrentRepository:
    """Synchronize market-scoped snapshots with shipment protection."""

    def __init__(
        self,
        *,
        spreadsheet_id: str,
        gateway: GoogleSheetsHistoricalInvoiceGateway,
        commit_lock: ApplicationCommitLock = APPLICATION_COMMIT_LOCK,
    ) -> None:
        if not spreadsheet_id.strip():
            raise ValueError("spreadsheet_id must not be blank.")
        self._spreadsheet_id = spreadsheet_id.strip()
        self._gateway = gateway
        self._commit_lock = commit_lock

    def read_snapshot(self) -> FullOrderCurrentSnapshot:
        tabs = self._gateway.read_tabs(
            self._spreadsheet_id,
            (
                SHOPEE_FULL_ORDER_CURRENT_ORDERS_TAB,
                SHOPEE_FULL_ORDER_CURRENT_ITEMS_TAB,
            ),
        )
        return deserialize_full_order_current_snapshot(tabs)

    def classify(self, batch: FullOrderCurrentBatch) -> FullOrderSyncResult:
        return _classify(batch, self.read_snapshot())

    def sync(self, batch: FullOrderCurrentBatch) -> FullOrderSyncResult:
        if not batch.syncable:
            raise HistoricalInvoiceStorageError(
                "Shopee Full Order current sync is blocked by validation or Product Master issues."
            )
        with self._commit_lock.acquire():
            before = self.read_snapshot()
            result, expected = _plan_sync(batch, before)
            if not result.has_writes:
                return result
            sheet_ids = self._gateway.read_sheet_ids(
                self._spreadsheet_id,
                (
                    SHOPEE_FULL_ORDER_CURRENT_ORDERS_TAB,
                    SHOPEE_FULL_ORDER_CURRENT_ITEMS_TAB,
                ),
            )
            row_counts = self._gateway.read_sheet_row_counts(
                self._spreadsheet_id,
                (
                    SHOPEE_FULL_ORDER_CURRENT_ORDERS_TAB,
                    SHOPEE_FULL_ORDER_CURRENT_ITEMS_TAB,
                ),
            )
            order_rows = max(len(before.orders), len(expected.orders), 1)
            item_rows = max(len(before.items), len(expected.items), 1)
            requests = tuple(
                request
                for request in (
                    _append_rows_request(
                        sheet_ids[SHOPEE_FULL_ORDER_CURRENT_ORDERS_TAB],
                        current_row_count=row_counts[SHOPEE_FULL_ORDER_CURRENT_ORDERS_TAB],
                        required_row_count=1 + order_rows,
                    ),
                    _append_rows_request(
                        sheet_ids[SHOPEE_FULL_ORDER_CURRENT_ITEMS_TAB],
                        current_row_count=row_counts[SHOPEE_FULL_ORDER_CURRENT_ITEMS_TAB],
                        required_row_count=1 + item_rows,
                    ),
                )
                if request is not None
            ) + (
                _replace_data_request(
                    sheet_ids[SHOPEE_FULL_ORDER_CURRENT_ORDERS_TAB],
                    tuple(_serialize_order(order) for order in expected.orders),
                    previous_rows=order_rows,
                    width=len(SHOPEE_FULL_ORDER_CURRENT_ORDERS_HEADERS),
                ),
            )
            if expected.items != before.items:
                requests += (_replace_data_request(
                    sheet_ids[SHOPEE_FULL_ORDER_CURRENT_ITEMS_TAB],
                    tuple(_serialize_item(item) for item in expected.items),
                    previous_rows=item_rows,
                    width=len(SHOPEE_FULL_ORDER_CURRENT_ITEMS_HEADERS),
                ),)
            try:
                self._gateway.batch_update(self._spreadsheet_id, requests)
            except Exception as error:
                after = self.read_snapshot()
                if _same_snapshot(after, expected):
                    return result
                if _same_snapshot(after, before):
                    raise HistoricalInvoiceStorageError(
                        "Shopee Full Order current sync was not applied; retry from fresh validation."
                    ) from error
                raise HistoricalInvoiceStorageError(
                    "Shopee Full Order current sync outcome is mixed; manual recovery is required."
                ) from error
            if not _same_snapshot(self.read_snapshot(), expected):
                raise HistoricalInvoiceStorageError(
                    "Shopee Full Order current sync readback did not match the intended snapshot."
                )
            return result

    def sync_missing_only(self, batch: FullOrderCurrentBatch) -> FullOrderSyncResult:
        """Append only verified missing historical orders; never replace Current facts."""

        if not batch.syncable:
            raise HistoricalInvoiceStorageError(
                "Shopee Full Order historical backfill is blocked by validation or Product Master issues."
            )
        with self._commit_lock.acquire():
            before = self.read_snapshot()
            result, expected = _plan_sync(batch, before, missing_only=True)
            if not result.has_writes:
                return result
            additions = expected.orders[len(before.orders):]
            addition_items = expected.items[len(before.items):]
            sheet_ids = self._gateway.read_sheet_ids(
                self._spreadsheet_id,
                (
                    SHOPEE_FULL_ORDER_CURRENT_ORDERS_TAB,
                    SHOPEE_FULL_ORDER_CURRENT_ITEMS_TAB,
                ),
            )
            row_counts = self._gateway.read_sheet_row_counts(
                self._spreadsheet_id,
                (
                    SHOPEE_FULL_ORDER_CURRENT_ORDERS_TAB,
                    SHOPEE_FULL_ORDER_CURRENT_ITEMS_TAB,
                ),
            )
            requests = tuple(
                request
                for request in (
                    _append_rows_request(
                        sheet_ids[SHOPEE_FULL_ORDER_CURRENT_ORDERS_TAB],
                        current_row_count=row_counts[SHOPEE_FULL_ORDER_CURRENT_ORDERS_TAB],
                        required_row_count=1 + len(expected.orders),
                    ),
                    _append_rows_request(
                        sheet_ids[SHOPEE_FULL_ORDER_CURRENT_ITEMS_TAB],
                        current_row_count=row_counts[SHOPEE_FULL_ORDER_CURRENT_ITEMS_TAB],
                        required_row_count=1 + len(expected.items),
                    ),
                )
                if request is not None
            ) + (
                _append_data_request(
                    sheet_ids[SHOPEE_FULL_ORDER_CURRENT_ORDERS_TAB],
                    tuple(_serialize_order(order) for order in additions),
                ),
                _append_data_request(
                    sheet_ids[SHOPEE_FULL_ORDER_CURRENT_ITEMS_TAB],
                    tuple(_serialize_item(item) for item in addition_items),
                ),
            )
            try:
                self._gateway.batch_update(self._spreadsheet_id, requests)
            except Exception as error:
                after = self.read_snapshot()
                if _same_snapshot(after, expected):
                    return result
                if _same_snapshot(after, before):
                    raise HistoricalInvoiceStorageError(
                        "Shopee Full Order historical backfill was not applied; retry from fresh validation."
                    ) from error
                raise HistoricalInvoiceStorageError(
                    "Shopee Full Order historical backfill outcome is mixed; manual recovery is required."
                ) from error
            if not _same_snapshot(self.read_snapshot(), expected):
                raise HistoricalInvoiceStorageError(
                    "Shopee Full Order historical backfill readback did not match the intended append-only snapshot."
                )
            return result


def _classify(
    batch: FullOrderCurrentBatch, snapshot: FullOrderCurrentSnapshot
) -> FullOrderSyncResult:
    result, _ = _plan_sync(batch, snapshot)
    return result


# Shopee's canonical dispatched/received/completed statuses. In-transit labels
# describe the same stage, so switching between them is not forward progress.
_SHIPPED_STAGE = {
    "shipping": 1,
    "shipped": 1,
    "to receive": 1,
    "delivered": 2,
    "order received": 3,
    "completed": 4,
}


def _order_status_key(value: str) -> str:
    status = " ".join(value.casefold().split())
    if re.fullmatch(
        r"order received(?:, but buyer can raise return/refund|; refund window) until \d{4}-\d{2}-\d{2}",
        status,
    ):
        return "order received"
    return status


def shipment_stage(value: str) -> int:
    """Positive shipment predicate for Full Order sync and shipment locking."""
    return _SHIPPED_STAGE.get(_order_status_key(value), 0)


_PRE_SHIPMENT_STATUSES = frozenset({"unpaid", "to pay", "to ship", "cancel", "cancelled", "canceled"})


def _item_product_identity(item: FullOrderCurrentItem) -> tuple[str, ...]:
    """Never treat the mutable workbook line index as a product identity."""
    return tuple(value.strip() for value in (
        item.source_parent_sku, item.source_seller_sku, item.resolved_seller_sku,
        item.nav, item.product_name, item.variation,
    ))


def _my_pre_shipment_mappings(
    stored_items: Sequence[FullOrderCurrentItem],
    raw_incoming_items: Sequence[FullOrderCurrentItem],
) -> tuple[tuple[FullOrderCurrentItem, ...], tuple[str, ...]]:
    """Keep an old mapping only when the actual product identity matches."""
    by_identity = defaultdict(set)
    by_index = {item.item_index: item for item in stored_items}
    for item in stored_items:
        by_identity[_item_product_identity(item)].add(item.resolve_sku)
    result = []
    reasons = []
    for item in raw_incoming_items:
        identity = _item_product_identity(item)
        old_mappings = by_identity.get(identity, set())
        if len(old_mappings) == 1:
            item = replace(item, resolve_sku=next(iter(old_mappings)))
        elif len(old_mappings) > 1:
            reasons.append(f"Item {item.item_index}: stored product identity has conflicting POS mappings; review required.")
        elif item.item_index in by_index:
            # An old line was replaced by another product. A validated current
            # Listing mapping is required; never inherit the previous barcode.
            components = parse_resolve_sku(item.resolve_sku)
            if (not components or item.resolve_sku_warning or any(
                component.status is ResolveSkuParseStatus.REVIEW_REQUIRED for component in components
            )):
                reasons.append(f"Item {item.item_index}: product identity changed without a confirmed current Listing POS mapping; review required.")
        result.append(replace(item, resolve_sku_warning=None))
    return tuple(result), tuple(reasons)


def _plan_sync(
    batch: FullOrderCurrentBatch, before: FullOrderCurrentSnapshot, *, missing_only: bool = False,
    verified_cancellations: frozenset[str] = frozenset(),
) -> tuple[FullOrderSyncResult, FullOrderCurrentSnapshot]:
    if not batch.syncable:
        raise HistoricalInvoiceStorageError(
            "Shopee Full Order current sync validation is not complete."
        )
    final_orders = {(order.market, order.order_id): order for order in before.orders}
    existing_items = before.items_by_identity()
    batch_items = FullOrderCurrentSnapshot(batch.orders, batch.items).items_by_identity()
    batch_orders = {(order.market, order.order_id) for order in batch.orders}
    if (
        len(batch_orders) != len(batch.orders)
        or batch_orders != batch_items.keys()
        or len({(item.market, item.order_id, item.item_index) for item in batch.items}) != len(batch.items)
    ):
        raise HistoricalInvoiceStorageError("Full Order sync requires complete, unique order and item identities.")
    decisions = []
    item_changes = {}
    for order in batch.orders:
        identity = (order.market, order.order_id)
        existing = final_orders.get(identity)
        if missing_only and existing is not None:
            decisions.append(FullOrderSyncDecision(*identity, FullOrderSyncStatus.RETAINED))
            continue
        stored_items = existing_items.get(identity, ())
        incoming_items = tuple(
            replace(item, resolve_sku_warning=None) for item in batch_items[identity]
        )
        incoming_status = _order_status_key(order.order_status)
        reasons = ()
        if existing is not None and order.order_id in verified_cancellations:
            # Only the MY evidence-aware import may authorize this narrow
            # transition. Preserve the original locked item rows byte-for-byte,
            # including when a later workbook repeats the cancelled status.
            status = (FullOrderSyncStatus.UNCHANGED
                      if existing.order_status == order.order_status else FullOrderSyncStatus.STATUS_ONLY)
            reasons = ("Cancellation after shipment requires POS review.",)
        elif existing is not None and (current_stage := shipment_stage(existing.order_status)):
            status, reasons = _review_shipped_order(
                existing, order, current_stage, incoming_status, stored_items, incoming_items
            )
        elif (existing is not None and incoming_status in {"unpaid", "to pay"}
              and _order_status_key(existing.order_status) in {"to ship", "cancel", "cancelled", "canceled"}):
            status = FullOrderSyncStatus.CONFLICT
            reasons = ("A later order status is already recorded.",)
        elif incoming_status not in _PRE_SHIPMENT_STATUSES and not shipment_stage(order.order_status):
            status = FullOrderSyncStatus.CONFLICT
            reasons = ("Unrecognized order status; shipment eligibility requires manual review.",)
        elif existing is None:
            status = FullOrderSyncStatus.NEW
        elif {item.item_index for item in stored_items} - {item.item_index for item in incoming_items}:
            # Preserve the existing PostgreSQL no-deletion boundary even before shipment.
            status = FullOrderSyncStatus.CONFLICT
            reasons = ("Incoming lines would remove an existing item identity; manual review is required.",)
        else:
            # SG continues to use validated incoming mappings. MY may retain
            # manual Listing mappings only for the same product identity.
            if order.market == MarketKey.SHOPEE_MY.value:
                incoming_items, reasons = _my_pre_shipment_mappings(
                    stored_items, batch_items[identity]
                )
            status = (
                FullOrderSyncStatus.CONFLICT if reasons else
                FullOrderSyncStatus.UNCHANGED
                if (existing.order_status, existing.order_created_date, stored_items)
                == (order.order_status, order.order_created_date, incoming_items)
                else FullOrderSyncStatus.UPDATED
            )

        decisions.append(FullOrderSyncDecision(
            *identity, status, existing.order_status if existing else "", order.order_status, reasons
        ))
        if status in {FullOrderSyncStatus.NEW, FullOrderSyncStatus.UPDATED}:
            final_orders[identity] = _with_snapshot_hash(order, incoming_items)
            if incoming_items != stored_items:
                item_changes[identity] = incoming_items
        elif status is FullOrderSyncStatus.STATUS_ONLY:
            final_orders[identity] = _with_snapshot_hash(
                replace(existing, order_status=order.order_status), stored_items
            )

    if not item_changes:
        return FullOrderSyncResult(tuple(decisions)), FullOrderCurrentSnapshot(
            tuple(final_orders.values()), before.items
        )
    final_items = []
    replaced = set()
    for item in before.items:
        identity = (item.market, item.order_id)
        if identity not in item_changes:
            final_items.append(item)
        elif identity not in replaced:
            final_items.extend(item_changes[identity])
            replaced.add(identity)
    for identity, items in item_changes.items():
        if identity not in replaced:
            final_items.extend(items)
    return FullOrderSyncResult(tuple(decisions)), FullOrderCurrentSnapshot(
        tuple(final_orders.values()), tuple(final_items)
    )


def _review_shipped_order(
    existing: FullOrderCurrentOrder,
    incoming: FullOrderCurrentOrder,
    current_stage: int,
    incoming_status: str,
    stored_items: tuple[FullOrderCurrentItem, ...],
    incoming_items: tuple[FullOrderCurrentItem, ...],
) -> tuple[FullOrderSyncStatus, tuple[str, ...]]:
    reasons = []
    date_changed = incoming.order_created_date != existing.order_created_date
    if date_changed:
        reasons.append("Order creation date differs from the locked shipment.")
    if incoming_items != stored_items:
        reasons.append("Item lines or product details differ from the locked shipment.")
    refund_changed = _refund_signals(incoming_items) != _refund_signals(stored_items)
    if refund_changed:
        reasons.append("Return/refund evidence changed after shipment.")
    if not stored_items:
        reasons.append("Stored shipment has no item lines.")
    incoming_stage = _SHIPPED_STAGE.get(incoming_status, 0)
    if incoming_stage > current_stage:
        if date_changed or refund_changed or not stored_items:
            return FullOrderSyncStatus.CONFLICT, tuple(reasons)
        return FullOrderSyncStatus.STATUS_ONLY, tuple(reasons)
    if incoming_status != _order_status_key(existing.order_status):
        reasons.append("Incoming status is not a recognized forward shipment transition.")
    return (FullOrderSyncStatus.CONFLICT, tuple(reasons)) if reasons else (
        FullOrderSyncStatus.UNCHANGED, ()
    )


def _refund_signals(items: Sequence[FullOrderCurrentItem]) -> dict[int, str]:
    return {item.item_index: item.return_refund_status for item in items if item.return_refund_status}


def _with_snapshot_hash(
    order: FullOrderCurrentOrder, items: Sequence[FullOrderCurrentItem]
) -> FullOrderCurrentOrder:
    return replace(order, snapshot_hash=full_order_snapshot_hash(
        market=order.market,
        order_id=order.order_id,
        order_status=order.order_status,
        order_created_date=order.order_created_date,
        items=items,
    ))


def _append_data_request(
    sheet_id: int,
    rows: Sequence[Sequence[str]],
) -> Mapping[str, Any]:
    """Append new Current rows without rewriting any existing order or item cells."""

    return {
        "appendCells": {
            "sheetId": sheet_id,
            "rows": [
                {
                    "values": [
                        {"userEnteredValue": {"stringValue": value}}
                        for value in row
                    ]
                }
                for row in rows
            ],
            "fields": "userEnteredValue",
        }
    }


def deserialize_full_order_current_snapshot(
    tabs: Mapping[str, Sequence[Sequence[Any]]],
) -> FullOrderCurrentSnapshot:
    """Read the locked Current schema for its repository and reporting consumer."""

    order_rows = _validated_rows(
        tabs,
        SHOPEE_FULL_ORDER_CURRENT_ORDERS_TAB,
        SHOPEE_FULL_ORDER_CURRENT_ORDERS_HEADERS,
    )
    item_rows = _validated_rows(
        tabs,
        SHOPEE_FULL_ORDER_CURRENT_ITEMS_TAB,
        SHOPEE_FULL_ORDER_CURRENT_ITEMS_HEADERS,
    )
    orders = tuple(_deserialize_order(row, number) for number, row in order_rows)
    items = tuple(_deserialize_item(row, number) for number, row in item_rows)
    order_keys = {(order.market, order.order_id) for order in orders}
    if len(order_keys) != len(orders):
        raise HistoricalInvoiceStorageError(
            "Shopee Full Order current Orders contains duplicate identities."
        )
    item_keys = {(item.market, item.order_id, item.item_index) for item in items}
    if len(item_keys) != len(items):
        raise HistoricalInvoiceStorageError(
            "Shopee Full Order current Items contains duplicate identities."
        )
    if any((item.market, item.order_id) not in order_keys for item in items):
        raise HistoricalInvoiceStorageError(
            "Shopee Full Order current Item has no matching current Order."
        )
    return FullOrderCurrentSnapshot(orders=orders, items=items)


def _replace_data_request(
    sheet_id: int,
    rows: Sequence[Sequence[str]],
    *,
    previous_rows: int,
    width: int,
) -> Mapping[str, Any]:
    height = max(previous_rows, len(rows), 1)
    padded = tuple(rows) + tuple(("",) * width for _ in range(height - len(rows)))
    return {
        "updateCells": {
            "range": {
                "sheetId": sheet_id,
                "startRowIndex": 1,
                "endRowIndex": 1 + height,
                "startColumnIndex": 0,
                "endColumnIndex": width,
            },
            "rows": [
                {
                    "values": [
                        {"userEnteredValue": {"stringValue": value}}
                        for value in row
                    ]
                }
                for row in padded
            ],
            "fields": "userEnteredValue",
        }
    }


def _append_rows_request(
    sheet_id: int,
    *,
    current_row_count: int,
    required_row_count: int,
) -> Mapping[str, Any] | None:
    """Extend only a Current tab's empty grid when its approved snapshot needs it."""
    if current_row_count >= required_row_count:
        return None
    return {
        "appendDimension": {
            "sheetId": sheet_id,
            "dimension": "ROWS",
            "length": required_row_count - current_row_count,
        }
    }


def _validated_rows(
    tabs: Mapping[str, Sequence[Sequence[Any]]],
    tab: str,
    headers: Sequence[str],
) -> tuple[tuple[int, tuple[Any, ...]], ...]:
    values = tabs.get(tab)
    if not values or tuple(_text(value) for value in values[0]) != tuple(headers):
        raise HistoricalInvoiceStorageError(
            f"{tab} is missing or its headers do not match Full Order Sync V1."
        )
    result = []
    for row_number, row in enumerate(values[1:], start=2):
        if not any(_text(value) for value in row):
            continue
        padded = tuple(row) + ("",) * max(0, len(headers) - len(row))
        result.append((row_number, padded[: len(headers)]))
    return tuple(result)


def _deserialize_order(row: Sequence[Any], row_number: int) -> FullOrderCurrentOrder:
    values = dict(zip(SHOPEE_FULL_ORDER_CURRENT_ORDERS_HEADERS, row))
    try:
        return FullOrderCurrentOrder(
            market=_required(values["market"]),
            order_id=_required(values["order_id"]),
            order_status=_required(values["order_status"]),
            order_created_date=date.fromisoformat(_required(values["order_created_date"])),
            source_file=_required(values["source_file"]),
            snapshot_hash=_required(values["snapshot_hash"]),
            last_synced_at=_datetime(values["last_synced_at"]),
        )
    except (ValueError, KeyError) as error:
        raise HistoricalInvoiceStorageError(
            f"{SHOPEE_FULL_ORDER_CURRENT_ORDERS_TAB} row {row_number} is malformed."
        ) from error


def _deserialize_item(row: Sequence[Any], row_number: int) -> FullOrderCurrentItem:
    values = dict(zip(SHOPEE_FULL_ORDER_CURRENT_ITEMS_HEADERS, row))
    try:
        market = _required(values["market"])
        return FullOrderCurrentItem(
            market=market,
            order_id=_required(values["order_id"]),
            item_index=int(_required(values["item_index"])),
            source_parent_sku=_text(values["source_parent_sku"]),
            source_seller_sku=_text(values["source_seller_sku"]),
            resolved_seller_sku=_required(values["resolved_seller_sku"]),
            nav=_required(values["nav"]),
            product_name=_required(values["product_name"]),
            variation=_text(values["variation"]),
            quantity=int(_required(values["quantity"])),
            unit_price=_decimal(values["unit_price"]),
            product_subtotal=_decimal(values["product_subtotal"]),
            return_refund_status=_text(values["return_refund_status"]),
            resolve_sku=_raw_text(values["resolve_sku"]),
        )
    except (ValueError, KeyError) as error:
        raise HistoricalInvoiceStorageError(
            f"{SHOPEE_FULL_ORDER_CURRENT_ITEMS_TAB} row {row_number} is malformed."
        ) from error


def _serialize_order(order: FullOrderCurrentOrder) -> tuple[str, ...]:
    return tuple(_serialize(getattr(order, field)) for field in SHOPEE_FULL_ORDER_CURRENT_ORDERS_HEADERS)


def _serialize_item(item: FullOrderCurrentItem) -> tuple[str, ...]:
    return tuple(
        _raw_text(getattr(item, field)) if field == "resolve_sku" else _serialize(getattr(item, field))
        for field in SHOPEE_FULL_ORDER_CURRENT_ITEMS_HEADERS
    )


def _order_business_values(order: FullOrderCurrentOrder) -> tuple[str, ...]:
    return _serialize_order(order)[:-1]


def _item_business_values(item: FullOrderCurrentItem) -> tuple[str, ...]:
    return _serialize_item(item)[:-1]


def _same_snapshot(left: FullOrderCurrentSnapshot, right: FullOrderCurrentSnapshot) -> bool:
    return left == right


def _serialize(value: Any) -> str:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return _text(value)


def _datetime(value: Any) -> datetime:
    parsed = datetime.fromisoformat(_required(value))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _decimal(value: Any) -> Decimal:
    try:
        return Decimal(_required(value))
    except InvalidOperation as error:
        raise ValueError("Invalid decimal") from error


def _required(value: Any) -> str:
    text = _text(value)
    if not text:
        raise ValueError("Required value is blank")
    return text


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _raw_text(value: Any) -> str:
    """Preserve the approved Listing POS instruction verbatim in Current storage."""

    return "" if value is None else str(value)
