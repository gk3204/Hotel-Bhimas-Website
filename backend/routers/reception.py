"""Reception desk endpoints.
Prompt 05: desk booking + availability (reuses the online engine's pricing/promotions,
CONFIRMED reservation, no convenience fee; room-type-level).
Prompt 06: check-in (assign physical rooms + KYC + open folio + card-encode payload),
check-out (settle folio, invalidate cards, room -> cleaning), desk board, registration slip.
Prompt 09: room shift (move an in-house guest to another room mid-stay: re-point the
booking item, folio follows the booking, rate difference posted explicitly, old cards
superseded, new-room card-encode payload returned).
Anti-fraud rule enforced here + in routers/cards.py: a key card is only issued against a
booking WITH a recorded payment (see routers/payments.py total_paid).
"""
import json
import io
import logging
import os
import re
from datetime import date, datetime, time, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File, Form
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from database import SessionLocal
from models import Room, RoomType, Booking, Guest, RoomTypeAvailability, BookingItem, \
    Folio, FolioCharge, CardIssuance, TravelAgent, Company, BookingGuest, StayEvent
from utils import ordering
from utils import arrival_rules
from utils import card_data   # v8y
from utils.booking_source import channel_label as _channel_label   # v8w: "Walk-in booking: no early fee"
from utils import secure_id_store
from utils import availability
from utils import settings as app_settings
from utils.settings import validate_category
from schemas import DeskBookingCreate, CheckinRequest, CheckoutRequest, ComplimentaryRequest, \
    ExtendStayRequest, FolioOpenRequest, ReverseOverstayRequest, RoomShiftRequest, EarlyCheckoutRequest, \
    CheckinQuoteRequest, ExtendHoursRequest, ShiftOldCardRequest, CardWipedRequest, CardDeferredRequest
from utils.auth_utils import require_admin, require_reception_or_admin, require_staff_or_accountant
from utils.audit import write_audit, _resolve_user_id
from utils.pdf_generator import generate_registration_slip_pdf
from utils.rate_engine import quote_stay
from utils.housekeeping import on_room_dirtied, set_hk_status, cleaning_card_state, effective_hk_status
from models import HousekeepingStatus, Payment, FraudAlert
from routers.promotions import get_active_promotions, best_promotion_for_item
from routers.payments import total_paid, total_paid_including_prepaid, prepaid_slice
from routers.folio import (open_folio, _recompute, _get_invoice, _active_charges,
                           _ensure_editable as _ensure_editable_folio, _void_charge_row)
from routers.crm import check_guest_gate, match_guest, accrue_loyalty_on_checkout
from scripts.expire_booking_jobs import expire_pending_bookings
from services import folio_resolver, company_service, ota_service, room_posting
from utils.owner_otp import consume_otp, consume_otp_for_booking
from utils import clock          # F-03: one clock - see utils/clock.py

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/reception", tags=["Reception"])

# Statuses that reserve room capacity + the capacity helpers now live in
# utils/availability.py so the desk and the public website share one implementation
# (backlog v2 FE-7). Re-exported here for callers that still import from this module.
RESERVED_STATUSES = availability.RESERVED_STATUSES


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@router.get("/health", dependencies=[Depends(require_reception_or_admin)])
def health():
    return {"status": "ok", "module": "reception"}


_booked_qty = availability.booked_qty
_inactive_count = availability.out_of_service_count


def _blocked(db, room_type_id, check_in, check_out):
    return db.query(RoomTypeAvailability).filter(
        RoomTypeAvailability.room_type_id == room_type_id,
        RoomTypeAvailability.date >= check_in,
        RoomTypeAvailability.date < check_out,
        RoomTypeAvailability.is_available == False,  # noqa: E712
    ).first()


# ---- Availability for the desk room grid ----
@router.get("/availability", dependencies=[Depends(require_reception_or_admin)])
def desk_availability(
    check_in: str = Query(..., description="YYYY-MM-DD"),
    check_out: str = Query(..., description="YYYY-MM-DD"),
    db: Session = Depends(get_db),
):
    expire_pending_bookings(db)
    try:
        ci = datetime.strptime(check_in, "%Y-%m-%d").date()
        co = datetime.strptime(check_out, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")
    if ci >= co:
        raise HTTPException(status_code=400, detail="Check-out must be after check-in")

    # b5: rooms held by unconfirmed OTA confirmation drafts for these dates.
    holds, unmapped = availability.ota_draft_holds(db, ci, co)
    _cache = {}       # v7v: night-by-night figures shared across the types
    rows = []
    for rt in db.query(RoomType).filter(RoomType.is_active == True).order_by(RoomType.room_type_id).all():  # noqa: E712
        blk = _blocked(db, rt.room_type_id, ci, co)
        # v7v: the tightest NIGHT, not every night of the stay added together
        _fr = availability.free_rooms(db, rt.room_type_id, ci, co, total=rt.total_rooms, cache=_cache)
        booked = int(_fr["booked"])
        inactive = int(_fr["inactive"])
        held = int(_fr["held"])
        lent = int(_fr["lent"])          # v7b
        available = max(0, int(_fr["available"]))      # v8z.12: a block closes the website only
        rows.append({
            "room_type_id": rt.room_type_id,
            "room_type_name": rt.name,
            "price_per_night": float(rt.price_per_night),
            "gst_percent": float(rt.gst_percent),
            "total_rooms": rt.total_rooms,
            "booked": booked,
            # `inactive` kept for the existing desk DTO; it now also covers rooms in
            # maintenance/blocked status, hence the clearer alias alongside it (FE-7).
            "inactive": inactive,
            "out_of_service": inactive,
            "ota_held": held,
            # v7b: rooms lent to another type's overflow, and extra rooms an OTA confirm could
            # still find through this type's alternates
            "alt_lent": lent,
            "alt_free": int(_fr["alt_free"]),
            # v8m (owner): rooms reception may still book beyond "available" (overbooking switched on)
            "overbook_allowed": bool(rt.allow_overbooking),
            "overbook_extra": availability.overbook_extra(rt, int(_fr["available"])),
            "available": available,
            # v8z.12: the desk is never blocked (its "Blocked" label meant "cannot book"); the website is
            "blocked": False,
            "block_reason": None,
            "website_blocked": bool(blk),
            "website_block_reason": (blk.reason or "blocked") if blk else None,
        })
    return {"check_in": str(ci), "check_out": str(co), "room_types": rows,
            # b5: rooms on unconfirmed OTA drafts whose room type could not be identified. They
            # hold nothing (we will not guess), so the desk warns instead.
            "ota_unmapped": int(unmapped)}


# ---- Create a desk booking (walk-in or advance; single or group) ----
# v6m: a fixed nightly rate per room line (BEFORE GST, per room), for an OTA voucher confirmed at the
# rate the guest was SOLD at rather than today's rate card. A ContextVar, not a request field, so only
# server code can set it (create_desk_booking_at_rates); the desk's own booking form cannot.
import contextvars as _cv
_RATE_OVERRIDES: _cv.ContextVar = _cv.ContextVar("desk_rate_overrides", default=None)
# v7b (owner, 12 Oct): an OTA booking may be confirmed into ALTERNATE-type rooms when its own type is
# full - only by reception on the desk (never auto-confirmed, never the website / a walk-in).
_ALLOW_ALTERNATE: _cv.ContextVar = _cv.ContextVar("desk_allow_alternate", default=False)


def create_desk_booking_at_rates(data, db, user, rates, allow_alternate=False):
    """create_desk_booking, with `rates[i]` (or None = rate card) pricing `data.rooms[i]`."""
    token = _RATE_OVERRIDES.set(list(rates or []))
    token2 = _ALLOW_ALTERNATE.set(bool(allow_alternate))
    try:
        return create_desk_booking(data, db=db, user=user)
    finally:
        _RATE_OVERRIDES.reset(token)
        _ALLOW_ALTERNATE.reset(token2)


@router.post("/bookings")
def create_desk_booking(data: DeskBookingCreate, db: Session = Depends(get_db),
                        user=Depends(require_reception_or_admin)):
    try:
        expire_pending_bookings(db)

        today = date.today()
        if data.check_in < today:
            raise HTTPException(status_code=400, detail="Check-in date cannot be in the past")
        if data.check_out <= data.check_in:
            raise HTTPException(status_code=400, detail="Check-out must be after check-in")

        # Resolve the pricing channel/agent (prompt 10). An agent booking prices from
        # that agent's negotiated rate/plans; commission is accrued on the booking.
        agent = None
        if data.agent_id:
            agent = db.query(TravelAgent).filter(
                TravelAgent.id == data.agent_id,
                TravelAgent.is_active == True,  # noqa: E712
            ).first()
            if not agent:
                raise HTTPException(status_code=400, detail="Travel agent not found or inactive")
        channel = "agent" if agent else "walk_in"

        # Corporate bill-to (prompt 18 slice 7). Validated here so a walk-in that the desk knows
        # is a company guest is flagged from the start; the folio is actually routed at check-in
        # (routers/folio.py POST /folio/{id}/bill-to), once the charges exist.
        company = None
        if data.company_id:
            company = company_service.get_company(db, data.company_id, active_only=True)
            if not company:
                raise HTTPException(status_code=400, detail="Company not found or inactive")

        # Booking sources are an admin-editable list (v3 item 2). Validated here rather than
        # by a Pydantic regex so adding an OTA no longer needs a redeploy.
        booking_source = validate_category(db, "booking_source", data.booking_source)

        # Validate + availability (row-locked to prevent concurrent overbooking)
        rt_map = {}
        _alt_notes = []   # v7b
        _alt_approved = False   # v7g
        _overbooked = []   # v8m
        # v8z.12 (owner, 18 Dec - 29 MakeMyTrip / Goibibo / Yatra drafts for 19-21 Dec refused "not available ...
        # Reason: blocked"): a blocked date stops NEW sales here (walk-in, agent, phone). An OTA booking was sold
        # by the channel already - refusing it does not unsell it, it only keeps the guest off the board. It is
        # taken like any other booking: the free rooms, then the type's overbooking allowance, still decide.
        _ota_sale = bool(getattr(data, "ota_booking_id", None)) and ota_service.is_ota_source(booking_source, db)
        for item in data.rooms:
            rt = db.query(RoomType).filter(
                RoomType.room_type_id == item.room_type_id,
                RoomType.is_active == True,  # noqa: E712
            ).first()
            if not rt:
                raise HTTPException(status_code=400, detail=f"Room type {item.room_type_id} not available")

            # v8z.12 (owner, 18 Dec: "block dates should be applicable only to website bookings"): 29 MakeMyTrip /
            # Goibibo / Yatra drafts for 19-21 Dec were refused "not available ... Reason: blocked". A block closes
            # the WEBSITE (routers/bookings.py); every desk booking - walk-in, agent, phone, OTA confirm - goes
            # through it, and the free rooms, then the type's overbooking allowance, still decide.
            blk = _blocked(db, item.room_type_id, data.check_in, data.check_out)
            if blk:
                _alt_notes.append(f"{rt.name}: {blk.date:%d %b} is blocked for the website"
                                  + (f" ({blk.reason})" if blk.reason else ""))

            # F-08: serialise this room type's capacity decision before reading it. Without this the
            # row lock below has nothing to lock (the competing bookings do not exist yet) and
            # concurrent requests all read the same free count — five simultaneous requests for the
            # last five rooms were all accepted. Released on commit/rollback.
            availability.lock_room_type(db, item.room_type_id)
            # b5: unconfirmed OTA drafts hold their rooms, except the draft(s) for THIS booking's
            # own OTA id, so confirming a draft is never blocked by its own hold.
            # v7b: and rooms of this type taken by another type booked into its alternates.
            # v7v (owner): NIGHT BY NIGHT - the tightest night decides, not every night's bookings
            # added together (a 3-night OTA stay was refused with 2 rooms free every night).
            _fr = availability.free_rooms(db, item.room_type_id, data.check_in, data.check_out,
                                          total=rt.total_rooms, lock=True,
                                          exclude_ota_booking_id=(data.ota_booking_id or None))
            held = int(_fr["held"])
            _plan = {"lenders": _fr["lenders"]}
            available = int(_fr["available"])
            # v8m (owner): overbooking switched on for this type - reception takes the booking and
            # arranges the room (a departure, an upgrade). Marked on the booking and audited.
            # (an admin's OTA confirm, which goes into a real ALTERNATE room with no code, does that first)
            _alt_room_first = (_ALLOW_ALTERNATE.get() and (user or {}).get("role") == "admin"
                               and int(_fr["alt_free"]) > 0
                               and item.quantity <= max(0, available) + int(_fr["alt_free"]))
            if (item.quantity > available and not _alt_room_first
                    and availability.overbook_room(rt, user, item.quantity - available)):
                _overbooked.append({"room_type": rt.name, "rooms": item.quantity - max(0, available),
                                    "night": str(_fr.get("night") or data.check_in)})
                _alt_notes.append(f"OVERBOOKED: {item.quantity - max(0, available)} x {rt.name} beyond the rooms free "
                                  f"on {_fr.get('night') or data.check_in} - reception to arrange a room")
            elif item.quantity > available:
                alt = int(_fr["alt_free"])
                fits_alt = alt > 0 and item.quantity <= max(0, available) + alt
                # v7g (owner): any source may book into an ALTERNATE room type when its own is full -
                # with the owner's approval code, or an admin login asking for it. (OTA confirms too:
                # v7b took them without approval and left it to check-in.)
                _is_admin = (user or {}).get("role") == "admin"
                _approved = False
                if fits_alt and _is_admin and (data.use_alternate or _ALLOW_ALTERNATE.get()):
                    _approved = True
                elif fits_alt and data.alt_otp_id:
                    consume_otp(db, data.alt_otp_id, data.alt_otp_code, "alt_room_booking", user)
                    _approved = True
                if _approved:
                    _lenders = ", ".join(sorted({t.name for t in db.query(RoomType).filter(
                        RoomType.room_type_id.in_([x for x, _n in _plan["lenders"].get(item.room_type_id, [])] or [0]))}))
                    _alt_notes.append(f"{item.quantity - max(0, available)} x {rt.name} in an ALTERNATE room "
                                      f"({_lenders or 'alternate type'}) - approved at booking")
                    _alt_approved = True
                elif fits_alt:
                    raise HTTPException(
                        status_code=409,
                        detail=(f"alternate_approval_required: only {max(0, available)} {rt.name} free for these "
                                f"dates, and {alt} more through alternate room types. Booking into an alternate "
                                f"room needs the owner's approval code (an admin can approve it directly)."))
                else:
                    why = (f" ({held} held by unconfirmed OTA booking(s) for these dates — confirm or "
                           f"dismiss them on OTA Bookings)" if held else "")
                    if alt > 0:
                        why += (f" ({alt} more through alternate room types - only an OTA booking can be "
                                f"confirmed into those, from OTA Bookings)")
                    raise HTTPException(status_code=409,
                                        detail=f"Not enough {rt.name}s available. Available: {max(0, available)}, "
                                               f"Requested: {item.quantity}{why}")
            rt_map[item.room_type_id] = rt

        # Occupancy (per booking): total adults must fit the combined max-occupancy (= max adults)
        # of the rooms booked. Children are separate and not counted here.
        capacity = sum(item.quantity * int(rt_map[item.room_type_id].max_occupancy or 0)
                       for item in data.rooms)
        if data.adults > capacity:
            raise HTTPException(
                status_code=409,
                detail=f"{data.adults} adults exceed the selected rooms' capacity "
                       f"({capacity} adult{'s' if capacity != 1 else ''}). Add a room or reduce adults.")
        # v5r: and a floor — a booking for three rooms with "1 adult" tells the desk nothing true, and
        # at check-in it will be asked for one identified guest per room anyway.
        _total_rooms = sum(int(item.quantity or 1) for item in data.rooms) or 1
        if data.adults < _total_rooms:
            raise HTTPException(
                status_code=409,
                detail=f"{_total_rooms} rooms need at least {_total_rooms} adults (one per room) — "
                       f"{data.adults} entered.")

        # Guest — reuse an existing record for this number (repeat-guest recognition, prompt 14) so
        # history + loyalty attach to one customer; else create. v5r: matched on normalised digits, so
        # +91 / 0 / bare spellings of one mobile are one guest.
        guest = match_guest(db, data.phone)
        blacklist_warning = None
        if guest:
            gate = check_guest_gate(db, guest)
            if gate["blacklist"]:
                # 'block' stops a non-admin at booking; admin may proceed (audited). 'warn'
                # always proceeds and surfaces a banner in the response.
                if gate["enforcement"] == "block" and user.get("role") != "admin":
                    raise HTTPException(
                        status_code=409,
                        detail=f"Guest is blacklisted: {gate['reason'] or 'no reason on file'}. "
                               f"An admin login is required to override and book.")
                blacklist_warning = gate["reason"] or "Guest is on the watchlist"
            # keep the thin record fresh if the caller corrected name/email
            if data.guest_name:
                guest.name = data.guest_name
            if data.email:
                guest.email = data.email
        else:
            guest = Guest(name=data.guest_name, phone=data.phone, email=data.email)
            db.add(guest)
        db.flush()

        # Pricing (NO convenience fee). The per-night base comes from the shared rate engine
        # (rack / agent rate / seasonal-weekend plan by channel+date), then GST applies.
        # Promotions are deliberately NOT applied here: they are a WEBSITE-only offer (owner
        # decision). Walk-in / agent / OTA-confirmed desk bookings bill at the rate-engine price;
        # a desk giveaway is a deliberate folio discount, not an automatic promo.
        nights = (data.check_out - data.check_in).days
        total_base = total_gst = total_discount = total_room = 0.0
        items_data = []
        _overrides = _RATE_OVERRIDES.get() or []
        for _idx, item in enumerate(data.rooms):
            rt = rt_map[item.room_type_id]
            _rate = _overrides[_idx] if _idx < len(_overrides) else None
            if _rate is not None:
                # v6m: the OTA voucher's own nightly rate (see _RATE_OVERRIDES).
                base = round(float(_rate) * nights * int(item.quantity), 2)
            else:
                base = quote_stay(db, rt, data.check_in, data.check_out,
                                  channel=channel, agent_id=data.agent_id,
                                  quantity=item.quantity)["base"]
            disc = 0.0
            dbase = round(base - disc, 2)
            gst = round(dbase * float(rt.gst_percent) / 100, 2)
            itotal = round(dbase + gst, 2)
            total_base += base
            total_gst += gst
            total_discount += disc
            total_room += itotal
            items_data.append({
                "room_type_id": item.room_type_id, "quantity": item.quantity,
                "base_amount": base, "gst_amount": gst, "discount_amount": disc, "total_amount": itotal,
            })

        # Commission accrues on agent bookings: % of the discounted (pre-GST) room value.
        commission_percent = float(agent.commission_percent or 0) if agent else None
        commission_amount = None
        if agent:
            commission_amount = round((round(total_base, 2) - round(total_discount, 2)) * commission_percent / 100, 2)

        booking = Booking(
            guest_id=guest.guest_id,
            # F-01: the booking's OWN name, captured now. `guests.name` may be refreshed by a later
            # booking on the same phone; this must not move with it.
            guest_name=(data.guest_name or "").strip() or (guest.name if guest else None),
            check_in=data.check_in,
            check_in_time=data.check_in_time,
            check_out=data.check_out,
            adults=data.adults,
            children=data.children,
            booking_source=booking_source,
            # v6e: one bill for the party, or one per room. Chosen at the desk, now.
            billing_mode=getattr(data, "billing_mode", "group") or "group",
            status="confirmed",
            base_amount=round(total_base, 2),
            gst_amount=round(total_gst, 2),
            discount_amount=round(total_discount, 2),
            total_amount=round(total_room, 2),
            convenience_fee=0,
            convenience_gst=0,
            grand_total=round(total_room, 2),  # desk booking: no convenience fee
            agent_id=agent.id if agent else None,
            commission_percent=commission_percent,
            commission_amount=commission_amount,
            company_id=company.id if company else None,
            bill_to=(data.bill_to or "guest") if company else "guest",
            # v5m: the moment the arrival rules measure early/late against. OTA stays are
            # contracted 12:00 whatever the channel mail said.
            expected_arrival_at=datetime.combine(
                data.check_in,
                time(hour=12) if ota_service.is_ota_source(booking_source, db)
                else (data.check_in_time or time(hour=12))),
        )
        if _alt_notes:   # v7b: say so on the booking, for the desk at check-in
            booking.admin_notes = ("; ".join(_alt_notes) + ("; " + booking.admin_notes if booking.admin_notes else ""))[:500]
        if _alt_approved:   # v7g: approved now - check-in does not ask again
            booking.alternate_approved = True
        db.add(booking)
        db.flush()
        # OTA tracking snapshot (prompt 17): stamp OTA booking id + commission + net payout when the
        # source is an OTA channel. Commission % = the desk override else the per-OTA config default.
        # v5 HARD GATE (applies to every OTA channel via is_ota_source — MMT/Goibibo/Booking.com/
        # Agoda/Yatra/other_ota + any admin-added source): an OTA id must be legitimate before the
        # booking is treated as prepaid.
        ota_verified_source = None
        if ota_service.is_ota_source(booking_source, db):
            # 1) No two live bookings may share an OTA id.
            dup = ota_service.duplicate_ota_booking(db, data.ota_booking_id)
            if dup is not None:
                raise HTTPException(
                    status_code=409,
                    detail=f"This OTA booking ID is already used by booking #{dup.booking_id}")
            # 2) Verified = a matching OTA email already imported; otherwise the owner must approve.
            if ota_service.ota_email_exists(db, booking_source, data.ota_booking_id):
                ota_verified_source = "email"
            elif app_settings.get_fraud_config(db).get("ota_unverified_otp_required"):
                consume_otp(db, data.owner_otp_id, data.owner_otp_code, "ota_unverified", user)
                ota_verified_source = "owner_otp"
            else:
                ota_verified_source = None  # gate off: record it, but leave it unverified/uncredited
        ota_service.apply_ota_fields(db, booking, booking_source,
                                     ota_booking_id=data.ota_booking_id,
                                     commission_percent_override=data.ota_commission_percent,
                                     commission_amount=data.ota_commission_amount,
                                     net_payout=data.ota_net_payout,
                                     verified=ota_verified_source is not None,
                                     verified_source=ota_verified_source)

        # Complimentary at booking (desk only) — reuses the v4b6 machinery. Setting all/room needs
        # a reason + the owner OTP; the v4b1 post_room_nights short-circuit then suppresses the room
        # charges so the folio opens empty at check-in. grand_total is left intact (what it was worth).
        if data.comp_mode != "none":
            if not data.comp_reason or len(data.comp_reason.strip()) < 5:
                raise HTTPException(status_code=400, detail="A complimentary reason (5+ characters) is required")
            if app_settings.get_fraud_config(db).get("comp_otp_required"):
                consume_otp(db, data.owner_otp_id, data.owner_otp_code, "booking_complimentary", user)
            booking.comp_mode = data.comp_mode
            booking.comp_reason = data.comp_reason.strip()
            booking.comp_by = _resolve_user_id(db, user)
            booking.comp_at = clock.now_utc()      # F-03: an instant, stored UTC
            booking.comp_otp_id = data.owner_otp_id

        for d in items_data:
            db.add(BookingItem(booking_id=booking.booking_id, **d))
        db.commit()
        db.refresh(booking)

        # `user`, not None: the audit trail must record WHO took the booking. Anonymous desk
        # bookings were an audit gap; the staff-performance report (prompt 18 slice 9) reads this.
        write_audit(db, user, "booking.desk_create", "booking", booking.booking_id,
                    after={"guest": data.guest_name, "check_in": str(data.check_in),
                           "check_out": str(data.check_out), "source": data.booking_source,
                           "rooms": len(data.rooms), "grand_total": round(total_room, 2),
                           "agent_id": agent.id if agent else None,
                           "commission_amount": commission_amount,
                           "company_id": booking.company_id, "bill_to": booking.bill_to,
                           "overbooked": _overbooked or None},     # v8m
                    client="desktop", commit=True)
        if _overbooked:   # v8m: its own entry, so the owner can list every overbooking
            write_audit(db, user, "booking.overbooked", "booking", booking.booking_id,
                        after={"lines": _overbooked, "check_in": str(data.check_in),
                               "check_out": str(data.check_out)}, client="desktop", commit=True)

        # Best-effort WhatsApp booking confirmation (prompt 15) — must not break booking.
        # The system already renders a confirmation PDF for the online flow; the desk sends the
        # same document, falling back to the plain text template when it cannot.
        _conf_pdf = None
        try:
            from routers.payments import booking_pdf_payload
            from utils.pdf_generator import generate_booking_pdf
            _conf_pdf = generate_booking_pdf(booking_pdf_payload(booking),
                                             {"gateway": "desk", "status": booking.status})
        except Exception as e:
            logger.warning(f"booking confirmation PDF failed (sending text instead): {e}")
        from services import notify as notify_service
        notify_service.notify_guest_document(
            db, guest,
            doc_template="booking_confirmation_doc", text_template="booking_confirmation",
            doc_params={"guest_name": guest.name, "booking_ref": str(booking.booking_id)},
            text_params={"guest_name": guest.name, "check_in": str(data.check_in),
                         "check_out": str(data.check_out), "booking_ref": str(booking.booking_id)},
            pdf_path=_conf_pdf,
            filename=f"booking-{booking.booking_id}.pdf",
            caption=f"Booking {booking.booking_id} confirmed \u2014 Hotel Bhimas",
            setting_key="wa_confirmation_enabled",
            booking_id=booking.booking_id,
            client_ref=f"confirmation:{booking.booking_id}")

        return {
            "booking_id": booking.booking_id,
            "guest_name": guest.name,
            "status": booking.status,
            "booking_source": booking.booking_source,
            "billing_mode": booking.billing_mode,   # v6e
            "agent_id": booking.agent_id,
            "kyc_scope": _effective_id_scope(db, booking),   # v6f
            "agent_id": booking.agent_id,
            "check_in": str(booking.check_in),
            "check_out": str(booking.check_out),
            "nights": nights,
            "base_amount": float(booking.base_amount),
            "gst_amount": float(booking.gst_amount),
            "discount_amount": float(booking.discount_amount),
            "grand_total": float(booking.grand_total),
            "commission_percent": commission_percent,
            "commission_amount": commission_amount,
            "ota_booking_id": booking.ota_booking_id,
            "ota_commission_percent": float(booking.ota_commission_percent) if booking.ota_commission_percent is not None else None,
            "ota_net_payout": float(booking.ota_net_payout) if booking.ota_net_payout is not None else None,
            "guest_id": guest.guest_id,
            "blacklist_warning": blacklist_warning,   # prompt 14: non-null when a watchlisted guest was booked
            "company_id": booking.company_id,
            "company_name": company.name if company else None,
            "bill_to": booking.bill_to,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"create_desk_booking failed: {e}", exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="Failed to create booking")


# =====================================================================
# CHECK-IN / CHECK-OUT (prompt 06)
# =====================================================================

def _checkout_mode() -> str:
    """'24h' (default): checkout is N x 24h after the ACTUAL check-in moment (Hotel Bhimas
    policy — check in 10pm, check out 10pm). 'fixed': checkout at CHECKOUT_HOUR on the
    checkout date. Read at call time so it can change without restart."""
    return "fixed" if os.getenv("CHECKOUT_MODE", "24h").strip().lower() == "fixed" else "24h"


def _checkout_hour() -> int:
    """Fixed-mode checkout hour (used only when CHECKOUT_MODE=fixed)."""
    try:
        return max(0, min(23, int(os.getenv("CHECKOUT_HOUR", "12"))))
    except ValueError:
        return 12


def _grace_minutes() -> int:
    """Extra minutes a card stays valid past the checkout hour (lock-clock drift buffer)."""
    try:
        return max(0, int(os.getenv("CARD_GRACE_MINUTES", "60")))
    except ValueError:
        return 60


def _checkout_override_requires_admin() -> bool:
    return os.getenv("CHECKOUT_OVERRIDE_REQUIRES_ADMIN", "true").strip().lower() not in ("false", "0", "no")


def booking_checkout_moment(booking: Booking, ref=None, item: BookingItem | None = None) -> datetime:
    """The real checkout moment (the shared anchor for BOTH card expiry and the '2h before
    checkout' WhatsApp reminder — prompt 15). This is the checkout time BEFORE the grace buffer.
    24h mode (default): the ACTUAL check-in moment + nights x 24h.
    Fixed mode: checkout date @ CHECKOUT_HOUR.
    `ref` stands in for the check-in moment before the guest is checked in.

    v6c: pass `item` for ONE room's moment. Rooms can now be extended, shortened and checked out
    independently, so "when is this stay due out?" has a different answer per room. Without an item
    the booking's own (latest) dates are used, which is what every pre-v6c caller means and what a
    single-room booking always means.
    """
    ref = ref or datetime.now()
    _check_out = (item.check_out if item is not None and item.check_out else booking.check_out)
    _extended = (item.checkout_extended_until if item is not None else None)         or getattr(booking, "checkout_extended_until", None)
    _anchor_src = item if (item is not None and item.checked_in_at) else booking
    nights = max(1, (_check_out - booking.check_in).days)
    # v5m: an hourly extension (checkout_extended_until) is an explicit checkout moment that beats
    # every derived one — card window, overstay sweep and reminders all follow it.
    # v7k: checked BEFORE the OTA noon rule. It came after it, so an OTA guest's paid late checkout
    # was ignored everywhere: prod #589 (Goibibo) paid Rs 630 to stay until 15:00, the extension
    # card was cut to expire at 13:00, and the 13:07 overstay sweep billed a whole night (Rs 1,995)
    # and killed the card.
    if _extended:
        return _extended
    # OTA stays are contracted NOON-to-NOON: checkout is always the checkout date @ 12:00, never
    # derived from the actual (often late) check-in moment — even under the property's 24h policy.
    # This one anchor feeds card expiry, overstay auto-billing and the reminders, so all of them
    # become fixed 12→12 for an OTA booking together.
    if ota_service.is_ota_source(booking.booking_source):
        return datetime.combine(_check_out, time(hour=12))
    if _checkout_mode() == "fixed":
        return datetime.combine(_check_out, time(hour=_checkout_hour()))
    # v5m: the 24h clock runs from stay_started_at (set at check-in by the arrival rules — the
    # expected time for an early or badly-late guest, the actual moment otherwise), falling back
    # to checked_in_at for stays that started before the rules existed.
    anchor = (getattr(_anchor_src, "stay_started_at", None)
              or getattr(_anchor_src, "checked_in_at", None) or ref)
    return anchor + timedelta(days=nights)


def _card_window(booking: Booking, item: BookingItem | None = None):
    """Card validity window.
    24h mode (default): expiry = the ACTUAL check-in moment + nights x 24h + grace
    (guest in at 10pm -> out at 10pm). Before check-in, 'now' stands in for the
    check-in moment (the wizard checks in and encodes within the same minute).
    Fixed mode: expiry = checkout date @ CHECKOUT_HOUR + grace.

    v6f: pass the ROOM's booking item. Since v6c a stay's rooms arrive, extend and leave
    independently, so they no longer share a checkout moment - and this window was still cut from
    the BOOKING's, which `sync_booking_from_items` sets to the FIRST room's arrival. A family
    arriving in two cars, noon and 9 pm, had the 9 pm rooms' cards expire at noon the next day:
    locked out of rooms they had paid for, on the morning they were leaving. Without an item the
    booking's own dates are used, which is what a single-room stay means and what every pre-v6f
    caller meant.
    """
    valid_from = datetime.now()
    base = booking_checkout_moment(booking, ref=valid_from, item=item)
    return valid_from, base + timedelta(minutes=_grace_minutes())


def _wa_notify(db, setting_key, guest, template, params, booking_id=None, client_ref=None):
    """Best-effort transactional guest message, gated by an app_settings toggle.
    WhatsApp first, EMAIL as fallback (backlog v2 FE-11 generalised this helper into
    services/notify.py). Never raises — a messaging failure must not break check-in /
    booking / payment."""
    from services import notify as notify_service
    return notify_service.notify_guest(db, guest, template=template, params=params,
                                       setting_key=setting_key, booking_id=booking_id,
                                       client_ref=client_ref)


# v8c (owner, 19 Oct): the building / floor a LOCK is programmed with - never the room's DISPLAY
# building / floor. Every lock here was set up as building 01 / floor 01 (all 500+ cards before
# 18 Oct were 0101RR99). v7q made building / floor editable for the housekeeping grid, the owner laid
# rooms out as B2/F1, B1/F2, B2/F2 - and every card cut for those 26 rooms got a code their doors had
# never been programmed with (rooms 10 and 24 guests, viewing cards for 1, 8, 14, 29). A room whose
# door was programmed differently sets `lock_no` ("BBFFRR" or "BBFFRRAA") in web Rooms.
LOCK_BUILDING = 1
LOCK_FLOOR = 1


def lock_no_parts(lock_no):
    """(building, floor, room) from a lock_no "BBFFRR" / "BBFFRRAA", else None."""
    s = re.sub(r"\s+", "", lock_no or "")
    if re.fullmatch(r"\d{6}(\d{2})?", s):
        return int(s[0:2]), int(s[2:4]), int(s[4:6])
    return None


def lock_building_floor(room: Room) -> tuple:
    """The building / floor this room's DOOR was programmed with (what goes on its cards)."""
    p = lock_no_parts(getattr(room, "lock_no", None))
    return (p[0], p[1]) if p else (LOCK_BUILDING, LOCK_FLOOR)


def lock_room_no(room: Room) -> int:
    """The room number on the door's lock, for the card (validated like the code)."""
    p = lock_no_parts(getattr(room, "lock_no", None))
    if p:
        return p[2]
    try:
        rr = int(room.room_number)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=400,
            detail=f"Room '{room.room_number}' has a non-numeric number — cannot build a card room code")
    if not 0 <= rr <= 99:
        raise HTTPException(
            status_code=400,
            detail=f"Room number {rr} out of card range (00-99)")
    return rr


def lock_room_or_none(room: Room):
    """v8g: the room number on the door's lock, or None for a room a card cannot be cut for. The
    desk builds a card code itself for extra / lost cards and offline check-ins - it must use the
    lock's number (rooms.lock_no) exactly as the server does, not the room's own number."""
    try:
        return lock_room_no(room) if (room.lock_type or "card") != "key" else None
    except HTTPException:
        return None


def _room_code(room: Room) -> str:
    """BBFFRRAA code written to the card (area fixed at 99 for this property) - the LOCK's code."""
    rr = lock_room_no(room)
    b, f = lock_building_floor(room)
    return f"{b:02d}{f:02d}{rr:02d}99"


def _active_cards(db: Session, room_id: int) -> int:
    return db.query(func.count(CardIssuance.id)).filter(
        CardIssuance.room_id == room_id,
        CardIssuance.status == "active",
    ).scalar() or 0


def _encode_payload(db: Session, item: BookingItem, room: Room, valid_from, valid_to):
    """Everything the desktop needs to encode one guest card for one room.

    F-12: a card whose window has already closed is refused here rather than handed to the encoder.
    No correct flow ever wants one — the lock only knows the expiry written on the card, so the desk
    would burn a blank, hand it over, and the guest would find it dead at the door. This is the
    backstop for the lapse rule above: if any future path lets an expired stay through, it fails here
    with something a receptionist can act on instead of at the lock.
    """
    if valid_to and valid_from and valid_to <= valid_from:
        raise HTTPException(
            status_code=409,
            detail=(f"Room {room.room_number}: this stay's key window has already closed "
                    f"({valid_to:%d-%m-%Y %H:%M}). Extend the stay before cutting a card."))
    return {
        "booking_item_id": item.booking_item_id,
        "room_id": room.room_id,
        "room_number": room.room_number,
        "building": lock_building_floor(room)[0],   # v8c: the LOCK's, not the display layout
        "floor": lock_building_floor(room)[1],
        "room": lock_room_no(room),
        "area": 99,
        "room_code": _room_code(room),
        "valid_from": valid_from.isoformat(),
        "valid_to": valid_to.isoformat(),
        "max_cards": room.max_cards,
        "active_cards": _active_cards(db, room.room_id),
    }


# ---------------------------------------------------------------------------------------------
# v5m — arrival rules at check-in
# ---------------------------------------------------------------------------------------------

# ---------------------------------------------------------------------------------------------
# v6c — the stay is per ROOM; the booking carries the aggregate
# ---------------------------------------------------------------------------------------------

def target_items(booking: Booking, room_ids=None, *, in_house_only=True) -> list:
    """The rooms an operation applies to (v6c).

    `room_ids` empty or omitted means the whole stay, which is what every pre-v6c caller sends and
    what a single-room booking always means. Otherwise just those rooms - the owner's rule that a
    multi-room booking follows the same rules "for each room and not for the entire booking".

    Raises rather than silently doing the wrong thing: an unknown room id here would mean the desk
    thinks it is extending room 12 while the server extends the whole family.
    """
    pool = [i for i in (booking.booking_items or [])
            if (not in_house_only or i.checked_out_at is None)]
    if not room_ids:
        return pool
    wanted = {int(r) for r in room_ids}
    chosen = [i for i in pool if i.room_id in wanted]
    missing = wanted - {i.room_id for i in chosen}
    if missing:
        raise HTTPException(status_code=409,
                            detail=f"Room id(s) {sorted(missing)} are not part of this stay")
    return chosen


def recompute_stay(db, booking) -> None:
    """Recompute every bill on the stay (v6e).

    A stay can now carry one folio per room, and a charge posted through `room_posting` lands on
    the room's own bill rather than on the folio the caller happened to be holding. Recomputing
    only that one left the others' totals stale - visibly wrong on the desk board, and wrong on
    the gate that decides whether a guest may leave.
    """
    from routers.folio import _recompute
    for _f in folio_resolver.folios_for_booking(db, booking.booking_id):
        _recompute(db, _f)


def guest_display_phone(booking) -> str | None:
    """The guest's phone as the desk should SHOW it (v6m): blank when it is the placeholder the PMS
    stamped from the OTA reference (the channel masks the real number), so the desk asks the guest
    instead of showing a made-up number."""
    from utils.phone import is_ota_placeholder
    g = getattr(booking, "guest", None)
    phone = g.phone if g else None
    if not phone or is_ota_placeholder(phone, getattr(booking, "ota_booking_id", None)):
        return None
    return phone


def guest_display_email(booking) -> str | None:
    """The guest's email as the desk should SHOW it (v6m): blank for the OTA's own address
    (no-reply@go-mmt.com and friends), which 485 production drafts carried as the guest's."""
    g = getattr(booking, "guest", None)
    email = g.email if g else None
    return None if (not email or ota_service.is_ota_contact_email(email)) else email


def _effective_id_scope(db, booking: Booking, cfg: dict | None = None) -> str:
    """How many guests this booking must identify at check-in (v6f).

    The property-wide `checkin_id_scope`, unless the booking came through a travel agent — then
    the lead guest's ID covers the group, because thirty rooms cannot produce thirty IDs at a
    counter. The desk reads this off the arrivals row so it shows one KYC row instead of thirty;
    `check_in` resolves the same thing server-side, and that is the one that decides.
    """
    cfg = cfg or app_settings.get_frontdesk_config(db)
    if cfg.get("agent_lead_id_only", True) and (booking.agent_id
                                                or (booking.booking_source or "") == "agent"):
        return "lead"
    return cfg["id_scope"]


def sync_booking_from_items(booking: Booking) -> None:
    """Recompute the booking's own stay fields from its rooms. Call after EVERY per-room change.

    This is the hinge of the per-room rework. `bookings.check_out`, `status`, `checked_in_at` and
    `checked_out_at` are read in ~94 places across 22 backend files - availability, every report,
    overstay billing, the card window, the night audit, the desk board. Rewriting all of them would
    have been a far riskier change than the feature itself, so instead the booking keeps those
    fields and they are maintained here as aggregates of the rooms:

      check_out       the LATEST room's departure - so availability and the overstay sweep still
                      see the stay as occupied until the last room has gone
      checked_in_at   the FIRST room's arrival
      checked_out_at  the LAST room's departure, and only once every room has left
      status          `checked_in` the moment ANY room arrives; `checked_out` only when ALL have

    A booking whose items predate migration 048 (no per-room dates) is left exactly as it was - the
    guards below mean an un-split or un-backfilled row can never blank a booking's dates.
    """
    items = [i for i in (booking.booking_items or [])]
    if not items:
        return

    outs = [i.check_out for i in items if i.check_out]
    if outs:
        booking.check_out = max(outs)

    ins = [i.checked_in_at for i in items if i.checked_in_at]
    if ins:
        booking.checked_in_at = min(ins)
        starts = [i.stay_started_at for i in items if i.stay_started_at]
        if starts:
            booking.stay_started_at = min(starts)

    # Cancelled / no-show bookings are not driven by room arrivals - leave their status alone.
    if booking.status in ("confirmed", "checked_in", "checked_out"):
        if ins and all(i.checked_out_at for i in items):
            booking.status = "checked_out"
            booking.checked_out_at = max(i.checked_out_at for i in items)
        elif ins:
            booking.status = "checked_in"
            booking.checked_out_at = None


def arrived_items(booking: Booking) -> list:
    """Rooms currently in the building: arrived and not yet departed."""
    return [i for i in (booking.booking_items or []) if i.is_checked_in]


def pending_items(booking: Booking) -> list:
    """Rows on this booking that have not arrived yet - what Arrivals still owes.

    ⚠️ These are ROWS, not rooms: an unsplit line carries `quantity` rooms. Use `pending_rooms`
    for anything a human counts.
    """
    # v8e: a line released as "never arrived" at the last room's check-out carries a departure
    # stamp and no arrival - it is closed, not still to come.
    return [i for i in (booking.booking_items or []) if i.checked_in_at is None and i.checked_out_at is None]


def voucher_guest_phones(db, booking_ids) -> dict:
    """{booking_id: phone} - the GUEST's own number as printed on the OTA voucher (v8e).

    Yatra / Travelguru vouchers print "Guest Phone Number +91 ..." and the parser keeps it (v6m.2);
    Go-MMT masks the guest and leaves the draft's phone empty. Only a number that came from that
    field is the guest's - a placeholder or a relay number never reaches `OtaDraftBooking.phone`
    (`_keep_parsed_phone`)."""
    ids = [int(b) for b in booking_ids if b]
    if not ids:
        return {}
    from models import OtaDraftBooking
    rows = (db.query(OtaDraftBooking.linked_booking_id, OtaDraftBooking.phone)
            .filter(OtaDraftBooking.linked_booking_id.in_(ids),
                    OtaDraftBooking.kind == "confirmation",
                    OtaDraftBooking.phone.isnot(None)).all())
    return {bid: ph for bid, ph in rows if ph}


def pending_rooms(booking: Booking) -> int:
    """How many ROOMS are still to arrive (v6g).

    A two-room booking at this property is ONE line with `quantity = 2` - there is a single room
    type - so counting rows told the desk "1 room to check in" for a stay that owed two. Rows only
    become one-per-room when they are split at check-in.
    """
    return sum(int(i.quantity or 1) for i in pending_items(booking))


def total_rooms(booking: Booking) -> int:
    """How many rooms the stay is, counting an unsplit line by its quantity."""
    return sum(int(i.quantity or 1) for i in (booking.booking_items or []))


def item_check_out(item: BookingItem, booking: Booking):
    """This room's departure date, falling back to the booking's for pre-048 rows."""
    return item.check_out or booking.check_out


def expected_arrival(booking: Booking, db=None) -> datetime:
    """The moment the guest was expected: booked date + expected time; OTA stays are contracted
    12:00. Stored on the booking at creation (expected_arrival_at); derived for older rows."""
    stored = getattr(booking, "expected_arrival_at", None)
    if stored:
        return stored
    if ota_service.is_ota_source(booking.booking_source, db):
        return datetime.combine(booking.check_in, time(hour=12))
    return datetime.combine(booking.check_in, booking.check_in_time or time(hour=12))


def _fee_selection(db, booking: Booking, room_ids=None, room_to_item=None) -> list:
    """The ROOMS a fee applies to, as [(booking_item, room_id or None), ...] — one entry per room.

    v5n: a fee belongs to a room, not to a booking ("only one of the three rooms arrived early, so
    charge that room"). The selector is a physical room id rather than a booking-item id because one
    item can be several rooms (quantity 3), and an item id cannot say "two of these three".

    Resolution, in order: the item the room is already assigned to (exact — this is the state after
    check-in splits a quantity>1 item into one row per room); else the assignment map the caller was
    handed on the request (exact, and the only thing available before the split); else the room's TYPE
    (rooms of one type share a rate, so this prices correctly even on a mixed-type stay).
    `room_ids` empty / None = every room of the stay, expanded by quantity, so a fee is never
    silently zero.
    """
    items = list(booking.booking_items)
    if not room_ids:
        out = []
        for it in items:
            for _ in range(max(1, int(it.quantity or 1))):
                out.append((it, it.room_id))
        return out

    by_id = {it.booking_item_id: it for it in items}
    wanted, out, used = [int(r) for r in room_ids], [], {}
    for rid in wanted:
        item = next((it for it in items if it.room_id == rid), None)
        if item is None and room_to_item:
            item = by_id.get(room_to_item.get(rid))
        if item is None:
            room = db.query(Room).filter(Room.room_id == rid).first()
            if room is not None:
                for it in items:
                    if it.room_type_id in (room.room_type_id, room.alt_room_type_id) \
                            and used.get(it.booking_item_id, 0) < max(1, int(it.quantity or 1)):
                        item = it
                        break
        if item is None:
            continue
        used[item.booking_item_id] = used.get(item.booking_item_id, 0) + 1
        out.append((item, rid))
    if not out:   # nothing resolved (a stale id): fall back to the whole stay rather than charging 0
        return _fee_selection(db, booking)
    return out


def _night_rate(db, booking: Booking, selection=None) -> float:
    """One night of the selected ROOMS through the rate engine, GST-inclusive — the base a
    percent-mode fee is taken from, so a percent fee scales with how many rooms are charged.
    `selection` is what _fee_selection returned; None = the whole stay. Falls back to the booked
    per-night average when the engine has no rate (e.g. a room type with no rate plan)."""
    if selection is None:
        selection = _fee_selection(db, booking)
    counts = {}
    for item, _rid in selection:
        counts[item.booking_item_id] = counts.get(item.booking_item_id, 0) + 1
    items = {i.booking_item_id: i for i in booking.booking_items}
    try:
        quotes = room_posting._quote_nights(db, booking, list(items.values()), [booking.check_in])
        rate = 0.0
        for iid, n in counts.items():
            item = items.get(iid)
            qty = max(1, int(item.quantity or 1)) if item else 1
            per_item = sum(x["rate"] for x in quotes.get(iid, []))
            rate += per_item / qty * n       # the item's nightly rate covers `qty` rooms
        rate = round(rate, 2)
        if rate > 0:
            return rate
    except Exception as e:  # pragma: no cover - defensive
        logger.warning(f"night rate quote failed for booking {booking.booking_id}: {e}")
    nights = max(1, (booking.check_out - booking.check_in).days)
    total_rooms = sum(max(1, int(i.quantity or 1)) for i in booking.booking_items) or 1
    return round(float(booking.total_amount or 0) / nights * (len(selection) / total_rooms), 2)


def _selection_ac_flags(db, selection) -> list[bool]:
    """v6l: for each charged room, whether its BOOKED room type is AC. The booked type, not the
    physical room's: a room sold as its alternate type is priced as what the guest booked, the same
    rule `_night_rate` follows."""
    cache: dict[int, bool] = {}
    out = []
    for item, _rid in selection:
        rt_id = item.room_type_id if item is not None else None
        if rt_id not in cache:
            rt = db.query(RoomType).filter(RoomType.room_type_id == rt_id).first() if rt_id else None
            cache[rt_id] = bool(rt and rt.is_ac)
        out.append(cache[rt_id])
    return out


def _fee_lines(db, rule, selection, applied: float, basis: str) -> list[tuple[float, float | None]]:
    """(amount, gst_percent) per charged room for an early-check-in / late-checkout fee.

    ac_split (v6l): each room at its own AC / non-AC price with the RULE's GST slab. If the desk
    changed the total, it is spread in the same proportions, the last room taking the rounding.
    Every other mode: an even split at each room's own room-type slab (v5n, unchanged)."""
    n = max(1, len(selection))
    if basis in ("ac_split", "override") and arrival_rules.is_ac_split(rule):
        base = arrival_rules.ac_split_amounts(rule, _selection_ac_flags(db, selection))
        total = round(sum(base), 2)
        if total > 0 and abs(total - applied) > 0.005:
            scaled = [round(b * applied / total, 2) for b in base[:-1]]
            base = scaled + [round(applied - sum(scaled), 2)]
        elif total <= 0:
            per = round(applied / n, 2)
            base = [per] * (n - 1) + [round(applied - per * (n - 1), 2)]
        g = arrival_rules.fee_gst_percent(rule)
        return [(a, g) for a in base]
    per = round(applied / n, 2)
    amounts = [per] * (n - 1) + [round(applied - per * (n - 1), 2)]
    return [(a, _item_gst_percent(db, item)) for (item, _rid), a in zip(selection, amounts)]


def _item_gst_percent(db, item) -> float | None:
    """The GST slab of one booking item's room type. Per item, not per booking: a stay mixing a
    Suite with a Double must tax each room's fee at its own room type's rate."""
    rt = db.query(RoomType).filter(RoomType.room_type_id == item.room_type_id).first() if item else None
    return float(rt.gst_percent) if rt and rt.gst_percent is not None else None


def _room_gst_percent(db, booking: Booking) -> float | None:
    return _item_gst_percent(db, next(iter(booking.booking_items), None))


def _fmt_dev(minutes: int) -> str:
    h, m = divmod(abs(int(minutes)), 60)
    return f"{h} h {m:02d} m" if h else f"{m} min"


def arrival_evaluation(db, booking: Booking, now: datetime | None = None,
                       applied: float | None = None, rules: dict | None = None,
                       room_ids=None, room_to_item=None) -> dict:
    """Evaluate the arrival rules for a check-in happening `now` (pure; no writes).

    Returns everything the wizard shows and check_in acts on: kind (early / late / on_time),
    deviation, quoted fee + basis, whether a whole extra night is needed (day-early arrivals are
    always a full night — the room is slept in tonight), the stay-clock anchor, the checkout
    moment that follows, and whether `applied` needs an approval."""
    now = now or datetime.now()
    rules = rules or arrival_rules.load_rules(db)
    is_ota = ota_service.is_ota_source(booking.booking_source, db)
    expected = expected_arrival(booking, db)
    comp = room_posting._is_comped(booking)
    src = booking.booking_source or "direct"
    today = now.date()
    day_early = today < booking.check_in
    days_early = (booking.check_in - today).days if day_early else 0
    nights = max(1, (booking.check_out - booking.check_in).days)

    out = {"kind": "on_time", "expected_at": expected, "now": now, "is_ota": is_ota,
           "deviation_minutes": 0, "quoted": 0.0, "applied": 0.0, "basis": "on_time",
           "full_night": False, "days_early": days_early, "rule": None, "approval": "never",
           "needs_approval": False, "stay_start": now, "night_rate": 0.0, "comp": comp,
           "text": "", "lapsed": None, "extra_nights": 0, "shift_stay": False}

    # Lapsed window: the stay is over, so there is nothing left to check into.
    #
    # F-02/F-12: both branches now compare the same MOMENT. The non-OTA branch used to compare DATES
    # (`today > check_out`), so on the check-out date itself a stay never counted as lapsed however
    # long ago its checkout moment had passed — for a 14:00 checkout that is ten hours a day in which
    # the desk could check a guest into a stay that had already ended. Reproduced: a 24-09 08:00 ->
    # 25-09 booking accepted at 11:47 on the 25th, in-house with `expected_check_out` 3 h 47 m in the
    # PAST, and the card cut for it ran valid_from 11:47 -> valid_to 09:00 — dead before it was
    # written. The booked checkout moment is the booked arrival plus the nights (or the fixed hour
    # when that mode is on), which is what `checkout_at` below computes from the ACTUAL arrival.
    if is_ota:
        booked_checkout = datetime.combine(booking.check_out, time(hour=12))
    elif _checkout_mode() == "fixed":
        booked_checkout = datetime.combine(booking.check_out, time(hour=_checkout_hour()))
    else:
        booked_checkout = expected + timedelta(days=nights)
    if now >= booked_checkout:
        out["lapsed"] = (f"OTA stay window closed at 12:00 on {booking.check_out:%d-%m-%Y}"
                         if is_ota else
                         f"Stay window lapsed at {booked_checkout:%H:%M} on {booking.check_out:%d-%m-%Y}")

    # v5n: which rooms this arrival is for. The desk ticks the rooms whose guests actually turned
    # up early; everything below (percent base, fixed multiplier, extra nights, fee lines) follows
    # that selection rather than the whole booking.
    selection = _fee_selection(db, booking, room_ids, room_to_item)
    rooms_charged = len(selection)
    total_rooms = sum(max(1, int(i.quantity or 1)) for i in booking.booking_items) or 1
    out_rooms = {"rooms_charged": rooms_charged, "total_rooms": total_rooms,
                 "charged_room_ids": [rid for _i, rid in selection if rid]}

    if now < expected and not is_ota and _checkout_mode() != "fixed" \
            and arrival_rules.shifts_stay(rules, src):
        # v8u (owner, 7 Nov - prod #520, a website booking for 04:00 whose guests walked in at 23:00
        # the night before): a website guest who comes early pays NO early fee and is not sold an
        # extra night. They keep the nights they booked, counted from the moment they arrive (24h
        # rule): booked 7 Nov 04:00 for 3 nights, in at 6 Nov 23:00 -> out 9 Nov 23:00, not 10 Nov
        # 04:00. A day-early arrival moves the stay's dates one day earlier at check-in (the room is
        # slept in tonight, so a room of the type must still be free tonight).
        out.update(kind="early", deviation_minutes=max(0, int((expected - now).total_seconds() // 60)),
                   rule=arrival_rules.rule_for(rules, "early_checkin", src), quoted=0.0,
                   basis="free", full_night=False, approval="never", stay_start=now,
                   extra_nights=0, shift_stay=True)
    elif now < expected:
        rate = _night_rate(db, booking, selection)
        ev = arrival_rules.evaluate_early(rules, src, expected, now, rate, comp, rooms=rooms_charged,
                                          ac_flags=_selection_ac_flags(db, selection))
        out.update(kind="early", deviation_minutes=ev["deviation_minutes"], rule=ev["rule"],
                   quoted=ev["charge"], basis=ev["basis"], full_night=ev["full_night"],
                   approval=ev["approval"], night_rate=rate)
        if day_early and not ev["exempt"]:
            # The room is occupied tonight, so a day-early arrival is always a night (per day),
            # whatever the fee band says.
            out.update(full_night=True, quoted=round(rate * days_early, 2), basis="full_night")
        if ev["exempt"]:
            out.update(full_night=False, quoted=0.0)
        # Nights the booking grows by: every day early is one, and a same-day arrival beyond
        # the full-night bound is one too. The paid stay still runs from the expected time; with
        # extra nights the clock starts that many days earlier so the checkout moment is unchanged.
        out["extra_nights"] = max(days_early, 1 if out["full_night"] else 0)
        out["stay_start"] = expected - timedelta(days=out["extra_nights"])
    elif now > expected:
        ev = arrival_rules.evaluate_late_arrival(rules, src, expected, now)
        out.update(kind="late", deviation_minutes=ev["deviation_minutes"], rule=ev["rule"],
                   basis="late", stay_start=ev["stay_start"])
        if ev["deviation_minutes"] == 0:
            out.update(kind="on_time", basis="on_time", stay_start=now)

    # Applied amount + approval (only a charged early arrival can be edited).
    quoted = float(out["quoted"])
    if out["kind"] == "early" and out["basis"] not in ("exempt_comp", "free", "on_time"):
        applied_amt = quoted if applied is None else round(float(applied), 2)
        out["applied"] = applied_amt
        out["needs_approval"] = arrival_rules.needs_approval(out["rule"], quoted, applied)
    else:
        out["applied"] = 0.0

    # Checkout moment that follows from this arrival.
    if is_ota:
        out["checkout_at"] = datetime.combine(booking.check_out, time(hour=12))
    elif _checkout_mode() == "fixed":
        out["checkout_at"] = datetime.combine(booking.check_out, time(hour=_checkout_hour()))
    else:
        out["checkout_at"] = out["stay_start"] + timedelta(days=nights + out["extra_nights"])

    out.update(out_rooms)
    dev = _fmt_dev(out["deviation_minutes"])
    co = out["checkout_at"]
    if out["kind"] == "early" and out["shift_stay"]:
        moved = (f" · the stay moves to {today:%d %b} → {booking.check_out - timedelta(days=days_early):%d %b}"
                 if days_early else "")
        out["text"] = (f"Early by {dev} — {_channel_label(booking)} booking: "
                       f"no early check-in fee · the {nights} "
                       f"night{'s' if nights != 1 else ''} booked run from now → checkout {co:%d %b %H:%M}"
                       f"{moved}")
    elif out["kind"] == "early":
        if out["basis"] == "exempt_comp":
            out["text"] = f"Early by {dev} — complimentary stay, no fee"
        elif out["basis"] in ("free", "on_time"):
            out["text"] = f"Early by {dev} — within the free allowance"
        elif out["full_night"]:
            what = "an extra night" if days_early <= 1 else f"{days_early} extra nights"
            out["text"] = f"Early by {dev} — charged as {what} (₹{quoted:,.0f})"
        elif out["basis"] == "ac_split":
            g = arrival_rules.fee_gst_percent(out["rule"]) or 0
            out["text"] = (f"Early by {dev} — early check-in fee ₹{quoted:,.2f} "
                           f"(AC / non-AC rate + {g:g}% GST)")
        else:
            out["text"] = f"Early by {dev} — early check-in fee ₹{quoted:,.0f}"
        out["text"] += f" · stay runs from {expected:%H:%M} → checkout {co:%d %b %H:%M}"
    elif out["kind"] == "late":
        if out["stay_start"] == expected:
            out["text"] = (f"Late by {dev} — stay counted from the booked {expected:%d %b %H:%M}"
                           f" → checkout {co:%d %b %H:%M}")
        else:
            out["text"] = f"Late by {dev} — 24 h clock starts now → checkout {co:%d %b %H:%M}"
    else:
        out["text"] = f"On time → checkout {co:%d %b %H:%M}"
    if is_ota:
        out["text"] = f"OTA stay: room until 12:00 on {booking.check_out:%d %b}" + (
            f" · {out['text'].split(' · ')[0]}" if out["kind"] == "early" else
            (f" · late by {dev}" if out["kind"] == "late" else ""))
    return out


def _arrival_public(ev: dict) -> dict:
    """JSON-safe slice of arrival_evaluation for the desk."""
    return {
        "kind": ev["kind"], "text": ev["text"], "deviation_minutes": ev["deviation_minutes"],
        "expected_at": ev["expected_at"].isoformat() if ev.get("expected_at") else None,
        "quoted": ev["quoted"], "applied": ev["applied"], "basis": ev["basis"],
        "full_night": ev["full_night"], "days_early": ev["days_early"], "extra_nights": ev["extra_nights"],
        "rooms_charged": ev.get("rooms_charged", 1), "total_rooms": ev.get("total_rooms", 1),
        "charged_room_ids": ev.get("charged_room_ids", []),
        "approval": ev["approval"], "needs_approval": ev["needs_approval"],
        "editable": ev["kind"] == "early" and ev["basis"] not in ("exempt_comp", "free", "on_time"),
        "stay_start": ev["stay_start"].isoformat() if ev.get("stay_start") else None,
        "checkout_at": ev["checkout_at"].isoformat() if ev.get("checkout_at") else None,
        "is_ota": ev["is_ota"], "lapsed": ev["lapsed"], "night_rate": ev["night_rate"],
        "comp": ev["comp"],
        "rule": {k: v for k, v in (ev["rule"] or {}).items() if k != "sources"} if ev.get("rule") else None,
    }


def _assert_early_capacity(db, booking: Booking, date_from: date, date_to: date):
    """A day-early arrival sleeps in a room tonight: the room TYPE must have capacity for the
    extra night(s), row-locked like /extend so a concurrent check-in cannot oversell."""
    need = {}
    for item in booking.booking_items:
        need[item.room_type_id] = need.get(item.room_type_id, 0) + int(item.quantity or 1)
    for rt_id, qty in need.items():
        rt = db.query(RoomType).filter(RoomType.room_type_id == rt_id).first()
        name = rt.name if rt else f"type {rt_id}"
        # b5 / v7b / v7v: OTA holds, alternate lending, the tightest night
        free = int(availability.free_rooms(db, rt_id, date_from, date_to, total=(rt.total_rooms if rt else 0),
                                           lock=True, exclude_ota_booking_id=booking.ota_booking_id)["available"])
        if free < qty:
            raise HTTPException(
                status_code=409,
                detail=f"No {name} room is available for an early arrival tonight "
                       f"({date_from:%d-%m-%Y}) — a reservation needs it")


@router.post("/checkin/quote")
def checkin_quote(data: CheckinQuoteRequest, db: Session = Depends(get_db),
                  user=Depends(require_reception_or_admin)):
    """v5m dry-run: what the arrival rules will do if this booking is checked in right now."""
    booking = db.query(Booking).options(joinedload(Booking.booking_items)).filter(
        Booking.booking_id == data.booking_id).first()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    ev = arrival_evaluation(db, booking, applied=data.arrival_fee_applied,
                            room_ids=data.early_room_ids)
    out = _arrival_public(ev)
    out["booking_id"] = booking.booking_id
    out["is_admin"] = user.get("role") == "admin"
    return out


def _src_label_slip(db, booking):
    from utils.booking_source import source_label
    return source_label(db, booking)


def _checkin_response(db: Session, booking: Booking, folio: Folio | None, already: bool):
    valid_from, valid_to = _card_window(booking)     # the stay's own window, for the response
    cards = []
    for item in booking.booking_items:
        if item.room_id:
            # v6f: each card is cut to ITS OWN room's clock.
            _vf, _vt = _card_window(booking, item)
            room = db.query(Room).filter(Room.room_id == item.room_id).first()
            # Key-lock rooms have a physical metal key — nothing to encode, so they produce no
            # card task and the desk wizard skips straight past the "cards" step for an all-key stay.
            if room and room.lock_type != "key":
                cards.append(_encode_payload(db, item, room, _vf, _vt))
    return {
        "booking_id": booking.booking_id,
        "status": booking.status,
        "already_checked_in": already,
        "guest_name": booking.display_guest_name,
        "checked_in_at": booking.checked_in_at.isoformat() if booking.checked_in_at else None,
        "folio_id": folio.id if folio else None,
        "folio_balance": float(folio.balance or 0) if folio else None,
        "cards": cards,
    }


@router.post("/checkin")
def check_in(data: CheckinRequest, db: Session = Depends(get_db),
             user=Depends(require_reception_or_admin)):
    """Check a guest in: validate booking + recorded payment (anti-fraud gate), assign
    specific active vacant rooms, store masked KYC, open the folio (idempotent), set
    rooms occupied, and return the card-encode payload per room. Idempotent."""
    try:
        expire_pending_bookings(db)

        booking = db.query(Booking).options(
            joinedload(Booking.guest), joinedload(Booking.booking_items),
        ).filter(Booking.booking_id == data.booking_id).first()
        if not booking:
            raise HTTPException(status_code=404, detail="Booking not found")

        # Idempotent: an outbox re-flush (or double-click) just re-returns the payload
        # and repairs a missing folio.
        #
        # v6c: a booking is `checked_in` as soon as ANY room has arrived, so this can no longer mean
        # "there is nothing left to do" - the rest of the family may still be at the door. Short-
        # circuit only when every room asked for is already in; otherwise fall through and check in
        # the ones that are not.
        _asked = {a.booking_item_id for a in data.assignments}
        _items_by_id = {i.booking_item_id: i for i in booking.booking_items}
        _all_asked_in = bool(_asked) and all(
            _items_by_id.get(i) is not None and _items_by_id[i].checked_in_at is not None
            for i in _asked)
        if booking.status == "checked_in" and _all_asked_in:
            open_folio(FolioOpenRequest(booking_id=booking.booking_id), db, user)
            folio = folio_resolver.primary_folio(db, booking)
            return _checkin_response(db, booking, folio, already=True)
        if booking.status not in ("confirmed", "checked_in"):
            raise HTTPException(status_code=409,
                                detail=f"Cannot check in a '{booking.status}' booking")

        # Blacklist/watchlist gate (prompt 14): 'block' stops a non-admin at check-in;
        # 'warn' surfaces a banner (returned as blacklist_warning) but proceeds.
        checkin_gate = check_guest_gate(db, booking.guest)
        if checkin_gate["blacklist"]:
            if checkin_gate["enforcement"] == "block" and user.get("role") != "admin":
                raise HTTPException(
                    status_code=409,
                    detail=f"Guest is blacklisted: {checkin_gate['reason'] or 'no reason on file'}. "
                           f"An admin login is required to override and check in.")

        # ---- v5m: arrival rules — early / late / lapsed, evaluated once, right now ----
        # A late guest may still check in on the check-out date (no re-dating at the desk);
        # an early guest pays by rule; a day-early guest is an extra night IF a room is free.
        now = datetime.now()
        today = now.date()
        # The assignment payload is the only map from room -> booking item before the quantity>1 split
        # further down, so hand it to the evaluation: that is what lets "room 83 only" price room 83's
        # own rate rather than an average of the stay.
        _room_to_item = {rid: a.booking_item_id for a in data.assignments for rid in a.room_ids}
        # v7t: the fee is for the rooms ARRIVING NOW. With no rooms named it used to price every room of
        # the booking - so a group arriving car by car before the standard time paid every room's early
        # fee at EACH arrival (3 rooms, 3 cars = 9 fees). The desk's default is now this request's rooms.
        _early_ids = list(data.early_room_ids or []) or [rid for a in data.assignments for rid in a.room_ids] or None
        arrival = arrival_evaluation(db, booking, now, applied=data.arrival_fee_applied,
                                     room_ids=_early_ids, room_to_item=_room_to_item)
        if arrival["lapsed"]:
            raise HTTPException(status_code=400, detail=arrival["lapsed"])
        if arrival["days_early"] > 1:
            raise HTTPException(
                status_code=400,
                detail=f"Booking starts on {booking.check_in:%d-%m-%Y} — more than a day early. "
                       f"Ask an admin to re-date the booking.")
        if arrival["days_early"] == 1:
            _assert_early_capacity(db, booking, today, booking.check_in)
        fee_quoted = float(arrival["quoted"])
        fee_applied = float(arrival["applied"])
        fee_changed = arrival["kind"] == "early" and data.arrival_fee_applied is not None \
            and round(fee_applied, 2) != round(fee_quoted, 2)
        # v7c (owner, 12 Oct): "all amounts in early checkin extend and any others should be read only
        # and not editable for normal users only admin should be able to change"
        if fee_changed and user.get("role") != "admin":
            raise HTTPException(status_code=403,
                                detail=f"The early check-in fee (₹{fee_quoted:,.2f}) is set by the hotel's rates - only an admin can change it")
        if fee_changed and not (data.arrival_fee_reason or "").strip():
            raise HTTPException(status_code=400,
                                detail="Charging something other than the rule's early check-in fee needs a reason")
        arrival_approval = "none"
        if arrival["needs_approval"]:
            if user.get("role") == "admin":
                arrival_approval = "admin"
            else:
                consume_otp(db, data.arrival_otp_id, data.arrival_otp_code, "arrival_fee", user)
                arrival_approval = "owner_otp"

        # Anti-fraud gate: no recorded payment => no check-in (and no card).
        # v4b1: "paid" includes a prepayment collected by the channel that sold the stay.
        # An OTA booking has no Payment row (MakeMyTrip took the money), so this gate used to
        # refuse every OTA guest at check-in.
        # v5i: a complimentary stay ('all' = everything free, 'room' = room free, extras billed
        # later) has nothing to collect at check-in, so — like a prepaid channel booking — it
        # is not asked for money. The owner's OTP already approved the comp itself.
        is_comp = (getattr(booking, "comp_mode", "none") or "none") in ("all", "room")
        # v7g (owner): "for agent based check-in can be allowed without payment as they normally do
        # payment at check-out". The bill is still settled at check-out (balance gate unchanged).
        is_agent = bool(getattr(booking, "agent_id", None))
        if not is_comp and not is_agent and total_paid_including_prepaid(db, booking.booking_id) <= 0:
            raise HTTPException(status_code=409,
                                detail="No payment recorded for this booking — record a desk payment first")

        # ---- validate the room assignments ----
        #
        # v6c (F-13): a SUBSET is allowed. This used to demand that the assignments cover every
        # booking item exactly once, so a three-room family whose second car was an hour behind
        # could not be checked in at all - the desk either made the guests who HAD arrived wait, or
        # cut cards for people who were not in the building. Each room is now its own stay.
        items = {i.booking_item_id: i for i in booking.booking_items}
        assigned_ids = [a.booking_item_id for a in data.assignments]
        if not assigned_ids:
            raise HTTPException(status_code=400, detail="Pick at least one room to check in")
        if len(assigned_ids) != len(set(assigned_ids)):
            raise HTTPException(status_code=400, detail="The same room was listed twice")
        unknown = [i for i in assigned_ids if i not in items]
        if unknown:
            raise HTTPException(status_code=400,
                                detail=f"Booking item(s) {unknown} are not on this booking")
        already = [items[i] for i in assigned_ids if items[i].checked_in_at]
        if already:
            raise HTTPException(
                status_code=409,
                detail="Already checked in: room(s) "
                       + ", ".join(str(i.room.room_number if i.room else i.booking_item_id)
                                   for i in already))
        all_room_ids = [rid for a in data.assignments for rid in a.room_ids]
        if len(all_room_ids) != len(set(all_room_ids)):
            raise HTTPException(status_code=400, detail="The same room was assigned twice")

        rooms_by_id = {}
        alt_sales = []          # v4b7: (item, room) pairs sold as the room's ALTERNATE type
        for a in data.assignments:
            item = items[a.booking_item_id]
            # v6g: FEWER rooms than the line was booked for is the normal case now - a family of
            # two rooms arriving in two cars checks in one room at a time, and at this property
            # every multi-room booking is a single line with a quantity (there is one room type).
            # Demanding all of them is what forced the desk to pick a room for a guest who had not
            # turned up, which then put that room on the registration slip with somebody else's
            # arrival time. Only MORE rooms than were booked is still an error.
            if len(a.room_ids) > (item.quantity or 1):
                raise HTTPException(
                    status_code=400,
                    detail=f"Booking item {a.booking_item_id} is {item.quantity} room(s), "
                           f"but {len(a.room_ids)} were assigned")
            if not a.room_ids:
                raise HTTPException(
                    status_code=400,
                    detail=f"Booking item {a.booking_item_id} was sent with no room")
            for rid in a.room_ids:
                room = db.query(Room).filter(Room.room_id == rid).with_for_update().first()
                if not room:
                    raise HTTPException(status_code=404, detail=f"Room id {rid} not found")
                if not room.is_active:
                    raise HTTPException(status_code=409,
                                        detail=f"Room {room.room_number} is out of service")
                if room.status != "vacant":
                    raise HTTPException(status_code=409,
                                        detail=f"Room {room.room_number} is not vacant (status: {room.status})")
                # v8y (owner, prod #1236 room 2: a viewing card cut 04:08 stayed out until 11:32 while the
                # guest checked in at 04:17): the viewing card comes back first
                from utils.housekeeping import active_viewing_card as _avc
                if room.lock_type != "key" and _avc(db, room.room_id) is not None:
                    raise HTTPException(
                        status_code=409,
                        detail=f"A viewing card for room {room.room_number} is still out - take it back and "
                               f"wipe it (Housekeeping -> Return viewing card), or record it lost, then check in.")
                if room.room_type_id != item.room_type_id:
                    # v4b7: a room may be sold as its configured ALTERNATE type — but only
                    # when the booked type has genuinely run out. See _assert_booked_type_sold_out.
                    if room.alt_room_type_id == item.room_type_id:
                        _assert_booked_type_sold_out(db, item, room)
                        alt_sales.append((item, room))
                    else:
                        raise HTTPException(status_code=409,
                                            detail=f"Room {room.room_number} is not a {item.room_type.name if item.room_type else 'matching'} room")
                held = db.query(BookingItem).join(Booking).filter(
                    BookingItem.room_id == rid,
                    BookingItem.checked_out_at.is_(None),   # v8z.8: this ROOM has not left
                    Booking.status == "checked_in",
                ).first()
                if held:
                    raise HTTPException(status_code=409,
                                        detail=f"Room {room.room_number} is already held by booking {held.booking_id}")
                # fail early on a number a card cannot encode. v6l: CARD rooms only - a key-lock
                # room never gets a card, and 3-digit key rooms are allowed at creation (F-02), so
                # this refused to check anyone into them.
                if room.lock_type != "key":
                    _room_code(room)
                rooms_by_id[rid] = room

        # ---- v4b7: ONE owner code for the whole check-in, not one per room ----
        # Every alt-type sale in this check-in is approved together. Three codes for a
        # three-room family is unusable, and staff would route around it — which is worse
        # than one approval that names all three.
        # Consumed AFTER all validation and BEFORE any mutation: consume_otp only flushes, so
        # a bad code costs nothing and a good one is spent only if the check-in commits.
        if (alt_sales and app_settings.get_fraud_config(db).get("alt_room_type_otp_required")
                and not getattr(booking, "alternate_approved", False)):   # v7g: approved at booking
            consume_otp(db, data.owner_otp_id, data.owner_otp_code, "room_assignment", user)

        # ---- assign rooms (split a multi-room line into one row per ARRIVING room) ----
        # v6g: k of the line's n rooms are arriving now. The line becomes k rows of one room each,
        # plus - when k < n - a REMAINDER row of (n - k) rooms with NO room_id, which is what keeps
        # the rest on Arrivals for the next car. Giving the absent rooms a room_id is the bug that
        # put room 29 on a slip with room 5's arrival time.
        #
        # Amounts are split n ways, not k ways: each arriving room takes one share and the
        # remainder keeps the rest, so the line still totals what the guest was quoted however many
        # times it is split. The last share absorbs the rounding, as the folio room lines do.
        _new_rows = []
        for a in data.assignments:
            item = items[a.booking_item_id]
            qty = item.quantity or 1
            k = len(a.room_ids)
            if qty == 1:
                item.room_id = a.room_ids[0]
            else:
                def _split(total, parts=qty):
                    total = float(total or 0)
                    per = round(total / parts, 2)
                    return [per] * (parts - 1) + [round(total - per * (parts - 1), 2)]
                bases, gsts = _split(item.base_amount), _split(item.gst_amount)
                discs, totals = _split(item.discount_amount), _split(item.total_amount)
                item.quantity = 1
                item.room_id = a.room_ids[0]
                item.base_amount, item.gst_amount = bases[0], gsts[0]
                item.discount_amount, item.total_amount = discs[0], totals[0]
                for n, rid in enumerate(a.room_ids[1:], start=1):
                    _row = BookingItem(
                        booking_id=booking.booking_id,
                        room_type_id=item.room_type_id,
                        room_id=rid,
                        quantity=1,
                        base_amount=bases[n], gst_amount=gsts[n],
                        discount_amount=discs[n], total_amount=totals[n],
                    )
                    db.add(_row)
                    _new_rows.append(_row)
                if k < qty:
                    # The rooms still to come: one row, no room, carrying the shares nobody has
                    # claimed yet. It is what Arrivals counts and what the second car checks in.
                    _rest = qty - k
                    db.add(BookingItem(
                        booking_id=booking.booking_id,
                        room_type_id=item.room_type_id,
                        room_id=None,
                        quantity=_rest,
                        base_amount=round(sum(bases[k:]), 2),
                        gst_amount=round(sum(gsts[k:]), 2),
                        discount_amount=round(sum(discs[k:]), 2),
                        total_amount=round(sum(totals[k:]), 2),
                        check_out=item.check_out or booking.check_out,
                    ))

        # v4b7: record which stays were sold as a room's ALTERNATE type. `room_type_id` is
        # left alone deliberately — it is what was booked and priced, and availability groups
        # on it. This column is what makes the practice reportable afterwards.
        #
        # v5n: match on the ROOM, after the split above. `alt_sales` captured the PARENT item, but a
        # quantity>1 item has by now become one row per room — so tagging the captured object marked
        # whichever room ended up on the parent row (usually a correctly-typed one) and left the
        # actual alternate room untagged. The owner's alternate-sale report named the wrong room.
        db.flush()
        _rows_by_room = {i.room_id: i for i in booking.booking_items if i.room_id}
        for _item, _room in alt_sales:
            target = _rows_by_room.get(_room.room_id, _item)
            target.sold_as_room_type_id = _room.room_type_id

        # ---- KYC (masked; the raw ID number is never stored) ----
        # ID types are an admin-editable list (v3 item 2). Every occupant's type is checked,
        # not just the lead's — a companion row is a government ID record too.
        # v6g: the lead is identified ONCE per stay. A family or an agent group arriving in two
        # cars used to be asked for the lead's ID again on the second visit - and the owner's own
        # test shows what that costs: the same person filed twice as "****1234" and "****1243",
        # one digit transposed, with the second room left without a phone. If the booking already
        # has an identified lead, this call may omit the ID and inherit it.
        # ⚠️ v6h.2: "on file" means IDENTIFIED ON THIS STAY - an earlier car of THIS booking
        # arrived and its ID was captured. It does NOT mean `booking.guest.id_number_masked`,
        # which is the GUEST PROFILE and survives from stay to stay: v6g read that, so a
        # returning guest (the owner's "aksh", 15 previous stays) looked already-identified on a
        # brand-new booking. The desk then hid the ID card saying "nothing more is needed", the
        # count gate below was satisfied by the profile, and the SCANS gate - which correctly
        # looks for this stay's scans - refused with "1 needed, 0 with both scans on file". A
        # dead end with no control on screen that could clear it. Read from booking_guests,
        # which is per stay, and read it BEFORE the roster rebuild deletes those rows.
        _prior_leads = db.query(BookingGuest).filter(
            BookingGuest.booking_id == booking.booking_id,
            BookingGuest.is_primary.is_(True)).all()
        _on_file = any(g.id_number_masked for g in _prior_leads)
        _lead_scans_on_file = any(g.id_scan_ref and g.id_scan_back_ref for g in _prior_leads)
        if data.id_number:
            lead_id_type = validate_category(db, "id_type", data.id_type) if data.id_type \
                else booking.guest.id_type
            booking.guest.id_type = lead_id_type
            booking.guest.id_number_masked = "****" + data.id_number[-4:]
        elif _on_file:
            lead_id_type = booking.guest.id_type
        else:
            raise HTTPException(
                status_code=400,
                detail="Capture the lead guest's ID before check-in.")

        # Per-occupant KYC roster (FE-3): rebuild booking_guests (lead + companions). The desk sends
        # the full roster in `additional_guests` (each row incl. the primary); an empty list keeps the
        # old single-guest behaviour. ID numbers masked here; scans were uploaded encrypted beforehand.
        # v6f: wipe only what this call is replacing. Rebuilding the whole roster was right when
        # check-in was all-or-nothing; since v6c made it partial, checking in the second car
        # DELETED the first car's guest records — gone from the slip, the guests list, the
        # per-room portal link and the ID-scan archive a police query is answered from, with no
        # warning. A first check-in (nobody in yet) still rebuilds the lot, exactly as before.
        _already_in = [i for i in booking.booking_items if i.checked_in_at and i.room_id]
        _q = db.query(BookingGuest).filter(BookingGuest.booking_id == booking.booking_id)
        if _already_in:
            _arriving = [rid for a in data.assignments for rid in a.room_ids]
            _q = _q.filter(BookingGuest.room_id.in_(_arriving or [0]))
        _q.delete(synchronize_session=False)
        roster = list(data.additional_guests or [])

        # ---- v5n: HOW MANY guests must be identified is a property policy, not a constant ----
        # `checkin_id_scope`:
        #   lead       — the guest the booking is in, nobody else;
        #   per_room    — one responsible guest for EACH room being assigned (the default here:
        #                 a three-room group hands over three IDs, one per room key);
        #   all_adults  — one per adult the booking was made for (the pre-v5n rule).
        # Everyone beyond the required count is optional: name only, no ID, no scan — which is what
        # makes a 2 a.m. family of six checkable-in at the speed the desk actually works.
        # `per_room` deliberately ignores booking.adults: the website collects ONE occupancy number
        # per booking, so a three-room reservation routinely arrives saying adults = 1.
        fd_cfg = app_settings.get_frontdesk_config(db)
        id_scope = fd_cfg["id_scope"]
        # v6f: a travel agent arriving with thirty rooms cannot produce thirty IDs at the counter.
        # The agent is the hotel's counterparty and the group leader is who it holds responsible,
        # so an agent booking needs the lead guest's ID, name and phone — all three mandatory —
        # and nothing else. Resolved HERE, as the one variable every gate below reads, so the
        # per-room ID, per-room phone, count and scan gates all fall through together.
        agent_booking = bool(booking.agent_id) or (booking.booking_source or "") == "agent"
        if fd_cfg.get("agent_lead_id_only", True) and agent_booking:
            id_scope = "lead"
        scans_required = fd_cfg["scans_required"]
        room_ids_being_assigned = list(rooms_by_id.keys())
        if id_scope == "per_room":
            required_ids = len(room_ids_being_assigned)
        elif id_scope == "all_adults":
            required_ids = int(booking.adults or 1)
        else:
            required_ids = 1

        identified = [g for g in roster if not g.is_minor and g.id_number]
        # An empty roster still means exactly one identified guest: either the lead's ID arrived on
        # this request, or (v6g) it was already on file from the car that arrived earlier - the
        # block above raises if neither is true, so by here the lead is always identified.
        #
        # v6h: ...but the desk does NOT send an empty roster. It always names the lead, and on the
        # second car it has no ID number to put in that row - the whole point is that it is not
        # asking for one again. So `len(identified)` scored the stay 0, and the count gate below
        # refused with "Capture the lead guest's ID" the moment the wizard stopped asking for it.
        # That is what the owner saw: a box saying the lead was on file, above a screen still
        # demanding his ID. The lead is identified for this STAY; credit him once, against the row
        # that names him, wherever that row is.
        _lead_identified = bool(data.id_number) or _on_file
        _lead_row = next((g for g in roster
                          if g.is_primary and not g.is_minor and not g.id_number), None)
        # ⚠️ v6h.4: ONLY under `lead` scope. That is the whole premise of the credit - the group
        # leader's ID covers the group, which is what a travel-agent booking resolves to and what
        # v6g built this for. Under `per_room` (this property's setting) and `all_adults` every
        # room must produce its OWN identified guest, so a lead identified for an earlier room
        # must not satisfy a later one. v6h credited him whatever the scope, which let the second
        # room of a WALK-IN or OTA booking check in with nobody identified for it at all - the
        # opposite of the rule, and invisible because it silently succeeded.
        _credit_lead = (id_scope == "lead" and bool(roster)
                        and _lead_identified and _lead_row is not None)
        identified_count = (len(identified) + (1 if _credit_lead else 0)) if roster else 1

        # With `per_room` the IDs must be spread ACROSS the rooms, and naming the rooms still short of
        # one is the only message the desk can act on — so this runs BEFORE the bare count check
        # (which for per_room would only be able to say "1 of 3"). Three IDs all filed against room
        # 301 satisfies a count while leaving two rooms with nobody accountable for them.
        if id_scope == "per_room" and roster:
            rooms_with_id = {g.room_id for g in identified if g.room_id}
            if _credit_lead and _lead_row.room_id:
                rooms_with_id.add(_lead_row.room_id)   # v6h: his ID is on file, for this room
            missing = [rid for rid in room_ids_being_assigned if rid not in rooms_with_id]
            if missing:
                labels = ", ".join(sorted(rooms_by_id[rid].room_number for rid in missing))
                raise HTTPException(
                    status_code=400,
                    detail=f"No guest ID captured for room(s) {labels} — each room needs one "
                           f"identified guest.")

        # ---- v5r: the guest's OWN number, and one per room -------------------------------------
        # Two rules the owner asked for, both about the same failure: a stay whose only contact number
        # belongs to somebody else.
        #
        #   (a) An OTA booking arrives carrying the CHANNEL's number — either the synthetic placeholder
        #       stamped from the booking id (Go-MMT and friends mask the guest entirely) or the OTA's own
        #       call centre, scraped out of the voucher body. Every WhatsApp the PMS sends would go
        #       there, and because guests are matched on phone, two OTA guests on one number merge into
        #       a single profile — one blacklist then blocks them all.
        #   (b) On a multi-room booking each room needs its own reachable number. The booking's number
        #       counts for at most ONE room: "all three rooms are on the payer's mobile" leaves two
        #       rooms with no way to be told their food is coming.
        from utils import phone as _ph

        is_ota_booking = ota_service.is_ota_source(booking.booking_source, db)
        lead_phone = (data.phone or "").strip()
        stored_phone = (booking.guest.phone if booking.guest else None)

        def _refuse_channel_number(value, where):
            """Common checks for any number offered as a guest contact."""
            if _ph.is_blocked(db, value):
                raise HTTPException(
                    status_code=400,
                    detail=f"{where} is on the blocked list (an OTA / call-centre number) — "
                           f"ask the guest for their own mobile.")
            if not _ph.is_valid_mobile(value):
                raise HTTPException(
                    status_code=400,
                    detail=f"{where} ({_ph.describe(value)}) is not a mobile number — "
                           f"enter a 10-digit mobile.")

        if is_ota_booking:
            # The desk must replace what the channel sent; nothing else identifies the guest.
            if not lead_phone:
                raise HTTPException(
                    status_code=400,
                    detail="This booking came from an OTA, which hides the guest's number — "
                           "capture the guest's own mobile before checking in.")
            # Order matters: the blocked list and the plain "that is not a mobile" reasons are more
            # specific than "that is a placeholder", and `is_ota_placeholder` would otherwise swallow
            # both (it treats anything that is not a valid mobile as a placeholder). The desk being told
            # the actual reason is the difference between fixing it and arguing with the screen.
            if _ph.is_blocked(db, lead_phone):
                raise HTTPException(
                    status_code=400,
                    detail="That number is on the blocked list (an OTA / call-centre number) — "
                           "ask the guest for their own mobile.")
            if booking.ota_booking_id and _ph.same_number(
                    lead_phone, _ph.ota_placeholder(booking.ota_booking_id)):
                raise HTTPException(
                    status_code=400,
                    detail="That is the placeholder the OTA booking id generated, not a phone number — "
                           "ask the guest for their own mobile.")
            # v8e: ...unless the voucher printed it as the GUEST's own number. Yatra does; the desk
            # refused the correct number and staff changed a digit to get past it (prod #741).
            if stored_phone and _ph.same_number(lead_phone, stored_phone) and not any(
                    _ph.same_number(lead_phone, p)
                    for p in voucher_guest_phones(db, [booking.booking_id]).values()):
                raise HTTPException(
                    status_code=400,
                    detail="That is the number the OTA sent with the booking, which reaches the channel "
                           "and not the guest — capture the guest's own mobile.")
            _refuse_channel_number(lead_phone, "The guest phone")
        elif lead_phone:
            _refuse_channel_number(lead_phone, "The guest phone")

        # Per-room numbers. Enforced whenever the roster is room-mapped (i.e. the `per_room` rule, which
        # is what makes "one responsible guest per room" meaningful) and there is more than one room.
        if id_scope == "per_room" and roster and len(room_ids_being_assigned) > 1:
            effective_lead = lead_phone or stored_phone
            seen: dict[str, int] = {}          # normalised number -> the room that first used it
            missing_phone = []
            for rid in room_ids_being_assigned:
                row = next((g for g in identified if g.room_id == rid and (g.phone or "").strip()), None)
                if row is None:
                    missing_phone.append(rid)
                    continue
                _refuse_channel_number(row.phone, f"Room {rooms_by_id[rid].room_number}'s phone")
                key = _ph.normalize(row.phone)
                if key in seen:
                    both = ", ".join(sorted({rooms_by_id[seen[key]].room_number,
                                             rooms_by_id[rid].room_number}))
                    raise HTTPException(
                        status_code=400,
                        detail=f"Rooms {both} were given the same number — each room needs its own "
                               f"contact so the right guest can be reached.")
                seen[key] = rid
            if missing_phone:
                labels = ", ".join(sorted(rooms_by_id[rid].room_number for rid in missing_phone))
                raise HTTPException(
                    status_code=400,
                    detail=f"No phone captured for room(s) {labels} — on a {len(room_ids_being_assigned)}-room "
                           f"booking each room needs its own contact number.")
            # The booking's own number may stand in for exactly one room.
            if effective_lead:
                lead_key = _ph.normalize(effective_lead)
                on_lead = [rid for key, rid in seen.items() if key == lead_key]
                if len(on_lead) > 1:
                    raise HTTPException(
                        status_code=400,
                        detail="The booking's own number can cover only one room — the other rooms need "
                               "their own guests' numbers.")

        if identified_count < required_ids:
            if id_scope == "per_room":
                detail = (f"This booking is {required_ids} room(s) — capture one guest's ID per room "
                          f"(only {identified_count} on file).")
            elif id_scope == "all_adults":
                detail = (f"This booking is for {booking.adults} adult(s) — capture an ID for every adult "
                          f"(only {identified_count} on file). Children can be added without an ID.")
            else:
                detail = "Capture the lead guest's ID before check-in."
            raise HTTPException(status_code=400, detail=detail)

        # The scanned document must be on file for whoever had to show an ID (the number alone is not
        # a record). Guests who were never required to identify themselves are not asked for scans.
        if roster and scans_required and fd_cfg.get("scans_scope", "all") == "lead":
            # v6m: the owner's "scans for the lead guest only" - every room still names and
            # identifies its guest per the ID rule above, but only the lead's document is scanned.
            _lead = next((g for g in identified if getattr(g, "is_primary", False)), None)
            # A later car of the same booking: the lead's scans from the first arrival count.
            if not (_lead_scans_on_file
                    or (_lead is not None and _lead.id_scan_ref and _lead.id_scan_back_ref)):
                raise HTTPException(
                    status_code=400,
                    detail="Scan the front AND back of the LEAD guest's ID — go back to the Guest ID "
                           "step and scan it there.")
        elif roster and scans_required:
            with_scans = sum(1 for g in identified if g.id_scan_ref and g.id_scan_back_ref)
            # v6h: the second gate behind the same door. A lead whose ID is on file has his scans
            # in the archive too - re-scanning the same passport for the same stay is exactly the
            # duplicate record v6g set out to stop.
            if _credit_lead and _lead_scans_on_file:
                with_scans += 1
            if with_scans < required_ids:
                raise HTTPException(
                    status_code=400,
                    detail=f"Scan the front AND back of the ID for every guest who must show one — "
                           f"{required_ids} needed, {with_scans} with both scans on file. "
                           f"Go back to the Guest ID step and scan them there.")

        # Every scan ref must belong to THIS booking, and no two occupants may share one.
        # The refs come back to us on this payload, and nothing tied them to the booking they were
        # uploaded against: putting one guest's ref on the whole roster made three occupants read
        # "ID on file" from a single scan, and made every later `id.view` audit the wrong guest.
        # Both are integrity holes in the KYC record, which is the point of collecting it at all.
        seen_refs: dict[str, str] = {}
        for g in roster:
            for ref in (g.id_scan_ref, g.id_scan_back_ref):
                if not ref:
                    continue
                if not secure_id_store.ref_belongs_to(ref, booking.booking_id):
                    raise HTTPException(
                        status_code=400,
                        detail=f"The ID scan attached to {g.name or 'this guest'} was not uploaded "
                               f"for this booking. Scan the ID again from this check-in.")
                if ref in seen_refs:
                    raise HTTPException(
                        status_code=400,
                        detail=f"The same ID scan is attached to {seen_refs[ref]} and "
                               f"{g.name or 'another guest'}. Every occupant needs their own ID.")
                seen_refs[ref] = g.name or "another guest"

        if roster:
            for g in roster:
                # v5n: room_id ties the occupant to the room they are actually in (a booking can be
                # several rooms), and phone is that room's own contact for its portal link. A room id
                # the desk did not just assign is dropped rather than trusted.
                g_room = g.room_id if g.room_id in rooms_by_id else None
                db.add(BookingGuest(
                    booking_id=booking.booking_id,
                    name=(g.name or "").strip() or booking.display_guest_name,
                    id_type=validate_category(db, "id_type", g.id_type) if g.id_type else None,
                    id_number_masked=("****" + g.id_number[-4:]) if g.id_number else None,
                    id_scan_ref=g.id_scan_ref,
                    id_scan_mime=g.id_scan_mime,
                    id_scan_back_ref=g.id_scan_back_ref,
                    id_scan_back_mime=g.id_scan_back_mime,
                    is_primary=g.is_primary,
                    is_minor=g.is_minor,
                    room_id=g_room,
                    phone=(g.phone or "").strip() or None,
                ))
        else:
            # v6f: ONE ROW PER ROOM, all carrying the lead. The owner's rule for an agent group is
            # "one ID and phone, maintained for all rooms" — so room 214 still answers "who is in
            # here and who do we call", with the group leader. A single row left every room but
            # the first with nobody named against it.
            _lead_rooms = list(rooms_by_id) or [None]
            for _n, _rid in enumerate(_lead_rooms):
                db.add(BookingGuest(
                    booking_id=booking.booking_id,
                    name=booking.display_guest_name,
                    id_type=lead_id_type,
                    id_number_masked=booking.guest.id_number_masked,
                    phone=(booking.guest.phone if booking.guest else None),
                    is_primary=(_n == 0),
                    room_id=_rid,
                ))

        # OTA bookings arrive with a masked/placeholder phone and no email — capture the real
        # contact the desk collected at arrival, onto the guest record.
        if booking.guest is not None:
            if data.phone and data.phone.strip():
                booking.guest.phone = data.phone.strip()
            if data.email:
                booking.guest.email = str(data.email).strip()

        # F-07: the guest's address, for the police register. The register reads
        # `guest_profiles.address` (routers/compliance.py), which only the CRM screen ever wrote, so
        # a walk-in - most of the register - filed a dash. Taken from the check-in request, or from
        # whichever KYC row is the primary guest. Best-effort: a check-in must not fail over it.
        _addr = (data.address or "").strip() or next(
            ((g.address or "").strip() for g in (data.additional_guests or [])
             if g.is_primary and getattr(g, "address", None)), "")
        if _addr:
            try:
                from models import GuestProfile
                prof = db.query(GuestProfile).filter(
                    GuestProfile.guest_id == booking.guest_id).first()
                if prof is None:
                    prof = GuestProfile(guest_id=booking.guest_id)
                    db.add(prof)
                prof.address = _addr[:300]
            except Exception as e:                      # pragma: no cover - defensive
                logger.warning(f"could not store guest address at check-in: {e}")

        # v6c: the ARRIVAL is recorded on the rooms that actually arrived, and the booking's own
        # fields are then derived from them. Only the items in this request are touched, so the rest
        # of the family stays on Arrivals until their car turns up.
        # v5m: `stay_start` is the 24h clock anchor per the arrival rules (the expected time for an
        # early or badly-late guest, the actual moment otherwise). OTA stays ignore it (12 -> 12).
        _arrived_now = [items[a.booking_item_id] for a in data.assignments
                        if a.booking_item_id in items]
        if arrival.get("shift_stay") and arrival["days_early"] >= 1:
            # v8u: a website guest a day early keeps the nights they booked, from tonight. The WHOLE
            # stay moves (every room, arrived or not): the booked nights and the amount paid are the
            # same, only the dates slide, so the folio below posts the same total on the new dates
            # and tonight is occupied in availability while the last booked night is freed.
            # The party's expected arrival becomes now, so a room of the same booking arriving at
            # the originally booked time is a late arrival counted from now - same checkout as the
            # rest of the party.
            _shift = timedelta(days=arrival["days_early"])
            db.flush()
            if not booking.original_check_in:
                booking.original_check_in = booking.check_in
            booking.check_in = booking.check_in - _shift
            booking.check_out = booking.check_out - _shift
            for _it in db.query(BookingItem).filter(BookingItem.booking_id == booking.booking_id).all():
                if _it.check_out:
                    _it.check_out = _it.check_out - _shift
                if _it.original_check_out:
                    _it.original_check_out = _it.original_check_out - _shift
                if _it.expected_arrival_at and not _it.checked_in_at:
                    _it.expected_arrival_at = now
            booking.expected_arrival_at = now
        # v6g: the rows the split just created, taken from the split itself. This used to re-read
        # `booking.booking_items` and filter on `room_id` - a relationship already loaded, which
        # does NOT contain a row just db.add-ed, so the split rows escaped being stamped by
        # accident. That accident was holding the feature together; the remainder row now has no
        # room_id by design, and the arriving rows are stamped because we know which they are.
        for item in {id(x): x for x in (_arrived_now + _new_rows)}.values():
            item.checked_in_at = now
            item.stay_started_at = arrival["stay_start"]
            if not item.expected_arrival_at:
                item.expected_arrival_at = arrival["expected_at"]
            if not item.check_out:
                item.check_out = booking.check_out
            if not item.original_check_out:
                item.original_check_out = item.check_out

        booking.checked_in_at = booking.checked_in_at or now
        booking.stay_started_at = booking.stay_started_at or arrival["stay_start"]
        if not getattr(booking, "expected_arrival_at", None):
            booking.expected_arrival_at = arrival["expected_at"]
        sync_booking_from_items(booking)      # status, check_out, checked_in/out_at
        for room in rooms_by_id.values():
            room.status = "occupied"
            room.status_changed_at = datetime.utcnow()  # prompt 11: cleaning-too-long detection
            # v6m.8: the housekeeping board reads this row, which stayed "inspected" after check-in
            # (room shift has always set it; check-in never did).
            set_hk_status(db, room.room_id, "occupied", user=user)
        db.commit()

        # FE-10: raise a "turn on AC" maintenance ticket for each assigned AC-type room.
        # Best-effort — never blocks a check-in. Idempotent per booking+room.
        try:
            from routers.maintenance import raise_ac_on_ticket
            ac_type_ids = {rt_id for rt_id in (r.room_type_id for r in rooms_by_id.values())
                           if db.query(RoomType).filter(RoomType.room_type_id == rt_id,
                                                        RoomType.is_ac == True).first()}  # noqa: E712
            for room in rooms_by_id.values():
                if room.room_type_id in ac_type_ids:
                    raise_ac_on_ticket(db, booking.booking_id, room)
            db.commit()
        except Exception as e:
            logger.error(f"AC-on ticket at check-in failed for booking {booking.booking_id}: {e}")
            db.rollback()

        # Folio (idempotent; posts room charges + advance payment credits, own commit).
        open_folio(FolioOpenRequest(booking_id=booking.booking_id), db, user)
        folio = folio_resolver.primary_folio(db, booking)

        # ---- v5m/v5n: early / late arrival — fee or extra night PER ROOM, one event per room ----
        # v5n: a fee is a room's fee, not a booking's. Only the rooms whose guests actually arrived
        # early are charged (the desk ticks them), each line carries its OWN room type's GST slab, and
        # each room gets its own stay_event — so the arrival-exceptions report names the room and
        # voiding one room's fee leaves the others standing.
        arrival_charge_id = None
        if folio and arrival["kind"] in ("early", "late"):
            try:
                exp = arrival["expected_at"]
                # Re-resolve AFTER the split: every charged room now has its own booking-item row, so
                # each fee line can carry that room's id and its own room type's GST slab.
                selection = _fee_selection(db, booking, _early_ids)
                charged_items = [item for item, _rid in selection]
                sel_rooms = [rooms_by_id.get(rid) if rid else None for _item, rid in selection]
                basis = "override" if fee_changed else arrival["basis"]
                events: list[tuple] = []          # (room, charge_id, amount)

                if arrival["kind"] == "early" and arrival["extra_nights"] >= 1:
                    # Whole extra night(s) for the rooms that came early: priced through the rate
                    # engine (spread to the applied amount when the desk changed it; nothing posted
                    # for a comp stay). The booking's check-in only moves back when EVERY room came
                    # early — otherwise the booked dates stand and the early night is an explicit
                    # line, because the other rooms genuinely were not occupied that night.
                    d_from = booking.check_in - timedelta(days=arrival["extra_nights"])
                    room_posting.assert_nights_identifiable(db, folio.id)
                    posted = room_posting.post_room_nights(
                        db, booking, folio, d_from, booking.check_in, user=user,
                        posting_reason="early", price_mode=room_posting.PRICE_QUOTE,
                        override_total=fee_applied if fee_changed else None, recompute=False,
                        only_items=sorted({i.booking_item_id for i in charged_items}))
                    if posted["posted"]:
                        arrival_charge_id = posted["posted"][0]
                        for c in db.query(FolioCharge).filter(FolioCharge.id.in_(posted["posted"])).all():
                            room = rooms_by_id.get(
                                next((rid for item, rid in selection
                                      if item.booking_item_id == c.booking_item_id), None))
                            c.description = f"Early check-in — {c.description}"
                            c.room_id = room.room_id if room else None
                            events.append((room, c.id, float(c.amount or 0)))
                    if not booking.original_check_in:
                        booking.original_check_in = booking.check_in
                    if len(selection) == sum(max(1, int(i.quantity or 1))
                                             for i in booking.booking_items):
                        booking.check_in = d_from
                elif arrival["kind"] == "early" and fee_applied > 0:
                    # Split the applied fee across the charged rooms, the last room absorbing the
                    # rounding remainder — the same paisa-exact rule the folio uses everywhere else.
                    # v6l: an ac_split rule prices each room at its own AC / non-AC rate and GST slab.
                    lines = _fee_lines(db, arrival["rule"], selection, fee_applied, basis)
                    for (item, _rid), room, (amount, line_gst) in zip(selection, sel_rooms, lines):
                        label = f" — Room {room.room_number}" if room else ""
                        # v6e: the fee goes on the ROOM's bill when the stay bills per room.
                        # It was already charged per room (v5n); this is where it lands.
                        _fee_folio = folio_resolver.folio_for_item(db, booking, item) or folio
                        charge = FolioCharge(
                            folio_id=_fee_folio.id, type="room",
                            description=(f"Early check-in fee{label} — "
                                         f"{_fmt_dev(arrival['deviation_minutes'])} before {exp:%H:%M}"),
                            qty=1, unit_price=amount, amount=amount,
                            gst_percent=(line_gst if line_gst is not None
                                         else _item_gst_percent(db, item)),
                            posted_by=_resolve_user_id(db, user), charge_date=today,
                            posting_reason="early", room_id=room.room_id if room else None)
                        db.add(charge)
                        db.flush()
                        arrival_charge_id = arrival_charge_id or charge.id
                        events.append((room, charge.id, amount))

                rule_snapshot = arrival_rules.rule_snapshot(
                    {**(arrival["rule"] or {}), "quoted": fee_quoted,
                     "shift_stay": bool(arrival.get("shift_stay")),
                     "days_moved": arrival["days_early"] if arrival.get("shift_stay") else 0,
                     "reason": data.arrival_fee_reason,
                     "rooms_charged": arrival.get("rooms_charged"),
                     "total_rooms": arrival.get("total_rooms"),
                     "stay_start": arrival["stay_start"].isoformat()})
                kind = "early_checkin" if arrival["kind"] == "early" else "late_arrival"
                uid = _resolve_user_id(db, user)
                if not events:
                    # Free / exempt / late arrival: no money, but the deviation is still the record.
                    events = [(next((r for r in sel_rooms if r), None), None, 0.0)]
                for room, charge_id, amount in events:
                    db.add(StayEvent(
                        booking_id=booking.booking_id, kind=kind,
                        room_id=room.room_id if room else None,
                        expected_at=exp, actual_at=now,
                        deviation_minutes=arrival["deviation_minutes"],
                        charge_amount=amount if arrival["kind"] == "early" else 0,
                        # A late arrival is never charged, so its basis is simply "free".
                        charge_basis=basis if arrival["kind"] == "early" else "free",
                        rule_json=rule_snapshot,
                        approval=arrival_approval,
                        approved_by=uid if arrival_approval != "none" else None,
                        folio_charge_id=charge_id,
                        created_by=uid))
                recompute_stay(db, booking)   # v6e: every bill on the stay
                db.commit()
            except HTTPException:
                raise
            except Exception as e:
                logger.error(f"arrival fee posting failed for booking {booking.booking_id}: {e}", exc_info=True)
                db.rollback()

        # Corporate bill-to (prompt 18 slice 7): the booking was flagged for a company, so route
        # the freshly-posted ROOM lines to it now. `bill_to='company'` routes everything the desk
        # posts later too (via the folio screen); `split` routes only the room, leaving the guest
        # to settle incidentals. Best-effort: a credit problem must not block a check-in — the
        # desk sees the unrouted folio and can resolve it with an admin.
        company_routing = None
        if folio and booking.company_id and (booking.bill_to or "guest") != "guest":
            try:
                company = company_service.get_company(db, booking.company_id, active_only=True)
                if company:
                    room_ids = None
                    if booking.bill_to == "split":
                        room_ids = [c.id for c in company_service.routable_charges(db, folio.id)
                                    if c.type == "room"]
                    folio.company_id = company.id
                    company_routing = company_service.route_charges(
                        db, folio, company, charge_ids=room_ids)
                    recompute_stay(db, booking)   # v6e: every bill on the stay
                    db.commit()
                    company_routing["company_name"] = company.name
                    company_routing["credit"] = company_service.check_credit(db, company)
            except Exception as e:
                logger.error(f"company routing failed at check-in for booking "
                             f"{booking.booking_id}: {e}", exc_info=True)
                db.rollback()
                company_routing = None

        write_audit(db, user, "reception.checkin", "booking", booking.booking_id,
                    after={"rooms": [r.room_number for r in rooms_by_id.values()],
                           "id_type": lead_id_type,
                           "lead_id_source": ("captured" if data.id_number else "already on file"),
                           "id_number_masked": booking.guest.id_number_masked,
                           "paid_total": total_paid(db, booking.booking_id),
                           "company_routing": company_routing,
                           # v4b7: which rooms went out as their alternate type, and under
                           # which approval. This is the record the owner reviews later.
                           "alt_type_sales": [
                               {"room_number": _r.room_number,
                                "booked_type_id": _i.room_type_id,
                                "sold_as_type_id": _r.room_type_id}
                               for _i, _r in alt_sales],
                           "alt_type_otp_id": data.owner_otp_id if alt_sales else None,
                           # v5m: how the arrival rules were applied (the report reads stay_events).
                           "kyc": {"id_scope": id_scope, "required_ids": required_ids,
                                   "identified": identified_count, "scans_required": scans_required,
                                   "lead_inherited": bool(_credit_lead and not data.id_number)},
                           "arrival": {"kind": arrival["kind"], "deviation_minutes": arrival["deviation_minutes"],
                                       "quoted": fee_quoted, "applied": fee_applied,
                                       "basis": arrival["basis"], "approval": arrival_approval,
                                       "reason": data.arrival_fee_reason,
                                       "stay_start": arrival["stay_start"].isoformat()},
                           "client_ref": data.client_ref},
                    client="desktop", commit=True)

        # Best-effort WhatsApp welcome / room-ready (prompt 15).
        _room_nums = ", ".join(r.room_number for r in rooms_by_id.values())
        _wa_notify(db, "wa_room_ready_enabled", booking.guest, "room_ready",
                   {"guest_name": booking.display_guest_name, "room_label": _room_nums},
                   booking_id=booking.booking_id, client_ref=f"room_ready:{booking.booking_id}")

        # Auto-send the in-room portal link to the guest on check-in (self-service: room service,
        # wifi, checkout…). Gated by wa_portal_link_enabled so the owner can switch it off for cost.
        # Best-effort — a portal/WhatsApp failure must never break the check-in.
        try:
            if booking.guest and booking.guest.phone \
                    and app_settings.get_whatsapp_config(db).get("portal_link_enabled", True):
                from routers.portal import _get_or_create_session, _portal_url, _room_number
                from utils import whatsapp_service as _wa
                # v5n: one message to the number the booking was made with, naming every room it
                # covers. Each room has its OWN portal session and QR card (printed at the desk from
                # the Portal QR overlay) — WhatsApp can only reach a phone, and a group books on one.
                _sess = _get_or_create_session(db, booking, user)
                _wa.send_template(
                    db, booking.guest.phone, "portal_link",
                    {"guest_name": booking.display_guest_name or "Guest",
                     "room_number": (_room_nums or _room_number(db, _sess.room_id) or "-"),
                     "link": _portal_url(_sess.token)},
                    guest_id=booking.guest_id, booking_id=booking.booking_id,
                    client_ref=f"portal_link:{_sess.token}", respect_optout=False)
                db.commit()
        except Exception as e:
            logger.warning(f"check-in portal link auto-send failed for booking {booking.booking_id}: {e}")
            try:
                db.rollback()
            except Exception:
                pass

        # v6m.13 (owner, item 4): money paid BEFORE arrival (OTA / agent / website) gets its
        # receipt now, dated this moment. Idempotent; best-effort.
        _prepaid = None
        try:
            from services.prepaid_receipts import issue_prepaid_receipt, prepaid_receipt_summary
            _prepaid = prepaid_receipt_summary(
                issue_prepaid_receipt(db, booking, _resolve_user_id(db, user)))
        except Exception as e:
            logger.warning(f"prepaid receipt for booking {booking.booking_id} failed: {e}")
            try:
                db.rollback()
            except Exception:
                pass

        # v7t (owner): a website stay - the advance receipt raised the day they paid goes to the guest now
        _advance = []
        try:
            from services.prepaid_receipts import send_website_advance_receipts
            _advance = send_website_advance_receipts(db, booking)
        except Exception as e:
            logger.warning(f"website advance receipts for booking {booking.booking_id} failed: {e}")
            try:
                db.rollback()
            except Exception:
                pass

        db.refresh(booking)
        resp = _checkin_response(db, booking, folio, already=False)
        resp["prepaid_receipt"] = _prepaid
        resp["advance_receipts"] = _advance
        resp["vip"] = checkin_gate["vip"]
        resp["blacklist_warning"] = (checkin_gate["reason"] or "Guest is on the watchlist") \
            if checkin_gate["blacklist"] else None
        resp["company_routing"] = company_routing
        resp["arrival"] = _arrival_public(arrival)
        resp["folio_balance"] = float(folio.balance or 0) if folio else None
        return resp
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        logger.error(f"check_in failed: {e}", exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="Check-in failed")


def _release_never_arrived(db: Session, booking: Booking, folios: list, user) -> list:
    """v8e: the last room in the building is leaving and other rooms of the booking never came.

    Only once their first night has passed (check-in date before today) - until then the rest of
    the party may still turn up and the booking stays open for them. Each never-arrived line is
    closed with a departure stamp and no arrival, so the booking can complete and its bill settle;
    the room nights a GROUP bill posted for it at the first check-in are reversed, and so is a
    desk discount of exactly that amount (the workaround used on #732 before this existed).
    Per-room bills are left alone: their money was never pooled. Returns what was released."""
    lines = [i for i in booking.booking_items if i.checked_in_at is None and i.checked_out_at is None]
    if not lines or booking.check_in >= clock.business_today() or folio_resolver.is_per_room(booking):
        return []
    ids = {i.booking_item_id for i in lines}
    fids = [f.id for f in folios]
    voided = 0.0
    # v8z.11: an OTA stay is prepaid to the channel and billed in full (v7j, "amount won't be returned").
    # Reversing its missing rooms left a credit the desk has no way to return, so nobody could leave.
    if fids and not _is_ota_prepaid(db, booking):
        for c in db.query(FolioCharge).filter(FolioCharge.folio_id.in_(fids),
                                              FolioCharge.booking_item_id.in_(ids),
                                              FolioCharge.type == "room",
                                              FolioCharge.void.is_(False),
                                              FolioCharge.reversal_of_id.is_(None)).all():
            _void_charge_row(db, c, "Room never arrived - released at the last check-out", user)
            voided = round(voided + float(c.amount or 0), 2)
        if voided > 0:
            # v8z.4 (owner, prod #1746 room 58): the desk types discounts in whole rupees, so the
            # workaround for two never-arrived rooms worth Rs 6,930 was a Rs 6,929 discount. Exact
            # matching missed it, the nights were reversed AND the discount stayed, and checkout
            # refused with "Guest has overpaid Rs 6,930". Match within a rupee, exact first.
            _discounts = db.query(FolioCharge).filter(
                FolioCharge.folio_id.in_(fids), FolioCharge.type == "discount",
                FolioCharge.void.is_(False), FolioCharge.reversal_of_id.is_(None)).order_by(
                FolioCharge.id).all()
            _near = [x for x in _discounts if abs(float(x.amount or 0) + voided) <= 1.0]
            match = min(_near, key=lambda x: abs(float(x.amount or 0) + voided), default=None)
            if match is not None:
                _void_charge_row(db, match, "Discount for a room that never arrived - reversed with it", user)
    _ts = clock.now_utc()
    out = []
    for i in lines:
        i.checked_out_at = _ts
        out.append({"booking_item_id": i.booking_item_id,
                    "room_type": i.room_type.name if i.room_type else None,
                    "quantity": int(i.quantity or 1)})
    for f in folios:
        _recompute(db, f)
    db.flush()
    logger.info(f"checkout #{booking.booking_id}: released never-arrived lines {sorted(ids)}, "
                f"reversed Rs {voided:,.2f}")
    return out


@router.post("/checkout")
def check_out(data: CheckoutRequest, db: Session = Depends(get_db),
              user=Depends(require_reception_or_admin)):
    """Check a guest out: folio balance must be 0 (or an authorised override with a
    reason), folio -> settled, rooms -> cleaning, active cards -> checked_out. Idempotent."""
    try:
        booking = db.query(Booking).options(
            joinedload(Booking.booking_items),
        ).filter(Booking.booking_id == data.booking_id).first()
        if not booking:
            raise HTTPException(status_code=404, detail="Booking not found")

        # v6e: a stay can carry one bill per room. `folio` remains the stay's main bill - the
        # company transfer and the response quote it - while `_folios` is every bill on the stay.
        _folios = folio_resolver.folios_for_booking(db, booking.booking_id)
        folio = folio_resolver.primary_folio(db, booking)

        # v6c: `checked_out` now means EVERY room has gone, so it is still the right short-circuit -
        # but a booking that is `checked_in` with some rooms already departed must stay open for the
        # rest, which it does because the status only flips when the last one leaves.
        if booking.status == "checked_out":
            return _checkout_response(db, booking, folio, override=False, already=True)
        if booking.status != "checked_in":
            raise HTTPException(status_code=409,
                                detail=f"Cannot check out a '{booking.status}' booking")
        if not folio:
            raise HTTPException(status_code=409, detail="No folio for this booking — open it first")

        # Corporate bill-to (prompt 18 slice 7): move the company-routed balance onto the
        # company's city ledger FIRST, so the balance the guest must settle below is only ever
        # the guest's own. Idempotent — a repeated checkout will not double-post. No cash is
        # asserted here: the money moves by ledger entry, which is the anti-fraud invariant.
        company_transfer = None
        if folio.company_id:
            try:
                company_transfer = company_service.transfer_folio_to_company(db, folio, user=user)
                if company_transfer:
                    recompute_stay(db, booking)   # v6e: every bill on the stay
            except Exception as e:
                logger.error(f"company transfer failed for folio {folio.id}: {e}", exc_info=True)
                raise HTTPException(status_code=500,
                                    detail="Failed to transfer the company balance — checkout aborted")

        # v6c (F-15): WHICH rooms are leaving. Omitted means the whole stay, which is what a
        # single-room booking and every existing caller sends, so nothing changes for them.
        _in_house = [i for i in booking.booking_items if i.is_checked_in] or list(booking.booking_items)
        if data.room_ids:
            _wanted = set(int(r) for r in data.room_ids)
            leaving = [i for i in _in_house if i.room_id in _wanted]
            _unknown = _wanted - {i.room_id for i in leaving}
            if _unknown:
                raise HTTPException(
                    status_code=409,
                    detail=f"Room id(s) {sorted(_unknown)} are not in-house on this booking")
        else:
            leaving = list(_in_house)
        if not leaving:
            raise HTTPException(status_code=409, detail="No rooms on this booking are in-house")
        # v8e (owner, room 23 / #732): "partial" means a room IN THE HOTEL stays behind. It used to
        # count every line not yet checked out - including a room that never arrived - so the last
        # guest in the building was charged "their share" of a group bill and refused although the
        # bill was settled.
        _in_house_ids = {i.booking_item_id for i in booking.booking_items if i.is_checked_in}
        partial = bool(_in_house_ids - {i.booking_item_id for i in leaving})
        _released = []
        if not partial:
            _released = _release_never_arrived(db, booking, _folios, user)

        # The balance that must be clear. For a PARTIAL departure it is that room's own subtotal,
        # not the family's whole bill — asking the room going home on Tuesday to settle the rooms
        # staying until Friday would be absurd. `_room_subtotals` is the same arithmetic the folio
        # screen shows, so the desk and the gate can never disagree.
        # v6e: when each room has its own bill, "what must this room settle" is simply that
        # bill's balance - no apportioning, no subtotals, because the money was never pooled.
        # The subtotal arithmetic below is still what a GROUP-billed stay uses, where one bill
        # carries every room and the departing room's share has to be worked out.
        # v8z.10 (prod #1868): the gate reads each bill's STORED balance, so make it current first - a
        # night posted on a room's own bill by a path that recomputed only the main bill (the overstay
        # sweep did) must not let that room leave owing nothing.
        recompute_stay(db, booking)
        db.flush()
        _leaving_folios = [f for f in _folios
                           if f.booking_item_id in {i.booking_item_id for i in leaving}]
        if folio_resolver.is_per_room(booking) and _leaving_folios:
            balance = round(sum(float(f.balance or 0) for f in _leaving_folios), 2)
        elif partial:
            from routers.folio import _folio_detail
            _detail = _folio_detail(db, folio)
            _leaving_ids = {i.room_id for i in leaving}
            _subs = _detail.get("room_subtotals", [])
            balance = round(sum(r["balance"] for r in _subs if r["room_id"] in _leaving_ids), 2)
            # v8z.6 (owner, prod #1507 rooms 30+31): a website / desk advance for the whole stay sits
            # on the bill with no room, so a room leaving early "owed" its full night although the
            # bill was paid - and the desk, seeing a zero bill, offered no override. The stay's own
            # unused credit now covers the leaving room's share. It is never paid out here: a share
            # it more than covers is simply clear, and the rest stays on the bill for the last room.
            # Rooms that already left on this stay drew on the same credit: what they still show
            # as owed was covered by it, so only what is left over is available now.
            if balance > 0:
                _stay_credit = sum(r["balance"] for r in _subs if r["room_id"] is None and r["balance"] < 0)
                _gone_ids = {i.room_id for i in booking.booking_items
                             if i.room_id and i.checked_out_at is not None and i.room_id not in _leaving_ids}
                _used = sum(r["balance"] for r in _subs if r["room_id"] in _gone_ids and r["balance"] > 0)
                _available = min(0.0, _stay_credit + _used)
                balance = max(0.0, round(balance + _available, 2))
        else:
            balance = round(sum(float(f.balance or 0) for f in _folios), 2)
        override_used = False
        # v7s (owner): "pay later" - an agent booking's guest leaves the balance as a due
        pay_later = bool(getattr(data, "pay_later", False))
        if pay_later:
            if not booking.agent_id:
                raise HTTPException(status_code=409,
                                    detail="Pay later (due) is only for travel-agent bookings - settle the balance")
            if balance <= 0:
                raise HTTPException(status_code=409,
                                    detail="Nothing is owed on this bill - untick 'Pay later'")
            if partial and not folio_resolver.is_per_room(booking):
                raise HTTPException(status_code=409,
                                    detail="This stay has ONE bill for all rooms: choose 'Pay later' when the "
                                           "last room checks out (or settle this room's share now)")
        if balance != 0 and not pay_later:
            if not data.override:
                if balance < 0:
                    _why = ""
                    if _released and company_transfer is None:
                        # v8z.11 (prod #602: 7 rooms booked and paid, 5 came): taking the missing rooms off
                        # the bill is what makes the overpayment, and this refusal rolled it back - so the
                        # bill showed Rs 0, "return the excess" had nothing to return, and the guests could
                        # not leave. Keep the release: the bill then shows the credit that is being asked for.
                        _n = sum(x["quantity"] for x in _released)
                        _why = (f". {_n} room(s) of this booking never came and were taken off the bill. "
                                f"If the hotel keeps that money instead, post it on the bill as a charge")
                        db.commit()
                        write_audit(db, user, "reception.never_arrived_released", "booking", booking.booking_id,
                                    after={"released_never_arrived": _released, "overpaid": -balance},
                                    client="desktop", commit=True)
                    raise HTTPException(
                        status_code=409,
                        detail=f"Guest has overpaid ₹{-balance:,.2f} — return the excess before checkout{_why}")
                raise HTTPException(
                    status_code=409,
                    detail=f"Folio balance is ₹{balance:,.2f} — settle it before checkout (or use an admin override)")
            if not data.override_reason:
                raise HTTPException(status_code=400, detail="Override needs a reason")
            if _checkout_override_requires_admin() and user.get("role") != "admin":
                raise HTTPException(status_code=403,
                                    detail="Checkout override requires an admin login")
            override_used = True

        # v4b4: the guest's key card must come back and be wiped on the encoder.
        # The desk reads + erases each card and sends the UIDs; if none came back and the gate
        # is armed, the owner has to approve the checkout.
        # ⚠️ Deliberately gated on a SETTING that ships OFF (see get_fraud_config). Making the
        # busiest moment of the day depend on a working encoder is a real operational risk —
        # an unplugged reader at 11 am with six departures queued means six calls to the owner,
        # and the predictable workaround is a standing code shared with the desk, which defeats
        # the whole mechanism. So: record from day one, arm only once the owner has seen how
        # often cards actually come back.
        erased_uids = [u.strip() for u in (data.cards_erased or []) if u and u.strip()]
        # A booking made up entirely of key-lock rooms never had a card to hand back, so the
        # "no card returned" approval must not fire for it. Only gate when at least one room is a card lock.
        # v6c (F-15): per ROOM, not per booking. This used to fire only when NO card came back at
        # all, so on a three-room stay handing back one card satisfied it completely and the other
        # two guests walked out with keys that still opened their doors until the encoded expiry.
        # Only the rooms LEAVING are considered — the family still upstairs keeps its cards.
        _leaving_rooms = [db.query(Room).filter(Room.room_id == it.room_id).first()
                          for it in leaving if it.room_id]
        _leaving_card_rooms = [r for r in _leaving_rooms if r is not None and r.lock_type != "key"]
        has_card_room = bool(_leaving_card_rooms)
        # v8y (owner, 8 Nov - prod #1183 room 3: two live cards, one wiped, the other opened the door until
        # 13:00 next day with no approval; 34 such cards in 30 days). EVERY live card of a leaving room must
        # be wiped - matched card by card on the key the card holds, never "some card was wiped". A blank
        # card says nothing about which card it was, so it accounts for nothing.
        _erased_keys = {k for k in (card_data.key_block(u) for u in erased_uids) if k}
        _live_cards = db.query(CardIssuance).filter(
            CardIssuance.booking_id == booking.booking_id, CardIssuance.status == "active",
            CardIssuance.card_type == "guest",
            CardIssuance.room_id.in_([r.room_id for r in _leaving_card_rooms] or [-1])).all()
        _erased_raw = {u.strip().lower() for u in erased_uids}
        _wiped_ids = {c.id for c in _live_cards if card_data.key_block(c.card_uid) in _erased_keys
                      or (c.card_uid and c.card_uid.strip().lower() in _erased_raw)}
        # a card recorded without its data (an older desk) is accounted for by a wiped card that opens its
        # room and is no other card on record
        _known = {card_data.key_block(c.card_uid) for c in _live_cards} - {None}
        _spare = [card_data.card_lock_room(u) for u in erased_uids
                  if card_data.key_block(u) and card_data.key_block(u) not in _known]
        _room_by_id = {r.room_id: r for r in _leaving_card_rooms}
        for c in _live_cards:
            if c.id in _wiped_ids or c.card_uid:
                continue
            _lr = card_data.room_lock_number(_room_by_id.get(c.room_id))
            if _lr is not None and _lr in _spare:
                _spare.remove(_lr)
                _wiped_ids.add(c.id)
        _unwiped = [c for c in _live_cards if c.id not in _wiped_ids]
        if has_card_room and _unwiped \
                and app_settings.get_fraud_config(db).get("checkout_no_card_otp_required"):
            if not data.owner_otp_id:
                _by_room = {}
                for c in _unwiped:
                    _n = _room_by_id[c.room_id].room_number if c.room_id in _room_by_id else "?"
                    _by_room[_n] = _by_room.get(_n, 0) + 1
                raise HTTPException(
                    status_code=403,
                    detail="owner_otp_required: key card(s) not wiped - "
                           + ", ".join(f"room {n}: {k} card{'s' if k > 1 else ''}" for n, k in _by_room.items())
                           + ". Wipe every card the guest was given, or get the owner's code.")
            consume_otp(db, data.owner_otp_id, data.owner_otp_code, "checkout_no_card", user)

        before = {"booking_status": booking.status, "folio_balance": balance}

        # v6c: the departure is recorded on the rooms that are leaving; the booking's own fields
        # follow from them. The folio settles only when the LAST room has gone — a family still
        # upstairs must be able to order dinner.
        _depart_ts = clock.now_utc()
        _out_by = _resolve_user_id(db, user)
        for item in leaving:
            item.checked_out_at = _depart_ts
            item.checked_out_by = _out_by          # v7e: per room (a room can leave on its own)
        sync_booking_from_items(booking)
        booking.checked_out_by = _resolve_user_id(db, user)   # v7d: shown on the reports
        # v6e: a room's own bill closes when that room leaves - that is the whole point of billing
        # per room, and it is what lets its invoice be raised while the rest of the party is still
        # in the building. A GROUP bill closes only when the last room has gone.
        _settled_folios = []
        if folio_resolver.is_per_room(booking):
            for _f in _leaving_folios:
                if _f.status == "open":
                    _f.status = "settled"
                    _f.settled_at = _depart_ts
                    _settled_folios.append(_f)
        elif booking.status == "checked_out":
            for _f in _folios:
                if _f.status == "open":
                    _f.status = "settled"
                    _f.settled_at = _depart_ts
                    _settled_folios.append(_f)

        # v7s: the closing bill(s)' unpaid balance becomes the due
        due_total = 0.0
        if pay_later:
            from services import dues as _dues
            due_total = _dues.mark_due(db, _settled_folios, user)

        rooms = []
        for item in leaving:
            if item.room_id:
                room = db.query(Room).filter(Room.room_id == item.room_id).first()
                if room and room.status == "occupied":
                    room.status = "cleaning"
                    room.status_changed_at = clock.now_utc()  # prompt 11: cleaning-too-long detection
                    on_room_dirtied(db, room, booking)        # prompt 13: dirty + auto cleaning task
                if room:
                    rooms.append(room)

        # Only the departing rooms' cards. A partial checkout must not kill the key of a guest who
        # is still in the building.
        _leaving_room_ids = {i.room_id for i in leaving if i.room_id}
        _foreign_wiped = []   # v8y
        cards = [c for c in db.query(CardIssuance).filter(
            CardIssuance.booking_id == booking.booking_id,
            CardIssuance.status == "active",
        ).all() if c.room_id in _leaving_room_ids or not _leaving_room_ids]
        # v4b4: a card the desk physically WIPED on the encoder is recorded as `erased` with
        # who did it and when — a stronger fact than `checked_out`, which only ever meant "the
        # database says this stay is over". Match on the UID read back at encode time
        # (CardIssuance.card_uid), falling back to "everything on this booking" when the desk
        # erased cards but the UIDs don't line up (an older desk build, or a card issued before
        # UIDs were captured) — the physical wipe happened either way.
        # v8y: only the cards actually matched. This used to fall back to "every card of the stay" when
        # the wiped card matched none of them - so wiping ANY card (another booking's, a blank one)
        # recorded all of a 10-room group's cards as wiped (prod #998, 30 Oct).
        matched = [c for c in cards if c.id in _wiped_ids]
        now_ts = clock.now_utc()                   # F-03: erased_at is an instant, stored UTC
        uid_by_id = {c.id: c for c in matched}
        for c in cards:
            if c.id in uid_by_id:
                c.status = "erased"
                c.erased_at = now_ts
                c.erased_by = _resolve_user_id(db, user)
            else:
                c.status = "checked_out"
        cards_erased_count = len(matched)
        # v6m.5: the card the guest hands back may be one the system had already SUPERSEDED (an
        # extension / overstay whose re-cut was never done - prod #314). Its uid still identifies
        # it; record that wipe too instead of reporting "0 erased".
        if erased_uids:
            for c in db.query(CardIssuance).filter(
                    CardIssuance.booking_id == booking.booking_id,
                    CardIssuance.status == "superseded",
                    CardIssuance.card_type == "guest").all():
                if (card_data.key_block(c.card_uid) in _erased_keys
                        or (c.card_uid and c.card_uid.strip().lower() in _erased_raw)) and (
                        not _leaving_room_ids or c.room_id in _leaving_room_ids):
                    c.status = "erased"
                    c.erased_at = now_ts
                    c.erased_by = _resolve_user_id(db, user)
                    cards_erased_count += 1
            # v8y: a wiped card that is ANOTHER stay's live key (prod #998 was checked out with #999's room-5
            # card) is dead now - record it there, so that stay's checkout asks for the right thing
            _mine = {card_data.key_block(c.card_uid) for c in cards} - {None}
            for c in db.query(CardIssuance).filter(
                    CardIssuance.booking_id != booking.booking_id, CardIssuance.status == "active",
                    CardIssuance.card_uid.isnot(None)).all():
                _k = card_data.key_block(c.card_uid)
                if _k and _k in _erased_keys and _k not in _mine:
                    c.status = "erased"
                    c.erased_at = now_ts
                    c.erased_by = _resolve_user_id(db, user)
                    _foreign_wiped.append({"card_id": c.id, "booking_id": c.booking_id, "room_id": c.room_id})

        # v6e: the desk's choice - raise the departing room's tax invoice now, or leave it to be
        # raised from the folio screen later. Deliberately never automatic: an invoice number is
        # sequential and permanent, and issuing one for a guest who did not ask burns a number and
        # commits a figure. A failure here must not undo a checkout that has otherwise happened,
        # so it is caught and reported rather than raised.
        invoices_raised, invoice_error = [], None
        if getattr(data, "invoice_now", False) and _settled_folios:
            from routers.folio import ensure_invoice
            for _f in _settled_folios:
                try:
                    _inv, _created = ensure_invoice(db, _f, user, client="desktop")
                    if _inv is not None:
                        invoices_raised.append({"folio_id": _f.id, "invoice_no": _inv.invoice_no,
                                                "created": bool(_created)})
                except Exception as e:
                    logger.error(f"invoice at checkout failed for folio {_f.id}: {e}", exc_info=True)
                    invoice_error = str(e)

        # Loyalty accrual (prompt 14): award points for the completed stay. Idempotent
        # (one accrual per booking); joins this transaction. Never blocks checkout.
        try:
            points_awarded = accrue_loyalty_on_checkout(db, booking, user)
        except Exception as e:
            logger.error(f"loyalty accrual failed for booking {booking.booking_id}: {e}")
            points_awarded = 0

        db.commit()

        write_audit(db, user, "reception.checkout", "booking", booking.booking_id,
                    before=before,
                    after={"released_never_arrived": _released, "override": override_used, "override_reason": data.override_reason,
                           "pay_later": pay_later, "due_amount": due_total,
                           "cards_invalidated": len(cards),
                           # v4b4: recorded whether or not the gate is armed, so "how often does
                           # a card actually come back?" is answerable from the audit log.
                           "cards_erased": cards_erased_count,
                           "cards_erased_uids": erased_uids,
                           "cards_not_wiped": [c.id for c in _unwiped],          # v8y
                           "other_stays_cards_wiped": _foreign_wiped,             # v8y
                           "encoder_unavailable": data.encoder_unavailable,
                           "no_card_otp_id": data.owner_otp_id,
                           "rooms": [r.room_number for r in rooms],
                           "loyalty_awarded": points_awarded,
                           "company_transfer": company_transfer,
                           "client_ref": data.client_ref},
                    client="desktop", commit=True)

        # Final GST invoice at checkout (ALT-3): idempotent, best-effort — a stray failure
        # here must never block a checkout (the desk can still invoice from the folio).
        invoice_no = None
        # v8z.7 (owner, prod #1507): only a bill that CLOSED at this checkout is invoiced. One room
        # leaving a shared (group) bill closes nothing - invoicing it then froze the bill the other
        # room was still living on (no food, no extension; the overstay sweep would post past the
        # invoice). A per-room stay invoices the leaving room's own bill, not the primary one.
        _inv_folio = (folio if folio is not None and folio in _settled_folios
                      else (_settled_folios[0] if _settled_folios else None))
        if _inv_folio is not None:
            try:
                from routers.folio import ensure_invoice
                inv, _created = ensure_invoice(db, _inv_folio, user)
                invoice_no = inv.invoice_no if inv else None
            except Exception as e:
                logger.error(f"auto-invoice at checkout failed for booking {booking.booking_id}: {e}")

        # ...and send it to the guest. The invoice has always been created here and never sent;
        # the desk had to email it by hand. Best-effort and idempotent per invoice number — a
        # messaging failure must never block a checkout.
        if invoice_no:
            try:
                from routers.folio import _invoice_payload, _get_invoice
                from utils.pdf_generator import generate_folio_invoice_pdf
                from services import notify as notify_service
                _inv = _get_invoice(db, _inv_folio.id)
                _guest = booking.guest
                _inv_pdf = None
                try:
                    _inv_pdf = generate_folio_invoice_pdf(_invoice_payload(db, _inv_folio, _inv))
                except Exception as e:
                    logger.warning(f"invoice PDF for WhatsApp failed (sending text instead): {e}")
                notify_service.notify_guest_document(
                    db, _guest,
                    doc_template="invoice_doc", text_template="invoice_doc",
                    doc_params={"guest_name": _guest.name if _guest else "Guest",
                                "invoice_no": invoice_no},
                    text_params={"guest_name": _guest.name if _guest else "Guest",
                                 "invoice_no": invoice_no},
                    pdf_path=_inv_pdf,
                    filename=invoice_no.replace("/", "-") + ".pdf",
                    caption=f"Tax invoice {invoice_no} \u2014 Hotel Bhimas",
                    setting_key="wa_invoice_enabled",
                    booking_id=booking.booking_id,
                    client_ref=f"invoice:{invoice_no}")
            except Exception as e:
                logger.error(f"invoice WhatsApp at checkout failed for booking {booking.booking_id}: {e}")

        # Linen (FE-9): send each room's default launderable set clean → dirty. Best-effort —
        # a failure here must never break a checkout (own commit/rollback inside the service).
        try:
            from services import linen_service
            linen_service.on_checkout(db, booking)
        except Exception as e:
            logger.error(f"linen on_checkout hook failed for booking {booking.booking_id}: {e}")

        # FE-10 follow-up: raise a "turn off AC" task for each vacated AC room so an empty
        # room isn't cooled all day. Best-effort — never blocks a checkout.
        try:
            from routers.maintenance import raise_ac_off_ticket
            for room in rooms:
                rt = db.query(RoomType).filter(RoomType.room_type_id == room.room_type_id,
                                               RoomType.is_ac == True).first()  # noqa: E712
                if rt:
                    raise_ac_off_ticket(db, booking.booking_id, room)
            db.commit()
        except Exception as e:
            logger.error(f"AC-off ticket at checkout failed for booking {booking.booking_id}: {e}")
            db.rollback()

        resp = _checkout_response(db, booking, folio, override=override_used, already=False,
                                  invoices=invoices_raised, invoice_error=invoice_error)
        resp["loyalty_awarded"] = points_awarded
        resp["company_transfer"] = company_transfer
        resp["invoice_no"] = invoice_no
        return resp
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        logger.error(f"check_out failed: {e}", exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="Checkout failed")


def _checkout_response(db: Session, booking: Booking, folio: Folio | None, override: bool,
                       already: bool, invoices=None, invoice_error=None):
    rooms = []
    for item in booking.booking_items:
        if item.room_id:
            room = db.query(Room).filter(Room.room_id == item.room_id).first()
            if room:
                rooms.append({"room_id": room.room_id, "room_number": room.room_number,
                              "status": room.status})
    # v4b4: `erased` means the card was physically wiped on the encoder; `checked_out` only
    # means the database closed the stay. Both count as invalidated for the desk's toast.
    cards_out = db.query(func.count(CardIssuance.id)).filter(
        CardIssuance.booking_id == booking.booking_id,
        CardIssuance.status.in_(["checked_out", "erased"]),
    ).scalar() or 0
    cards_erased = db.query(func.count(CardIssuance.id)).filter(
        CardIssuance.booking_id == booking.booking_id,
        CardIssuance.status == "erased",
    ).scalar() or 0
    # v6c: a partial checkout leaves rooms behind - say which, so the desk sees at a glance that
    # the stay is not over and whose keys are still live.
    still_in = [{"room_id": i.room_id,
                 "room_number": (i.room.room_number if i.room else None)}
                for i in booking.booking_items if i.is_checked_in]
    return {
        "booking_id": booking.booking_id,
        "status": booking.status,
        "already_checked_out": already,
        "partial": bool(still_in),
        "rooms_still_in_house": still_in,
        # v6e: the bills this stay carries, and any invoice raised as part of this checkout.
        "billing_mode": booking.billing_mode,
        "bills": [{"folio_id": f.id, "booking_item_id": f.booking_item_id,
                   "status": f.status, "balance": float(f.balance or 0),
                   "due_amount": float(f.due_amount or 0)}      # v7s: left to pay later
                  for f in folio_resolver.folios_for_booking(db, booking.booking_id)],
        "invoices_raised": invoices or [],
        "invoice_error": invoice_error,
        "checked_out_at": booking.checked_out_at.isoformat() if booking.checked_out_at else None,
        "folio_id": folio.id if folio else None,
        "folio_status": folio.status if folio else None,
        "balance": float(folio.balance or 0) if folio else None,
        # v7s: what this stay left unpaid as "pay later" (agent bookings)
        "due_amount": round(sum(float(f.due_amount or 0)
                                for f in folio_resolver.folios_for_booking(db, booking.booking_id)), 2),
        "override": override,
        "cards_invalidated": cards_out,
        "cards_erased": cards_erased,
        "rooms": rooms,
    }


def _early_checkout_new_co(db, booking: Booking, now: datetime) -> date:
    """The check-out DATE a guest leaving at `now` is billed through.

    A guest who lingers past TODAY's check-out deadline (check-out time + grace) has used
    tonight's room, so the unused-night cut must start TOMORROW, not today. Before the
    deadline they owe only the nights already slept, so the cut starts today.
    The daily deadline mirrors `booking_checkout_moment`:
      OTA   -> today @ 12:00      (contracted noon-to-noon)
      fixed -> today @ CHECKOUT_HOUR
      24h   -> today @ the STAY-CLOCK time (10pm in -> 10pm out)
      a paid hourly extension ending today -> that moment.

    v6l: two corrections, so the early-checkout cut and the overstay biller can never disagree.
    * The 24h clock is `stay_started_at` (what the arrival rules set: the expected time for a
      guest who came early within the free window), not `checked_in_at`. Expected 14:00, in at
      12:30, leaving early at 14:15 on a later day: the stay runs to 14:00 + grace, but this used
      12:30 + grace and charged tonight.
    * The grace is the OVERSTAY grace from Settings (the courtesy window before the hotel bills),
      not the key card's lock-clock buffer from the server environment."""
    today = now.date()
    extended = getattr(booking, "checkout_extended_until", None)
    if extended is not None and extended.date() == today:
        deadline = extended
    elif ota_service.is_ota_source(booking.booking_source):
        deadline = datetime.combine(today, time(hour=12))
    elif _checkout_mode() == "fixed":
        deadline = datetime.combine(today, time(hour=_checkout_hour()))
    else:
        base = booking.stay_started_at or booking.checked_in_at or now
        deadline = datetime.combine(today, base.time().replace(microsecond=0))
    deadline += timedelta(minutes=app_settings.get_overstay_config(db)["grace_minutes"])
    return today if now <= deadline else today + timedelta(days=1)


def _is_ota_prepaid(db, booking) -> bool:
    """v7j: an OTA stay (MakeMyTrip, Goibibo, Yatra, ...) - prepaid to the channel."""
    return ((booking.prepaid_source or "") == "ota"
            or ota_service.is_ota_source(booking.booking_source, db))


def early_checkout_preview(db, booking):
    """v7j: what the early check-out would drop TODAY (nights, credit) - for the owner's approval
    text. Same rule as the endpoint's default new check-out."""
    new_co = _early_checkout_new_co(db, booking, datetime.now())
    ids = [f.id for f in folio_resolver.folios_for_booking(db, booking.booking_id)]
    lines = (db.query(FolioCharge)
               .filter(FolioCharge.folio_id.in_(ids), FolioCharge.type.in_(("room", "extra_person")),
                       FolioCharge.charge_date >= new_co, FolioCharge.reversal_of_id.is_(None),
                       FolioCharge.void == False).all()) if ids else []  # noqa: E712
    return {"nights_dropped": max(0, (booking.check_out - new_co).days),
            "credit": round(sum(float(l.amount or 0) for l in lines), 2)}


@router.post("/checkout/early")
def early_checkout(data: EarlyCheckoutRequest, db: Session = Depends(get_db),
                   user=Depends(require_reception_or_admin)):
    """Shorten an in-house stay when the guest leaves early (v4).

    Voids the room-night charges for the UNUSED future nights (`charge_date >= new_check_out`),
    moves `check_out` back and recomputes the folio, so the guest is billed only for nights stayed.
    A prepaid / already-paid guest then shows an OVERPAYMENT, which the normal /checkout
    'return excess / refund' flow settles. `dry_run` previews the credit without mutating.
    Mirrors /overstay/reverse's night-void mechanics; idempotent (a re-void is a no-op)."""
    try:
        booking = (db.query(Booking).filter(Booking.booking_id == data.booking_id)
                     .with_for_update().first())
        if not booking:
            raise HTTPException(status_code=404, detail="Booking not found")
        if booking.status != "checked_in":
            raise HTTPException(
                status_code=409,
                detail=f"Only an in-house stay can be checked out early (this one is '{booking.status}')")
        # v7j (owner): "for prepaid like MMT, Yatra, OTA you can early check-out but dropping unused
        # nights should not be supported (amount won't be returned of unused nights)". The guest
        # may still leave early - the normal checkout does that - but the booking stays billed in
        # full. Nobody, admin included, drops an OTA stay's nights here.
        if _is_ota_prepaid(db, booking):
            raise HTTPException(
                status_code=409,
                detail=f"ota_no_drop: this stay was booked and PREPAID through "
                       f"{ota_service._channel_meta(booking.booking_source or 'the OTA')['display_name']}"
                       f" - unused nights are not returned. The guest can still leave early: just check out; "
                       f"the booking stays billed in full.")
        # v6e: a stay can have a bill per room. The unused nights being credited are found
        # across ALL of them, and each credit lands back on the bill that carried the charge.
        _folios = folio_resolver.folios_for_booking(db, booking.booking_id)
        folio = folio_resolver.primary_folio(db, booking)
        if not folio:
            raise HTTPException(status_code=409, detail="No folio for this stay")
        for _f in _folios:
            _ensure_editable_folio(db, _f)

        # Default (desk sends none): bill through the day the guest actually leaves. If they've
        # already passed today's check-out deadline (time + grace), tonight is kept — the cut
        # starts tomorrow — so a late-afternoon departure never wrongly refunds tonight's rent.
        new_co = data.new_check_out or _early_checkout_new_co(db, booking, datetime.now())
        if new_co <= booking.check_in:
            raise HTTPException(status_code=400,
                                detail="Early check-out must leave at least one night stayed")
        if new_co >= booking.check_out:
            raise HTTPException(
                status_code=409,
                detail="There is no unused night to drop: the guest stayed past their check-out time, so "
                       "tonight counts as stayed. If that night should not be charged, reverse the overstay "
                       "night or give a discount, then check out")

        nights_dropped = (booking.check_out - new_co).days
        # Unused booked room-nights: non-voided room lines dated on/after the new check-out.
        # v7n: and the extra-person nights on them (charged per night now).
        lines = (db.query(FolioCharge)
                   .filter(FolioCharge.folio_id.in_([_f.id for _f in _folios]),
                           FolioCharge.type.in_(("room", "extra_person")),
                           FolioCharge.charge_date >= new_co,
                           FolioCharge.reversal_of_id.is_(None),
                           FolioCharge.void == False)  # noqa: E712
                   .all())
        credit = round(sum(float(l.amount or 0) for l in lines), 2)
        bal_before = round(sum(float(_f.balance or 0) for _f in _folios), 2)

        if data.dry_run:
            return {"booking_id": booking.booking_id, "dry_run": True,
                    "new_check_out": str(new_co), "nights_dropped": nights_dropped,
                    "credit": credit,
                    "folio_balance_before": bal_before,
                    "folio_balance_after": round(bal_before - credit, 2)}

        # v7j (owner): "for website bookings dropping unused nights needs owner approval code"
        _approval = None
        if (booking.booking_source or "") == "website" and (user or {}).get("role") != "admin":
            _approval = consume_otp_for_booking(
                db, data.otp_id, data.otp_code, "early_checkout_drop", booking.booking_id, user,
                missing_detail=f"dropping the unused nights of a WEBSITE booking (Rs {credit:,.2f} back to "
                               f"the guest) needs the owner's approval code")

        before = {"check_out": str(booking.check_out), "grand_total": float(booking.grand_total or 0),
                  "folio_balance": bal_before}
        room_credit = round(sum(float(l.amount or 0) for l in lines if l.type == "room"), 2)
        for line in lines:
            _void_charge_row(db, line, "Early check-out — unused night dropped", user)
            if line.type != "room":
                continue        # an extra-person night: voided, but never part of the booked total
            item = db.query(BookingItem).filter(
                BookingItem.booking_item_id == line.booking_item_id).first()
            if item:
                amt = float(line.amount or 0)
                gstp = float(db.query(RoomType.gst_percent).filter(
                    RoomType.room_type_id == item.room_type_id).scalar() or 0)
                base = round(amt / (1 + gstp / 100), 2)
                item.base_amount = round(float(item.base_amount or 0) - base, 2)
                item.gst_amount = round(float(item.gst_amount or 0) - (amt - base), 2)
                item.total_amount = round(float(item.total_amount or 0) - amt, 2)

        # v6c: only the rooms leaving early move back; the rest keep their booked departure.
        for _it in target_items(booking, getattr(data, "room_ids", None)):
            _it.check_out = new_co
        sync_booking_from_items(booking)
        booking.total_amount = round(float(booking.total_amount or 0) - room_credit, 2)
        booking.grand_total = round(float(booking.grand_total or 0) - room_credit, 2)
        # The stay window just got shorter — the card now outlives the stay, so it must be re-cut.
        booking.card_reencode_required = True

        recompute_stay(db, booking)   # v6e: every bill on the stay
        db.commit()
        db.refresh(folio)

        write_audit(db, user, "reception.early_checkout", "booking", booking.booking_id,
                    before=before,
                    after={"check_out": str(new_co), "nights_dropped": nights_dropped,
                           "credit": credit, "grand_total": float(booking.grand_total or 0),
                           "folio_balance": float(folio.balance or 0),
                           "approval_otp_id": (_approval.id if _approval is not None else None)},
                    client="desktop", commit=True)

        return {"booking_id": booking.booking_id, "dry_run": False,
                "new_check_out": str(new_co), "nights_dropped": nights_dropped,
                "credit": credit, "folio_balance": float(folio.balance or 0),
                "grand_total": float(booking.grand_total or 0),
                "card_reencode_required": True}
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        logger.error(f"early_checkout failed: {e}", exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="Early check-out failed")


# =====================================================================
# ROOM SHIFT (prompt 09)
# =====================================================================

def _shift_waive_requires_admin() -> bool:
    return os.getenv("SHIFT_WAIVE_REQUIRES_ADMIN", "true").strip().lower() not in ("false", "0", "no")


def _incl_rate(rt: RoomType) -> float:
    """Rack rate per night, GST-inclusive (FolioCharge amounts are GST-inclusive)."""
    return round(float(rt.price_per_night) * (1 + float(rt.gst_percent or 0) / 100), 2)


@router.post("/cards/deferred")
def card_deferred(data: CardDeferredRequest, db: Session = Depends(get_db),
                  user=Depends(require_reception_or_admin)):
    """v6m.5: the desk is leaving a check-in / extension / shift card step with a key card NOT
    written, because the encoder is out of order. The desk now refuses to leave that step otherwise
    (the owner: "it has to be retried before moving to the next step"); this is the one way out,
    and it is never silent: the stay is flagged `card_reencode_required` (the board shows "No key
    card") and a low alert tells the owner which room has a guest without a working key."""
    booking = db.query(Booking).filter(Booking.booking_id == data.booking_id).first()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    rooms = []
    if data.room_ids:
        rooms = [r.room_number for r in db.query(Room).filter(Room.room_id.in_(data.room_ids)).all()]
    booking.card_reencode_required = True
    db.add(FraudAlert(
        type="card_not_cut", severity="low", booking_id=booking.booking_id,
        room_id=(data.room_ids[0] if data.room_ids else None),
        detail=json.dumps({"step": data.step, "rooms": rooms, "reason": data.reason.strip(),
                           "note": "The desk left the card step without writing the guest's key card. "
                                   "Cut it from Keys as soon as the encoder works."})))
    write_audit(db, user, "reception.card_deferred", "booking", booking.booking_id,
                after={"step": data.step, "rooms": rooms, "reason": data.reason.strip(),
                       "client_ref": data.client_ref},
                client="desktop")
    db.commit()
    return {"booking_id": booking.booking_id, "card_reencode_required": True, "rooms": rooms}


@router.post("/cards/wiped")
def card_wiped(data: CardWipedRequest, db: Session = Depends(get_db),
               user=Depends(require_reception_or_admin)):
    """v8y.1 (owner: "they wiped the card and didn't complete all the checkout steps - on the retry the card
    is blank"): record a wipe the moment it happens. The card is matched on the key it held (or its exact
    data) - this stay's card first, else whichever stay's live card it was - and marked erased. A card that
    matches nothing changes nothing."""
    key = card_data.key_block(data.card_uid)
    raw = data.card_uid.strip().lower()

    def _hit(c):
        return bool(c.card_uid) and ((key and card_data.key_block(c.card_uid) == key)
                                     or c.card_uid.strip().lower() == raw)

    mine = [c for c in db.query(CardIssuance).filter(
        CardIssuance.booking_id == data.booking_id, CardIssuance.card_type == "guest",
        CardIssuance.status.in_(["active", "superseded", "checked_out"])).all() if _hit(c)]
    others = [] if mine else [c for c in db.query(CardIssuance).filter(
        CardIssuance.booking_id != data.booking_id, CardIssuance.card_type == "guest",
        CardIssuance.status == "active", CardIssuance.card_uid.isnot(None)).all() if _hit(c)]
    now_ts = clock.now_utc()
    uid_ = _resolve_user_id(db, user)
    for c in mine + others:
        c.status = "erased"
        c.erased_at = now_ts
        c.erased_by = uid_
    write_audit(db, user, "card.wiped", "booking", data.booking_id,
                after={"card_ids": [c.id for c in mine + others],
                       "other_stays": [c.booking_id for c in others], "room_id": data.room_id,
                       "card_room": card_data.card_lock_room(data.card_uid), "client_ref": data.client_ref},
                client="desktop")
    db.commit()
    return {"matched": bool(mine or others), "card_ids": [c.id for c in mine + others],
            "other_booking_ids": sorted({c.booking_id for c in others})}


@router.post("/shift/old-card")
def shift_old_card(data: ShiftOldCardRequest, db: Session = Depends(get_db),
                   user=Depends(require_reception_or_admin)):
    """v6m.3: record the guest's OLD-room card after a shift - wiped on the encoder, or why not.

    /shift marks the old room's issuances `superseded`, but that is only the database: the old
    room's lock never sees the new card, so a card that is not wiped goes on opening the old room
    until its own expiry - after housekeeping has cleaned it, and possibly with the next guest in.
    An erase marks the matching issuance `erased` (by the uid read off the card, else the oldest
    superseded one still on file for that room). Not erasing needs a reason and raises an alert so
    the owner sees which rooms still have a live guest card out."""
    booking = db.query(Booking).filter(Booking.booking_id == data.booking_id).first()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    room = db.query(Room).filter(Room.room_id == data.room_id).first()
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")
    reason = (data.reason or "").strip()
    if not data.erased and len(reason) < 3:
        raise HTTPException(status_code=400,
                            detail="Say why the old card was not wiped (e.g. the guest has lost it).")
    olds = (db.query(CardIssuance)
            .filter(CardIssuance.booking_id == booking.booking_id,
                    CardIssuance.room_id == room.room_id,
                    CardIssuance.status == "superseded")
            .order_by(CardIssuance.id.asc()).all())
    marked = []
    if not data.erased and user.get("role") != "admin":
        # v8y (owner): the old room's card keeps opening that room until it expires - leaving it live
        # needs the owner's code (or an admin login), not just a typed reason
        consume_otp(db, data.owner_otp_id, data.owner_otp_code, "card_not_wiped", user)
    if data.erased:
        # v8y: the wiped card must BE this room's old card - matched on the key it held. It used to fall
        # back to "the oldest old card" whatever was wiped, so any card on the encoder would do.
        key = card_data.key_block(data.card_uid)
        _raw = (data.card_uid or "").strip().lower()
        hit = [c for c in olds if (key and card_data.key_block(c.card_uid) == key)
               or (_raw and (c.card_uid or "").strip().lower() == _raw)]
        if not hit:
            _lr = card_data.card_lock_room(data.card_uid)
            if _lr is not None and _lr == card_data.room_lock_number(room):
                hit = [c for c in olds if not c.card_uid][:1]      # recorded without its data (older desk)
        if not hit:
            _what = ("a blank card - it cannot be told from any other blank card"
                     if card_data.is_blank(data.card_uid) or not card_data.is_card(data.card_uid)
                     else f"a card for room {card_data.card_lock_room(data.card_uid) or '?'}")
            raise HTTPException(status_code=409,
                                detail=f"That was {_what}, not the guest's old room {room.room_number} card. "
                                       f"Place the old card, or record that it cannot be wiped (owner's code).")
        for c in hit:
            c.status = "erased"
            c.erased_at = clock.now_utc()
            c.erased_by = _resolve_user_id(db, user)
            marked.append(c.id)
    else:
        db.add(FraudAlert(
            type="shift_old_card_live", severity="med", booking_id=booking.booking_id, room_id=room.room_id,
            detail=json.dumps({
                "room": room.room_number, "reason": reason,
                "note": (f"After a room shift the guest's card for room {room.room_number} was NOT wiped. "
                         f"It still opens room {room.room_number} until it expires - let the next "
                         f"guest's card into that lock (or cut a new card for the room) before re-letting it."),
            })))
    write_audit(db, user, "reception.shift_old_card", "booking", booking.booking_id,
                after={"room_id": room.room_id, "room_number": room.room_number, "erased": data.erased,
                       "card_uid": data.card_uid, "reason": reason or None, "erased_card_ids": marked,
                       "client_ref": data.client_ref},
                client="desktop")
    db.commit()
    return {"booking_id": booking.booking_id, "room_id": room.room_id, "erased": data.erased,
            "erased_card_ids": marked}


@router.post("/shift")
def shift_room(data: RoomShiftRequest, db: Session = Depends(get_db),
               user=Depends(require_reception_or_admin)):
    """Move an in-house guest to a different room mid-stay. The folio is keyed on the
    booking, so it follows automatically; only the rate DIFFERENCE is posted (one signed
    GST-inclusive 'misc' line). Suggested difference = remaining CALENDAR nights x rack-rate
    difference (deliberately simpler than the 24h card window, which stays anchored to the
    actual check-in moment and is unchanged by a shift). Charging less than the computed
    difference needs a reason + admin (SHIFT_WAIVE_REQUIRES_ADMIN, default true, read at
    call time). All active cards on the old room are marked 'superseded'; the response
    carries the encode payload for the new room's card. dry_run=True prices + validates
    without mutating (used by the desktop as the target-room preview). Online-only."""
    try:
        booking = db.query(Booking).options(
            joinedload(Booking.guest), joinedload(Booking.booking_items),
        ).filter(Booking.booking_id == data.booking_id).first()
        if not booking:
            raise HTTPException(status_code=404, detail="Booking not found")
        if booking.status != "checked_in":
            raise HTTPException(status_code=409,
                                detail=f"Cannot shift a '{booking.status}' booking — guest must be in-house")

        # Which room is the guest leaving? (group bookings hold several rooms)
        item = next((i for i in booking.booking_items if i.room_id == data.from_room_id), None)
        if not item:
            raise HTTPException(status_code=409,
                                detail="Guest is not in that room — pick the room being vacated")
        if data.to_room_id == data.from_room_id:
            raise HTTPException(status_code=400, detail="Guest is already in that room")
        if any(i.room_id == data.to_room_id for i in booking.booking_items):
            raise HTTPException(status_code=400,
                                detail="That room is already part of this booking")

        old_room = db.query(Room).filter(Room.room_id == data.from_room_id).with_for_update().first()
        old_type = db.query(RoomType).filter(RoomType.room_type_id == item.room_type_id).first()
        if not old_room or not old_type:
            raise HTTPException(status_code=404, detail="Current room not found")

        # ---- validate the target room (mirrors the check-in assignment rules) ----
        new_room = db.query(Room).filter(Room.room_id == data.to_room_id).with_for_update().first()
        if not new_room:
            raise HTTPException(status_code=404, detail=f"Room id {data.to_room_id} not found")
        if not new_room.is_active:
            raise HTTPException(status_code=409,
                                detail=f"Room {new_room.room_number} is out of service")
        if new_room.status != "vacant":
            raise HTTPException(status_code=409,
                                detail=f"Room {new_room.room_number} is not vacant (status: {new_room.status})")
        held = db.query(BookingItem).join(Booking).filter(
            BookingItem.room_id == new_room.room_id,
            BookingItem.checked_out_at.is_(None),   # v8z.8: this ROOM has not left
            Booking.status == "checked_in",
        ).first()
        if held:
            raise HTTPException(status_code=409,
                                detail=f"Room {new_room.room_number} is already held by booking {held.booking_id}")
        if new_room.lock_type != "key":   # v6l: a key-lock room never gets a card
            _room_code(new_room)  # fail early on a number a card cannot encode
        new_type = db.query(RoomType).filter(RoomType.room_type_id == new_room.room_type_id).first()
        if not new_type:
            raise HTTPException(status_code=404, detail="Target room's type not found")

        today = date.today()
        cross_type = new_room.room_type_id != item.room_type_id
        # v4b7: three cases now, not two.
        #   same type      -> no gate, no adjustment (unchanged)
        #   ALTERNATE sale -> the room can be let as the booked type; guest keeps their price
        #   cross type     -> a real re-type, priced as before (unchanged)
        # v8z.2 (owner, 27 Nov: "room 17 -> 10 shows the extra amount, but room 14 and 26 show 0 although
        # they are also AC"): 14 and 26 are AC rooms that can ALSO be let as Double Deluxe Non-AC. Moving a
        # non-AC guest there was always an alternate sale (no charge, owner code). Reception now chooses:
        # as_upgrade=True makes it a real upgrade to the room's own type - priced like room 10.
        alt_possible = cross_type and new_room.alt_room_type_id == item.room_type_id
        is_alt_sale = alt_possible and not bool(data.as_upgrade)

        def _upgrade_capacity_problem():
            """Why the guest cannot be RE-TYPED into the target type for the remaining dates, or None."""
            if today >= booking.check_out:
                return None
            # v8z.12: a date block closes the website only - an in-house guest can still be re-typed
            # v7f: not this booking itself; v7b alternates; v7v the tightest night
            if int(availability.free_rooms(db, new_type.room_type_id, today, booking.check_out,
                                           total=new_type.total_rooms, lock=True,
                                           exclude_booking_id=booking.booking_id,
                                           exclude_ota_booking_id=booking.ota_booking_id)["available"]) <= 0:
                return (f"No {new_type.name} capacity left for the remaining dates "
                        f"— a future reservation needs it")
            return None

        # Cross-type shifts consume the new type's capacity for the remaining dates —
        # don't strand a future confirmed reservation of that type.
        # An alternate sale does NOT: the reservation stays in its booked bucket.
        upgrade_blocked = None
        if cross_type and not is_alt_sale:
            upgrade_blocked = _upgrade_capacity_problem()
            if upgrade_blocked:
                raise HTTPException(status_code=409, detail=upgrade_blocked)
        elif alt_possible:
            upgrade_blocked = _upgrade_capacity_problem()   # only reported: the choice is offered or not

        # ---- rate difference (remaining calendar nights x GST-inclusive rack rates) ----
        remaining_nights = max(0, (booking.check_out - today).days)
        old_rate, new_rate = _incl_rate(old_type), _incl_rate(new_type)
        # ⚠️ An ALTERNATE sale is priced at ZERO difference on purpose. The guest booked a type
        # at a price; putting them in a physically different room is the hotel's operational
        # convenience, not a re-sale — so they neither pay more nor get a refund. That is also
        # precisely why it needs an owner code: the fraud vector is a receptionist putting a
        # guest into a ₹4,000 room booked at ₹2,000, or pocketing the difference in cash.
        suggested = 0.0 if is_alt_sale else round((new_rate - old_rate) * remaining_nights, 2)
        upgrade_adjustment = round((new_rate - old_rate) * remaining_nights, 2)   # v8z.2: the other choice
        # v8x (owner, 8 Nov): a COMPLIMENTARY stay is not billed a rate difference (the room is free -
        # it used to post a charged 'misc' line on a free stay), and moving its guest to a COSTLIER type
        # gives away more, so that needs an approval: an admin login, or the owner's code.
        _comp = room_posting._is_comped(booking)
        comp_upgrade = bool(_comp and not is_alt_sale and new_rate > old_rate)
        if _comp:
            suggested = 0.0
        applied = suggested if data.applied_adjustment is None else round(float(data.applied_adjustment), 2)

        lo, hi = min(0.0, suggested), max(0.0, suggested)
        if not (lo <= applied <= hi):
            raise HTTPException(status_code=400,
                                detail=f"Adjustment must be between ₹{lo:,.2f} and ₹{hi:,.2f} "
                                       f"(the computed difference) — extra charges belong on the folio")
        if applied != suggested and not data.reason:
            raise HTTPException(status_code=400,
                                detail="Changing the computed rate difference needs a reason")
        if applied < suggested and _shift_waive_requires_admin() and user.get("role") != "admin":
            raise HTTPException(status_code=403,
                                detail="Charging less than the computed difference requires an admin login")

        # v6e: a shift moves ONE room, so the rate difference belongs on that room's bill.
        folio = folio_resolver.folio_for_item(db, booking, item) \
            or folio_resolver.primary_folio(db, booking)
        if not folio:
            raise HTTPException(status_code=409, detail="No folio for this booking — open it first")
        if applied != 0 and (folio.status != "open" or _get_invoice(db, folio.id)):
            raise HTTPException(status_code=409,
                                detail="Folio already invoiced — the rate difference cannot be posted; "
                                       "shift with a zero adjustment or void the invoice first")

        # v6f: a shift moves ONE room, so the new card is cut to that room's own clock.
        valid_from, valid_to = _card_window(booking, item)
        response = {
            "booking_id": booking.booking_id,
            "dry_run": data.dry_run,
            "from_room": {"room_id": old_room.room_id, "room_number": old_room.room_number,
                          "room_type_name": old_type.name},
            "to_room": {"room_id": new_room.room_id, "room_number": new_room.room_number,
                        "room_type_name": new_type.name},
            "remaining_nights": remaining_nights,
            "old_rate_per_night": old_rate,
            "new_rate_per_night": new_rate,
            "suggested_adjustment": suggested,
            "applied_adjustment": None if data.dry_run else applied,
            "requires_reason": applied != suggested,
            "requires_admin": _shift_waive_requires_admin(),
            "folio_id": folio.id,
            "folio_balance": float(folio.balance or 0),
            "superseded_card_ids": [],
            # v4b7: told up front so the desk can show the approval panel BEFORE a rejected
            # submit, and explain that an alternate sale costs the guest nothing extra.
            "is_alt_room_type_sale": is_alt_sale,
            "is_comp_upgrade": comp_upgrade,   # v8x
            # v8z.2: the target can be used EITHER as the booked type or as a real upgrade
            "alt_upgrade_possible": alt_possible,
            "as_upgrade": bool(alt_possible and not is_alt_sale),
            "upgrade_adjustment": (0.0 if _comp else upgrade_adjustment) if alt_possible else None,
            "upgrade_blocked": upgrade_blocked if alt_possible else None,
            "booked_type_name": old_type.name,
            "requires_owner_otp": bool(
                (comp_upgrade and user.get("role") != "admin") or
                (bool(old_type.is_ac) and not bool(new_type.is_ac)
                 and app_settings.get_fraud_config(db)["ac_downgrade_otp_required"])
                or (is_alt_sale
                    and app_settings.get_fraud_config(db)["alt_room_type_otp_required"])),
            # Key-lock target room => no card to cut; the desk skips encoding on a null card.
            "card": (None if new_room.lock_type == "key"
                     else _encode_payload(db, item, new_room, valid_from, valid_to)),
        }

        if data.dry_run:
            db.rollback()  # release the row locks; nothing was mutated
            return response

        # ---- v4b7: ONE approval per user action, with a `reasons[]` list ----
        # Two different things can be wrong with a room move and BOTH can be true at once:
        #   ac_downgrade  — the guest gets less comfort than they paid for (service risk)
        #   alt_room_type — this room is being sold as a type it is not (revenue leak)
        # Asking for two codes for one button press is unusable, so they are reasons under a
        # single `room_assignment` action. `ac_downgrade` survives as an action string only for
        # older desk builds; new requests should send `room_assignment`.
        _fc = app_settings.get_fraud_config(db)
        reasons = []
        if bool(old_type.is_ac) and not bool(new_type.is_ac) and _fc["ac_downgrade_otp_required"]:
            reasons.append("ac_downgrade")
        if is_alt_sale and _fc["alt_room_type_otp_required"]:   # v8z.2: not when chosen as an upgrade
            # Same rule as check-in: an alternate sale is only for when the booked type is gone.
            _assert_booked_type_sold_out(db, item, new_room)
            reasons.append("alt_room_type")
        if comp_upgrade and user.get("role") != "admin":
            reasons.append("comp_upgrade")   # v8x: an admin login is the approval itself
        if reasons:
            # v6m.9: the comment above promised `ac_downgrade` would keep working, but only
            # `room_assignment` was accepted - and the desk asks for the shift's code as
            # `ac_downgrade`, so every AC -> non-AC shift was refused "Invalid owner approval
            # code" with a correct, unexpired code (prod, room 8 -> 7, 10 Oct). An ac_downgrade
            # code covers exactly that one reason; an alternate-type sale still needs its own.
            accepted = (("room_assignment", "ac_downgrade") if reasons == ["ac_downgrade"]
                        else "room_assignment")
            consume_otp(db, data.owner_otp_id, data.owner_otp_code, accepted, user)

        # ---- mutate (single transaction) ----
        before = {"room_id": old_room.room_id, "room_number": old_room.room_number,
                  "room_type_id": item.room_type_id, "room_type": old_type.name,
                  "folio_balance": float(folio.balance or 0)}

        item.room_id = new_room.room_id
        # v8g (owner): the invoice printed the OLD room after a shift. Room nights are posted at
        # check-in as "Room 29 · Double Deluxe Ac x1 — 18 Oct", and the invoice prints each line as
        # written. The nights from today on are this room's now; nights already slept in the old
        # room keep its number. Only the label moves - the type and the price are untouched.
        _shift_date = clock.now_local().date()
        _old_tag, _new_tag = f"Room {old_room.room_number} · ", f"Room {new_room.room_number} · "
        for _c in db.query(FolioCharge).filter(FolioCharge.booking_item_id == item.booking_item_id,
                                               FolioCharge.type == "room",
                                               FolioCharge.void.is_(False),
                                               FolioCharge.reversal_of_id.is_(None)).all():
            if _c.charge_date and _c.charge_date >= _shift_date and (_c.description or "").startswith(_old_tag):
                _c.description = _new_tag + _c.description[len(_old_tag):]
        if is_alt_sale:
            # v4b7: an ALTERNATE-type sale is not a re-sale. The guest keeps the type (and the
            # price) they booked; only the physical room differs, which is the hotel's
            # convenience. So room_type_id is left alone — changing it would move a live
            # reservation between inventory buckets — and the physical type is recorded here.
            item.sold_as_room_type_id = new_room.room_type_id
        elif cross_type:
            item.room_type_id = new_room.room_type_id
        if old_room.status == "occupied":
            old_room.status = "cleaning"
            old_room.status_changed_at = datetime.utcnow()  # prompt 11: cleaning-too-long detection
            on_room_dirtied(db, old_room, booking)          # prompt 13: dirty + auto cleaning task
        new_room.status = "occupied"
        new_room.status_changed_at = datetime.utcnow()
        set_hk_status(db, new_room.room_id, "occupied", user=user)  # prompt 13: reflect occupancy

        old_cards = db.query(CardIssuance).filter(
            CardIssuance.booking_id == booking.booking_id,
            CardIssuance.room_id == old_room.room_id,
            CardIssuance.status == "active",
        ).all()
        for c in old_cards:
            c.status = "superseded"
        superseded_ids = [c.id for c in old_cards]

        if applied != 0:
            desc = (f"Room shift {old_room.room_number}→{new_room.room_number} "
                    f"rate difference ({remaining_nights} nights)")
            if data.reason:
                desc += f" — {data.reason}"
            db.add(FolioCharge(
                folio_id=folio.id,
                type="misc",
                description=desc,
                qty=1,
                unit_price=applied,
                amount=applied,
                gst_percent=float(new_type.gst_percent) if applied > 0 else float(old_type.gst_percent),
                posted_by=_resolve_user_id(db, user),
            ))
            recompute_stay(db, booking)   # v6e: every bill on the stay
        db.commit()

        write_audit(db, user, "reception.shift", "booking", booking.booking_id,
                    before=before,
                    after={"room_id": new_room.room_id, "room_number": new_room.room_number,
                           "room_type_id": new_room.room_type_id, "room_type": new_type.name,
                           "remaining_nights": remaining_nights,
                           "suggested_adjustment": suggested, "applied_adjustment": applied,
                           "reason": data.reason, "superseded_card_ids": superseded_ids,
                           "alt_room_type_sale": is_alt_sale,
                           "as_upgrade": bool(alt_possible and not is_alt_sale),   # v8z.2
                           "sold_as_room_type_id": (new_room.room_type_id if is_alt_sale else None),
                           "approval_reasons": reasons,
                           "folio_balance": float(folio.balance or 0),
                           "client_ref": data.client_ref},
                    client="desktop", commit=True)

        # FE-10: shifting INTO an AC room raises the "turn on AC" task (best-effort).
        if new_type.is_ac:
            try:
                from routers.maintenance import raise_ac_on_ticket
                raise_ac_on_ticket(db, booking.booking_id, new_room, commit=True)
            except Exception as e:
                logger.error(f"AC-on ticket on shift failed for booking {booking.booking_id}: {e}")
                db.rollback()

        response["superseded_card_ids"] = superseded_ids
        response["folio_balance"] = float(folio.balance or 0)
        # active_cards on the new room may have changed after the supersede/commit.
        # Key-lock target room => no card to cut.
        response["card"] = (None if new_room.lock_type == "key"
                            else _encode_payload(db, item, new_room, valid_from, valid_to))
        return response
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        logger.error(f"shift_room failed: {e}", exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="Room shift failed")


def _extend_waive_requires_admin() -> bool:
    return os.getenv("EXTEND_WAIVE_REQUIRES_ADMIN", "true").strip().lower() not in ("false", "0", "no")


EXTEND_MAX_DAYS = 30


@router.post("/extend")
def extend_stay(data: ExtendStayRequest, db: Session = Depends(get_db),
                user=Depends(require_reception_or_admin)):
    """Extend an in-house guest's stay (v4b2).

    Deliberately a sibling of /reception/shift: dry-run-then-commit, the SERVER prices it and
    the desktop never computes money, and the response carries the same CardEncodeInfo shape
    so the desk reuses EncodeAndRecordAsync untouched.

    Why `checked_in` ONLY:
      * `confirmed` — no room is assigned yet (item.room_id is NULL until check-in), so there
        is no card to re-cut. Changing the dates of a stay that has not started is a booking
        amendment and should re-price through the booking path, not append nights.
      * `checked_out` — the folio is settled AND an invoice has been issued. You cannot append
        to a sequential GST document. There is deliberately no folio-reopen path; the right
        answer to a post-checkout correction is a credit note, which is separate work.
    """
    try:
        # ⚠️ No joinedload here. `FOR UPDATE` + an outer join makes Postgres raise
        # "FOR UPDATE cannot be applied to the nullable side of an outer join". Lock the
        # booking row on its own; guest / booking_items lazy-load afterwards.
        booking = (db.query(Booking)
                     .filter(Booking.booking_id == data.booking_id)
                     .with_for_update().first())
        if not booking:
            raise HTTPException(status_code=404, detail="Booking not found")
        if booking.status != "checked_in":
            raise HTTPException(
                status_code=409,
                detail=f"Only an in-house stay can be extended (this one is '{booking.status}')")

        old_co = booking.check_out
        new_co = data.new_check_out
        # v7u: the check-out moment this extension replaces (the check-out summary counts a payment in
        # the hour before it as Balance - owner, 17 Oct)
        try:
            _moment_before = booking_checkout_moment(booking)
        except Exception:
            _moment_before = None

        # v6e: the extra nights are posted by room_posting, which puts each room's night on that
        # room's own bill when the stay bills per room. This folio is the one the reply quotes a
        # balance from, and `_extend_folios` is what gets recomputed.
        folio = folio_resolver.primary_folio(db, booking)
        if not folio:
            raise HTTPException(status_code=409, detail="No folio for this stay — open it first")

        # Replay guard. `new_check_out` is absolute, so a re-flushed desk outbox row lands
        # here instead of extending a second time.
        if new_co <= old_co:
            return {"booking_id": booking.booking_id, "dry_run": data.dry_run, "already": True,
                    "from_check_out": str(old_co), "to_check_out": str(old_co), "extra_nights": 0,
                    "items": [], "quoted_amount": 0.0, "applied_amount": 0.0,
                    "requires_reason": False, "requires_admin": _extend_waive_requires_admin(),
                    "folio_id": folio.id, "folio_balance_before": float(folio.balance or 0),
                    "folio_balance_after": float(folio.balance or 0),
                    "grand_total_before": float(booking.grand_total or 0),
                    "grand_total_after": float(booking.grand_total or 0),
                    "posted_charge_ids": [], "superseded_card_ids": [],
                    "card_reencode_required": bool(booking.card_reencode_required),
                    "cards": []}
        if (new_co - old_co).days > EXTEND_MAX_DAYS:
            raise HTTPException(status_code=400,
                                detail=f"An extension is capped at {EXTEND_MAX_DAYS} nights "
                                       f"— create a new booking for a longer stay")

        # An invoice already raised mid-stay freezes the folio. Say WHICH one, so the desk
        # knows what to do instead of reading the generic "already invoiced".
        inv = _get_invoice(db, folio.id)
        if folio.status != "open" or inv:
            raise HTTPException(
                status_code=409,
                detail=(f"Invoice {inv.invoice_no} has already been raised for this stay — an "
                        f"extension cannot be added to an issued tax invoice. Settle and "
                        f"re-book, or have an admin void the invoice first."
                        if inv else "Folio is not open — an extension cannot be posted"))

        # ---- capacity for the EXTRA nights only, per distinct room type ----------------
        # Rooms are assigned at check-in, so a future reservation holds no room_id: type-level
        # capacity is the right check. The row locks close the race with a check-in happening
        # right now. `booked_qty` counts this booking's own items, but only for ranges that
        # overlap [old_co, new_co) — which this stay currently does not.
        need = {}
        for item in booking.booking_items:
            need[item.room_type_id] = need.get(item.room_type_id, 0) + int(item.quantity or 1)
        for rt_id, qty in need.items():
            rt = db.query(RoomType).filter(RoomType.room_type_id == rt_id).first()
            name = rt.name if rt else f"type {rt_id}"
            # v8z.12: a date block closes the website only - an in-house guest can still extend
            # v7f not itself; b5 an unconfirmed OTA guest's night; v7b alternates; v7v night by night
            free = int(availability.free_rooms(db, rt_id, old_co, new_co, total=(rt.total_rooms if rt else 0),
                                               lock=True, exclude_booking_id=booking.booking_id,
                                               exclude_ota_booking_id=booking.ota_booking_id)["available"])
            if free < qty and availability.overbook_room(rt, user, qty - free):
                # v8m (owner): overbooking switched on for this type - the desk arranges the room
                write_audit(db, user, "booking.overbooked", "booking", booking.booking_id,
                            after={"lines": [{"room_type": name, "rooms": qty - max(0, free),
                                              "night": f"{old_co} to {new_co}"}], "extension": True},
                            client="desktop")
            elif free < qty:
                raise HTTPException(
                    status_code=409,
                    detail=f"No {name} capacity for {old_co:%d-%m-%Y} to {new_co:%d-%m-%Y} "
                           f"— a future reservation needs it")
        for item in booking.booking_items:
            if item.room_id:
                db.query(Room).filter(Room.room_id == item.room_id).with_for_update().first()

        # ---- price the extra nights (server-side, always) ------------------------------
        room_posting.assert_nights_identifiable(db, folio.id)
        # v8x (owner, 8 Nov): extending a COMPLIMENTARY stay was free automatically, with no approval -
        # any receptionist could give away nights. The extra nights are now priced like any stay's, so
        # reception charges them; giving them free is the existing waive (admin login, with a reason).
        comped = room_posting._is_comped(booking)
        preview = room_posting.post_room_nights(
            db, booking, folio, old_co, new_co, user=user,
            posting_reason=room_posting.REASON_EXTEND,
            price_mode=room_posting.PRICE_QUOTE, recompute=False, charge_comp=True)
        quoted = float(preview["amount"])
        applied = quoted if data.applied_amount is None else round(float(data.applied_amount), 2)
        # v7c (owner): reception cannot change the extension charge
        if data.applied_amount is not None and applied != round(quoted, 2) and user.get("role") != "admin":
            raise HTTPException(status_code=403,
                                detail=f"The extension charge (₹{quoted:,.2f}) is set by the hotel's rates - only an admin can change it")

        if applied > quoted:
            raise HTTPException(
                status_code=400,
                detail=f"An extension cannot be charged above the quoted ₹{quoted:,.2f} "
                       f"— extra charges belong on the folio")
        if applied != quoted and not data.reason:
            raise HTTPException(status_code=400,
                                detail="Charging something other than the quoted amount needs a reason")
        if applied < quoted and _extend_waive_requires_admin() and user.get("role") != "admin":
            raise HTTPException(status_code=403,
                                detail="Charging less than the quoted amount requires an admin login")
        # Giving the extra nights away entirely is a comp in all but name.
        needs_owner_otp = (applied == 0 and quoted > 0 and data.applied_amount is not None
                           and not comped
                           and app_settings.get_fraud_config(db).get("comp_otp_required"))

        balance_before = float(folio.balance or 0)
        grand_before = float(booking.grand_total or 0)

        # v6m.12 (owner): the overstay sweep already charged the night before the current check-out
        # and moved the check-out; staff then used Extend just to get a new key card and the guest
        # paid that night twice in effect (prod #417, #534, #543). Say so before anything is charged.
        _ov = (db.query(FolioCharge).join(Folio, Folio.id == FolioCharge.folio_id)
               .filter(Folio.booking_id == booking.booking_id, FolioCharge.type == "room",
                       FolioCharge.posting_reason == room_posting.REASON_OVERSTAY,
                       FolioCharge.void == False,  # noqa: E712
                       FolioCharge.charge_date == old_co - timedelta(days=1))
               .order_by(FolioCharge.id.desc()).first())
        overstay_night = ({"night": str(_ov.charge_date), "amount": float(_ov.amount or 0)}
                          if _ov is not None else None)
        if data.dry_run:
            resp = {
                "booking_id": booking.booking_id, "dry_run": True, "already": False,
                "from_check_out": str(old_co), "to_check_out": str(new_co),
                "extra_nights": (new_co - old_co).days,
                "overstay_night_charged": overstay_night,
                "items": preview["per_item"],
                "quoted_amount": quoted, "applied_amount": None,
                # v7n: the extra persons' nights are added with the room nights (not in the quote)
                "extra_person_amount": float(preview.get("extra_person_amount") or 0),
                "comped": comped,
                "requires_reason": applied != quoted,
                "requires_admin": _extend_waive_requires_admin(),
                # Told to the desk up front so it can show the approval panel BEFORE the
                # receptionist presses Extend, rather than after a rejected submit. (The
                # room-shift flow lacks this and the desk has to fail first to find out.)
                "requires_owner_otp": bool(needs_owner_otp),
                "folio_id": folio.id,
                "folio_balance_before": balance_before,
                "folio_balance_after": round(balance_before + applied + float(preview.get("extra_person_amount") or 0), 2),
                "grand_total_before": grand_before,
                "grand_total_after": round(grand_before + applied, 2),
                "posted_charge_ids": [], "superseded_card_ids": [],
                "card_reencode_required": True, "cards": [],
            }
            db.rollback()          # releases the row locks; nothing was mutated
            return resp

        # ---- commit (one transaction) ---------------------------------------------------
        db.rollback()   # drop the preview's uncommitted rows, then post for real
        # Re-lock after the rollback (see the note above on FOR UPDATE + outer joins).
        booking = (db.query(Booking)
                     .filter(Booking.booking_id == data.booking_id).with_for_update().first())
        folio = folio_resolver.primary_folio(db, booking)

        # ⚠️ Consume the owner code AFTER that rollback, never before it. consume_otp only
        # flushes — it joins the caller's transaction so the code is spent only if the action
        # commits — so consuming it during the pricing pass would have been undone by the very
        # rollback that discards the preview rows, leaving a "used" code still reusable.
        # Here it is inside the transaction that actually commits: a bad code still costs
        # nothing, and a good one is spent exactly once.
        if needs_owner_otp:
            consume_otp(db, data.owner_otp_id, data.owner_otp_code, "extend_waive", user)

        result = room_posting.post_room_nights(
            db, booking, folio, old_co, new_co, user=user,
            posting_reason=room_posting.REASON_EXTEND,
            price_mode=room_posting.PRICE_QUOTE, charge_comp=True,   # v8x
            override_total=(None if data.applied_amount is None else applied),
            # v6c: price the extra nights for the rooms being extended only. `only_items` has
            # existed since v5n for exactly this - a subset of the stay's rooms.
            only_items=sorted({i.booking_item_id
                               for i in target_items(booking, getattr(data, "room_ids", None))}),
            recompute=False)

        # Keep booking + item money in step with the folio. `grand_total` is read by the desk
        # board, the folio list, loyalty accrual, the agent-commission report and the OTA
        # payout snapshot — letting it drift from the folio breaks all of them quietly.
        if applied and not comped:
            per_item_amt = {p["booking_item_id"]: p["amount"] for p in result["per_item"]}
            added_base = 0.0
            for item in booking.booking_items:
                add = float(per_item_amt.get(item.booking_item_id, 0) or 0)
                if not add:
                    continue
                gstp = float(db.query(RoomType.gst_percent).filter(
                    RoomType.room_type_id == item.room_type_id).scalar() or 0)
                base = round(add / (1 + gstp / 100), 2)
                added_base = round(added_base + base, 2)
                item.base_amount = round(float(item.base_amount or 0) + base, 2)
                item.gst_amount = round(float(item.gst_amount or 0) + (add - base), 2)
                item.total_amount = round(float(item.total_amount or 0) + add, 2)
            booking.base_amount = round(float(booking.base_amount or 0) + added_base, 2)
            booking.gst_amount = round(float(booking.gst_amount or 0) + (applied - added_base), 2)
            booking.total_amount = round(float(booking.total_amount or 0) + applied, 2)
            booking.grand_total = round(float(booking.grand_total or 0) + applied, 2)

        # `original_check_out` records what the guest BOOKED. Set once, never overwritten —
        # check_out itself keeps moving, and v4b3's runaway guard reads this.
        if booking.original_check_out is None:
            booking.original_check_out = old_co
        # v6c: move the departure of the rooms being extended, then let the booking follow. One room
        # can stay an extra night while the rest leave as booked; `sync_booking_from_items` sets
        # booking.check_out to the LATEST of them, so availability and the overstay sweep still see
        # the stay as occupied for as long as anybody is in it.
        for _it in target_items(booking, getattr(data, "room_ids", None)):
            if _it.original_check_out is None:
                _it.original_check_out = _it.check_out or old_co
            _it.check_out = new_co
            _it.checkout_extended_until = None
        sync_booking_from_items(booking)
        booking.card_reencode_required = True
        # v5m: a night extension supersedes any hourly one — the clock runs from the stay anchor
        # again over the new number of nights.
        booking.checkout_extended_until = None

        # v6f: ONLY the rooms being extended. Their window moved, so their cards must be re-cut;
        # every other room's card is still correct, and killing it locks a guest out over a change
        # that had nothing to do with them. (Room shift has filtered by room since v4b7; extend
        # never did, so extending room 103 sent rooms 101 and 102 back to the desk.)
        _extended_room_ids = {i.room_id for i in
                              target_items(booking, getattr(data, "room_ids", None)) if i.room_id}
        cards = [c for c in db.query(CardIssuance).filter(
            CardIssuance.booking_id == booking.booking_id,
            CardIssuance.status == "active").all()
            if not _extended_room_ids or c.room_id in _extended_room_ids]
        for c in cards:
            c.status = "superseded"      # frees the max_cards slot for the re-cut
        superseded_ids = [c.id for c in cards]

        recompute_stay(db, booking)   # v6e: every bill on the stay
        db.commit()

        write_audit(db, user, "reception.extend", "booking", booking.booking_id,
                    before={"check_out": str(old_co), "grand_total": grand_before,
                            "folio_balance": balance_before,
                            "checkout_at": _moment_before.isoformat() if _moment_before else None},
                    after={"check_out": str(new_co), "extra_nights": (new_co - old_co).days,
                           "quoted_amount": quoted, "applied_amount": applied,
                           "comped": comped, "reason": data.reason,
                           "posted_charge_ids": result["posted"],
                           "superseded_card_ids": superseded_ids,
                           "grand_total": float(booking.grand_total or 0),
                           "folio_balance": float(folio.balance or 0),
                           "client_ref": data.client_ref},
                    client="desktop", commit=True)

        # Card payloads are built AFTER check_out moved, so valid_to is the new window.
        # Best-effort by design: the extension is ALREADY COMMITTED at this point, so a room
        # the encoder cannot address (a non-numeric or out-of-range room number) must not turn
        # a successful extension into a 500. The stay stays flagged card_reencode_required, and
        # staff cut the key from the Cards screen instead.
        valid_from, valid_to = _card_window(booking)     # the stay's own window, for the response
        card_payloads = []
        for item in booking.booking_items:
            if not item.room_id:
                continue
            _vf, _vt = _card_window(booking, item)   # v6f: this room's clock, not the stay's
            room = db.query(Room).filter(Room.room_id == item.room_id).first()
            # v5n: a key-lock room has a metal key and nothing to encode — skip it, exactly as
            # check-in (_checkin_response) and /extend-hours already do. Without this a mixed
            # card/key multi-room stay showed the desk a card task it could never satisfy.
            if not room or room.lock_type == "key":
                continue
            try:
                card_payloads.append(_encode_payload(db, item, room, _vf, _vt))
            except HTTPException as e:
                logger.error(f"extend: no card payload for room {room.room_number} "
                             f"(booking {booking.booking_id}): {e.detail}")

        return {
            "booking_id": booking.booking_id, "dry_run": False, "already": False,
            "from_check_out": str(old_co), "to_check_out": str(new_co),
            "extra_nights": (new_co - old_co).days,
            "items": result["per_item"],
            "quoted_amount": quoted, "applied_amount": applied, "comped": comped,
            "requires_reason": applied != quoted,
            "requires_admin": _extend_waive_requires_admin(),
            "requires_owner_otp": bool(needs_owner_otp),
            "folio_id": folio.id,
            "folio_balance_before": balance_before,
            "folio_balance_after": float(folio.balance or 0),
            "grand_total_before": grand_before,
            "grand_total_after": float(booking.grand_total or 0),
            "posted_charge_ids": result["posted"],
            "superseded_card_ids": superseded_ids,
            "card_reencode_required": True,
            "cards": card_payloads,
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        logger.error(f"extend_stay failed: {e}", exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="Extend stay failed")


@router.post("/extend-hours")
def extend_hours(data: ExtendHoursRequest, db: Session = Depends(get_db),
                 user=Depends(require_reception_or_admin)):
    """v5m — late checkout by the hour, priced by the admin's hourly-extension rule.

    Sibling of /extend (dry-run then commit, server prices, same card payload shape), but the
    unit is HOURS: `until = current checkout moment + hours`. The rule decides free / fee /
    refuse ("beyond N h counts as a night — extend by a night instead"). Can be requested any
    time during the stay, before or after the checkout moment, until an invoice exists.
    The fee is a folio `room` line at the room GST %, so it prints on the invoice; the event
    is recorded in stay_events for the arrival-exceptions report."""
    try:
        booking = (db.query(Booking)
                     .filter(Booking.booking_id == data.booking_id)
                     .with_for_update().first())
        if not booking:
            raise HTTPException(status_code=404, detail="Booking not found")
        if booking.status != "checked_in":
            raise HTTPException(
                status_code=409,
                detail=f"Only an in-house stay can be extended (this one is '{booking.status}')")
        folio = folio_resolver.primary_folio(db, booking)
        if not folio:
            raise HTTPException(status_code=409, detail="No folio for this stay — open it first")
        inv = _get_invoice(db, folio.id)
        if folio.status != "open" or inv:
            raise HTTPException(
                status_code=409,
                detail=(f"Invoice {inv.invoice_no} has already been raised for this stay — "
                        f"an extension cannot be added to an issued tax invoice."
                        if inv else "Folio is not open — an extension cannot be posted"))

        current = booking_checkout_moment(booking)
        # Replay guard: the desk sends the `until` it previewed; if the stay already ends there
        # (or later) this is a re-flush, not a second extension.
        if data.until and booking.checkout_extended_until and booking.checkout_extended_until >= data.until:
            return {"booking_id": booking.booking_id, "dry_run": data.dry_run, "already": True,
                    "from": current.isoformat(), "until": booking.checkout_extended_until.isoformat(),
                    "hours": 0, "quoted_amount": 0.0, "applied_amount": 0.0, "refused": None,
                    "folio_id": folio.id, "folio_balance_before": float(folio.balance or 0),
                    "folio_balance_after": float(folio.balance or 0), "posted_charge_ids": [],
                    "superseded_card_ids": [], "card_reencode_required": bool(booking.card_reencode_required),
                    "cards": [], "requires_owner_otp": False, "requires_reason": False}

        rules = arrival_rules.load_rules(db)
        comp = room_posting._is_comped(booking)
        # v5n: only the rooms staying late are charged (the desk ticks them); the percent base and the
        # fixed multiplier both follow that selection.
        selection = _fee_selection(db, booking, data.room_ids)
        charged_items = [item for item, _rid in selection]
        rooms_charged = len(selection)
        total_rooms = sum(max(1, int(i.quantity or 1)) for i in booking.booking_items) or 1
        rate = _night_rate(db, booking, selection)
        ev = arrival_rules.evaluate_extension(rules, booking.booking_source or "direct", current,
                                              data.hours, rate, comp, rooms=rooms_charged,
                                              ac_flags=_selection_ac_flags(db, selection))
        if ev["refused"]:
            raise HTTPException(status_code=400, detail=f"Cannot extend by {data.hours} h: {ev['refused']}")
        until = ev["until"]
        quoted = float(ev["charge"])
        applied = quoted if data.applied_amount is None else round(float(data.applied_amount), 2)
        changed = data.applied_amount is not None and applied != quoted
        if changed and not data.dry_run and not (data.reason or "").strip():
            raise HTTPException(status_code=400,
                                detail="Charging something other than the rule's fee needs a reason")
        needs_approval = (not ev["exempt"]) and arrival_rules.needs_approval(
            ev["rule"], quoted, data.applied_amount)
        is_admin = user.get("role") == "admin"
        # v7c (owner): reception cannot change the late-checkout charge
        if changed and not is_admin:
            raise HTTPException(status_code=403,
                                detail=f"The late-checkout charge (₹{quoted:,.2f}) is set by the hotel's rates - only an admin can change it")
        balance_before = float(folio.balance or 0)
        rooms_note = ("" if rooms_charged >= total_rooms
                      else f" · {rooms_charged} of {total_rooms} rooms")
        _gst_note = (f" (AC / non-AC rate + {arrival_rules.fee_gst_percent(ev['rule']) or 0:g}% GST)"
                     if ev["basis"] == "ac_split" else "")
        text = (f"Late checkout +{data.hours} h (until {until:%H:%M %d %b}){rooms_note}"
                + (" — complimentary" if ev["exempt"] else
                   (" — free" if quoted == 0 else f" — ₹{quoted:,.2f}{_gst_note}"
                    if _gst_note else f" — ₹{quoted:,.0f}")))

        if data.dry_run:
            db.rollback()
            return {"booking_id": booking.booking_id, "dry_run": True, "already": False,
                    "from": current.isoformat(), "until": until.isoformat(), "hours": data.hours,
                    "quoted_amount": quoted, "applied_amount": None, "basis": ev["basis"],
                    "exempt": ev["exempt"], "text": text, "refused": None,
                    "rooms_charged": rooms_charged, "total_rooms": total_rooms,
                    "charged_room_ids": [rid for _i, rid in selection if rid],
                    "rule": {k: v for k, v in ev["rule"].items() if k != "sources"},
                    "requires_reason": changed, "requires_owner_otp": bool(needs_approval and not is_admin),
                    "requires_admin": False,
                    "folio_id": folio.id, "folio_balance_before": balance_before,
                    "folio_balance_after": round(balance_before + applied, 2),
                    "posted_charge_ids": [], "superseded_card_ids": [],
                    "card_reencode_required": True, "cards": []}

        approval = "none"
        if needs_approval:
            if is_admin:
                approval = "admin"
            else:
                consume_otp(db, data.owner_otp_id, data.owner_otp_code, "extend_hours", user)
                approval = "owner_otp"

        # v5n: one fee line and one event PER ROOM staying late, each at that room's own GST slab.
        uid = _resolve_user_id(db, user)
        sel_rooms = [db.query(Room).filter(Room.room_id == rid).first() if rid else None
                     for _item, rid in selection]
        charge_id = None
        events = []
        if applied > 0 and not ev["exempt"]:
            # v6l: an ac_split rule prices each room at its own AC / non-AC rate and GST slab.
            lines = _fee_lines(db, ev["rule"], selection, applied,
                               "override" if changed else ev["basis"])
            for (item, _rid), room, (amount, line_gst) in zip(selection, sel_rooms, lines):
                label = f" — Room {room.room_number}" if room else ""
                # v6e: the late-checkout fee is that room's, so it goes on that room's bill.
                _fee_folio = folio_resolver.folio_for_item(db, booking, item) or folio
                charge = FolioCharge(
                    folio_id=_fee_folio.id, type="room",
                    description=f"Late checkout +{data.hours} h{label} (until {until:%H:%M %d %b})",
                    qty=1, unit_price=amount, amount=amount,
                    gst_percent=(line_gst if line_gst is not None else _item_gst_percent(db, item)),
                    posted_by=uid, charge_date=current.date(),
                    posting_reason="extend_hours", room_id=room.room_id if room else None)
                db.add(charge)
                db.flush()
                charge_id = charge_id or charge.id
                events.append((room, charge.id, amount))
            booking.grand_total = round(float(booking.grand_total or 0) + applied, 2)
            booking.total_amount = round(float(booking.total_amount or 0) + applied, 2)
        if not events:
            events = [(next((r for r in sel_rooms if r), None), None, 0.0)]
        snapshot = arrival_rules.rule_snapshot({**ev["rule"], "quoted": quoted, "reason": data.reason,
                                                "rooms_charged": rooms_charged,
                                                "total_rooms": total_rooms})
        for room, cid, amount in events:
            db.add(StayEvent(
                booking_id=booking.booking_id, kind="hourly_extension",
                room_id=room.room_id if room else None,
                expected_at=current, actual_at=until, deviation_minutes=data.hours * 60,
                hours=data.hours,
                charge_amount=amount if not ev["exempt"] else 0,
                charge_basis="override" if changed else ev["basis"],
                rule_json=snapshot, approval=approval,
                approved_by=uid if approval != "none" else None,
                folio_charge_id=cid, created_by=uid))

        booking.checkout_extended_until = until
        booking.card_reencode_required = True
        # v6f: ONLY the rooms being extended. Their window moved, so their cards must be re-cut;
        # every other room's card is still correct, and killing it locks a guest out over a change
        # that had nothing to do with them. (Room shift has filtered by room since v4b7; extend
        # never did, so extending room 103 sent rooms 101 and 102 back to the desk.)
        _extended_room_ids = {i.room_id for i in
                              target_items(booking, getattr(data, "room_ids", None)) if i.room_id}
        cards = [c for c in db.query(CardIssuance).filter(
            CardIssuance.booking_id == booking.booking_id,
            CardIssuance.status == "active").all()
            if not _extended_room_ids or c.room_id in _extended_room_ids]
        for c in cards:
            c.status = "superseded"
        superseded_ids = [c.id for c in cards]
        recompute_stay(db, booking)   # v6e: every bill on the stay
        db.commit()

        write_audit(db, user, "reception.extend_hours", "booking", booking.booking_id,
                    before={"checkout_at": current.isoformat(), "folio_balance": balance_before},
                    after={"until": until.isoformat(), "hours": data.hours, "quoted_amount": quoted,
                           "applied_amount": applied, "basis": ev["basis"], "approval": approval,
                           "rooms_charged": rooms_charged, "total_rooms": total_rooms,
                           "reason": data.reason, "folio_charge_id": charge_id,
                           "superseded_card_ids": superseded_ids,
                           "folio_balance": float(folio.balance or 0), "client_ref": data.client_ref},
                    client="desktop", commit=True)

        valid_from, valid_to = _card_window(booking)     # the stay's own window, for the response
        card_payloads = []
        for item in booking.booking_items:
            if not item.room_id:
                continue
            _vf, _vt = _card_window(booking, item)   # v6f: this room's clock, not the stay's
            room = db.query(Room).filter(Room.room_id == item.room_id).first()
            if room and room.lock_type != "key":
                try:
                    card_payloads.append(_encode_payload(db, item, room, _vf, _vt))
                except HTTPException as e:
                    logger.error(f"extend-hours: no card payload for room {room.room_number}: {e.detail}")

        return {"booking_id": booking.booking_id, "dry_run": False, "already": False,
                "from": current.isoformat(), "until": until.isoformat(), "hours": data.hours,
                "quoted_amount": quoted, "applied_amount": applied, "basis": ev["basis"],
                "exempt": ev["exempt"], "text": text, "refused": None,
                "rooms_charged": rooms_charged, "total_rooms": total_rooms,
                "requires_reason": changed, "requires_owner_otp": False, "requires_admin": False,
                "folio_id": folio.id, "folio_balance_before": balance_before,
                "folio_balance_after": float(folio.balance or 0),
                "posted_charge_ids": [charge_id] if charge_id else [],
                "superseded_card_ids": superseded_ids,
                "card_reencode_required": True, "cards": card_payloads}
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        logger.error(f"extend_hours failed: {e}", exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="Hourly extension failed")


COMP_VOID_PREFIX = "Complimentary"


def _comp_waivable(charge, mode: str) -> bool:
    """Which existing folio lines a comp waives. `room` waives the room nights only; `all`
    waives every charge. Payment credits are NEVER touched — an advance was really paid, and
    making a stay free does not un-take the guest's money."""
    if charge.type in ("payment", "discount"):
        return False
    return charge.type == "room" if mode == "room" else True


def _comp_apply(db, booking, folio, mode: str, reason: str, user) -> list:
    """Waive the charges already on the folio (a comp set AFTER check-in).

    ⚠️ This voids rather than deletes, so the folio shows the original lines struck through
    with their reversals — NOT an empty bill. There is no way to have both an audit trail and
    a literally empty folio for a retro-comp, and `folio.py` is built on "void never hard-
    deletes". The reversals are `void=True`, so they are excluded from `_active_charges`,
    `_invoice_totals` and every report; only the folio detail screen shows them.
    """
    waived = []
    for c in _active_charges(db, folio.id):
        if _comp_waivable(c, mode):
            _void_charge_row(db, c, f"{COMP_VOID_PREFIX} — {reason}", user)
            waived.append(c.id)
    return waived


def _comp_restore(db, booking, folio, user) -> list:
    """Un-waive what a comp waived (clearing a comp).

    ⚠️ Reinstates the ORIGINAL lines rather than posting new ones. The v4b1 unique index keeps
    a voided night's (booking_item, date) slot occupied on purpose — that is what stops the
    overstay sweep re-billing a reversed night — so a fresh post would collide. Un-voiding is
    also the truthful record: the charge always existed and was waived for a while.
    The reversal rows stay as history; they are `void=True` so they affect no total.
    """
    restored = []
    rows = (db.query(FolioCharge)
              .filter(FolioCharge.folio_id == folio.id,
                      FolioCharge.void == True,                      # noqa: E712
                      FolioCharge.reversal_of_id.is_(None),
                      FolioCharge.void_reason.ilike(f"{COMP_VOID_PREFIX}%"))
              .all())
    for c in rows:
        c.void = False
        c.void_reason = None
        restored.append(c.id)
    return restored


@router.post("/bookings/{booking_id}/complimentary")
def set_complimentary(booking_id: int, data: ComplimentaryRequest,
                      db: Session = Depends(get_db), user=Depends(require_reception_or_admin)):
    """Make a stay complimentary — or take that away again (v4b6).

    `all` = room rent AND every folio extra are free. `room` = room rent free, extras billed.
    Charges are **suppressed**, not discounted: posting a taxable line and discounting it 100%
    would create an output-tax liability on a supply with no consideration, so the GST reports
    would be wrong. The cost is that ADR/RevPAR understate — `comp_room_value` on the sales
    report is what answers "how much did we give away?".

    ⚠️ **Clearing needs the owner's code too**, not just setting. Un-gated clearing would let
    someone comp a stay, post charges against the free flag, then un-comp — laundering a
    discount through a route with no floor and no approval.
    """
    try:
        booking = (db.query(Booking).filter(Booking.booking_id == booking_id)
                     .with_for_update().first())
        if not booking:
            raise HTTPException(status_code=404, detail="Booking not found")
        if booking.status not in ("confirmed", "checked_in"):
            raise HTTPException(
                status_code=409,
                detail=f"A '{booking.status}' stay cannot be made complimentary — the bill is "
                       f"closed. Refund or credit it instead.")

        # v6e: making a stay complimentary voids the charges on EVERY bill it has.
        _folios = folio_resolver.folios_for_booking(db, booking.booking_id)
        folio = _folios[0] if _folios else None
        invoice = next((inv for inv in (_get_invoice(db, f.id) for f in _folios) if inv), None)
        if invoice:
            raise HTTPException(
                status_code=409,
                detail=f"Invoice {invoice.invoice_no} has already been raised for this stay — "
                       f"a tax invoice cannot be retro-comped.")

        old_mode = getattr(booking, "comp_mode", "none") or "none"
        if data.mode == old_mode:
            raise HTTPException(status_code=409, detail=f"This stay is already '{old_mode}'")

        if app_settings.get_fraud_config(db).get("comp_otp_required"):
            consume_otp(db, data.owner_otp_id, data.owner_otp_code, "booking_complimentary", user)

        before = {"comp_mode": old_mode,
                  "folio_balance": float(folio.balance or 0) if folio else None}
        waived, restored = [], []

        if data.mode == "none":
            if folio:
                restored = _comp_restore(db, booking, folio, user)
            booking.comp_mode = "none"
            booking.comp_reason = None
            booking.comp_by = None
            booking.comp_at = None
            booking.comp_otp_id = None
            # A comp set BEFORE check-in suppressed the nights entirely, so there may be
            # nothing to restore — post whatever is missing. post_room_nights skips the slots
            # that already exist (including the ones just un-voided).
            if folio and booking.status == "checked_in":
                try:
                    room_posting.post_room_nights(
                        db, booking, folio, booking.check_in, booking.check_out, user=user,
                        posting_reason=room_posting.REASON_CHECKIN,
                        price_mode=room_posting.PRICE_BOOKING_SPLIT, recompute=False)
                except Exception as e:
                    logger.warning(f"comp clear: re-posting nights failed for {booking_id}: {e}")
        else:
            booking.comp_mode = data.mode
            booking.comp_reason = data.reason
            booking.comp_by = _resolve_user_id(db, user)
            booking.comp_at = datetime.now()
            booking.comp_otp_id = data.owner_otp_id
            if folio:
                waived = _comp_apply(db, booking, folio, data.mode, data.reason, user)

        advance_to_refund = 0.0
        if folio:
            recompute_stay(db, booking)   # v6e: every bill on the stay
            # A comped stay that took an advance now has a NEGATIVE balance, and checkout
            # correctly refuses to settle an overpayment. Tell the desk now, while the guest
            # is still reachable, rather than letting it surface at checkout.
            bal = float(folio.balance or 0)
            advance_to_refund = round(-bal, 2) if bal < 0 else 0.0
        db.commit()

        write_audit(db, user, "reception.complimentary", "booking", booking.booking_id,
                    before=before,
                    after={"comp_mode": booking.comp_mode, "reason": data.reason,
                           "waived_charge_ids": waived, "restored_charge_ids": restored,
                           "otp_id": data.owner_otp_id,
                           "grand_total": float(booking.grand_total or 0),
                           "folio_balance": float(folio.balance or 0) if folio else None,
                           "advance_to_refund": advance_to_refund},
                    client="desktop", commit=True)

        return {"booking_id": booking.booking_id,
                "comp_mode": booking.comp_mode,
                "reason": booking.comp_reason,
                "waived_charges": len(waived),
                "restored_charges": len(restored),
                "folio_id": folio.id if folio else None,
                "folio_balance": float(folio.balance or 0) if folio else None,
                "grand_total": float(booking.grand_total or 0),
                "advance_to_refund": advance_to_refund}
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        logger.error(f"set_complimentary failed: {e}", exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="Could not change the complimentary status")


def _free_rooms_of_type(db, room_type_id: int, exclude_room_ids=()) -> list:
    """Physically vacant, active, unheld rooms of a given type — right now."""
    rows = (db.query(Room)
              .filter(Room.room_type_id == room_type_id,
                      Room.is_active == True,               # noqa: E712
                      Room.status == "vacant")
              .order_by(*ordering.room_number_key(Room.room_number)).all())
    out = []
    for r in rows:
        if r.room_id in exclude_room_ids:
            continue
        held = (db.query(BookingItem).join(Booking)
                  .filter(BookingItem.room_id == r.room_id,
                          BookingItem.checked_out_at.is_(None),   # v8z.8: this ROOM has not left
                          Booking.status == "checked_in").first())
        if not held:
            out.append(r)
    return out


def _assert_booked_type_sold_out(db, item, room):
    """⛔ An alternate-type sale is only allowed when the BOOKED type has genuinely run out.

    The owner was explicit: Room 47 may be let as a Triple Non-A/C, but only when there is no
    actual Triple Non-A/C left. This is checked BEFORE any approval is requested, so an owner
    code is never even created for a swap made out of convenience — there is nothing to
    rubber-stamp, and no habit of asking forms.

    It also bounds the known availability drift: an alternate sale can now only happen on a
    date when that type was fully booked anyway.
    """
    free = _free_rooms_of_type(db, item.room_type_id)
    if free:
        names = ", ".join(r.room_number for r in free[:5])
        booked_name = item.room_type.name if item.room_type else f"type {item.room_type_id}"
        raise HTTPException(
            status_code=409,
            detail=(f"Room {room.room_number} is not a {booked_name}, and you do not need it — "
                    f"{booked_name} {'rooms' if len(free) > 1 else 'room'} {names} "
                    f"{'are' if len(free) > 1 else 'is'} free. Assign one of those. Selling a "
                    f"room as its alternate type is only for when the booked type has run out."))


def _alt_sale_context(db, booking, item, room) -> dict:
    """The action-specific half of the owner's approval text for an alternate-type sale.
    The point is that the giveaway is impossible to miss on a phone screen."""
    booked = item.room_type or db.query(RoomType).filter(
        RoomType.room_type_id == item.room_type_id).first()
    physical = db.query(RoomType).filter(
        RoomType.room_type_id == room.room_type_id).first()
    nights = max(1, (booking.check_out - booking.check_in).days)
    b_rate = float(booked.price_per_night or 0) if booked else 0.0
    p_rate = float(physical.price_per_night or 0) if physical else 0.0
    delta = round(p_rate - b_rate, 2)
    return {
        "booked_type": {"room_type_id": item.room_type_id,
                        "name": booked.name if booked else None, "rate_per_night": b_rate},
        "physical_type": {"room_type_id": room.room_type_id,
                          "name": physical.name if physical else None, "rate_per_night": p_rate},
        "delta_per_night": delta,
        "nights": nights,
        "total_delta": round(delta * nights, 2),
    }


def _overstay_fields(db, booking, cfg=None) -> dict:
    """The overstay slice of a board row. Best-effort: a board that fails to load because the
    overstay read-model hiccuped would take the whole front desk down with it."""
    try:
        from services.overstay_billing import overstay_state
        st = overstay_state(db, booking, cfg=cfg)
        return {
            "overdue": st["overdue"],
            "overdue_since": st["due_at"] if st["overdue"] else None,
            "nights_overdue": st["nights_overdue"],
            "auto_charged_nights": st["auto_nights"],
            "auto_charged_amount": st["auto_amount"],
            "card_reencode_required": st["card_reencode_required"],
            "original_check_out": st["original_check_out"],
        }
    except Exception as e:                                    # pragma: no cover - defensive
        logger.warning(f"overstay fields for booking {booking.booking_id} failed: {e}")
        return {}


@router.post("/overstay/{booking_id}/reverse")
def reverse_overstay(booking_id: int, data: ReverseOverstayRequest,
                     db: Session = Depends(get_db), user=Depends(require_reception_or_admin)):
    """Undo an automatically-charged overstay night (v4b3).

    Reception **or** admin, gated by owner approval: the whole point of the OTP is that the
    desk requests it and the OWNER authorises the reversal with the code, so a receptionist
    can run this without an admin login but never alone. Deliberately its own route rather than a gated folio void —
    reversing a night has to void the line, move `check_out` back, decrement `grand_total`
    and re-flag the card, none of which a generic void can express.
    """
    try:
        booking = (db.query(Booking).filter(Booking.booking_id == booking_id)
                     .with_for_update().first())
        if not booking:
            raise HTTPException(status_code=404, detail="Booking not found")
        if booking.status != "checked_in":
            raise HTTPException(status_code=409,
                                detail="Only an in-house stay's overstay charge can be reversed")

        # v6e: the overstay night may have been charged to any of the stay's bills.
        _folios = folio_resolver.folios_for_booking(db, booking.booking_id)
        folio = folio_resolver.primary_folio(db, booking)
        if not folio:
            raise HTTPException(status_code=409, detail="No folio for this stay")
        for _f in _folios:
            _ensure_editable_folio(db, _f)

        # Only the TRAILING night. Reversing a middle one would hole the contiguous-nights
        # invariant that makes the whole posting spine idempotent.
        last_night = booking.check_out - timedelta(days=1)
        if data.night_date != last_night:
            raise HTTPException(
                status_code=409,
                detail=f"Only the most recent auto-charged night can be reversed. "
                       f"Reverse {last_night:%d %b %Y} first.")

        lines = (db.query(FolioCharge)
                   .filter(FolioCharge.folio_id.in_([_f.id for _f in _folios]),
                           FolioCharge.type == "room",
                           FolioCharge.charge_date == data.night_date,
                           FolioCharge.reversal_of_id.is_(None),
                           FolioCharge.void == False)  # noqa: E712
                   .all())
        if not lines:
            raise HTTPException(status_code=404,
                                detail=f"No room charge found for {data.night_date:%d %b %Y}")
        # This route never touches a night the guest actually booked.
        if any(l.posting_reason != room_posting.REASON_OVERSTAY for l in lines):
            raise HTTPException(
                status_code=409,
                detail=f"{data.night_date:%d %b %Y} is a booked night, not an automatic "
                       f"overstay charge — it cannot be reversed here.")

        if app_settings.get_fraud_config(db).get("overstay_reverse_otp_required"):
            consume_otp(db, data.owner_otp_id, data.owner_otp_code, "overstay_reverse", user)

        before = {"check_out": str(booking.check_out),
                  "grand_total": float(booking.grand_total or 0),
                  "folio_balance": float(folio.balance or 0)}

        reversed_amount, reversal_ids = 0.0, []
        for line in lines:
            rev = _void_charge_row(db, line, f"Overstay charge reversed — {data.reason}", user)
            reversed_amount = round(reversed_amount + float(line.amount or 0), 2)
            reversal_ids.append(rev)
            # keep the booking item in step with the folio
            item = db.query(BookingItem).filter(
                BookingItem.booking_item_id == line.booking_item_id).first()
            if item:
                amt = float(line.amount or 0)
                gstp = float(db.query(RoomType.gst_percent).filter(
                    RoomType.room_type_id == item.room_type_id).scalar() or 0)
                base = round(amt / (1 + gstp / 100), 2)
                item.base_amount = round(float(item.base_amount or 0) - base, 2)
                item.gst_amount = round(float(item.gst_amount or 0) - (amt - base), 2)
                item.total_amount = round(float(item.total_amount or 0) - amt, 2)

        booking.check_out = data.night_date
        booking.total_amount = round(float(booking.total_amount or 0) - reversed_amount, 2)
        booking.grand_total = round(float(booking.grand_total or 0) - reversed_amount, 2)
        # The window just got SHORTER, so the guest's card now outlives their stay. That is
        # the direction that actually matters for security.
        booking.card_reencode_required = True

        recompute_stay(db, booking)   # v6e: every bill on the stay
        db.commit()
        db.refresh(folio)

        write_audit(db, user, "reception.overstay_reverse", "booking", booking.booking_id,
                    before=before,
                    after={"check_out": str(booking.check_out),
                           "night_date": str(data.night_date),
                           "amount_reversed": reversed_amount,
                           "charge_ids": [l.id for l in lines],
                           "reversal_ids": [r.id for r in reversal_ids],
                           "otp_id": data.owner_otp_id, "reason": data.reason,
                           "grand_total": float(booking.grand_total or 0),
                           "folio_balance": float(folio.balance or 0)},
                    client="desktop", commit=True)

        return {"booking_id": booking.booking_id,
                "night_date": str(data.night_date),
                "amount_reversed": reversed_amount,
                "check_out": str(booking.check_out),
                "folio_balance": float(folio.balance or 0),
                "grand_total": float(booking.grand_total or 0),
                "card_reencode_required": True}
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        logger.error(f"reverse_overstay failed: {e}", exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="Reversing the overstay charge failed")


# ---- Arrival report (owner, 21 Oct): everyone due on one date, unconfirmed included ----
@router.get("/arrival-report", dependencies=[Depends(require_reception_or_admin)])
def arrival_report(day: str | None = Query(None, alias="date", description="YYYY-MM-DD; default today"),
                   format: str = Query("json"), db: Session = Depends(get_db)):
    """One row per room due on `date`, with an advisory suggested room (services/room_suggest.py).
    `format=pdf` prints it through the same table PDF as every other report."""
    from services.arrival_report import build_arrival_report
    from routers.reports import _export_or_json, _meta
    try:
        d = date.fromisoformat(day) if day else clock.business_today()
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
    data = build_arrival_report(db, d)
    # Printed on paper: short cells, a second line where a cell needs one ("\n" breaks the line).
    cols = ["Exp. in", "Status", "Guest", "Room type", "Suggested", "Source / Ref", "Out", "Nts", "Pax",
            "Total", "Prepaid", "Paid", "Balance"]
    short = {"ota_draft": "OTA draft", "ota_draft_flagged": "OTA draft (flagged)",
             "payment_pending": "payment pending"}

    def _money(v):
        return "" if v is None else f"{v:,.0f}"

    def _out(s_):
        try:
            return f"{date.fromisoformat(s_):%d %b}"
        except (TypeError, ValueError):
            return ""
    rows = []
    for r in data["rows"]:
        status = r["status_label"] + (f"\n{short[r['unconfirmed_reason']]}" if r["unconfirmed_reason"] else "")
        room = (f"In {r['room_number']}" if r["status"] == "arrived"
                else (r["suggested_room"] or "-") + (f"\n{r['suggested_reason']}" if r["suggested_reason"] else ""))
        ref = r["ota_booking_id"] or (f"#{r['booking_id']}" if r["booking_id"] else f"draft {r['draft_id']}")
        rows.append([
            (r["expected_time"] or "") + ("\nOTA" if r["expected_note"] else ""), status,
            (r["guest_name"] or "") + (f"\n{r['phone']}" if r["phone"] else ""),
            (r["room_type_name"] or "") + (f"\n{r['room_index']} of {r['rooms_total']}" if r["rooms_total"] > 1 else ""),
            room, f"{r['agent_name'] or r['source_label']}\n{ref}",
            _out(r["check_out"]), r["nights"] or "", f"{r['adults']}+{r['children']}" if r["money_row"] else "",
            _money(r["grand_total"]), _money(r["prepaid_amount"]), _money(r["paid_total"]), _money(r["balance_due"]),
        ])
    s = data["summary"]
    totals = ["Total", f"{s['unconfirmed_bookings']} unconf.", f"{s['bookings']} bookings", f"{s['rooms']} rooms",
              "", "", "", "", f"{s['adults']}+{s['children']}", "", "", "", _money(s["balance_due"])]
    meta = {"Arrival date": f"{d:%d-%m-%Y}", **_meta()}
    return _export_or_json(format, data, title="Arrival Report", columns=cols, rows=rows,
                           totals_row=totals, meta=meta, filename=f"arrivals-{d}")


# ---- Desk board: arrivals + in-house + vacant rooms (also the desktop's offline cache) ----
@router.get("/board")
def desk_board(db: Session = Depends(get_db), user=Depends(require_reception_or_admin)):
    """v6l.1: built with app_settings read ONCE per build and the per-booking money / card lookups
    fetched in bulk. On production every query is a slow round trip, and the board used to issue
    ~300 of them (87 settings reads, 68 folio + 68 payment lookups, 43 cleaning-card checks for 68
    bookings), which ran past the desk's 20-second timeout: "The request was canceled due to the
    configured HttpClient.Timeout of 20 seconds elapsing". Same output, a handful of queries."""
    with app_settings.settings_cache(db):
        return _build_desk_board(db)


def _build_desk_board(db: Session):
    expire_pending_bookings(db)
    today = date.today()

    # v6l.1: filled in bulk once the board's bookings are known (see _prefetch below). A booking
    # the prefetch did not cover still answers through the original per-booking queries.
    _paid_by_booking: dict = {}
    _folios_by_booking: dict = {}

    def _paid_and_folio(booking_id):
        # v6e: a stay can have more than one bill. The board shows what the WHOLE stay still owes —
        # a desk asking "what does room 12 owe" is asking about a room, and gets that from the
        # folio screen. Reporting only the first folio's balance would have quietly understated
        # every per-room stay on the board the desk works from.
        if booking_id in _folios_by_booking:
            folios = _folios_by_booking[booking_id]
            paid = _paid_by_booking.get(booking_id, 0.0)
        else:
            folios = folio_resolver.folios_for_booking(db, booking_id)
            paid = total_paid(db, booking_id)
        return (paid,
                folios[0].id if folios else None,
                round(sum(float(f.balance or 0) for f in folios), 2) if folios else None)

    def _prefetch(bookings):
        """One query each for the payments, folios and active-card counts of every board row,
        with exactly the filters total_paid / folios_for_booking / _active_cards use."""
        ids = sorted({b.booking_id for b in bookings})
        if not ids:
            return
        for bid, amt in (db.query(Payment.booking_id, func.coalesce(func.sum(Payment.amount), 0))
                         .filter(Payment.booking_id.in_(ids), Payment.status == "paid")
                         .group_by(Payment.booking_id).all()):
            _paid_by_booking[bid] = float(amt or 0)
        for bid in ids:
            _folios_by_booking[bid] = []
        for f in db.query(Folio).filter(Folio.booking_id.in_(ids)).order_by(Folio.id).all():
            _folios_by_booking[f.booking_id].append(f)

    _active_cards_by_room = dict(
        db.query(CardIssuance.room_id, func.count(CardIssuance.id))
        .filter(CardIssuance.status == "active").group_by(CardIssuance.room_id).all())

    # Corporate bill-to (prompt 18 slice 7) — cached per board build, not per row.
    _company_names = {c.id: c.name for c in db.query(Company).all()}

    def _bill_to(b):
        return {"bill_to": b.bill_to or "guest",
                "company_id": b.company_id,
                "company_name": _company_names.get(b.company_id),
                # v4b6: so the desk can chip a free stay before someone asks for money.
                "comp_mode": getattr(b, "comp_mode", "none") or "none",
                "comp_reason": getattr(b, "comp_reason", None)}

    # v4b9 (R9): money the guest already paid the CHANNEL (v4b1). Deliberately not a `Payment`
    # row — the hotel never received it — so `paid_total` alone reads as "owes the whole room
    # rate" on every website/OTA arrival, which is how a guest gets asked to pay twice. `paid`
    # is passed in because the row already summed it; the rule itself lives in payments.py.

    # v5m: arrivals now include a late guest up to and including the check-out date (no re-dating
    # at the desk; the arrival rules decide the stay clock), each row carrying the server-side
    # evaluation the wizard shows. `upcoming` lists the next 7 days for early check-ins.
    _rules = arrival_rules.load_rules(db)
    _now = datetime.now()

    _fd_cfg = app_settings.get_frontdesk_config(db)   # v6f: once for the board, not per row

    # ⚠️ v6h.2: which bookings already hold an identified lead FOR THIS STAY. One query for the
    # whole board rather than one per row. v6g asked `booking.guest.id_number_masked` instead,
    # which is the guest PROFILE and persists between stays - so every returning guest was
    # reported as already identified on a booking nobody had checked into yet, and the wizard
    # duly stopped asking for the ID that the scans gate then refused the check-in for.
    from utils import phone as _ph_mod
    _voucher_phones = voucher_guest_phones(
        db, [r[0] for r in db.query(Booking.booking_id).filter(
            Booking.status.in_(("confirmed", "checked_in")),
            Booking.ota_booking_id.isnot(None)).all()])
    _lead_on_file_ids = {
        row[0] for row in db.query(BookingGuest.booking_id).filter(
            BookingGuest.is_primary.is_(True),
            BookingGuest.id_number_masked.isnot(None)).distinct().all()
    }

    def _arrival_row(b):
        paid, folio_id, folio_balance = _paid_and_folio(b.booking_id)
        _vph = _voucher_phones.get(b.booking_id)
        _shown_phone = guest_display_phone(b)
        try:
            ev = arrival_evaluation(db, b, _now, rules=_rules)
            preview = _arrival_public(ev)
        except Exception as e:  # never let a rules problem hide an arrival
            logger.warning(f"arrival preview failed for booking {b.booking_id}: {e}")
            preview = None
        exp = expected_arrival(b, db)
        # v7b: an OTA booking confirmed into ALTERNATE rooms says so on Arrivals
        _alt = next((p.strip() for p in (b.admin_notes or "").split(";") if "ALTERNATE room" in p), None)
        return {
            "booking_id": b.booking_id,
            "guest_id": b.guest_id,
            "alternate_note": _alt,
            "guest_name": b.display_guest_name or None,
            "phone": _shown_phone,   # v6m: blank for an OTA placeholder
            # v8e: true when that phone is the guest's own number as printed on the voucher (Yatra),
            # so the desk accepts it instead of refusing it as "the number the OTA sent".
            "phone_is_guests": bool(_vph and _shown_phone and _ph_mod.same_number(_shown_phone, _vph)),
            # Website bookings carry a real email; surfaced so the desk pre-fills it at check-in.
            "email": guest_display_email(b),   # v6m: blank for the OTA's own address
            "check_in": str(b.check_in),
            "check_in_time": str(b.check_in_time) if b.check_in_time else None,
            "check_out": str(b.check_out),
            "booking_source": b.booking_source,
            "billing_mode": b.billing_mode,   # v6e
            # v6f: how many guests this booking must identify. The desk seeds its KYC step from
            # this, so an agent's thirty-room group shows ONE row instead of thirty. The server
            # re-resolves the same thing at check-in and that is the one that decides.
            "agent_id": b.agent_id,
            "kyc_scope": _effective_id_scope(db, b, cfg=_fd_cfg),
            # v6g: has this stay's lead already shown an ID? The second car does not need to
            # produce it again, so the wizard shows it rather than demanding it.
            # v6h.2: judged on THIS booking's guest rows, not on the guest's profile.
            "lead_identified": b.booking_id in _lead_on_file_ids,
            "lead_id_masked": ((b.guest.id_number_masked if b.guest else None)
                               if b.booking_id in _lead_on_file_ids else None),
            # v5r: the desk needs the channel reference to recognise (and refuse) the placeholder phone
            # that was stamped from it at check-in.
            "ota_booking_id": b.ota_booking_id,
            "grand_total": float(b.grand_total or 0),
            "paid_total": paid,
            "folio_id": folio_id,
            "folio_balance": folio_balance,
            "adults": int(b.adults or 1),
            "children": int(b.children or 0),
            "expected_arrival_at": exp.isoformat(),
            "is_late": bool(preview and preview["kind"] == "late"),
            "is_early": bool(preview and preview["kind"] == "early"),
            "lapsed": (preview or {}).get("lapsed"),
            "arrival_preview": preview,
            **prepaid_slice(db, b, paid=paid),
            **_bill_to(b),
            # v6c: only the rooms that have NOT arrived. The wizard opens on these, so a family
            # arriving in two cars is checked in twice without ever offering a room that is already
            # occupied by its own booking. A fully-pending booking behaves exactly as before.
            "items": [{
                "booking_item_id": i.booking_item_id,
                "room_type_id": i.room_type_id,
                "room_type_name": i.room_type.name if i.room_type else None,
                "quantity": i.quantity,
            } for i in b.booking_items if i.checked_in_at is None],
            # v6g: ROOMS, not rows. An unsplit 2-room line reported "1".
            "rooms_total": total_rooms(b),
            "rooms_pending": pending_rooms(b),
            "partly_arrived": bool(arrived_items(b)) and bool(pending_items(b)),
            # v6h: the rooms of this booking that ALREADY arrived, in the same shape the in-house
            # board uses. A partly-arrived booking sits on Arrivals owing the rooms still to come,
            # and until now the desk could see the count but not WHICH rooms were already in, when
            # they arrived or when they are due out - so "one row per booking" was the only view
            # there was of a stay that is really several rooms on separate clocks.
            "rooms": sorted([{
                "room_id": i.room.room_id,
                "room_number": i.room.room_number,
                "building": lock_building_floor(i.room)[0],   # v8c: what the desk encodes with
                "floor": lock_building_floor(i.room)[1],
                "lock_room": lock_room_or_none(i.room),       # v8g
                "max_cards": i.room.max_cards,
                "active_cards": int(_active_cards_by_room.get(i.room.room_id, 0)),
                "lock_type": i.room.lock_type,
                "checked_in_at": i.checked_in_at.isoformat(),
                "expected_check_out": booking_checkout_moment(b, item=i).isoformat(),
            } for i in b.booking_items if i.checked_in_at and i.room is not None],
                key=lambda r: ordering.room_number_sort_key(r["room_number"])),
        }

    _arrival_q = db.query(Booking).options(
        joinedload(Booking.guest),
        joinedload(Booking.booking_items).joinedload(BookingItem.room_type),
    ).filter(Booking.status == "confirmed")
    # v6c: a booking is `checked_in` once ANY room has arrived, so Arrivals must also carry the
    # bookings that are only PARTLY in - otherwise the family's second car would vanish from the
    # desk the moment the first one was checked in, which is the F-13 bug in a new shape. The row
    # reports `pending_rooms` so the wizard opens on the rooms that are still to come.
    _part_q = db.query(Booking).options(
        joinedload(Booking.guest),
        joinedload(Booking.booking_items).joinedload(BookingItem.room_type),
    ).filter(Booking.status == "checked_in")
    _arr_b = _arrival_q.filter(
        Booking.check_in <= today, Booking.check_out >= today,
    ).order_by(Booking.check_in, Booking.check_in_time, Booking.booking_id).all()
    _part_b = [b for b in _part_q.filter(
        Booking.check_in <= today, Booking.check_out >= today,
    ).order_by(Booking.check_in, Booking.check_in_time, Booking.booking_id).all()
        if pending_items(b)]
    _up_b = _arrival_q.filter(
        Booking.check_in > today, Booking.check_in <= today + timedelta(days=7),
    ).order_by(Booking.check_in, Booking.check_in_time, Booking.booking_id).all()

    # F-16: the fourth bucket — a reservation nobody ever arrived for, whose window has now closed.
    # It was in NO bucket: `arrivals` requires check_out >= today, `upcoming` requires a future
    # check_in, `inhouse` requires checked_in. So it simply disappeared from the desk while staying
    # `confirmed` in the database and still consuming availability on its dates. The nightly no-show
    # sweep is the only thing that would ever touch it, and that ignores anything before
    # `no_show_from_date`, so a stay that lapses quietly stays confirmed for ever. For an OTA booking
    # that is money: no no-show, no commission dispute, no record.
    # Capped and newest-first — this is a to-do list, not an archive. The row carries the same shape
    # as an arrival so the desk can reuse the card, and both actions it needs (mark no-show, re-date)
    # already exist in routers/booking_lifecycle.py.
    _missed_b = _arrival_q.filter(
        Booking.check_out < today,
    ).order_by(Booking.check_out.desc(), Booking.booking_id.desc()).limit(50).all()
    _in_b = db.query(Booking).options(
        joinedload(Booking.guest),
        joinedload(Booking.booking_items).joinedload(BookingItem.room_type),
    ).filter(Booking.status == "checked_in").order_by(Booking.check_out, Booking.booking_id).all()

    _prefetch(_arr_b + _part_b + _up_b + _missed_b + _in_b)
    arrivals = [_arrival_row(b) for b in _arr_b] + [_arrival_row(b) for b in _part_b]
    upcoming = [_arrival_row(b) for b in _up_b]
    missed = [_arrival_row(b) for b in _missed_b]

    # Read the overstay config ONCE for the whole board rather than per row.
    ov_cfg = app_settings.get_overstay_config(db)

    # v6m.7 (owner): each in-house room's type and RENT PER DAY, from what the stay is actually
    # billed - its per-night folio room charges - so an OTA booking sold at an old voucher rate shows
    # that rate, and an extended night shows the rate it was extended at. One query for the board.
    _in_item_ids = [i.booking_item_id for b in _in_b for i in b.booking_items if i.room_id and i.checked_in_at]
    _rates = {}
    if _in_item_ids:
        _ch = db.query(FolioCharge.id, FolioCharge.booking_item_id, FolioCharge.charge_date,
                       FolioCharge.amount, FolioCharge.qty, FolioCharge.gst_percent,
                       FolioCharge.void, FolioCharge.reversal_of_id).filter(
            FolioCharge.type == "room", FolioCharge.booking_item_id.in_(_in_item_ids)).all()
        _reversed = {c.reversal_of_id for c in _ch if c.reversal_of_id}
        for c in _ch:
            if c.void or c.reversal_of_id or c.id in _reversed or c.charge_date is None:
                continue
            q = float(c.qty or 1) or 1.0
            incl = float(c.amount or 0) / q
            pre = incl / (1 + float(c.gst_percent or 0) / 100)
            _rates.setdefault(c.booking_item_id, []).append((c.charge_date, round(pre, 2), round(incl, 2)))
    _tonight = clock.business_today()

    def _room_rate(b, i):
        rows = sorted(_rates.get(i.booking_item_id, []))
        if rows:
            night = (next((r for r in rows if r[0] == _tonight), None)
                     or ([r for r in rows if r[0] <= _tonight] or rows)[-1])
            pres = [r[1] for r in rows]
            return {"rate_per_night": night[1], "rate_incl_gst": night[2],
                    "rate_min": min(pres), "rate_max": max(pres), "rate_source": "bill"}
        # no nights on the bill yet: the booked price, per room per night
        ci = getattr(i, "check_in", None) or b.check_in
        co = getattr(i, "check_out", None) or b.check_out
        nights = max(1, (co - ci).days) if ci and co else 1
        qty = int(i.quantity or 1) or 1
        pre = float(i.base_amount or 0) / nights / qty
        gst = float(getattr(i.room_type, "gst_percent", 0) or 0)
        return {"rate_per_night": round(pre, 2), "rate_incl_gst": round(pre * (1 + gst / 100), 2),
                "rate_min": round(pre, 2), "rate_max": round(pre, 2), "rate_source": "booking"}

    inhouse = []
    _agent_names = {a.id: a.name for a in db.query(TravelAgent).all()}   # v7s
    for b in _in_b:
        paid, folio_id, folio_balance = _paid_and_folio(b.booking_id)
        valid_from, valid_to = _card_window(b)
        rooms = []
        for i in b.booking_items:
            # v6g: in-house means ARRIVED. A row can carry a room number before its guest is here.
            if i.room_id and i.checked_in_at:
                room = db.query(Room).filter(Room.room_id == i.room_id).first()
                if room:
                    # v6f: this ROOM's own clock. On a stay whose rooms arrived at different
                    # times the desk has to see which one is due out first, and the window beside
                    # it is the one actually encoded on that room's card.
                    _r_vf, _r_vt = _card_window(b, i)
                    rooms.append({
                        "room_id": room.room_id,
                        "room_number": room.room_number,
                        "building": lock_building_floor(room)[0],   # v8c: what the desk encodes with
                        "floor": lock_building_floor(room)[1],
                        "lock_room": lock_room_or_none(room),       # v8g
                        "max_cards": room.max_cards,
                        "active_cards": int(_active_cards_by_room.get(room.room_id, 0)),
                        "lock_type": room.lock_type,   # key rooms skip card read/erase at checkout
                        "checked_in_at": i.checked_in_at.isoformat() if i.checked_in_at else None,
                        "expected_check_out": booking_checkout_moment(b, item=i).isoformat(),
                        "valid_from": _r_vf.isoformat(),
                        "valid_to": _r_vt.isoformat(),
                        # v6m.7: the type this room is BOOKED as, and its rent per day
                        "room_type_name": i.room_type.name if i.room_type else None,
                        **_room_rate(b, i),
                    })
        # v5s: a stay's own rooms read ascending ("9, 10", never "10, 9").
        rooms.sort(key=lambda r: ordering.room_number_sort_key(r["room_number"]))
        inhouse.append({
            "booking_id": b.booking_id,
            "guest_id": b.guest_id,
            "guest_name": b.display_guest_name or None,
            "phone": guest_display_phone(b),   # v6m: blank for an OTA placeholder
            # Website bookings carry a real email; surfaced so the desk pre-fills it at check-in.
            "email": guest_display_email(b),   # v6m: blank for the OTA's own address
            "check_in": str(b.check_in),
            "check_out": str(b.check_out),
            # v4b9 R13: the in-house row carried no source, so the desk could tell where an
            # ARRIVING guest came from but not an in-house one — and the two boards are read by
            # the same person minutes apart.
            "booking_source": b.booking_source,
            "billing_mode": b.billing_mode,   # v6e
            # v7s: an agent's guest may leave the balance as "pay later" - the desk offers it only then
            "agent_id": b.agent_id,
            "agent_name": _agent_names.get(b.agent_id) if b.agent_id else None,
            # Expected arrival vs what actually happened (FE-1) — both on the row so the
            # in-house board can show a late/early arrival at a glance.
            "check_in_time": str(b.check_in_time) if b.check_in_time else None,
            "checked_in_at": b.checked_in_at.isoformat() if b.checked_in_at else None,
            # The expected check-out MOMENT (not just the date) so the desk can show "out 12:00" beside
            # the "in HH:mm" arrival time. Same source-aware anchor as card expiry / overstay billing.
            "expected_check_out": booking_checkout_moment(b).isoformat(),
            # v5m: an hourly extension in force (the moment above already follows it).
            "checkout_extended_until": b.checkout_extended_until.isoformat() if b.checkout_extended_until else None,
            "stay_started_at": b.stay_started_at.isoformat() if b.stay_started_at else None,
            "grand_total": float(b.grand_total or 0),
            "paid_total": paid,
            "folio_id": folio_id,
            "folio_balance": folio_balance,
            "valid_from": valid_from.isoformat(),
            "valid_to": valid_to.isoformat(),
            # v4b3: overstay state from the SHARED read-model, so the board, the owner
            # dashboard and the automatic biller can never disagree about who is overdue.
            # Additive — the desk still derives its own overdue flag from the dates, and that
            # keeps working.
            **_overstay_fields(db, b, ov_cfg),
            **prepaid_slice(db, b, paid=paid),
            **_bill_to(b),
            "rooms": rooms,
        })

    _rt_names = dict(db.query(RoomType.room_type_id, RoomType.name).all())
    vacant_rooms = [{
        "room_id": r.room_id,
        "room_number": r.room_number,
        "room_type_id": r.room_type_id,
        "room_type_name": rt.name if rt else None,          # shift target picker (prompt 09)
        "price_per_night": float(rt.price_per_night) if rt else None,
        # v4b7: the second type this room may be sold as, so the picker can offer it for a
        # booking of THAT type — and say that doing so needs the owner's approval.
        "alt_room_type_id": r.alt_room_type_id,
        "alt_room_type_name": _rt_names.get(r.alt_room_type_id),
        "building": lock_building_floor(r)[0],   # v8c: the desk builds the card code from these
        "floor": lock_building_floor(r)[1],
        "lock_room": lock_room_or_none(r),       # v8g
        "max_cards": r.max_cards,
        "lock_type": r.lock_type,
    } for r, rt in db.query(Room, RoomType).outerjoin(
        RoomType, Room.room_type_id == RoomType.room_type_id,
    ).filter(
        Room.is_active == True,  # noqa: E712
        Room.status == "vacant",
    ).order_by(*ordering.room_number_key(Room.room_number)).all()]

    # prompt 13: every active room + its housekeeping status, for the desktop's
    # READ-ONLY housekeeping panel (cleaning/dirty rooms are in neither vacant_rooms
    # nor inhouse, so they need their own list). Reception cannot edit these.
    rooms_hk = []
    _hk_rows = db.query(Room, HousekeepingStatus).outerjoin(
        HousekeepingStatus, Room.room_id == HousekeepingStatus.room_id,
    ).filter(Room.is_active == True).order_by(  # noqa: E712
            *ordering.room_number_key(Room.room_number)).all()
    # v6l.1: one query for every card-lock room's cleaning cards (was one per room).
    _card_rooms = [r for r, _hk in _hk_rows if getattr(r, "lock_type", "card") != "key"]
    _cleaning_by_room: dict = {}
    if _card_rooms:
        _oldest = min((r.status_changed_at or datetime.min) for r in _card_rooms)
        for c in db.query(CardIssuance).filter(
                CardIssuance.room_id.in_([r.room_id for r in _card_rooms]),
                CardIssuance.card_type == "cleaning",
                CardIssuance.issued_at >= _oldest).all():
            _cleaning_by_room.setdefault(c.room_id, []).append(c)
    # v6m.15: cleaning cards the sweep retired without their being handed back (one query)
    _unreturned_by_room: dict = {}
    if _card_rooms:
        from utils.housekeeping import UNRETURNED_CARD_HOURS
        for c in db.query(CardIssuance).filter(
                CardIssuance.room_id.in_([r.room_id for r in _card_rooms]),
                CardIssuance.card_type == "cleaning",
                CardIssuance.status.in_(("active", "expired")), CardIssuance.erased_at.is_(None),
                CardIssuance.issued_at >= clock.now_utc() - timedelta(hours=UNRETURNED_CARD_HOURS)).all():
            _unreturned_by_room[c.room_id] = c

    def _cleaning_state(room):
        if getattr(room, "lock_type", "card") == "key":
            return "none"
        since = room.status_changed_at or datetime.min
        cards = [c for c in _cleaning_by_room.get(room.room_id, [])
                 if c.issued_at is not None and c.issued_at >= since
                 and c.status != "cancelled"]   # v6x: as cleaning_card_state - a cancel frees the cycle
        state = ("active" if any(c.status == "active" for c in cards) else "used") if cards else "none"
        # v6m.15: inspected (or let) before the card came back - keep offering Return
        if state != "active" and room.status != "cleaning" and _unreturned_by_room.get(room.room_id):
            return "active"
        return state

    # v6x: room-viewing cards out right now (one query)
    _viewing_by_room = {}
    if _card_rooms:
        for c in db.query(CardIssuance).filter(
                CardIssuance.room_id.in_([r.room_id for r in _card_rooms]),
                CardIssuance.card_type == "viewing", CardIssuance.status == "active").all():
            _viewing_by_room[c.room_id] = c

    # v7q: the desk housekeeping grid - rows by room type (AC / fan), columns by building + floor
    _rt_by_id = {t.room_type_id: t for t in db.query(RoomType).all()}
    _bnames, _fnames = app_settings.room_layout_names(db)
    for r, hk in _hk_rows:
        _rt = _rt_by_id.get(r.room_type_id)
        rooms_hk.append({
            "room_id": r.room_id,
            "room_number": r.room_number,
            "room_type_id": r.room_type_id,
            "room_type_name": _rt.name if _rt else None,
            "is_ac": bool(_rt and _rt.is_ac),
            "building_name": _bnames.get(r.building, ""),
            "floor_name": _fnames.get(r.floor, ""),
            "room_status": r.status,
            "housekeeping_status": effective_hk_status(r, hk.status if hk else None),   # v6m.8
            "updated_at": clock.to_local(hk.updated_at).isoformat() if hk and hk.updated_at else None,
            # cleaning-card controls on the desk housekeeping board (card-lock rooms only)
            "lock_type": r.lock_type,
            "building": r.building,
            "floor": r.floor,
            "cleaning_card": _cleaning_state(r),
            "viewing_card": "active" if r.room_id in _viewing_by_room else "none",
            "viewing_valid_to": (_viewing_by_room[r.room_id].valid_to.isoformat()
                                 if r.room_id in _viewing_by_room and _viewing_by_room[r.room_id].valid_to
                                 else None),
        })

    # v5s, owner's explicit choice: the In-house board reads by ROOM NUMBER (Arrivals and
    # Departures stay on time order — an arrivals board sorted by room is unusable at the desk, and
    # an arrival has no room assigned until the wizard gives it one).
    inhouse.sort(key=lambda r: ordering.room_number_sort_key(
        (r["rooms"][0]["room_number"] if r.get("rooms") else "")))
    return {"date": str(today), "arrivals": arrivals, "upcoming": upcoming, "inhouse": inhouse,
            "missed": missed,
            "vacant_rooms": vacant_rooms, "rooms": rooms_hk,
            # v5n: the front-desk policy the wizard must enforce (how many IDs, scans or not). Sent
            # with the board rather than as a separate call so the desk always has it, keeps it in the
            # offline board cache, and can never drift from what the server will accept.
            "policy": app_settings.get_frontdesk_config(db)}


@router.get("/notifications")
def desk_notifications(db: Session = Depends(get_db), user=Depends(require_reception_or_admin)):
    """Lightweight aggregate the desk polls app-wide to raise sound + toast alerts. For each
    category it returns a count + the newest id, so the desk fires a notification only when the id
    advances past what it last saw."""
    from models import MaintenanceTicket, GuestRequest, WhatsAppMessage, WhatsAppConversationRead

    _OPEN_TICKET = MaintenanceTicket.status.notin_(("resolved", "verified", "closed"))
    tickets_open = int(db.query(func.count(MaintenanceTicket.id))
                       .filter(MaintenanceTicket.source == "guest", _OPEN_TICKET).scalar() or 0)
    tickets_latest = int(db.query(func.coalesce(func.max(MaintenanceTicket.id), 0))
                         .filter(MaintenanceTicket.source == "guest", _OPEN_TICKET).scalar() or 0)

    _OPEN_REQ = GuestRequest.status.in_(("requested", "acknowledged"))
    rs_open = int(db.query(func.count(GuestRequest.id))
                  .filter(GuestRequest.type == "room_service", _OPEN_REQ).scalar() or 0)
    rs_latest = int(db.query(func.coalesce(func.max(GuestRequest.id), 0))
                    .filter(GuestRequest.type == "room_service", _OPEN_REQ).scalar() or 0)
    pr_open = int(db.query(func.count(GuestRequest.id))
                  .filter(GuestRequest.type != "room_service", _OPEN_REQ).scalar() or 0)
    pr_latest = int(db.query(func.coalesce(func.max(GuestRequest.id), 0))
                    .filter(GuestRequest.type != "room_service", _OPEN_REQ).scalar() or 0)

    # Room-service orders still awaiting the kitchen docket — the desk chimes continuously while this
    # is > 0 and stops the moment the KOT is printed (printed_kot_at set). Mirrors the web board's rule.
    rs_awaiting_kot = int(db.query(func.count(GuestRequest.id))
                          .filter(GuestRequest.type == "room_service",
                                  GuestRequest.printed_kot_at.is_(None),
                                  GuestRequest.status.notin_(("completed", "dismissed"))).scalar() or 0)

    # WhatsApp unread across conversations (same rule as /whatsapp/unread-count).
    wa_unread = int(db.query(func.count(WhatsAppMessage.id))
                    .outerjoin(WhatsAppConversationRead,
                               WhatsAppConversationRead.phone == WhatsAppMessage.to_number)
                    .filter(WhatsAppMessage.direction == "in",
                            WhatsAppMessage.id > func.coalesce(WhatsAppConversationRead.last_read_message_id, 0))
                    .scalar() or 0)

    # EXTEND requests (tagged inbound rows) in the last 48h.
    ext_cut = datetime.now() - timedelta(hours=48)
    ext_latest = int(db.query(func.coalesce(func.max(WhatsAppMessage.id), 0))
                     .filter(WhatsAppMessage.template == "extend_request",
                             WhatsAppMessage.created_at >= ext_cut).scalar() or 0)
    ext_count = int(db.query(func.count(WhatsAppMessage.id))
                    .filter(WhatsAppMessage.template == "extend_request",
                            WhatsAppMessage.created_at >= ext_cut).scalar() or 0)

    return {
        "guest_tickets": {"open": tickets_open, "latest_id": tickets_latest},
        "whatsapp_unread": wa_unread,
        "room_service": {"open": rs_open, "latest_id": rs_latest},
        "rs_awaiting_kot": rs_awaiting_kot,
        "portal_requests": {"open": pr_open, "latest_id": pr_latest},
        "extend": {"recent": ext_count, "latest_id": ext_latest},
    }


# ==========================================================================
# Per-occupant guest KYC (FE-3): all guests' ID + an ENCRYPTED ID scan.
# Scans are encrypted at rest under booking_<id>/ and only ever streamed back
# (decrypted) to an authed reception/admin caller — never a public URL.
# ==========================================================================

@router.get("/bookings/{booking_id}/guests")
def list_booking_guests(booking_id: int, db: Session = Depends(get_db),
                        user=Depends(require_reception_or_admin)):
    """The occupant roster for a booking (masked IDs + whether an ID scan is on file)."""
    rows = (db.query(BookingGuest).filter(BookingGuest.booking_id == booking_id)
            .order_by(BookingGuest.is_primary.desc(), BookingGuest.id).all())
    return {"booking_id": booking_id, "guests": [{
        "id": g.id, "name": g.name, "id_type": g.id_type,
        "id_number_masked": g.id_number_masked, "is_primary": g.is_primary,
        "room_id": g.room_id, "phone": g.phone,          # v5n: which room, and its own contact
        "has_scan": bool(g.id_scan_ref),
        "has_scan_back": bool(g.id_scan_back_ref),
        # Archived = pulled into the offline weekly archive and deleted from object storage.
        # The UI shows "Archived (offline)" instead of a viewer button that would only 410.
        "scan_archived": bool(g.id_scan_archived_at),
        "scan_back_archived": bool(g.id_scan_back_archived_at),
        # A ref whose object never arrived: the desk captured it offline and died, or its queue
        # was wiped, before the upload synced. Distinct from "archived" (deliberately offline)
        # and from "no scan" (never captured). Only checked for refs that are not archived, so a
        # purged scan does not get double-flagged.
        "scan_missing": _scan_missing(g.id_scan_ref, g.id_scan_archived_at),
        "scan_back_missing": _scan_missing(g.id_scan_back_ref, g.id_scan_back_archived_at),
    } for g in rows]}


def _scan_missing(ref, archived_at) -> bool:
    if not ref or archived_at:
        return False
    try:
        return secure_id_store.stat_scan(ref) is None
    except Exception:
        return False        # storage unreachable is not "missing"; the viewer will say so


@router.post("/bookings/{booking_id}/guests/scan")
async def upload_guest_scan(booking_id: int, file: UploadFile = File(...),
                            db: Session = Depends(get_db),
                            user=Depends(require_reception_or_admin)):
    """Upload a guest ID scan for a booking. Stored ENCRYPTED under booking_<id>/; returns the
    ref (kept on the check-in payload). 503 when encryption isn't configured — no plaintext write."""
    if not db.query(Booking).filter(Booking.booking_id == booking_id).first():
        raise HTTPException(status_code=404, detail="Booking not found")
    if not secure_id_store.allowed_mime(file.content_type):
        raise HTTPException(status_code=400, detail="Unsupported file type (use JPG/PNG/WEBP/PDF)")
    data = await file.read()
    # v8d: refuse what cannot be an ID. 13 production check-ins (2-4 Oct) carry the same 16 x 81 px
    # scrap of a screenshot as both "front" and "back", attached to satisfy "scans required".
    from utils.image_size import too_small_for_an_id
    _small = too_small_for_an_id(data, file.content_type)
    if _small:
        raise HTTPException(status_code=400, detail=_small)
    # v8d: encrypt + write to object storage OFF the event loop. This is an `async def`, so the
    # blocking boto3 put used to freeze the whole worker for as long as the write took (up to ~40 s
    # with the retries) - every other desk request on that worker waited behind the ID scan.
    from starlette.concurrency import run_in_threadpool
    import time as _t
    _t0 = _t.monotonic()
    try:
        ref = await run_in_threadpool(secure_id_store.save_scan, booking_id, data, file.content_type)
        logger.info(f"[scan] booking {booking_id}: stored {len(data) // 1024} KB in "
                    f"{(_t.monotonic() - _t0) * 1000:.0f} ms")
    except RuntimeError:
        # RuntimeError now covers two cases: the encryption key is unset, OR object storage is
        # unreachable. Both mean "we will not store this scan" and both fail closed — nothing is
        # ever written in plaintext. The specific cause is in the server log.
        raise HTTPException(status_code=503,
                            detail="ID scans cannot be stored right now — check the server log")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    write_audit(db, user, "reception.guest_scan_upload", "booking", booking_id,
                after={"mime": file.content_type}, client="desktop", commit=True)
    return {"ref": ref, "mime": file.content_type}


# Envelopes are ciphertext already, so the cap here is on the sealed size; the plaintext cap
# is enforced again inside save_scan. RSA header + GCM tag add ~430 bytes, so this is generous.
_ENVELOPE_MAX_BYTES = 9 * 1024 * 1024


@router.post("/bookings/{booking_id}/guests/scan/envelope")
async def upload_guest_scan_envelope(booking_id: int,
                                     file: UploadFile = File(...),
                                     ref: str = Form(...),
                                     mime: str = Form(...),
                                     db: Session = Depends(get_db),
                                     user=Depends(require_reception_or_admin)):
    """Ingest a scan the desk sealed while OFFLINE (utils/scan_envelope.py).

    The desk chose `ref` at capture time — it had to, because the check-in it queued behind
    this upload already carries that ref. We verify the ref belongs to this booking, open the
    envelope, and hand the plaintext to save_scan, which Fernet-wraps it BEFORE the first write.
    Plaintext exists only in this request's memory.

    Idempotent by ref: if the object is already stored, nothing is rewritten and `already` is
    true. A desk that lost the 2xx and retries gets the same answer, and the archived sha of an
    existing object is never invalidated (see save_scan)."""
    if not db.query(Booking).filter(Booking.booking_id == booking_id).first():
        raise HTTPException(status_code=404, detail="Booking not found")
    if not secure_id_store.ref_belongs_to(ref, booking_id):
        raise HTTPException(status_code=400, detail="ref does not belong to this booking")
    if not secure_id_store.allowed_mime(mime):
        raise HTTPException(status_code=400, detail="Unsupported file type (use JPG/PNG/WEBP/PDF)")

    sealed = await file.read()
    if not sealed:
        raise HTTPException(status_code=400, detail="empty envelope")
    if len(sealed) > _ENVELOPE_MAX_BYTES:
        raise HTTPException(status_code=400, detail="envelope too large")

    from utils import scan_envelope
    if not scan_envelope.is_configured():
        raise HTTPException(status_code=503,
                            detail="Offline scan capture is not configured on the server")
    try:
        plaintext = scan_envelope.open_envelope(sealed)
    except ValueError as e:
        # A 4xx on purpose: the desk treats it as permanent and cancels the dependent check-in
        # rather than retrying a corrupt or foreign-key envelope forever.
        raise HTTPException(status_code=400, detail=f"envelope rejected: {e}")

    already = secure_id_store.stat_scan(ref) is not None
    try:
        stored_ref = secure_id_store.save_scan(booking_id, plaintext, mime, ref=ref)
    except RuntimeError:
        raise HTTPException(status_code=503,
                            detail="ID scans cannot be stored right now — check the server log")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        del plaintext

    write_audit(db, user, "reception.guest_scan_upload", "booking", booking_id,
                after={"mime": mime, "offline": True, "ref": stored_ref, "already": already},
                client="desktop", commit=True)
    return {"ref": stored_ref, "mime": mime, "already": already}


@router.get("/bookings/{booking_id}/guests/{guest_id}/scan")
def get_guest_scan(booking_id: int, guest_id: int,
                   side: str = Query("front", pattern="^(front|back)$"),
                   db: Session = Depends(get_db),
                   user=Depends(require_reception_or_admin)):
    """Stream the DECRYPTED ID scan for one guest (authed reception/admin only).

    An ID has two sides and the desk flatbed has no duplex, so `side` selects which pass to
    return. `front` is the default, keeping every existing caller working unchanged."""
    # Normalise before anything reads it: this value is written into the audit row, and an
    # audit entry that records something other than "front"/"back" is worse than none.
    side = "back" if side == "back" else "front"
    g = (db.query(BookingGuest)
         .filter(BookingGuest.id == guest_id, BookingGuest.booking_id == booking_id).first())
    ref = (g.id_scan_back_ref if side == "back" else g.id_scan_ref) if g else None
    mime = (g.id_scan_back_mime if side == "back" else g.id_scan_mime) if g else None
    if not ref:
        raise HTTPException(status_code=404, detail=f"No {side} ID scan on file")
    # Archived check comes FIRST. Once a scan is pulled offline and deleted from object storage,
    # read_scan would raise FileNotFoundError and this would 404 — indistinguishable from "this
    # guest never had a scan". 410 Gone says the opposite: it existed, we moved it deliberately,
    # and here is the ref that locates it inside the archive.
    archived_at = g.id_scan_back_archived_at if side == "back" else g.id_scan_archived_at
    if archived_at:
        raise HTTPException(
            status_code=410,
            detail=(f"This {side} ID scan was archived offline on "
                    f"{archived_at.strftime('%Y-%m-%d')} and is no longer stored on the server. "
                    f"Retrieve it from the backup archive using ref {ref}."))
    try:
        data = secure_id_store.read_scan(ref)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="ID scan not found")
    except RuntimeError:
        raise HTTPException(status_code=503,
                            detail="ID scan cannot be retrieved right now (key or storage unavailable)")
    # Record WHO looked at a government ID. `routers/crm.py` already emits `id.view` when a
    # guest record is opened; this path decrypts an actual ID image and was not audited at
    # all — a gap worth closing now that the web admin surfaces it (FE-3).
    # The SIDE is part of the record: without it you cannot tell which image was disclosed.
    write_audit(db, user, "id.view", "booking_guest", g.id,
                after={"booking_id": booking_id, "guest_name": g.name, "side": side,
                       "id_type": g.id_type, "id_number_masked": g.id_number_masked},
                commit=True)
    # Clamp the stored mime to the allowlist and tell the browser not to sniff past it. The admin
    # reads this response into a blob: URL, which inherits the ADMIN origin — so the Content-Type
    # on an ID image is a security boundary, not a display hint. Rows written before the check-in
    # schema validated the mime can still hold anything, hence the clamp here too.
    media_type = secure_id_store.safe_media_type(mime)
    filename = f"id-scan-{g.id}-{side}.{secure_id_store.extension_for(media_type)}"
    return StreamingResponse(
        io.BytesIO(data), media_type=media_type,
        headers={"X-Content-Type-Options": "nosniff",
                 "Content-Disposition": f'inline; filename="{filename}"'})


# ---- Registration slip (printed at check-in, guest signs it) ----
def _reg_rules(db) -> str:
    """Admin-editable rules/terms text for the reg-slip (F-A). Defensive: never fails the slip."""
    try:
        from utils.settings import get_registration_rules
        return get_registration_rules(db)
    except Exception:
        return ""


def registration_slip_no(db, booking_id: int, room_ids, user=None) -> str:
    """v7m (owner): every registration slip has its own number, REG-<n> - not the booking id. The
    same booking + the same rooms is the same slip, so a reprint keeps its number; a second car on
    a split arrival is a new slip with a new number."""
    from models import RegistrationSlip
    from sqlalchemy.exc import IntegrityError
    key = ",".join(str(r) for r in sorted({int(r) for r in room_ids if r}))[:200] or "-"
    row = (db.query(RegistrationSlip)
           .filter(RegistrationSlip.booking_id == booking_id, RegistrationSlip.room_key == key).first())
    if row is None:
        try:
            row = RegistrationSlip(booking_id=booking_id, room_key=key,
                                   created_by=_resolve_user_id(db, user) if user else None)
            db.add(row)
            db.commit()
        except IntegrityError:          # two desks printed the same slip at once - take theirs
            db.rollback()
            row = (db.query(RegistrationSlip)
                   .filter(RegistrationSlip.booking_id == booking_id, RegistrationSlip.room_key == key).one())
    return f"REG-{row.id}"


def registration_slip_data(db, booking_id: int, room_ids: str | None = None, user=None) -> dict:
    """v7e: everything the registration slip prints - shared by the slip endpoint and the day's
    documents ZIP. `room_ids` (comma-separated) narrows it to those rooms."""
    booking = db.query(Booking).options(
        joinedload(Booking.guest),
        joinedload(Booking.booking_items).joinedload(BookingItem.room_type),
    ).filter(Booking.booking_id == booking_id).first()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    if booking.status not in ("checked_in", "checked_out"):
        raise HTTPException(status_code=409, detail="Registration slip is available after check-in")

    folio = folio_resolver.primary_folio(db, booking)
    # v6f: which rooms this slip covers. A room only has a `room_id` once it has checked in, so
    # the default already excludes rooms still to arrive; `room_ids` narrows it to one car's.
    _wanted = None
    if room_ids:
        try:
            _wanted = {int(x) for x in str(room_ids).split(",") if x.strip()}
        except ValueError:
            raise HTTPException(status_code=400, detail="room_ids must be comma-separated numbers")
    # v6g: a room is on the slip once its guest has ARRIVED, not merely once a room number has
    # been attached to the row. Those used to be the same thing; the quantity>1 split made them
    # different, and the slip printed a room nobody was in. `checked_in_at` is the fact the slip
    # is actually asserting, so it is what it now filters on.
    slip_items = [i for i in booking.booking_items
                  if i.room_id and i.checked_in_at
                  and (_wanted is None or i.room_id in _wanted)]
    if _wanted and not slip_items:
        raise HTTPException(status_code=404,
                            detail="None of those rooms are checked in on this booking")
    rooms, room_stays = [], []
    for i in slip_items:
        room = db.query(Room).filter(Room.room_id == i.room_id).first()
        if room:
            rooms.append(room.room_number)
            # v6f: each room's OWN arrival and departure. Rooms on one booking can arrive in
            # different cars and leave at different times, and a slip showing one pair of times
            # for all of them is wrong for every room but the first.
            room_stays.append({
                "room_number": room.room_number,
                # No `or booking.checked_in_at` fallback: every row here has arrived (see the
                # filter above), and that fallback is what printed the FIRST room's arrival time
                # against a room that had not arrived at all.
                "checked_in_at": i.checked_in_at,
                "expected_check_out": booking_checkout_moment(booking, item=i),
            })

    # All occupants (FE-3): the reg-slip lists every guest (name + masked ID + "ID on file"),
    # falling back to the lead Guest when no roster exists.
    guest_rows = (db.query(BookingGuest).filter(BookingGuest.booking_id == booking_id)
                  .order_by(BookingGuest.is_primary.desc(), BookingGuest.id).all())
    # v6f: when the slip is for one car, it lists that car's occupants. A row with no room (a
    # companion nobody tied to a room) stays on every slip rather than disappearing from all of them.
    if _wanted is not None:
        guest_rows = [g for g in guest_rows if g.room_id is None or g.room_id in _wanted]
    # v5n: each occupant's ROOM, so a group booking's slip records who slept where (the whole point
    # of the roster when three rooms are on one booking, and the first thing a police query asks).
    _room_nums = {r.room_id: r.room_number for r in
                  db.query(Room).filter(Room.room_id.in_([i.room_id for i in booking.booking_items
                                                          if i.room_id] or [0])).all()}
    guests = [{"name": g.name, "id_type": g.id_type, "id_number_masked": g.id_number_masked,
               "has_scan": bool(g.id_scan_ref), "has_scan_back": bool(g.id_scan_back_ref),
               "is_primary": g.is_primary,
               "room_number": _room_nums.get(g.room_id)} for g in guest_rows]
    if not guests and booking.guest:
        guests = [{"name": booking.display_guest_name, "id_type": booking.guest.id_type,
                   "id_number_masked": booking.guest.id_number_masked, "has_scan": False,
                   "has_scan_back": False, "is_primary": True,
                   "room_number": rooms[0] if rooms else None}]

    slip_data = {
        # v7m: the slip's own number (REG-n), printed on it and used as its file name
        "slip_no": registration_slip_no(db, booking.booking_id, [i.room_id for i in slip_items], user),
        "booking_id": booking.booking_id,
        "guest_name": booking.display_guest_name,
        "phone": booking.guest.phone if booking.guest else "",
        "email": booking.guest.email if booking.guest else None,
        "id_type": booking.guest.id_type if booking.guest else None,
        "id_number_masked": booking.guest.id_number_masked if booking.guest else None,
        "rooms": rooms,
        # v6f: one line per room, each with its own in/out. The PDF prints it whenever the slip
        # covers more than one room.
        "room_stays": room_stays,
        "check_in": booking.check_in,
        "check_out": booking.check_out,
        "checked_in_at": booking.checked_in_at,
        "expected_check_out": booking_checkout_moment(booking),
        "booking_source": booking.booking_source,
        "source_label": _src_label_slip(db, booking),   # v6m.13 (owner, item 6)
        "grand_total": float(booking.grand_total or 0),
        "paid_total": total_paid(db, booking_id),
        "balance": float(folio.balance or 0) if folio else None,
        # Admin-editable rules/terms printed on the slip (FE-2 / F-A settings backbone).
        "registration_rules": _reg_rules(db),
        # All occupants with masked IDs (FE-3).
        "guests": guests,
        "adults": int(booking.adults or 1),
        "children": int(booking.children or 0),
    }
    return slip_data


@router.get("/checkin/{booking_id}/slip")
def registration_slip(booking_id: int, room_ids: str = Query(None),
                      db: Session = Depends(get_db),
                      user=Depends(require_staff_or_accountant)):        # v8a: + accountant (Documents)
    """The paper the guest signs. `room_ids` (comma-separated) prints the slip for just those
    rooms — v6f, because on a split arrival the first car should not have to wait for the third
    before it can sign anything. Omitted, every room that has actually arrived is on it."""
    slip_data = registration_slip_data(db, booking_id, room_ids, user)   # v7e: shared with the documents ZIP
    try:
        pdf_path = generate_registration_slip_pdf(slip_data)
    except Exception as e:
        logger.error(f"registration slip PDF failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to generate registration slip")

    write_audit(db, user, "reception.slip_print", "booking", booking_id,
                after={"guest": slip_data["guest_name"], "slip_no": slip_data["slip_no"]},
                client="desktop", commit=True)
    return FileResponse(pdf_path, media_type="application/pdf",
                        filename=f"registration_slip_{slip_data['slip_no']}.pdf")
