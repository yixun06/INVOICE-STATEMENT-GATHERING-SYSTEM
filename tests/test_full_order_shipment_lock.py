from dataclasses import replace
from datetime import date
from decimal import Decimal
from io import BytesIO
import json
from types import SimpleNamespace

import pytest
from pypdf import PdfReader
from sqlalchemy import event

from src.invoice_app.repositories.postgres_full_order_current_repository import (
    PostgresFullOrderCurrentRepository,
)
from src.invoice_app.repositories.shopee_full_order_current_repository import (
    FullOrderSyncStatus,
    ShopeeFullOrderCurrentRepository,
)
from src.invoice_app.services.cross_platform_compact_barcode_json import (
    export_cross_platform_compact_barcode_json,
)
from src.invoice_app.services.cross_platform_compact_barcode_pdf import (
    export_cross_platform_compact_barcode_pdf,
)
from src.invoice_app.services.cross_platform_product_summary import (
    CrossPlatformDateType,
    PostgresMyCrossPlatformProductSummaryReader,
    build_cross_platform_product_summary,
)
from src.invoice_app.services.market_context import SHOPEE_MY, SHOPEE_SG
from src.invoice_app.services.shopee_full_order_adapter import full_order_snapshot_hash
from src.invoice_app.services.shopee_full_order_import import (
    commit_shopee_full_order_review,
    review_shopee_full_order_upload,
)
from src.invoice_app.services.uat2_persistence_schema import STATEMENT_DATA_HEADERS
from tests.test_postgres_full_order_runtime import _batch, _repository
from tests.test_shopee_full_order_sync import _Gateway, _master, _rows, _workbook_bytes


def _change_order(batch, **changes):
    return replace(batch, orders=(replace(batch.orders[0], **changes),))


@pytest.fixture(params=["postgres_runtime", "sheets"])
def repo(request):
    if request.param == "postgres_runtime":
        return _repository()
    return ShopeeFullOrderCurrentRepository(spreadsheet_id="synthetic", gateway=_Gateway())


@pytest.mark.parametrize("shipment_status", ["Shipped", "Completed"])
def test_first_shipment_keeps_the_validated_incoming_snapshot(repo, shipment_status):
    waiting = _batch(status="To Ship", resolve_sku="old mapping")
    assert repo.sync(waiting).new_count == 1
    amended = _batch(status="To Ship", subtotal="5.50", resolve_sku="edited mapping")
    assert repo.sync(amended).updated_count == 1
    assert repo.read_snapshot().items[0].resolve_sku == "old mapping"

    shipment = _batch(status=shipment_status, subtotal="4.50", resolve_sku="shipment mapping")
    shipment = replace(shipment, items=(replace(shipment.items[0], quantity=3), shipment.items[1]))
    preview = repo.classify(shipment)
    assert preview == repo.sync(shipment)
    assert preview.updated_count == 1 and not preview.conflicts
    locked = repo.read_snapshot()
    assert locked.items == tuple(replace(item, resolve_sku="old mapping") for item in shipment.items)
    assert locked.orders[0].order_status == shipment_status
    assert repo.sync(amended).decisions[0].status is FullOrderSyncStatus.CONFLICT
    assert repo.read_snapshot() == locked


@pytest.mark.parametrize("next_status", ["To Ship", "Shipped", "Completed"])
def test_pre_shipment_removal_preserves_existing_no_deletion_boundary(repo, next_status):
    repo.sync(_batch(status="To Ship"))
    before = repo.read_snapshot()
    incoming = _batch(status=next_status, items=1)
    preview = repo.classify(incoming)
    assert preview == repo.sync(incoming)
    assert not preview.has_writes and preview.conflicts
    assert repo.read_snapshot() == before


@pytest.mark.parametrize("incoming_status", [
    "To Ship", "Cancelled", "Canceled", "Return / Refund", "Completed with adjustments",
    "Shipping", "Unknown Later Status",
])
def test_unsafe_status_keeps_the_entire_locked_snapshot(repo, incoming_status):
    batch = _batch(status="Delivered")
    repo.sync(batch)
    before = repo.read_snapshot()
    incoming = _change_order(batch, order_status=incoming_status)
    result = repo.sync(incoming)
    assert result == repo.classify(incoming)
    assert not result.has_writes and result.conflicts[0].incoming_status == incoming_status
    assert repo.read_snapshot() == before


@pytest.mark.parametrize("shipment_status", [
    "Shipping", "Shipped", "To Receive", "Delivered", "Order Received",
    "Order Received, but buyer can raise return/refund until 2026-10-29",
])
def test_recognized_shipment_advances_to_completed_with_matching_items(repo, shipment_status):
    batch = _batch(status=shipment_status, resolve_sku="9555208010555-2")
    repo.sync(batch)
    before = repo.read_snapshot()
    completed = _change_order(batch, order_status="Completed", source_file="later.xlsx")
    result = repo.sync(completed)
    assert result.status_only_count == 1 and not result.conflicts
    assert repo.read_snapshot().items == before.items
    assert repo.sync(completed).unchanged_count == 1


@pytest.mark.parametrize("change", ["quantity", "sku", "price", "add", "remove", "reorder"])
def test_forward_status_with_item_mismatch_keeps_locked_facts_and_never_rewrites(repo, change):
    shipment = _batch(status="Shipped", resolve_sku="9555208010555-2")
    repo.sync(shipment)
    before = repo.read_snapshot()
    first, second = shipment.items
    changed_items = {
        "quantity": (replace(first, quantity=3), second),
        "sku": (replace(first, resolved_seller_sku="DIFFERENT", nav="OTHER-NAV"), second),
        "price": (replace(first, unit_price=Decimal("7.50")), second),
        "add": (first, second, replace(second, item_index=2)),
        "remove": (first,),
        "reorder": (replace(second, item_index=0), replace(first, item_index=1)),
    }[change]
    incoming = replace(_change_order(shipment, order_status="Completed"), items=changed_items)
    preview = repo.classify(incoming)
    assert preview == repo.sync(incoming)
    assert preview.status_only_count == 1 and len(preview.conflicts) == 1
    assert preview.updated_count == 0
    after = repo.read_snapshot()
    assert after.items == before.items
    retained_hash = full_order_snapshot_hash(
        market=before.orders[0].market, order_id=before.orders[0].order_id,
        order_status="Completed", order_created_date=before.orders[0].order_created_date,
        items=before.items,
    )
    assert after.orders == (replace(before.orders[0], order_status="Completed", snapshot_hash=retained_hash),)
    replay = repo.sync(incoming)
    assert not replay.has_writes and replay.conflicts[0].status is FullOrderSyncStatus.CONFLICT
    assert repo.read_snapshot() == after
    if isinstance(repo, ShopeeFullOrderCurrentRepository):
        assert repo._gateway.write_count == 2
        assert all(request["updateCells"]["range"]["sheetId"] == 101 for request in repo._gateway.last_requests)


@pytest.mark.parametrize("change", ["date", "refund"])
def test_mismatched_order_date_or_refund_signal_holds_even_forward_status(repo, change):
    source = _batch(status="Shipped")
    repo.sync(source)
    locked = repo.read_snapshot()
    incoming = _change_order(source, order_status="Completed")
    if change == "date":
        incoming = _change_order(incoming, order_created_date=date(2026, 10, 2))
    else:
        incoming = replace(incoming, items=(replace(source.items[0], return_refund_status="Refunded"), source.items[1]))
    result = repo.sync(incoming)
    assert not result.has_writes
    assert ("creation date" if change == "date" else "Return/refund") in " ".join(result.conflicts[0].review_reasons)
    assert repo.read_snapshot() == locked


def test_xlsx_preview_and_commit_use_the_same_shipment_policy(repo):
    master = _master(resolve_sku="9555208010555-2")
    original = review_shopee_full_order_upload(
        _workbook_bytes(_rows("Shipped")), source_filename="shipment.xlsx",
        market=SHOPEE_MY, product_master=master, repository=repo,
    )
    assert commit_shopee_full_order_review(original, load_product_master=lambda: master, repository=repo).new_count == 1
    row = list(_rows("Completed")[0])
    row[8] = 20
    review = review_shopee_full_order_upload(
        _workbook_bytes([row]), source_filename="later.xlsx", market=SHOPEE_MY,
        product_master=master, repository=repo,
    )
    assert review.ready and review.sync_preview.status_only_count == 1 and review.sync_preview.conflicts
    assert review.sync_preview == commit_shopee_full_order_review(
        review, load_product_master=lambda: master, repository=repo,
    )


def test_unknown_source_status_does_not_establish_a_shipment_lock(repo):
    batch = _batch(status="Completed with adjustments")
    assert repo.sync(batch).new_count == 1
    shipment = _batch(status="Completed", subtotal="5.00")
    assert repo.sync(shipment).updated_count == 1
    assert repo.read_snapshot().items == shipment.items


def test_postgres_status_only_keeps_pos_exports_and_market_data_and_runs_fact_hook(monkeypatch):
    my_repo = _repository()
    sg_repo = PostgresFullOrderCurrentRepository(engine=my_repo._engine, market_context=SHOPEE_SG)
    my_batch = _batch(status="Shipped", items=1, subtotal="5.00", resolve_sku="9555208010555-2")
    sg_batch = replace(
        _change_order(my_batch, market=SHOPEE_SG.key.value),
        items=(replace(my_batch.items[0], market=SHOPEE_SG.key.value, quantity=3),),
    )
    my_repo.sync(my_batch)
    sg_repo.sync(sg_batch)
    sg_before = sg_repo.read_snapshot()
    current_day = my_batch.orders[0].order_created_date
    payout_day = date(2026, 10, 8)
    statement_order = dict(
        record_type="ORDER", platform=SHOPEE_MY.persisted_platform, validation_status="PASSED",
        commit_status="COMMITTED", order_id=my_batch.orders[0].order_id,
        payout_completed_date=payout_day.isoformat(), total_released_amount="4.00",
    )
    statement_rows = (tuple(statement_order.get(header, "") for header in STATEMENT_DATA_HEADERS),)
    reader = PostgresMyCrossPlatformProductSummaryReader(
        spreadsheet_id="synthetic", full_order_repository=my_repo,
        statement_repository=SimpleNamespace(reporting_statement_data_rows=lambda: statement_rows),
    )

    def exports(snapshot, date_type, day):
        summary = build_cross_platform_product_summary(
            snapshot, date_type=date_type, from_date=day, to_date=day,
        )
        payload = export_cross_platform_compact_barcode_json(summary)
        pdf = PdfReader(BytesIO(export_cross_platform_compact_barcode_pdf(summary)))
        return payload, tuple(page.extract_text() for page in pdf.pages)

    pos_before = exports(reader.load_order_created_snapshot(), CrossPlatformDateType.ORDER_CREATED, current_day)
    payout_before = exports(reader.load_payout_snapshot(), CrossPlatformDateType.PAYOUT, payout_day)
    payload = json.loads(pos_before[0])
    assert {metric["label"]: metric["value"] for metric in payload["metrics"]}["Total Amount"] == "RM 5.00"
    assert payload["rows"][0]["pos_components"][0]["scan_quantity"] == 2
    statements = []
    event.listen(my_repo._engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
    fact_calls = []
    monkeypatch.setattr(my_repo, "_sync_disposable_fact_after_commit", lambda: fact_calls.append(
        my_repo.read_snapshot().orders[0].order_status
    ))
    incoming = replace(
        _change_order(my_batch, order_status="Completed"),
        items=(replace(my_batch.items[0], quantity=9, product_subtotal=Decimal("40.00")),),
    )

    assert my_repo.sync(incoming).status_only_count == 1
    assert my_repo.sync(incoming).conflicts and fact_calls == ["Completed"]
    assert sg_repo.read_snapshot() == sg_before
    assert exports(reader.load_order_created_snapshot(), CrossPlatformDateType.ORDER_CREATED, current_day) == pos_before
    assert exports(reader.load_payout_snapshot(), CrossPlatformDateType.PAYOUT, payout_day) == payout_before
    writes = [sql for sql in statements if sql.startswith(("UPDATE", "INSERT", "DELETE"))]
    assert len(writes) == 1 and writes[0].startswith(
        "UPDATE full_order_current_orders SET order_status=?, snapshot_hash=?"
    )
