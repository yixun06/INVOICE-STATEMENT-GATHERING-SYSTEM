"""Live Consolidated Product Summary and Shopee MY POS exports."""

from __future__ import annotations

from collections import Counter
from datetime import date
from decimal import Decimal
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st
from sqlalchemy.exc import SQLAlchemyError

from src.invoice_app.repositories.google_sheets_historical_invoice_repository import (
    HistoricalInvoiceStorageError,
)
from src.invoice_app.services.cross_platform_product_summary import (
    PLATFORM_OPTIONS,
    CrossPlatformDateType,
    CrossPlatformProductSummaryError,
    CrossPlatformReportingSnapshot,
    build_cross_platform_product_summary,
    cross_platform_backend_available,
    pos_export_summary,
)
from src.invoice_app.services.cross_platform_compact_barcode_json import (
    export_cross_platform_compact_barcode_json,
)
from src.invoice_app.services.cross_platform_compact_barcode_pdf import (
    export_cross_platform_compact_barcode_pdf,
)
from src.invoice_app.services.uat2_data_settings import (
    configured_uat2_data_settings,
)
from src.invoice_app.services.market_context import SHOPEE_MY, resolve_market_context
from src.invoice_app.repositories.postgres_full_order_current_repository import (
    PostgresFullOrderCurrentRepository,
)
from src.invoice_app.services.pos_export import (
    confirm_pos_export, ordinary_product_summary, new_pos_request, pos_history, pos_history_files,
    pos_history_orders, pos_history_snapshot, prepare_pos_export, read_pos_export_view,
)
from src.invoice_app.ui.full_order_review_text import display_full_order_review_reason
from src.invoice_app.utils.monetary import format_currency, streamlit_currency_format


PRODUCT_SUMMARY_COLUMNS = (
    "No.",
    "SKU Code",
    "NAV",
    "Description",
    "Qty",
    "UOM",
    "Unit Price",
    "Original Sales",
    "Disc Amt",
    "Amount",
)

_DATE_RANGE_KEY = "cross_platform_reporting_date_range"
_DATE_SCOPE_KEY = "cross_platform_reporting_date_scope"
_PLATFORM_KEY = "cross_platform_reporting_platform"
_CUSTOM_DATE_RANGE = "Selected dates"
_ALL_DATES_RANGE = "All dates"


@st.cache_data(ttl=45, show_spinner=False)
def _load_cross_platform_reporting_snapshot(
    platform: str,
    date_type: CrossPlatformDateType = CrossPlatformDateType.ORDER_CREATED,
) -> CrossPlatformReportingSnapshot:
    reader = (
        configured_uat2_data_settings(resolve_market_context(platform))
        .create_cross_platform_product_summary_reader()
    )
    if date_type is CrossPlatformDateType.ORDER_CREATED:
        load_order_created_snapshot = getattr(reader, "load_order_created_snapshot", None)
        if not callable(load_order_created_snapshot):
            raise CrossPlatformProductSummaryError(
                "Order Created Product Summary requires the PostgreSQL Full Order reader."
            )
        return load_order_created_snapshot()
    load_payout_snapshot = getattr(reader, "load_payout_snapshot", None)
    if not callable(load_payout_snapshot):
        raise CrossPlatformProductSummaryError(
            "Payout Product Summary requires the PostgreSQL Statement and Full Order readers."
        )
    return load_payout_snapshot()


def clear_cross_platform_reporting_snapshot_cache() -> None:
    """Expose the one live-summary cache invalidation point for Full Order sync."""

    _load_cross_platform_reporting_snapshot.clear()


def render_cross_platform_product_summary(
    snapshot: CrossPlatformReportingSnapshot | None = None,
) -> None:
    """Render one source snapshot; its final rowset drives the table, JSON and Compact PDF."""

    st.title("Consolidated Product Summary")
    date_type, platform, all_dates, date_range_col = _render_platform_filter()
    if not cross_platform_backend_available(platform):
        st.info(f"{platform} Consolidated Product Summary is not configured yet.")
        return

    if snapshot is None and platform == SHOPEE_MY.display_name and date_type is CrossPlatformDateType.ORDER_CREATED:
        _render_shopee_my_pos(date_range_col, all_dates)
        return

    try:
        source = (
            snapshot
            if snapshot is not None
            else _load_cross_platform_reporting_snapshot(platform, date_type)
        )
    except (HistoricalInvoiceStorageError, CrossPlatformProductSummaryError) as error:
        st.error(f"Consolidated Product Summary is unavailable: {error}")
        return

    with date_range_col:
        date_range = _render_date_filters(
            source, platform=platform, date_type=date_type, all_dates=all_dates
        )
    if date_range is None:
        return
    from_date, to_date = date_range
    try:
        summary = build_cross_platform_product_summary(
            source,
            platform=platform,
            date_type=date_type,
            from_date=from_date,
            to_date=to_date,
        )
    except CrossPlatformProductSummaryError as error:
        st.error(f"Consolidated Product Summary is unavailable: {error}")
        return

    # The weekly POS report includes To Ship and only excludes cancellations.
    # Use the same filtered summary for dashboard, table and both export formats.
    summary = pos_export_summary(summary)
    summary_frame = _summary_frame(summary)
    currency_code = summary.currency_code
    _render_summary_dashboard(summary_frame, currency_code=currency_code)

    st.subheader("Product Summary")
    if summary_frame.empty:
        st.info(
            "No committed product rows match the selected platform and "
            f"{date_type.calendar_label}s."
        )
        return
    _render_product_table(summary_frame, currency_code)
    st.download_button(
        "Export as JSON File",
        export_cross_platform_compact_barcode_json(summary),
        file_name="consolidated-product-summary-compact-barcode.json",
        mime="application/json",
        icon=":material/data_object:",
        type="primary",
    )
    st.download_button(
        "Export Compact Barcode PDF",
        export_cross_platform_compact_barcode_pdf(summary),
        file_name="consolidated-product-summary-compact-barcode.pdf",
        mime="application/pdf",
        icon=":material/qr_code_2:",
    )



def _render_product_table(summary_frame, currency_code, *, key="cross_platform_product_summary_table_v2"):
    st.dataframe(
        summary_frame,
        hide_index=True,
        key=key,
        column_order=PRODUCT_SUMMARY_COLUMNS,
        column_config={
            "No.": st.column_config.NumberColumn("No.", format="%d", width="small"),
            "SKU Code": st.column_config.TextColumn("SKU Code"),
            "NAV": st.column_config.TextColumn("NAV"),
            "Description": st.column_config.TextColumn("Description"),
            "Qty": st.column_config.NumberColumn("Qty", format="%d", width="small"),
            "UOM": st.column_config.TextColumn("UOM", width="small"),
            "Unit Price": st.column_config.NumberColumn(
                "Unit Price", format=streamlit_currency_format(currency_code)
            ),
            "Original Sales": st.column_config.NumberColumn(
                "Original Sales", format=streamlit_currency_format(currency_code)
            ),
            "Disc Amt": st.column_config.NumberColumn(
                "Disc Amt", format=streamlit_currency_format(currency_code)
            ),
            "Amount": st.column_config.NumberColumn(
                "Amount", format=streamlit_currency_format(currency_code)
            ),
        },
        height=320,
    )


def _render_shopee_my_pos(date_range_col, all_dates):
    try:
        repository = configured_uat2_data_settings(SHOPEE_MY).create_full_order_current_repository()
        if not isinstance(repository, PostgresFullOrderCurrentRepository):
            st.error("Shopee MY POS tracking requires PostgreSQL.")
            return
        view = read_pos_export_view(repository)
    except (HistoricalInvoiceStorageError, SQLAlchemyError):
        st.error("Shopee MY POS tracking is unavailable. Check the PostgreSQL connection and tracking migration.")
        return

    with date_range_col:
        date_range = _render_date_filter_options(
            view.dates, platform=SHOPEE_MY.display_name,
            date_type=CrossPlatformDateType.ORDER_CREATED, all_dates=all_dates,
        )
    _render_current_period_pos(repository, view, date_range)

    st.subheader("Pending Shipment Order Tracking")
    st.caption("All dates. Export selected shipped orders in a separate POS batch.")
    selectable = view.selectable
    _render_tracking_dashboard(view.trackers, selectable, view.historical_review)
    selected = _render_tracking_selection(selectable)
    try:
        plan = prepare_pos_export(view, None, selected)
    except CrossPlatformProductSummaryError as error:
        st.error(str(error))
    else:
        st.caption(
            f"Selected · {len(plan.selected):,} orders · {plan.selected_quantity:,} units · "
            f"{format_currency(plan.selected_amount, 'MYR')}"
        )
        if st.button("Export Selected Pending Orders as JSON", type="primary", disabled=not plan.selected):
            _confirm_pos_dialog(repository, plan, new_pos_request())
    _render_tracking_table(view.trackers, selectable, view.historical_review)
    if view.holds:
        with st.expander(f"Other orders requiring review ({len(view.holds)})"):
            st.dataframe([
                {"Order ID": row["order_id"], "Order Date": row["order_created_date"],
                 "Status": row["raw_status"], "Review": display_full_order_review_reason(row["reason"])}
                for row in view.holds
            ], hide_index=True)
    _render_pos_history(repository)


def _render_current_period_pos(repository, view, date_range):
    try:
        summary = ordinary_product_summary(view, date_range)
        frame = _summary_frame(summary)
    except CrossPlatformProductSummaryError as error:
        st.error(str(error))
        return
    _render_summary_dashboard(frame, currency_code="MYR")
    st.subheader("Product Summary")
    if frame.empty:
        st.info("No committed shipped orders match the selected dates.")
        return
    _render_product_table(frame, "MYR")
    st.caption("Ordinary sales report · Verify existing POS bills before entering a downloaded report. Orders tracked as Unpaid or To Ship are permanently excluded.")
    with st.container(horizontal=True):
        st.download_button(
            "Export as JSON File", export_cross_platform_compact_barcode_json(summary),
            file_name="consolidated-product-summary-compact-barcode.json",
            mime="application/json", icon=":material/data_object:", type="primary", on_click="ignore",
        )
        st.download_button(
            "Export Compact Barcode PDF", export_cross_platform_compact_barcode_pdf(summary),
            file_name="consolidated-product-summary-compact-barcode.pdf", mime="application/pdf",
            icon=":material/qr_code_2:", on_click="ignore",
        )


def _render_tracking_selection(selectable):
    key = "pos_to_ship_selection"
    selected = [order_id for order_id in st.session_state.get(key, ()) if order_id in selectable]
    st.session_state[key] = selected
    options = sorted(selectable)
    with st.container(horizontal=True, gap="small"):
        st.button(
            "Select All Eligible", disabled=len(selected) == len(options),
            on_click=st.session_state.__setitem__, args=(key, options),
        )
        st.button(
            "Clear Selection", disabled=not selected,
            on_click=st.session_state.__setitem__, args=(key, []),
        )
    return st.multiselect("Select eligible orders", options, key=key, disabled=not options)


def _tracking_status(row, selectable, historical_review=frozenset()):
    if row["batch_id"] is not None:
        return "Review required" if row["decision"] == "REVIEW" or row["canonical_status"] == "CANCELLED" else "Exported"
    if row["order_id"] in historical_review:
        return "Review required"
    if row["order_id"] in selectable:
        return "Ready for export"
    if row["decision"] != "ACCEPTED":
        return "Review required"
    return {"CANCELLED": "Cancelled", "TO_SHIP": "Awaiting shipment",
            "UNPAID": "Awaiting shipment"}.get(row["canonical_status"], "Review required")


def _render_tracking_dashboard(trackers, selectable, historical_review=frozenset()):
    counts = Counter(_tracking_status(row, selectable, historical_review) for row in trackers)
    columns = st.columns(4, gap="small")
    for column, label, status in zip(
        columns,
        ("Ready to export", "Pending shipment", "Cancelled", "Needs review"),
        ("Ready for export", "Awaiting shipment", "Cancelled", "Review required"),
    ):
        column.metric(label, counts[status], border=True)
    exported_count = sum(row["batch_id"] is not None for row in trackers)
    st.caption(f"Exported tracked orders · {exported_count:,} · See Export History below")


def _render_tracking_table(trackers, selectable, historical_review=frozenset()):
    pending = [row for row in trackers if row["batch_id"] is None
               or _tracking_status(row, selectable, historical_review) == "Review required"]
    if not pending:
        st.info("No pending tracked orders.")
        return

    st.dataframe([
        {
            "Order ID": row["order_id"],
            "POS Status": (
                "Exported — review required" if row["batch_id"] is not None
                else _tracking_status(row, selectable, historical_review)
            ),
            "Previous Status": row["previous_status"],
            "Current Status": row["raw_status"],
            "Order Date": row["order_created_date"],
            "Qty": row["quantity"],
            "Sales Amount": _as_number(row["sales_amount"]) if row["sales_amount"] is not None else None,
            "Review": " · ".join(filter(None, (
                display_full_order_review_reason(row["reason"]),
                display_full_order_review_reason("Historical POS entry requires verification")
                if row["order_id"] in historical_review else None,
            ))),
        }
        for row in sorted(pending, key=lambda row: row["order_id"] not in selectable)
    ], hide_index=True, height=min(330, 38 + 35 * len(pending)), column_config={
        "Order ID": st.column_config.TextColumn(pinned=True),
        "Order Date": st.column_config.DateColumn(format="DD MMM YYYY"),
        "Qty": st.column_config.NumberColumn(format="%d", width="small"),
        "Sales Amount": st.column_config.NumberColumn(format=streamlit_currency_format("MYR")),
        "Review": st.column_config.TextColumn(width="medium"),
    })


def _confirmation_rows(plan):
    return [{
        "Source": "Selected pending shipment orders" if plan.selected else "Current period",
        "Orders": len({row.order_id for row in plan.summary.source_items}),
        "Qty": plan.base_quantity + plan.selected_quantity,
        "Sales subtotal": format_currency(plan.base_amount + plan.selected_amount, plan.summary.currency_code),
    }]


@st.dialog("Confirm POS export", width="medium")
def _confirm_pos_dialog(repository, plan, request_id):
    if plan.selected:
        st.write("Generate a separate JSON export for these selected pending shipment orders.")
    else:
        st.write("Generate JSON and Compact Barcode PDF files for the current-period orders.")
    st.dataframe(_confirmation_rows(plan), hide_index=True, column_config={
        "Sales subtotal": st.column_config.TextColumn(alignment="right"),
    })
    st.caption("Exported means the files were generated. Verify the actual POS bill before re-entry.")
    with st.form("pos_export_confirmation", border=False, enter_to_submit=False):
        with st.container(horizontal=True, gap="small"):
            confirmed = st.form_submit_button("Confirm export", type="primary")
            cancelled = st.form_submit_button("Cancel")
    if cancelled:
        st.rerun()
    if confirmed:
        try:
            batch_id = confirm_pos_export(
                repository, plan, request_id,
                actor=st.session_state.get("authenticated_username", "authenticated user"),
            )
        except CrossPlatformProductSummaryError as error:
            st.error(str(error))
        except Exception:
            st.error("Export could not be confirmed. Check Export History before retrying.")
        else:
            st.session_state["pos_last_export_batch"] = batch_id
            st.rerun()


def _render_pos_history(repository):
    try:
        history = pos_history(repository)
        # Keep the expansion default stable across widget reruns. The user can
        # still collapse it manually; a one-shot export flag must not close it.
        with st.expander(f"Export History ({len(history)})", expanded=bool(history)):
            if not history:
                st.caption("No confirmed exports.")
                return
            st.caption("Verify the actual POS bill before re-entry. A confirmed export records file creation.")
            by_id = {row["batch_id"]: row for row in history}

            def label(batch_id):
                row = by_id[batch_id]
                amount = format_currency(row["amount"], "MYR")
                local_time = row["created_at"].astimezone(ZoneInfo("Asia/Kuala_Lumpur"))
                return f"{row['source']} · {local_time:%d %b %Y %H:%M} MYT · {row['quantity']} units · {amount} · {str(batch_id)[:8]}"

            batch_key = "pos_history_batch"
            newest = st.session_state.pop("pos_last_export_batch", None)
            if newest in by_id:
                st.session_state[batch_key] = newest
            elif st.session_state.get(batch_key) not in by_id:
                st.session_state[batch_key] = next(iter(by_id))
            chosen = st.selectbox(
                "Confirmed export batch", list(by_id), format_func=label, key=batch_key,
            )
            json_file, pdf_file = pos_history_files(repository, chosen)
            with st.container(horizontal=True):
                st.download_button(
                    "Download JSON", json_file, file_name=f"pos-export-{chosen}.json",
                    mime="application/json", on_click="ignore",
                )
                st.download_button(
                    "Download Compact Barcode PDF", pdf_file, file_name=f"pos-export-{chosen}.pdf",
                    mime="application/pdf", on_click="ignore",
                )
            if st.checkbox("Show orders in this batch", key=f"pos_history_orders_{chosen}"):
                orders = pos_history_orders(repository, chosen)
                snapshot = pos_history_snapshot(repository, chosen)
                _render_pos_history_details(orders, snapshot, chosen)
    except (SQLAlchemyError, CrossPlatformProductSummaryError):
        st.error("Export History is temporarily unavailable.")


def _render_pos_history_details(orders, snapshot, chosen):
    # Source status and product rows are frozen at the time of export.
    status_by_order = {
        item["order_id"]: item.get("full_order_status")
        for item in snapshot["source_items"]
    }
    order_tab, product_tab = st.tabs(["Order Level", "Consolidated Product Summary"])
    with order_tab:
        st.caption(f"{len(orders):,} orders · Status at the time of export")
        st.dataframe([
            {"Order ID": row["order_id"], "POS Status": "Exported",
             "Status at Export": status_by_order.get(row["order_id"]),
             "Order Date": row["order_created_date"],
             "Source": "Pending shipment carry-over" if row["selected"] else "Current period",
             "Qty": row["quantity"], "Sales Amount": _as_number(row["sales_amount"])}
            for row in orders
        ], hide_index=True, height=min(330, 38 + 35 * len(orders)), column_config={
            "Order ID": st.column_config.TextColumn(pinned=True),
            "Order Date": st.column_config.DateColumn(format="DD MMM YYYY"),
            "Qty": st.column_config.NumberColumn(format="%d", width="small"),
            "Sales Amount": st.column_config.NumberColumn(format=streamlit_currency_format("MYR")),
        }, key=f"pos_history_order_table_{chosen}")
    with product_tab:
        st.caption("Frozen product summary from this confirmed export, not current order data.")
        frame = _history_product_frame(snapshot)
        _render_summary_dashboard(frame, currency_code="MYR")
        _render_product_table(frame, "MYR", key=f"pos_history_product_table_{chosen}")


def _history_product_frame(snapshot):
    rows = [
        {"No.": row["number"], "SKU Code": row["sku_code"], "NAV": row["nav"],
         "Description": row["product_name"], "Qty": row["quantity"], "UOM": row["uom"] or "EA",
         "Unit Price": _as_number(Decimal(row["unit_price"])),
         "Original Sales": _as_number(Decimal(row["unit_price"]) * row["quantity"]),
         "Disc Amt": _as_number(Decimal(row["discount_amount"])),
         "Amount": _as_number(Decimal(row["amount"]))}
        for row in snapshot["product_rows"]
    ]
    return pd.DataFrame(rows, columns=PRODUCT_SUMMARY_COLUMNS)




def _render_platform_filter():
    date_type_col, platform_col, date_range_col, all_dates_col = st.columns(
        (1, 1, 2, 1),
        gap="small",
    )
    with date_type_col:
        date_type = st.selectbox(
            "Date Type",
            tuple(CrossPlatformDateType),
            format_func=lambda value: value.value,
            key="cross_platform_reporting_date_type",
        )
        st.caption(f"Current view: {date_type.value}")
    with platform_col:
        if st.session_state.get(_PLATFORM_KEY) not in PLATFORM_OPTIONS:
            st.session_state[_PLATFORM_KEY] = SHOPEE_MY.display_name
        platform = st.selectbox(
            "Platform",
            PLATFORM_OPTIONS,
            key=_PLATFORM_KEY,
        )
    with all_dates_col:
        date_scope = st.selectbox(
            "Date range",
            (_CUSTOM_DATE_RANGE, _ALL_DATES_RANGE),
            key=_DATE_SCOPE_KEY,
        )
        all_dates = date_scope == _ALL_DATES_RANGE
    return date_type, platform, all_dates, date_range_col


def _render_date_filters(
    snapshot: CrossPlatformReportingSnapshot,
    *,
    platform: str,
    date_type: CrossPlatformDateType,
    all_dates: bool,
) -> tuple[date, date] | None:
    return _render_date_filter_options(
        snapshot.available_dates(platform, date_type),
        platform=platform, date_type=date_type, all_dates=all_dates,
    )


def _render_date_filter_options(options, *, platform, date_type, all_dates):
    key = f"{_DATE_RANGE_KEY}_{platform}_{date_type.name}"
    if not options:
        st.date_input("From Date / To Date", value=(), key=f"{key}_empty", disabled=True)
        st.info(f"No {date_type.calendar_label}s are available for the selected platform.")
        return None

    minimum, maximum = options[0], options[-1]
    if all_dates:
        # Key the displayed full interval by its bounds so a refresh also updates the widget.
        st.date_input(
            "From Date / To Date", value=(minimum, maximum), min_value=minimum, max_value=maximum,
            key=f"{key}_all_{minimum}_{maximum}", disabled=True,
        )
        return minimum, maximum

    previous_range = st.session_state.get(key, ())
    selected = st.date_input(
        "From Date / To Date", value=(), min_value=minimum, max_value=maximum, key=key,
    )
    if previous_range and not selected:
        st.warning("The previous range is outside the available dates. Select a new range.")
        return None
    if not isinstance(selected, tuple):
        return None

    # Streamlit limits the calendar's bounds. The committed date set can have gaps within them.
    available = set(options)
    missing = dict.fromkeys(day for day in selected if day not in available)
    if missing:
        replacements = ", ".join(
            f"{day.isoformat()} (nearest committed date: {min(options, key=lambda option: abs(option - day))})"
            for day in missing
        )
        st.warning(
            f"No committed {date_type.calendar_label} for {replacements}. "
            "Choose start and end dates with committed records."
        )
        return None
    if len(selected) != 2:
        st.caption("Select a start and end date. Select the same day twice for a one-day report.")
        return None
    from_date, to_date = selected
    if from_date > to_date:
        st.error("From Date must be on or before To Date.")
        return None
    return from_date, to_date


def _summary_frame(summary) -> pd.DataFrame:
    rows = [
        {
            "No.": row.number,
            "SKU Code": row.sku_code,
            "NAV": row.nav,
            "Description": row.product_name,
            "Qty": row.quantity,
            "UOM": row.uom or "EA",
            "Unit Price": _as_number(row.unit_price),
            "Original Sales": _as_number(row.original_sales),
            "Disc Amt": _as_number(row.discount_amount),
            "Amount": _as_number(row.amount),
        }
        for row in summary.product_rows
    ]
    return pd.DataFrame(rows, columns=PRODUCT_SUMMARY_COLUMNS)


def _render_summary_dashboard(summary_frame: pd.DataFrame, *, currency_code: str) -> None:
    total_product = len(summary_frame)
    total_quantity = sum(int(value) for value in summary_frame["Qty"])
    total_original_sales = sum(
        (Decimal(str(value)) for value in summary_frame["Original Sales"]),
        Decimal("0.00"),
    )
    total_discount_given = sum(
        (Decimal(str(value)) for value in summary_frame["Disc Amt"]),
        Decimal("0.00"),
    )
    total_amount = sum(
        (Decimal(str(value)) for value in summary_frame["Amount"]),
        Decimal("0.00"),
    )

    with st.container(horizontal=True, gap="small"):
        st.metric("Total Product", f"{total_product:,}", border=True)
        st.metric("Total Quantity", f"{total_quantity:,}", border=True)
        st.metric("Total Original Sales", format_currency(total_original_sales, currency_code), border=True)
        st.metric("Total Discount Given", format_currency(total_discount_given, currency_code), border=True)
        st.metric("Total Amount", format_currency(total_amount, currency_code), border=True)


def _as_number(value: Decimal) -> float:
    return float(value)
