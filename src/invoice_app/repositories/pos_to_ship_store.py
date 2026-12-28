"""PostgreSQL evidence and tracking writes for validated Shopee MY workbooks."""

from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
import json

from sqlalchemy import text

from src.invoice_app.repositories.shopee_full_order_current_repository import (
    FullOrderCurrentSnapshot, FullOrderSyncStatus,
)
from src.invoice_app.services.pos_to_ship_evidence import (
    EVENT_HEADERS, MARKET, PENDING_STATUSES, STAGE, ObservationDecision, OrderEvidence,
    canonical_status, item_facts_digest, observation_decision, refund_signals,
)


# This date applies to ordinary POS allocation only. Tracking accepts all dates.
POS_HISTORICAL_CUTOFF = date(2026, 12, 25)


def rows(connection, sql, **values):
    return connection.execute(text(sql), {"market": MARKET, **values}).mappings().all()


def execute(connection, sql, **values):
    return connection.execute(text(sql), {"market": MARKET, **values})


def lock_pos_market(connection):
    # Shared by Data Import and canonical export across application processes.
    connection.execute(text("SELECT pg_advisory_xact_lock(802203, 1)"))


def prior_receipt(connection, workbook_sha):
    return execute(connection, """
        SELECT EXISTS (
            SELECT 1 FROM pos_to_ship_imports
            WHERE market = :market AND workbook_sha256 = :workbook_sha
        )
    """, workbook_sha=workbook_sha).scalar_one()


def _record_import(connection, batch, actor):
    execute(connection, """
        INSERT INTO pos_to_ship_imports (market, workbook_sha256, filename, actor)
        VALUES (:market, :workbook_sha, :filename, :actor)
    """, workbook_sha=batch.source_hash, filename=batch.source_filename, actor=actor)


def _register(connection, order, workbook_sha):
    execute(connection, """
        INSERT INTO pos_to_ship_order_tracking
            (market, order_id, order_created_date, registered_workbook_sha256)
        VALUES (:market, :order_id, :created, :workbook_sha)
        ON CONFLICT (market, order_id) DO NOTHING
    """, order_id=order.order_id, created=order.order_created_date, workbook_sha=workbook_sha)


def _observation(order, items, evidence, assessment, origin="WORKBOOK"):
    return {
        "order_id": order.order_id,
        "created": order.order_created_date,
        "raw_status": order.order_status,
        "canonical_status": canonical_status(order.order_status),
        "decision": assessment.status,
        "reason": assessment.reason,
        "evidence_metadata": {
            "date_only": {name: value.isoformat() for name, value in evidence.events.items()
                          if type(value) is date},
            "recoverable": assessment.recoverable,
            "declared_quantity": evidence.declared_quantity,
        },
        "quantity": sum(item.quantity for item in items),
        "sales_amount": sum((item.product_subtotal for item in items), Decimal("0.00")),
        "item_facts_sha256": item_facts_digest(items),
        "current_snapshot_hash": order.snapshot_hash if origin != "WORKBOOK" else None,
        "source_rows": json.dumps(evidence.source_rows),
        "refund_signals": json.dumps(refund_signals(items)),
        "origin": origin,
        **{name: value if isinstance(value, datetime) else None
           for name, value in evidence.events.items()},
    }


def _insert_observations(connection, workbook_sha, observations):
    if observations:
        connection.execute(text("""
            INSERT INTO pos_to_ship_order_observations (
                market, order_id, workbook_sha256, origin, order_created_date,
                raw_status, canonical_status, decision, reason, order_paid_at, shipped_at,
                delivered_at, completed_at, cancelled_at, quantity, sales_amount,
                item_facts_sha256, current_snapshot_hash, source_rows, refund_signals, evidence_metadata)
            VALUES (
                :market, :order_id, :workbook_sha, :origin, :created,
                :raw_status, :canonical_status, :decision, :reason, :order_paid_at, :shipped_at,
                :delivered_at, :completed_at, :cancelled_at, :quantity, :sales_amount,
                :item_facts_sha256, :current_snapshot_hash,
                CAST(:source_rows AS jsonb), CAST(:refund_signals AS jsonb), CAST(:evidence_metadata AS jsonb))
        """), [
            {"market": MARKET, "workbook_sha": workbook_sha, **obs,
             "evidence_metadata": json.dumps(obs["evidence_metadata"])}
            for obs in observations
        ])


def _existing_order_evidence(order, items, origin):
    signals = refund_signals(items)
    return _observation(
        order, items, OrderEvidence(dict.fromkeys(EVENT_HEADERS)),
        ObservationDecision("REVIEW", "Current has return or refund evidence")
        if signals else ObservationDecision("ACCEPTED"),
        origin=origin,
    )


def _latest(connection, *, accepted_only=False, order_ids=None):
    return {row["order_id"]: row for row in rows(connection, """
        SELECT DISTINCT ON (order_id) * FROM pos_to_ship_order_observations
        WHERE market = :market AND decision <> 'STALE'
            AND (NOT :accepted_only OR decision = 'ACCEPTED')
            AND (NOT :scope_ids OR order_id = ANY(:order_ids))
        ORDER BY order_id, observation_id DESC
    """, accepted_only=accepted_only, scope_ids=order_ids is not None,
        order_ids=order_ids if order_ids is not None else [])}


def retained_statuses(connection, batch, evidence, before, *, verified_cancellations=None):
    """Recognize per-order regressions before planning writes to Current."""
    incoming_ids = [order.order_id for order in batch.orders]
    accepted = _latest(connection, accepted_only=True, order_ids=incoming_ids)
    current = {order.order_id: order for order in before.orders}
    items = FullOrderCurrentSnapshot(batch.orders, batch.items).items_by_identity()
    before_items = before.items_by_identity()
    retained = {}
    for order in batch.orders:
        status = canonical_status(order.order_status)
        existing = current.get(order.order_id)
        prior = accepted.get(order.order_id)
        current_status = canonical_status(existing.order_status) if existing else None
        known_statuses = {current_status}
        if prior:
            known_statuses.add(prior["canonical_status"])
        incoming_stage = STAGE.get(status)
        if "CANCELLED" in known_statuses and incoming_stage is not None:
            retained[order.order_id] = "A terminal cancellation is already recorded."
        elif incoming_stage is not None and incoming_stage <= 0 and any(
            STAGE.get(known, incoming_stage) > incoming_stage for known in known_statuses
        ):
            retained[order.order_id] = "A later order status is already recorded."
        else:
            incoming = items[(order.market, order.order_id)]
            if prior is None and existing and (STAGE.get(current_status, 0) > 0 or current_status == "CANCELLED"):
                stored = before_items.get((order.market, order.order_id), ())
                if stored:
                    prior = _existing_order_evidence(existing, stored, "CURRENT_BEFORE_SYNC")
            assessment = observation_decision(
                prior, status, evidence[order.order_id], item_facts_digest(incoming),
                refund_signals(incoming),
            )
            if assessment.status == "STALE" or assessment.blocks_current:
                retained[order.order_id] = assessment.reason
            elif existing and order.order_created_date != existing.order_created_date:
                retained[order.order_id] = "Order creation date differs from Current"
            elif (
                verified_cancellations is not None and status == "CANCELLED"
                and existing is not None
                and (STAGE.get(current_status, 0) > 0 or current_status == "CANCELLED")
                and prior is not None and STAGE.get(prior["canonical_status"], 0) > 0
                and assessment.status == "REVIEW" and not assessment.blocks_current
                and item_facts_digest(before_items.get((order.market, order.order_id), ()))
                    == item_facts_digest(incoming)
            ):
                verified_cancellations.add(order.order_id)
    return retained


def record_sync(connection, batch, evidence, before, after, decisions, actor):
    _record_import(connection, batch, actor)
    order_ids = [order.order_id for order in batch.orders]
    incoming_ids = set(order_ids)
    latest = _latest(connection, order_ids=order_ids)
    accepted = _latest(connection, accepted_only=True, order_ids=order_ids)
    tracker_ids = {row["order_id"] for row in rows(connection, """
        SELECT order_id FROM pos_to_ship_order_tracking
        WHERE market = :market AND order_id = ANY(:order_ids)
    """, order_ids=order_ids)}
    allocated_ids = {row["order_id"] for row in rows(connection, """
        SELECT order_id FROM pos_export_batch_orders
        WHERE market = :market AND order_id = ANY(:order_ids)
    """, order_ids=order_ids)}
    registered_ids = tracker_ids.copy()
    # A prior committed pending status is evidence too, even when the next
    # validated workbook skips the intermediate To Ship observation.
    prior_pending = {
        order.order_id for order in before.orders
        if order.order_id in incoming_ids and canonical_status(order.order_status) in PENDING_STATUSES
    }
    # Older software could record an ACCEPTED Unpaid observation without
    # registering its tracking identity. Preserve that source evidence on the
    # next valid upload instead of treating its later shipment as ordinary.
    observed_pending = {row["order_id"] for row in rows(connection, """
        SELECT DISTINCT order_id FROM pos_to_ship_order_observations
        WHERE market = :market AND order_id = ANY(:order_ids)
          AND decision = 'ACCEPTED' AND canonical_status IN ('UNPAID', 'TO_SHIP')
    """, order_ids=order_ids)}
    tracker_ids.update(prior_pending | observed_pending)
    tracker_ids.update(order.order_id for order in batch.orders
                       if canonical_status(order.order_status) in PENDING_STATUSES)
    closed_periods = rows(connection, """
        SELECT DISTINCT from_date, to_date FROM pos_export_batches
        WHERE market = :market AND from_date IS NOT NULL AND base_quantity > 0
    """)
    before_orders = {order.order_id: order for order in before.orders}
    after_orders = {order.order_id: order for order in after.orders}
    stored_items = before.items_by_identity()
    after_items = after.items_by_identity()
    incoming_items = FullOrderCurrentSnapshot(batch.orders, batch.items).items_by_identity()
    decisions = {decision.order_id: decision for decision in decisions}
    observations = []

    for order in batch.orders:
        order_id = order.order_id
        identity = (MARKET, order_id)
        current = before_orders.get(order_id)
        incoming = incoming_items[identity]
        item_facts = item_facts_digest(incoming)
        status = canonical_status(order.order_status)
        prior = accepted.get(order_id)
        previous = latest.get(order_id)
        baseline = None
        if prior is None and current and stored_items.get(identity):
            current_status = canonical_status(current.order_status)
            if (STAGE.get(current_status, 0) > 0 or current_status == "CANCELLED"
                or current_status in PENDING_STATUSES):
                baseline = _existing_order_evidence(current, stored_items[identity], "CURRENT_BEFORE_SYNC")
                prior = baseline
        new_evidence = evidence[order_id]
        assessment = observation_decision(prior, status, new_evidence, item_facts, refund_signals(incoming))
        # A verified cancellation may be REVIEW rather than ACCEPTED because
        # the external POS bill needs manual follow-up. Its Current status is
        # nevertheless terminal: older uploads must not replace that latest
        # visible cancellation with the raw status of an earlier observation.
        if current and canonical_status(current.order_status) == "CANCELLED" and status in STAGE:
            assessment = ObservationDecision("STALE", "A terminal cancellation is already recorded.")
        if assessment.status != "STALE":
            sync_decision = decisions[order_id]
            if current and current.order_created_date != order.order_created_date:
                assessment = ObservationDecision("REVIEW", "Order creation date differs from Current")
            elif sync_decision.status is FullOrderSyncStatus.CONFLICT and assessment.status == "ACCEPTED":
                same_shipment_stage = (
                    current is not None and STAGE.get(status, 0) > 0
                    and canonical_status(current.order_status) == status
                    and item_facts_digest(stored_items.get(identity, ())) == item_facts
                    and sync_decision.review_reasons == (
                        "Incoming status is not a recognized forward shipment transition.",
                    )
                )
                if not same_shipment_stage:
                    assessment = ObservationDecision(
                        "REVIEW", "Full Order conflict: " + " ".join(sync_decision.review_reasons)
                    )
            elif (assessment.status == "ACCEPTED"
                  and (order_id not in after_orders or item_facts_digest(after_items.get(identity, ())) != item_facts)):
                assessment = ObservationDecision(
                    "REVIEW", "Observed product facts differ from committed Full Order lines"
                )

        was_shipped = (current is not None and STAGE.get(canonical_status(current.order_status), 0) > 0)
        in_closed_period = order.order_created_date <= POS_HISTORICAL_CUTOFF or any(
            row["from_date"] <= order.order_created_date <= row["to_date"] for row in closed_periods
        )
        if (assessment.status != "STALE" and order_id not in tracker_ids and order_id not in allocated_ids
            and STAGE.get(status, 0) > 0 and in_closed_period
            and (not was_shipped or (previous and previous["decision"] == "LATE"))):
            detail = f". {assessment.reason}" if assessment.status == "REVIEW" and assessment.reason else ""
            assessment = ObservationDecision("LATE", "First observed shipment for a closed POS period" + detail)
        elif (previous and previous["decision"] in {"REVIEW", "LATE"}
              and not previous["evidence_metadata"].get("recoverable", False)
              and (assessment.status == "ACCEPTED" or assessment.recoverable)):
            # A later missing-field hold must not replace a locked-facts or refund dispute.
            assessment = ObservationDecision(previous["decision"], previous["reason"])

        # Accepted pending history that predates registration is not a
        # rejected stale import. If an old build already showed its shipment
        # as ordinary, hold the change for manual POS verification rather than
        # immediately permitting a potentially duplicate carry-over export.
        legacy_review = (
            order_id in observed_pending and order_id not in registered_ids
            and order_id not in allocated_ids and current is not None
            and canonical_status(current.order_status) not in PENDING_STATUSES
            and order.order_created_date > POS_HISTORICAL_CUTOFF
        )
        if legacy_review:
            assessment = ObservationDecision("REVIEW", "Prior pending observation predates tracking; verify any prior POS entry.")
        # A rejected stale post-cutover workbook must not move an already
        # observed ordinary shipment into the carry-over queue.
        register_pending = (status in PENDING_STATUSES or order_id in prior_pending
                            or order_id in observed_pending) and not (
            assessment.status == "STALE" and was_shipped
            and order.order_created_date > POS_HISTORICAL_CUTOFF
            and order_id not in registered_ids and order_id not in allocated_ids
            and order_id not in observed_pending
        )
        if register_pending:
            _register(connection, current if order_id in prior_pending else order, batch.source_hash)

        # When the first observed pending state comes from an older workbook, retain it
        # as history and keep the existing Current status as the newest observation.
        historical_registration = (
            register_pending and assessment.status == "STALE" and baseline and previous is None
        )
        if baseline and previous is None and not historical_registration:
            observations.append(baseline)
        observed = _observation(order, incoming, new_evidence, assessment)
        accepted_order = after_orders.get(order_id)
        if assessment.status == "ACCEPTED" and accepted_order:
            observed["current_snapshot_hash"] = accepted_order.snapshot_hash
        if not previous or any(observed[field] != previous[field] for field in (
            "canonical_status", "decision", "reason", "item_facts_sha256",
            "current_snapshot_hash", "evidence_metadata", *EVENT_HEADERS,
        )) or observed["refund_signals"] != json.dumps(previous["refund_signals"]):
            observations.append(observed)
        if historical_registration:
            observations.append(baseline)
    _insert_observations(connection, batch.source_hash, observations)


def view_state(connection):
    trackers = rows(connection, """
        SELECT t.order_id, t.order_created_date, current.raw_status, current.canonical_status,
               current.decision, current.reason, current.quantity, current.sales_amount,
               current.item_facts_sha256, previous.raw_status AS previous_status,
               allocation.batch_id
        FROM pos_to_ship_order_tracking t
        LEFT JOIN LATERAL (
            SELECT * FROM pos_to_ship_order_observations o
            WHERE o.market = t.market AND o.order_id = t.order_id AND o.decision <> 'STALE'
            ORDER BY observation_id DESC LIMIT 1
        ) current ON true
        LEFT JOIN LATERAL (
            SELECT raw_status FROM pos_to_ship_order_observations o
            WHERE o.market = t.market AND o.order_id = t.order_id
                AND ((o.observation_id < current.observation_id AND o.decision = 'ACCEPTED')
                    OR (o.decision = 'STALE' AND o.canonical_status IN ('UNPAID', 'TO_SHIP')))
                AND o.canonical_status <> current.canonical_status
            ORDER BY (o.decision = 'ACCEPTED') DESC, observation_id DESC LIMIT 1
        ) previous ON true
        LEFT JOIN pos_export_batch_orders allocation
            ON allocation.market = t.market AND allocation.order_id = t.order_id
        WHERE t.market = :market
        ORDER BY t.order_created_date, t.order_id
    """)
    held = rows(connection, """
        SELECT o.order_id, o.order_created_date, o.raw_status, o.reason
        FROM (
            SELECT DISTINCT ON (order_id) * FROM pos_to_ship_order_observations
            WHERE market = :market AND decision <> 'STALE'
            ORDER BY order_id, observation_id DESC
        ) o
        WHERE o.decision IN ('REVIEW', 'LATE')
          AND NOT EXISTS (
              SELECT 1 FROM pos_to_ship_order_tracking t
              WHERE t.market = o.market AND t.order_id = o.order_id
          )
        ORDER BY o.order_created_date, o.order_id
    """)
    # Read-only guard during upgrade: accepted pending evidence written by an
    # earlier version is not ordinary sales even before a fresh import can
    # register it. Keep it visible as a review hold instead of backfilling
    # database rows from a reporting read.
    legacy_pending = rows(connection, """
        SELECT DISTINCT ON (o.order_id) o.order_id, o.order_created_date, o.raw_status
        FROM pos_to_ship_order_observations o
        WHERE o.market = :market AND o.decision = 'ACCEPTED'
          AND o.canonical_status IN ('UNPAID', 'TO_SHIP')
          AND NOT EXISTS (
              SELECT 1 FROM pos_to_ship_order_tracking t
              WHERE t.market = o.market AND t.order_id = o.order_id
          )
        ORDER BY o.order_id, o.observation_id DESC
    """)
    legacy_ids = {row["order_id"] for row in legacy_pending}
    held = [row for row in held if row["order_id"] not in legacy_ids]
    held.extend({
        **row, "reason": "Prior pending observation predates tracking; import a fresh workbook and verify prior POS entry.",
        "pending_registration": True,
    } for row in legacy_pending)
    allocated = rows(connection, "SELECT order_id FROM pos_export_batch_orders WHERE market = :market")
    return trackers, held, {row["order_id"] for row in allocated}
