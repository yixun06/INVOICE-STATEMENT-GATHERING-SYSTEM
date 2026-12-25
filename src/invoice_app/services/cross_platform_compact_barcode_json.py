"""Machine-readable export of exactly the Compact Barcode PDF report.

Money uses decimal strings so downstream clients do not lose precision.
Identifiers remain strings, quantities are integers, and missing values are null.
No source order details or unfiltered rows are serialized.
"""

from __future__ import annotations

from dataclasses import asdict
from decimal import Decimal
import json

from src.invoice_app.services.cross_platform_compact_barcode_pdf import (
    build_cross_platform_compact_barcode_report,
)
from src.invoice_app.services.cross_platform_product_summary import (
    CrossPlatformProductSummary,
)


def _encode_decimal(value: object) -> str:
    if isinstance(value, Decimal):
        return format(value, "f")
    raise TypeError(f"Unsupported JSON value: {type(value).__name__}")


def export_cross_platform_compact_barcode_json(
    summary: CrossPlatformProductSummary,
) -> bytes:
    """Serialize the same already-filtered report, in the same row order as PDF."""

    report = build_cross_platform_compact_barcode_report(summary)
    payload = {
        "schema_version": 1,
        "date_type": summary.date_type.value,
        "from_date": summary.from_date.isoformat() if summary.from_date else None,
        "to_date": summary.to_date.isoformat() if summary.to_date else None,
        **asdict(report),
    }

    # Materialize the exact per-component scan quantity used by the PDF.
    # Keep all identifiers/statuses/financial allocations from the report untouched.
    for row_data, row in zip(payload["rows"], report.rows, strict=True):
        for component_data, component in zip(
            row_data["pos_components"], row.pos_components, strict=True
        ):
            component_data["scan_quantity"] = component.scan_quantity(row.report_quantity)

    return (
        json.dumps(payload, default=_encode_decimal, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    ).encode("utf-8")
