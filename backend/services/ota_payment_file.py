"""v8z.9 (owner, 1 Dec 2026): the Go-MMT extranet payment file, uploaded by hand.

Go-MMT's "MMT Payment(Wire) Confirmation" mail does not always arrive, and since go-live none of them
reached the PMS mailbox. The extranet's Payments page downloads a file of every transfer instead
(hotel_payment_settled_details_<hotel>_<ddmmyy>_<hhmmss>.csv):

    Payment Reference Number, Payment Date, Amount Transferred, Payment Type, Bookings Settled, Currency
    HDFCH01409862204,         2026-11-16,   76956.00,          WIRE,         27,               INR

The reference is the same bank reference the mail calls "Transaction No" (our `utr`), so a transfer is
recorded once whichever way it comes in. Each row becomes one OtaSettlement with source='file'.

The file does NOT say which bookings a transfer paid - only how many. Go-MMT pays the bookings that
checked in since its previous transfer (rounded to the rupee - the samples behind the P1 plan), so:
  * when exactly those bookings add up to the file's count AND amount, they are linked automatically;
  * otherwise the payment waits with the flag `bookings_not_listed` (it shows in Exceptions) and an
    admin ticks the bookings on "Choose bookings" - the same window is offered pre-ticked.
Go-MMT often moves one booking a day either way, and many bookings share a rate (929, 1414 ...), so a
"nearly fits" guess would mark the wrong stay paid; only an exact fit is trusted. On prod's November
file 6 of 18 transfers fit exactly.

When the payment mail for the same reference arrives later (poller, .eml upload or forward), its real
booking list replaces whatever was linked here - see ota_payments.ingest_payment_email.
"""
import csv
import io
import json
import logging
import re
from datetime import date, datetime, timedelta

from models import Booking, OtaSettlement, OtaSettlementLine
from services import ota_payments as op
from utils.settings import get_ota_payment_config

logger = logging.getLogger(__name__)

SOURCE = "file"
FLAG = "bookings_not_listed"
MAX_BYTES = 5 * 1024 * 1024
_FILE_HOTEL_RE = re.compile(r"hotel_payment_settled_details_(\d{5,})_", re.I)

# header (lower-case, letters/digits only) -> field
_COLS = {
    "payment reference number": "utr", "payment reference no": "utr", "payment reference": "utr",
    "bank ref number": "utr", "bank reference number": "utr", "utr": "utr", "transaction no": "utr",
    "payment date": "payment_date", "settlement date": "payment_date",
    "amount transferred": "amount", "amount settled": "amount", "amount": "amount",
    "payment type": "payment_type", "settlement type": "payment_type",
    "bookings settled": "bookings", "no of bookings": "bookings", "number of bookings": "bookings",
    "currency": "currency",
}
_NEEDED = ("utr", "payment_date", "amount")
_DATE_FORMATS = ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d-%b-%Y", "%d %b %Y", "%d-%b-%y", "%d/%m/%y",
                 "%Y/%m/%d", "%d.%m.%Y", "%b %d, %Y", "%d %B %Y")


class FileError(ValueError):
    """The upload is refused as a whole; the message is shown as-is."""


def _key(s) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", str(s or "").lower())).strip()


def _date(v):
    if isinstance(v, (int, float)) and 20000 < float(v) < 80000:          # an Excel date serial
        return date(1899, 12, 30) + timedelta(days=int(float(v)))
    s = str(v or "").strip()
    if not s:
        return None
    s = re.split(r"[ T]\d{1,2}:\d{2}", s)[0].strip()                       # "2026-11-16 00:00:00"
    for f in _DATE_FORMATS:
        try:
            return datetime.strptime(s, f).date()
        except ValueError:
            continue
    return None


def _amount(v):
    if isinstance(v, (int, float)):
        return round(float(v), 2)
    s = re.sub(r"(?i)rs\.?|inr|[^\d.\-]", "", str(v or ""))
    try:
        return round(float(s), 2) if s not in ("", ".", "-") else None
    except ValueError:
        return None


def _rows_of(data: bytes, filename: str) -> list:
    if data[:2] == b"PK":
        from utils.xlsx_reader import read_rows
        try:
            return read_rows(data)
        except Exception as e:
            raise FileError(f"Could not read this Excel file ({e}).")
    if data[:4] == bytes([0xD0, 0xCF, 0x11, 0xE0]):
        raise FileError("This is an old-style .xls file - open it in Excel and save it as .xlsx or .csv, "
                        "or upload the .csv the extranet downloads.")
    for enc in ("utf-8-sig", "cp1252"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise FileError("Could not read the file's text.")
    first = text.splitlines()[0] if text.strip() else ""
    delim = "\t" if first.count("\t") > first.count(",") else ","
    return [r for r in csv.reader(io.StringIO(text), delimiter=delim)]


def parse_payment_file(data: bytes, filename: str = "") -> dict:
    """{"rows": [{utr, payment_date, amount, bookings, payment_type, currency, line}], "errors": [...],
    "hotel_code": "1000059360" | None}. Raises FileError when this is not the Go-MMT payment file."""
    if not data:
        raise FileError("The file is empty.")
    if len(data) > MAX_BYTES:
        raise FileError("The file is over 5 MB - is this the Go-MMT payments file?")
    rows = _rows_of(data, filename)
    head_at, cols = None, {}
    for i, r in enumerate(rows[:15]):
        m = {}
        for j, cell in enumerate(r):
            f = _COLS.get(_key(cell))
            if f and f not in m:
                m[f] = j
        if all(k in m for k in _NEEDED):
            head_at, cols = i, m
            break
    if head_at is None:
        heads = {_key(c) for r in rows[:15] for c in r}
        if "booking id" in heads:
            raise FileError("This file lists bookings, not transfers. Upload the Payments file from the Go-MMT "
                            "extranet (columns Payment Reference Number, Payment Date, Amount Transferred ...).")
        raise FileError("This is not the Go-MMT payments file - it needs the columns Payment Reference Number, "
                        "Payment Date and Amount Transferred.")
    out, errors = [], []
    for n, r in enumerate(rows[head_at + 1:], start=head_at + 2):
        cell = lambda f: (r[cols[f]] if f in cols and cols[f] < len(r) else None)  # noqa: E731
        if not any(str(c or "").strip() for c in r):
            continue
        utr = re.sub(r"\s+", "", str(cell("utr") or "")).upper()
        if not utr or _key(utr) in ("total", "grand total"):
            continue
        d, amt = _date(cell("payment_date")), _amount(cell("amount"))
        if d is None or amt is None or amt <= 0:
            errors.append({"line": n, "utr": utr, "error": "date or amount could not be read"})
            continue
        try:
            nb = int(float(str(cell("bookings")).strip())) if str(cell("bookings") or "").strip() else None
        except ValueError:
            nb = None
        out.append({"line": n, "utr": utr, "payment_date": d, "amount": amt, "bookings": nb,
                    "payment_type": (str(cell("payment_type") or "").strip() or None),
                    "currency": (str(cell("currency") or "").strip().upper() or "INR")})
    if not out and not errors:
        raise FileError("The file has the right columns but no payments in it.")
    m = _FILE_HOTEL_RE.search(filename or "")
    return {"rows": out, "errors": errors, "hotel_code": m.group(1) if m else None}


# ---------------------------------------------------------------------------
def meta_of(s: OtaSettlement) -> dict:
    """What the file said about a source='file' payment (kept as JSON in raw_source)."""
    if s.source != SOURCE or not s.raw_source:
        return {}
    try:
        v = json.loads(s.raw_source)
        return v if isinstance(v, dict) else {}
    except (TypeError, ValueError):
        return {}


def _set_flag(s, on: bool, flag=FLAG):
    flags = [f for f in (s.flags or "").split(",") if f and f != flag]
    if on:
        flags.append(flag)
    s.flags = ",".join(flags) or None


def _known_hotel_code(db):
    for s in (db.query(OtaSettlement).filter(OtaSettlement.source == SOURCE)
              .order_by(OtaSettlement.id).limit(50).all()):
        code = meta_of(s).get("hotel_code")
        if code:
            return code
    return None


def _paid_booking_ids(db, exclude_settlement_id=None) -> dict:
    """{booking_id: utr} for every booking some OTHER payment already pays."""
    q = (db.query(OtaSettlementLine.booking_id, OtaSettlement.utr)
         .join(OtaSettlement, OtaSettlement.id == OtaSettlementLine.settlement_id)
         .filter(OtaSettlementLine.booking_id.isnot(None), OtaSettlementLine.match_status.in_(op._LINKED)))
    if exclude_settlement_id is not None:
        q = q.filter(OtaSettlementLine.settlement_id != exclude_settlement_id)
    return {bid: utr for bid, utr in q.all()}


def _previous_payment(db, s):
    """The Go-MMT transfer just before this one (any source) - its date opens this one's window."""
    return (db.query(OtaSettlement)
            .filter(OtaSettlement.utr.isnot(None), OtaSettlement.id != s.id,
                    OtaSettlement.channel_code.in_(op.GO_MMT_CHANNELS),
                    OtaSettlement.payment_date < s.payment_date)
            .order_by(OtaSettlement.payment_date.desc(), OtaSettlement.id.desc()).first())


def window(db, s) -> dict:
    """The bookings Go-MMT's habit says this transfer paid: Go-MMT stays that checked in from the previous
    transfer's date up to the day before this one, not cancelled, not paid by another transfer."""
    prev = _previous_payment(db, s)
    start = prev.payment_date if prev else None
    end = s.payment_date - timedelta(days=1)
    paid = _paid_booking_ids(db, exclude_settlement_id=s.id)
    bs = []
    if start is not None:
        bs = (db.query(Booking)
              .filter(Booking.booking_source.in_(op.GO_MMT_CHANNELS), Booking.ota_booking_id.isnot(None),
                      Booking.status.in_(op._PAYABLE_STATUSES),
                      Booking.check_in >= start, Booking.check_in <= end)
              .order_by(Booking.check_in, Booking.booking_id).all())
        bs = [b for b in bs if b.booking_id not in paid]
    return {"from": start, "to": end, "previous_utr": prev.utr if prev else None, "bookings": bs}


def _fits(bookings, count, amount) -> bool:
    if count is None or len(bookings) != count or not bookings:
        return False
    if any(b.ota_net_payout is None for b in bookings):
        return False
    return abs(sum(round(float(b.ota_net_payout)) for b in bookings) - float(amount)) <= 1.0


def _line_for(s, b, amount, user_id):
    return OtaSettlementLine(
        settlement_id=s.id, channel_code=b.booking_source, ota_booking_id=b.ota_booking_id or f"#{b.booking_id}",
        guest_name=b.guest_name, check_in=b.check_in, check_out=b.check_out, amount_paid=amount,
        booking_id=b.booking_id, expected_amount=b.ota_net_payout, linked_by=user_id,
        brand={"goibibo": "GOIBIBO"}.get(b.booking_source, "MMTINDIA"))


def _replace_lines(db, s, rows, user_id, how):
    """rows = [(booking, amount)]. Replaces this payment's lines; keeps state / receipt untouched."""
    cfg = get_ota_payment_config(db)
    db.query(OtaSettlementLine).filter(OtaSettlementLine.settlement_id == s.id).delete(synchronize_session=False)
    db.flush()
    for b, a in rows:
        line = _line_for(s, b, a, user_id)
        db.add(line)
        db.flush()
        line.match_status = op._line_status(db, line, b, cfg)
    total = round(sum(a for _, a in rows), 2)
    s.lines_total = total if rows else None
    s.period_start = min(b.check_in for b, _ in rows) if rows else None
    s.period_end = max(b.check_in for b, _ in rows) if rows else None
    _set_flag(s, not rows)
    # Go-MMT rounds each booking to the rupee
    _set_flag(s, bool(rows) and abs(total - float(s.amount or 0)) > 0.5 * len(rows) + 0.5, "totals_mismatch")
    meta = meta_of(s)
    meta["bookings_linked_by"] = how if rows else None
    s.raw_source = json.dumps(meta, default=str)
    db.flush()


def try_allocate(db, s) -> dict:
    """Link the window's bookings when they fit the file's count and amount exactly."""
    if s.source != SOURCE:
        return {"allocated": False, "reason": "not a file payment"}
    if db.query(OtaSettlementLine.id).filter(OtaSettlementLine.settlement_id == s.id).first() is not None:
        return {"allocated": False, "reason": "already has bookings"}
    count = meta_of(s).get("bookings_settled")
    w = window(db, s)
    if w["from"] is None:
        return {"allocated": False, "reason": "no earlier Go-MMT transfer on record to count from"}
    if not _fits(w["bookings"], count, s.amount):
        got = sum(round(float(b.ota_net_payout or 0)) for b in w["bookings"])
        return {"allocated": False,
                "reason": (f"check-ins {w['from']:%d %b} - {w['to']:%d %b} give {len(w['bookings'])} booking(s) / "
                           f"Rs {got:,.0f}; the file says {count if count is not None else '?'} / "
                           f"Rs {float(s.amount):,.2f} - choose the bookings")}
    _replace_lines(db, s, [(b, round(float(b.ota_net_payout))) for b in w["bookings"]], None, "check_in_dates")
    return {"allocated": True, "bookings": len(w["bookings"])}


def allocate_open(db) -> int:
    """Retry every file payment still waiting for its bookings, oldest first (a booking confirmed from
    its draft later, or an earlier transfer recorded since, can make a window fit)."""
    n = 0
    for s in (db.query(OtaSettlement).filter(OtaSettlement.source == SOURCE, OtaSettlement.flags.ilike(f"%{FLAG}%"))
              .order_by(OtaSettlement.payment_date, OtaSettlement.id).all()):
        if try_allocate(db, s).get("allocated"):
            n += 1
    return n


def ingest_file(db, data: bytes, filename: str, *, user_id=None) -> dict:
    """Store every transfer in the file that is not recorded yet, then link bookings where they fit.
    Raises FileError for a file that is not the Go-MMT payments file. Never commits."""
    parsed = parse_payment_file(data, filename)
    known = _known_hotel_code(db)
    if parsed["hotel_code"] and known and parsed["hotel_code"] != known:
        raise FileError(f"This file is for Go-MMT hotel code {parsed['hotel_code']}, but the files uploaded "
                        f"before were for {known}. Is it Bhimas Paradise's file? Only Hotel Bhimas' file is read.")
    results, new = [], []
    for r in sorted(parsed["rows"], key=lambda x: (x["payment_date"], x["utr"])):
        base = {"utr": r["utr"], "payment_date": str(r["payment_date"]), "amount": r["amount"],
                "bookings_settled": r["bookings"]}
        if r["currency"] != "INR":
            results.append({**base, "status": "skipped", "reason": f"currency {r['currency']}"})
            continue
        existing = db.query(OtaSettlement).filter(OtaSettlement.utr == r["utr"]).first()
        if existing is not None:
            results.append({**base, "status": "already_recorded", "settlement_id": existing.id,
                            "recorded_from": existing.source,
                            "reason": None if abs(float(existing.amount or 0) - r["amount"]) <= 0.5 else
                            f"recorded amount Rs {float(existing.amount):,.2f} differs from the file"})
            continue
        s = OtaSettlement(
            channel_code="makemytrip", amount=r["amount"], reference=r["utr"], utr=r["utr"],
            payment_date=r["payment_date"], source=SOURCE, state="done", flags=FLAG, created_by=user_id,
            raw_source=json.dumps({"file": (filename or "")[:120], "hotel_code": parsed["hotel_code"],
                                   "bookings_settled": r["bookings"], "payment_type": r["payment_type"],
                                   "currency": r["currency"]}),
            notes=f"Go-MMT extranet payment file, {r['bookings'] if r['bookings'] is not None else '?'} booking(s) settled")
        db.add(s)
        db.flush()
        new.append(s)
        results.append({**base, "status": "stored", "settlement_id": s.id})
    # oldest first, so each transfer's window starts from the one before it
    for s in sorted(new, key=lambda x: (x.payment_date, x.id)):
        a = try_allocate(db, s)
        res = next(x for x in results if x.get("settlement_id") == s.id and x["status"] == "stored")
        res["bookings_linked"] = a.get("bookings", 0) if a.get("allocated") else 0
        res["reason"] = None if a.get("allocated") else a.get("reason")
    allocate_open(db)                       # older file payments may fit now
    db.flush()
    stored = [x for x in results if x["status"] == "stored"]
    return {"file": filename, "hotel_code": parsed["hotel_code"], "rows": len(parsed["rows"]),
            "stored": len(stored), "already_recorded": sum(1 for x in results if x["status"] == "already_recorded"),
            "linked_automatically": sum(1 for x in stored if x.get("bookings_linked")),
            "need_bookings": sum(1 for x in stored if not x.get("bookings_linked")),
            "errors": parsed["errors"], "results": results}


# ---------------------------------------------------------------------------
# The admin's "Choose bookings"
# ---------------------------------------------------------------------------
def suggestions(db, s) -> dict:
    """The window (pre-ticked) and the Go-MMT stays around it, for "Choose bookings"."""
    w = window(db, s)
    lo = (w["from"] or s.payment_date - timedelta(days=7)) - timedelta(days=3)
    paid = _paid_booking_ids(db, exclude_settlement_id=s.id)
    mine = {x.booking_id for x in db.query(OtaSettlementLine)
            .filter(OtaSettlementLine.settlement_id == s.id, OtaSettlementLine.booking_id.isnot(None)).all()}
    in_window = {b.booking_id for b in w["bookings"]}
    bs = (db.query(Booking)
          .filter(Booking.booking_source.in_(op.GO_MMT_CHANNELS), Booking.ota_booking_id.isnot(None),
                  Booking.check_in >= lo, Booking.check_in <= s.payment_date)
          .order_by(Booking.check_in, Booking.booking_id).all())
    rows = []
    for b in bs:
        if b.booking_id in paid and b.booking_id not in mine:
            continue
        rows.append({"booking_id": b.booking_id, "ota_booking_id": b.ota_booking_id, "guest_name": b.guest_name,
                     "channel": b.booking_source, "status": b.status, "check_in": str(b.check_in),
                     "check_out": str(b.check_out),
                     "expected": float(b.ota_net_payout) if b.ota_net_payout is not None else None,
                     "in_window": b.booking_id in in_window, "linked": b.booking_id in mine})
    return {"payment_id": s.id, "utr": s.utr, "payment_date": str(s.payment_date), "amount": float(s.amount or 0),
            "bookings_settled": meta_of(s).get("bookings_settled"),
            "window_from": str(w["from"]) if w["from"] else None, "window_to": str(w["to"]),
            "previous_utr": w["previous_utr"],
            "ticked": sorted(mine) if mine else sorted(in_window), "rows": rows}


def set_bookings(db, s, booking_ids, *, user_id=None):
    """The admin's choice for a file payment (empty = none chosen yet). Lines are the voucher payable
    rounded to the rupee, as Go-MMT pays."""
    if s.source != SOURCE:
        raise op.PaymentError("Only a payment read from the Go-MMT payments file can have its bookings chosen here.")
    ids = list(dict.fromkeys(int(i) for i in (booking_ids or [])))
    rows = []
    if ids:
        bookings = {b.booking_id: b for b in db.query(Booking).filter(Booking.booking_id.in_(ids)).all()}
        paid = _paid_booking_ids(db, exclude_settlement_id=s.id)
        for i in ids:
            b = bookings.get(i)
            if b is None:
                raise op.PaymentError(f"Booking #{i} not found.")
            if (b.booking_source or "") not in op.GO_MMT_CHANNELS:
                raise op.PaymentError(f"Booking #{i} is not a Goibibo / MakeMyTrip booking.")
            if b.ota_net_payout is None:
                raise op.PaymentError(f"Booking #{i} has no voucher payable - it cannot be matched to a transfer.")
            if i in paid:
                raise op.PaymentError(f"Booking #{i} is already paid in transfer {paid[i]}.")
            rows.append((b, round(float(b.ota_net_payout))))
    _replace_lines(db, s, rows, user_id, "admin" if rows else None)
    return s
