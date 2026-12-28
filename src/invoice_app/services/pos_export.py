"""Build and freeze Shopee MY Order Created POS exports."""

from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import text

from src.invoice_app.repositories import pos_to_ship_store as store
from src.invoice_app.repositories.postgres_full_order_current_repository import (
    PostgresFullOrderCurrentRepository,
)
from src.invoice_app.services.cross_platform_compact_barcode_json import (
    POS_CUSTOMER_BY_PLATFORM, export_cross_platform_compact_barcode_json,
)
from src.invoice_app.services.cross_platform_compact_barcode_pdf import (
    export_cross_platform_compact_barcode_pdf,
)
from src.invoice_app.services.cross_platform_product_summary import (
    CrossPlatformDateType, CrossPlatformProductSummary, CrossPlatformProductSummaryError,
    _aggregate_product_rows, _direct_full_order_amounts,
    _full_order_current_reporting_items_from_snapshot,
)
from src.invoice_app.services.market_context import SHOPEE_MY
from src.invoice_app.services.pos_to_ship_evidence import STAGE, canonical_status, item_facts_digest, refund_signals
from src.invoice_app.repositories.shopee_full_order_current_repository import (
    FullOrderCurrentSnapshot, shipment_stage,
)


CUTOVER_ALLOWLIST_PATH_ENV = "INVOICEGATHER_POS_CUTOVER_ALLOWLIST_PATH"
_MAX_CUTOVER_ALLOWLIST_BYTES = 256 * 1024


def _unique_json_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate cutover allowlist field")
    return result


def _read_cutover_allowlist() -> frozenset[tuple[str, str]]:
    """Read a deployment-owned approval file. Any invalid file holds all old orders."""
    path = Path(os.environ.get(CUTOVER_ALLOWLIST_PATH_ENV, ""))
    if not path.is_absolute():
        return frozenset()
    try:
        if not path.is_file():
            return frozenset()
        with path.open("rb") as stream:
            raw = stream.read(_MAX_CUTOVER_ALLOWLIST_BYTES + 1)
        if len(raw) > _MAX_CUTOVER_ALLOWLIST_BYTES:
            return frozenset()
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_json_fields)
    except (OSError, ValueError, RecursionError):
        return frozenset()
    if (
        not isinstance(document, dict)
        or document.keys() != {"version", "market", "verified", "order_ids"}
        or type(document["version"]) is not int
        or document["version"] != 1
        or document["market"] != store.MARKET
        or document["verified"] is not True
        or not isinstance(document["order_ids"], list)
    ):
        return frozenset()
    ids = document["order_ids"]
    if any(not isinstance(value, str) or not 1 <= len(value) <= 128
           or value != value.strip() or not value.isprintable() for value in ids):
        return frozenset()
    eligible = frozenset((store.MARKET, value) for value in ids)
    return eligible if len(eligible) == len(ids) else frozenset()


def _valid_pos_money(items):
    return all(
        value is not None and value.is_finite() and value >= 0
        for item in items for value in (item.product_subtotal, item.unit_price)
    )


@dataclass(frozen=True)
class PosExportView:
    current: FullOrderCurrentSnapshot
    trackers: tuple
    holds: tuple
    allocated: frozenset[str]
    cutover_eligible: frozenset[tuple[str, str]] = frozenset()

    @property
    def dates(self) -> tuple[date, ...]:
        return tuple(sorted({order.order_created_date for order in self.current.orders}))

    @property
    def historical_review(self) -> frozenset[str]:
        """An unapproved historical tracked identity needs prior POS bill verification."""
        return frozenset(
            row["order_id"] for row in self.trackers
            if row.get("batch_id") is None and row["order_created_date"] <= store.POS_HISTORICAL_CUTOFF
            and (store.MARKET, row["order_id"]) not in self.cutover_eligible
        )

    @property
    def selectable(self) -> frozenset[str]:
        current_items = self.current.items_by_identity()
        shipped = {
            order.order_id: order for order in self.current.orders
            if order.market == store.MARKET and shipment_stage(order.order_status)
        }
        return frozenset(
            row["order_id"] for row in self.trackers
            if row["batch_id"] is None and row["decision"] == "ACCEPTED"
            and STAGE.get(row["canonical_status"], 0) > 0
            and (order := shipped.get(row["order_id"])) is not None
            and (
                min(order.order_created_date, row["order_created_date"]) > store.POS_HISTORICAL_CUTOFF
                or (order.market, order.order_id) in self.cutover_eligible
            )
            and (items := current_items.get((order.market, order.order_id)))
            and _valid_pos_money(items) and not refund_signals(items)
            and item_facts_digest(items) == row["item_facts_sha256"]
        )


@dataclass(frozen=True)
class PosExportPlan:
    summary: CrossPlatformProductSummary
    selected: tuple[str, ...]
    base_quantity: int
    base_amount: Decimal
    selected_quantity: int
    selected_amount: Decimal
    fingerprint: str


def read_pos_export_view(repository):
    with repository._engine.connect().execution_options(isolation_level="REPEATABLE READ") as connection:
        return _read_view(repository, connection)


def _read_view(repository, connection):
    current = repository._read_snapshot(connection)
    trackers, holds, allocated = store.view_state(connection)
    reported = {row["order_id"] for row in (*trackers, *holds)} | allocated
    items_by_order = current.items_by_identity()
    holds.extend(
        {"order_id": order.order_id, "order_created_date": order.order_created_date,
         "raw_status": order.order_status, "reason": "Stored sales amount or unit price is invalid"}
        for order in current.orders if order.order_id not in reported
        and order.market == store.MARKET and shipment_stage(order.order_status)
        and not _valid_pos_money(items_by_order.get((order.market, order.order_id), ()))
    )
    # Read afresh for the lower table and again inside the locked confirmation.
    return PosExportView(current, tuple(trackers), tuple(holds), frozenset(allocated),
                         _read_cutover_allowlist())


def pos_history(repository):
    with repository._engine.connect() as connection:
        return store.rows(connection, """
            SELECT batch_id, created_at, from_date, to_date,
                   CASE WHEN selected_quantity = 0 THEN 'Current period'
                        WHEN base_quantity = 0 THEN 'Pending shipment carry-over'
                        ELSE 'Current period + Pending shipment carry-over' END AS source,
                   base_quantity + selected_quantity AS quantity,
                   base_amount + selected_amount AS amount
            FROM pos_export_batches WHERE market = :market
            ORDER BY created_at DESC, batch_id DESC
        """)


def pos_history_files(repository, batch_id):
    with repository._engine.connect() as connection:
        file_row = store.execute(connection, """
            SELECT json_file, pdf_file FROM pos_export_batches
            WHERE market = :market AND batch_id = :batch_id
        """, batch_id=batch_id).one()
        return bytes(file_row.json_file), bytes(file_row.pdf_file)



def pos_history_snapshot(repository, batch_id):
    """Read the immutable report at confirmation time, never rebuild from live orders."""
    with repository._engine.connect() as connection:
        row = store.execute(connection, """
            SELECT snapshot_version, report_snapshot FROM pos_export_batches
            WHERE market = :market AND batch_id = :batch_id
        """, batch_id=batch_id).one()
        if row.snapshot_version != 1:
            raise CrossPlatformProductSummaryError("Unsupported historical report snapshot version.")
        return row.report_snapshot


def pos_history_orders(repository, batch_id):
    with repository._engine.connect() as connection:
        return store.rows(connection, """
            SELECT order_id, order_created_date, selected, quantity, sales_amount
            FROM pos_export_batch_orders WHERE market = :market AND batch_id = :batch_id
            ORDER BY order_created_date, order_id
        """, batch_id=batch_id)

def _summary(view, ids, date_range):
    # Filter whole order identities before mapping and aggregating product lines.
    current = FullOrderCurrentSnapshot(
        tuple(order for order in view.current.orders if order.order_id in ids),
        tuple(item for item in view.current.items if item.order_id in ids),
    )
    items = _direct_full_order_amounts(_full_order_current_reporting_items_from_snapshot(current))
    if {item.order_id for item in items} != ids:
        raise CrossPlatformProductSummaryError("One or more orders are missing complete product lines.")
    start, end = date_range or (None, None)
    return CrossPlatformProductSummary(
        platform=SHOPEE_MY.display_name, date_type=CrossPlatformDateType.ORDER_CREATED,
        from_date=start, to_date=end, source_items=items, product_rows=_aggregate_product_rows(items),
    )


def ordinary_product_summary(view, date_range):
    """Ordinary date-filtered reporting; downloads never allocate or mark a POS bill.

    Only the permanent tracking identity separates carry-over from ordinary
    sales. Historical dates and previous ordinary downloads stay reportable.
    The lower tracked export retains its separate immutable allocation ledger.
    """
    identities = set()
    if date_range:
        start, end = date_range
        tracked = {row["order_id"] for row in view.trackers}
        # A disputed cancellation must not generate a fresh POS sales export,
        # even if immutable Current shipment facts could not safely advance.
        held_identities = {
            row["order_id"] for row in view.holds
            if row.get("pending_registration") or canonical_status(row["raw_status"]) == "CANCELLED"
        }
        identities = {
            order.order_id for order in view.current.orders
            if order.market == store.MARKET and start <= order.order_created_date <= end
            and shipment_stage(order.order_status)
            and order.order_id not in (tracked | held_identities)
        }
    return _summary(view, identities, date_range)


def _totals(items):
    items = tuple(items)
    return (sum(item.quantity for item in items),
            sum((item.amount for item in items), Decimal("0.00")))


def _serialized(value):
    return json.dumps(value, sort_keys=True, default=str, separators=(",", ":"), ensure_ascii=False)


def prepare_pos_export(view, date_range, selected=()):
    selected = tuple(sorted(set(selected)))
    if date_range is not None and selected:
        raise CrossPlatformProductSummaryError(
            "Current-period orders and tracked orders require separate exports."
        )
    if not set(selected) <= view.selectable:
        raise CrossPlatformProductSummaryError(
            "A selected order is no longer eligible. Refresh your selection and check for review holds."
        )
    excluded = view.allocated | {row["order_id"] for row in (*view.trackers, *view.holds)}
    base = set()
    if date_range:
        start, end = date_range
        current_items = view.current.items_by_identity()
        base = {
            order.order_id for order in view.current.orders
            if start <= order.order_created_date <= end and order.order_created_date > store.POS_HISTORICAL_CUTOFF
            and shipment_stage(order.order_status) and order.order_id not in excluded
            and _valid_pos_money(current_items.get((store.MARKET, order.order_id), ()))
            and not refund_signals(current_items.get((store.MARKET, order.order_id), ()))
        }
    summary = _summary(view, base | set(selected), date_range)
    base_qty, base_amount = _totals(item for item in summary.source_items if item.order_id in base)
    selected_qty, selected_amount = _totals(item for item in summary.source_items if item.order_id in selected)
    if (sum(row.quantity for row in summary.product_rows) != base_qty + selected_qty
        or sum(row.amount for row in summary.product_rows) != base_amount + selected_amount):
        raise CrossPlatformProductSummaryError("Product Summary quantity or amount does not match the order lines.")
    fingerprint = sha256(_serialized({
        "date_range": date_range, "selected": selected,
        "lines": [asdict(item) for item in summary.source_items],
    }).encode()).hexdigest()
    return PosExportPlan(summary, selected, base_qty, base_amount, selected_qty, selected_amount, fingerprint)


def new_pos_request() -> UUID:
    return uuid4()


def confirm_pos_export(repository: PostgresFullOrderCurrentRepository, plan: PosExportPlan,
                       request_id: UUID, *, actor: str) -> UUID:
    with repository._engine.begin() as connection:
        store.lock_pos_market(connection)
        previous = store.rows(connection, """
            SELECT batch_id, fingerprint FROM pos_export_batches
            WHERE market = :market AND request_id = :request_id
        """, request_id=request_id)
        if previous:
            if previous[0]["fingerprint"] != plan.fingerprint:
                raise CrossPlatformProductSummaryError("This confirmation belongs to a different export.")
            return previous[0]["batch_id"]
        date_range = (plan.summary.from_date, plan.summary.to_date) if plan.summary.from_date else None
        fresh = prepare_pos_export(_read_view(repository, connection), date_range, plan.selected)
        if fresh.fingerprint != plan.fingerprint or not fresh.summary.source_items:
            raise CrossPlatformProductSummaryError("Order data changed. Review the new totals before exporting.")

        json_file = export_cross_platform_compact_barcode_json(fresh.summary)
        pdf_file = export_cross_platform_compact_barcode_pdf(fresh.summary)
        payload = json.loads(json_file, parse_float=Decimal)
        totals = payload["execution_summary"]
        if (totals["report_quantity"] != fresh.base_quantity + fresh.selected_quantity
            or Decimal(totals["amount"]) != fresh.base_amount + fresh.selected_amount):
            raise CrossPlatformProductSummaryError("The compact export does not match the confirmed totals.")
        batch_id = uuid4()
        store.execute(connection, """
            INSERT INTO pos_export_batches (
                batch_id, market, request_id, fingerprint, actor, date_type, from_date, to_date,
                currency, pos_customer, base_quantity, base_amount, selected_quantity, selected_amount,
                snapshot_version, report_snapshot, json_file, pdf_file)
            VALUES (:batch_id, :market, :request_id, :fingerprint, :actor, :date_type, :from_date,
                :to_date, :currency, :pos_customer, :base_quantity, :base_amount, :selected_quantity,
                :selected_amount, 1, CAST(:report_snapshot AS jsonb), :json_file, :pdf_file)
        """, batch_id=batch_id, request_id=request_id, fingerprint=fresh.fingerprint, actor=actor,
            date_type=fresh.summary.date_type.value, from_date=fresh.summary.from_date,
            to_date=fresh.summary.to_date, currency=SHOPEE_MY.currency_code,
            pos_customer=POS_CUSTOMER_BY_PLATFORM[SHOPEE_MY.display_name],
            base_quantity=fresh.base_quantity, base_amount=fresh.base_amount,
            selected_quantity=fresh.selected_quantity, selected_amount=fresh.selected_amount,
            report_snapshot=_serialized({
                "product_rows": [asdict(row) for row in fresh.summary.product_rows],
                "source_items": [asdict(line) for line in fresh.summary.source_items],
                "report_id": payload["report_id"],
            }), json_file=json_file, pdf_file=pdf_file)
        by_order = defaultdict(list)
        for item in fresh.summary.source_items:
            by_order[item.order_id].append(item)
        allocations = []
        for order_id, items in by_order.items():
            quantity, amount = _totals(items)
            allocations.append({
                "market": store.MARKET, "order_id": order_id, "batch_id": batch_id,
                "selected": order_id in fresh.selected, "created": items[0].order_created_date,
                "quantity": quantity, "amount": amount,
            })
        connection.execute(text("""
            INSERT INTO pos_export_batch_orders
                (market, order_id, batch_id, selected, order_created_date, quantity, sales_amount)
            VALUES (:market, :order_id, :batch_id, :selected, :created, :quantity, :amount)
        """), allocations)
        return batch_id
