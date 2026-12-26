"""Single-host private POS journal. Never initialize implicitly on missing state."""
import hashlib
import json
import os
import stat
import tempfile
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

ENV = "INVOICEGATHER_POS_WEEKLY_TRACKING_DIR"
BASE = "baseline.json"
LEDGER = "weekly-ledger.json"
MY = "shopee_my"
WEEK = timedelta(days=7)


class WeeklyError(ValueError):
    pass


def require(ok, message="Invalid weekly POS data. Stop and review the private backup."):
    if not ok:
        raise WeeklyError(message)


def configured():
    return ENV in os.environ


def _private(path, directory=False):
    info = path.lstat()
    require(info.st_uid == os.geteuid() and (
        stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700 if directory
        else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        and stat.S_IMODE(info.st_mode) == 0o600
    ), "Weekly POS requires private owner-only storage (0700 directory, 0600 files).")


@contextmanager
def _lock(root):
    require(os.name == "posix", "Weekly POS requires Linux private storage.")
    import fcntl
    _private(root, True)
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise WeeklyError("Weekly POS or Full Order sync is busy. Refresh before continuing.")
        for child in root.iterdir():
            _private(child)
        yield fd
    finally:
        os.close(fd)


def _unique(pairs):
    data = dict(pairs)
    require(len(data) == len(pairs))
    return data


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _keys(obj, names):
    require(isinstance(obj, dict) and set(obj) == set(names.split()))


def _text(value):
    return isinstance(value, str) and value and value == value.strip()


def money(value):
    require(type(value) in (int, float, str))
    amount = Decimal(str(value))
    require(amount.is_finite() and amount == amount.quantize(Decimal(".01")))
    return amount


def _seed(base):
    _keys(base, "schema_version market from_date to_date captured_at source_commit evidence posted pending posted_unpaid_exception_ids")
    require(type(base["schema_version"]) is int and base["schema_version"] == 1 and base["market"] == MY)
    start = date.fromisoformat(base["from_date"])
    end = date.fromisoformat(base["to_date"])
    require(end - start == timedelta(days=6) and _text(base["source_commit"]))
    require(datetime.fromisoformat(base["captured_at"]).date() >= end)
    evidence = base["evidence"]
    _keys(evidence, "type confirmed_net pos_bill_no")
    require(evidence["type"] == "owner_confirmed_aggregate_reconstructed_from_current_snapshot"
            and evidence["pos_bill_no"] is None)
    total = Decimal(0)
    known = {}
    posted = []
    for group in ("posted", "pending"):
        require(isinstance(base[group], list))
        for order in base[group]:
            _keys(order, "order_id order_created_date status lines")
            key = order["order_id"]
            require(_text(key) and key not in known and _text(order["status"]))
            require(start <= date.fromisoformat(order["order_created_date"]) <= end)
            known[key] = order["order_created_date"]
            if group == "posted":
                posted.append(key)
            require(isinstance(order["lines"], list) and order["lines"])
            indices = set()
            for line in order["lines"]:
                _keys(line, "item_index seller_sku nav resolve_sku quantity unit_price line_subtotal amount")
                index = line["item_index"]
                require(type(index) is int and index >= 0 and index not in indices)
                indices.add(index)
                require(_text(line["seller_sku"]) and _text(line["nav"])
                        and (line["resolve_sku"] is None or isinstance(line["resolve_sku"], str)))
                require(type(line["quantity"]) is int and line["quantity"] > 0)
                money(line["unit_price"])
                amount = money(line["amount"])
                require(amount == money(line["line_subtotal"]))
                if group == "posted":
                    total += amount
    exceptions = base["posted_unpaid_exception_ids"]
    require(posted and total == money(evidence["confirmed_net"]) and isinstance(exceptions, list)
            and len(set(exceptions)) == len(exceptions) and set(exceptions) <= set(posted))
    return dict(version=1, baseline=_digest(base), revision=0, syncing=False,
                activation=(start + WEEK).isoformat(), start=(start + WEEK).isoformat(), known=known, posted=posted, cancelled=[],
                review={key: "Baseline unpaid exception – already posted" for key in exceptions},
                latest={}, active=None, history=[], sources={}, resolutions=[], review_since={})


def _validate(state, seed):
    require(state.keys() == seed.keys() and state["baseline"] == seed["baseline"]
            and state["version"] == 1 and type(state["revision"]) is int)
    require(state["syncing"] is False, "Interrupted Full Order sync. DB may have committed. Review before recovery.")
    posted = set(state["posted"])
    cancelled = set(state["cancelled"])
    require(len(posted) == len(state["posted"]) and len(cancelled) == len(state["cancelled"])
            and posted.isdisjoint(cancelled) and posted | cancelled <= state["known"].keys()
            and seed["known"].items() <= state["known"].items())
    expected = set(seed["posted"])
    start = date.fromisoformat(seed["start"])
    bills = set()
    closed = set()
    for receipt in state["history"]:
        require(receipt["start"] == start.isoformat())
        ids = set(receipt["orders"])
        require(expected.isdisjoint(ids))
        expected.update(ids)
        closed.update(receipt["cancelled"])
        bill = receipt["bill"]
        require(bool(ids) == bool(bill) and bill.casefold() not in bills)
        if bill:
            bills.add(bill.casefold())
        start += WEEK
    require(closed == cancelled and expected == posted and state["start"] == start.isoformat())


def _write(root, fd, state):
    state["revision"] += 1
    payload = dict(state=state, checksum=_digest(state))
    with tempfile.NamedTemporaryFile(mode="w", dir=root, delete=False, encoding="utf8") as file:
        json.dump(payload, file, allow_nan=False)
        file.flush()
        os.fsync(file.fileno())
    os.replace(file.name, root / LEDGER)
    if fd is not None:
        os.fsync(fd)


@contextmanager
def journal(*, initialize=False):
    try:
        root = Path(os.environ[ENV])
        require(root.is_absolute() and ".." not in root.parts
                and not any(p.is_symlink() or (p / ".git").exists() for p in (root, *root.parents))
                and root not in Path(__file__).resolve().parents
                and not root.is_relative_to(Path(__file__).resolve().parents[3]),
                "Use an absolute private directory outside the release and Git, without symlinks.")
        with _lock(root) as fd:
            seed = _seed(json.loads((root / BASE).read_text("utf8"), object_pairs_hook=_unique))
            if initialize:
                require(set(root.iterdir()) == {root / BASE}, "Initialize once in a baseline-only directory.")
                _write(root, fd, seed)
                yield seed, None
                return
            payload = json.loads((root / LEDGER).read_text("utf8"), object_pairs_hook=_unique)
            state = payload["state"]
            require(payload["checksum"] == _digest(state))
            # Older journals retain only the latest sync and frozen batch references.
            if "sources" not in state:
                state.update(activation=seed["activation"], sources={}, resolutions=[], review_since={})
                for entry in [*state["history"], state["active"], state["latest"]]:
                    if entry:
                        state["sources"].setdefault(entry["source"], dict(
                            week=entry.get("week", entry.get("start")), captured=entry["captured"],
                            revision=state["revision"]))
            _validate(state, seed)
            require(state["activation"] == seed["activation"])
            yield state, lambda: _write(root, fd, state)
    except WeeklyError:
        raise
    except Exception as exc:
        raise WeeklyError("Weekly POS unavailable. Check private files, permissions, source and backup.") from exc


def initialize():
    with journal(initialize=True):
        pass
