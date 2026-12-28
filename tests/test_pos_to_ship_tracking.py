from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
import json
import os
from pathlib import Path
import re
from uuid import uuid4

import pytest
from pypdf import PdfReader
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from src.invoice_app.pg_orm.pg_models import FullOrderCurrentItem, FullOrderCurrentOrder
from src.invoice_app.repositories.postgres_full_order_current_repository import (
    PostgresFullOrderCurrentRepository,
)
from src.invoice_app.services import pos_export
from src.invoice_app.services.cross_platform_product_summary import CrossPlatformProductSummaryError
from src.invoice_app.services.market_context import SHOPEE_MY
from src.invoice_app.services.pos_to_ship_evidence import (
    EVENT_HEADERS, read_order_evidence,
)
from src.invoice_app.services.shopee_full_order_adapter import adapt_shopee_full_order
from src.invoice_app.services.shopee_full_order_import import (
    commit_shopee_full_order_review, inspect_shopee_full_order_upload,
    review_shopee_full_order_upload,
)
from test_shopee_full_order_sync import HEADERS, _master, _workbook_bytes


HISTORICAL_FROM = date(2026, 12, 19)
HISTORICAL_TO = date(2026, 12, 25)
NATIVE_HEADERS = (
    "Order ID",
    "Order Status",
    "Hot Listing",
    "Cancel reason",
    "Return / Refund Status",
    "Tracking Number*",
    "Shipping Option",
    "Shipment Method",
    "Order Creation Date",
    "Order Paid Time",
    "Estimated Ship Out Date",
    "Ship Time",
    "Domestic Delivered Date",
    "Order Complete Time",
    "Cancel Completed Date",
    "FBS Order",
    "Parent SKU Reference No.",
    "Product Name",
    "SKU Reference No.",
    "Variation Name",
    "Shopee Owned",
    "Original Price",
    "Deal Price",
    "Quantity",
    "Product Subtotal",
    "Seller Rebate",
    "Seller Discount",
    "Shopee Rebate",
    "SKU Total Weight",
    "No of product in order",
    "Order Total Weight",
    "Voucher Code",
    "Discount Voucher Amount Sponsored by Seller",
    "Coin Cashback Voucher Amount Sponsored by Seller",
    "Discount Voucher Amount Sponsored by Shopee",
    "Bundle Deal Indicator",
    "Shopee Bundle Discount",
    "Seller Bundle Discount",
    "Coin Cashback Voucher Amount Sponsored by Shopee",
    "Credit Card Discount Total",
    "Total Amount",
    "Buyer Paid Shipping Fee",
    "Reverse Shipping Fee",
    "Transaction Fee",
    "Commission Fee",
    "Service Fee",
    "Grand Total",
    "Estimated Shipping Fee",
    "Username (Buyer)",
    "Receiver Name",
    "Phone Number",
    "Delivery Address",
    "Town",
    "District",
    "City",
    "Province",
    "Country",
    "Zip Code",
    "Remark from buyer",
    "Note",
)


def line(order, status, day, *, qty=2, subtotal="10.25", refund="", events=None, second_item=False):
    created = datetime.combine(day, datetime.min.time())
    paid = created + timedelta(hours=1)
    shipped = created + timedelta(hours=12)
    delivered = created + timedelta(days=2)
    completed = created + timedelta(days=4)
    if events is None:
        events = {
            "To Ship": (paid, None, None, None, None),
            "Shipping": (paid, shipped, None, None, None),
            "Delivered": (paid, shipped, delivered, None, None),
            "Completed": (paid, shipped, delivered, completed, None),
            "Cancelled": (paid, None, None, None, completed),
        }.get(status, (None,) * 5)
    identity = ("PARENT-2", "Second Item", "SKU-2", "") if second_item else (
        "PARENT-1", "Organic Item", "SKU-1", "Red"
    )
    return (order, status, refund, created, *identity, qty, subtotal, "MY", *events)


def workbook(*lines, declared_quantities=None):
    fields = HEADERS + tuple(EVENT_HEADERS.values())
    assert len(NATIVE_HEADERS) == 60
    records = []
    for line_values in lines:
        by_field = dict(zip(fields, line_values, strict=True))
        if declared_quantities is not None:
            by_field["No of product in order"] = declared_quantities.get(by_field["Order ID"])
        records.append(tuple(by_field.get(header) for header in NATIVE_HEADERS))
    return _workbook_bytes(records, headers=NATIVE_HEADERS)


def current_batch(raw):
    _, parsed = inspect_shopee_full_order_upload(raw, source_filename="synthetic.xlsx")
    return adapt_shopee_full_order(parsed, product_master=_master())


def sync(repository, *lines, raw=None, master_loader=_master):
    raw = raw or workbook(*lines)
    review = review_shopee_full_order_upload(
        raw, source_filename="synthetic.xlsx", market=SHOPEE_MY,
        product_master=master_loader(), repository=repository, include_pos_tracking=True,
    )
    return commit_shopee_full_order_review(
        review, load_product_master=master_loader, repository=repository, tracking_actor="synthetic",
    )


@pytest.fixture
def repository(monkeypatch):
    monkeypatch.delenv(pos_export.CUTOVER_ALLOWLIST_PATH_ENV, raising=False)
    url = os.environ.get("INVOICEGATHER_POS_TEST_POSTGRES")
    if not url:
        pytest.skip("Set INVOICEGATHER_POS_TEST_POSTGRES to a disposable local PostgreSQL instance")
    target = make_url(url)
    assert target.get_backend_name() == "postgresql"
    assert target.host in {"127.0.0.1", "localhost"} and target.username == "invoicegather_fixture"
    schema = f"pos_fixture_{uuid4().hex}"
    admin = create_engine(target)
    with admin.begin() as connection:
        connection.execute(text(f"CREATE SCHEMA {schema}"))
    engine = create_engine(target, connect_args={"options": f"-c search_path={schema}"})
    try:
        FullOrderCurrentOrder.__table__.create(engine)
        FullOrderCurrentItem.__table__.create(engine)
        path = Path(__file__).parents[1] / "scripts/migrations/20261227_pos_to_ship_tracking_up.sql"
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.exec_driver_sql(path.read_text())
        yield PostgresFullOrderCurrentRepository(engine=engine)
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin.dispose()


def write_cutover_allowlist(path, monkeypatch, *ids):
    path.write_text(json.dumps({
        "version": 1, "market": "shopee_my", "verified": True, "order_ids": ids,
    }), encoding="utf-8")
    monkeypatch.setenv(pos_export.CUTOVER_ALLOWLIST_PATH_ENV, str(path))


@pytest.fixture
def tracked(repository, tmp_path, monkeypatch):
    write_cutover_allowlist(tmp_path / "cutover.json", monkeypatch, "EARLY")
    raw = workbook(line("EARLY", "To Ship", HISTORICAL_FROM),
                   line("CANCELLED-HISTORICAL", "To Ship", HISTORICAL_TO))
    repository.sync(current_batch(workbook(
        line("EARLY", "Shipping", HISTORICAL_FROM),
        line("CANCELLED-HISTORICAL", "Cancelled", HISTORICAL_TO),
    )))
    before = repository.read_snapshot()
    result = sync(repository, raw=raw)
    assert not result.has_writes
    assert repository.read_snapshot() == before
    return repository, raw


WEEK = date(2027, 1, 2)


def view(repository):
    return pos_export.read_pos_export_view(repository)


def test_parse_real_event_columns_distinguishes_orders_and_partial_shipment():
    raw = workbook(
        line("SYN-PARTIAL", "Shipping", WEEK),
        line("SYN-PARTIAL", "Shipping", WEEK, second_item=True, events=(None,) * 5),
        line("SYN-CANCEL", "Cancelled", WEEK),
        line("SYN-UNPAID", "Unpaid", WEEK),
    )
    _, parsed = inspect_shopee_full_order_upload(raw, source_filename="synthetic.xlsx")
    evidence = read_order_evidence(raw, parsed)
    assert evidence["SYN-PARTIAL"].source_rows == (2, 3)
    assert "Inconsistent Ship Time" in evidence["SYN-PARTIAL"].issue
    assert evidence["SYN-CANCEL"].events["cancelled_at"] == datetime(2027, 1, 6)
    assert not any(evidence["SYN-UNPAID"].events.values())


def test_replay_registers_old_to_ship_and_preserves_current_status(tracked):
    repository, raw = tracked
    state = view(repository)
    assert state.selectable == {"EARLY"}
    assert [(row["previous_status"], row["raw_status"]) for row in state.trackers] == [
        ("To Ship", "Shipping"), ("To Ship", "Cancelled"),
    ]
    before = repository.read_snapshot()
    duplicate = sync(repository, raw=raw)
    assert not duplicate.has_writes and duplicate.unchanged_count == 2
    assert repository.read_snapshot() == before
    with repository._engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM pos_to_ship_imports")) == 1
        assert connection.scalar(text("SELECT count(*) FROM pos_to_ship_order_observations")) == 4


def test_first_normal_upload_registers_109_existing_orders_without_current_writes(repository):
    previous_week = tuple(
        line(f"REFERENCE-60-{idx:03}", "To Ship", HISTORICAL_FROM + timedelta(days=idx % 7),
             qty=3 if idx < 72 else 2, subtotal="70.05" if idx == 0 else "68.90")
        for idx in range(109)
    )
    raw = workbook(*previous_week, line("ALREADY-POSTED", "Shipping", HISTORICAL_TO))
    repository.sync(current_batch(raw))
    before = repository.read_snapshot()
    assert not view(repository).trackers
    assert sync(repository, raw=raw).unchanged_count == 110
    assert not sync(repository, raw=raw).has_writes
    assert repository.read_snapshot() == before
    tracked_rows = view(repository).trackers
    assert len(tracked_rows) == 109
    assert sum(row["quantity"] for row in tracked_rows) == 290
    assert sum(row["sales_amount"] for row in tracked_rows) == Decimal("7511.25")
    assert not pos_export.prepare_pos_export(view(repository), (HISTORICAL_FROM, HISTORICAL_TO)).summary.source_items


def test_mixed_workbook_retains_stale_rows_and_commits_unrelated_orders(tracked):
    repository, _ = tracked
    other_raw = workbook(line("SECOND-CANCELLED", "Cancelled", WEEK))
    repository.sync(current_batch(other_raw))
    snapshot = repository.read_snapshot()
    prior = {order.order_id: order for order in snapshot.orders}
    mixed = workbook(
        line("EARLY", "To Ship", HISTORICAL_FROM, qty=4, subtotal="26.00"),
        line("SECOND-CANCELLED", "To Ship", WEEK),
        line("NEW-ORDINARY", "Shipping", WEEK),
        line("NEW-TRACKED", "To Ship", WEEK),
    )
    result = sync(repository, raw=mixed)
    assert result.new_count == 2
    assert {decision.order_id for decision in result.conflicts} == {"EARLY", "SECOND-CANCELLED"}
    after = {order.order_id: order for order in repository.read_snapshot().orders}
    assert after["EARLY"] == prior["EARLY"]
    assert after["SECOND-CANCELLED"] == prior["SECOND-CANCELLED"]
    assert next(row for row in view(repository).trackers if row["order_id"] == "SECOND-CANCELLED")["raw_status"] == "Cancelled"
    assert not sync(repository, raw=mixed).has_writes
    assert set(view(repository).selectable) == {"EARLY"}


def test_lifecycle_review_and_late_arrival(tracked):
    repository, _ = tracked
    sync(repository, line("FUTURE", "To Ship", WEEK), line("LATE", "Shipping", HISTORICAL_TO),
         line("UNSEEDED-HISTORICAL", "To Ship", HISTORICAL_FROM))
    assert "UNSEEDED-HISTORICAL" in {row["order_id"] for row in view(repository).trackers}
    sync(repository, line("UNSEEDED-HISTORICAL", "Shipping", HISTORICAL_FROM))
    sync(repository, line("FUTURE", "Shipping", WEEK))
    sync(repository, line("FUTURE", "Delivered", WEEK))
    sync(repository, line("FUTURE", "To Ship", WEEK, subtotal="10.26"))
    state = view(repository)
    assert state.selectable == {"EARLY", "FUTURE"}
    assert {row["order_id"] for row in state.holds} == {"LATE"}
    assert next(row for row in state.trackers if row["order_id"] == "FUTURE")["previous_status"] == "Shipping"
    sync(repository, line("FUTURE", "Completed", WEEK, refund="Partial refund"))
    state = view(repository)
    assert state.selectable == {"EARLY"}
    assert "refund" in next(row for row in state.trackers if row["order_id"] == "FUTURE")["reason"]
    assert next(o for o in state.current.orders if o.order_id == "FUTURE").order_status == "Delivered"


@pytest.mark.parametrize("bad_state,reason", [
    ("shipping_missing", "Missing Ship Time"),
    ("cancel_after_shipping", "Cancellation after shipment"),
    ("shipped_amount_changed", "Shipped product, quantity or amount differs"),
    ("paid_amount_changed", "same lifecycle event"),
])
def test_disputed_observation_holds_order_without_allocating(tracked, bad_state, reason):
    repository, _ = tracked
    sync(repository, line("TEST", "To Ship", WEEK))
    if bad_state in {"cancel_after_shipping", "shipped_amount_changed"}:
        sync(repository, line("TEST", "Shipping", WEEK))
    if bad_state == "shipping_missing":
        bad = line("TEST", "Shipping", WEEK, events=(None,) * 5)
    elif bad_state == "cancel_after_shipping":
        bad = line("TEST", "Cancelled", WEEK)
    elif bad_state == "paid_amount_changed":
        bad = line("TEST", "To Ship", WEEK, subtotal="10.26")
    else:
        bad = line("TEST", "Shipping", WEEK, subtotal="10.26")
    sync(repository, bad)
    state = view(repository)
    assert "TEST" not in state.selectable
    assert reason in next(row for row in state.trackers if row["order_id"] == "TEST")["reason"]
    if bad_state in {"shipped_amount_changed", "paid_amount_changed"}:
        assert next(item for item in state.current.items if item.order_id == "TEST").product_subtotal == Decimal("10.25")



@pytest.mark.parametrize("invalid_document", [
    b"\xff",
    b"{",
    b'{"version":1,"market":"shopee_my","verified":false,"order_ids":["ELIGIBLE"]}',
    b'{"version":1,"market":"shopee_sg","verified":true,"order_ids":["ELIGIBLE"]}',
    b'{"version":1,"market":"shopee_my","order_ids":["ELIGIBLE"]}',
    b'{"version":1,"market":"shopee_my","verified":true,"order_ids":["ELIGIBLE","  "]}',
    b'{"version":1,"market":"shopee_my","verified":true,"order_ids":["ELIGIBLE","ELIGIBLE"]}',
    b'{"version":1,"market":"shopee_my","verified":true,"verified":false,"order_ids":["ELIGIBLE"]}',
])
def test_invalid_cutover_file_holds_every_historical_id(tmp_path, monkeypatch, invalid_document):
    path = tmp_path / "cutover.json"
    path.write_bytes(invalid_document)
    monkeypatch.setenv(pos_export.CUTOVER_ALLOWLIST_PATH_ENV, str(path))
    assert pos_export._read_cutover_allowlist() == frozenset()


def test_historical_allowlist_holds_posted_id_and_rechecks_at_confirmation(
    repository, tmp_path, monkeypatch,
):
    history_ids = ("ALREADY-POSTED", "VERIFIED-UNPOSTED")
    repository.sync(current_batch(workbook(*(line(oid, "Shipping", HISTORICAL_TO) for oid in history_ids))))
    before = repository.read_snapshot()
    result = sync(repository, *(line(oid, "To Ship", HISTORICAL_TO) for oid in history_ids))
    assert not result.has_writes
    assert repository.read_snapshot() == before
    assert {row["order_id"] for row in view(repository).trackers} == set(history_ids)

    # The absent file keeps both historical IDs out, while new rows still import and export.
    path = tmp_path / "cutover.json"
    monkeypatch.setenv(pos_export.CUTOVER_ALLOWLIST_PATH_ENV, str(path))
    sync(repository, line("NEW-TRACKED", "To Ship", WEEK), line("NEW-ORDINARY", "Shipping", WEEK))
    sync(repository, line("NEW-TRACKED", "Shipping", WEEK))
    state = view(repository)
    assert state.selectable == {"NEW-TRACKED"}
    ordinary = pos_export.prepare_pos_export(state, (HISTORICAL_FROM, WEEK))
    carried = pos_export.prepare_pos_export(state, None, ("NEW-TRACKED",))
    assert (ordinary.base_quantity, ordinary.selected_quantity) == (2, 0)
    assert (carried.base_quantity, carried.selected_quantity) == (0, 2)

    write_cutover_allowlist(path, monkeypatch, "VERIFIED-UNPOSTED")
    state = view(repository)
    assert state.selectable == {"VERIFIED-UNPOSTED", "NEW-TRACKED"}
    with pytest.raises(CrossPlatformProductSummaryError, match="no longer eligible"):
        pos_export.prepare_pos_export(state, None, ("ALREADY-POSTED",))
    plan = pos_export.prepare_pos_export(state, None, ("VERIFIED-UNPOSTED",))
    assert {row.order_id for row in plan.summary.source_items} == {"VERIFIED-UNPOSTED"}

    request = pos_export.new_pos_request()
    write_cutover_allowlist(path, monkeypatch)
    with pytest.raises(CrossPlatformProductSummaryError, match="no longer eligible"):
        pos_export.confirm_pos_export(repository, plan, request, actor="synthetic")
    assert not pos_export.pos_history(repository)
    assert not view(repository).allocated

    write_cutover_allowlist(path, monkeypatch, "VERIFIED-UNPOSTED")
    batch = pos_export.confirm_pos_export(repository, plan, request, actor="synthetic")
    assert view(repository).allocated == {"VERIFIED-UNPOSTED"}
    files = pos_export.pos_history_files(repository, batch)
    write_cutover_allowlist(path, monkeypatch)
    assert pos_export.confirm_pos_export(repository, plan, request, actor="synthetic") == batch
    assert pos_export.pos_history_files(repository, batch) == files
    assert len(pos_export.pos_history(repository)) == 1


def test_exact_export_parity_recovery_and_overlap(tracked):
    repository, _ = tracked
    sync(repository, line("SAME-WEEK", "To Ship", WEEK))
    sync(repository, line("SAME-WEEK", "Shipping", WEEK),
         line("BASE", "Shipping", WEEK, second_item=True, qty=3, subtotal="11.40"),
         line("UNPAID", "Unpaid", WEEK), line("OPEN", "To Ship", WEEK))
    state = view(repository)
    with pytest.raises(CrossPlatformProductSummaryError, match="separate exports"):
        pos_export.prepare_pos_export(state, (WEEK, WEEK), ("SAME-WEEK",))
    ordinary = pos_export.prepare_pos_export(state, (WEEK, WEEK))
    carryover = pos_export.prepare_pos_export(state, None, ("EARLY", "SAME-WEEK", "SAME-WEEK"))
    assert (ordinary.base_quantity, ordinary.base_amount, ordinary.selected_quantity) == (3, Decimal("11.40"), 0)
    assert (carryover.base_quantity, carryover.selected_quantity, carryover.selected_amount) == (0, 4, Decimal("20.50"))

    def confirm(plan, request):
        return pos_export.confirm_pos_export(repository, plan, request, actor="synthetic")

    ordinary_request, carryover_request = pos_export.new_pos_request(), pos_export.new_pos_request()
    with ThreadPoolExecutor(max_workers=2) as pool:
        ordinary_result = pool.submit(confirm, ordinary, ordinary_request)
        carryover_result = pool.submit(confirm, carryover, carryover_request)
        ordinary_batch, carryover_batch = ordinary_result.result(), carryover_result.result()
    assert ordinary_batch != carryover_batch
    assert {row["batch_id"]: row["source"] for row in pos_export.pos_history(repository)} == {
        ordinary_batch: "Current period", carryover_batch: "Pending shipment carry-over",
    }

    payload_keys = []
    for plan, request, batch, sku, quantity, amount, order_ids in (
        (ordinary, ordinary_request, ordinary_batch, "SKU-2", 3, Decimal("11.40"), {"BASE"}),
        (carryover, carryover_request, carryover_batch, "SKU-1", 4, Decimal("20.50"), {"EARLY", "SAME-WEEK"}),
    ):
        json_bytes, pdf = pos_export.pos_history_files(repository, batch)
        data = json.loads(json_bytes, parse_float=Decimal)
        payload_keys.append((data.keys(), data["rows"][0].keys()))
        assert data["pos_customer"] == "jh02-shopee"
        assert data["execution_summary"]["report_quantity"] == quantity
        assert Decimal(data["execution_summary"]["amount"]) == amount
        assert {(r["seller_sku"], r["report_quantity"], Decimal(r["amount"])) for r in data["rows"]} == {
            (sku, quantity, amount),
        }
        extracted = " ".join(page.extract_text() for page in PdfReader(BytesIO(pdf)).pages)
        assert str(amount) in extracted and "Total Qty" in extracted
        assert re.search(rf"SKU: {sku}\b.*?\bAMOUNT\s+{quantity}\b", extracted, re.DOTALL)
        assert confirm(plan, request) == batch
        assert pos_export.pos_history_files(repository, batch) == (json_bytes, pdf)
        orders = pos_export.pos_history_orders(repository, batch)
        assert {(row["order_id"], row["selected"]) for row in orders} == {
            (order_id, bool(plan.selected)) for order_id in order_ids
        }
        with pytest.raises(CrossPlatformProductSummaryError, match="changed|no longer eligible"):
            confirm(plan, pos_export.new_pos_request())
    assert payload_keys[0] == payload_keys[1]
    with pytest.raises(DBAPIError, match="immutable"):
        with repository._engine.begin() as connection:
            connection.execute(text("DELETE FROM pos_export_batch_orders WHERE order_id = 'BASE'"))
    assert view(repository).allocated == {"BASE", "EARLY", "SAME-WEEK"}
    assert not pos_export.prepare_pos_export(view(repository), (HISTORICAL_FROM, WEEK)).summary.source_items
    sync(repository, line("BASE", "To Ship", WEEK, subtotal="11.40", qty=3, second_item=True))
    allocated_tracker = next(row for row in view(repository).trackers if row["order_id"] == "BASE")
    assert allocated_tracker["batch_id"] == ordinary_batch
    assert allocated_tracker["previous_status"] == "To Ship"
    assert "BASE" not in view(repository).selectable
    sync(repository, line("LATE-IN-WEEK", "Shipping", WEEK))
    assert "LATE-IN-WEEK" in {row["order_id"] for row in view(repository).holds}


@pytest.mark.parametrize("carryover", [False, True])
def test_stale_confirmation_generation_failure_and_concurrency(tracked, monkeypatch, carryover):
    repository, _ = tracked
    sync(repository, line("BASE", "Shipping", WEEK))
    period = None if carryover else (WEEK, WEEK)
    selection = ("EARLY",) if carryover else ()
    plan = pos_export.prepare_pos_export(view(repository), period, selection)
    with monkeypatch.context() as scoped:
        def fail(_summary):
            raise RuntimeError("Synthetic PDF generator failure")
        scoped.setattr(pos_export, "export_cross_platform_compact_barcode_pdf", fail)
        with pytest.raises(RuntimeError, match="Synthetic PDF"):
            pos_export.confirm_pos_export(repository, plan, uuid4(), actor="synthetic")
    assert not view(repository).allocated
    assert not pos_export.pos_history(repository)
    if carryover:
        sync(repository, line("EARLY", "Delivered", HISTORICAL_FROM))
    else:
        sync(repository, line("NEW-BASE", "Shipping", WEEK))
    with pytest.raises(CrossPlatformProductSummaryError, match="changed"):
        pos_export.confirm_pos_export(repository, plan, uuid4(), actor="synthetic")
    assert not view(repository).allocated
    fresh = pos_export.prepare_pos_export(view(repository), period, selection)

    def confirm(request):
        try:
            return pos_export.confirm_pos_export(repository, fresh, request, actor="synthetic")
        except CrossPlatformProductSummaryError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(confirm, [uuid4(), uuid4()]))
    assert sum(result is not None for result in results) == 1
    assert view(repository).allocated == ({"EARLY"} if carryover else {"BASE", "NEW-BASE"})
    assert len(pos_export.pos_history(repository)) == 1



def test_shipped_alias_with_identical_evidence_preserves_eligibility(tracked):
    repository, _ = tracked
    sync(repository, line("ALIAS", "To Ship", WEEK))
    shipping = line("ALIAS", "Shipping", WEEK)
    sync(repository, shipping)
    sync(repository, (shipping[0], "Shipped", *shipping[2:]))
    assert "ALIAS" in view(repository).selectable
    assert next(row for row in view(repository).trackers if row["order_id"] == "ALIAS")["raw_status"] == "Shipping"


def test_bundle_report_and_scan_quantity_stay_distinct(tracked):
    repository, _ = tracked
    sync(repository, line("BUNDLE-BASE", "Shipping", WEEK, qty=3, subtotal="10.20"),
         master_loader=lambda: _master(resolve_sku="9555208105145-2"))
    plan = pos_export.prepare_pos_export(view(repository), (WEEK, WEEK))
    batch = pos_export.confirm_pos_export(repository, plan, uuid4(), actor="synthetic")
    raw, pdf = pos_export.pos_history_files(repository, batch)
    row = json.loads(raw)["rows"][0]
    assert row["report_quantity"] == 3
    assert row["execution"]["scan_quantity"] == 6
    assert row["pos_components"][0]["barcode"] == "9555208105145"
    assert Decimal(row["pos_component_allocations"][0]["amount"]) == Decimal("10.20")
    pdf_text = PdfReader(BytesIO(pdf)).pages[0].extract_text()
    assert "POS QTY: 6" in pdf_text
    assert "9555208105145" in pdf_text
    assert "RM 10.20" in pdf_text


def test_declared_quantity_validates_repeated_lines_without_deduplication(repository):
    legitimate = line("QTY-PROVEN", "Shipping", WEEK)
    accidental = line("QTY-MISMATCH", "Shipping", WEEK)
    ambiguous = line("QTY-ABSENT", "Shipping", WEEK)
    raw = workbook(
        legitimate, legitimate, legitimate,
        accidental, accidental, ambiguous, ambiguous,
        line("QTY-INVALID", "Shipping", WEEK), line("QTY-ORDINARY", "Shipping", WEEK),
        declared_quantities={"QTY-PROVEN": 6, "QTY-MISMATCH": 2, "QTY-INVALID": "1.5"},
    )
    result = sync(repository, raw=raw)
    assert result.new_count == 2
    assert {review.order_id for review in result.conflicts} == {
        "QTY-MISMATCH", "QTY-ABSENT", "QTY-INVALID",
    }
    snapshot = repository.read_snapshot()
    assert [item.quantity for item in snapshot.items if item.order_id == "QTY-PROVEN"] == [2, 2, 2]
    plan = pos_export.prepare_pos_export(view(repository), (WEEK, WEEK))
    assert (plan.base_quantity, plan.base_amount) == (8, Decimal("41.00"))
    corrected = workbook(accidental, declared_quantities={"QTY-MISMATCH": 2})
    assert sync(repository, raw=corrected).new_count == 1
    assert "QTY-MISMATCH" not in {row["order_id"] for row in view(repository).holds}


@pytest.mark.parametrize("cancelled", [date(2027, 1, 2), "2027-01-02"])
def test_date_only_same_day_cancellation_preserves_precision(repository, cancelled):
    created = datetime.combine(WEEK, datetime.min.time())
    paid = created + timedelta(hours=1, minutes=15)
    assert sync(repository, line("DATE-ONLY", "Cancelled", WEEK,
                                 events=(paid, None, None, None, cancelled))).new_count == 1
    assert repository.read_snapshot().orders[0].order_status == "Cancelled"
    with repository._engine.connect() as connection:
        observed = connection.execute(text("""
            SELECT cancelled_at, evidence_metadata, decision
            FROM pos_to_ship_order_observations WHERE order_id = 'DATE-ONLY'
        """)).mappings().one()
    assert observed["cancelled_at"] is None
    assert observed["evidence_metadata"]["date_only"] == {"cancelled_at": "2027-01-02"}
    assert observed["decision"] == "ACCEPTED"
    assert not pos_export.prepare_pos_export(view(repository), (WEEK, WEEK)).summary.source_items


@pytest.mark.parametrize(("cancelled", "paid_offset"), [
    (date(2027, 1, 2), timedelta(days=1, hours=1)),
    (datetime(2027, 1, 2, 0, 30), timedelta(hours=1)),
])
def test_contradictory_cancellation_does_not_lock_current(repository, cancelled, paid_offset):
    created = datetime.combine(WEEK, datetime.min.time())
    sync(repository, line("CANCEL-REVIEW", "To Ship", WEEK))
    paid = created + paid_offset
    result = sync(repository, line("CANCEL-REVIEW", "Cancelled", WEEK,
                                   events=(paid, None, None, None, cancelled)))
    assert not result.has_writes
    assert repository.read_snapshot().orders[0].order_status == "To Ship"
    assert "Cancellation precedes order payment" in view(repository).trackers[0]["reason"]
    assert sync(repository, line("CANCEL-REVIEW", "Shipping", WEEK)).updated_count == 1
    assert view(repository).selectable == {"CANCEL-REVIEW"}


def test_incomplete_completion_does_not_advance_current_and_shipping_recovers(repository):
    created = datetime.combine(WEEK, datetime.min.time())
    sync(repository, line("COMPLETE-REVIEW", "To Ship", WEEK))
    paid = created + timedelta(hours=1)
    shipped = created + timedelta(hours=12)
    result = sync(repository, line("COMPLETE-REVIEW", "Completed", WEEK,
                                   events=(paid, shipped, None, None, None)))
    assert not result.has_writes
    assert repository.read_snapshot().orders[0].order_status == "To Ship"
    assert not view(repository).selectable
    assert sync(repository, line("COMPLETE-REVIEW", "Shipping", WEEK)).updated_count == 1
    assert view(repository).selectable == {"COMPLETE-REVIEW"}


def test_legacy_invalid_sales_never_allocate(repository):
    from dataclasses import replace

    raw = workbook(line("LEGACY-BAD-AMOUNT", "Shipping", WEEK))
    pending = current_batch(raw)
    repository.sync(replace(pending, items=tuple(
        replace(row, product_subtotal=Decimal("-0.01")) for row in pending.items
    )))
    sync(repository, line("VALID-ORDINARY", "Shipping", WEEK))
    state = view(repository)
    assert {row["order_id"] for row in state.holds} == {"LEGACY-BAD-AMOUNT"}
    plan = pos_export.prepare_pos_export(state, (WEEK, WEEK))
    assert {row.order_id for row in plan.summary.source_items} == {"VALID-ORDINARY"}
    request = uuid4()
    with repository._engine.begin() as connection:
        connection.execute(text("""
            UPDATE full_order_current_items SET product_subtotal = -0.01 WHERE order_id = 'VALID-ORDINARY'
        """))
    with pytest.raises(CrossPlatformProductSummaryError, match="Order data changed"):
        pos_export.confirm_pos_export(repository, plan, request, actor="synthetic")
    assert not pos_export.pos_history(repository) and not view(repository).allocated


def test_declared_quantity_must_be_consistent_across_the_rows():
    headers = NATIVE_HEADERS
    declared_column = headers.index("No of product in order")
    fields = HEADERS + tuple(EVENT_HEADERS.values())
    facts = dict(zip(fields, line("QTY-DISAGREES", "Shipping", WEEK), strict=True))
    first = [facts.get(header) for header in headers]
    second = first.copy()
    first[declared_column], second[declared_column] = 4, 2
    raw = _workbook_bytes((first, second), headers=headers)
    _, parsed = inspect_shopee_full_order_upload(raw, source_filename="synthetic-quantity.xlsx")
    evidence = read_order_evidence(raw, parsed)["QTY-DISAGREES"]
    assert evidence.declared_quantity is None
    assert "inconsistent" in evidence.quantity_issue


def test_shipped_multiset_permutation_preserves_pos_eligibility_and_multiplicity(repository):
    order_id = "VALID-PERMUTATION"
    declared = {order_id: 5}
    pending = line(order_id, "To Ship", WEEK)
    pending_other = line(order_id, "To Ship", WEEK, qty=1, subtotal="4.00", second_item=True)
    sync(repository, raw=workbook(pending, pending, pending_other, declared_quantities=declared))
    shipped = line(order_id, "Shipping", WEEK)
    shipped_other = line(order_id, "Shipping", WEEK, qty=1, subtotal="4.00", second_item=True)
    sync(repository, raw=workbook(shipped, shipped, shipped_other, declared_quantities=declared))
    before = repository.read_snapshot()
    result = sync(repository, raw=workbook(shipped_other, shipped, shipped, declared_quantities=declared))
    assert result.unchanged_count == 1 and not result.conflicts
    assert repository.read_snapshot() == before
    assert view(repository).selectable == {order_id}
    plan = pos_export.prepare_pos_export(view(repository), None, (order_id,))
    assert (plan.base_quantity, plan.selected_quantity, plan.selected_amount) == (0, 5, Decimal("24.50"))


@pytest.mark.parametrize("old_status", ["To Ship", "Unpaid"])
def test_stale_post_cutover_pending_cannot_move_an_ordinary_shipment_to_carryover(repository, old_status):
    sync(repository, line("ORDINARY-SHIPPED", "Shipping", WEEK))
    before = pos_export.ordinary_product_summary(view(repository), (WEEK, WEEK))
    assert {item.order_id for item in before.source_items} == {"ORDINARY-SHIPPED"}
    sync(repository, line("ORDINARY-SHIPPED", old_status, WEEK))
    state = view(repository)
    assert "ORDINARY-SHIPPED" not in {row["order_id"] for row in state.trackers}
    assert "ORDINARY-SHIPPED" not in state.selectable
    assert pos_export.ordinary_product_summary(state, (WEEK, WEEK)) == before
    with repository._engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM pos_to_ship_order_observations WHERE decision='STALE'")) == 1


def _group_lines(prefix, status, count, quantity, cents):
    """Synthetic order IDs, preserving only aggregate reconciliation controls."""
    return tuple(
        line(f"{prefix}-{index:03}", status, HISTORICAL_FROM + timedelta(days=index % 7),
             qty=quantity // count + (index < quantity % count),
             subtotal=str(Decimal(cents // count + (index < cents % count)) / 100))
        for index in range(count)
    )


def _update_status(rows, status):
    return tuple(line(row[0], status, row[3].date(), qty=row[8], subtotal=row[9])
                 for row in rows)


def test_realistic_week_controls_567_order_cutover_and_no_duplicate_export(repository, tmp_path, monkeypatch):
    # All IDs are fabricated; only the reviewed aggregate controls are used.
    settled = _group_lines("SETTLED", "Shipping", 126, 239, 524571)
    posted = (*settled, *_group_lines("POSTED", "Shipping", 285, 581, 1368523))
    posted_cancel = _group_lines("POSTED-CANCEL", "Shipping", 1, 1, 1752)
    posted_unpaid_cancel = _group_lines("POSTED-UNPAID-CANCEL", "Unpaid", 2, 2, 7014)
    posted_unpaid_pending = _group_lines("POSTED-UNPAID-PENDING", "Unpaid", 1, 4, 4441)
    ready = _group_lines("READY", "To Ship", 106, 279, 730592)
    still_pending = _group_lines("PENDING", "To Ship", 2, 9, 18573)
    pending_cancel = _group_lines("PENDING-CANCEL", "To Ship", 1, 2, 1960)
    old_cancel = _group_lines("CANCELLED", "Cancelled", 43, 75, 203376)
    old = (*posted, *posted_cancel, *posted_unpaid_cancel, *posted_unpaid_pending,
           *ready, *still_pending, *pending_cancel, *old_cancel)
    assert len(old) == 567
    # Existing committed Current from before rollout, without any tracker rows.
    assert repository.sync(current_batch(workbook(*old))).new_count == 567
    assert not view(repository).trackers

    from src.invoice_app.services.financial_fact_poc import FactSnapshot, OrderFact, build_fact_report
    from src.invoice_app.services.shopee_analysis import AnalysisDateBasis, ShopeeAnalysisFilters, ReconciliationStatus

    released = {row[0]: Decimal(337088 // 126 + (i < 337088 % 126)) / 100
                for i, row in enumerate(settled)}
    initial = repository.read_snapshot()
    initial_items = initial.items_by_identity()
    facts = tuple(
        OrderFact(order.market, order.order_id, order.order_created_date,
                  "AVAILABLE" if order.order_id in released else "MISSING_STATEMENT",
                  date(2026, 12, 28) if order.order_id in released else None,
                  released.get(order.order_id), 2 if order.order_id in released else 0,
                  released[order.order_id] - sum(item.product_subtotal for item in initial_items[(order.market, order.order_id)])
                  if order.order_id in released else Decimal("0"), Decimal("0"), Decimal("0"),
                  released[order.order_id] - sum(item.product_subtotal for item in initial_items[(order.market, order.order_id)])
                  if order.order_id in released else Decimal("0"))
        for order in initial.orders
    )
    filters = ShopeeAnalysisFilters(AnalysisDateBasis.ORDER_CREATED, HISTORICAL_FROM, HISTORICAL_TO)
    def analysis(snapshot):
        return build_fact_report(FactSnapshot("shopee_my", snapshot, facts, (), (), 1), filters)
    prior_report = analysis(initial)
    assert (prior_report.total_orders, prior_report.units_sold, prior_report.product_sales) == (
        412, 821, Decimal("18948.46"))
    write_cutover_allowlist(tmp_path / "cutover.json", monkeypatch,
                            *(row[0] for row in (*ready, *still_pending, *pending_cancel)))
    latest = (
        *posted, *_update_status(posted_cancel, "Cancelled"),
        *_update_status(posted_unpaid_cancel, "Cancelled"),
        *_update_status(posted_unpaid_pending, "To Ship"),
        *_update_status(ready, "Shipping"), *still_pending,
        *_update_status(pending_cancel, "Cancelled"), *old_cancel,
    )
    result = sync(repository, *latest)
    assert {row.order_id for row in result.conflicts} == {posted_cancel[0][0]}
    assert result.status_only_count == 1
    state = view(repository)
    assert len(state.current.orders) == 567
    assert len(state.trackers) == 112  # 109 original To Ship + 3 original Unpaid
    assert state.selectable == {row[0] for row in ready}
    assert state.historical_review == {row[0] for row in (*posted_unpaid_cancel, *posted_unpaid_pending)}
    assert all(row["canonical_status"] != "UNPAID" for row in state.trackers)
    assert next(row for row in state.trackers if row["order_id"] == posted_unpaid_pending[0][0])["previous_status"] == "Unpaid"
    assert next(row for row in state.holds if row["order_id"] == posted_cancel[0][0])["raw_status"] == "Cancelled"
    ordinary = pos_export.ordinary_product_summary(state, (HISTORICAL_FROM, HISTORICAL_TO))
    carry = pos_export.prepare_pos_export(state, None, tuple(state.selectable))
    ordinary_ids = {row.order_id for row in ordinary.source_items}
    carry_ids = {row.order_id for row in carry.summary.source_items}
    assert not ordinary_ids & carry_ids
    assert len(ordinary_ids) == 411 and len(carry_ids) == 106
    assert carry.selected_quantity == 279 and carry.selected_amount == Decimal("7305.92")
    assert sum(row.quantity for row in ordinary.product_rows) + carry.selected_quantity == 1099
    assert sum(row.amount for row in ordinary.product_rows) + carry.selected_amount == Decimal("26236.86")
    final_report = analysis(state.current)
    assert (final_report.total_orders, final_report.units_sold, final_report.product_sales) == (
        517, 1099, Decimal("26236.86"))
    for report in (prior_report, final_report):
        assert report.settled_orders == 126
        assert report.released_amount == report.expected_released_amount == Decimal("3370.88")
        assert report.reconciliation_counts[ReconciliationStatus.MISMATCH] == 0
        assert report.reconciliation_counts[ReconciliationStatus.RECONCILED] == 126
    # Same old upload cannot regress status, re-add a shipped ordinary order,
    # or resurrect a cancellation.
    sync(repository, *old)
    assert view(repository).selectable == carry_ids
    assert pos_export.ordinary_product_summary(view(repository), (HISTORICAL_FROM, HISTORICAL_TO)) == ordinary
    request = pos_export.new_pos_request()
    batch_id = pos_export.confirm_pos_export(repository, carry, request, actor="synthetic")
    frozen = pos_export.pos_history_files(repository, batch_id)
    assert pos_export.confirm_pos_export(repository, carry, request, actor="synthetic") == batch_id
    assert pos_export.pos_history_files(repository, batch_id) == frozen
    assert view(repository).selectable == set()
    assert pos_export.ordinary_product_summary(view(repository), (HISTORICAL_FROM, HISTORICAL_TO)) == ordinary


@pytest.mark.parametrize("intermediate", [None, "To Ship"])
def test_new_unpaid_remains_tracking_identity_after_shipment(repository, intermediate):
    raw = workbook(line("NEW-UNPAID", "Unpaid", WEEK))
    assert sync(repository, raw=raw).new_count == 1
    state = view(repository)
    assert state.trackers[0]["canonical_status"] == "UNPAID"
    assert not state.selectable
    if intermediate:
        assert sync(repository, line("NEW-UNPAID", intermediate, WEEK)).updated_count == 1
    assert sync(repository, line("NEW-UNPAID", "Shipping", WEEK)).updated_count == 1
    state = view(repository)
    assert state.selectable == {"NEW-UNPAID"}
    assert not pos_export.ordinary_product_summary(state, (WEEK, WEEK)).source_items
    sync(repository, raw=raw)
    assert view(repository).selectable == {"NEW-UNPAID"}


def test_post_export_verified_cancel_keeps_frozen_batch_and_visible_review(repository):
    sync(repository, line("EXPORTED", "Unpaid", WEEK))
    sync(repository, line("EXPORTED", "Shipping", WEEK))
    state = view(repository)
    plan = pos_export.prepare_pos_export(state, None, ("EXPORTED",))
    batch = pos_export.confirm_pos_export(repository, plan, pos_export.new_pos_request(), actor="synthetic")
    before = repository.read_snapshot()
    frozen = pos_export.pos_history_files(repository, batch)
    result = sync(repository, line("EXPORTED", "Cancelled", WEEK))
    assert result.status_only_count == 1
    state = view(repository)
    assert state.current.items == before.items
    assert state.current.orders[0].order_status == "Cancelled"
    assert state.trackers[0]["decision"] == "REVIEW"
    assert state.trackers[0]["batch_id"] == batch
    assert not state.selectable
    assert pos_export.pos_history_files(repository, batch) == frozen
    assert sync(repository, line("EXPORTED", "Delivered", WEEK)).conflicts
    assert view(repository).current.orders[0].order_status == "Cancelled"
    assert view(repository).trackers[0]["raw_status"] == "Cancelled"
    # A revised cancelled workbook cannot mutate the frozen shipment items.
    assert sync(repository, line("EXPORTED", "Cancelled", WEEK, subtotal="10.26")).conflicts
    assert view(repository).current.items == before.items
    assert pos_export.pos_history_files(repository, batch) == frozen


def test_disputed_after_shipment_cancel_blocks_ordinary_download_without_rewriting(repository):
    sync(repository, line("ORDINARY", "Shipping", WEEK))
    before = repository.read_snapshot()
    result = sync(repository, line("ORDINARY", "Cancelled", WEEK, subtotal="10.26"))
    assert result.conflicts
    state = view(repository)
    assert state.current == before
    assert state.holds[0]["raw_status"] == "Cancelled"
    assert not pos_export.ordinary_product_summary(state, (WEEK, WEEK)).source_items

@pytest.mark.parametrize("legacy_shipped", [False, True])
def test_legacy_accepted_unpaid_without_tracking_never_becomes_ordinary(repository, legacy_shipped):
    sync(repository, line("LEGACY", "Unpaid", WEEK))
    if legacy_shipped:
        sync(repository, line("LEGACY", "Shipping", WEEK))
    # Simulate the previous version's absent registration, not a production migration.
    with repository._engine.begin() as connection:
        connection.execute(text("DELETE FROM pos_to_ship_order_tracking WHERE order_id='LEGACY'"))
    state = view(repository)
    assert not state.trackers
    assert state.holds[0]["pending_registration"]
    assert not pos_export.ordinary_product_summary(state, (WEEK, WEEK)).source_items
    next_status = "Delivered" if legacy_shipped else "Shipping"
    sync(repository, line("LEGACY", next_status, WEEK))
    state = view(repository)
    assert {row["order_id"] for row in state.trackers} == {"LEGACY"}
    assert not pos_export.ordinary_product_summary(state, (WEEK, WEEK)).source_items
    assert state.selectable == (set() if legacy_shipped else {"LEGACY"})
    if legacy_shipped:
        assert "verify any prior POS entry" in state.trackers[0]["reason"]
