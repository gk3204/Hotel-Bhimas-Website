"""v8z.9 - the Go-MMT extranet payments file (services/ota_payment_file.py).

The header copies the owner's real download (hotel_payment_settled_details_<hotel>_<ddmmyy>_<hhmmss>.csv,
1 Dec 2026); references and amounts here are made up.

    cd backend && python -m pytest tests/test_ota_payment_file.py -q
"""
from datetime import date

import pytest

from tests.test_ota_payments import _booking, payment_mail

HEAD = "Payment Reference Number,Payment Date,Amount Transferred,Payment Type,Bookings Settled,Currency\n"
NAME = "hotel_payment_settled_details_1000059360_291126_210312.csv"


def csv_of(*rows):
    return (HEAD + "".join(",".join(map(str, r)) + "\n" for r in rows)).encode()


def _prev(db, d, utr="HDFCH00000000001"):
    """An earlier Go-MMT transfer on record (typed in by hand) - it opens the next one's window."""
    from models import OtaSettlement
    s = OtaSettlement(channel_code="makemytrip", amount=100, utr=utr, reference=utr, payment_date=d,
                      source="manual", state="done")
    db.add(s)
    db.flush()
    return s


def _by_utr(db, utr):
    from models import OtaSettlement
    return db.query(OtaSettlement).filter(OtaSettlement.utr == utr).one()


def _lines(db, s):
    from models import OtaSettlementLine
    return db.query(OtaSettlementLine).filter(OtaSettlementLine.settlement_id == s.id).all()


# --------------------------------------------------------------------------- reading the file
def test_reads_the_owners_layout():
    from services import ota_payment_file as F
    data = ("﻿" + HEAD + "HDFCH01409862204,2026-11-16,76956.00,WIRE,27,INR\n"
            "HDFCH01372952509,2026-11-02,\"54,158.57\",WIRE,26,INR\n\n").encode("utf-8")
    p = F.parse_payment_file(data, NAME)
    assert p["hotel_code"] == "1000059360" and p["errors"] == []
    a, b = p["rows"]
    assert (a["utr"], a["payment_date"], a["amount"], a["bookings"], a["currency"]) == \
        ("HDFCH01409862204", date(2026, 11, 16), 76956.0, 27, "INR")
    assert b["amount"] == 54158.57


def test_other_date_styles_and_a_bad_row():
    from services import ota_payment_file as F
    p = F.parse_payment_file(csv_of(("HDFCH1", "16/11/2026", "100", "WIRE", "1", "INR"),
                                    ("HDFCH2", "16-Nov-2026", '"Rs 1,200.50"', "WIRE", "2", ""),
                                    ("HDFCH3", "someday", "100", "WIRE", "1", "INR")), "x.csv")
    assert [(r["utr"], r["payment_date"], r["amount"]) for r in p["rows"]] == [
        ("HDFCH1", date(2026, 11, 16), 100.0), ("HDFCH2", date(2026, 11, 16), 1200.5)]
    assert p["rows"][1]["currency"] == "INR"          # blank currency = rupees
    assert p["errors"] == [{"line": 4, "utr": "HDFCH3", "error": "date or amount could not be read"}]


@pytest.mark.parametrize("data,msg", [
    (b"", "empty"),
    (b"Booking ID,Guest,Amount\nNH1,x,1\n", "lists bookings"),
    (b"Name,Phone\nx,1\n", "not the Go-MMT payments file"),
    (bytes([0xD0, 0xCF, 0x11, 0xE0]) + b"rest", "old-style .xls"),
    (HEAD.encode(), "no payments"),
])
def test_wrong_files_are_refused_with_a_reason(data, msg):
    from services import ota_payment_file as F
    with pytest.raises(F.FileError) as e:
        F.parse_payment_file(data, "x.csv")
    assert msg in str(e.value)


def _xlsx(rows):
    """A minimal workbook (inline strings, numbers) - what Excel writes when the CSV is re-saved."""
    import io
    import zipfile
    from xml.sax.saxutils import escape

    def cell(ref, v):
        if isinstance(v, (int, float)):
            return f'<c r="{ref}"><v>{v}</v></c>'
        return f'<c r="{ref}" t="inlineStr"><is><t>{escape(str(v))}</t></is></c>'
    body = "".join(f'<row r="{i}">' + "".join(cell(f"{chr(65 + j)}{i}", v) for j, v in enumerate(r)) + "</row>"
                   for i, r in enumerate(rows, start=1))
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{ns}"><sheetData>{body}</sheetData></worksheet>')
    return buf.getvalue()


def test_xlsx_is_read_too():
    from services import ota_payment_file as F
    serial = (date(2026, 11, 16) - date(1899, 12, 30)).days        # Excel keeps a date as a number
    data = _xlsx([["Payment Reference Number", "Payment Date", "Amount Transferred", "Payment Type",
                   "Bookings Settled", "Currency"],
                  ["HDFCH01409862204", serial, 76956, "WIRE", 27, "INR"],
                  ["HDFCH01428199073", "2026-11-26", 10180.5, "WIRE", 6, "INR"]])
    p = F.parse_payment_file(data, "payments.xlsx")
    assert [(r["utr"], r["payment_date"], r["amount"], r["bookings"]) for r in p["rows"]] == [
        ("HDFCH01409862204", date(2026, 11, 16), 76956.0, 27),
        ("HDFCH01428199073", date(2026, 11, 26), 10180.5, 6)]


# --------------------------------------------------------------------------- storing + linking
def test_exact_window_links_itself_and_a_near_miss_waits(db):
    from services import ota_payment_file as F
    from services import ota_payments as P
    _prev(db, date(2026, 11, 9))
    # paid 10 Nov: check-ins 9 Nov (incl. the previous transfer's day) - 9049.60 rounds to 9050
    a = _booking(db, "NH1000000000001", 9049.60, ci=date(2026, 11, 9), co=date(2026, 11, 10))
    b = _booking(db, "GH1000000000002", 1414, source="goibibo", ci=date(2026, 11, 9), co=date(2026, 11, 11))
    _booking(db, "NH1000000000009", 929, status="cancelled", ci=date(2026, 11, 9))       # never counted
    # paid 11 Nov: the file says 2 bookings, but only one checked in on 10 Nov
    c = _booking(db, "NH1000000000003", 929, ci=date(2026, 11, 10), co=date(2026, 11, 11))
    res = F.ingest_file(db, csv_of(("HDFCH10", "2026-11-10", "10464.00", "WIRE", 2, "INR"),
                                   ("HDFCH11", "2026-11-11", "2343.00", "WIRE", 2, "INR")), NAME)
    assert (res["stored"], res["linked_automatically"], res["need_bookings"]) == (2, 1, 1)
    first, second = res["results"]
    assert first["bookings_linked"] == 2 and first["reason"] is None
    assert second["bookings_linked"] == 0 and "choose the bookings" in second["reason"]

    s10, s11 = _by_utr(db, "HDFCH10"), _by_utr(db, "HDFCH11")
    assert sorted(x.booking_id for x in _lines(db, s10)) == sorted([a.booking_id, b.booking_id])
    assert {x.match_status for x in _lines(db, s10)} == {"matched"}
    assert s10.flags is None and s10.source == "file" and float(s10.lines_total) == 10464.0
    assert F.FLAG in s11.flags and _lines(db, s11) == []

    st = P.ota_payment_states(db, [a, b, c], today=date(2026, 11, 20))
    assert st[a.booking_id]["state"] == "done" and st[a.booking_id]["utrs"] == ["HDFCH10"]
    assert st[c.booking_id]["state"] == "pending"
    out = P.serialize_payment(s10, _lines(db, s10))
    assert out["bookings_settled"] == 2 and out["bookings_linked_by"] == "check_in_dates"


def test_first_transfer_with_nothing_before_it_waits(db):
    from services import ota_payment_file as F
    _booking(db, "NH2000000000001", 929, ci=date(2026, 11, 1))
    res = F.ingest_file(db, csv_of(("HDFCH20", "2026-11-02", "929", "WIRE", 1, "INR")), NAME)
    assert res["need_bookings"] == 1 and "no earlier Go-MMT transfer" in res["results"][0]["reason"]


def test_uploading_again_records_nothing_twice(db):
    from models import OtaSettlement
    from services import ota_payment_file as F
    rows = csv_of(("HDFCH30", "2026-11-02", "929", "WIRE", 1, "INR"))
    F.ingest_file(db, rows, NAME)
    res = F.ingest_file(db, rows, NAME)
    assert res["stored"] == 0 and res["already_recorded"] == 1
    assert res["results"][0]["recorded_from"] == "file"
    assert db.query(OtaSettlement).count() == 1


def test_another_hotels_file_is_refused(db):
    from services import ota_payment_file as F
    F.ingest_file(db, csv_of(("HDFCH40", "2026-11-02", "929", "WIRE", 1, "INR")), NAME)
    with pytest.raises(F.FileError) as e:
        F.ingest_file(db, csv_of(("HDFCH41", "2026-11-03", "929", "WIRE", 1, "INR")),
                      "hotel_payment_settled_details_1000099999_011226_101010.csv")
    assert "Bhimas Paradise" in str(e.value)


def test_a_booking_confirmed_later_completes_the_window(db):
    from services import ota_payment_file as F
    from services import ota_payments as P
    _prev(db, date(2026, 11, 9))
    _booking(db, "NH5000000000001", 929, ci=date(2026, 11, 9))
    F.ingest_file(db, csv_of(("HDFCH50", "2026-11-10", "2343", "WIRE", 2, "INR")), NAME)
    s = _by_utr(db, "HDFCH50")
    assert F.FLAG in s.flags
    _booking(db, "NH5000000000002", 1414, ci=date(2026, 11, 9))     # the desk confirms the draft
    P.rematch_open_lines(db)                                           # the next mail poll
    assert s.flags is None and len(_lines(db, s)) == 2


# --------------------------------------------------------------------------- the admin chooses
def test_choose_bookings(db):
    from services import ota_payment_file as F
    from services import ota_payments as P
    _prev(db, date(2026, 11, 9))
    a = _booking(db, "NH6000000000001", 929, ci=date(2026, 11, 9))
    b = _booking(db, "NH6000000000002", 1414, ci=date(2026, 11, 8))      # moved a day: outside the window
    other = _booking(db, "NH6000000000003", 500, ci=date(2026, 11, 8))
    F.ingest_file(db, csv_of(("HDFCH60", "2026-11-10", "2343", "WIRE", 2, "INR")), NAME)
    s = _by_utr(db, "HDFCH60")
    sug = F.suggestions(db, s)
    assert sug["ticked"] == [a.booking_id] and sug["bookings_settled"] == 2
    assert {r["booking_id"] for r in sug["rows"]} >= {a.booking_id, b.booking_id, other.booking_id}
    F.set_bookings(db, s, [a.booking_id, b.booking_id], user_id=None)
    assert s.flags is None and len(_lines(db, s)) == 2
    assert F.meta_of(s)["bookings_linked_by"] == "admin"
    # a booking another transfer pays cannot be ticked again
    P.create_manual_payment(db, utr="HDFCH61", payment_date=date(2026, 11, 11), amount=500,
                            booking_ids=[other.booking_id])
    with pytest.raises(P.PaymentError) as e:
        F.set_bookings(db, s, [a.booking_id, other.booking_id])
    assert "already paid in transfer HDFCH61" in str(e.value)
    assert other.booking_id not in {r["booking_id"] for r in F.suggestions(db, s)["rows"]}
    # clearing puts it back on the to-do list
    F.set_bookings(db, s, [])
    assert F.FLAG in s.flags and _lines(db, s) == []


def test_wrong_total_is_flagged(db):
    from services import ota_payment_file as F
    a = _booking(db, "NH7000000000001", 929, ci=date(2026, 11, 9))
    F.ingest_file(db, csv_of(("HDFCH70", "2026-11-10", "5000", "WIRE", 1, "INR")), NAME)
    s = _by_utr(db, "HDFCH70")
    F.set_bookings(db, s, [a.booking_id])
    assert s.flags == "totals_mismatch"


def test_only_file_payments_can_be_chosen(db):
    from services import ota_payment_file as F
    from services import ota_payments as P
    s = _prev(db, date(2026, 11, 9))
    with pytest.raises(P.PaymentError):
        F.set_bookings(db, s, [])


# --------------------------------------------------------------------------- the mail arrives later
def test_payment_mail_replaces_the_file_guess(db):
    from services import ota_payment_file as F
    from services import ota_payments as P
    _prev(db, date(2026, 10, 11))
    guess = _booking(db, "NH8000000000001", 3616, ci=date(2026, 10, 11))
    real = _booking(db, "NH11111111111111", 9049.60, ci=date(2026, 10, 11), co=date(2026, 10, 13))
    F.ingest_file(db, csv_of(("HDFCH09999999901", "2026-10-12", "9050", "WIRE", 1, "INR")), NAME)
    s = _by_utr(db, "HDFCH09999999901")
    F.set_bookings(db, s, [guess.booking_id])
    P.receive_payment(db, s, received_amount=9050)
    rows = [("NH11111111111111", "0100000001", "Test Guest One", "Hotel Bhimas", "TIRUPATI", "11/10/2026",
             "13/10/2026", "9,050.00", "9,050.00", "Booked", "MMTINDIA")]
    res = P.ingest_payment_email(db, payment_mail(rows, "9,050.00"))
    assert res["stored"] and res.get("replaced_file_payment")
    assert [x.booking_id for x in _lines(db, s)] == [real.booking_id]
    assert s.source == "mail" and s.state == "received" and float(s.received_amount) == 9050
    assert "first read from the extranet payments file" in s.notes
    # and a second copy of the mail is just "already recorded"
    again = P.ingest_payment_email(db, payment_mail(rows, "9,050.00"))
    assert not again["stored"] and again["reason"] == "already recorded"


def test_file_after_mail_is_already_recorded(db):
    from services import ota_payment_file as F
    from services import ota_payments as P
    _booking(db, "NH11111111111111", 9049.60, ci=date(2026, 10, 11))
    rows = [("NH11111111111111", "0100000001", "x", "Hotel Bhimas", "TIRUPATI", "11/10/2026",
             "13/10/2026", "9,050.00", "9,050.00", "Booked", "MMTINDIA")]
    P.ingest_payment_email(db, payment_mail(rows, "9,050.00"))
    res = F.ingest_file(db, csv_of(("HDFCH09999999901", "2026-10-12", "9050", "WIRE", 1, "INR")), NAME)
    assert res["already_recorded"] == 1 and res["results"][0]["recorded_from"] == "mail"
