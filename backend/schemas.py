import re
from typing import List, Optional
from pydantic import BaseModel, Field, EmailStr, field_validator, model_validator
from datetime import date, time, datetime

# Editable category families (F-A) accept any lowercase slug here; the fixed enum-regexes
# were replaced by this permissive shape so admins can add options, and membership is
# enforced against the configured list at the endpoint (utils.settings.validate_category).
CATEGORY_SLUG_RE = "^[a-z0-9_]{2,40}$"

class UserCreate(BaseModel):
    username: str = Field(..., min_length=3, max_length=50)
    password: str = Field(..., min_length=8, max_length=100)
    role: str = Field(..., pattern="^(admin|reception|housekeeper|maintenance|roomservice|accountant|user)$")

    @field_validator('username')
    @classmethod
    def username_alphanumeric(cls, v):
        if not v.replace('_', '').replace('-', '').isalnum():
            raise ValueError('Username must be alphanumeric with underscores/hyphens only')
        return v


class UserUpdate(BaseModel):
    password: Optional[str] = Field(None, min_length=8, max_length=100)
    role: Optional[str] = Field(None, pattern="^(admin|reception|housekeeper|maintenance|roomservice|accountant|user)$")


class UserResponse(BaseModel):
    user_id: int
    username: str
    role: str

    class Config:
        from_attributes = True

class RoomTypeCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    price_per_night: float = Field(..., gt=0, le=1000000)
    gst_percent: float = Field(default=18, ge=0, le=100)
    max_occupancy: int = Field(..., ge=1, le=20)
    total_rooms: int = Field(default=1, ge=1, le=100)
    is_ac: bool = False   # FE-10: AC vs non-AC room type
    show_on_website: bool = True   # v5: hide from the public website while still bookable internally

    @field_validator('price_per_night')
    @classmethod
    def validate_price(cls, v):
        if v <= 0:
            raise ValueError('Price must be greater than 0')
        if v != round(v, 2):
            raise ValueError('Price can only have 2 decimal places')
        return v

class RoomTypeUpdate(BaseModel):
    is_active: bool

class RoomTypeUpdateDetails(BaseModel):
    name: Optional[str] = Field(None, min_length=2, max_length=100)
    price_per_night: Optional[float] = Field(None, gt=0, le=1000000)
    gst_percent: Optional[float] = Field(None, ge=0, le=100)
    max_occupancy: Optional[int] = Field(None, ge=1, le=20)
    total_rooms: Optional[int] = Field(None, ge=1, le=100)
    is_ac: Optional[bool] = None   # FE-10
    is_active: Optional[bool] = None
    show_on_website: Optional[bool] = None   # v5: null = leave unchanged
    allow_overbooking: Optional[bool] = None             # v8m
    overbook_limit: Optional[int] = Field(None, ge=1, le=10)   # v8m: rooms beyond capacity, per night

    @field_validator('price_per_night')
    @classmethod
    def validate_price(cls, v):
        if v is not None and v <= 0:
            raise ValueError('Price must be greater than 0')
        return v


CARD_ROOM_NUMBER_RE = re.compile(r"^\d{1,2}$")
CARD_ROOM_NUMBER_MSG = (
    "A card-lock room's number must be 1-2 digits (00-99) — the door card encodes it as the RR in "
    "BBFFRR, so a longer or non-numeric number can never be checked in. Renumber the room, or set "
    "its lock type to 'key' if it has a metal key."
)


def card_room_number_ok(room_number, lock_type) -> bool:
    """F-02: a room number the Rooms screen accepts must be one check-in can actually encode.

    `_room_code` (routers/reception.py) builds BBFFRR and rejects anything outside 00-99 — but it did
    so at CHECK-IN, with the guest at the desk, and the message said nothing about renumbering. The
    constraint belongs here, where it is free to fix. Key-lock rooms are exempt: they never get a card,
    which is why `routers/housekeeping.py` refuses them BEFORE building a code.
    """
    if (lock_type or "card") != "card":
        return True
    return bool(CARD_ROOM_NUMBER_RE.match((room_number or "").strip()))


class RoomCreate(BaseModel):
    room_number: str = Field(..., min_length=1, max_length=10)
    room_type_id: int = Field(..., ge=1)
    building: int = Field(default=1, ge=1, le=99)
    floor: int = Field(default=1, ge=1, le=99)
    max_cards: int = Field(default=4, ge=1, le=20)
    lock_no: Optional[str] = Field(None, max_length=20)
    lock_type: str = Field(default="card", pattern="^(card|key)$")  # card = RFID encoder; key = metal key
    # v4b7: a second type this physical room may be sold as (Room 47 = Triple A/C by default,
    # also lettable as Triple Non-A/C). Only used when the booked type has run out.
    alt_room_type_id: Optional[int] = Field(None, ge=1)
    is_active: bool = Field(default=True)
    status: Optional[str] = Field(
        default="vacant",
        pattern="^(vacant|occupied|cleaning|inspected|maintenance|blocked)$",
    )

    @model_validator(mode="after")
    def _room_number_fits_a_card(self):
        if not card_room_number_ok(self.room_number, self.lock_type):
            raise ValueError(CARD_ROOM_NUMBER_MSG)
        return self


class RoomUpdate(BaseModel):
    room_number: Optional[str] = Field(None, min_length=1, max_length=10)
    room_type_id: Optional[int] = Field(None, ge=1)
    building: Optional[int] = Field(None, ge=1, le=99)
    floor: Optional[int] = Field(None, ge=1, le=99)
    max_cards: Optional[int] = Field(None, ge=1, le=20)
    lock_no: Optional[str] = Field(None, max_length=20)
    lock_type: Optional[str] = Field(None, pattern="^(card|key)$")  # null = leave unchanged
    # v4b7. ge=0 rather than ge=1 deliberately: in this PATCH-style update `null` means
    # "leave it alone", so **0** is how the admin screen CLEARS an alternate that was set.
    alt_room_type_id: Optional[int] = Field(None, ge=0)
    is_active: Optional[bool] = None
    status: Optional[str] = Field(
        None, pattern="^(vacant|occupied|cleaning|inspected|maintenance|blocked)$"
    )


class RoomStatusUpdate(BaseModel):
    status: str = Field(..., pattern="^(vacant|occupied|cleaning|inspected|maintenance|blocked)$")


class RoomActiveToggle(BaseModel):
    is_active: bool


class BookingItemCreate(BaseModel):
    room_type_id: int = Field(..., gt=0)
    # v6f: was 5. The desk builds ONE line per room type, so a 30-room agent group with three
    # types needs 10 per line — five made a booking that size impossible to enter at all.
    quantity: int = Field(default=1, ge=1, le=40)


class BookingCreate(BaseModel):
    rooms: list[BookingItemCreate] = Field(..., min_items=1, max_items=20)
    guest_name: str = Field(..., min_length=2, max_length=100)
    phone: str = Field(..., min_length=10, max_length=15)
    email: Optional[EmailStr] = None
    check_in: date
    check_in_time: time  # Required: guest's expected arrival time ("HH:MM")
    check_out: date
    # Occupancy: adults count against the rooms' max_occupancy; children are separate.
    # v6f: was 40. A 30-room group is 60 adults before anybody counts the children.
    adults: int = Field(1, ge=1, le=120)
    children: int = Field(0, ge=0, le=120)
    booking_source: str = Field("online", pattern="^(online|frontdesk|website)$")

    @field_validator('check_out')
    @classmethod
    def validate_checkout(cls, v, info):
        if 'check_in' in info.data and v <= info.data['check_in']:
            raise ValueError('Check-out date must be after check-in date')
        return v


class DeskBookingCreate(BaseModel):
    """Reception desk booking (walk-in today or advance future). No online gateway / convenience fee."""
    rooms: list[BookingItemCreate] = Field(..., min_length=1, max_length=20)
    guest_name: str = Field(..., min_length=2, max_length=100)
    phone: str = Field(..., min_length=7, max_length=15)
    email: Optional[EmailStr] = None
    check_in: date
    check_in_time: time
    check_out: date
    # Occupancy: total adults must be <= combined max_occupancy of the rooms booked (checked at
    # the endpoint); children are separate.
    # v6f: was 40. A 30-room group is 60 adults before anybody counts the children.
    adults: int = Field(1, ge=1, le=120)
    children: int = Field(0, ge=0, le=120)
    # Complimentary at booking (desk only). `none` = normal. Setting all/room requires a reason
    # and the owner OTP (consumed at the endpoint); reuses the v4b6 suppression downstream.
    comp_mode: str = Field("none", pattern="^(none|all|room)$")
    comp_reason: Optional[str] = Field(None, max_length=200)
    owner_otp_id: Optional[int] = Field(None, gt=0)
    owner_otp_code: Optional[str] = Field(None, min_length=4, max_length=10)
    # editable list (v3 item 2, family `booking_source`); membership checked at the endpoint
    booking_source: str = Field("walk_in", pattern=CATEGORY_SLUG_RE)
    # v6e: one bill for the group, or one per room. The desk chooses HERE, when the booking is
    # taken, because that is when it knows: a family on one card wants a single bill; three
    # colleagues on one corporate reservation each want their own. Default 'group' - every
    # booking ever taken until now, and the shape nothing else has to think about.
    billing_mode: str = Field("group", pattern="^(group|room)$")
    # v7g (owner): book into an ALTERNATE room type when the booked type is full - with the owner's
    # approval code (action alt_room_booking), or `use_alternate` from an admin login.
    use_alternate: bool = False
    alt_otp_id: Optional[int] = Field(None, gt=0)
    alt_otp_code: Optional[str] = Field(None, min_length=4, max_length=10)
    agent_id: Optional[int] = Field(None, gt=0)  # prompt 10: price from this travel agent's rate + accrue commission
    # prompt 17: OTA tracking — set when booking_source is an OTA channel. commission % defaults to
    # the per-OTA config (ota_channels) when not supplied; net payout is computed server-side.
    ota_booking_id: Optional[str] = Field(None, max_length=80)
    ota_commission_percent: Optional[float] = Field(None, ge=0, le=100)
    # Actual commission (incl GST) + net payout read from the OTA voucher — preferred over %×gross
    # when present (the OTA email states them per booking). See ota_service.apply_ota_fields.
    ota_commission_amount: Optional[float] = Field(None, ge=0)
    ota_net_payout: Optional[float] = Field(None, ge=0)
    # prompt 18 slice 7: corporate bill-to. `company` bills the whole stay to the employer,
    # `split` bills the room and leaves incidentals with the guest. Ignored without company_id.
    company_id: Optional[int] = Field(None, gt=0)
    bill_to: Optional[str] = Field(None, pattern="^(guest|company|split)$")

    @field_validator('check_out')
    @classmethod
    def validate_desk_checkout(cls, v, info):
        if 'check_in' in info.data and v <= info.data['check_in']:
            raise ValueError('Check-out date must be after check-in date')
        return v


# ---- OTA tracking (prompt 17 Phase A) ----
class OtaChannelUpdate(BaseModel):
    """Admin edit of a per-OTA config row. Only provided fields change."""
    display_name: Optional[str] = Field(None, min_length=1, max_length=60)
    commission_percent: Optional[float] = Field(None, ge=0, le=100)
    active: Optional[bool] = None
    mailbox_parsing_enabled: Optional[bool] = None
    cancellation_policy: Optional[str] = Field(None, max_length=500)


class OtaSettlementCreate(BaseModel):
    """Record an actual bank settlement/payout received from an OTA (payout reconciliation)."""
    channel_code: str = Field(..., pattern="^(makemytrip|goibibo|booking_com|agoda|other_ota)$")
    amount: float = Field(..., gt=0, le=100000000)
    period_start: Optional[date] = None
    period_end: Optional[date] = None
    reference: Optional[str] = Field(None, max_length=80)
    notes: Optional[str] = Field(None, max_length=500)


class OtaDraftRoomLine(BaseModel):
    """One room type on a mixed-type OTA voucher (F-18): which PMS type, and how many rooms of it."""
    room_type_id: int = Field(..., gt=0)
    quantity: int = Field(1, ge=1, le=40)   # v6h: per-type cap, same reason as the line total
    # v6m: the nightly rate for this line, BEFORE GST, per room. Omitted = the voucher's own rate
    # (or the rate card when the voucher did not state one). Changing it needs an admin.
    price_per_night: Optional[float] = Field(None, ge=0, le=1000000)


class OtaDraftConfirm(BaseModel):
    """Confirm an email-parsed OTA draft into a real booking. The PMS room type + quantity must be
    chosen (the OTA's room name can't be reliably auto-mapped). Guest/date/commission fields default
    to the draft's parsed values but may be corrected here."""
    room_type_id: int = Field(..., gt=0)
    # v6h: was 5, and the comment claiming it matched BookingItemCreate stopped being true when
    # v6f raised that to 40. A six-room voucher could not be confirmed by ANYONE - desk or admin -
    # and the error said nothing about a cap.
    quantity: int = Field(1, ge=1, le=40)  # matches BookingItemCreate
    # v7g: the owner's approval to confirm into an alternate room type (admin: use_alternate)
    use_alternate: bool = False
    alt_otp_id: Optional[int] = Field(None, gt=0)
    alt_otp_code: Optional[str] = Field(None, min_length=4, max_length=10)
    guest_name: Optional[str] = Field(None, min_length=2, max_length=100)
    phone: Optional[str] = Field(None, min_length=7, max_length=15)
    email: Optional[EmailStr] = None
    check_in: Optional[date] = None
    check_out: Optional[date] = None
    check_in_time: Optional[time] = None
    adults: Optional[int] = Field(None, ge=1, le=120)
    children: Optional[int] = Field(None, ge=0, le=40)
    ota_commission_percent: Optional[float] = Field(None, ge=0, le=100)
    # The desk's deliberate "yes, I know the money disagrees" (F-18). Auto-confirm has always refused
    # a voucher total more than `max_variance_percent` from what the PMS prices those rooms at; the
    # manual path did not — and that is exactly where a human is guessing the room count. A mixed-type
    # voucher (4 rooms across 3 types) cannot be expressed as one type x quantity, and confirming one
    # anyway billed Rs 7,350 against a voucher of Rs 6,300 with no warning.
    # F-18: a voucher whose rooms are DIFFERENT types (1 Four Bed + 1 Double Deluxe + 2 Triple Bed)
    # cannot be expressed as one `room_type_id` x `quantity`. When these are supplied they replace
    # that pair, one booking item per line. `room_type_id`/`quantity` above stay required so an old
    # client keeps working unchanged.
    room_lines: Optional[List[OtaDraftRoomLine]] = None
    # v6m: the single-line form's nightly rate (same rules as OtaDraftRoomLine.price_per_night).
    price_per_night: Optional[float] = Field(None, ge=0, le=1000000)
    accept_price_variance: bool = False


class FolioOpenRequest(BaseModel):
    booking_id: int = Field(..., gt=0)


class FolioChargeCreate(BaseModel):
    """Post a food/misc charge to a folio. unit_price is GST-inclusive (menu price)."""
    # editable list (v3 item 2, family `charge_type`); membership checked at the endpoint,
    # which also rejects the reserved system types (room / payment / discount).
    type: str = Field(..., pattern=CATEGORY_SLUG_RE)
    description: str = Field(..., min_length=1, max_length=200)
    qty: float = Field(default=1, gt=0, le=999)
    unit_price: float = Field(..., ge=0, le=1000000)
    gst_percent: float = Field(default=5, ge=0, le=28)


class ExtraPersonRequest(BaseModel):
    """v6l: a one-time extra-person charge. The SERVER prices it (AC / non-AC + GST from Settings);
    the desk only says which room and how many people."""
    booking_item_id: Optional[int] = None     # None = the bill's own room / the stay's first room
    persons: int = Field(..., ge=1, le=10)
    note: Optional[str] = Field(None, max_length=80)


class FolioVoidRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=200)
    # Owner-approval OTP: required when VOID_OTP_REQUIRED is on (ships armed).
    # Obtain via POST /fraud/otp/request (action="void").
    owner_otp_id: Optional[int] = Field(None, gt=0)
    owner_otp_code: Optional[str] = Field(None, min_length=4, max_length=10)


class FolioDiscountRequest(BaseModel):
    amount: float = Field(..., gt=0, le=1000000)
    reason: str = Field(..., min_length=3, max_length=200)
    # Owner-approval OTP (prompt 11): required for a below-floor discount only when
    # DISCOUNT_OTP_REQUIRED is on. Obtain via POST /fraud/otp/request (action="discount_below_floor").
    owner_otp_id: Optional[int] = Field(None, gt=0)
    owner_otp_code: Optional[str] = Field(None, min_length=4, max_length=10)


class DeskPaymentRecord(BaseModel):
    """Minimal desk payment (prompt 06 pull-forward from 08): recorded, not a gateway charge."""
    booking_id: int = Field(..., gt=0)
    amount: float = Field(..., gt=0, le=10_000_000)
    method: str = Field(..., pattern="^(cash|card|upi|bank)$")
    reference: Optional[str] = Field(None, max_length=100)   # UPI ref / card-machine slip no / bank txn
    client_ref: Optional[str] = Field(None, max_length=64)   # desktop uuid (offline outbox dedupe)
    # v7h: the same booking + amount + mode within DUP_WINDOW_MINUTES is refused as a probable double
    # press; a real second payment of that amount is recorded with confirm_duplicate = true.
    confirm_duplicate: bool = False
    # v6e: WHICH room is paying, when the stay bills per room. Omitted (and always, on a stay
    # billed as a group) the money is applied across the open bills oldest-first. Naming the room
    # is what lets room 12 settle and leave while the rest of the party stays.
    room_id: Optional[int] = Field(None, gt=0)


class PaymentRefundRequest(BaseModel):
    """Desk refund of a recorded payment (prompt 08). Per-payment, single-shot
    (retryable only after a 'failed' gateway refund). Requires admin approval."""
    payment_id: int = Field(..., gt=0)
    amount: float = Field(..., gt=0, le=10_000_000)
    reason: str = Field(..., min_length=3, max_length=100)
    mode: str = Field("cash", pattern="^(cash|upi|bank)$")   # how money goes back (desk path; ignored for razorpay)
    reference: Optional[str] = Field(None, max_length=100)   # UPI / bank ref of the payout
    # Owner-approval OTP (prompt 11): required only when REFUND_REQUIRES_OWNER_OTP is on.
    # Obtain via POST /fraud/otp/request (action="refund").
    owner_otp_id: Optional[int] = Field(None, gt=0)
    owner_otp_code: Optional[str] = Field(None, min_length=4, max_length=10)


class ExcessReturnRequest(BaseModel):
    """Return an overpaid advance/deposit (prompt 08b). Amount is computed server-side
    (= the folio's credit balance) and auto-allocated across refundable desk payments."""
    booking_id: int = Field(..., gt=0)
    mode: str = Field("cash", pattern="^(cash|upi|bank)$")   # how the money is handed back
    reference: Optional[str] = Field(None, max_length=100)   # UPI / bank ref of the payout
    # v7j: a booking paid (partly) by BANK transfer needs the owner's code to hand money back
    otp_id: Optional[int] = None
    otp_code: Optional[str] = Field(None, max_length=10)
    # v8z.11: bill-by-room only - the room(s) leaving now; their own bills' credit is returned
    room_ids: Optional[List[int]] = Field(None, max_length=40)


class DeskCollectRequest(BaseModel):
    """Integrated desk collection (prompt 19): raise a gateway-confirmed payment for the exact
    amount. upi_qr -> a Razorpay dynamic UPI QR; link -> a Razorpay payment link (send via
    WhatsApp/SMS); cash -> falls back to the recorded desk-cash path (prompt 08). The webhook
    (not staff) marks the folio paid for upi_qr/link."""
    booking_id: int = Field(..., gt=0)
    amount: float = Field(..., gt=0, le=10_000_000)          # base amount owed (before any convenience fee)
    method: str = Field(..., pattern="^(upi_qr|link|cash)$")
    apply_fee: Optional[bool] = Field(None)                  # override config's per-method fee toggle
    client_ref: Optional[str] = Field(None, max_length=64)   # desktop uuid (idempotency / offline outbox)
    reference: Optional[str] = Field(None, max_length=100)   # cash fallback: UPI ref / slip no


class CheckinAssignment(BaseModel):
    """Specific physical rooms for one booking item (len(room_ids) must equal item.quantity)."""
    booking_item_id: int = Field(..., gt=0)
    room_ids: list[int] = Field(..., min_length=1, max_length=40)


class GuestKycEntry(BaseModel):
    """One occupant's KYC captured at check-in (FE-3). `id_number` is masked server-side (raw
    never persisted). `id_scan_ref` is the encrypted-scan reference returned by the scan-upload
    endpoint (never a public URL).

    An **adult** (`is_minor=False`) MUST have an `id_type` + `id_number`. A **minor** may be
    recorded by name alone (children rarely carry an ID)."""
    name: str = Field(..., min_length=1, max_length=100)
    # editable list (v3 item 2, family `id_type`); membership checked at the endpoint.
    # Optional so a minor can be recorded with no ID; a non-minor is validated below.
    id_type: Optional[str] = Field(None, pattern=CATEGORY_SLUG_RE)
    id_number: Optional[str] = Field(None, min_length=4, max_length=30)   # stored masked; raw never persisted
    id_scan_ref: Optional[str] = Field(None, max_length=120)
    id_scan_mime: Optional[str] = Field(None, max_length=40)
    # Reverse of the ID — a second flatbed pass, since the desk MFP has no duplex (migration 026).
    id_scan_back_ref: Optional[str] = Field(None, max_length=120)
    id_scan_back_mime: Optional[str] = Field(None, max_length=40)
    is_primary: bool = False
    is_minor: bool = False   # a child — recorded by name, ID optional
    # v5n: which room this occupant is in, and that room's own contact number. The `per_room` ID
    # rule needs the room to confirm one identified guest per assigned room; the phone lets the desk
    # send that room its own in-room portal link instead of everything going to the payer.
    room_id: Optional[int] = Field(None, gt=0)
    phone: Optional[str] = Field(None, min_length=7, max_length=20)
    # F-07: the police register has an Address column that only the CRM screen ever filled, so
    # every walk-in filed a dash. Captured here, where the ID is already being taken.
    address: Optional[str] = Field(None, max_length=300)

    # v5n: an ID is no longer demanded of every adult HERE. How many guests must be identified is a
    # property policy (`checkin_id_scope`: lead / per_room / all_adults) that only the endpoint can
    # evaluate — it needs the database and the rooms being assigned. Validating it in the schema
    # raised a 422 before the endpoint ever ran, which made a lead-only roster impossible whatever
    # the setting said. The LEAD's own ID stays mandatory via CheckinRequest.id_type / id_number.

    # v6h: an empty box is an empty box, not a malformed ID. The desk renders every roster row
    # with the same control set, so a companion nobody is identifying arrives as
    # `id_number: ""` - and `min_length=4` turned that into a 422 whose message ("String should
    # have at least 4 characters") named no field, blocking the whole check-in. Blank means
    # "not given"; whether a row was REQUIRED to give one is the endpoint's policy call, and it
    # already makes it. Applied before validation so the length rules never see the empty string.
    @field_validator("id_type", "id_number", "id_scan_ref", "id_scan_mime", "id_scan_back_ref",
                     "id_scan_back_mime", "phone", "address", mode="before")
    @classmethod
    def _blank_is_absent(cls, v):
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @model_validator(mode="after")
    def _scan_fields_are_wellformed(self):
        """Both scan refs must have the stored shape, and both mimes must be on the allowlist.

        These four fields are the only ones on this payload the desk does not type in — they are
        echoed back from the scan-upload response, so nothing had ever checked them. An arbitrary
        `id_scan_mime` becomes the Content-Type of the decrypted image later; a malformed ref just
        404s at read time, but it should not reach the database at all. Which BOOKING a ref belongs
        to is checked at the endpoint, where the booking id is known."""
        from utils import secure_id_store
        for field in ("id_scan_ref", "id_scan_back_ref"):
            ref = getattr(self, field)
            if ref and not secure_id_store.valid_ref(ref):
                raise ValueError(f"{field} is not a valid ID-scan reference")
        for field in ("id_scan_mime", "id_scan_back_mime"):
            mime = getattr(self, field)
            if mime and not secure_id_store.allowed_mime(mime):
                raise ValueError(f"{field} must be one of: "
                                 + ", ".join(sorted(secure_id_store.ALLOWED_MIME)))
        return self


class CheckinRequest(BaseModel):
    booking_id: int = Field(..., gt=0)
    assignments: list[CheckinAssignment] = Field(..., min_length=1, max_length=20)
    # v6g: optional ONLY because a stay can now be checked in more than once - the second car on
    # a booking whose lead was identified hours ago should not have to retype his ID. The endpoint
    # falls back to what is already on file and still refuses a FIRST check-in with no ID at all;
    # omitting these on a booking nobody has been identified for is a 400.
    id_type: str | None = Field(None, pattern=CATEGORY_SLUG_RE)   # editable list; checked at the endpoint
    id_number: str | None = Field(None, min_length=4, max_length=30)  # stored masked; raw never persisted

    # v6h: same rule as the roster rows - a blank box means the field was not filled in, and the
    # endpoint decides whether it had to be. See GuestKycEntry._blank_is_absent.
    @field_validator("id_type", "id_number", mode="before")
    @classmethod
    def _blank_is_absent(cls, v):
        if isinstance(v, str) and not v.strip():
            return None
        return v
    # F-07: the lead guest's address for the police register. Optional here deliberately - whether
    # the local station requires it is the owner's call, and refusing a check-in over it would be a
    # worse failure than a blank column.
    address: Optional[str] = Field(None, max_length=300)
    # OTA bookings mask the guest phone/email (a placeholder is stamped at confirm), so the desk
    # captures the real contact when the guest arrives. Optional — only updates the guest when sent.
    phone: Optional[str] = Field(None, min_length=7, max_length=15)
    email: Optional[EmailStr] = None
    # FE-3: full occupant roster (lead + companions), each with masked ID + optional encrypted scan.
    # Backward-compatible: empty ⇒ old single-guest behaviour (lead from id_type/id_number above).
    additional_guests: list[GuestKycEntry] = Field(default_factory=list, max_length=60)
    # v4b7: ONE owner approval covers every alternate-type room in this check-in. Three codes
    # for a three-room family is unusable and staff would route around it.
    owner_otp_id: Optional[int] = Field(None, gt=0)
    owner_otp_code: Optional[str] = Field(None, min_length=4, max_length=10)
    # v5m: early check-in fee. None = charge exactly what the arrival rule quotes; a different
    # amount (incl. 0 = waive) needs a reason and — per the rule's `approval` — an admin login
    # or an owner code for action `arrival_fee` (its own code, separate from the alt-room one).
    arrival_fee_applied: Optional[float] = Field(None, ge=0)
    arrival_fee_reason: Optional[str] = Field(None, max_length=200)
    arrival_otp_id: Optional[int] = Field(None, gt=0)
    arrival_otp_code: Optional[str] = Field(None, min_length=4, max_length=10)
    # v5n: WHICH rooms arrived early, as physical room ids (the rooms being assigned above). A 3-room
    # group where only one room turned up early is charged for that room alone. Room ids rather than
    # booking-item ids because one item can be several rooms (quantity > 1) — an item id cannot say
    # "two of these three". Omitted / empty = the whole stay arrived early.
    early_room_ids: Optional[list[int]] = Field(None, max_length=40)
    client_ref: Optional[str] = Field(None, max_length=64)


class ExtendHoursRequest(BaseModel):
    """v5m hourly extension (late checkout by rule). `hours` is added to the CURRENT checkout
    moment; `until` (absolute, from the last dry-run) makes a desk-outbox replay land in the
    `already` branch instead of extending twice."""
    booking_id: int = Field(..., gt=0)
    hours: int = Field(..., ge=1, le=24)
    # v5n: which rooms are staying late, as physical room ids; the fee is charged per room.
    # Omitted = every room of the stay.
    room_ids: Optional[list[int]] = Field(None, max_length=20)
    until: Optional[datetime] = None
    applied_amount: Optional[float] = Field(None, ge=0)
    reason: Optional[str] = Field(None, max_length=200)
    owner_otp_id: Optional[int] = Field(None, gt=0)
    owner_otp_code: Optional[str] = Field(None, min_length=4, max_length=10)
    dry_run: bool = False
    client_ref: Optional[str] = Field(None, max_length=64)


class InvoiceBuyerRequest(BaseModel):
    """v5m B2B details for a GST invoice (explicit; overrides the guest profile's GST identity).
    Send an empty GSTIN to make the invoice B2C again."""
    buyer_gstin: Optional[str] = Field(None, max_length=20)
    buyer_name: Optional[str] = Field(None, max_length=160)
    buyer_address: Optional[str] = Field(None, max_length=300)
    buyer_state_code: Optional[str] = Field(None, max_length=4)
    save_to_profile: bool = True
    client_ref: Optional[str] = Field(None, max_length=64)


class CheckinQuoteRequest(BaseModel):
    """v5m dry-run of the arrival rules for the check-in wizard (no writes)."""
    booking_id: int = Field(..., gt=0)
    arrival_fee_applied: Optional[float] = Field(None, ge=0)
    early_room_ids: Optional[list[int]] = Field(None, max_length=40)


class CardIssueRequest(BaseModel):
    """Record a card issuance (desktop calls this AFTER encoding — record-before-encode lives
    client-side in the outbox; the server re-validates every row it receives)."""
    booking_id: int = Field(..., gt=0)
    room_id: int = Field(..., gt=0)
    card_uid: Optional[str] = Field(None, max_length=64)      # ReadCard hex after encode
    room_code: str = Field(..., min_length=8, max_length=16)  # BBFFRRAA
    valid_from: datetime
    valid_to: datetime
    issue_type: str = Field("checkin", pattern="^(checkin|extra|lost_reissue|shift|extend)$")
    lost_card_id: Optional[int] = Field(None, gt=0)
    # v6f: the desk may waive the lost-card fee, but never silently - the reason is recorded on
    # the audit row, so "we let them off" is a decision somebody made rather than a gap.
    fee_waived: bool = False
    fee_waive_reason: Optional[str] = Field(None, min_length=3, max_length=200)
    # v6m: the fee is charged by default; reception WAIVING it needs the owner's code (an admin
    # login waives without one). Separate from owner_otp_* above, which approves the card itself.
    waive_otp_id: Optional[int] = Field(None, gt=0)
    waive_otp_code: Optional[str] = Field(None, min_length=4, max_length=10)           # issuance to mark "lost" on lost_reissue
    owner_otp_id: Optional[int] = Field(None, gt=0)           # owner approval for extra/lost_reissue (ALT-1)
    owner_otp_code: Optional[str] = Field(None, min_length=4, max_length=10)
    station_id: Optional[str] = Field(None, max_length=50)
    encoded: bool = True      # False = pre-check only (nothing recorded on failure)
    # v8y: validate only - nothing recorded, no approval code spent. The desk asks this BEFORE it cuts
    # an extra / replacement / re-cut card, so a refused card is never written.
    dry_run: bool = False
    offline: bool = False     # issued while the desktop was offline (evidence for fraud review)
    client_issued_at: Optional[datetime] = None               # desktop clock (evidence only)
    client_ref: Optional[str] = Field(None, max_length=64)


class CheckoutRequest(BaseModel):
    booking_id: int = Field(..., gt=0)
    # v6c: which rooms are leaving. Empty / omitted = the whole stay, which is what a single-room
    # booking and every existing caller sends. A multi-room family can now check out the room that
    # is going home on Tuesday and leave the rest in-house - the owner's rule, "the same rules but
    # for each room and not for the entire booking".
    room_ids: Optional[List[int]] = Field(None, max_length=40)
    override: bool = False                                    # settle despite non-zero balance
    override_reason: Optional[str] = Field(None, min_length=3, max_length=200)
    client_ref: Optional[str] = Field(None, max_length=64)
    # --- v4b4: the guest's key card(s), read and wiped on the encoder at the desk ---
    # Card UIDs the desk actually erased. RECORDED ALWAYS, even while the gate below is off,
    # so the owner can see how often cards really come back before making it blocking.
    cards_erased: Optional[List[str]] = None
    # Set when the encoder itself is dead at this station (audited, so a desk that "always"
    # bypasses is visible). Not a way around a guest who lost their card — that needs the OTP.
    encoder_unavailable: bool = False
    owner_otp_id: Optional[int] = Field(None, gt=0)           # approval when no card came back
    owner_otp_code: Optional[str] = Field(None, min_length=4, max_length=10)
    # v6e: raise the tax invoice for the departing room(s) as part of this checkout. The owner
    # asked for the desk to choose at the moment of departure: a guest who wants their bill now
    # gets it, and one who does not is not handed an invoice number they never asked for. An
    # invoice can still be raised afterwards from the folio screen, exactly as before, so this is
    # a convenience and never the only route.
    invoice_now: bool = False
    # v7s (owner): a travel-agent booking's guest may leave WITHOUT paying the balance - "pay
    # later". The bill settles, its unpaid balance is recorded as a DUE (services/dues.py) and is
    # received later on the web. Only for agent bookings; no override is needed.
    pay_later: bool = False


class CardDeferredRequest(BaseModel):
    """v6m.5: the desk could not write a guest's key card (encoder out of order) and is leaving the
    card step anyway. Recorded, the stay is flagged for a re-cut, and the owner sees it."""
    booking_id: int
    room_ids: Optional[List[int]] = None
    step: str = Field(..., max_length=20)          # checkin | extend | shift
    reason: str = Field(..., min_length=3, max_length=300)
    client_ref: Optional[str] = None


class CardWipedRequest(BaseModel):
    """v8y.1: a key card was just wiped on the encoder (read before the wipe). Recorded at once, so a
    checkout that is retried later - after the desk was closed, on another PC - knows the card is dead
    instead of meeting a blank card it can no longer tell from any other."""
    booking_id: int = Field(..., gt=0)
    room_id: Optional[int] = Field(None, gt=0)
    card_uid: str = Field(..., min_length=8, max_length=128)
    client_ref: Optional[str] = Field(None, max_length=64)


class ShiftOldCardRequest(BaseModel):
    """v6m.3: what happened to the guest's card for the room they LEFT on a shift. The lock of the
    old room never sees the new card (it is for a different room), so the old card keeps opening
    the old room until its own expiry unless the desk physically wipes it."""
    booking_id: int
    room_id: int                       # the room the guest left
    erased: bool
    card_uid: Optional[str] = None     # read off the card before the wipe, when the encoder gave one
    reason: Optional[str] = None       # required when erased is false
    client_ref: Optional[str] = None
    # v8y: not wiping the old card needs the owner's code (or an admin login)
    owner_otp_id: Optional[int] = Field(None, gt=0)
    owner_otp_code: Optional[str] = Field(None, min_length=4, max_length=10)


class RoomShiftRequest(BaseModel):
    """Move an in-house guest to a different room mid-stay (prompt 09). from_room_id is
    required because a group booking holds several rooms. applied_adjustment None = accept
    the server-computed rate difference; charging less than computed needs reason + admin
    (SHIFT_WAIVE_REQUIRES_ADMIN). dry_run validates + prices without changing anything."""
    booking_id: int = Field(..., gt=0)
    from_room_id: int = Field(..., gt=0)
    to_room_id: int = Field(..., gt=0)
    applied_adjustment: Optional[float] = Field(None, ge=-10_000_000, le=10_000_000)
    reason: Optional[str] = Field(None, min_length=3, max_length=200)
    owner_otp_id: Optional[int] = Field(None, gt=0)              # AC→non-AC downgrade approval (FE-10)
    owner_otp_code: Optional[str] = Field(None, min_length=4, max_length=10)
    dry_run: bool = False
    client_ref: Optional[str] = Field(None, max_length=64)
    # v8z.2 (owner, 27 Nov): the target room can ALSO be let as the booked type (an AC room whose
    # alternate type is the guest's non-AC type). None/False = use it as the booked type (no
    # difference, owner code - unchanged); True = a real UPGRADE to the room's own type, priced.
    as_upgrade: Optional[bool] = None


class ExtendStayRequest(BaseModel):
    """Extend an in-house guest's stay (v4b2). Sibling of RoomShiftRequest on purpose: same
    dry-run-then-commit shape, same "the SERVER prices it, the desktop never computes money"
    rule, and the same CardEncodeInfo return so the desk reuses its existing encode pipeline.

    ⚠️ `new_check_out` is an ABSOLUTE target, not "+N nights", and that is a design decision.
    Extending is not naturally idempotent — a desk outbox re-flush of "+1 night" would extend
    twice. With an absolute target a replay lands in the `already: true` branch and changes
    nothing. Free idempotency, no dedupe column.

    applied_amount None = accept the server's quote. Charging LESS needs a reason, and admin
    + owner approval when EXTEND_WAIVE_REQUIRES_ADMIN is on. Charging MORE is refused — extra
    money is a folio charge, the same rule /reception/shift enforces.
    """
    booking_id: int = Field(..., gt=0)
    # v6c: which rooms are being extended. Omitted = the whole stay (every existing caller).
    # The owner's rule is that a multi-room booking follows the same rules PER ROOM, so one
    # room can stay an extra night while the rest leave as booked.
    room_ids: Optional[List[int]] = Field(None, max_length=40)
    new_check_out: date
    applied_amount: Optional[float] = Field(None, ge=0, le=10_000_000)
    reason: Optional[str] = Field(None, min_length=3, max_length=200)
    owner_otp_id: Optional[int] = Field(None, gt=0)
    owner_otp_code: Optional[str] = Field(None, min_length=4, max_length=10)
    dry_run: bool = False
    client_ref: Optional[str] = Field(None, max_length=64)


class ComplimentaryRequest(BaseModel):
    """Make a stay complimentary, or take that away (v4b6).

    `all` = room rent AND every folio extra free; `room` = room rent free, extras still billed;
    `none` = clear it. Clearing needs the owner's code too — un-gated clearing would let
    someone comp a stay, post charges against the free flag and then un-comp, laundering a
    discount through a route with no floor and no approval."""
    mode: str = Field(..., pattern="^(none|all|room)$")
    reason: str = Field(..., min_length=5, max_length=200)
    owner_otp_id: Optional[int] = Field(None, gt=0)
    owner_otp_code: Optional[str] = Field(None, min_length=4, max_length=10)


class OverstayConfigUpdate(BaseModel):
    """Automatic overstay-billing settings (v4b3). Every field optional — only what is sent
    changes. `enabled` is the one that starts spending the guest's money unattended."""
    enabled: Optional[bool] = None
    grace_minutes: Optional[int] = Field(None, ge=0, le=1440)
    sweep_interval_minutes: Optional[int] = Field(None, ge=1, le=1440)
    max_auto_days: Optional[int] = Field(None, ge=1, le=60)


class ReportsConfigUpdate(BaseModel):
    """Reports & scheduled-delivery settings (v5d-C). Every field optional — only what is sent changes."""
    night_audit_hour: Optional[int] = Field(None, ge=0, le=23)
    night_audit_enabled: Optional[bool] = None
    accounting_email: Optional[str] = Field(None, max_length=300)
    eod_email_enabled: Optional[bool] = None
    eod_report_keys: Optional[List[str]] = None      # list of report keys, or a comma string
    ops_summary_enabled: Optional[bool] = None


class ReverseOverstayRequest(BaseModel):
    """Undo an automatically-charged overstay night (v4b3). Admin + owner approval.

    Deliberately NOT a generic folio void: reversing a night must also move check_out back
    and decrement grand_total, or the folio silently decouples from the booking and the
    contiguous-nights invariant breaks. Only the most recent auto-charged night is reversible.
    """
    night_date: date
    reason: str = Field(..., min_length=3, max_length=200)
    owner_otp_id: Optional[int] = Field(None, gt=0)
    owner_otp_code: Optional[str] = Field(None, min_length=4, max_length=10)


class EarlyCheckoutRequest(BaseModel):
    """Shorten an in-house stay when the guest leaves early (v4). Voids the unused future
    room-nights and moves check_out back so the guest is billed only for nights stayed; the
    resulting overpayment is settled by the normal checkout return-excess/refund flow.
    `dry_run` previews the credit without mutating. `new_check_out` defaults to today."""
    booking_id: int = Field(..., gt=0)
    # v6c: which rooms are leaving early. Omitted = the whole stay.
    room_ids: Optional[List[int]] = Field(None, max_length=40)
    new_check_out: Optional[date] = None
    dry_run: bool = False
    # v7j: dropping the nights of a WEBSITE booking needs the owner's code (reception login)
    otp_id: Optional[int] = None
    otp_code: Optional[str] = Field(None, max_length=10)


class PromotionCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    discount_type: str = Field(..., pattern="^(percent|flat)$")
    discount_value: float = Field(..., gt=0, le=1000000)
    room_type_id: Optional[int] = Field(None, gt=0)  # None = all room types
    is_active: bool = False
    valid_from: Optional[date] = None
    valid_to: Optional[date] = None

    @field_validator('discount_value')
    @classmethod
    def validate_percent(cls, v, info):
        if info.data.get('discount_type') == 'percent' and v > 100:
            raise ValueError('Percentage discount cannot exceed 100')
        return v

    @field_validator('valid_to')
    @classmethod
    def validate_window(cls, v, info):
        start = info.data.get('valid_from')
        if v is not None and start is not None and v < start:
            raise ValueError('valid_to must be on or after valid_from')
        return v


class PromotionUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=2, max_length=100)
    discount_type: Optional[str] = Field(None, pattern="^(percent|flat)$")
    discount_value: Optional[float] = Field(None, gt=0, le=1000000)
    room_type_id: Optional[int] = Field(None, gt=0)
    is_active: Optional[bool] = None
    valid_from: Optional[date] = None
    valid_to: Optional[date] = None


class PromotionToggle(BaseModel):
    is_active: bool

class AvailabilityBlockCreate(BaseModel):
    room_type_id: int = Field(..., gt=0)
    date: date
    reason: Optional[str] = Field(None, max_length=255)

class Enquiry(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    email: EmailStr
    phone: str = Field(..., min_length=10, max_length=15)
    message: str = Field(..., min_length=10, max_length=1000)


# =====================================================================
# RATES & TRAVEL-AGENT PRICING (prompt 10)
# =====================================================================

class TravelAgentCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    contact: Optional[str] = Field(None, max_length=100)
    gst_no: Optional[str] = Field(None, max_length=20)
    commission_percent: float = Field(default=0, ge=0, le=100)
    credit_limit: float = Field(default=0, ge=0, le=100_000_000)
    is_active: bool = True


class TravelAgentUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=2, max_length=100)
    contact: Optional[str] = Field(None, max_length=100)
    gst_no: Optional[str] = Field(None, max_length=20)
    commission_percent: Optional[float] = Field(None, ge=0, le=100)
    credit_limit: Optional[float] = Field(None, ge=0, le=100_000_000)
    is_active: Optional[bool] = None


class TravelAgentToggle(BaseModel):
    is_active: bool


class AgentRateCreate(BaseModel):
    """A negotiated per-night rate card (GST-exclusive) for one room type."""
    room_type_id: int = Field(..., gt=0)
    rate: float = Field(..., gt=0, le=1_000_000)
    valid_from: Optional[date] = None
    valid_to: Optional[date] = None

    @field_validator('valid_to')
    @classmethod
    def validate_window(cls, v, info):
        start = info.data.get('valid_from')
        if v is not None and start is not None and v < start:
            raise ValueError('valid_to must be on or after valid_from')
        return v


class AgentRateUpdate(BaseModel):
    room_type_id: Optional[int] = Field(None, gt=0)
    rate: Optional[float] = Field(None, gt=0, le=1_000_000)
    valid_from: Optional[date] = None
    valid_to: Optional[date] = None


class RatePlanCreate(BaseModel):
    """A channel/date rate override for a room type (seasonal / weekend / per-agent).
    price is per-night, GST-exclusive. days_of_week: CSV of 0=Mon..6=Sun (null = all days)."""
    channel: str = Field(..., pattern="^(walk_in|website|agent)$")
    agent_id: Optional[int] = Field(None, gt=0)   # required only for channel='agent' plans
    price: float = Field(..., gt=0, le=1_000_000)
    valid_from: Optional[date] = None
    valid_to: Optional[date] = None
    days_of_week: Optional[str] = Field(None, pattern=r"^[0-6](,[0-6])*$")
    priority: int = Field(default=0, ge=0, le=1000)
    is_active: bool = True

    @field_validator('valid_to')
    @classmethod
    def validate_window(cls, v, info):
        start = info.data.get('valid_from')
        if v is not None and start is not None and v < start:
            raise ValueError('valid_to must be on or after valid_from')
        return v


class RatePlanUpdate(BaseModel):
    channel: Optional[str] = Field(None, pattern="^(walk_in|website|agent)$")
    agent_id: Optional[int] = Field(None, gt=0)
    price: Optional[float] = Field(None, gt=0, le=1_000_000)
    valid_from: Optional[date] = None
    valid_to: Optional[date] = None
    days_of_week: Optional[str] = Field(None, pattern=r"^[0-6](,[0-6])*$")
    priority: Optional[int] = Field(None, ge=0, le=1000)
    is_active: Optional[bool] = None


class AgentPaymentCreate(BaseModel):
    """Record a commission payout to an agent (the 'paid' side of settlement)."""
    amount: float = Field(..., gt=0, le=100_000_000)
    paid_on: date
    mode: str = Field("bank", pattern="^(cash|upi|bank|adjustment)$")
    reference: Optional[str] = Field(None, max_length=100)
    note: Optional[str] = Field(None, max_length=200)


class AgentBulkPaymentItem(BaseModel):
    agent_id: int
    amount: float = Field(..., gt=0, le=100_000_000)


class AgentBulkPayment(BaseModel):
    """Record a payout to several agents at once (settle the selected outstanding balances)."""
    items: List[AgentBulkPaymentItem] = Field(..., min_length=1, max_length=200)
    paid_on: date
    mode: str = Field("bank", pattern="^(cash|upi|bank|adjustment)$")
    reference: Optional[str] = Field(None, max_length=100)
    note: Optional[str] = Field(None, max_length=200)


# =====================================================================
# ANTI-FRAUD / INTERNAL CONTROLS (prompt 11)
# =====================================================================

class OtpRequest(BaseModel):
    """Request an owner-approval one-time code for a sensitive action.
    The code is delivered on-screen (admin Approvals inbox) + WhatsApp/email; it is never
    returned from this endpoint.

    ⚠️ `action` deliberately carries NO regex. It used to, and the pattern had gone stale:
    it allowed only refund/discount_below_floor/void/off_hours_issue while the desk was
    already sending "card_issue" (ALT-1) and "ac_downgrade" (FE-10), so both 422'd here and
    those two gates were UNREACHABLE from the front desk. The vocabulary now lives in
    `utils.owner_otp.OTP_ACTIONS`, next to the code that consumes it, and the endpoint
    validates against that — one list, no drift."""
    action: str = Field(..., min_length=2, max_length=40)
    # v4b0: the desk sends IDs; the SERVER loads the rows and writes the context the owner
    # reads. Previously `context` was whatever free-form dict the client posted, so the owner
    # approved text the client wrote and nothing tied it to the enforcement site's data.
    booking_id: Optional[int] = Field(None, gt=0)
    room_ids: Optional[List[int]] = None
    folio_id: Optional[int] = Field(None, gt=0)
    amount: Optional[float] = None
    context: Optional[dict] = None   # action-specific extras only (kot_no, night_date, ...)


class OtpVerify(BaseModel):
    """Standalone verify of an owner-approval code (also consumed inline by the gated endpoints)."""
    otp_id: int = Field(..., gt=0)
    code: str = Field(..., min_length=4, max_length=10)


class AlertReview(BaseModel):
    """Acknowledge or dismiss a fraud alert with an optional note."""
    status: str = Field(..., pattern="^(reviewed|dismissed)$")
    note: Optional[str] = Field(None, max_length=500)


# ============================================================
# Cash & shift management (prompt 12)
# ============================================================

class ShiftOpenRequest(BaseModel):
    """Open a cash drawer for a station with an opening float."""
    station_id: Optional[str] = Field(None, max_length=50)
    opening_balance: float = Field(..., ge=0)
    period: Optional[str] = Field(None, pattern="^(shift|day)$")  # defaults to admin's configured cycle


class ExpenseCreate(BaseModel):
    """Log a petty-cash expense against the station's open shift."""
    station_id: Optional[str] = Field(None, max_length=50)
    amount: float = Field(..., gt=0)
    category: str = Field(..., pattern=CATEGORY_SLUG_RE)   # membership checked against the editable list at the endpoint
    description: str = Field(..., min_length=2, max_length=200)
    receipt_ref: Optional[str] = Field(None, max_length=200)   # text reference only (photo -> prompt 14)
    client_ref: Optional[str] = Field(None, max_length=80)     # idempotency for double-submit


class FloatTopupRequest(BaseModel):
    """Add cash to an open drawer mid-shift (ALT-6). Increases the drawer float (and so the
    expected cash); each top-up is separately audited."""
    station_id: Optional[str] = Field(None, max_length=50)
    amount: float = Field(..., gt=0)
    note: Optional[str] = Field(None, max_length=200)


class ShiftCloseRequest(BaseModel):
    """Close the open shift: staff enters the counted cash (and optional note count)."""
    station_id: Optional[str] = Field(None, max_length=50)
    counted_cash: float = Field(..., ge=0)
    denominations: Optional[dict] = None                       # {"500": 3, "100": 5, ...}
    note: Optional[str] = Field(None, max_length=300)


class CashConfigUpdate(BaseModel):
    """Admin sets the cycle + variance-alert threshold (runtime, no redeploy)."""
    cycle: Optional[str] = Field(None, pattern="^(shift|day)$")
    variance_threshold: Optional[float] = Field(None, ge=0)
    variance_alert_enabled: Optional[bool] = None


# =====================================================================
# HOUSEKEEPING + MAINTENANCE (prompt 13)
# =====================================================================

class HousekeepingStatusUpdate(BaseModel):
    """A housekeeper sets a room's cleaning state. NOT 'inspected' (admin-only gate)
    and NOT 'vacant' (that's the re-sale flip done by inspect)."""
    status: str = Field(..., pattern="^(dirty|cleaning|clean|maintenance|dnd)$")
    photo_ref: Optional[str] = Field(None, max_length=500)     # text reference only (photo -> prompt 14)


class TaskCompleteRequest(BaseModel):
    """Mark a cleaning task done (room -> clean; auto-inspected if config on)."""
    checklist: Optional[list] = None                           # [{"item": "Bed", "done": true}, ...]
    photo_ref: Optional[str] = Field(None, max_length=500)
    # v4b8: WHO cleaned it, picked from the admin-editable `cleaned_by` name list — so a
    # contract cleaner is recorded without needing a login.
    cleaned_by_name: Optional[str] = Field(None, pattern=CATEGORY_SLUG_RE)
    client_ref: Optional[str] = Field(None, max_length=80)     # idempotency for offline double-submit


class InspectRequest(BaseModel):
    """Housekeeper/admin marks a cleaned room inspected -> re-sellable (Room.status=vacant).
    v4b8: the separate `supervisor` role was merged into `housekeeper`."""
    note: Optional[str] = Field(None, max_length=300)
    # v4b8: names from the admin-editable lists. Both optional — an install that has not set
    # the lists up keeps the old login-derived behaviour untouched.
    cleaned_by_name: Optional[str] = Field(None, pattern=CATEGORY_SLUG_RE)
    inspected_by_name: Optional[str] = Field(None, pattern=CATEGORY_SLUG_RE)


class CleaningCardRequest(BaseModel):
    """Reception encodes a time-limited housekeeping cleaning card for a dirty card-lock room."""
    client_ref: Optional[str] = Field(None, max_length=64)     # desktop uuid for offline dedupe
    station_id: Optional[str] = Field(None, max_length=50)     # which front-desk PC issued it
    card_uid: Optional[str] = Field(None, max_length=64)       # serial read back from the card


class MinibarRestockRequest(BaseModel):
    """Housekeeper restocks the minibar -> posts a GST-inclusive charge to the guest folio."""
    room_id: int
    description: str = Field(..., min_length=1, max_length=200)  # e.g. "2x Water, 1x Chips"
    qty: float = Field(default=1, gt=0, le=999)
    unit_price: float = Field(..., ge=0, le=1000000)          # GST-inclusive unit price
    gst_percent: float = Field(default=5, ge=0, le=28)
    client_ref: Optional[str] = Field(None, max_length=80)


class HousekeepingConfigUpdate(BaseModel):
    """Admin toggles auto-inspect (mark-clean also inspects, skipping the supervisor gate)."""
    auto_inspect: bool


class MaintenanceTicketCreate(BaseModel):
    """Raise a maintenance ticket. room_id optional (common areas); source derived from role."""
    room_id: Optional[int] = None
    area: Optional[str] = Field(None, max_length=100)
    category: str = Field(default="other", pattern=CATEGORY_SLUG_RE)   # membership checked at the endpoint
    issue: str = Field(..., min_length=3, max_length=500)
    priority: str = Field(default="normal", pattern=CATEGORY_SLUG_RE)  # editable list; checked at the endpoint
    booking_id: Optional[int] = None
    photo_ref: Optional[str] = Field(None, max_length=500)
    client_ref: Optional[str] = Field(None, max_length=80)


class TicketAssignRequest(BaseModel):
    """Admin assigns a ticket to a maintenance user (open -> assigned)."""
    assignee_id: int


class TicketStatusUpdate(BaseModel):
    """Assignee advances a ticket: in_progress | awaiting_parts | work_done.

    v4b8: the technician's terminal step is **work_done**, not `resolved`. The owner wanted
    the sign-off — not the technician's own say-so — to be what marks a ticket resolved, so
    `resolved` is now set only by POST /tickets/{id}/verify."""
    status: str = Field(..., pattern="^(in_progress|awaiting_parts|work_done)$")
    note: Optional[str] = Field(None, max_length=500)


class TicketVerifyRequest(BaseModel):
    """Supervisor/admin verifies a resolved ticket -> closed."""
    resolution_notes: Optional[str] = Field(None, max_length=500)


class TicketItemCreate(BaseModel):
    """Assignee adds a required part/material to a ticket."""
    item: str = Field(..., min_length=1, max_length=200)
    qty: float = Field(default=1, gt=0, le=9999)
    est_cost: Optional[float] = Field(None, ge=0, le=10000000)


class TicketItemPurchase(BaseModel):
    """Admin logs an approved item as purchased -> optionally posts to expenses."""
    actual_cost: float = Field(..., ge=0, le=10000000)         # ₹ actually spent (posts to the ledger)
    # This posts to the EXPENSE ledger, so it uses the editable expense family (F-A/FE-6)
    # — it was the last place still carrying the old fixed expense enum.
    category: str = Field(default="vendor", pattern=CATEGORY_SLUG_RE)
    station_id: Optional[str] = Field(None, max_length=50)     # if given + shift open, links the expense to the drawer
    post_to_expenses: bool = True
    client_ref: Optional[str] = Field(None, max_length=80)


# =====================================================================
# CUSTOMER / GUEST CRM (prompt 14)
# =====================================================================
_ID_TYPE_PATTERN = CATEGORY_SLUG_RE   # editable list (F-A/v3); membership checked at the endpoint


class GuestProfileUpdate(BaseModel):
    """Upsert a guest's CRM profile (desk/admin). `id_number` is masked server-side;
    the raw value is never stored. Any field omitted is left unchanged."""
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    phone: Optional[str] = Field(None, min_length=5, max_length=15)
    email: Optional[EmailStr] = None
    id_type: Optional[str] = Field(None, pattern=_ID_TYPE_PATTERN)
    id_number: Optional[str] = Field(None, max_length=40)      # raw; masked on store
    id_photo_url: Optional[str] = Field(None, max_length=500)
    guest_photo_url: Optional[str] = Field(None, max_length=500)
    address: Optional[str] = Field(None, max_length=300)
    dob: Optional[date] = None
    gstin: Optional[str] = Field(None, max_length=20)
    # v5m B2B GST invoice: the registered legal name + place-of-supply state code that print in
    # the invoice's "Bill to" block. The state code is derived from the GSTIN when omitted.
    gst_legal_name: Optional[str] = Field(None, max_length=160)
    gst_state_code: Optional[str] = Field(None, max_length=4)
    # v6f: the GST BILLING address, kept apart from `address` above - which is the
    # residential one the police register prints. Blank falls back to it on the invoice.
    gst_address: Optional[str] = Field(None, max_length=300)
    marketing_optin: Optional[bool] = None
    notes: Optional[str] = Field(None, max_length=2000)
    # --- Form C / FRRO fields (prompt 18; passport/visa numbers masked server-side) ---
    nationality: Optional[str] = Field(None, max_length=60)
    is_foreign_national: Optional[bool] = None
    passport_number: Optional[str] = Field(None, max_length=40)      # raw; masked on store
    passport_place_of_issue: Optional[str] = Field(None, max_length=80)
    passport_expiry: Optional[date] = None
    visa_number: Optional[str] = Field(None, max_length=40)          # raw; masked on store
    visa_type: Optional[str] = Field(None, max_length=40)
    visa_expiry: Optional[date] = None
    arrived_from: Optional[str] = Field(None, max_length=120)
    next_destination: Optional[str] = Field(None, max_length=120)


class VipUpdate(BaseModel):
    """Flag/unflag a guest as VIP (admin)."""
    vip: bool


class BlacklistUpdate(BaseModel):
    """Add/remove a guest from the blacklist/watchlist (admin). Reason required when adding."""
    blacklist: bool
    reason: Optional[str] = Field(None, max_length=300)

    @field_validator("reason")
    @classmethod
    def _reason_when_blacklisting(cls, v, info):
        if info.data.get("blacklist") and not (v and v.strip()):
            raise ValueError("A reason is required to blacklist a guest")
        return v


class LoyaltyRedeem(BaseModel):
    """Redeem loyalty points as a folio discount on the guest's open folio."""
    points: int = Field(..., gt=0, le=10000000)
    booking_id: Optional[int] = None                          # which open folio to discount (else newest in-house)


class PreArrivalCreate(BaseModel):
    """Create + send a pre-arrival digital-registration link for a booking."""
    booking_id: int
    channel: str = Field(default="email", pattern="^(email|whatsapp|none)$")


class PreArrivalSubmit(BaseModel):
    """Guest submits their details via the public pre-arrival link (no auth)."""
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    phone: Optional[str] = Field(None, min_length=5, max_length=15)
    email: Optional[EmailStr] = None
    id_type: Optional[str] = Field(None, pattern=_ID_TYPE_PATTERN)
    id_number: Optional[str] = Field(None, max_length=40)     # raw; masked on store
    id_photo_url: Optional[str] = Field(None, max_length=500)
    address: Optional[str] = Field(None, max_length=300)
    dob: Optional[date] = None
    gstin: Optional[str] = Field(None, max_length=20)
    # v5m B2B GST invoice: the registered legal name + place-of-supply state code that print in
    # the invoice's "Bill to" block. The state code is derived from the GSTIN when omitted.
    gst_legal_name: Optional[str] = Field(None, max_length=160)
    gst_state_code: Optional[str] = Field(None, max_length=4)
    marketing_optin: Optional[bool] = None


# =====================================================================
# WHATSAPP & AUTOMATED ALERTS (prompt 15)
# =====================================================================

class WhatsAppConfigUpdate(BaseModel):
    """Admin sets which automations fire, their timing, the owner recipient + review link
    (runtime, no redeploy). Provider secrets stay in ENV."""
    checkout_reminder_enabled: Optional[bool] = None
    checkout_reminder_lead_minutes: Optional[float] = Field(None, ge=1, le=2880)      # <= 48 h
    overstay_enabled: Optional[bool] = None
    confirmation_enabled: Optional[bool] = None
    receipt_enabled: Optional[bool] = None
    room_ready_enabled: Optional[bool] = None
    portal_link_enabled: Optional[bool] = None
    review_enabled: Optional[bool] = None
    review_delay_minutes: Optional[float] = Field(None, ge=0, le=10080)               # <= 7 days
    owner_alerts_enabled: Optional[bool] = None
    owner_whatsapp: Optional[str] = Field(None, max_length=200)   # one or more, comma-separated
    owner_email: Optional[str] = Field(None, max_length=300)      # one or more, comma-separated (FE-11)
    google_review_url: Optional[str] = Field(None, max_length=300)
    job_interval_minutes: Optional[int] = Field(None, ge=1, le=1440)
    daily_digest_hour: Optional[int] = Field(None, ge=0, le=23)
    weekly_digest_enabled: Optional[bool] = None
    weekly_digest_weekday: Optional[int] = Field(None, ge=0, le=6)   # 0=Mon … 6=Sun


class OptOutCreate(BaseModel):
    """Add a phone to the WhatsApp opt-out list."""
    phone: str = Field(..., min_length=6, max_length=20)
    reason: Optional[str] = Field(None, max_length=120)


class WhatsAppTestSend(BaseModel):
    """Send one template to a number for manual verification."""
    to: str = Field(..., min_length=6, max_length=20)
    template: str = Field(..., min_length=1, max_length=60)
    params: Optional[dict] = None


class WhatsAppReplyRequest(BaseModel):
    """Inbox reply: free-text (within the 24h window) OR an approved template (any time / new chat).
    Exactly one of `text` / `template` is expected."""
    text: Optional[str] = Field(None, min_length=1, max_length=4096)
    template: Optional[str] = Field(None, min_length=1, max_length=60)
    params: Optional[dict] = None


# =====================================================================
# CORPORATE BILL-TO-COMPANY (prompt 18, slice 7)
# =====================================================================
class CompanyCreate(BaseModel):
    """A corporate account the hotel bills instead of the guest."""
    name: str = Field(..., min_length=2, max_length=150)
    gstin: Optional[str] = Field(None, max_length=20)
    address: Optional[str] = Field(None, max_length=300)
    city: Optional[str] = Field(None, max_length=80)
    state: Optional[str] = Field(None, max_length=80)
    state_code: Optional[str] = Field(None, max_length=4)
    contact_person: Optional[str] = Field(None, max_length=100)
    phone: Optional[str] = Field(None, max_length=20)
    email: Optional[str] = Field(None, max_length=120)
    credit_limit: float = Field(default=0, ge=0, le=100_000_000)
    credit_days: int = Field(default=30, ge=0, le=365)
    payment_terms: Optional[str] = Field(None, max_length=120)
    notes: Optional[str] = None


class CompanyUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=2, max_length=150)
    gstin: Optional[str] = Field(None, max_length=20)
    address: Optional[str] = Field(None, max_length=300)
    city: Optional[str] = Field(None, max_length=80)
    state: Optional[str] = Field(None, max_length=80)
    state_code: Optional[str] = Field(None, max_length=4)
    contact_person: Optional[str] = Field(None, max_length=100)
    phone: Optional[str] = Field(None, max_length=20)
    email: Optional[str] = Field(None, max_length=120)
    credit_limit: Optional[float] = Field(None, ge=0, le=100_000_000)
    credit_days: Optional[int] = Field(None, ge=0, le=365)
    payment_terms: Optional[str] = Field(None, max_length=120)
    is_active: Optional[bool] = None
    notes: Optional[str] = None


class CompanyPaymentRecord(BaseModel):
    """Record a settlement received from a company (credits its city ledger)."""
    amount: float = Field(..., gt=0, le=100_000_000)
    method: str = Field(default="bank_transfer",
                        pattern="^(cash|upi|bank_transfer|cheque|card|adjustment)$")
    reference: Optional[str] = Field(None, max_length=120)   # UTR / cheque no / receipt
    description: Optional[str] = Field(None, max_length=300)
    company_invoice_id: Optional[int] = Field(None, gt=0)    # settle a specific consolidated bill
    client_ref: Optional[str] = Field(None, max_length=64)   # idempotent double-submit guard


class CompanyAdjustment(BaseModel):
    """A signed correction on the city ledger. Append-only — never edits an earlier row."""
    amount: float = Field(..., le=100_000_000)               # signed: + company owes more, - credit note
    reason: str = Field(..., min_length=3, max_length=300)
    client_ref: Optional[str] = Field(None, max_length=64)

    @field_validator("amount")
    @classmethod
    def not_zero(cls, v):
        if v == 0:
            raise ValueError("Adjustment amount cannot be zero")
        return v


class CompanyInvoiceCreate(BaseModel):
    """Raise one consolidated GST invoice for every stay transferred in the period."""
    period_from: date
    period_to: date
    notes: Optional[str] = Field(None, max_length=300)

    @field_validator("period_to")
    @classmethod
    def period_ordered(cls, v, info):
        start = info.data.get("period_from")
        if start and v < start:
            raise ValueError("period_to must be on or after period_from")
        return v


class FolioBillToRequest(BaseModel):
    """Route a folio (or specific lines) to a company, or back to the guest.

    `charge_ids` omitted = the whole stay. `override_reason` lets an admin push past the
    credit limit; the override is audited."""
    bill_to: str = Field(default="company", pattern="^(guest|company)$")
    company_id: Optional[int] = Field(None, gt=0)
    charge_ids: Optional[List[int]] = None
    override_reason: Optional[str] = Field(None, min_length=3, max_length=300)


# =====================================================================
# VENDOR / AMC TRACKING (prompt 18, slice 13)
# =====================================================================
VENDOR_CATEGORY_RE = CATEGORY_SLUG_RE   # editable list (F-A/FE-6); membership checked at the endpoint


class VendorCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=150)
    category: str = Field(default="other", pattern=VENDOR_CATEGORY_RE)
    contact_person: Optional[str] = Field(None, max_length=100)
    phone: Optional[str] = Field(None, max_length=20)
    email: Optional[str] = Field(None, max_length=120)
    gstin: Optional[str] = Field(None, max_length=20)
    address: Optional[str] = Field(None, max_length=300)
    notes: Optional[str] = None


class VendorUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=2, max_length=150)
    category: Optional[str] = Field(None, pattern=VENDOR_CATEGORY_RE)
    contact_person: Optional[str] = Field(None, max_length=100)
    phone: Optional[str] = Field(None, max_length=20)
    email: Optional[str] = Field(None, max_length=120)
    gstin: Optional[str] = Field(None, max_length=20)
    address: Optional[str] = Field(None, max_length=300)
    is_active: Optional[bool] = None
    notes: Optional[str] = None


class VendorContractCreate(BaseModel):
    title: str = Field(..., min_length=2, max_length=200)
    contract_type: str = Field(default="amc", pattern="^(amc|rental|service|supply)$")
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    renewal_reminder_days: int = Field(default=30, ge=1, le=365)
    amount: Optional[float] = Field(None, ge=0, le=100_000_000)
    billing_cycle: Optional[str] = Field(
        None, pattern="^(monthly|quarterly|half_yearly|annual|one_time)$")
    document_url: Optional[str] = Field(None, max_length=500)
    notes: Optional[str] = None

    @field_validator("end_date")
    @classmethod
    def dates_ordered(cls, v, info):
        start = info.data.get("start_date")
        if v and start and v < start:
            raise ValueError("end_date must be on or after start_date")
        return v


class VendorContractUpdate(BaseModel):
    title: Optional[str] = Field(None, min_length=2, max_length=200)
    contract_type: Optional[str] = Field(None, pattern="^(amc|rental|service|supply)$")
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    renewal_reminder_days: Optional[int] = Field(None, ge=1, le=365)
    amount: Optional[float] = Field(None, ge=0, le=100_000_000)
    billing_cycle: Optional[str] = Field(
        None, pattern="^(monthly|quarterly|half_yearly|annual|one_time)$")
    document_url: Optional[str] = Field(None, max_length=500)
    status: Optional[str] = Field(None, pattern="^(active|expired|cancelled)$")
    notes: Optional[str] = None


# =====================================================================
# STAFF ROSTER + ATTENDANCE (prompt 18, slices 12 & 9)
# =====================================================================
SHIFT_TYPE_RE = "^(morning|evening|night|general)$"


class StaffShiftCreate(BaseModel):
    user_id: int = Field(..., gt=0)
    shift_date: date
    shift_type: str = Field(default="general", pattern=SHIFT_TYPE_RE)
    start_time: Optional[time] = None
    end_time: Optional[time] = None
    role_label: Optional[str] = Field(None, max_length=40)
    status: str = Field(default="planned", pattern="^(planned|confirmed|swapped|absent)$")
    notes: Optional[str] = Field(None, max_length=300)


class StaffShiftUpdate(BaseModel):
    shift_type: Optional[str] = Field(None, pattern=SHIFT_TYPE_RE)
    start_time: Optional[time] = None
    end_time: Optional[time] = None
    role_label: Optional[str] = Field(None, max_length=40)
    status: Optional[str] = Field(None, pattern="^(planned|confirmed|swapped|absent)$")
    notes: Optional[str] = Field(None, max_length=300)


class RosterBulkCopy(BaseModel):
    """Copy a week of planned duties forward (the common way a roster is built)."""
    source_week_start: date
    target_week_start: date
    overwrite: bool = False


class AttendancePunch(BaseModel):
    """Clock in/out at the desk with the staff member's existing User.pin."""
    username: str = Field(..., min_length=1, max_length=50)
    pin: str = Field(..., min_length=3, max_length=10)
    station_id: Optional[str] = Field(None, max_length=50)
    note: Optional[str] = Field(None, max_length=300)


class AttendanceCardPunch(BaseModel):
    """Clock in/out by staff key-card tap — resolves users.staff_card_uid.

    The endpoint is live and testable now; the DESKTOP tap that feeds it waits on the
    proRFL staff-card capture (phase0/CAPTURE-PLAYBOOK.md)."""
    card_uid: str = Field(..., min_length=4, max_length=40)
    station_id: Optional[str] = Field(None, max_length=50)


class AttendanceManual(BaseModel):
    """Admin records or corrects a worked session (append-only history, audited)."""
    user_id: int = Field(..., gt=0)
    clock_in: datetime
    clock_out: Optional[datetime] = None
    note: Optional[str] = Field(None, max_length=300)

    @field_validator("clock_out")
    @classmethod
    def out_after_in(cls, v, info):
        start = info.data.get("clock_in")
        if v and start and v <= start:
            raise ValueError("clock_out must be after clock_in")
        return v


class StaffCardAssign(BaseModel):
    """Bind a staff key-card UID to a user (or clear it with null)."""
    card_uid: Optional[str] = Field(None, max_length=40)


class BackofficeConfigUpdate(BaseModel):
    """Admin-editable back-office settings (secrets never live here)."""
    company_credit_block: Optional[bool] = None
    company_default_credit_days: Optional[int] = Field(None, ge=0, le=365)
    company_invoice_prefix: Optional[str] = Field(None, min_length=2, max_length=8)
    vendor_renewal_alerts_enabled: Optional[bool] = None
    vendor_renewal_lead_days: Optional[int] = Field(None, ge=1, le=365)
    roster_default_shift_type: Optional[str] = Field(None, pattern=SHIFT_TYPE_RE)
    attendance_pin_enabled: Optional[bool] = None
    attendance_auto_close_minutes: Optional[int] = Field(None, ge=1, le=2880)         # <= 48 h
    # v4b8 (R20): every new maintenance ticket auto-assigns to this technician. 0 = nobody,
    # which keeps the old behaviour (the ticket stays open for a technician to claim).
    maintenance_default_assignee_id: Optional[int] = Field(None, ge=0)


# =====================================================================
# INVENTORY / STOCK (prompt 18c, slice 8)
# =====================================================================
class FraudConfigUpdate(BaseModel):
    """Admin-editable anti-fraud thresholds + approval gates (backlog v2 FE-12).
    Every field optional — only what's sent is changed."""
    cleaning_max_minutes: Optional[int] = Field(None, ge=0, le=10080)                 # 0 = off
    cleaning_min_minutes: Optional[int] = Field(None, ge=0, le=1440)  # 0 = off; flag cleans faster than this
    inspection_max_minutes: Optional[int] = Field(None, ge=0, le=10080)               # 0 = off
    allowed_issue_hours: Optional[str] = Field(None, pattern=r"^\d{1,2}-\d{1,2}$")
    allowed_stations: Optional[List[str]] = None      # [] = no station fencing
    repeat_refund_threshold: Optional[int] = Field(None, ge=1, le=100)
    refund_requires_owner_otp: Optional[bool] = None
    discount_otp_required: Optional[bool] = None
    void_otp_required: Optional[bool] = None
    card_issue_otp_required: Optional[bool] = None
    owner_otp_ttl_minutes: Optional[int] = Field(None, ge=1, le=1440)
    # v4b0 gates. ac_downgrade was env-only (os.getenv at reception.py) and therefore had
    # no switch on this screen at all — one of the reasons FE-10 appeared not to work.
    ac_downgrade_otp_required: Optional[bool] = None
    alt_room_type_otp_required: Optional[bool] = None
    comp_otp_required: Optional[bool] = None
    overstay_reverse_otp_required: Optional[bool] = None
    rs_cancel_otp_required: Optional[bool] = None
    checkout_no_card_otp_required: Optional[bool] = None
    ota_unverified_otp_required: Optional[bool] = None


STOCK_CATEGORY_RE = CATEGORY_SLUG_RE   # editable list (F-A/FE-6); membership checked at the endpoint
STOCK_UNIT_RE = "^(pcs|bottle|kg|litre|pack|roll|set)$"


class StockItemCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=150)
    sku: Optional[str] = Field(None, max_length=50)
    category: str = Field(default="other", pattern=STOCK_CATEGORY_RE)
    unit: str = Field(default="pcs", pattern=STOCK_UNIT_RE)
    reorder_threshold: float = Field(default=0, ge=0, le=1_000_000)
    opening_qty: float = Field(default=0, ge=0, le=1_000_000)   # seeds an initial 'adjust' movement
    sale_price: Optional[float] = Field(None, ge=0, le=1_000_000)
    gst_percent: Optional[float] = Field(None, ge=0, le=100)
    vendor_id: Optional[int] = Field(None, gt=0)
    notes: Optional[str] = None


class StockItemUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=2, max_length=150)
    sku: Optional[str] = Field(None, max_length=50)
    category: Optional[str] = Field(None, pattern=STOCK_CATEGORY_RE)
    unit: Optional[str] = Field(None, pattern=STOCK_UNIT_RE)
    reorder_threshold: Optional[float] = Field(None, ge=0, le=1_000_000)
    sale_price: Optional[float] = Field(None, ge=0, le=1_000_000)
    gst_percent: Optional[float] = Field(None, ge=0, le=100)
    vendor_id: Optional[int] = Field(None, gt=0)
    is_active: Optional[bool] = None
    notes: Optional[str] = None


class StockReceiveRequest(BaseModel):
    """Receive stock in (delta > 0). Optionally posts a petty-cash expense to the open shift."""
    qty: float = Field(..., gt=0, le=1_000_000)
    unit_cost: Optional[float] = Field(None, ge=0, le=1_000_000)
    post_expense: bool = False               # if true + unit_cost, log qty*unit_cost to expenses
    vendor_id: Optional[int] = Field(None, gt=0)
    reason: Optional[str] = Field(None, max_length=200)
    client_ref: Optional[str] = Field(None, max_length=80)


class StockAdjustRequest(BaseModel):
    """Correct stock (adjust = signed delta, e.g. a stock-count fix) or write off wastage (delta < 0)."""
    delta_qty: float = Field(..., le=1_000_000, ge=-1_000_000)
    type: str = Field(default="adjust", pattern="^(adjust|wastage)$")
    reason: str = Field(..., min_length=2, max_length=200)   # required for adjust/wastage
    client_ref: Optional[str] = Field(None, max_length=80)

    @field_validator("delta_qty")
    @classmethod
    def non_zero(cls, v):
        if v == 0:
            raise ValueError("delta_qty must be non-zero")
        return v


class StockConfigUpdate(BaseModel):
    low_stock_alerts_enabled: Optional[bool] = None
    low_stock_default_threshold: Optional[float] = Field(None, ge=0, le=1_000_000)


# ============================================================
# LINEN / LAUNDRY (FE-9)
# ============================================================
class LinenItemCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    unit: str = Field(default="pcs", max_length=20)
    launderable: bool = True
    reorder_threshold: float = Field(default=0, ge=0, le=1_000_000)
    opening_clean: float = Field(default=0, ge=0, le=1_000_000)   # seeds the initial clean/stock count
    notes: Optional[str] = Field(None, max_length=300)


class LinenItemUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=2, max_length=100)
    unit: Optional[str] = Field(None, max_length=20)
    launderable: Optional[bool] = None
    reorder_threshold: Optional[float] = Field(None, ge=0, le=1_000_000)
    is_active: Optional[bool] = None
    notes: Optional[str] = Field(None, max_length=300)


class LinenMoveRequest(BaseModel):
    """A single linen stage move (send-laundry / receive / replenish / issue). Qty is positive."""
    qty: float = Field(..., gt=0, le=1_000_000)
    reason: Optional[str] = Field(None, max_length=200)


class LinenSetItem(BaseModel):
    item_id: int = Field(..., gt=0)
    qty: float = Field(..., ge=0, le=100000)


class LinenSetUpdate(BaseModel):
    """Replace a room type's default linen set (rows with qty 0 are dropped)."""
    items: list[LinenSetItem] = Field(default_factory=list, max_length=100)


# =====================================================================
# GUEST COMPLAINTS (prompt 18c, slice 11) — a view over source='guest' tickets
# =====================================================================
COMPLAINT_CATEGORY_RE = CATEGORY_SLUG_RE   # editable list (F-A); membership checked at the endpoint
COMPLAINT_PRIORITY_RE = CATEGORY_SLUG_RE   # editable list (v3, family `priority`); checked at the endpoint


class PortalComplaintRequest(BaseModel):
    """v8q: a guest reports a problem from the in-room guest app."""
    category: str = Field("other", max_length=30)
    issue: str = Field("", max_length=400)
    client_ref: Optional[str] = Field(None, max_length=80)


class ComplaintCreate(BaseModel):
    """Front desk logs a guest's complaint against a stay (source='guest')."""
    issue: str = Field(..., min_length=3, max_length=500)
    booking_id: Optional[int] = None
    room_id: Optional[int] = None
    category: str = Field(default="other", pattern=COMPLAINT_CATEGORY_RE)
    priority: str = Field(default="normal", pattern=COMPLAINT_PRIORITY_RE)
    client_ref: Optional[str] = Field(None, max_length=80)


class ComplaintRespond(BaseModel):
    """Stamp first response (acknowledged to the guest); optionally add a note."""
    note: Optional[str] = Field(None, max_length=500)


class ComplaintEscalate(BaseModel):
    """Manually escalate a complaint (bumps escalation_level + alerts the owner)."""
    reason: Optional[str] = Field(None, max_length=200)


class ComplaintResolve(BaseModel):
    resolution_notes: Optional[str] = Field(None, max_length=500)


class ComplaintBulkResolve(BaseModel):
    """Resolve several complaints at once (clear a backlog). Already-closed ones are skipped."""
    ids: List[int] = Field(..., min_length=1, max_length=200)
    resolution_notes: Optional[str] = Field(None, max_length=500)


class ComplaintCompensate(BaseModel):
    """Admin logs a goodwill credit to the guest's folio (reason required, audited)."""
    amount: float = Field(..., gt=0, le=1_000_000)
    reason: str = Field(..., min_length=2, max_length=200)
    client_ref: Optional[str] = Field(None, max_length=80)


class ComplaintConfigUpdate(BaseModel):
    complaint_sla_response_minutes_urgent: Optional[int] = Field(None, ge=1, le=10080)
    complaint_sla_response_minutes_high: Optional[int] = Field(None, ge=1, le=10080)
    complaint_sla_response_minutes_normal: Optional[int] = Field(None, ge=1, le=10080)
    complaint_sla_response_minutes_low: Optional[int] = Field(None, ge=1, le=10080)
    complaint_sla_resolve_minutes_urgent: Optional[int] = Field(None, ge=1, le=43200)
    complaint_sla_resolve_minutes_high: Optional[int] = Field(None, ge=1, le=43200)
    complaint_sla_resolve_minutes_normal: Optional[int] = Field(None, ge=1, le=43200)
    complaint_sla_resolve_minutes_low: Optional[int] = Field(None, ge=1, le=43200)
    complaint_escalation_enabled: Optional[bool] = None
    complaint_auto_compensation_enabled: Optional[bool] = None


# =====================================================================
# GUEST EXTRAS / IN-ROOM QR PORTAL (prompt 18d, slice 10)
# =====================================================================
MENU_CATEGORY_RE = CATEGORY_SLUG_RE   # editable list (F-A); membership checked at the endpoint


class RoomServiceLine(BaseModel):
    menu_item_id: int = Field(..., gt=0)
    qty: int = Field(default=1, ge=1, le=50)


class RoomServiceOrder(BaseModel):
    """Guest places a room-service order from the portal. Creates a request; the desk posts the
    folio charge on fulfil (no charge without staff)."""
    items: List[RoomServiceLine] = Field(..., min_length=1)
    note: Optional[str] = Field(None, max_length=300)
    client_ref: Optional[str] = Field(None, max_length=80)


class DeskRoomServiceOrder(BaseModel):
    """Staff take a room-service order on the tablet / desk (TBC-4). Prices are NEVER taken
    from the client — the server re-reads the menu, exactly as it does for a guest order."""
    booking_id: int = Field(..., gt=0)
    # v5n: WHICH room ordered. A booking can be several rooms, and the room decides which KOT the
    # kitchen prints and which room the charge is attributed to. Omitted = the stay's first room
    # (what every order did before this field existed).
    room_id: Optional[int] = Field(None, gt=0)
    items: List[RoomServiceLine] = Field(..., min_length=1)
    note: Optional[str] = Field(None, max_length=300)
    client_ref: Optional[str] = Field(None, max_length=80)
    # v4b5 (R1): one press = order + kitchen docket + charge + guest bill. Staff are standing
    # at the counter with the guest, so the two-step "place now, deliver later" dance was pure
    # friction for an order THEY take. Guest QR-portal orders keep their separate Deliver —
    # the guest placed those, so someone must still confirm the food arrived before billing.
    deliver_now: bool = False


class RoomServiceCancel(BaseModel):
    """Cancel an undelivered room-service order (v4b5). A reason is mandatory, and an owner
    code is required when `rs_cancel_otp_required` is armed — before this, any tablet login
    could silently dismiss an order that already had a KOT number against it."""
    reason: str = Field(..., min_length=3, max_length=200)
    owner_otp_id: Optional[int] = Field(None, gt=0)
    owner_otp_code: Optional[str] = Field(None, min_length=4, max_length=10)


class WakeupRequest(BaseModel):
    time: str = Field(..., pattern=r"^([01]\d|2[0-3]):[0-5]\d$")   # HH:MM (24h)
    note: Optional[str] = Field(None, max_length=300)
    client_ref: Optional[str] = Field(None, max_length=80)


class CabRequest(BaseModel):
    pickup_time: Optional[str] = Field(None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    destination: str = Field(..., min_length=2, max_length=200)
    passengers: int = Field(default=1, ge=1, le=20)
    note: Optional[str] = Field(None, max_length=300)
    client_ref: Optional[str] = Field(None, max_length=80)


class WifiRequestBody(BaseModel):
    client_ref: Optional[str] = Field(None, max_length=80)


class CheckoutRequestBody(BaseModel):
    note: Optional[str] = Field(None, max_length=300)
    client_ref: Optional[str] = Field(None, max_length=80)


class RequestActionRequest(BaseModel):
    """Desk acts on a guest request (acknowledge / complete / dismiss). For a room-service
    completion the desk may add/override a resolution note; the charge is posted from the order."""
    note: Optional[str] = Field(None, max_length=300)
    code: Optional[str] = Field(None, max_length=40)   # WiFi voucher code issued on manual fulfil


class MenuTimeWindow(BaseModel):
    """A time-of-day window a menu item is orderable in (IST, 24h HH:MM)."""
    start: str = Field(..., pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    end: str = Field(..., pattern=r"^([01]\d|2[0-3]):[0-5]\d$")


class MenuItemCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=150)
    description: Optional[str] = Field(None, max_length=300)
    category: str = Field(default="food", pattern=MENU_CATEGORY_RE)
    price: float = Field(..., ge=0, le=1_000_000)
    gst_percent: Optional[float] = Field(None, ge=0, le=100)
    is_available: bool = True
    available_windows: Optional[List[MenuTimeWindow]] = None   # empty/None = all day
    sort_order: int = Field(default=0, ge=0, le=10_000)
    stock_item_id: Optional[int] = Field(None, gt=0)


class MenuItemUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=2, max_length=150)
    description: Optional[str] = Field(None, max_length=300)
    category: Optional[str] = Field(None, pattern=MENU_CATEGORY_RE)
    price: Optional[float] = Field(None, ge=0, le=1_000_000)
    gst_percent: Optional[float] = Field(None, ge=0, le=100)
    is_available: Optional[bool] = None
    available_windows: Optional[List[MenuTimeWindow]] = None
    sort_order: Optional[int] = Field(None, ge=0, le=10_000)
    stock_item_id: Optional[int] = Field(None, gt=0)


class MenuAvailabilityUpdate(BaseModel):
    """Reception's quick on/off toggle for a menu item (windows stay admin-managed)."""
    is_available: bool


class PortalSessionRequest(BaseModel):
    """Desk mints (or re-fetches) the in-room QR session for a checked-in booking."""
    booking_id: int = Field(..., gt=0)
    # v5n: which room's portal. A booking can be several rooms and each one needs its own QR card,
    # wifi voucher and request attribution. Omitted = the stay's first room (pre-v5n behaviour).
    room_id: Optional[int] = Field(None, gt=0)


class PortalConfigUpdate(BaseModel):
    guest_portal_enabled: Optional[bool] = None
    portal_room_service_enabled: Optional[bool] = None
    portal_wifi_enabled: Optional[bool] = None
    portal_wakeup_enabled: Optional[bool] = None
    portal_cab_enabled: Optional[bool] = None
    portal_contactless_checkout_enabled: Optional[bool] = None
    wifi_ssid: Optional[str] = Field(None, max_length=60)
    wifi_voucher_mode: Optional[str] = Field(None, pattern="^(auto|manual)$")

