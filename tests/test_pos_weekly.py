"""Only synthetic private files and the existing SQLite Current test repository."""
from base64 import b64decode
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime, timezone
import hashlib
import json
import os
from types import SimpleNamespace

import pytest
from streamlit.testing.v1 import AppTest

from src.invoice_app.services import pos_weekly as pos, pos_weekly_store as store
from tests.test_cross_platform_product_summary_ui import _render_synthetic_summary
from tests.test_postgres_full_order_runtime import _batch, _repository

OLD = "2026-12-22"
FIRST = "2026-12-26"
LAST = "2027-01-01"
NEXT = "2027-01-02"


def baseline():
    def entry(key, status):
        return dict(order_id=key, order_created_date=OLD, status=status, lines=[
            dict(item_index=0, seller_sku="SKU", nav="NAV", resolve_sku=None, quantity=1,
                 unit_price="6.00", line_subtotal="5.00", amount="5.00")])
    return dict(schema_version=1, market="shopee_my", from_date="2026-12-19", to_date="2026-12-25",
                captured_at="2026-12-26T09:00:00+08:00", source_commit="synthetic",
                evidence=dict(type="owner_confirmed_aggregate_reconstructed_from_current_snapshot",
                              confirmed_net="10.00", pos_bill_no=None),
                posted=[entry("sold", "Completed"), entry("exception", "Unpaid")],
                pending=[entry(k, "To Ship") for k in ("late", "missing", "cancel", "wait")],
                posted_unpaid_exception_ids=["exception"])


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv(store.ENV, str(tmp_path))
    monkeypatch.setattr(pos, "_now", lambda: datetime(2027, 1, 12, tzinfo=timezone.utc))
    if os.name == "nt":
        # Production refuses Windows. Only substitute the Linux filesystem primitives.
        monkeypatch.setattr(store, "_lock", lambda root: nullcontext(None))
    else:
        tmp_path.chmod(0o700)
    path = tmp_path / store.BASE
    path.write_text(json.dumps(baseline()))
    path.chmod(0o600)
    store.initialize()
    return _repository()


def upload(repo, *rows):
    template = _batch(subtotal="5.00", resolve_sku="9555208010555-2")
    orders, lines = [], []
    for key, status, day in rows:
        orders.append(replace(template.orders[0], order_id=key, order_status=status,
                              order_created_date=date.fromisoformat(day)))
        lines.extend(replace(i, order_id=key) for i in template.items)
    return pos.sync_with_evidence(repo, replace(template, source_hash=hashlib.sha256(repr(rows).encode()).hexdigest(),
                                                orders=tuple(orders), items=tuple(lines)))


def prepare(repo):
    state, _, _ = pos.weekly(repo)
    pos.weekly(repo, action="prepare", confirmed=True, revision=state["revision"])
    state, summary, batch = pos.weekly(repo)
    return dict(revision=state["revision"], report_id=batch["report_id"]), summary, batch


def test_cross_year_carry_and_exact_receipt(repo):
    upload(repo, ("late", "To Ship", OLD), ("missing", "Completed", OLD),
           ("conflict", "Delivered", FIRST), ("absent", "Shipping", FIRST))
    rows = [("late", "Shipping", OLD), ("cancel", "Cancelled", OLD), ("wait", "To Ship", OLD),
            ("sold", "Completed", OLD), ("exception", "Shipping", OLD), ("past", "Shipped", OLD),
            ("new", "Completed", FIRST), ("end", "Shipped", LAST), ("future", "Shipped", NEXT),
            ("conflict", "To Ship", FIRST), ("unknown", "Other", LAST), ("due", "To Pay", LAST),
            ("unpaid", "Unpaid", FIRST)]
    upload(repo, *rows)
    assert upload(repo, *rows).unchanged_count
    token, summary, batch = prepare(repo)
    assert batch["orders"] == ["end", "late", "new"]
    assert set(batch["pending"]) == {"wait", "missing", "absent", "due", "unpaid"}
    assert batch["cancelled"] == ["cancel"]
    assert set(batch["review"]) == {"exception", "unknown", "conflict"}
    assert len(summary.source_items) == 6
    payload = json.loads(batch["json"])
    assert payload["pos_customer"] == "jh02-shopee"
    assert payload["execution_summary"]["amount"] == "30.00"
    assert payload["rows"][0]["pos_components"][0]["scan_quantity"] == 6
    assert b64decode(batch["pdf"]).startswith(b"%PDF")
    assert pos.weekly(repo)[2] == batch
    with pytest.raises(pos.WeeklyError):
        pos.weekly(repo, action="prepare", confirmed=True, revision=token["revision"])
    for _ in range(2):
        pos.weekly(repo, action="confirm", confirmed=True, bill="One", net="30", **token)
    state, _, _ = pos.weekly(repo)
    assert len(state["history"]) == 1 and state["start"] == NEXT
    assert not pos.weekly(repo)[2]["orders"]
    with pytest.raises(pos.WeeklyError):
        prepare(repo)
    upload(repo, ("new", "Completed", FIRST), ("unpaid", "Shipping", FIRST),
           ("future", "Completed", NEXT), ("cancel", "Shipping", OLD))
    second, _, later = prepare(repo)
    assert later["orders"] == ["future", "unpaid"]
    assert "due" in later["pending"] and "cancel" in later["review"]
    with pytest.raises(pos.WeeklyError):
        pos.weekly(repo, action="confirm", confirmed=True, bill="ONE", net="20", **second)
    assert pos.weekly(repo)[2]["hold"]


def test_empty_and_stale(repo):
    upload(repo, ("x", "To Ship", FIRST))
    stale = pos.weekly(repo)[0]["revision"]
    upload(repo, ("x", "To Ship", FIRST))
    with pytest.raises(pos.WeeklyError, match="Stale"):
        pos.weekly(repo, action="prepare", confirmed=True, revision=stale)
    token, _, batch = prepare(repo)
    assert not batch["orders"]
    pos.weekly(repo, action="close", **token)
    assert pos.weekly(repo)[0]["start"] == NEXT
    upload(repo, ("x", "Shipping", FIRST))
    assert prepare(repo)[2]["orders"] == ["x"]


@pytest.mark.parametrize("action", ["hold", "confirm", "conflict"])
def test_no_retry(repo, action):
    upload(repo, ("x", "Shipped", FIRST))
    token, _, _ = prepare(repo)
    if action == "hold":
        pos.weekly(repo, action="hold", **token)
    elif action == "conflict":
        upload(repo, ("x", "Cancelled", FIRST))
    else:
        with pytest.raises(pos.WeeklyError):
            pos.weekly(repo, action="confirm", confirmed=True, bill="wrong", net="9.99", **token)
    assert pos.weekly(repo)[2]["hold"]
    with pytest.raises(pos.WeeklyError):
        pos.weekly(repo, action="confirm", confirmed=True, bill="retry", net="10", **token)


def test_commit_then_evidence_failure(repo, monkeypatch):
    write = store._write
    def interrupted(root, fd, state):
        if not state["syncing"]:
            raise OSError("synthetic crash")
        write(root, fd, state)
    monkeypatch.setattr(store, "_write", interrupted)
    with pytest.raises(pos.WeeklyError, match="may have committed"):
        upload(repo, ("x", "Shipping", FIRST))
    assert repo.read_snapshot().orders
    with pytest.raises(pos.WeeklyError, match="Interrupted"):
        pos.weekly(repo)


@pytest.mark.parametrize("name", [store.BASE, store.LEDGER])
def test_invalid_file(repo, tmp_path, name):
    (tmp_path / name).write_text("{}")
    with pytest.raises(pos.WeeklyError):
        pos.weekly(repo)


def test_weekly_route(repo, monkeypatch):
    from src.invoice_app.ui import cross_platform_product_summary as ui
    upload(repo, ("x", "Shipping", FIRST))
    current = repo.read_snapshot()
    reader = SimpleNamespace(read_snapshot=lambda: current)
    monkeypatch.setattr(ui, "configured_uat2_data_settings",
                        lambda market: SimpleNamespace(create_full_order_current_repository=lambda: reader))
    app = AppTest.from_function(_render_synthetic_summary, default_timeout=25).run()
    assert not app.exception and not app.get("download_button")
    app.checkbox[0].check().run()
    app.button[0].click().run()
    assert not app.exception and not app.get("download_button")
    app.checkbox[0].check().run()
    app.button[1].click().run()
    assert not app.exception and len(app.get("download_button")) == 2
    app = AppTest.from_function(_render_synthetic_summary, default_timeout=25).run()
    assert not app.exception and not app.get("download_button")
    assert app.button[1].label.startswith("Resume")
    assert app.dataframe[-1].value["Amount"].sum() == 10
    app.text_input[0].set_value("Bill-A")
    app.text_input[1].set_value("10.00")
    app.checkbox[-1].check().run()
    app.button[-1].click().run()
    assert not app.exception and not app.get("download_button")
    assert pos.weekly(repo)[0]["history"][0]["bill"] == "Bill-A"
    app.selectbox[2].set_value("All dates").run()
    assert not app.exception and not app.get("download_button")
    app.selectbox[0].set_value("Payout Date").run()
    assert not app.exception and not app.get("download_button")
    app.selectbox[1].set_value("Shopee SG").run()
    app.selectbox[0].set_value("Order Created Date").run()
    assert not app.exception and len(app.get("download_button")) == 2


def test_actual_commit_including_unchanged(repo):
    from src.invoice_app.services.shopee_full_order_import import (
        commit_shopee_full_order_review, review_shopee_full_order_upload,
    )
    from tests.test_shopee_full_order_sync import _master, _rows, _workbook_bytes
    master = _master(resolve_sku="9555208010555-2")
    for _ in range(2):
        review = review_shopee_full_order_upload(
            _workbook_bytes(_rows("Shipped")), source_filename="synthetic.xlsx",
            market=pos.SHOPEE_MY, product_master=master, repository=repo,
        )
        commit_shopee_full_order_review(review, load_product_master=lambda: master, repository=repo)
    state, _, _ = pos.weekly(repo)
    assert {r["decision"] for r in state["latest"]["rows"].values()} == {"UNCHANGED"}


def test_mismatch_and_refund(repo):
    upload(repo, ("x", "Shipped", FIRST))
    current = repo.read_snapshot()
    changed = replace(current, orders=(replace(current.orders[0], order_status="Completed"),))
    reader = SimpleNamespace(read_snapshot=lambda: changed)
    assert "x" in pos.weekly(reader)[2]["review"]
    batch = replace(_batch(), orders=changed.orders,
                    items=tuple(replace(i, return_refund_status="Refunded") for i in current.items))
    pos.sync_with_evidence(repo, batch)
    upload(repo, ("x", "Shipped", FIRST))
    assert "x" in prepare(repo)[2]["review"]


def test_unsafe_storage_and_baseline(repo, monkeypatch, tmp_path):
    monkeypatch.setattr(store.os, "geteuid", lambda: 1, raising=False)
    for mode in (0o100644, 0o120600, 0o100666):
        path = SimpleNamespace(lstat=lambda: SimpleNamespace(st_uid=1, st_mode=mode, st_nlink=1))
        with pytest.raises(pos.WeeklyError):
            store._private(path)
    monkeypatch.setenv(store.ENV, "relative")
    with pytest.raises(pos.WeeklyError):
        pos.weekly(repo)
    for change in [dict(schema_version=2), dict(market="shopee_sg"), dict(pending=baseline()["posted"]),
                   dict(posted_unpaid_exception_ids=["other"]), dict(posted=[])]:
        with pytest.raises(pos.WeeklyError):
            store._seed(dict(baseline(), **change))


def test_lock_contention_and_early_upload(repo, monkeypatch):
    monkeypatch.setattr(pos, "_now", lambda: datetime(2026, 12, 31, tzinfo=timezone.utc))
    upload(repo, ("x", "Shipped", FIRST))
    with pytest.raises(pos.WeeklyError, match="after the inclusive"):
        prepare(repo)
    def busy(root):
        raise pos.WeeklyError("busy")
    monkeypatch.setattr(store, "_lock", busy)
    with pytest.raises(pos.WeeklyError, match="busy"):
        upload(repo, ("x", "Completed", FIRST))
    assert repo.read_snapshot().orders[0].order_status == "Shipped"


def test_late_discovery_survives_another_sync(repo):
    upload(repo, ("wait", "To Ship", OLD))
    pos.weekly(repo, action="close", **prepare(repo)[0])
    late = ("discovered", "Shipping", "2026-12-28")
    upload(repo, late, ("historic", "Shipping", OLD))
    upload(repo, ("wait", "To Ship", OLD))
    state, _, scope = pos.weekly(repo)
    assert "discovered" in scope["pending"] and "historic" not in state["known"]
    upload(repo, late, ("sold", "Completed", OLD), ("exception", "Shipping", OLD),
           ("late", "Shipping", OLD))
    assert prepare(repo)[2]["orders"] == ["discovered", "late"]


def test_first_capture_and_explicit_empty_coverage(repo, monkeypatch):
    early = ("x", "To Ship", FIRST)
    with monkeypatch.context() as m:
        m.setattr(pos, "_now", lambda: datetime(2027, 1, 1, tzinfo=timezone.utc))
        upload(repo, early)
    fresh = ("y", "To Ship", FIRST)
    upload(repo, fresh)
    assert upload(repo, early).unchanged_count
    assert pos.weekly(repo)[0]["latest"]["captured"].startswith(LAST)
    with pytest.raises(pos.WeeklyError, match="inclusive"):
        prepare(repo)
    upload(repo, fresh)
    with pytest.raises(pos.WeeklyError, match="coverage"):
        pos.weekly(repo, action="prepare", revision=pos.weekly(repo)[0]["revision"])
    pos.weekly(repo, action="close", **prepare(repo)[0])
    for row in (fresh, early):
        assert upload(repo, row).unchanged_count
        with pytest.raises(pos.WeeklyError, match="earlier posting week"):
            prepare(repo)


@pytest.mark.parametrize("status,target", [("Shipped", "eligible"), ("To Ship", "pending"),
                                            ("Cancelled", "cancelled")])
def test_review_correction(repo, status, target):
    upload(repo, ("x", "Unknown", FIRST))
    stale = pos.weekly(repo)[0]["revision"]
    with pytest.raises(pos.WeeklyError, match="conflict"):
        pos.weekly(repo, action="resolve", revision=stale, order_id="x", confirmed=True)
    upload(repo, ("x", status, FIRST))
    state, _, scope = pos.weekly(repo)
    assert "x" in scope["review"]
    with pytest.raises(pos.WeeklyError, match="Stale"):
        pos.weekly(repo, action="resolve", revision=stale, order_id="x", confirmed=True)
    args = dict(action="resolve", revision=state["revision"], order_id="x")
    with pytest.raises(pos.WeeklyError, match="Confirm"):
        pos.weekly(repo, **args)
    pos.weekly(repo, **args, confirmed=True)
    state, _, scope = pos.weekly(repo)
    record, = state["resolutions"]
    assert record["confirmed"] and record["at"] and record["decision"] == target
    assert record["reason"] and record["source"] == state["latest"]["source"]
    assert "x" in prepare(repo)[2]["orders" if target == "eligible" else target]


def test_review_cannot_override_closed_refund_or_active(repo):
    upload(repo, ("x", "Unknown", FIRST))
    batch = _batch()
    order = replace(batch.orders[0], order_id="x", order_created_date=date.fromisoformat(FIRST))
    pos.sync_with_evidence(repo, replace(batch, orders=(order,), items=tuple(
        replace(i, order_id="x", return_refund_status="Partial") for i in batch.items)))
    def resolve(key):
        pos.weekly(repo, action="resolve", revision=pos.weekly(repo)[0]["revision"],
                   order_id=key, confirmed=True)
    with pytest.raises(pos.WeeklyError, match="refund"):
        resolve("x")
    with pytest.raises(pos.WeeklyError, match="posted"):
        resolve("exception")
    upload(repo, ("y", "Unknown", FIRST))
    upload(repo, ("y", "Shipping", FIRST))
    prepare(repo)
    with pytest.raises(pos.WeeklyError, match="active"):
        resolve("y")
    assert not pos.weekly(repo)[0]["resolutions"]


def test_checked_resume_and_success_attestation(repo):
    upload(repo, ("x", "Shipping", FIRST))
    token, _, batch = prepare(repo)
    for step in ("start", "resume"):
        with pytest.raises(pos.WeeklyError, match="Check POS"):
            pos.weekly(repo, action=step, **token)
        rev, released = pos.weekly(repo, action=step, confirmed=True, **token)
        assert (released["json"], released["pdf"]) == (batch["json"], batch["pdf"])
        token["revision"] = rev
    with pytest.raises(pos.WeeklyError, match="succeeded"):
        pos.weekly(repo, action="confirm", bill="success", net="10", **token)
    pos.weekly(repo, action="confirm", confirmed=True, bill="success", net="10", **token)
    receipt, = pos.weekly(repo)[0]["history"]
    assert receipt["success_attested"] and [a["action"] for a in receipt["attempts"]] == ["start", "resume"]


def test_stale_entry_holds_matching_report(repo):
    upload(repo, ("x", "Shipping", FIRST))
    token, _, batch = prepare(repo)
    pos.weekly(repo, action="start", confirmed=True, **token)
    with pytest.raises(pos.WeeklyError, match="Stale"):
        pos.weekly(repo, action="resume", confirmed=True, **token)
    state, _, held = pos.weekly(repo)
    assert held["hold"] and held["json"] == batch["json"] and not state["history"]
    with pytest.raises(pos.WeeklyError):
        pos.weekly(repo, action="resume", revision=state["revision"],
                   report_id=batch["report_id"], confirmed=True)


def test_existing_active_report_requires_resume(repo, tmp_path):
    upload(repo, ("x", "Shipping", FIRST))
    token, _, batch = prepare(repo)
    path = tmp_path / store.LEDGER
    old = json.loads(path.read_text(encoding="utf8"))["state"]
    for key in ("sources", "activation", "review_since", "resolutions"):
        del old[key]
    for key in ("attempts", "coverage_confirmed"):
        del old["active"][key]
    for row in old["latest"]["rows"].values():
        del row["sales"]
    path.write_text(json.dumps(dict(state=old, checksum=store._digest(old))), encoding="utf8")
    assert pos.entry_step(pos.weekly(repo)[2]) == "resume"
    with pytest.raises(pos.WeeklyError):
        pos.weekly(repo, action="start", confirmed=True, **token)
    _, released = pos.weekly(repo, action="resume", confirmed=True, **token)
    assert released["json"] == batch["json"] and released["pdf"] == batch["pdf"]
