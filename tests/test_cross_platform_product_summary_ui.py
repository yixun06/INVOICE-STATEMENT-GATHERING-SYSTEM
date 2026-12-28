from src.invoice_app.ui.full_order_review_text import (
    display_full_order_review_reason,
    display_full_order_review_reasons,
)

from contextlib import nullcontext
from datetime import date
from decimal import Decimal
import json
from io import BytesIO

import pytest
from pypdf import PdfReader
from streamlit.testing.v1 import AppTest


def test_cross_platform_renderer_receives_the_canonical_column_order(monkeypatch):
    from src.invoice_app.services.cross_platform_product_summary import (
        CommittedReportingItem,
        CrossPlatformDateType,
        CrossPlatformReportingSnapshot,
    )
    from src.invoice_app.ui import cross_platform_product_summary as cross_ui

    snapshot = CrossPlatformReportingSnapshot(
        (
            CommittedReportingItem(
                platform="Shopee", currency="RM", order_id="SHP-1", item_index=0,
                payout_completed_date=date(2026, 8, 8), order_created_date=date(2026, 8, 1), seller_sku="SKU-1",
                nav="300001", description="Persisted Tea", variation="", quantity=2,
                unit_price=Decimal("10.00"), line_subtotal=Decimal("18.00"),
                promotion_group_id=None, promotion_label=None, source_group_total=None,
            ),
        )
    )
    captured = {}
    number_formats = []
    original_number_column = cross_ui.st.column_config.NumberColumn

    monkeypatch.setattr(cross_ui.st, "title", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cross_ui.st, "subheader", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        cross_ui.st.column_config,
        "NumberColumn",
        lambda *args, **kwargs: (
            number_formats.append(kwargs.get("format")),
            original_number_column(*args, **kwargs),
        )[1],
    )
    monkeypatch.setattr(
        cross_ui,
        "_render_platform_filter",
        lambda: (CrossPlatformDateType.PAYOUT, "Shopee MY", True, nullcontext()),
    )
    monkeypatch.setattr(
        cross_ui,
        "_render_date_filters",
        lambda *_args, **_kwargs: (None, None),
    )
    monkeypatch.setattr(
        cross_ui.st,
        "dataframe",
        lambda frame, **kwargs: captured.update(frame=frame, kwargs=kwargs),
    )
    monkeypatch.setattr(cross_ui.st, "download_button", lambda *_args, **_kwargs: None)

    cross_ui.render_cross_platform_product_summary(snapshot)

    assert tuple(captured["frame"].columns) == cross_ui.PRODUCT_SUMMARY_COLUMNS
    assert captured["kwargs"]["column_order"] == cross_ui.PRODUCT_SUMMARY_COLUMNS
    assert all(
        config.get("pinned") is not True
        for config in captured["kwargs"]["column_config"].values()
    )
    assert number_formats.count("RM %,.2f") == 4


def test_cross_platform_dashboard_uses_the_final_table_rowset_for_all_metrics(monkeypatch):
    from src.invoice_app.services.cross_platform_product_summary import (
        CommittedReportingItem,
        CrossPlatformDateType,
        CrossPlatformReportingSnapshot,
    )
    from src.invoice_app.ui import cross_platform_product_summary as cross_ui

    snapshot = CrossPlatformReportingSnapshot(
        (
            CommittedReportingItem(
                platform="Shopee", currency="RM", order_id="SHP-1", item_index=0,
                payout_completed_date=date(2026, 8, 8), order_created_date=date(2026, 8, 1), seller_sku="SKU-A",
                nav="300001", description="Persisted Tea", variation="", quantity=1,
                unit_price=Decimal("10.00"), line_subtotal=Decimal("18.00"),
                promotion_group_id=None, promotion_label=None, source_group_total=None,
            ),
            CommittedReportingItem(
                platform="Shopee", currency="RM", order_id="SHP-2", item_index=0,
                payout_completed_date=date(2026, 8, 8), order_created_date=date(2026, 8, 1), seller_sku="SKU-A",
                nav="300001", description="Persisted Tea", variation="", quantity=2,
                unit_price=Decimal("10.00"), line_subtotal=Decimal("22.00"),
                promotion_group_id=None, promotion_label=None, source_group_total=None,
            ),
            CommittedReportingItem(
                platform="Shopee", currency="RM", order_id="SHP-3", item_index=0,
                payout_completed_date=date(2026, 8, 8), order_created_date=date(2026, 8, 1), seller_sku="SKU-B",
                nav="300002", description="Persisted Coffee", variation="", quantity=4,
                unit_price=Decimal("5.00"), line_subtotal=Decimal("21.00"),
                promotion_group_id=None, promotion_label=None, source_group_total=None,
            ),
        )
    )
    captured = {}
    metrics = []

    monkeypatch.setattr(cross_ui.st, "title", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cross_ui.st, "subheader", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        cross_ui,
        "_render_platform_filter",
        lambda: (CrossPlatformDateType.PAYOUT, "Shopee MY", True, nullcontext()),
    )
    monkeypatch.setattr(
        cross_ui,
        "_render_date_filters",
        lambda *_args, **_kwargs: (None, None),
    )
    monkeypatch.setattr(
        cross_ui.st,
        "metric",
        lambda label, value, **kwargs: metrics.append((label, value, kwargs)),
    )
    monkeypatch.setattr(
        cross_ui.st,
        "dataframe",
        lambda frame, **kwargs: captured.update(frame=frame, kwargs=kwargs),
    )
    monkeypatch.setattr(cross_ui.st, "download_button", lambda *_args, **_kwargs: None)

    cross_ui.render_cross_platform_product_summary(snapshot)

    assert len(captured["frame"]) == 2
    assert captured["frame"]["Qty"].sum() == 7
    assert captured["frame"]["Original Sales"].sum() == 50.0
    assert captured["frame"]["Disc Amt"].sum() == -11.0
    assert captured["frame"]["Amount"].sum() == 61.0
    assert metrics == [
        ("Total Product", "2", {"border": True}),
        ("Total Quantity", "7", {"border": True}),
        ("Total Original Sales", "RM 50.00", {"border": True}),
        ("Total Discount Given", "RM -11.00", {"border": True}),
        ("Total Amount", "RM 61.00", {"border": True}),
    ]


def _render_synthetic_summary():
    from datetime import date
    from decimal import Decimal

    import streamlit as st

    from src.invoice_app.services.cross_platform_product_summary import (
        CommittedReportingItem,
        CrossPlatformReportingSnapshot,
    )
    from src.invoice_app.ui import cross_platform_product_summary as ui

    facts = (
        ("Shopee", "RM", "SYNTH-EARLY", date(2026, 12, 20), None),
        ("Shopee", "RM", "SYNTH-START", date(2026, 12, 31), date(2026, 12, 31)),
        ("Shopee", "RM", "SYNTH-END", date(2027, 1, 2), date(2027, 1, 2)),
        ("Shopee", "RM", "SYNTH-LATE", date(2027, 1, 3), date(2027, 1, 4)),
        ("Shopee SG", "S$", "SYNTH-SG", date(2026, 12, 31), None),
    )
    items = tuple(
        CommittedReportingItem(
            platform=platform, currency=currency, order_id=f"PRIVATE-ORDER-{sku}", item_index=0,
            payout_completed_date=payout, order_created_date=created, seller_sku=sku,
            nav="000123", description=sku, variation="", quantity=2,
            unit_price=Decimal("5.00"), line_subtotal=Decimal("9.00"),
            promotion_group_id=None, promotion_label=None, source_group_total=None,
            full_order_status=st.session_state.get("fixture_statuses", {}).get(sku),
        )
        for platform, currency, sku, created, payout in facts
        if sku not in st.session_state.get("removed_skus", ())
    )
    ui.render_cross_platform_product_summary(CrossPlatformReportingSnapshot(items))


@pytest.fixture
def summary_app():
    return AppTest.from_function(_render_synthetic_summary, default_timeout=20).run()


def _assert_no_report(app):
    assert app.exception == []
    assert app.metric == []
    assert app.dataframe == []
    assert app.get("download_button") == []


def test_cross_platform_page_defaults_to_one_empty_native_range(summary_app):
    app = summary_app

    assert [element.value for element in app.title] == ["Consolidated Product Summary"]
    assert [element.label for element in app.selectbox] == [
        "Date Type", "Platform", "Date range",
    ]
    assert app.selectbox[0].value.value == "Order Created Date"
    assert app.selectbox[1].options == ["Shopee MY", "Shopee SG"]
    assert app.selectbox[2].value == "Selected dates"
    assert len(app.date_input) == 1
    picker = app.date_input[0]
    assert picker.label == "From Date / To Date"
    assert picker.proto.is_range
    assert not picker.proto.disabled
    assert picker.value == ()
    assert (picker.min, picker.max) == (date(2026, 12, 20), date(2027, 1, 3))
    assert app.get("bidi_component") == []
    _assert_no_report(app)


@pytest.mark.parametrize("selected", [(date(2026, 12, 31),), ()])
def test_cross_platform_partial_or_cleared_range_does_not_apply(summary_app, selected):
    app = summary_app
    day = date(2026, 12, 31)
    app.date_input[0].set_value((day, day)).run()
    assert len(app.dataframe) == 1

    app.date_input[0].set_value(selected).run()

    assert app.date_input[0].value == selected
    assert "Select a start and end date." in app.caption[-1].value
    _assert_no_report(app)


def test_cross_platform_inclusive_cross_year_range_filters_both_downloads(summary_app, monkeypatch):
    from src.invoice_app.ui import cross_platform_product_summary as ui

    calls = {}

    def capture(name, exporter):
        def export(summary):
            data = exporter(summary)
            calls[name] = summary, data
            return data

        return export

    monkeypatch.setattr(
        ui, "export_cross_platform_compact_barcode_json",
        capture("json", ui.export_cross_platform_compact_barcode_json),
    )
    monkeypatch.setattr(
        ui, "export_cross_platform_compact_barcode_pdf",
        capture("pdf", ui.export_cross_platform_compact_barcode_pdf),
    )
    app = summary_app
    selected = (date(2026, 12, 31), date(2027, 1, 2))
    app.date_input[0].set_value(selected).run()

    assert app.exception == []
    assert app.date_input[0].value == selected
    skus = ["SYNTH-END", "SYNTH-START"]
    assert app.dataframe[0].value["SKU Code"].tolist() == skus
    assert [(element.label, element.value) for element in app.metric] == [
        ("Total Product", "2"),
        ("Total Quantity", "4"),
        ("Total Original Sales", "RM 20.00"),
        ("Total Discount Given", "RM 2.00"),
        ("Total Amount", "RM 18.00"),
    ]
    json_summary, json_bytes = calls["json"]
    pdf_summary, pdf_bytes = calls["pdf"]
    assert json_summary is pdf_summary
    assert {item.seller_sku for item in json_summary.source_items} == set(skus)
    exported = json.loads(json_bytes)
    assert [row["seller_sku"] for row in exported["rows"]] == skus
    assert (exported["from_date"], exported["to_date"]) == ("2026-12-31", "2027-01-02")
    assert exported["date_type"] == "Order Created Date"
    pdf_text = "\n".join(page.extract_text() for page in PdfReader(BytesIO(pdf_bytes)).pages)
    assert pdf_text.index(skus[0]) < pdf_text.index(skus[1])
    for excluded in ("PRIVATE-ORDER", "SYNTH-EARLY", "SYNTH-LATE", "SYNTH-SG"):
        assert excluded not in json_bytes.decode("utf-8")
        assert excluded not in pdf_text
    assert [element.proto.label for element in app.get("download_button")] == [
        "Export as JSON File",
        "Export Compact Barcode PDF",
    ]


@pytest.mark.parametrize(
    "selected",
    [
        (date(2027, 1, 1),),
        (date(2026, 12, 31), date(2027, 1, 1)),
        (date(2027, 1, 1), date(2027, 1, 1)),
    ],
)
def test_cross_platform_rejects_non_committed_endpoints(summary_app, selected):
    app = summary_app
    app.date_input[0].set_value(selected).run()

    assert app.date_input[0].value == selected
    warning = app.warning[0].value
    assert "No committed order created date for 2027-01-01" in warning
    assert "nearest committed date: 2026-12-31" in warning
    _assert_no_report(app)


def test_cross_platform_reversed_picker_range_is_safe(summary_app):
    app = summary_app
    app.date_input[0].set_value((date(2027, 1, 2), date(2026, 12, 31))).run()

    assert app.exception == []
    # Native calendar versions can clear or normalize an invalid range before
    # our filter sees it. None may expose a report with reversed bounds.
    if app.error:
        assert [error.value for error in app.error] == ["From Date must be on or before To Date."]
        _assert_no_report(app)
    elif app.date_input[0].value == ():
        _assert_no_report(app)
        assert any("Select a start and end date." in item.value for item in app.caption) or any(
            "Select a new range." in item.value for item in app.warning
        )
    else:
        assert app.date_input[0].value == (date(2026, 12, 31), date(2027, 1, 2))
        assert app.dataframe[0].value["SKU Code"].tolist() == ["SYNTH-END", "SYNTH-START"]
        assert app.metric[-1].value == "RM 18.00"
        assert len(app.get("download_button")) == 2


def test_cross_platform_filter_guard_rejects_reversed_range(monkeypatch):
    from types import SimpleNamespace
    from src.invoice_app.services.cross_platform_product_summary import CrossPlatformDateType
    from src.invoice_app.ui import cross_platform_product_summary as ui

    start, end = date(2026, 12, 31), date(2027, 1, 2)
    source = SimpleNamespace(available_dates=lambda *_: (start, end))
    errors = []
    monkeypatch.setattr(ui.st, "session_state", {})
    monkeypatch.setattr(ui.st, "date_input", lambda *args, **kwargs: (end, start))
    monkeypatch.setattr(ui.st, "error", errors.append)
    assert ui._render_date_filters(
        source, platform="Shopee MY", date_type=CrossPlatformDateType.ORDER_CREATED, all_dates=False
    ) is None
    assert errors == ["From Date must be on or before To Date."]


def test_cross_platform_platform_and_basis_switches_clear_selected_ranges(summary_app):
    app = summary_app
    day = date(2026, 12, 31)
    app.date_input[0].set_value((day, day)).run()
    assert app.dataframe[0].value["SKU Code"].tolist() == ["SYNTH-START"]

    # This day is valid under both bases and in both markets.
    app.selectbox[0].set_value("Payout Date").run()
    assert app.date_input[0].value == ()
    assert app.date_input[0].max == date(2027, 1, 4)
    _assert_no_report(app)
    app.date_input[0].set_value((day, day)).run()
    assert app.dataframe[0].value["SKU Code"].tolist() == ["SYNTH-START"]

    app.selectbox[0].set_value("Order Created Date").run()
    assert app.date_input[0].value == ()
    app.date_input[0].set_value((day, day)).run()
    app.selectbox[1].set_value("Shopee SG").run()
    assert app.date_input[0].value == ()
    assert (app.date_input[0].min, app.date_input[0].max) == (day, day)
    _assert_no_report(app)

    app.date_input[0].set_value((day, day)).run()
    assert app.dataframe[0].value["SKU Code"].tolist() == ["SYNTH-SG"]
    app.selectbox[1].set_value("Shopee MY").run()
    assert app.date_input[0].value == ()
    _assert_no_report(app)


def test_cross_platform_all_dates_shows_current_bounds_and_respects_basis(summary_app):
    app = summary_app
    day = date(2026, 12, 31)
    app.date_input[0].set_value((day, day)).run()
    app.selectbox[2].set_value("All dates").run()

    assert app.date_input[0].proto.disabled
    assert app.date_input[0].value == (date(2026, 12, 20), date(2027, 1, 3))
    assert set(app.dataframe[0].value["SKU Code"]) == {
        "SYNTH-EARLY", "SYNTH-START", "SYNTH-END", "SYNTH-LATE",
    }

    app.selectbox[0].set_value("Payout Date").run()

    assert app.selectbox[2].value == "All dates"
    assert app.date_input[0].proto.disabled
    assert app.date_input[0].value == (day, date(2027, 1, 4))
    assert set(app.dataframe[0].value["SKU Code"]) == {"SYNTH-START", "SYNTH-END", "SYNTH-LATE"}

    app.session_state["removed_skus"] = ("SYNTH-LATE",)
    app.run()
    assert app.date_input[0].value == (day, date(2027, 1, 2))

    app.selectbox[1].set_value("Shopee SG").run()

    assert len(app.date_input) == 1
    assert app.date_input[0].proto.disabled
    assert app.date_input[0].value == ()
    assert [message.value for message in app.info] == [
        "No payout dates are available for the selected platform."
    ]
    _assert_no_report(app)

    app.selectbox[0].set_value("Order Created Date").run()
    assert app.date_input[0].value == (day, day)
    assert app.dataframe[0].value["SKU Code"].tolist() == ["SYNTH-SG"]

    app.selectbox[2].set_value("Selected dates").run()
    assert not app.date_input[0].proto.disabled
    assert app.date_input[0].value == ()
    _assert_no_report(app)


@pytest.mark.parametrize(
    ("start", "removed", "warning"),
    [
        (date(2026, 12, 20), "SYNTH-EARLY", "The previous range is outside the available dates."),
        (date(2026, 12, 31), "SYNTH-START", "No committed order created date for 2026-12-31"),
    ],
)
def test_cross_platform_rechecks_selected_endpoints_on_snapshot_refresh(summary_app, start, removed, warning):
    app = summary_app
    end = date(2027, 1, 2)
    app.date_input[0].set_value((start, end)).run()
    assert len(app.dataframe) == 1

    app.session_state["removed_skus"] = (removed,)
    app.run()

    assert warning in app.warning[0].value
    _assert_no_report(app)

    app.date_input[0].set_value((end, end)).run()
    assert app.dataframe[0].value["SKU Code"].tolist() == ["SYNTH-END"]


def test_consolidated_summary_sg_loader_uses_only_the_sg_market_context(monkeypatch):
    from src.invoice_app.services.cross_platform_product_summary import (
        CrossPlatformDateType,
        CrossPlatformReportingSnapshot,
    )
    from src.invoice_app.services.market_context import SHOPEE_SG
    from src.invoice_app.ui import cross_platform_product_summary as cross_ui

    snapshot = CrossPlatformReportingSnapshot(())
    contexts = []
    calls = []

    class Reader:
        def load_snapshot(self):
            raise AssertionError("Product Summary must not use the legacy snapshot loader.")

        def load_payout_snapshot(self):
            calls.append("payout")
            return snapshot

        def load_order_created_snapshot(self):
            calls.append("order_created")
            return snapshot

    class Settings:
        def create_cross_platform_product_summary_reader(self):
            return Reader()

    monkeypatch.setattr(
        cross_ui,
        "configured_uat2_data_settings",
        lambda context: contexts.append(context) or Settings(),
    )
    cross_ui._load_cross_platform_reporting_snapshot.clear()

    assert cross_ui._load_cross_platform_reporting_snapshot("Shopee SG") is snapshot
    assert (
        cross_ui._load_cross_platform_reporting_snapshot(
            "Shopee SG", CrossPlatformDateType.PAYOUT
        )
        is snapshot
    )
    assert contexts == [SHOPEE_SG, SHOPEE_SG]
    assert calls == ["order_created", "payout"]


@pytest.mark.parametrize("end_status", ["To Ship", "To Pay", "Cancelled", "Canceled"])
def test_pos_export_excludes_only_cancelled_and_uses_identical_table_json_pdf_rows(summary_app, monkeypatch, end_status):
    from src.invoice_app.ui import cross_platform_product_summary as ui

    app = summary_app
    app.session_state["fixture_statuses"] = {
        "SYNTH-START": "To Ship", "SYNTH-END": end_status,
    }
    calls = {}
    def capture(key, exporter):
        def wrap(summary):
            data = exporter(summary)
            calls[key] = data
            return data
        return wrap
    monkeypatch.setattr(ui, "export_cross_platform_compact_barcode_json",
                        capture("json", ui.export_cross_platform_compact_barcode_json))
    monkeypatch.setattr(ui, "export_cross_platform_compact_barcode_pdf",
                        capture("pdf", ui.export_cross_platform_compact_barcode_pdf))
    app.date_input[0].set_value((date(2026, 12, 31), date(2027, 1, 2))).run()
    assert app.exception == []
    cancelled = end_status in {"Cancelled", "Canceled"}
    skus = ["SYNTH-START"] if cancelled else ["SYNTH-END", "SYNTH-START"]
    assert not app.warning
    assert app.dataframe[0].value["SKU Code"].tolist() == skus
    assert {m.label: m.value for m in app.metric}["Total Amount"] == ("RM 9.00" if cancelled else "RM 18.00")
    payload = json.loads(calls["json"])
    assert [row["seller_sku"] for row in payload["rows"]] == skus
    assert all(row["amount"] == "9.00" for row in payload["rows"])
    pdf_text = " ".join(page.extract_text() for page in PdfReader(BytesIO(calls["pdf"])).pages)
    assert "SYNTH-START" in pdf_text
    assert ("SYNTH-END" in pdf_text) == (not cancelled)


def test_tracking_bulk_selection_and_rerun_use_only_current_eligibility():
    app = AppTest.from_string("""
import streamlit as st
from src.invoice_app.ui.cross_platform_product_summary import _render_tracking_selection
_render_tracking_selection(st.session_state["eligible"])
""")
    app.session_state["eligible"] = {"READY-1", "READY-2"}
    app.session_state["pos_to_ship_selection"] = ["EXPORTED", "CANCELLED", "CUTOVER-HOLD"]
    app.run()
    assert not app.exception
    assert app.multiselect[0].value == []
    assert app.multiselect[0].options == ["READY-1", "READY-2"]
    app.button[0].click().run()
    assert app.multiselect[0].value == ["READY-1", "READY-2"]
    app.multiselect[0].set_value(["READY-2"]).run()
    assert app.multiselect[0].value == ["READY-2"]

    # Eligibility changes while the browser still has an older Select All button.
    app.session_state["eligible"] = {"READY-1", "NEWLY-READY"}
    app.button[0].click().run()
    assert not app.exception
    assert app.multiselect[0].value == ["READY-1"]
    app.button[1].click().run()
    assert app.multiselect[0].value == []
    app.session_state["eligible"] = set()
    app.run()
    assert app.button[0].disabled and app.button[1].disabled and app.multiselect[0].disabled


@pytest.mark.parametrize("source,ids,selected,base_quantity,selected_quantity,base_amount,selected_amount,expected", [
    ("Current period", ("NORMAL", "NORMAL"), (), 3, 0, "18.00", "0.00", "RM 18.00"),
    ("Selected pending shipment orders", ("CARRY", "CARRY"), ("CARRY",), 0, 5, "0.00", "24.01", "RM 24.01"),
])
def test_confirmation_totals_count_unique_orders_and_keep_exact_amounts(
    source, ids, selected, base_quantity, selected_quantity, base_amount, selected_amount, expected,
):
    from types import SimpleNamespace
    from src.invoice_app.ui.cross_platform_product_summary import _confirmation_rows

    summary = SimpleNamespace(currency_code="MYR", source_items=[
        SimpleNamespace(order_id=order_id) for order_id in ids
    ])
    plan = SimpleNamespace(
        summary=summary, selected=selected, base_quantity=base_quantity,
        selected_quantity=selected_quantity, base_amount=Decimal(base_amount),
        selected_amount=Decimal(selected_amount),
    )
    assert _confirmation_rows(plan) == [
        {"Source": source, "Orders": 1, "Qty": base_quantity + selected_quantity, "Sales subtotal": expected},
    ]


def test_export_history_keeps_selected_batch_and_shows_frozen_order_and_product_views(monkeypatch):
    from datetime import datetime, timezone
    from src.invoice_app.ui import cross_platform_product_summary as ui

    batches = [
        {"batch_id": batch_id, "source": source,
         "created_at": datetime(2026, 12, 28, tzinfo=timezone.utc),
         "quantity": qty, "amount": Decimal(amount)}
        for batch_id, source, qty, amount in (
            ("newer", "Current period", 3, "12.00"),
            ("older", "Pending shipment carry-over", 2, "13.00"),
        )
    ]
    def order_rows(_repository, batch):
        qty, amount = (2, "13.00") if batch == "older" else (3, "12.00")
        return [{"order_id": f"ORDER-{batch}", "order_created_date": date(2026, 12, 26),
                 "selected": batch == "older", "quantity": qty, "sales_amount": Decimal(amount)}]

    def snapshot(_repository, batch):
        qty, amount, price, discount = (2, "13.00", "7.00", "1.00") if batch == "older" else (3, "12.00", "4.00", "0.00")
        return {"source_items": [{"order_id": f"ORDER-{batch}", "full_order_status": "Shipping"}],
                "product_rows": [{"number": 1, "sku_code": f"SKU-{batch}", "nav": "00123",
                                  "product_name": "Frozen product", "uom": "EA", "quantity": qty,
                                  "unit_price": price, "discount_amount": discount, "amount": amount}]}

    monkeypatch.setattr(ui, "pos_history", lambda _: batches)
    monkeypatch.setattr(ui, "pos_history_files", lambda _, batch: (batch.encode(), b"pdf"))
    monkeypatch.setattr(ui, "pos_history_orders", order_rows)
    monkeypatch.setattr(ui, "pos_history_snapshot", snapshot)
    app = AppTest.from_string("""
from src.invoice_app.ui.cross_platform_product_summary import _render_pos_history
_render_pos_history(None)
""")
    app.session_state["pos_last_export_batch"] = "older"
    app.run()
    assert not app.exception and app.selectbox[0].value == "older"
    assert app.expander[0].proto.expanded
    app.checkbox[0].check().run()
    assert not app.exception and app.selectbox[0].value == "older"
    assert app.expander[0].proto.expanded
    assert [tab.label for tab in app.tabs] == ["Order Level", "Consolidated Product Summary"]
    order, product = [table.value for table in app.dataframe]
    assert order.iloc[0]["Order ID"] == "ORDER-older"
    assert order.iloc[0]["POS Status"] == "Exported"
    assert order.iloc[0]["Status at Export"] == "Shipping"
    assert tuple(product.columns) == ui.PRODUCT_SUMMARY_COLUMNS
    assert product.iloc[0]["SKU Code"] == "SKU-older"
    assert product.iloc[0]["Original Sales"] == 14.0
    assert order["Qty"].sum() == product["Qty"].sum() == 2
    assert order["Sales Amount"].sum() == product["Amount"].sum() == 13.0
    app.selectbox[0].select("newer").run()
    app.checkbox[0].check().run()
    assert not app.exception and app.selectbox[0].value == "newer"
    assert app.expander[0].proto.expanded
    assert app.dataframe[0].value.iloc[0]["Order ID"] == "ORDER-newer"
    assert app.dataframe[1].value.iloc[0]["SKU Code"] == "SKU-newer"
    assert app.dataframe[1].value["Amount"].sum() == 12.0


def test_ordinary_summary_restores_historical_query_and_downloads_without_tracking_overlap(monkeypatch):
    from src.invoice_app.repositories.shopee_full_order_current_repository import FullOrderCurrentSnapshot
    from src.invoice_app.services.pos_export import PosExportView, ordinary_product_summary
    from src.invoice_app.ui import cross_platform_product_summary as ui
    from test_pos_to_ship_tracking import current_batch, line, workbook

    older = date(2026, 12, 20)
    newer = date(2026, 12, 26)
    batch = current_batch(workbook(
        line("OLD-ORDINARY", "Shipping", older, qty=2, subtotal="13.00"),
        line("NEW-ORDINARY", "Delivered", newer, qty=3, subtotal="12.00", second_item=True),
        line("OLD-TRACKED", "Shipping", older),
        line("EXPORTED-TRACKED", "Shipping", newer),
        line("PENDING", "To Ship", newer),
        line("CANCELLED", "Cancelled", newer),
        line("UNPAID", "Unpaid", newer),
    ))
    view = PosExportView(
        FullOrderCurrentSnapshot(batch.orders, batch.items),
        ({"order_id": "OLD-TRACKED"}, {"order_id": "EXPORTED-TRACKED", "batch_id": "frozen"}),
        (), frozenset({"OLD-ORDINARY", "EXPORTED-TRACKED"}),
    )
    summary = ordinary_product_summary(view, (older, newer))
    assert {item.order_id for item in summary.source_items} == {"OLD-ORDINARY", "NEW-ORDINARY"}
    assert {item.order_id for item in ordinary_product_summary(view, (older, older)).source_items} == {"OLD-ORDINARY"}
    assert {item.order_id for item in ordinary_product_summary(view, (newer, newer)).source_items} == {"NEW-ORDINARY"}
    assert not ordinary_product_summary(view, None).source_items
    files = {}
    original_download = ui.st.download_button
    def capture(label, data, **kwargs):
        files[label] = data
        return original_download(label, data, **kwargs)
    monkeypatch.setattr(ui.st, "download_button", capture)
    app = AppTest.from_string("""
import streamlit as st
from src.invoice_app.ui.cross_platform_product_summary import _render_current_period_pos
_render_current_period_pos(None, st.session_state['view'], st.session_state['date_range'])
""")
    app.session_state['view'] = view
    app.session_state['date_range'] = (older, newer)
    app.run()
    assert not app.exception and not app.error
    assert not app.expander
    table = app.dataframe[0].value
    assert table['Qty'].sum() == 5
    assert table['Amount'].sum() == 25.0
    assert {row["seller_sku"] for row in json.loads(files['Export as JSON File'])['rows']} == {"SKU-1", "SKU-2"}
    totals = json.loads(files['Export as JSON File'])['execution_summary']
    assert totals['report_quantity'] == 5 and Decimal(totals['amount']) == Decimal('25.00')
    pdf_text = ' '.join(page.extract_text() for page in PdfReader(BytesIO(files['Export Compact Barcode PDF'])).pages)
    assert '25.00' in pdf_text
    app.session_state['date_range'] = (older, older)
    app.run()
    assert not app.exception and app.dataframe[0].value['Amount'].sum() == 13.0
    assert Decimal(json.loads(files['Export as JSON File'])['execution_summary']['amount']) == Decimal('13.00')

def test_pending_payment_and_to_ship_share_tracking_metric_and_exported_cancel_is_visible():
    from src.invoice_app.ui.cross_platform_product_summary import _tracking_status
    for status in ("UNPAID", "TO_SHIP"):
        assert _tracking_status({"batch_id": None, "decision": "ACCEPTED",
                                 "canonical_status": status, "order_id": "1"}, set()) == "Awaiting shipment"
    assert _tracking_status({"batch_id": "BATCH", "decision": "REVIEW",
                             "canonical_status": "CANCELLED", "order_id": "2"}, set()) == "Review required"
    assert _tracking_status({"batch_id": None, "decision": "ACCEPTED",
                             "canonical_status": "TO_SHIP", "order_id": "3"}, set(), {"3"}) == "Review required"


def test_source_dates_and_cancellation_are_readable():
    assert display_full_order_review_reason("Event time precedes order creation") == (
        "Event date before order creation."
    )
    assert display_full_order_review_reason(
        "Event time precedes order creation. Cancellation precedes order payment"
    ) == "Event date before order creation; cancellation before payment."
    assert display_full_order_review_reason(
        "Cancellation after shipment requires POS review."
    ) == "Cancelled after shipment. Check the previous POS entry."


def test_locked_shipment_and_refund_reasons_remain_distinct():
    assert display_full_order_review_reasons((
        "Item lines or product details differ from the locked shipment.",
        "Return/refund evidence changed after shipment.",
    )) == ("Product details differ from the saved shipment. "
           "Return/refund status changed after shipment.")


def test_tracking_review_labels_and_unrecognized_reasons_preserved():
    assert display_full_order_review_reason(
        "Return or refund evidence requires POS review"
    ) == "Return/refund recorded. Check POS before exporting."
    assert display_full_order_review_reason(
        "Full Order conflict: Item lines or product details differ from the locked shipment."
    ) == "Product details differ from the saved shipment."
    assert display_full_order_review_reason("New rule with exact details.") == "New rule with exact details."
    assert display_full_order_review_reason(None) == ""
