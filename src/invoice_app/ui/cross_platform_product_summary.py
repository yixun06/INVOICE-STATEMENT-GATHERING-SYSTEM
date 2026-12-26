"""Live, read-only Consolidated Product Summary page."""

from __future__ import annotations

from base64 import b64decode
from datetime import date
from decimal import Decimal

import pandas as pd
import streamlit as st

from src.invoice_app.services import pos_weekly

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
from src.invoice_app.services.market_context import MarketConfigurationUnavailable, SHOPEE_MY, resolve_market_context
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

    tracked = platform == SHOPEE_MY.display_name and pos_weekly.configured()
    if tracked:
        if date_type is CrossPlatformDateType.ORDER_CREATED and not all_dates:
            with date_range_col:
                mode = st.radio("MY workflow", ["Weekly POS", "Reference dates"], horizontal=True)
            if mode == "Weekly POS":
                try:
                    _weekly_panel()
                except (pos_weekly.WeeklyError, HistoricalInvoiceStorageError, MarketConfigurationUnavailable) as error:
                    st.error(str(error))
                return
        st.warning("Reference only. No POS entry or downloads. Use Order Created Date → Selected dates → Weekly POS.")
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

    _show_report(pos_export_summary(summary), downloads=not tracked)


def _weekly_panel():
    repository = configured_uat2_data_settings(SHOPEE_MY).create_full_order_current_repository()
    state, summary, batch = pos_weekly.weekly(repository)
    revision = state["revision"]
    active = state["active"]
    st.subheader(f"MY posting week · {batch['start']} through {batch['end']} inclusive")
    st.caption("Order Created Date plus eligible carryover, including late discoveries. "
               "Report dates identify the posting week. Check actual creation dates below.")
    if state["history"]:
        last = state["history"][-1]
        st.info(f"Last closed week {last['start']} · {last['bill'] or 'No sales'} · RM {last['net']}")
    if state["latest"]:
        st.caption(f"Workbook first committed {state['latest']['captured']} · {len(state['latest']['rows'])} orders")
    if active:
        st.warning(f"Active report {batch['report_id']} · RM {batch['net']}. "
                   "Downloads do not record a sale. If the outcome is uncertain, do not repost.")
    if active and batch["review"]:
        st.info("Finish the active batch before resolving Review orders.")
    if batch["review"]:
        st.warning("Review required. Held orders and baseline exceptions receive no automatic entry or reversal.")
    with st.expander("Order audit · eligible, pending, cancelled and review"):
        audit = {k: "Eligible" for k in batch["orders"]}
        audit.update(batch["pending"])
        audit.update({k: "Cancelled" for k in batch["cancelled"]})
        audit.update({k: f"Review · {v}" for k, v in batch["review"].items()})
        st.dataframe([{"Order": k, "Created": state["known"].get(k), "Decision": v}
                      for k, v in audit.items()], hide_index=True)
    if active and active["hold"]:
        st.error(active["hold"])
        return

    def apply(action, **kwargs):
        pos_weekly.weekly(repository, action=action, revision=revision,
                          report_id=batch.get("report_id"), **kwargs)
        st.rerun()

    release = None
    if active and active["orders"]:
        hold = st.empty()
        step = pos_weekly.entry_step(active)
        st.info("Already successful? Skip downloads and record the receipt below.")
        safe = st.checkbox("I checked POS. No successful bill exists for this report and any draft is reconciled.",
                           key=f"safe-{revision}")
        if st.button(f"{step.title()} and show downloads", disabled=not safe, key=f"{step}-{revision}"):
            revision, release = pos_weekly.weekly(
                repository, action=step, revision=revision, report_id=batch["report_id"], confirmed=safe)
        if hold.button("Hold for partial, duplicate or unknown POS result", key=f"hold-{revision}"):
            apply("hold")
    elif not active:
        missing = [key for key, reason in batch["pending"].items() if reason == "Missing from latest upload"]
        older = sum(state["known"][key] < batch["start"] for key in missing)
        st.caption(f"Missing from current upload - {len(missing) - older} this week - {older} older pending. "
                   "Missing orders carry forward.")
        if batch["review"]:
            with st.expander("Review corrected order"):
                key = st.selectbox("Review order", sorted(batch["review"]), key=f"review-{revision}")
                target, issue = pos_weekly.review_target(state, summary, key, state["current"])
                if issue:
                    st.info(issue)
                else:
                    checked = st.checkbox(f"I verified the corrected export for {key}. Restore as {target}.",
                                          key=f"restore-{revision}-{key}")
                    if st.button("Resolve review", disabled=not checked, key=f"resolve-{revision}-{key}"):
                        apply("resolve", order_id=key, confirmed=checked)
    if summary.product_rows:
        _show_report(summary, downloads=bool(release), frozen=release)
    else:
        st.info("No eligible orders.")
    if not active:
        if issue := pos_weekly.coverage_issue(state, summary):
            st.warning(issue)
            return
        checked = st.checkbox("I verified the latest complete upload covers this week and checked earlier pending orders.",
                              key=f"coverage-{revision}")
        if st.button("Prepare weekly batch", disabled=not checked, key=f"prepare-{revision}"):
            apply("prepare", confirmed=checked)
    elif not batch["orders"]:
        if st.button("I reviewed pending, cancelled and held orders. Close empty week.", key=f"close-{revision}"):
            apply("close")
    else:
        bill = st.text_input("Successful POS Bill No", key=f"bill-{revision}")
        net = st.text_input("Verified POS net (RM)", key=f"net-{revision}")
        done = st.checkbox("I verified one successful POS bill for this entire batch.", key=f"done-{revision}")
        if st.button("Record receipt and advance", disabled=not done, key=f"confirm-{revision}"):
            apply("confirm", bill=bill, net=net, confirmed=done)


def _show_report(summary, *, downloads, frozen=None):
    summary_frame = _summary_frame(summary)
    currency_code = summary.currency_code
    _render_summary_dashboard(summary_frame, currency_code=currency_code)

    st.subheader("Product Summary")
    if summary_frame.empty:
        st.info(
            "No committed product rows match the selected platform and "
            f"{summary.date_type.calendar_label}s."
        )
        return
    st.dataframe(
        summary_frame,
        hide_index=True,
        key="cross_platform_product_summary_table_v2",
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
    if not downloads:
        return
    st.download_button(
        "Export as JSON File",
        frozen["json"].encode() if frozen else export_cross_platform_compact_barcode_json(summary),
        file_name="consolidated-product-summary-compact-barcode.json",
        mime="application/json",
        on_click="ignore" if frozen else "rerun",
        icon=":material/data_object:",
        type="primary",
    )
    st.download_button(
        "Export Compact Barcode PDF",
        b64decode(frozen["pdf"]) if frozen else export_cross_platform_compact_barcode_pdf(summary),
        file_name="consolidated-product-summary-compact-barcode.pdf",
        mime="application/pdf",
        on_click="ignore" if frozen else "rerun",
        icon=":material/qr_code_2:",
    )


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
    options = snapshot.available_dates(platform, date_type)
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
