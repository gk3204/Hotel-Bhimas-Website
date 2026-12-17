"""Automatic overstay billing (v4b3).

A guest still in the room past their checkout time picks up the next day's rent
automatically, and their key card is killed. Removing that charge needs the owner's approval
(POST /reception/overstay/{id}/reverse).

⚠️ THE GRACE PERIOD DELAYS THE ACTION; IT NEVER MOVES THE BILLED DAY.
The owner was explicit about this. The charged night runs from the booking's own checkout
moment — `booking_checkout_moment()`, i.e. the actual check-out time — so the guest is billed
`check_out + 1 day`, NOT `grace expiry + 1 day`. The grace is only a courtesy window before
the hotel acts. Mixing the two would quietly shift every overstay night by an hour and push
the card window with it.

    trigger  : now > checkout_moment + grace_minutes
    billed   : one night, and check_out advances by exactly 1 day from checkout_moment

THE INVARIANT EVERYTHING RESTS ON
    Non-void type='room' lines exist for exactly the nights in
    [booking.check_in, booking.check_out). Every writer that posts a night advances check_out
    in the SAME transaction; every writer that reverses one moves it back.

That is what makes this job idempotent across restarts without a job-run table: once it bills,
booking_checkout_moment() moves forward a full day, so the next tick no longer sees the booking
as overdue. **The state change IS the idempotency.** It survives redeploys and clock jumps
because it is derived from persisted state, not from "when did I last run".
"""
import json
import logging
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models import Booking, CardIssuance, Folio, FraudAlert
from services import folio_resolver
from services import room_posting
from utils import settings as app_settings
from utils.audit import write_audit
from utils.job_lock import job_lock

logger = logging.getLogger(__name__)

# Arbitrary but fixed: the advisory-lock key for the whole sweep.
_SWEEP_LOCK_KEY = 0x00570A11


def _checkout_moment(booking: Booking) -> datetime:
    """When this stay is due out.

    v6c: the EARLIEST room still in the building, not the booking. `booking.check_out` is now the
    latest room's departure (rooms can be extended independently), so using it would let a room
    that should have left on Tuesday sit unnoticed until Friday - the guest who overstays is
    exactly the one this read-model exists to catch. Falls back to the booking for a stay whose
    items predate migration 048.
    """
    # Imported lazily: routers.reception imports services, so a module-level import here
    # would close the cycle.
    from routers.reception import booking_checkout_moment
    due = booking_checkout_moment(booking)
    per_room = [booking_checkout_moment(booking, item=i)
                for i in (booking.booking_items or [])
                if i.checked_in_at and i.checked_out_at is None and i.check_out]
    return min(per_room) if per_room else due


def overdue_items(db: Session, booking: Booking, *, now=None, cfg=None) -> list:
    """The rooms individually past their own checkout moment (v6c) - what the biller charges."""
    from routers.reception import booking_checkout_moment
    now = now or datetime.now()
    cfg = cfg or app_settings.get_overstay_config(db)
    out = []
    for i in (booking.booking_items or []):
        if not (i.checked_in_at and i.checked_out_at is None and i.check_out):
            continue
        grace = booking_checkout_moment(booking, item=i) + timedelta(minutes=cfg["grace_minutes"])
        if now > grace:
            out.append(i)
    return out


def overstay_state(db: Session, booking: Booking, *, now=None, cfg=None) -> dict:
    """The shared read-model for "is this stay overdue, and by how much?".

    Used by the sweep AND by the desk board, the folio list and the owner dashboard, so the
    board and the biller can never disagree about who is overdue. Before v4b3 the desk derived
    it client-side from dates while reports.py used `check_out < today` — which in 24h mode
    flags a 22:00 check-in a full 22 hours early.
    """
    now = now or datetime.now()
    cfg = cfg or app_settings.get_overstay_config(db)
    if booking.status != "checked_in":
        # ⚠️ Same KEYS as the live branch below, always. This used to omit
        # `card_reencode_required` and `original_check_out`, so every caller that read them
        # KeyError'd on a stay that was not in house. The callers catch and degrade, so it
        # showed up only as a log line and a folio-list row that silently lost ALL of its
        # overstay fields — on the Reprint screen, where every row is a checked-out stay.
        return {"overdue": False, "nights_overdue": 0, "due_at": None,
                "grace_until": None, "auto_nights": 0, "auto_amount": 0.0,
                "original_check_out": (str(booking.original_check_out)
                                       if booking.original_check_out else None),
                "card_reencode_required": bool(booking.card_reencode_required)}

    due_at = _checkout_moment(booking)
    grace_until = due_at + timedelta(minutes=cfg["grace_minutes"])
    overdue = now > grace_until

    # How many whole days past the checkout moment — measured from the checkout moment
    # itself, NOT from grace expiry (see the module docstring).
    nights_overdue = max(0, int((now - due_at).total_seconds() // 86400) + (1 if overdue else 0))

    auto = _auto_charges(db, booking)
    return {
        "overdue": overdue,
        "nights_overdue": nights_overdue if overdue else 0,
        "due_at": due_at.isoformat(),
        "grace_until": grace_until.isoformat(),
        "auto_nights": len(auto),
        "auto_amount": round(sum(float(c.amount or 0) for c in auto), 2),
        "original_check_out": (str(booking.original_check_out)
                               if booking.original_check_out else None),
        "card_reencode_required": bool(booking.card_reencode_required),
    }


def _auto_charges(db: Session, booking: Booking):
    """Non-void room lines this job posted for a booking (for display and for the reversal)."""
    from models import FolioCharge
    # v6e: the automatic nights may sit on any of the stay's bills, one per room.
    _folio_ids = [f.id for f in folio_resolver.folios_for_booking(db, booking.booking_id)]
    if not _folio_ids:
        return []
    return (db.query(FolioCharge)
              .filter(FolioCharge.folio_id.in_(_folio_ids),
                      FolioCharge.type == "room",
                      FolioCharge.posting_reason == room_posting.REASON_OVERSTAY,
                      FolioCharge.reversal_of_id.is_(None),
                      FolioCharge.void == False)  # noqa: E712
              .order_by(FolioCharge.charge_date)
              .all())


def _alert(db: Session, *, type_, severity, booking, detail, by_key=False):
    """Raise a fraud alert, deduped on the booking + the night it concerns.

    by_key (v8z): dedupe on the exact key (booking + check-out) instead of "any open alert of this type
    for the booking" - so a situation that recurs AFTER a person acted (the stay was extended, then ran
    over again) is a new alert, not swallowed by the old one still open."""
    key = f"{type_}:{booking.booking_id}:{booking.check_out}"
    detail = dict(detail or {})
    detail["dedupe_key"] = key
    q = (db.query(FraudAlert)
           .filter(FraudAlert.type == type_,
                   FraudAlert.booking_id == booking.booking_id,
                   FraudAlert.status == "open"))
    if by_key:
        exists = any(f'"dedupe_key": "{key}"' in (a.detail or "") for a in q.all())
    else:
        exists = q.first() is not None
    if exists:
        return None
    db.add(FraudAlert(type=type_, severity=severity, booking_id=booking.booking_id,
                      detail=json.dumps(detail, default=str), status="open"))
    return key


def _last_extension_check_out(db: Session, booking_id: int):
    """v8z: the check-out a person last extended this stay to (reception.extend), or None."""
    from datetime import date as _date
    from models import AuditLog
    try:
        row = (db.query(AuditLog.after)
                 .filter(AuditLog.action == "reception.extend", AuditLog.entity_type == "booking",
                         AuditLog.entity_id == str(booking_id))
                 .order_by(AuditLog.log_id.desc()).first())
        co = json.loads(row[0]).get("check_out") if row and row[0] else None
        return _date.fromisoformat(str(co)[:10]) if co else None
    except Exception:
        return None


def _bill_one(db: Session, booking_id: int, *, now, cfg) -> dict:
    """Bill ONE booking one night, in its own transaction. Never raises — a single bad stay
    must not roll back the other nineteen."""
    out = {"booking_id": booking_id, "billed": False, "reason": None, "amount": 0.0}
    try:
        # Serialises against a concurrent /reception/extend, /reception/checkout or a second
        # sweep. No joinedload — FOR UPDATE cannot be applied to the nullable side of an
        # outer join (the trap that bit v4b2).
        booking = (db.query(Booking).filter(Booking.booking_id == booking_id)
                     .with_for_update().first())
        if not booking:
            out["reason"] = "gone"
            return out

        # Re-check every guard: state may have moved since the candidate query.
        st = overstay_state(db, booking, now=now, cfg=cfg)
        if not st["overdue"]:
            out["reason"] = "not_overdue"
            db.rollback()
            return out

        old_co = booking.check_out
        new_co = old_co + timedelta(days=1)

        # Runaway guard. A forgotten checkout — guest left days ago, nobody processed it —
        # must not silently accrue 40 nights of rent and 40 audit rows.
        booked_co = booking.original_check_out or old_co
        # v8z (owner, 22 Nov - prod #1523 room 23): a stay a PERSON has since extended is approved up to
        # that new check-out, so the runaway count starts again from there. It counted from the original
        # booking for ever: booked 17 Nov, 3 automatic nights, then reception extended to 22 Nov - and on
        # 22 Nov the guard still saw "6 days over" and billed nothing, silently (its alert was already open).
        _ext = _last_extension_check_out(db, booking.booking_id)
        if _ext is not None and _ext > booked_co:
            booked_co = _ext
        if (new_co - booked_co).days > cfg["max_auto_days"]:
            _alert(db, type_="overstay_unattended", severity="high", booking=booking,
                   detail={"booked_check_out": str(booked_co), "current_check_out": str(old_co),
                           "max_auto_days": cfg["max_auto_days"],
                           "note": "Automatic billing stopped — this stay needs a human."},
                   by_key=True)
            db.commit()
            out["reason"] = "runaway_guard"
            return out

        # v6e: the sweep bills each overdue ROOM, and room_posting puts each night on that
        # room's own bill. A stay is billable while ANY of its bills is still open and uninvoiced -
        # one room having settled and gone must not stop the room still overstaying being charged.
        _folios = folio_resolver.folios_for_booking(db, booking.booking_id)
        folio = folio_resolver.primary_folio(db, booking)
        from routers.folio import _get_invoice, _recompute
        invoice = _get_invoice(db, folio.id) if folio else None
        billable = any(f.status == "open" and _get_invoice(db, f.id) is None for f in _folios)

        comped = getattr(booking, "comp_mode", "none") in ("all", "room")

        if not billable:
            # The MONEY problem needs a human. The PHYSICAL SECURITY problem does not wait for
            # one — the guest is past their window with a live card either way — so we still
            # kill the card below, and raise an alert rather than silently dropping this.
            _alert(db, type_="overstay_unbillable", severity="med", booking=booking,
                   detail={"folio_id": folio.id if folio else None,
                           "folio_status": folio.status if folio else None,
                           "invoice_no": invoice.invoice_no if invoice else None,
                           "nights_overdue": st["nights_overdue"],
                           "note": "Guest is past checkout but the folio cannot take a charge."})
            _supersede_cards(db, booking)
            booking.card_reencode_required = True
            db.commit()
            out["reason"] = "unbillable"
            return out

        if comped:
            # v8x (owner, 8 Nov): a complimentary guest past check-out is NOT given the night free by
            # the sweep. Until now this path also crashed (`_overdue` was only set when billing), so the
            # stay just sat overdue with nobody told. An admin decides: extend it (charged, or waived by
            # the admin) or check the guest out. The card dies now, as on any unbillable overstay.
            _alert(db, type_="comp_overstay", severity="med", booking=booking,
                   detail={"comp_mode": getattr(booking, "comp_mode", None),
                           "nights_overdue": st["nights_overdue"], "due_at": st["due_at"],
                           "note": "Complimentary stay past check-out - needs an admin to extend or check out."})
            _supersede_cards(db, booking)
            booking.card_reencode_required = True
            db.commit()
            out["reason"] = "comp_needs_approval"
            return out

        posted = {"amount": 0.0, "posted": []}
        _overdue = []
        if not comped:
            # v6c: bill the ROOMS that are actually overdue, not the whole stay. On a multi-room
            # booking one room may have overstayed while the others are still within their own
            # window (or have already gone home) - charging the family for all of them would be
            # plainly wrong, and is exactly the "same rules, per room" case.
            _overdue = overdue_items(db, booking, now=now, cfg=cfg)
            # v8z.11 (prod #1840, 27-29 Nov): each room from ITS OWN check-out. This posted the night
            # [booking.check_out, +1) for every overdue room - but booking.check_out is the LATEST room's,
            # so once room 57 had overstayed to the 29th, room 3 (due out the 28th) was billed the 29th,
            # never the 28th, and its check-out jumped two days.
            _by_co = {}
            for _it in _overdue:
                _by_co.setdefault(_it.check_out or old_co, []).append(_it)
            _billed_items = []
            for _co, _its in (sorted(_by_co.items()) if _by_co else [(old_co, [])]):
                _p = room_posting.post_room_nights(
                    db, booking, folio, _co, _co + timedelta(days=1), user=None,
                    posting_reason=room_posting.REASON_OVERSTAY,
                    price_mode=room_posting.PRICE_QUOTE, recompute=False,
                    only_items=sorted({i.booking_item_id for i in _its}) or None)
                if _p["posted"]:
                    posted["posted"] = posted["posted"] + list(_p["posted"])
                    posted["amount"] = round(posted["amount"] + float(_p.get("amount") or 0), 2)
                    _billed_items += _its
            # only the rooms whose night was actually posted move on (a reversed night stays reversed)
            _overdue = _billed_items if _by_co else _overdue

            # ⚠️ Nothing posted means this night's slot is already taken — and because the
            # unique index ignores `void`, "taken" includes a night the OWNER HAS JUST
            # REVERSED. Advancing check_out anyway would silently undo their reversal and
            # hand the guest a free night. Bill nothing, move nothing.
            # (The card is already dead from the reversal, and the board still shows the
            # stay as overdue, so the desk can see it.)
            if not posted["posted"]:
                db.rollback()
                logger.info(f"overstay: night {old_co} for booking {booking_id} is already "
                            f"settled or was reversed — not re-billing, not advancing")
                out["reason"] = "night_already_settled"
                return out

        if booking.original_check_out is None:
            booking.original_check_out = old_co
        # v6c: advance only the rooms that were billed, then let the booking follow them. A room
        # that is still inside its own window must not have its departure pushed out because a
        # different room on the same booking overstayed.
        from routers.reception import sync_booking_from_items
        for _it in (_overdue or []):
            if _it.original_check_out is None:
                _it.original_check_out = _it.check_out or old_co
            _it.check_out = (_it.check_out or old_co) + timedelta(days=1)    # v8z.11: ONE day, its own
            _it.checkout_extended_until = None
        sync_booking_from_items(booking)
        if not _overdue:
            booking.check_out = new_co
        # v5m: an hourly extension was the explicit checkout moment; now that a whole night has
        # been billed the clock runs from the stay anchor again. Leaving it set would keep the
        # (past) moment authoritative and re-bill the same guest on every tick.
        booking.checkout_extended_until = None
        booking.card_reencode_required = True
        superseded = _supersede_cards(db, booking)

        # v8z.10 (prod #1868, 29 Nov): EVERY bill on the stay. Each room's night lands on that room's own
        # bill, and recomputing only the main one left rooms 52-55 showing Rs 0 owed - the checkout let
        # all four go with Rs 1,795.50 each unpaid.
        from routers.reception import recompute_stay
        recompute_stay(db, booking)
        db.commit()

        # user=None: a system actor. write_audit / _resolve_user_id already handle it.
        write_audit(db, None, "reception.overstay_charge", "booking", booking.booking_id,
                    before={"check_out": str(old_co)},
                    after={"check_out": str(new_co), "amount": posted["amount"],
                           "posted_charge_ids": posted.get("posted", []),
                           "superseded_card_ids": superseded, "comped": comped,
                           "nights_overdue": st["nights_overdue"],
                           "due_at": st["due_at"], "grace_minutes": cfg["grace_minutes"]},
                    client="system", commit=True)

        out.update(billed=True, amount=posted["amount"], reason="comped" if comped else None)
        return out

    except IntegrityError as e:
        # The partial unique index caught a double-post (a concurrent sweep beat us to it).
        db.rollback()
        logger.info(f"overstay: night already billed for booking {booking_id} ({e.orig})")
        out["reason"] = "already_billed"
        return out
    except Exception as e:
        db.rollback()
        logger.error(f"overstay: billing booking {booking_id} failed: {e}", exc_info=True)
        out["reason"] = "error"
        return out


def _supersede_cards(db: Session, booking: Booking) -> list:
    """Kill the guest's live cards. Reuses the EXISTING `superseded` status deliberately —
    these strings are switched on by cards._active_count, reception._active_cards (the
    max_cards gate), cards_by_booking, the desk Keys overlay and utils/fraud_detection, so a
    new value would have to be taught to all of them. `superseded` already means "no longer
    the valid card for this stay", and it frees the max_cards slot, which is right: the re-cut
    is a replacement, not an additional key."""
    cards = db.query(CardIssuance).filter(
        CardIssuance.booking_id == booking.booking_id,
        CardIssuance.status == "active").all()
    for c in cards:
        c.status = "superseded"
    return [c.id for c in cards]


def sweep_overstays(db: Session, *, now=None, dry_run=False, generated_by="scheduler") -> dict:
    """Find every in-house stay past its checkout moment + grace, and bill one night each.

    Charges ONE day per tick, not "everything owed". A guest three days over is billed once
    per day as each grace expires, so every charge ties to one identifiable night and one
    audit row — which is exactly what the reversal route needs to undo them individually.
    """
    now = now or datetime.now()
    cfg = app_settings.get_overstay_config(db)
    result = {"ran_at": now.isoformat(), "dry_run": dry_run, "enabled": cfg["enabled"],
              "candidates": [], "billed": 0, "amount": 0.0, "skipped": []}

    if not cfg["enabled"] and not dry_run:
        result["skipped"].append("disabled")
        return result

    # ⚠️ The Dockerfile runs uvicorn with --workers 4, so FOUR copies of this scheduler exist
    # in four processes. The other four schedulers survive that by being upsert-idempotent; a
    # biller is not. This advisory lock is the single most important guard in the batch, and
    # it also covers a Railway rolling redeploy overlapping old and new instances.
    # v7l: on its OWN connection (utils/job_lock). It was taken on the ORM session, and the commit
    # after billing a night returned that connection to the pool, so the unlock ran on another
    # connection and the lock was stranded: on prod from 13:07 on 14 Oct every other worker's sweep
    # skipped as "locked" and room 17 overstayed with no charge.
    _lock = None
    if not dry_run:
        _lock = job_lock(db, _SWEEP_LOCK_KEY, "overstay sweep")
        if not _lock.__enter__():
            _lock.__exit__(None, None, None)
            logger.info("overstay sweep: another instance holds the lock, skipping")
            result["skipped"].append("locked")
            return result

    try:
        # Cheap pre-filter, then the exact test per booking. `check_out <= today` cannot miss
        # anyone: the real moment is always on or after that date.
        # v8z.11 (prod #1840): or ANY room still in whose own check-out has come. booking.check_out is the
        # latest room's, so after one room overstayed, the other room's overdue night waited for the next
        # day's date (room 3, due 28 Nov 10:03, was billed at 00:01 on the 29th).
        from models import BookingItem
        _due_ids = {bid for (bid,) in db.query(BookingItem.booking_id).filter(
            BookingItem.checked_in_at.isnot(None), BookingItem.checked_out_at.is_(None),
            BookingItem.check_out <= now.date()).distinct().all()}
        candidates = (db.query(Booking)
                        .filter(Booking.status == "checked_in",
                                (Booking.check_out <= now.date()) | (Booking.booking_id.in_(_due_ids or {-1})))
                        .all())
        for b in candidates:
            st = overstay_state(db, b, now=now, cfg=cfg)
            if not st["overdue"]:
                continue
            row = {"booking_id": b.booking_id, "check_out": str(b.check_out),
                   "due_at": st["due_at"], "nights_overdue": st["nights_overdue"]}
            if dry_run:
                # Price it without touching anything, so the owner can see what WOULD happen.
                row["would_charge"] = _quote_one_night(db, b)
                result["candidates"].append(row)
                continue
            outcome = _bill_one(db, b.booking_id, now=now, cfg=cfg)
            row.update(outcome)
            result["candidates"].append(row)
            if outcome["billed"]:
                result["billed"] += 1
                result["amount"] = round(result["amount"] + outcome["amount"], 2)
    finally:
        if _lock is not None:
            _lock.__exit__(None, None, None)

    if dry_run:
        result["amount"] = round(sum(c.get("would_charge") or 0 for c in result["candidates"]), 2)
    logger.info(f"overstay sweep ({generated_by}): {len(result['candidates'])} candidate(s), "
                f"{result['billed']} billed, ₹{result['amount']:.2f}"
                + (" [DRY RUN]" if dry_run else ""))
    return result


def _quote_one_night(db: Session, booking: Booking) -> float:
    """What the next night would cost — priced, then rolled back. Dry-run only."""
    try:
        folio = folio_resolver.primary_folio(db, booking)
        if not folio:
            return 0.0
        preview = room_posting.post_room_nights(
            db, booking, folio, booking.check_out, booking.check_out + timedelta(days=1),
            user=None, posting_reason=room_posting.REASON_OVERSTAY,
            price_mode=room_posting.PRICE_QUOTE, recompute=False)
        return float(preview["amount"])
    except Exception as e:
        logger.info(f"overstay dry-run quote failed for booking {booking.booking_id}: {e}")
        return 0.0
    finally:
        db.rollback()
