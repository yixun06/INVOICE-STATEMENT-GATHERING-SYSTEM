"""Shopee MY order-created weeks. Only a verified receipt consumes a batch."""
from base64 import b64encode
from collections import defaultdict
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import re

from ..repositories.shopee_full_order_current_repository import (
    FullOrderCurrentSnapshot, shipment_stage,
)
from .cross_platform_compact_barcode_json import export_cross_platform_compact_barcode_json
from .cross_platform_compact_barcode_pdf import export_cross_platform_compact_barcode_pdf
from .cross_platform_product_summary import (
    CrossPlatformDateType, CrossPlatformProductSummary, SHOPEE_MY, _aggregate_product_rows,
    _direct_full_order_amounts, _full_order_current_reporting_items_from_snapshot,
)
from .pos_weekly_store import MY, WEEK, WeeklyError, _digest, configured, journal, money, require

WAIT = {"to ship", "unpaid", "to pay"}
CANCEL = {"cancelled", "canceled", "cancel"}


def _now():
    return datetime.now(timezone(timedelta(hours=8)))


def _status(value):
    return " ".join(value.casefold().split())


def sync_with_evidence(repository, batch):
    if not configured() or batch.orders[0].market != MY:
        return repository.sync(batch)
    with journal() as (state, save):
        require(batch.syncable and all(o.market == MY for o in batch.orders))
        state["syncing"] = True
        save()
        try:
            result = repository.sync(batch)
            _capture(state, batch, result)
            state["syncing"] = False
            save()
        except Exception as exc:
            raise WeeklyError(
                "Full Order DB may have committed. Weekly POS evidence incomplete. "
                "Stop and verify DB and journal before recovery."
            ) from exc
        return result


def _sales_lines(lines):
    # Compare source facts independently of Product Master / scan mappings.
    return _digest(sorted([
        i.item_index, i.source_parent_sku, i.source_seller_sku, i.product_name, i.variation,
        i.quantity, str(i.unit_price.normalize()), str(i.product_subtotal.normalize())
    ] for i in lines))


def _capture(state, batch, result):
    decisions = {d.order_id: d for d in result.decisions}
    require(len(decisions) == len(result.decisions) == len(batch.orders))
    captured = _now().isoformat()
    state["sources"].setdefault(batch.source_hash, dict(
        week=state["start"], captured=captured, revision=state["revision"] + 1))
    lines = defaultdict(list)
    for item in batch.items:
        lines[item.order_id].append(item)
    refunds = {i.order_id for i in batch.items if i.return_refund_status.strip()}
    rows = {}
    cancelled = set(state["cancelled"])
    closed = set(state["posted"]) | cancelled
    active = state["active"]
    for order in batch.orders:
        key = order.order_id
        decision = decisions[key]
        require(decision.market == MY and decision.incoming_status == order.order_status)
        day = order.order_created_date.isoformat()
        status = _status(order.order_status)
        rows[key] = dict(day=day, status=order.order_status, decision=decision.status.value,
                         reasons=list(decision.review_reasons), refund=key in refunds,
                         sales=_sales_lines(lines[key]))
        if key not in state["known"] and day < state["activation"]:
            continue  # never introduce historical orders
        original = state["known"].setdefault(key, day)
        # The existing lock classifies even a new Unpaid as CONFLICT.
        # It can wait for a first shipment unless it contradicts a locked sale.
        waiting = status in {"unpaid", "to pay"} and not shipment_stage(decision.current_status)
        reason = None
        if original != day:
            reason = "Created date changed"
        elif key in refunds:
            reason = "Return/refund evidence"
        elif not waiting and (decision.review_reasons or decision.status.value == "CONFLICT"):
            reason = "Full Order conflict"
        elif not shipment_stage(status) and status not in WAIT | CANCEL:
            reason = "Unknown status"
        elif key in closed and (status in WAIT or (status in CANCEL) != (key in cancelled)):
            reason = "Closed order changed"
        if reason:
            state["review_since"][key] = state["revision"] + 1
            state["review"].setdefault(key, reason)
    state["latest"] = dict(week=state["start"], source=batch.source_hash, captured=state["sources"][batch.source_hash]["captured"], rows=rows)
    if active:
        for key in active["orders"]:
            if (key in state["review"] or key not in rows or not shipment_stage(rows[key]["status"])
                    or rows[key]["decision"] not in {"NEW", "UPDATED", "STATUS_ONLY", "UNCHANGED"}):
                active["hold"] = "Active source changed. Reconcile manually."


def _plan(state, current):
    start = date.fromisoformat(state["start"])
    end = start + WEEK - timedelta(days=1)
    latest = state["latest"]
    rows = latest["rows"] if latest.get("week") == state["start"] else {}
    orders = {o.order_id: o for o in current.orders}
    require(len(orders) == len(current.orders) and all(o.market == MY for o in current.orders)
            and all(i.market == MY and i.order_id in orders for i in current.items)
            and len({(i.order_id, i.item_index) for i in current.items}) == len(current.items))
    items = current.items_by_identity()
    known = state["known"].copy()
    for key, order in orders.items():
        if state["activation"] <= order.order_created_date.isoformat() <= end.isoformat():
            known.setdefault(key, order.order_created_date.isoformat())
    pending, cancelled, eligible = {}, [], []
    review = state["review"].copy()
    for key in sorted(known.keys() - set(state["posted"]) - set(state["cancelled"])):
        if known[key] > end.isoformat():
            continue
        incoming = rows.get(key)
        order = orders.get(key)
        lines = items.get((MY, key), ())
        if key in review:
            continue
        if not incoming:
            pending[key] = "Missing from latest upload"
            continue
        status = _status(incoming["status"])
        if status in {"unpaid", "to pay"} and not (order and shipment_stage(order.order_status)):
            pending[key] = incoming["status"]
        elif (not order or not lines or incoming["day"] != known[key]
              or order.order_created_date.isoformat() != known[key]
              or order.order_status != incoming["status"]
              or incoming["decision"] not in {"NEW", "UPDATED", "UNCHANGED", "STATUS_ONLY"}
              or incoming["reasons"] or incoming["refund"] or any(i.return_refund_status for i in lines)):
            review[key] = "Missing or conflicting Current evidence"
        elif status in CANCEL:
            cancelled.append(key)
        elif status in WAIT:
            pending[key] = incoming["status"]
        elif shipment_stage(order.order_status):
            eligible.append(key)
        else:
            review[key] = "Unknown status"
    selected = FullOrderCurrentSnapshot(
        tuple(orders[k] for k in eligible),
        tuple(i for k in eligible for i in items[MY, k]),
    )
    source = _direct_full_order_amounts(_full_order_current_reporting_items_from_snapshot(selected))
    require(len(source) == len(selected.items))
    summary = CrossPlatformProductSummary(
        SHOPEE_MY.display_name, CrossPlatformDateType.ORDER_CREATED, start, end, source,
        _aggregate_product_rows(source),
    )
    scope = dict(start=state["start"], end=end.isoformat(), orders=eligible,
                 pending=pending, cancelled=cancelled, review=review,
                 lines=json.loads(json.dumps([asdict(i) for i in source], default=str)))
    return summary, scope, known


def _freeze(summary, scope, latest):
    raw = export_cross_platform_compact_barcode_json(summary)
    payload = json.loads(raw)
    net = money(payload["execution_summary"]["amount"])
    require(net == sum(i.amount for i in summary.source_items))
    pdf = export_cross_platform_compact_barcode_pdf(summary) if scope["orders"] else b""
    return dict(**scope, report_id=payload["report_id"], net=str(net), hold=None,
                source=latest["source"], captured=latest["captured"], prepared=_now().isoformat(),
                json=raw.decode(), pdf=b64encode(pdf).decode())


def coverage_issue(state, summary):
    latest = state["latest"]
    if not latest or not latest["source"]:
        return "Sync a complete MY Full Order export."
    first = state["sources"][latest["source"]]
    if first["week"] != state["start"] or latest["week"] != state["start"]:
        return "Workbook already seen in an earlier posting week. Sync a fresh export."
    if datetime.fromisoformat(first["captured"]).date() <= summary.to_date:
        return "Sync a fresh complete export after the inclusive week ends. Re-upload cannot refresh it."
    return ""


def review_target(state, summary, key, current):
    if state["active"]:
        return None, "Finish the active batch first."
    if key in state["posted"] or key in state["cancelled"]:
        return None, "Already posted or cancelled."
    if key not in state["review"]:
        return None, "Correct the Current mismatch through Full Order sync."
    issue = coverage_issue(state, summary)
    if issue:
        return None, issue
    latest = state["latest"]
    row = latest["rows"].get(key)
    if not row or row["day"] > summary.to_date.isoformat():
        return None, "Missing from this period's export."
    if row["refund"] or row["reasons"] or row["decision"] not in {"NEW", "UPDATED", "UNCHANGED", "STATUS_ONLY"}:
        return None, "Unresolved refund or Full Order conflict."
    if state["sources"][latest["source"]]["revision"] <= state["review_since"].get(key, 0):
        return None, "Sync a fresh correction after the review."
    order = next((o for o in current.orders if o.order_id == key), None)
    lines = current.items_by_identity().get((MY, key))
    if (not order or not lines or row["day"] != state["known"][key]
            or order.order_created_date.isoformat() != row["day"] or order.order_status != row["status"]
            or any(i.return_refund_status for i in lines) or row.get("sales") != _sales_lines(lines)):
        return None, "Missing, refunded or inconsistent Current evidence."
    status = _status(row["status"])
    if shipment_stage(status):
        return "eligible", ""
    if status in WAIT:
        return "pending", ""
    if status in CANCEL:
        return "cancelled", ""
    return None, "Unknown status."


def entry_step(active):
    # A pre-upgrade active report might already have been downloaded.
    return "start" if active.get("attempts") == [] else "resume"


def weekly(repository, *, action="view", revision=None, report_id=None, bill="", net="",
           confirmed=False, order_id=None):
    with journal() as (state, save):
        active = state["active"]
        history = state["history"]
        if action == "confirm" and confirmed is True and not active and report_id and history:
            prior = history[-1]
            if (report_id == prior["report_id"] and bill.strip().casefold() == prior["bill"].casefold()
                    and money(net) == money(prior["net"])):
                return
        if action != "view":
            if revision != state["revision"]:
                if (action in {"start", "resume", "confirm"} and active
                        and report_id == active["report_id"] and not active["hold"]):
                    active["hold"] = "Stale POS action. Check bills and drafts before recovery."
                    save()
                raise WeeklyError("Stale weekly POS screen. Refresh and check the receipt.")
            if action not in {"prepare", "resolve"}:
                require(active and report_id == active["report_id"] and not active["hold"],
                        "No matching open batch. Check receipts and reconcile manually.")
        if action == "hold":
            active["hold"] = "Partial, duplicate or unknown POS outcome. Reconcile manually."
            save()
            return
        if active and active["hold"]:
            require(action == "view", active["hold"])
            return state, None, active
        current = repository.read_snapshot()
        summary, scope, known = _plan(state, current)
        if active and (any(scope[k] != active[k] for k in scope)
                       or export_cross_platform_compact_barcode_json(summary).decode() != active["json"]):
            active["hold"] = "Batch scope or report changed. Reconcile manually."
            save()
            if action != "view":
                raise WeeklyError(active["hold"])
            return state, None, active
        if action == "view":
            state["known"] = known
            state["current"] = current
            return state, summary, active or scope
        if action == "resolve":
            target, issue = review_target(state, summary, order_id, current)
            require(target, issue)
            require(confirmed is True, "Confirm the corrected order decision.")
            latest = state["latest"]
            state["resolutions"].append(dict(
                order_id=order_id, reason=state["review"].pop(order_id), source=latest["source"],
                evidence=latest["rows"][order_id], decision=target, confirmed=True, at=_now().isoformat()))
            state["review_since"].pop(order_id, None)
            save()
            return
        if action == "prepare":
            require(not active, "A batch is already active.")
            latest = state["latest"]
            issue = coverage_issue(state, summary)
            require(not issue, issue)
            require(confirmed is True, "Confirm export coverage and check older pending IDs.")
            for key in scope["review"].keys() - state["review"].keys():
                state["review_since"][key] = state["revision"] + 1
            state["known"] = known
            state["review"] = scope["review"]
            state["active"] = _freeze(summary, scope, latest)
            state["active"].update(coverage_confirmed=True, attempts=[])
            save()
            return
        if action in {"start", "resume"}:
            require(active["orders"] and confirmed is True, "Check POS bills and reconcile drafts first.")
            require(action == entry_step(active), "Refresh and check POS before continuing.")
            attempts = active.setdefault("attempts", [])
            attempts.append(dict(action=action, confirmed=True, at=_now().isoformat()))
            save()
            return state["revision"], active
        require(action in {"confirm", "close"} and bool(active["orders"]) == (action == "confirm"))
        if action == "confirm":
            require(confirmed is True, "Confirm the entire POS bill succeeded.")
            bill = bill.strip()
            try:
                valid = (bill and bill.isprintable() and re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", net.strip())
                         and money(net) == Decimal(active["net"])
                         and all(r["bill"].casefold() != bill.casefold() for r in history))
            except (WeeklyError, InvalidOperation):
                valid = False
            if not valid:
                active["hold"] = "Missing or duplicate bill or incorrect net. Reconcile manually."
                save()
                raise WeeklyError(active["hold"])
        else:
            bill = ""
        receipt = {k: v for k, v in active.items() if k not in {"json", "pdf", "hold"}}
        history.append(dict(**receipt, bill=bill, success_attested=bool(bill), confirmed=_now().isoformat()))
        state["posted"].extend(active["orders"])
        state["cancelled"].extend(active["cancelled"])
        state.update(active=None, start=(summary.from_date + WEEK).isoformat())
        save()
