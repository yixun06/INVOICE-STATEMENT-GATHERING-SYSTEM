"""Display-only wording for Full Order and POS tracking review reasons.

Raw validation reasons and decisions remain unchanged in services and storage.
Unknown reasons are preserved so new validation rules cannot disappear in the UI.
"""

from __future__ import annotations


_REASON_LABELS = {
    "Event time precedes order creation. Cancellation precedes order payment":
        "Event date before order creation; cancellation before payment.",
    "Event time precedes order creation":
        "Event date before order creation.",
    "Cancellation precedes order payment":
        "Cancellation date before payment.",
    "Item lines or product details differ from the locked shipment":
        "Product details differ from the saved shipment.",
    "Return/refund evidence changed after shipment":
        "Return/refund status changed after shipment.",
    "Return or refund evidence requires POS review":
        "Return/refund recorded. Check POS before exporting.",
    "Cancellation after shipment requires POS review: locked item facts or prior shipment differ":
        "Cancelled after shipment; saved shipment details differ or are missing.",
    "Cancellation after shipment requires POS review: cancellation precedes shipment":
        "Cancellation date before shipment. Check the source.",
    "Cancellation after shipment requires POS review: conflicting event evidence":
        "Cancelled after shipment; event dates conflict.",
    "Cancellation after shipment requires POS review":
        "Cancelled after shipment. Check the previous POS entry.",
    "A later order status is already recorded":
        "Older order status; newer status already saved.",
    "Incoming status is not a recognized forward shipment transition":
        "Order status did not follow the expected shipment sequence.",
    "Unrecognized order status; shipment eligibility requires manual review":
        "Unknown order status. Check shipment eligibility.",
    "Lifecycle status conflicts with the observed events":
        "Order status conflicts with the source event dates.",
    "Historical POS entry requires verification":
        "Check whether this earlier order was already entered in POS.",
    "Stored sales amount or unit price is invalid":
        "Invalid saved sales amount or unit price.",
}


def display_full_order_review_reason(reason: str | None) -> str:
    """Translate known reasons without changing or suppressing unknown facts."""
    if not reason:
        return ""
    raw = reason.strip()
    prefix = "Full Order conflict: "
    if raw.startswith(prefix):
        raw = raw[len(prefix):]
    if raw in _REASON_LABELS:
        return _REASON_LABELS[raw]
    if raw.rstrip(".") in _REASON_LABELS:
        return _REASON_LABELS[raw.rstrip(".")]
    return reason


def display_full_order_review_reasons(reasons) -> str:
    return " ".join(filter(None, (display_full_order_review_reason(reason) for reason in reasons)))
