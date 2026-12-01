"""Which room to suggest for an arrival: rotation, longest since last checkout (owner, 21 Oct).

The owner: "system should suggest room which has not been booked for a long time (some kind of round
robin)". Rooms are only chosen at check-in, so this is ADVISORY - it is printed on the arrival report
and reserves nothing. Read-only: no row is written.

The rule, per room type:
* A room can be suggested when it is active, not maintenance / blocked, and not occupied past the
  day by a guest who is checked in.
* The room that was RELEASED longest ago comes first; a room never released at all comes before
  every other. A room whose in-house guest leaves on or before the day counts as released on that
  departure date, so it naturally falls behind rooms that are already empty.
* For TODAY a clean / inspected room wins a tie, and a room whose guest is still in (due out) goes
  after every empty one.
* One room is never suggested twice on one report: demands are served in the order given (the
  caller puts confirmed stays before unconfirmed drafts, then by expected arrival).
* None of the booked type left: rooms whose ALTERNATE type is the booked type, labelled so
  (selling one still needs the owner's code at check-in).
* v8z.10 (owner, 1 Dec): a room whose guest is still in is only suggested when that guest is due out
  at least CLEANING_GAP_MINUTES before the new guest is expected (rooms run 24 hours, so "due out on
  the day" is not enough), and the note says when they leave. Too tight: another room of the type (or
  an alternate) that is free in time. None at all in time: the least-bad room, marked "rooms full".

⚠️ `checked_out_at` (booking and booking_item) is a naive-UTC instant; it is only compared with other
UTC instants here and turned into a business date through `clock.business_date_of` for display.
"""

from datetime import datetime, time, timedelta

from sqlalchemy import func

from models import Booking, BookingItem, HousekeepingStatus, Room
from utils import clock, ordering
from utils.availability import OUT_OF_SERVICE_STATUSES
from utils.housekeeping import effective_hk_status

_READY_HK = ("clean", "inspected", "vacant")
CLEANING_GAP_MINUTES = 30       # owner, 1 Dec: at least 30 minutes to clean between two guests


def _last_release(db) -> dict:
    """{room_id: last checkout instant (UTC)} over every departed room. Per-room stamps (048) where
    they exist, else the booking's own (rows from before the split)."""
    out = {}
    q = (db.query(BookingItem.room_id,
                  func.max(func.coalesce(BookingItem.checked_out_at, Booking.checked_out_at)))
         .join(Booking, Booking.booking_id == BookingItem.booking_id)
         .filter(BookingItem.room_id.isnot(None),
                 (BookingItem.checked_out_at.isnot(None)) | (Booking.status == "checked_out"))
         .group_by(BookingItem.room_id))
    for room_id, at in q.all():
        if at is not None:
            out[room_id] = at
    return out


def _in_house(db) -> dict:
    """{room_id: (departure date, due-out moment)} for every room a checked-in guest is in right now.
    The moment is the stay's own checkout moment (24h from arrival / OTA noon / an hourly extension -
    reception.booking_checkout_moment, the same one the card and the overstay sweep use)."""
    from routers.reception import booking_checkout_moment
    out = {}
    rows = (db.query(BookingItem, Booking)
            .join(Booking, Booking.booking_id == BookingItem.booking_id)
            .filter(BookingItem.room_id.isnot(None),
                    BookingItem.checked_in_at.isnot(None),
                    BookingItem.checked_out_at.is_(None),
                    Booking.status == "checked_in").all())
    for it, b in rows:
        dep = it.check_out or b.check_out
        if dep is None:
            continue
        try:
            due = booking_checkout_moment(b, item=it)
        except Exception:                       # never let one odd stay hide the report
            due = datetime.combine(dep, time(hour=12))
        prev = out.get(it.room_id)
        if prev is None or (dep, due) > prev:
            out[it.room_id] = (dep, due)
    return out


def candidate_rooms(db, day) -> list:
    """Every room that could take a guest arriving on `day`, best first, as dicts:
    {room, room_type_id, alt_room_type_id, released_at, due_out, reason}."""
    today = clock.business_today()
    released = _last_release(db)
    in_house = _in_house(db)
    hk = {r.room_id: r.status for r in db.query(HousekeepingStatus).all()}

    out = []
    for room in db.query(Room).filter(Room.is_active.is_(True)).all():
        if (room.status or "") in OUT_OF_SERVICE_STATUSES:
            continue
        due_out = due_at = None
        at = released.get(room.room_id)
        if room.room_id in in_house:
            dep, due_at = in_house[room.room_id]
            if dep > day:
                continue                      # occupied through the arrival night
            due_out = dep
            at = clock.to_utc(datetime.combine(dep, time(hour=12)))   # released on departure
        elif day == today and room.status == "occupied":
            continue                          # occupied with no stay we can see: never suggest it
        hk_status = (effective_hk_status(room, hk.get(room.room_id)) or "").strip().lower()
        if due_out is not None:
            reason = f"guest due out {due_out:%d %b}"
        elif at is None:
            reason = "never used"
        else:
            reason = f"last out {clock.business_date_of(at):%d %b}"
        out.append({
            "room": room,
            "room_type_id": room.room_type_id,
            "alt_room_type_id": room.alt_room_type_id,
            "released_at": at,
            "due_out": due_out,
            "due_at": due_at,                 # v8z.10: when the guest still in is due to leave
            "hk_status": hk_status or None,
            "reason": reason,
            "_key": (
                1 if (day == today and due_out is not None) else 0,   # today: empty rooms first
                0 if at is None else 1,                               # never released first
                at or datetime.min,                                   # then longest since checkout
                0 if (day != today or hk_status in _READY_HK) else 1,   # today: ready room wins a tie
                ordering.room_number_sort_key(room.room_number),
            ),
        })
    out.sort(key=lambda c: c["_key"])
    return out


def _mins(td) -> str:
    m = int(round(td.total_seconds() / 60))
    return f"{m // 60}h {m % 60:02d}m" if m >= 60 else f"{m} min"


def _free_at(c, now):
    """When the room can take the next guest: the guest still in leaves (or now, if they are already
    past it and still in), plus the cleaning gap. None = empty already."""
    if c.get("due_at") is None:
        return None
    left = max(c["due_at"], now) if now is not None else c["due_at"]
    return left + timedelta(minutes=CLEANING_GAP_MINUTES)


def _note(c, expected_at, now, day, fits):
    """The words under the suggested room when a guest is still in it."""
    due = c["due_at"]
    when = f"{due:%H:%M}" if due.date() == day else f"{due:%d %b %H:%M}"
    over = now is not None and due < now
    leaves = f"guest was due out {when} - still in" if over else f"guest due out {when}"
    if expected_at is None:
        return leaves
    left = max(due, now) if over else due
    gap = expected_at - left
    if fits:
        return f"{leaves} ({_mins(gap)} before arrival)"
    if gap.total_seconds() < 0:
        return (f"ROOMS FULL - {leaves}, {_mins(-gap)} AFTER the arrival time "
                f"({CLEANING_GAP_MINUTES} min needed to clean)")
    return (f"ROOMS FULL - {leaves}, only {_mins(gap)} before arrival "
            f"({CLEANING_GAP_MINUTES} min needed to clean)")


def suggest_rooms(db, day, demands) -> dict:
    """Allocate one suggested room per demand.

    `demands` is an ordered list of (key, room_type_id) or (key, room_type_id, expected_at); earlier
    demands get the better rooms. Returns {key: {room_id, room_number, reason, alt, tight, due_out_at}
    | None}; None = nothing of that type (or its alternates) is free that day, or the room type is
    unknown. v8z.10: with `expected_at`, a room whose guest is still in must be free (guest gone +
    CLEANING_GAP_MINUTES) by then; when no room of the type or its alternates is, the first one is
    returned with `tight` = True and a "ROOMS FULL" reason.
    """
    pool = candidate_rooms(db, day)
    now = clock.now_local().replace(tzinfo=None) if day == clock.business_today() else None
    used, out = set(), {}
    for demand in demands:
        key, rt_id = demand[0], demand[1]
        expected_at = demand[2] if len(demand) > 2 else None
        if expected_at is not None and getattr(expected_at, "tzinfo", None) is not None:
            expected_at = expected_at.replace(tzinfo=None)

        def fits(c):
            free = _free_at(c, now)
            return free is None or expected_at is None or free <= expected_at

        pick, alt, tight = None, False, False
        if rt_id:
            mine = [c for c in pool if c["room_type_id"] == rt_id and c["room"].room_id not in used]
            alts = [c for c in pool if c["alt_room_type_id"] == rt_id and c["room"].room_id not in used]
            pick = next((c for c in mine if fits(c)), None)
            if pick is None:
                pick = next((c for c in alts if fits(c)), None)
                alt = pick is not None
            if pick is None and (mine or alts):
                # nothing free in time: the room that frees up first, flagged
                both = [(c, False) for c in mine] + [(c, True) for c in alts]
                pick, alt = min(both, key=lambda x: (_free_at(x[0], now) or datetime.min, x[1]))
                tight = True
        if pick is None:
            out[key] = None
            continue
        used.add(pick["room"].room_id)
        reason = (_note(pick, expected_at, now, day, not tight) if pick.get("due_at") is not None
                  else pick["reason"])
        out[key] = {"room_id": pick["room"].room_id,
                    "room_number": pick["room"].room_number,
                    "reason": reason + (" (alt type)" if alt else ""),
                    "alt": alt, "tight": tight,
                    "due_out_at": pick["due_at"].isoformat() if pick.get("due_at") else None}
    return out
