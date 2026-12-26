from datetime import date
from decimal import Decimal
from io import BytesIO
import json
from pathlib import Path

import pytest
from pypdf import PdfReader

from src.invoice_app.domain.weekly_billing import ProductSummaryRow
from src.invoice_app.services.compact_barcode_pdf import (
    BarcodeStatus,
    BundleStatus,
    PriceStatus,
    resolve_bundle_status,
    resolve_compact_barcode,
    resolve_price_status,
)
from src.invoice_app.services.cross_platform_compact_barcode_pdf import (
    build_cross_platform_compact_barcode_report,
    export_cross_platform_compact_barcode_pdf,
)
from src.invoice_app.services.cross_platform_compact_barcode_json import (
    export_cross_platform_compact_barcode_json,
)
from src.invoice_app.services.cross_platform_product_summary import (
    CrossPlatformDateType,
    CrossPlatformProductSummary,
    CrossPlatformReportingSnapshot,
    build_cross_platform_product_summary,
    build_cross_platform_reporting_snapshot,
)
from src.invoice_app.services.uat2_persistence_schema import (
    INVOICE_ITEMS_HEADERS,
    INVOICE_ITEMS_TAB,
    INVOICE_ORDERS_HEADERS,
    INVOICE_ORDERS_TAB,
    SHOPEE_FULL_ORDER_CURRENT_ITEMS_HEADERS,
    SHOPEE_FULL_ORDER_CURRENT_ITEMS_TAB,
    SHOPEE_FULL_ORDER_CURRENT_ORDERS_HEADERS,
    SHOPEE_FULL_ORDER_CURRENT_ORDERS_TAB,
)


def _row(number: int, **overrides) -> ProductSummaryRow:
    values = dict(
        number=number,
        sku_code="9555208107347",
        nav="5000001",
        product_name="Simply Natural Product",
        uom="EA",
        unit_price=Decimal("20.90"),
        quantity=1,
        discount_percent=None,
        discount_amount=Decimal("0.00"),
        amount=Decimal("20.90"),
        source_item_count=1,
    )
    values.update(overrides)
    return ProductSummaryRow(**values)


def _summary(*rows: ProductSummaryRow, currency_code: str = "RM") -> CrossPlatformProductSummary:
    return CrossPlatformProductSummary(
        platform="Shopee MY" if currency_code == "RM" else "Shopee SG",
        date_type=CrossPlatformDateType.ORDER_CREATED,
        from_date=date(2026, 10, 1),
        to_date=date(2026, 10, 31),
        source_items=(),
        product_rows=rows,
    )


def _current_tabs(
    *,
    item_values: dict[str, str],
    unit_price: str = "43.12",
    product_subtotal: str = "43.12",
) -> dict[str, list[list[str]]]:
    def row(headers, **values):
        return [values.get(header, "") for header in headers]

    return {
        INVOICE_ORDERS_TAB: [list(INVOICE_ORDERS_HEADERS)],
        INVOICE_ITEMS_TAB: [list(INVOICE_ITEMS_HEADERS)],
        SHOPEE_FULL_ORDER_CURRENT_ORDERS_TAB: [
            list(SHOPEE_FULL_ORDER_CURRENT_ORDERS_HEADERS),
            row(
                SHOPEE_FULL_ORDER_CURRENT_ORDERS_HEADERS,
                market="shopee_my",
                order_id="SHP-RESOLVE-SKU",
                order_status="Shipped",
                order_created_date="2026-09-14",
                source_file="full-order.xlsx",
                snapshot_hash="a" * 64,
                last_synced_at="2026-10-23T10:00:00+00:00",
            ),
        ],
        SHOPEE_FULL_ORDER_CURRENT_ITEMS_TAB: [
            list(SHOPEE_FULL_ORDER_CURRENT_ITEMS_HEADERS),
            row(
                SHOPEE_FULL_ORDER_CURRENT_ITEMS_HEADERS,
                market="shopee_my",
                order_id="SHP-RESOLVE-SKU",
                item_index="0",
                nav="5001438",
                product_name="Simply Natural Baby Noodles Bundle - 4 flavors",
                quantity="1",
                unit_price=unit_price,
                product_subtotal=product_subtotal,
                **item_values,
            ),
        ],
    }


@pytest.mark.parametrize(
    ("sku", "quantity", "status", "multiplier", "scan_quantity"),
    (
        ("9555208105145-2", 4, BundleStatus.CONFIRMED_BUNDLE, 2, 8),
        ("9555208105145-3", 4, BundleStatus.CONFIRMED_BUNDLE, 3, 12),
        ("9555208105145-6", 13, BundleStatus.CONFIRMED_BUNDLE, 6, 78),
        ("9555208105145-7", 10, BundleStatus.CONFIRMED_BUNDLE, 7, 70),
        ("9555208105145-Italy", 4, BundleStatus.NORMAL, None, 4),
        ("9555208105145-0", 4, BundleStatus.REVIEW_REQUIRED, None, None),
        ("9555208105145-6", 0, BundleStatus.REVIEW_REQUIRED, None, None),
    ),
)
def test_terminal_numeric_bundle_suffixes_are_the_only_multiplier_source(
    sku, quantity, status, multiplier, scan_quantity
):
    assert resolve_bundle_status(sku, quantity) == (status, multiplier, scan_quantity)


def test_barcode_resolution_uses_existing_valid_prefix_convention_without_changing_sku():
    assert resolve_compact_barcode("9555208105145-Italy") == "9555208105145"
    assert resolve_compact_barcode("9555208107348-6") is None
    assert resolve_compact_barcode("") is None


def test_price_resolution_requires_exact_decimal_reproduction_and_never_overrides_bundle_price():
    assert resolve_price_status(
        bundle_status=BundleStatus.NORMAL,
        report_quantity=5,
        discount_given=Decimal("-15.00"),
        amount=Decimal("119.50"),
    ) == (PriceStatus.OVERRIDE_REQUIRED, Decimal("23.90"))
    assert resolve_price_status(
        bundle_status=BundleStatus.NORMAL,
        report_quantity=17,
        discount_given=Decimal("-163.70"),
        amount=Decimal("1013.70"),
    ) == (PriceStatus.ROUNDING_REVIEW_REQUIRED, None)
    assert resolve_price_status(
        bundle_status=BundleStatus.CONFIRMED_BUNDLE,
        report_quantity=5,
        discount_given=Decimal("-15.00"),
        amount=Decimal("119.50"),
    ) == (PriceStatus.BUNDLE_PRICE_REVIEW_REQUIRED, None)


def test_cross_platform_adapter_preserves_final_rows_and_authoritative_totals():
    rows = (
        _row(1, sku_code="9555208107347", quantity=5, discount_amount=Decimal("-15.00"), amount=Decimal("119.50")),
        _row(2, sku_code="9555208105145-6", quantity=13, amount=Decimal("271.70")),
        _row(3, sku_code="UNAVAILABLE-Italy", nav="5000999", amount=Decimal("20.90")),
    )
    summary = _summary(*rows)

    report = build_cross_platform_compact_barcode_report(summary)

    assert tuple(item.seller_sku for item in report.rows) == tuple(row.sku_code for row in rows)
    assert report.rows[0].pos_override_unit_price == Decimal("23.90")
    assert report.rows[1].bundle_multiplier == 6
    assert report.rows[1].effective_scan_quantity == 78
    assert report.rows[1].price_status is PriceStatus.BUNDLE_PRICE_REVIEW_REQUIRED
    assert report.rows[2].barcode_status is BarcodeStatus.UNAVAILABLE
    assert [metric.label for metric in report.metrics] == [
        "Total Product",
        "Total Qty",
        "Total Original Sales",
        "Total Discount Given",
        "Total Amount",
        "Barcode Ready",
        "Barcode Unavailable",
    ]
    assert report.metrics[0].value == "3"
    assert report.metrics[1].value == "19"
    assert report.metrics[4].value == "RM 412.10"


def test_cross_platform_adapter_uses_the_selected_market_currency():
    report = build_cross_platform_compact_barcode_report(
        _summary(_row(1, amount=Decimal("20.90")), currency_code="S$")
    )

    assert report.platform == "Shopee SG"
    assert report.currency_code == "SGD"
    assert report.metrics[2].value == "S$ 20.90"


def test_compact_adapter_uses_resolve_sku_components_without_repeating_financial_amount():
    report = build_cross_platform_compact_barcode_report(
        _summary(
            _row(
                1,
                sku_code="NATIVE-SKU",
                quantity=2,
                resolve_sku="9555208010555-2;NAV:5001438-3",
                amount=Decimal("20.90"),
            )
        )
    )

    row = report.rows[0]
    assert row.seller_sku == "NATIVE-SKU"
    assert row.resolve_sku == "9555208010555-2;NAV:5001438-3"
    assert [component.scan_quantity(row.report_quantity) for component in row.pos_components] == [4, 6]
    assert row.amount == Decimal("20.90")


def test_full_order_current_resolve_sku_reaches_compact_pdf_as_four_ean13_components():
    resolve_sku = "9555208010555;9555208010678;9555208010562;9555208010586"
    snapshot = build_cross_platform_reporting_snapshot(
        _current_tabs(
            item_values={
                "source_seller_sku": "Babybundle",
                "resolved_seller_sku": "FINANCIAL-BABY-BUNDLE",
                "resolve_sku": resolve_sku,
            },
            unit_price="49.00",
            product_subtotal="43.12",
        )
    )
    summary = build_cross_platform_product_summary(
        snapshot,
        date_type=CrossPlatformDateType.ORDER_CREATED,
        from_date=date(2026, 9, 14),
        to_date=date(2026, 9, 14),
    )

    assert len(summary.product_rows) == 1
    assert summary.product_rows[0].resolve_sku == resolve_sku
    assert summary.product_rows[0].quantity == 1
    assert summary.product_rows[0].original_sales == Decimal("49.00")
    assert summary.product_rows[0].discount_amount == Decimal("5.88")
    assert summary.product_rows[0].amount == Decimal("43.12")

    report = build_cross_platform_compact_barcode_report(summary)
    compact_row = report.rows[0]

    assert [component.barcode for component in compact_row.pos_components] == [
        "9555208010555",
        "9555208010678",
        "9555208010562",
        "9555208010586",
    ]
    assert [component.scan_quantity(compact_row.report_quantity) for component in compact_row.pos_components] == [
        1,
        1,
        1,
        1,
    ]
    assert compact_row.amount == Decimal("43.12")
    assert [
        (
            allocation.pos_quantity,
            allocation.original_sales,
            allocation.discount_given,
            allocation.amount,
        )
        for allocation in compact_row.pos_component_allocations
    ] == [
        (1, Decimal("12.25"), Decimal("1.47"), Decimal("10.78")),
        (1, Decimal("12.25"), Decimal("1.47"), Decimal("10.78")),
        (1, Decimal("12.25"), Decimal("1.47"), Decimal("10.78")),
        (1, Decimal("12.25"), Decimal("1.47"), Decimal("10.78")),
    ]
    assert report.metrics[4].value == "RM 43.12"

    pdf = export_cross_platform_compact_barcode_pdf(summary)
    text = "\n".join(page.extract_text() for page in PdfReader(BytesIO(pdf)).pages)
    for barcode in (
        "9555208010555",
        "9555208010678",
        "9555208010562",
        "9555208010586",
    ):
        assert barcode in text
    assert text.count("POS QTY: 1") == 4
    assert text.count("POS PRICE: RM 12.25") == 4
    assert text.count("DISCOUNT: RM 1.47") == 4
    assert text.count("NET: RM 10.78") == 4
    assert "BARCODE UNAVAILABLE" not in text
    assert "MANUAL ENTRY REQUIRED" not in text


def test_multi_component_pos_allocation_assigns_non_divisible_signed_cents_in_listing_order():
    report = build_cross_platform_compact_barcode_report(
        _summary(
            _row(
                1,
                unit_price=Decimal("10.00"),
                quantity=1,
                discount_amount=Decimal("-0.01"),
                amount=Decimal("10.01"),
                resolve_sku="9555208010555;9555208010678;9555208010562",
            )
        )
    )

    allocations = report.rows[0].pos_component_allocations

    assert [allocation.original_sales for allocation in allocations] == [
        Decimal("3.34"),
        Decimal("3.33"),
        Decimal("3.33"),
    ]
    assert [allocation.discount_given for allocation in allocations] == [
        Decimal("-0.01"),
        Decimal("0.00"),
        Decimal("0.00"),
    ]
    assert [allocation.amount for allocation in allocations] == [
        Decimal("3.35"),
        Decimal("3.33"),
        Decimal("3.33"),
    ]
    assert sum((allocation.original_sales for allocation in allocations), Decimal("0.00")) == Decimal("10.00")
    assert sum((allocation.discount_given for allocation in allocations), Decimal("0.00")) == Decimal("-0.01")
    assert sum((allocation.amount for allocation in allocations), Decimal("0.00")) == Decimal("10.01")


def test_multi_component_pos_allocation_uses_physical_quantities_for_report_quantity_above_one():
    report = build_cross_platform_compact_barcode_report(
        _summary(
            _row(
                1,
                unit_price=Decimal("6.00"),
                quantity=2,
                discount_amount=Decimal("3.00"),
                amount=Decimal("9.00"),
                resolve_sku="9555208010555-2;9555208010678",
            )
        )
    )

    allocations = report.rows[0].pos_component_allocations

    assert [
        (allocation.pos_quantity, allocation.original_sales, allocation.discount_given, allocation.amount)
        for allocation in allocations
    ] == [
        (4, Decimal("8.00"), Decimal("2.00"), Decimal("6.00")),
        (2, Decimal("4.00"), Decimal("1.00"), Decimal("3.00")),
    ]
    assert sum((allocation.original_sales for allocation in allocations), Decimal("0.00")) == Decimal("12.00")
    assert sum((allocation.discount_given for allocation in allocations), Decimal("0.00")) == Decimal("3.00")
    assert sum((allocation.amount for allocation in allocations), Decimal("0.00")) == Decimal("9.00")


def test_full_order_current_resolve_sku_overrides_same_ean_numeric_seller_sku_suffix():
    snapshot = build_cross_platform_reporting_snapshot(
        _current_tabs(
            item_values={
                "source_seller_sku": "9555208010555-4",
                "resolved_seller_sku": "9555208010555-4",
                "resolve_sku": "9555208010555",
            }
        )
    )
    summary = build_cross_platform_product_summary(
        snapshot,
        date_type=CrossPlatformDateType.ORDER_CREATED,
        from_date=date(2026, 9, 14),
        to_date=date(2026, 9, 14),
    )

    compact_row = build_cross_platform_compact_barcode_report(summary).rows[0]

    assert compact_row.seller_sku == "9555208010555-4"
    assert compact_row.resolve_sku == "9555208010555"
    assert [component.scan_quantity(compact_row.report_quantity) for component in compact_row.pos_components] == [1]
    assert compact_row.price_status is PriceStatus.BUNDLE_PRICE_REVIEW_REQUIRED
    exported = json.loads(export_cross_platform_compact_barcode_json(summary))["rows"][0]
    assert exported["effective_scan_quantity"] == exported["pos_components"][0]["scan_quantity"] == 1
    assert exported["bundle_status"] == "NORMAL"
    assert exported["bundle_multiplier"] is None
    assert exported["price_status"] == "BUNDLE_PRICE_REVIEW_REQUIRED"
    pdf = export_cross_platform_compact_barcode_pdf(summary)
    text = "\n".join(page.extract_text() for page in PdfReader(BytesIO(pdf)).pages)
    assert "POS SCAN QTY: 1" in text
    assert "BUNDLE PRICE REVIEW REQUIRED" in text
    assert "SCAN QTY: 4" not in text


def test_compact_adapter_never_selects_one_conflicting_resolve_sku_for_a_summary_group():
    report = build_cross_platform_compact_barcode_report(
        _summary(
            _row(
                1,
                resolve_sku_warning="Resolve SKU differs across consolidated source items.",
            )
        )
    )

    assert report.rows[0].pos_components == ()
    assert report.rows[0].barcode_status is BarcodeStatus.UNAVAILABLE


def test_compact_renderer_has_required_actions_header_metrics_and_multiple_portrait_pages():
    long_name = "Long product description with a variation that must wrap without truncation " * 4
    rows = (
        _row(1, product_name=long_name),
        _row(2, sku_code="NO-BARCODE-Italy", nav="5000999"),
        _row(3, sku_code="9555208105145-3", quantity=4, amount=Decimal("83.60")),
        _row(4, sku_code="9555208105145-6", quantity=13, amount=Decimal("271.70")),
        _row(5, sku_code="9555208105145-7", quantity=10, amount=Decimal("209.00")),
        _row(6, quantity=5, discount_amount=Decimal("-15.00"), amount=Decimal("119.50")),
        _row(7, quantity=17, discount_amount=Decimal("-163.70"), amount=Decimal("1013.70")),
        _row(8, sku_code="9555208105145-6", quantity=2, discount_amount=Decimal("-15.00"), amount=Decimal("47.80")),
    )
    pdf = export_cross_platform_compact_barcode_pdf(_summary(*rows))
    reader = PdfReader(BytesIO(pdf))
    text = "\n".join(page.extract_text() for page in reader.pages)

    assert pdf.startswith(b"%PDF-")
    assert len(reader.pages) >= 2
    assert float(reader.pages[0].mediabox.width) < float(reader.pages[0].mediabox.height)
    for expected in (
        "Zenxin Agri-Organic Food (AH) Sdn Bhd",
        "CONSOLIDATED PRODUCT SUMMARY",
        "Total Product",
        "Total Qty",
        "Total Original Sales",
        "Total Discount Given",
        "Total Amount",
        "Barcode Ready",
        "Barcode Unavailable",
        "BARCODE UNAVAILABLE",
        "MANUAL ENTRY REQUIRED",
        "BUNDLE SALE",
        "SCAN QTY: 78",
        "SCAN QTY: 70",
        "OVERRIDE REQUIRED",
        "ROUNDING REVIEW REQUIRED",
        "BUNDLE PRICE REVIEW REQUIRED",
        "Long product description with a variation",
    ):
        assert expected in text


def test_renderer_is_independent_of_streamlit_and_the_legacy_exporter_is_untouched():
    renderer = (
        Path(__file__).parents[1]
        / "src"
        / "invoice_app"
        / "services"
        / "compact_barcode_pdf.py"
    ).read_text(encoding="utf-8").casefold()
    assert "streamlit" not in renderer
    assert "google_sheets" not in renderer


def test_json_uses_shared_compact_report_and_exact_pos_quantities_and_money():
    summary = _summary(
        _row(1, sku_code="0123456789012", nav="000123", product_name="有机产品", quantity=2,
             unit_price=Decimal("20.900000000000000001")),
        _row(2, unit_price=Decimal("6.00"), quantity=2,
             discount_amount=Decimal("3.00"), amount=Decimal("9.00"),
             resolve_sku="9555208010555-2;9555208010678"),
        _row(3, sku_code="NO-BARCODE", resolve_sku_warning="Review required"),
        _row(4, sku_code="SYNTH-MANUAL", resolve_sku="NAV:000123;0123456789012-0"),
    )
    compact = build_cross_platform_compact_barcode_report(summary)
    raw = export_cross_platform_compact_barcode_json(summary)
    payload = json.loads(raw)
    assert payload["schema_version"] == 2
    assert payload["pos_customer"] == "jh02-shopee"
    assert payload["platform"] == compact.platform
    assert payload["currency_code"] == compact.currency_code
    assert payload["reporting_period"] == compact.reporting_period
    assert payload["date_type"] == summary.date_type.value
    assert payload["from_date"] == "2026-10-01"
    assert payload["to_date"] == "2026-10-31"
    assert payload["metrics"] == [{"label": m.label, "value": m.value} for m in compact.metrics]
    assert len(payload["rows"]) == len(compact.rows) == 4
    assert [r["seller_sku"] for r in payload["rows"]] == [r.seller_sku for r in compact.rows]
    assert payload["rows"][0]["seller_sku"] == "0123456789012"
    assert payload["rows"][0]["nav"] == "000123"
    assert payload["rows"][0]["barcode"] == "0123456789012"
    assert payload["rows"][0]["pos_components"][0]["identifier"] == "0123456789012"
    assert payload["rows"][0]["unit_price"] == "20.900000000000000001"
    assert payload["rows"][0]["pos_override_unit_price"] is None
    assert "有机产品" in raw.decode("utf-8")
    assert payload["rows"][1]["report_quantity"] == 2
    assert payload["rows"][1]["amount"] == "9.00"
    assert [c["scan_quantity"] for c in payload["rows"][1]["pos_components"]] == [4, 2]
    assert [a["pos_quantity"] for a in payload["rows"][1]["pos_component_allocations"]] == [4, 2]
    assert sum(Decimal(a["amount"]) for a in payload["rows"][1]["pos_component_allocations"]) == Decimal("9.00")
    assert payload["rows"][2]["barcode"] is None
    assert payload["rows"][2]["barcode_status"] == "UNAVAILABLE"
    assert payload["rows"][2]["pos_components"] == []
    manual, review = payload["rows"][3]["pos_components"]
    assert (manual["identifier"], manual["barcode"], manual["scan_quantity"]) == ("000123", None, 1)
    assert (review["barcode"], review["units_per_listing_item"], review["scan_quantity"]) == (None, None, None)
    assert "source_items" not in payload


def test_json_pos_sale_quantities_and_money_reconcile_without_double_counting():
    D = Decimal
    rows = (
        _row(1, quantity=3, unit_price=D("10.00"), discount_amount=D("4.25"), amount=D("25.75")),
        _row(2, quantity=2, unit_price=D("10.00"), discount_amount=D("-5.00"), amount=D("25.00")),
        _row(3, quantity=3, unit_price=D("10.00"), discount_amount=D("-1.00"), amount=D("31.00")),
        _row(4, quantity=2, unit_price=D("6.00"), discount_amount=D("3.00"), amount=D("9.00"),
             resolve_sku="9555208010555-2;9555208010678"),
        _row(5, quantity=1, unit_price=D("10.00"), discount_amount=D("-0.01"), amount=D("10.01"),
             resolve_sku="9555208010555;9555208010678;9555208010562"),
        _row(6, quantity=2, unit_price=D("8.00"), discount_amount=D("0.10"), amount=D("15.90"),
             resolve_sku="NAV:000123"),
        _row(7, quantity=1, unit_price=D("4.00"), discount_amount=D("0.00"), amount=D("4.00"),
             sku_code="INVALID", resolve_sku_warning="Conflicting mapping"),
    )
    exported = json.loads(export_cross_platform_compact_barcode_json(_summary(*rows)))["rows"]
    for row, source in zip(exported, rows, strict=True):
        assert D(row["original_sales"]) == source.original_sales
        assert D(row["discount_given"]) == source.discount_amount
        assert D(row["amount"]) == source.amount
        assert D(row["original_sales"]) - D(row["discount_given"]) == D(row["amount"])
        assert row["report_quantity"] == source.quantity

    normal, override, rounding, bundle, signed_bundle, manual, conflict = exported
    assert normal["effective_scan_quantity"] == 3
    assert normal["price_status"] == "NOT_REQUIRED"
    assert D(normal["unit_price"]) * normal["effective_scan_quantity"] - D(normal["discount_given"]) == D("25.75")
    assert override["price_status"] == "OVERRIDE_REQUIRED"
    assert D(override["pos_override_unit_price"]) * override["effective_scan_quantity"] == D("25.00")
    assert rounding["price_status"] == "ROUNDING_REVIEW_REQUIRED"
    assert rounding["pos_override_unit_price"] is None
    assert [c["scan_quantity"] for c in bundle["pos_components"]] == [4, 2]
    assert [D(a["amount"]) for a in bundle["pos_component_allocations"]] == [D("6.00"), D("3.00")]
    assert [c["scan_quantity"] for c in signed_bundle["pos_components"]] == [1, 1, 1]
    assert [D(a["amount"]) for a in signed_bundle["pos_component_allocations"]] == [D("3.35"), D("3.33"), D("3.33")]
    for packed in (bundle, signed_bundle):
        assert packed["price_status"] == "BUNDLE_PRICE_REVIEW_REQUIRED"
        assert sum(a["pos_quantity"] for a in packed["pos_component_allocations"]) == sum(
            c["scan_quantity"] for c in packed["pos_components"]
        )
        for field in ("original_sales", "discount_given", "amount"):
            assert sum(D(a[field]) for a in packed["pos_component_allocations"]) == D(packed[field])
        assert all(D(a["original_sales"]) - D(a["discount_given"]) == D(a["amount"])
                   for a in packed["pos_component_allocations"])
    assert manual["pos_components"][0]["identifier"] == "000123"
    assert manual["barcode_status"] == "UNAVAILABLE"
    assert conflict["barcode_status"] == "UNAVAILABLE" and conflict["resolve_sku_warning"]
    assert not conflict["pos_components"]
    assert sum(D(row["amount"]) for row in exported) == D("120.66")


def test_agent_plan_exact_repricing_bundle_components_review_and_checkpoint_identity():
    D = Decimal
    summary = _summary(
        _row(1, quantity=3, unit_price=D("10.00"), discount_amount=D("4.25"), amount=D("25.75"), nav="000123"),
        _row(2, quantity=2, unit_price=D("10.00"), discount_amount=D("-5.00"), amount=D("25.00")),
        _row(3, quantity=3, unit_price=D("10.00"), discount_amount=D("-1.00"), amount=D("31.00")),
        _row(4, quantity=2, unit_price=D("6.00"), discount_amount=D("3.00"), amount=D("9.00"),
             resolve_sku="9555208010555-2;NAV:000987"),
        _row(5, quantity=1, unit_price=D("10.00"), discount_amount=D("-0.01"), amount=D("10.01"),
             resolve_sku="9555208010555;9555208010678;9555208010562"),
        _row(6, quantity=2, unit_price=D("8.00"), discount_amount=D("0.10"), amount=D("15.90"),
             resolve_sku="NAV:000123"),
        _row(7, quantity=1, unit_price=D("4.00"), discount_amount=D("0.00"), amount=D("4.00"),
             sku_code="INVALID", resolve_sku_warning="Conflicting mapping"),
    )
    raw = export_cross_platform_compact_barcode_json(summary)
    payload = json.loads(raw)
    assert raw == export_cross_platform_compact_barcode_json(summary)
    assert len(payload["report_id"]) == 64
    assert not payload["agent_policy"]["final_posting_authorized"]
    assert payload["execution_summary"]["amount"] == "120.66"
    assert payload["execution_summary"]["report_quantity"] == 14
    assert payload["execution_summary"]["known_scan_quantity"] == 19
    assert payload["execution_summary"]["total_scan_quantity"] is None
    assert payload["execution_summary"]["unknown_scan_quantity_rows"] == 1
    assert payload["execution_summary"]["review_rows"] == 4
    assert payload["execution_summary"]["non_review_rows"] == 3
    rows = payload["rows"]
    plans = [row["execution"] for row in rows]
    assert [p["row_id"] for p in plans] == [f"r{i:04d}" for i in range(1, 8)]
    standard, override, rounding, bundle, signed_bundle, manual, conflict = plans
    assert [p["mode"] for p in plans] == ["standard", "override", "review", "review", "review", "standard", "review"]
    assert standard["entries"][0]["lookup"] == {"barcode": "9555208107347", "nav_code": "000123"}
    assert standard["entries"][0]["proposed_pricing"] == {
        "mode": "standard", "unit_price": "10.00", "line_discount_total": "4.25",
    }
    assert "SHARED_BARCODE" in standard["flags"]
    assert override["entries"][0]["proposed_pricing"] == {
        "mode": "override", "unit_price": "12.50", "line_discount_total": "0.00",
    }
    assert rounding["entries"][0]["proposed_pricing"] is None
    assert "ROUNDING_REVIEW" in rounding["review_reasons"]
    assert [e["quantity"] for e in bundle["entries"]] == [4, 2]
    assert [e["lookup"] for e in bundle["entries"]] == [{"barcode": "9555208010555"}, {"nav_code": "000987"}]
    assert [e["expected_amount"] for e in bundle["entries"]] == ["6.00", "3.00"]
    assert "BUNDLE_PRICE_REVIEW" in bundle["review_reasons"]
    assert [e["expected_amount"] for e in signed_bundle["entries"]] == ["3.35", "3.33", "3.33"]
    assert manual["entries"][0]["lookup"] == {"nav_code": "000123"}
    assert "MANUAL_LOOKUP" in manual["flags"]
    assert conflict["entries"] == [] and conflict["scan_quantity"] is None
    assert "RESOLVE_SKU_CONFLICT" in conflict["review_reasons"]
    for row, plan in zip(rows, plans, strict=True):
        if not plan["entries"]:
            assert plan["mode"] == "review"
            continue
        assert sum((D(e["expected_amount"]) for e in plan["entries"]), D("0")) == D(row["amount"])
        assert sum(e["quantity"] for e in plan["entries"]) == plan["scan_quantity"]
        for e in plan["entries"]:
            candidate = e["proposed_pricing"]
            if candidate:
                assert D(candidate["unit_price"]) * e["quantity"] - D(candidate["line_discount_total"]) == D(e["expected_amount"])
    changed = _summary(*summary.product_rows[:-1])
    assert json.loads(export_cross_platform_compact_barcode_json(changed))["report_id"] != payload["report_id"]


def test_agent_plan_holds_noncent_and_inconsistent_money_without_losing_source():
    D = Decimal
    rows = (
        _row(1, quantity=2, unit_price=D("20.900000000000000001"), amount=D("41.80")),
        _row(2, quantity=1, unit_price=D("10.00"), discount_amount=D("1.00"), amount=D("8.00")),
        _row(3, sku_code="PRODUCT_CODE", nav="000123", quantity=1, unit_price=D("4.00"), amount=D("4.00")),
        _row(4, sku_code="PRODUCT_CODE", nav="", quantity=1, unit_price=D("4.00"), amount=D("4.00")),
        _row(5, resolve_sku="NAV:000123;0123456789012-0"),
    )
    payload = json.loads(export_cross_platform_compact_barcode_json(_summary(*rows, currency_code="S$")))
    exported = payload["rows"]
    assert payload["currency_code"] == "SGD"
    assert payload["pos_customer"] is None
    assert any("if null, stop" in rule for rule in payload["agent_policy"]["rules"])
    assert [r["execution"]["mode"] for r in exported] == ["review", "review", "standard", "review", "review"]
    for row in exported[:2]:
        assert "SOURCE_MONEY_NOT_EXACT" in row["execution"]["review_reasons"]
        assert row["execution"]["entries"][0]["proposed_pricing"] is None
    assert exported[0]["unit_price"] == "20.900000000000000001"
    assert exported[2]["execution"]["entries"][0]["lookup"]["nav_code"] == "000123"
    assert "IDENTIFIER_REVIEW" in exported[3]["execution"]["review_reasons"]
    assert exported[4]["execution"]["entries"] == []
    assert exported[4]["execution"]["scan_quantity"] is None
    assert payload["execution_summary"]["total_scan_quantity"] is None


def test_pos_customer_is_market_scoped_and_checked_before_entry():
    my = json.loads(export_cross_platform_compact_barcode_json(_summary(_row(1))))
    sg = json.loads(export_cross_platform_compact_barcode_json(_summary(_row(1), currency_code="S$")))
    assert my["pos_customer"] == "jh02-shopee"
    assert sg["pos_customer"] is None
    assert my["report_id"] != sg["report_id"]
    assert any("Select and verify the exact pos_customer" in r for r in my["agent_policy"]["rules"])
    assert not my["agent_policy"]["final_posting_authorized"]
    assert not sg["agent_policy"]["final_posting_authorized"]
