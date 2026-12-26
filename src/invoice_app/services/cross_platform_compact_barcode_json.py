"""Agent-ready JSON of exactly the same Compact Barcode PDF report.

A report is a read-only plan, not permission to post. Keep source metrics and
rows lossless; add deterministic POS candidates and fail-closed review flags.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict
from decimal import Decimal
from hashlib import sha256
import json

from src.invoice_app.services.compact_barcode_pdf import (
    BundleStatus, CompactBarcodeReport, CompactBarcodeRow, PriceStatus,
)
from src.invoice_app.services.cross_platform_compact_barcode_pdf import (
    build_cross_platform_compact_barcode_report,
)
from src.invoice_app.services.cross_platform_product_summary import (
    CrossPlatformProductSummary,
)
from src.invoice_app.services.market_context import SHOPEE_MY
from src.invoice_app.services.resolve_sku import (
    ResolveSkuIdentifierType, ResolveSkuParseStatus,
)

CENT = Decimal("0.01")
ZERO = Decimal("0.00")
POS_CUSTOMER_BY_PLATFORM = {SHOPEE_MY.display_name: "jh02-shopee"}


def _encode_decimal(value: object) -> str:
    if isinstance(value, Decimal):
        return format(value, "f")
    raise TypeError(f"Unsupported JSON value: {type(value).__name__}")


def _compact_json(value: object, *, sort_keys: bool = False) -> str:
    return json.dumps(value, default=_encode_decimal, ensure_ascii=False,
                      separators=(",", ":"), sort_keys=sort_keys, allow_nan=False)


def _is_cent(value: Decimal) -> bool:
    return value.is_finite() and value == value.quantize(CENT)


def _money_reconciles(original: Decimal, discount: Decimal, net: Decimal) -> bool:
    return (all(_is_cent(value) for value in (original, discount, net))
            and original >= ZERO and net >= ZERO and original - discount == net)


def _candidate(quantity: int | None, original: Decimal, discount: Decimal,
               net: Decimal, *, unit_price: Decimal | None = None) -> dict | None:
    """Return an exact mathematical entry only; never round a residual away."""
    if quantity is None or quantity <= 0 or not _money_reconciles(original, discount, net):
        return None
    if discount < ZERO:
        price = net / quantity
        line_discount = ZERO
        mode = "override"
    else:
        price = original / quantity if unit_price is None else unit_price
        line_discount = discount
        mode = "standard"
    if not _is_cent(price) or price < ZERO or price * quantity - line_discount != net:
        return None
    return {
        "mode": mode, "unit_price": price.quantize(CENT),
        "line_discount_total": line_discount.quantize(CENT),
    }


def _lookup(row: CompactBarcodeRow, component=None, *, parent_nav_safe: bool) -> dict:
    """Use explicit identifiers only; never use a bundle parent's NAV for a component."""
    options = {}
    barcode = component.barcode if component is not None else row.barcode
    if barcode:
        options["barcode"] = barcode
    if component is not None and component.identifier:
        if component.identifier_type is ResolveSkuIdentifierType.NAV:
            options["nav_code"] = component.identifier
        elif component.identifier_type is ResolveSkuIdentifierType.MANUAL_CODE:
            options["manual_code"] = component.identifier
    if parent_nav_safe and row.nav and "nav_code" not in options:
        options["nav_code"] = row.nav
    return options


def _entry(lookup: dict, quantity: int | None, original: Decimal,
           discount: Decimal, net: Decimal, *, unit_price: Decimal | None = None) -> dict:
    candidate = _candidate(quantity, original, discount, net, unit_price=unit_price)
    return {
        "lookup": lookup,
        "quantity": quantity,
        "expected_amount": net,
        "proposed_pricing": candidate,
    }


def _execution(row: CompactBarcodeRow, ordinal: int, shared_barcodes: set[str]) -> dict:
    reasons = []
    flags = []
    entries = []
    components = row.pos_components
    is_bundle = row.bundle_status is not BundleStatus.NORMAL or len(components) > 1
    row_money_valid = _money_reconciles(row.original_sales, row.discount_given, row.amount)
    if not row_money_valid or not _is_cent(row.unit_price):
        reasons.append("SOURCE_MONEY_NOT_EXACT")
    if row.resolve_sku_warning:
        reasons.append("RESOLVE_SKU_CONFLICT")
    if any(c.status is ResolveSkuParseStatus.REVIEW_REQUIRED for c in components):
        reasons.append("COMPONENT_MAPPING_REVIEW")
    if row.bundle_status is BundleStatus.REVIEW_REQUIRED:
        reasons.append("BUNDLE_QUANTITY_REVIEW")
    if row.price_status is PriceStatus.ROUNDING_REVIEW_REQUIRED:
        reasons.append("ROUNDING_REVIEW")
    if row.price_status is PriceStatus.BUNDLE_PRICE_REVIEW_REQUIRED or is_bundle:
        # The shared PDF requires actual POS bundle-price review, even if the
        # source allocation yields mathematically exact component candidates.
        reasons.append("BUNDLE_PRICE_REVIEW")
    if row.discount_given < ZERO:
        flags.append("NEGATIVE_SOURCE_DISCOUNT")
    if set(c.barcode for c in components if c.barcode) & shared_barcodes or row.barcode in shared_barcodes:
        flags.append("SHARED_BARCODE")

    if not row.resolve_sku_warning and not any(
        c.status is ResolveSkuParseStatus.REVIEW_REQUIRED for c in components
    ):
        if is_bundle:
            allocations = row.pos_component_allocations
            if components and len(allocations) == len(components) and all(
                c.scan_quantity(row.report_quantity) == a.pos_quantity and a.pos_quantity > 0
                and _money_reconciles(a.original_sales, a.discount_given, a.amount)
                for c, a in zip(components, allocations, strict=True)
            ) and all(
                sum((getattr(a, field) for a in allocations), ZERO) == getattr(row, field)
                for field in ("original_sales", "discount_given", "amount")
            ):
                for component, allocation in zip(components, allocations, strict=True):
                    entries.append(_entry(
                        _lookup(row, component, parent_nav_safe=False),
                        allocation.pos_quantity, allocation.original_sales,
                        allocation.discount_given, allocation.amount,
                    ))
            else:
                reasons.append("BUNDLE_ALLOCATION_UNPROVEN")
        else:
            component = components[0] if len(components) == 1 else None
            quantity = (component.scan_quantity(row.report_quantity) if component
                        else row.effective_scan_quantity)
            if quantity != row.report_quantity or quantity is None or quantity <= 0:
                reasons.append("SCAN_QUANTITY_UNPROVEN")
            else:
                entries.append(_entry(
                    _lookup(row, component, parent_nav_safe=True),
                    quantity, row.original_sales, row.discount_given, row.amount,
                    unit_price=row.unit_price,
                ))

    if not entries:
        reasons.append("NO_PROVEN_ENTRY")
    for entry in entries:
        if not any(key in entry["lookup"] for key in ("barcode", "nav_code")):
            reasons.append("IDENTIFIER_REVIEW")
        if "barcode" not in entry["lookup"]:
            flags.append("MANUAL_LOOKUP")
        if entry["proposed_pricing"] is None:
            reasons.append("PRICE_NOT_EXACT")
    if not is_bundle and entries and row.price_status is PriceStatus.OVERRIDE_REQUIRED:
        pricing = entries[0]["proposed_pricing"]
        if pricing is None or pricing["mode"] != "override" or pricing["unit_price"] != row.pos_override_unit_price:
            reasons.append("PDF_OVERRIDE_MISMATCH")
            entries[0]["proposed_pricing"] = None
    if not row_money_valid or "SOURCE_MONEY_NOT_EXACT" in reasons:
        for entry in entries:
            entry["proposed_pricing"] = None
    if entries and sum((entry["expected_amount"] for entry in entries), ZERO) != row.amount:
        reasons.append("ENTRY_TOTAL_MISMATCH")
        for entry in entries:
            entry["proposed_pricing"] = None

    qty = None
    if not row.resolve_sku_warning:
        quantities = ([c.scan_quantity(row.report_quantity) for c in components]
                      if components else [row.effective_scan_quantity])
        if quantities and all(q is not None and q > 0 for q in quantities):
            qty = sum(quantities)
    if qty is None:
        reasons.append("SCAN_QUANTITY_UNPROVEN")
    elif entries and sum(entry["quantity"] for entry in entries) != qty:
        reasons.append("ENTRY_QUANTITY_MISMATCH")
        for entry in entries:
            entry["proposed_pricing"] = None

    # Exact override amounts are still proposed, not authorized. A review row
    # may retain useful component targets but may never be acted on until reviewed.
    review = bool(reasons)
    mode = "review" if review else entries[0]["proposed_pricing"]["mode"]
    return {"row_id": f"r{ordinal:04d}", "mode": mode,
            "scan_quantity": qty, "review_reasons": sorted(set(reasons)),
            "flags": sorted(set(flags)), "entries": entries}


def _agent_summary(report: CompactBarcodeReport, executions: list[dict]) -> dict:
    def total(field: str) -> Decimal:
        return sum((getattr(row, field) for row in report.rows), ZERO)
    review_count = sum(e["mode"] == "review" for e in executions)
    unknown_qty = sum(e["scan_quantity"] is None for e in executions)
    known_qty = sum(e["scan_quantity"] or 0 for e in executions)
    return {
        "product_rows": len(report.rows),
        "report_quantity": sum(row.report_quantity for row in report.rows),
        "original_sales": total("original_sales"),
        "discount_given": total("discount_given"),
        "amount": total("amount"),
        "total_scan_quantity": None if unknown_qty else known_qty,
        "known_scan_quantity": known_qty,
        "unknown_scan_quantity_rows": unknown_qty,
        "review_rows": review_count,
        "non_review_rows": len(report.rows) - review_count,
    }


def export_cross_platform_compact_barcode_json(summary: CrossPlatformProductSummary) -> bytes:
    """Produce an exact shared PDF snapshot plus a compact, read-only POS plan."""
    report = build_cross_platform_compact_barcode_report(summary)
    payload = {
        "schema_version": 2,
        "pos_customer": POS_CUSTOMER_BY_PLATFORM.get(report.platform),
        "date_type": summary.date_type.value,
        "from_date": summary.from_date.isoformat() if summary.from_date else None,
        "to_date": summary.to_date.isoformat() if summary.to_date else None,
        **asdict(report),
    }
    # Stable snapshot identity. Checkpoints must use report_id + row_id, not
    # row number alone or the filename. Never hash nondeterministic PDF bytes.
    payload["report_id"] = sha256(_compact_json(payload, sort_keys=True).encode("utf-8")).hexdigest()
    rows = payload.pop("rows")
    counts = Counter(
        barcode for row in report.rows for barcode in
        ({c.barcode for c in row.pos_components if c.barcode} | ({row.barcode} if row.barcode else set()))
    )
    shared = {barcode for barcode, count in counts.items() if count > 1}
    executions = []
    for ordinal, (row_data, row) in enumerate(zip(rows, report.rows, strict=True), 1):
        for component_data, component in zip(row_data["pos_components"], row.pos_components, strict=True):
            component_data["scan_quantity"] = component.scan_quantity(row.report_quantity)
        execution = _execution(row, ordinal, shared)
        row_data["execution"] = execution
        executions.append(execution)
    payload["execution_summary"] = _agent_summary(report, executions)
    payload["agent_policy"] = {
        "purpose": "Read-only POS plan, not authorization to enter or post sales.",
        "amount_tolerance": "0.00",
        "final_posting_authorized": False,
        "rules": [
            "Confirm POS, period, authorization and existing draft/posted entries before any write; reconcile interruptions before retry.",
            "Select and verify the exact pos_customer code before entering sales; if null, stop and obtain the correct customer from the user. Never substitute a different customer.",
            "Checkpoint using report_id and row_id in source order; do not merge shared barcodes or invent identifiers. Verify product/NAV before entry.",
            "Use only supplied barcode or NAV lookup (manual_code is evidence for review); preserve leading zeros. For bundles use component identities, never parent NAV or report quantity.",
            "Use proposed_pricing only after verifying live POS controls, identity and authorization. line_discount_total is the whole entry discount; override already includes the negative source discount.",
            "Review rows before any write to that row. Never guess, round away a difference, split, or override without authorization. Bundle allocations are source totals, not unit prices.",
            "Verify actual item, quantity and exact net amount after each entry; reconcile component totals to row amount once and all rows to execution_summary.amount. Record observed values externally. Do not finalize before all checks and explicit approval.",
        ],
    }
    # One compact row per line makes large reports easy to stream or chunk
    # without the token overhead of repeating a long workflow per product.
    return ("{\n" + ",\n".join(_compact_json(key) + ":" + _compact_json(value)
                                for key, value in payload.items())
            + ',\n"rows":[\n' + ",\n".join(_compact_json(row) for row in rows)
            + "\n]\n}\n").encode("utf-8")
