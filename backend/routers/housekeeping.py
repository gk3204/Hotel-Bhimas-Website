"""Housekeeping endpoints (prompt 13): room cleaning status, cleaning tasks, minibar
restock, and the 'inspected' re-sale gate.
v4b8: the separate `supervisor` role is gone — `housekeeper` both cleans and inspects.

Anti-fraud design:
- Cleaning status is set ONLY by the HOUSEKEEPER role (reception has no route here) so
  reception can't "park a room in cleaning" to hide it. The desktop shows housekeeping
  status READ-ONLY via GET /reception/board.
- A room becomes re-sellable only after a housekeeper/admin marks it INSPECTED
  (POST /housekeeping/rooms/{id}/inspect), which flips the coarse Room.status back to
  'vacant'. A merely-cleaned room stays Room.status='cleaning' (not bookable). The
  `housekeeping_auto_inspect` config (admin, app_settings) makes 'mark clean' also inspect.
- Room.status_changed_at is bumped on every coarse transition so the prompt-11
  cleaning_too_long fraud detector stays accurate.

Skeleton created in Milestone 0 (prompt 01); implemented here in prompt 13.
"""
import json
from utils import card_data   # v8y
import logging
from datetime import datetime, timedelta

from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from database import SessionLocal
from models import (Booking, BookingItem, CardIssuance, Folio, FolioCharge, FraudAlert, HousekeepingStatus,
                    HousekeepingTask, Room, User)
from schemas import (CleaningCardRequest, HousekeepingConfigUpdate, HousekeepingStatusUpdate,
                     InspectRequest, MinibarRestockRequest, TaskCompleteRequest)
from utils import ordering
from utils.auth_utils import (require_admin, require_housekeeper_or_admin,
                              require_reception_or_admin,
                              require_supervisor_or_admin, require_roles)

# Housekeeping board is readable by the housekeeper who works it, plus admin.
_board_viewer = require_roles("admin", "housekeeper")
from services import folio_resolver
from utils.audit import write_audit, _resolve_user_id
from utils.housekeeping import (set_hk_status, cleaning_card_state, active_cleaning_card,
                                unreturned_cleaning_card,
                                open_checkout_clean_task, effective_hk_status,
                                active_viewing_card, resolve_card_alerts)
from utils.settings import (HK_AUTO_INSPECT_KEY, get_fraud_config, get_housekeeping_config,
                            set_setting, validate_category)
from routers.folio import _recompute
from utils import clock          # F-03: one clock - see utils/clock.py

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/housekeeping", tags=["Housekeeping"])


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@router.get("/health", dependencies=[Depends(require_housekeeper_or_admin)])
def health():
    return {"status": "ok", "module": "housekeeping"}


# ---------------------------------------------------------------- helpers

def _staff_name(db: Session, user_id):
    if not user_id:
        return None
    u = db.query(User).filter(User.user_id == user_id).first()
    return (u.full_name or u.username) if u else None


def _task_dict(db: Session, t: HousekeepingTask, room: Room = None) -> dict:
    room = room or db.query(Room).filter(Room.room_id == t.room_id).first()
    return {
        "id": t.id,
        "room_id": t.room_id,
        "room_number": room.room_number if room else None,
        "type": t.type,
        "status": t.status,
        "assigned_to": t.assigned_to,
        "assigned_to_name": _staff_name(db, t.assigned_to),
        "booking_id": t.booking_id,
        "checklist": json.loads(t.checklist) if t.checklist else None,
        "photo_url": t.photo_url,
        "created_at": clock.to_local(t.created_at).isoformat() if t.created_at else None,
        "started_at": clock.to_local(t.started_at).isoformat() if t.started_at else None,
        "done_at": clock.to_local(t.done_at).isoformat() if t.done_at else None,
    }


def _is_cleaning_record(t: HousekeepingTask) -> bool:
    """True when this task carries a record of somebody actually working the room.

    Deliberately NOT `done_at is not None`: inspect_room closes every open task for the room,
    stamping done_at on tasks nobody ever touched. Only a picked cleaner name, an assignee or
    a start time means real work.
    """
    return bool(t.cleaned_by_name) or t.assigned_to is not None or t.started_at is not None


def _cleaning_record(tasks) -> HousekeepingTask:
    """The task that answers 'who cleaned this room', from a newest-first list.

    A room can hold a NEWER task that nobody has worked yet — a touch-up raised minutes after
    the checkout clean was finished. Taking the newest task of any status would let that empty
    row shadow the completed clean and report the room as cleaned by nobody, so prefer the
    newest worked task and fall back to the newest task only when none has been worked.
    """
    for t in tasks:
        if _is_cleaning_record(t):
            return t
    return tasks[0] if tasks else None


def _get_task(db: Session, task_id: int) -> HousekeepingTask:
    t = db.query(HousekeepingTask).filter(HousekeepingTask.id == task_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Task not found")
    return t


# ---------------------------------------------------------------- rooms + status

@router.get("/rooms")
def list_rooms(mine: bool = Query(False), db: Session = Depends(get_db),
               user=Depends(_board_viewer)):
    """All active rooms + housekeeping status + the room's open cleaning task (if any).
    `mine=true` limits to rooms whose open task is unassigned or assigned to the caller
    (the housekeeper 'my rooms' view)."""
    me = _resolve_user_id(db, user)
    rows = db.query(Room, HousekeepingStatus).outerjoin(
        HousekeepingStatus, Room.room_id == HousekeepingStatus.room_id,
    ).filter(Room.is_active == True).order_by(  # noqa: E712
        *ordering.room_number_key(Room.room_number)).all()

    # open task per room (pending/in_progress) + most-recent task per room (any status,
    # for the 'cleaned by' name), both newest-first / first-wins.
    open_tasks, last_tasks, worked_tasks = {}, {}, {}
    for t in db.query(HousekeepingTask).order_by(HousekeepingTask.created_at.desc()).all():
        last_tasks.setdefault(t.room_id, t)
        if _is_cleaning_record(t):
            worked_tasks.setdefault(t.room_id, t)   # see _cleaning_record()
        if t.status in ("pending", "in_progress"):
            open_tasks.setdefault(t.room_id, t)

    name_cache = {}
    def _name(uid):
        if uid not in name_cache:
            name_cache[uid] = _staff_name(db, uid)
        return name_cache[uid]

    out = []
    for r, hk in rows:
        task = open_tasks.get(r.room_id)
        if mine and task is not None and task.assigned_to not in (None, me):
            continue
        last = worked_tasks.get(r.room_id) or last_tasks.get(r.room_id)
        out.append({
            "room_id": r.room_id,
            "room_number": r.room_number,
            "room_status": r.status,
            "housekeeping_status": effective_hk_status(r, hk.status if hk else None),   # v6m.8
            "updated_at": clock.to_local(hk.updated_at).isoformat() if hk and hk.updated_at else None,
            "photo_url": hk.photo_url if hk else None,
            # card-lock rooms are cleaning-card driven (no manual start); key rooms keep manual buttons.
            "lock_type": r.lock_type,
            "lock_room": card_data.room_lock_number(r),   # v8y: the number on the door's cards
            "open_task": _task_dict(db, task, r) if task else None,
            "cleaned_by": _name(last.assigned_to) if last and last.assigned_to else None,  # ALT-7
            # v4b8: the PICKED names, shown as their own columns on the housekeeping board.
            "cleaned_by_name": last.cleaned_by_name if last else None,
            "inspected_by_name": last.inspected_by_name if last else None,
        })
    return {"rooms": out, "config": get_housekeeping_config(db)}


@router.get("/tasks")
def list_tasks(status: str = Query(None), mine: bool = Query(False),
               db: Session = Depends(get_db), user=Depends(_board_viewer)):
    """Cleaning tasks (filter by status; `mine=true` = unassigned or mine)."""
    me = _resolve_user_id(db, user)
    q = db.query(HousekeepingTask)
    if status:
        q = q.filter(HousekeepingTask.status == status)
    if mine:
        q = q.filter((HousekeepingTask.assigned_to == me) | (HousekeepingTask.assigned_to.is_(None)))
    tasks = q.order_by(HousekeepingTask.created_at.desc()).all()
    return {"tasks": [_task_dict(db, t) for t in tasks]}


@router.post("/tasks/{task_id}/start")
def start_task(task_id: int, db: Session = Depends(get_db),
               user=Depends(require_housekeeper_or_admin)):
    """Housekeeper starts cleaning: task -> in_progress, room -> cleaning, claim if unassigned."""
    t = _get_task(db, task_id)
    if t.status == "done":
        raise HTTPException(status_code=409, detail="Task is already done")
    me = _resolve_user_id(db, user)
    t.status = "in_progress"
    if t.started_at is None:
        t.started_at = datetime.utcnow()
    if t.assigned_to is None:
        t.assigned_to = me  # pooled -> claim on start
    room = db.query(Room).filter(Room.room_id == t.room_id).first()
    if room and room.status not in ("occupied",):
        if room.status != "cleaning":
            room.status = "cleaning"
            room.status_changed_at = datetime.utcnow()
    set_hk_status(db, t.room_id, "cleaning", user=user)
    db.commit()
    write_audit(db, user, "housekeeping.task_start", "housekeeping_task", t.id,
                after={"room_id": t.room_id}, client="housekeeper", commit=True)
    return _task_dict(db, t, room)


@router.post("/tasks/{task_id}/complete")
def complete_task(task_id: int, data: TaskCompleteRequest, db: Session = Depends(get_db),
                  user=Depends(require_housekeeper_or_admin)):
    """Mark a room clean. Room stays 'cleaning' (awaiting inspection) unless the
    `housekeeping_auto_inspect` config is on, in which case it is also inspected
    (Room.status -> vacant, re-sellable). Idempotent: re-completing a done task no-ops."""
    t = _get_task(db, task_id)
    room = db.query(Room).filter(Room.room_id == t.room_id).first()
    if t.status == "done":
        return {**_task_dict(db, t, room), "duplicate": True}  # idempotent

    photo = data.photo_ref
    t.status = "done"
    t.done_at = datetime.utcnow()
    if t.assigned_to is None:
        t.assigned_to = _resolve_user_id(db, user)
    if data.checklist is not None:
        t.checklist = json.dumps(data.checklist, default=str)
    if photo is not None:
        t.photo_url = photo
    if data.client_ref:
        t.client_ref = data.client_ref
    # v4b8: the NAME the housekeeper picked, validated against the admin-editable list.
    # Kept alongside `assigned_to` (the login), not instead of it.
    if data.cleaned_by_name:
        t.cleaned_by_name = validate_category(db, "cleaned_by", data.cleaned_by_name)

    set_hk_status(db, t.room_id, "clean", user=user, photo_url=photo)

    auto = get_housekeeping_config(db)["auto_inspect"]
    inspected = False
    if auto and room is not None:
        set_hk_status(db, t.room_id, "inspected", user=user)
        if room.status == "cleaning":
            room.status = "vacant"
            room.status_changed_at = datetime.utcnow()
        inspected = True

    db.commit()
    write_audit(db, user, "housekeeping.task_complete", "housekeeping_task", t.id,
                after={"room_id": t.room_id, "auto_inspected": inspected}, client="housekeeper", commit=True)
    return {**_task_dict(db, t, room), "auto_inspected": inspected}


@router.post("/rooms/{room_id}/status")
def set_room_status(room_id: int, data: HousekeepingStatusUpdate, db: Session = Depends(get_db),
                    user=Depends(require_housekeeper_or_admin)):
    """Housekeeper sets a room's cleaning state directly (dirty|cleaning|clean|maintenance|dnd).
    Cannot set 'inspected' (admin gate) or 'vacant' (re-sale). Reception has no access."""
    room = db.query(Room).filter(Room.room_id == room_id).first()
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")
    set_hk_status(db, room_id, data.status, user=user, photo_url=data.photo_ref)

    # reflect coarse Room.status where it is safe (never touch an occupied room's coarse
    # status except to flag maintenance; never set vacant/occupied here).
    before = room.status
    if data.status == "maintenance" and room.status != "occupied":
        room.status = "maintenance"
    elif data.status in ("dirty", "cleaning", "clean") and room.status not in ("occupied", "maintenance", "blocked"):
        room.status = "cleaning"
    if room.status != before:
        room.status_changed_at = datetime.utcnow()

    db.commit()
    write_audit(db, user, "housekeeping.set_status", "room", room_id,
                before={"room_status": before},
                after={"housekeeping_status": data.status, "room_status": room.status},
                client="housekeeper", commit=True)
    return {"room_id": room_id, "housekeeping_status": data.status, "room_status": room.status}


@router.post("/rooms/{room_id}/inspect")
def inspect_room(room_id: int, data: InspectRequest, db: Session = Depends(get_db),
                 user=Depends(require_supervisor_or_admin)):
    """Supervisor/admin marks a cleaned room INSPECTED -> re-sellable (Room.status=vacant).
    This is the anti-fraud gate: reception/housekeepers cannot make a room re-sellable."""
    room = db.query(Room).filter(Room.room_id == room_id).first()
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")
    if room.status == "occupied":
        raise HTTPException(status_code=409, detail="Cannot inspect an occupied room")

    # cleaned-by: the housekeeper on the room's most recent cleaning task (ALT-7). Captured
    # before we close tasks so the inspection records who actually cleaned the room.
    last_task = _cleaning_record(
        db.query(HousekeepingTask)
        .filter(HousekeepingTask.room_id == room_id)
        .order_by(HousekeepingTask.created_at.desc()).all())
    cleaned_by_id = last_task.assigned_to if last_task else None
    cleaned_by = _staff_name(db, cleaned_by_id)
    supervisor = _staff_name(db, _resolve_user_id(db, user))
    # v4b8: the PICKED names, validated against the admin-editable lists. These are a parallel
    # record to the login-derived ones above — "whose name goes on the sheet" vs "which login
    # did it" — so both are kept and neither overwrites the other.
    cleaned_by_name = (validate_category(db, "cleaned_by", data.cleaned_by_name)
                       if data.cleaned_by_name else
                       (last_task.cleaned_by_name if last_task else None))
    inspected_by_name = (validate_category(db, "inspected_by", data.inspected_by_name)
                         if data.inspected_by_name else None)

    set_hk_status(db, room_id, "inspected", user=user)
    before = room.status
    if room.status in ("cleaning", "inspected", "maintenance", "blocked"):
        room.status = "vacant"
        room.status_changed_at = datetime.utcnow()

    # close out any open cleaning tasks for the room
    for t in db.query(HousekeepingTask).filter(
            HousekeepingTask.room_id == room_id,
            HousekeepingTask.status.in_(["pending", "in_progress"])).all():
        t.status = "done"
        if t.done_at is None:
            t.done_at = datetime.utcnow()

    # Stamp the sign-off onto the room's most recent task, so the board can show it.
    if last_task is not None:
        if cleaned_by_name:
            last_task.cleaned_by_name = cleaned_by_name
        last_task.inspected_by_name = inspected_by_name
        last_task.inspected_at = datetime.utcnow()

    db.commit()
    write_audit(db, user, "housekeeping.inspect", "room", room_id,
                before={"room_status": before},
                after={"room_status": room.status, "note": data.note,
                       "cleaned_by": cleaned_by, "cleaned_by_id": cleaned_by_id,
                       "supervisor": supervisor,
                       "cleaned_by_name": cleaned_by_name,
                       "inspected_by_name": inspected_by_name},
                client="web", commit=True)
    return {"room_id": room_id, "housekeeping_status": "inspected", "room_status": room.status,
            "cleaned_by": cleaned_by, "supervisor": supervisor,
            "cleaned_by_name": cleaned_by_name, "inspected_by_name": inspected_by_name,
            "note": data.note}


# ---------------------------------------------------------------- cleaning card
# Reception hands the housekeeper a time-limited cleaning card for a dirty CARD-LOCK room. It may
# be encoded ONCE per cleaning cycle and only while the room is dirty. Encoding it AUTO-STARTS the
# cleaning task (no manual "Start cleaning"); returning it AUTO-FINISHES cleaning and leaves the
# room awaiting inspection. The card's validity window = the existing `cleaning_max_minutes` fraud
# threshold, so the current `cleaning_too_long` detector fires if the room runs over.

def _cleaning_card_payload(room: Room, card: CardIssuance) -> dict:
    from routers.reception import _room_code, lock_building_floor, lock_room_no  # lazy
    return {
        "card_id": card.id,
        "room_id": room.room_id,
        "room_number": room.room_number,
        "building": lock_building_floor(room)[0],   # v8c: the LOCK's, not the display layout
        "floor": lock_building_floor(room)[1],
        "room": lock_room_no(room),
        "area": 99,
        "room_code": card.room_code or _room_code(room),
        "valid_from": card.valid_from.isoformat() if card.valid_from else None,
        "valid_to": card.valid_to.isoformat() if card.valid_to else None,
        "cleaning_card": "active" if card.status == "active" else "used",
    }


@router.post("/rooms/{room_id}/cleaning-card")
def encode_cleaning_card(room_id: int, data: CleaningCardRequest, db: Session = Depends(get_db),
                         user=Depends(require_reception_or_admin)):
    """Encode a cleaning card for a dirty card-lock room (once per cycle) and auto-start cleaning.
    Returns the encode payload the desk feeds to the RFID encoder."""
    from routers.reception import _room_code
    room = db.query(Room).filter(Room.room_id == room_id).first()
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")

    # Idempotency: an offline re-flush with the same client_ref returns the original card.
    if data.client_ref:
        existing = db.query(CardIssuance).filter(
            CardIssuance.client_ref == data.client_ref,
            CardIssuance.card_type == "cleaning").first()
        if existing:
            return {**_cleaning_card_payload(room, existing), "duplicate": True}

    if room.lock_type == "key":
        raise HTTPException(status_code=409, detail="Key-lock room — no cleaning card is needed")
    if room.status != "cleaning":
        raise HTTPException(status_code=409, detail="Room is not awaiting cleaning (must be dirty)")
    if cleaning_card_state(db, room) != "none":
        raise HTTPException(status_code=409,
                            detail="A cleaning card has already been issued for this cleaning")

    # v6i: the cleaning card's validity is the cleaning-too-long window, now in MINUTES.
    # 0 (the documented "disabled") still has to give the card SOME life, so it falls back to an
    # hour exactly as it did before.
    minutes = get_fraud_config(db).get("cleaning_max_minutes") or 60
    valid_from = datetime.now()
    valid_to = valid_from + timedelta(minutes=minutes)
    task = open_checkout_clean_task(db, room.room_id)
    card = CardIssuance(
        booking_id=task.booking_id if task else None,
        room_id=room.room_id,
        card_uid=data.card_uid,
        card_type="cleaning",
        room_code=_room_code(room),
        valid_from=valid_from,
        valid_to=valid_to,
        issued_by=_resolve_user_id(db, user),
        station_id=_card_station(db, data, user),   # v7g
        status="active",
        issue_type="cleaning",
        client_ref=data.client_ref,
    )
    db.add(card)

    # Auto-start cleaning: the card IS the start signal for card-lock rooms.
    if task and task.status == "pending":
        task.status = "in_progress"
        if task.started_at is None:
            task.started_at = datetime.utcnow()
    set_hk_status(db, room.room_id, "cleaning", user=user)  # does NOT touch Room.status_changed_at
    db.flush()
    db.commit()
    db.refresh(card)
    write_audit(db, user, "housekeeping.cleaning_card_issue", "card", card.id,
                after={"room_id": room.room_id, "room_number": room.room_number,
                       # v6m.4: was `"hours": hours` - a name v6i removed when the window moved to
                       # minutes. Every encode on production raised NameError HERE, after the card was
                       # committed: the desk got a 500, never wrote the card, and the room showed
                       # "card out" with nothing in the housekeeper's hand (18 of 18 cards, Oct 2-4).
                       "valid_to": valid_to.isoformat(), "minutes": minutes,
                       "station_id": data.station_id, "client_ref": data.client_ref},
                client="desktop", commit=True)
    return _cleaning_card_payload(room, card)


def _card_station(db, data, user):
    """v7g (owner: "getting many off-station issuance fraud for clean card / view card cutting from
    same station"): the desk never sent its station for these two cards, so every one was recorded
    with NONE and raised off_station_issuance (production: 132 cleaning + 8 viewing cards in 10 days,
    all from FRONTDESK-1). Use what the desk sends; an older desk falls back to the station of the
    open cash shift - the user's own first, else the single front desk's."""
    if getattr(data, "station_id", None):
        return data.station_id
    try:
        from models import CashShift
        uid = _resolve_user_id(db, user)
        q = db.query(CashShift).filter(CashShift.status == "open")
        sh = (q.filter(CashShift.staff_id == uid).order_by(CashShift.opened_at.desc()).first() if uid else None) \
            or q.order_by(CashShift.opened_at.desc()).first()
        return sh.station_id if sh is not None else None
    except Exception:
        return None


class CardReturnRequest(BaseModel):
    """v7r (owner): a return is recorded only after the desk has really wiped the card. When the card
    cannot be brought back at all (lost / broken), the desk says so - with a reason - and the card is
    recorded LOST (not wiped: it still opens the door until it expires) and the owner is alerted."""
    card_missing: bool = False
    reason: Optional[str] = Field(None, max_length=200)
    # v8y: what was on the encoder - the card's data (it names the room it opened), or `blank` when the
    # card read blank. An older desk sends neither and is taken at its word, as before.
    card_uid: Optional[str] = Field(None, max_length=64)
    blank: bool = False


def _check_returned_card(room, card, data, kind):
    """v8y (owner): a returned cleaning / viewing card must be THIS room's card. A blank card cannot be
    told from any other blank card, so it is accepted only once the real card has expired (then it opens
    nothing whichever card it was); before that the real card may still be out - record it lost instead."""
    if data is None or data.card_missing:
        return
    if data.blank:
        if card.valid_to is not None and datetime.now() < card.valid_to:
            raise HTTPException(
                status_code=409,
                detail=f"That card is blank - a blank card cannot be checked (every wiped card looks the same). Room "
                       f"{room.room_number}'s {kind} card still opens the door until {card.valid_to:%H:%M}: place the "
                       f"real card, or record it lost.")
        return
    lr = card_data.card_lock_room(data.card_uid)
    mine = card_data.room_lock_number(room)
    if lr is not None and mine is not None and lr != mine:
        raise HTTPException(status_code=409,
                            detail=f"That card opens room {lr}, not room {room.room_number} - place room "
                                   f"{room.room_number}'s {kind} card.")


def _record_card_lost(db, room, card, data, user, kind):
    """Mark the card lost and raise a high 'card not returned' alert. Caller commits."""
    reason = (data.reason or "").strip()
    if len(reason) < 3:
        raise HTTPException(status_code=422, detail="Say what happened to the card (at least 3 characters)")
    card.status = "lost"
    # close the card's overdue alerts FIRST - done after, it would also close the alert raised below
    resolve_card_alerts(db, card.id, f"{kind.title()} card recorded LOST at {datetime.now():%d-%m %H:%M}: {reason}")
    db.add(FraudAlert(
        type="card_not_returned", severity="high", room_id=room.room_id, card_id=card.id,
        booking_id=card.booking_id,
        detail=json.dumps({"room_number": room.room_number, "card_type": kind,
                           "issued_at": str(clock.to_local(card.issued_at)) if card.issued_at else None,
                           "valid_to": str(card.valid_to) if card.valid_to else None, "reason": reason,
                           "recorded_by": (user or {}).get("username") or (user or {}).get("sub"),
                           "dedupe_key": f"card_not_returned:card:{card.id}"}, default=str),
        status="open"))
    return reason


@router.post("/rooms/{room_id}/cleaning-card/return")
def return_cleaning_card(room_id: int, data: Optional[CardReturnRequest] = Body(default=None),
                         db: Session = Depends(get_db),
                         user=Depends(require_reception_or_admin)):
    """Return (decode/wipe) the room's outstanding cleaning card and auto-finish cleaning:
    the task is marked done and the room is left awaiting inspection (NOT auto-vacant)."""
    room = db.query(Room).filter(Room.room_id == room_id).first()
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")
    if room.lock_type == "key":
        return {"room_id": room_id, "cleaning_card": "none", "noop": True}

    # v6m.15: also a card the sweep retired after the room was inspected - it was never handed back
    card = unreturned_cleaning_card(db, room_id)
    if not card:
        raise HTTPException(status_code=409, detail="No outstanding cleaning card for this room")
    room_was_cleaning = room.status == "cleaning"

    _check_returned_card(room, card, data, "cleaning")   # v8y
    lost_reason = None
    if data is not None and data.card_missing:      # v7r: lost, not wiped - recorded and alerted
        lost_reason = _record_card_lost(db, room, card, data, user, "cleaning")
    else:
        card.status = "erased"
        card.erased_at = clock.now_utc()          # F-03: an instant, stored UTC
        card.erased_by = _resolve_user_id(db, user)
        resolve_card_alerts(db, card.id, f"Cleaning card returned at {datetime.now():%d-%m %H:%M}.")   # v6x

    # Auto-finish cleaning -> awaiting inspection. Deliberately leave Room.status == "cleaning"
    # (even if auto-inspect is on) so the housekeeper still records cleaned-by/inspected-by.
    # v6m.15: a room already inspected (or let) keeps its state - returning the card only wipes it.
    if not room_was_cleaning:
        db.commit()
        write_audit(db, user, "housekeeping.cleaning_card_return", "card", card.id,
                    after={"room_id": room_id, "room_number": room.room_number,
                           "after_inspection": True, "card_missing": bool(lost_reason), "reason": lost_reason},
                    client="desktop", commit=True)
        return {"room_id": room_id, "cleaning_card": "lost" if lost_reason else "used", "task_done": False,
                "after_inspection": True}
    task = open_checkout_clean_task(db, room_id)
    if task and task.status in ("pending", "in_progress"):
        task.status = "done"
        if task.done_at is None:
            task.done_at = datetime.utcnow()
        if task.assigned_to is None:
            task.assigned_to = _resolve_user_id(db, user)
    set_hk_status(db, room_id, "clean", user=user)
    db.commit()
    write_audit(db, user, "housekeeping.cleaning_card_return", "card", card.id,
                after={"room_id": room_id, "room_number": room.room_number,
                       "card_missing": bool(lost_reason), "reason": lost_reason},
                client="desktop", commit=True)
    return {"room_id": room_id, "cleaning_card": "lost" if lost_reason else "used", "task_done": bool(task)}


CANCEL_WINDOW_MINUTES = 10


@router.post("/rooms/{room_id}/cleaning-card/cancel")
def cancel_cleaning_card(room_id: int, db: Session = Depends(get_db),
                         user=Depends(require_reception_or_admin)):
    """v6m.4: undo a cleaning card that was recorded but never WRITTEN (the encoder failed).

    The cleaning card is once per cleaning cycle, and the desk's own advice after an encoder failure
    was "Return, then retry" - but a returned card counts as this cycle's card, so the retry was
    refused. A cancelled card does not count: the task goes back to pending (its start time cleared,
    so the retry is not judged "cleaned too fast") and the room back to dirty. Reception may cancel
    within 10 minutes of the encode (the desk does it automatically on a failed write); admin any
    time. Audited."""
    room = db.query(Room).filter(Room.room_id == room_id).first()
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")
    card = active_cleaning_card(db, room_id)
    if not card:
        raise HTTPException(status_code=409, detail="No outstanding cleaning card for this room")
    age_min = ((datetime.now() - card.valid_from).total_seconds() / 60) if card.valid_from else 0
    if user.get("role") != "admin" and age_min > CANCEL_WINDOW_MINUTES:
        raise HTTPException(status_code=403,
                            detail=f"This cleaning card was cut {int(age_min)} minutes ago - only an admin can "
                                   f"cancel it now. If it was written, take it back with Return instead.")
    card.status = "cancelled"
    card.erased_at = clock.now_utc()
    card.erased_by = _resolve_user_id(db, user)
    task = open_checkout_clean_task(db, room_id)
    if task and task.status == "in_progress":
        task.status = "pending"
        task.started_at = None
    if room.status == "cleaning":
        set_hk_status(db, room_id, "dirty", user=user)
    db.commit()
    write_audit(db, user, "housekeeping.cleaning_card_cancel", "card", card.id,
                after={"room_id": room_id, "room_number": room.room_number,
                       "minutes_after_issue": round(age_min, 1)},
                client="desktop", commit=True)
    return {"room_id": room_id, "cleaning_card": "none", "cancelled_card_id": card.id}


# ---------------------------------------------------------------- v6x: room-VIEWING card
# Reception shows a vacant, ready room to a walk-in customer: a guest-style card for that room,
# valid for `viewing_card_minutes` (web Settings -> Front desk). It must come back and be wiped;
# one still out past its time raises a high `viewing_card_overdue` alert (utils/fraud_detection).

def _viewing_card_payload(room: Room, card: CardIssuance) -> dict:
    p = _cleaning_card_payload(room, card)
    p.pop("cleaning_card", None)
    p["viewing_card"] = "active" if card.status == "active" else card.status
    return p


@router.post("/rooms/{room_id}/viewing-card")
def encode_viewing_card(room_id: int, data: CleaningCardRequest, db: Session = Depends(get_db),
                        user=Depends(require_reception_or_admin)):
    """Record a room-viewing card for a VACANT card-lock room; the desk then writes it."""
    from routers.reception import _room_code
    from utils.settings import get_frontdesk_config
    room = db.query(Room).filter(Room.room_id == room_id).first()
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")
    if data.client_ref:
        existing = db.query(CardIssuance).filter(CardIssuance.client_ref == data.client_ref,
                                                 CardIssuance.card_type == "viewing").first()
        if existing:
            return {**_viewing_card_payload(room, existing), "duplicate": True}
    if room.lock_type == "key":
        raise HTTPException(status_code=409, detail="Key-lock room - show it with the key; no card is needed")
    if not room.is_active or room.status != "vacant":
        raise HTTPException(status_code=409,
                            detail=f"Room {room.room_number} is not vacant and ready ({room.status}) - "
                                   f"only an empty, inspected room can be shown")
    if active_viewing_card(db, room.room_id):
        raise HTTPException(status_code=409,
                            detail=f"A viewing card for room {room.room_number} is already out - return it first")
    minutes = get_frontdesk_config(db)["viewing_card_minutes"]
    valid_from = datetime.now()
    valid_to = valid_from + timedelta(minutes=minutes)
    card = CardIssuance(room_id=room.room_id, card_uid=data.card_uid, card_type="viewing",
                        room_code=_room_code(room), valid_from=valid_from, valid_to=valid_to,
                        issued_by=_resolve_user_id(db, user), station_id=_card_station(db, data, user),   # v7g
                        status="active", issue_type="viewing", client_ref=data.client_ref)
    db.add(card)
    db.commit()
    db.refresh(card)
    write_audit(db, user, "housekeeping.viewing_card_issue", "card", card.id,
                after={"room_id": room.room_id, "room_number": room.room_number,
                       "valid_to": valid_to.isoformat(), "minutes": minutes,
                       "station_id": data.station_id, "client_ref": data.client_ref},
                client="desktop", commit=True)
    return _viewing_card_payload(room, card)


@router.post("/rooms/{room_id}/viewing-card/return")
def return_viewing_card(room_id: int, data: Optional[CardReturnRequest] = Body(default=None),
                        db: Session = Depends(get_db),
                        user=Depends(require_reception_or_admin)):
    """The viewing card came back and was wiped: mark it erased and close any overdue alert."""
    room = db.query(Room).filter(Room.room_id == room_id).first()
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")
    card = active_viewing_card(db, room_id)
    if not card:
        raise HTTPException(status_code=409, detail="No viewing card is out for this room")
    late = card.valid_to is not None and datetime.now() > card.valid_to
    _check_returned_card(room, card, data, "viewing")   # v8y
    lost_reason = None
    if data is not None and data.card_missing:      # v7r: lost, not wiped - recorded and alerted
        lost_reason = _record_card_lost(db, room, card, data, user, "viewing")
    else:
        card.status = "erased"
        card.erased_at = clock.now_utc()
        card.erased_by = _resolve_user_id(db, user)
        resolve_card_alerts(db, card.id, f"Viewing card returned and wiped "
                                         f"{'(late) ' if late else ''}at {datetime.now():%d-%m %H:%M}.")
    db.commit()
    write_audit(db, user, "housekeeping.viewing_card_return", "card", card.id,
                after={"room_id": room_id, "room_number": room.room_number, "late": late,
                       "card_missing": bool(lost_reason), "reason": lost_reason},
                client="desktop", commit=True)
    return {"room_id": room_id, "viewing_card": "none", "returned_card_id": card.id, "late": late,
            "lost": bool(lost_reason)}


@router.post("/rooms/{room_id}/viewing-card/cancel")
def cancel_viewing_card(room_id: int, db: Session = Depends(get_db),
                        user=Depends(require_reception_or_admin)):
    """Undo a viewing card the encoder never WROTE (reception within 10 minutes, admin any time)."""
    room = db.query(Room).filter(Room.room_id == room_id).first()
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")
    card = active_viewing_card(db, room_id)
    if not card:
        raise HTTPException(status_code=409, detail="No viewing card is out for this room")
    age_min = ((datetime.now() - card.valid_from).total_seconds() / 60) if card.valid_from else 0
    if user.get("role") != "admin" and age_min > CANCEL_WINDOW_MINUTES:
        raise HTTPException(status_code=403,
                            detail=f"This viewing card was cut {int(age_min)} minutes ago - only an admin can "
                                   f"cancel it now. If it was written, take it back with Return instead.")
    card.status = "cancelled"
    card.erased_at = clock.now_utc()
    card.erased_by = _resolve_user_id(db, user)
    resolve_card_alerts(db, card.id, "Viewing card cancelled - it was never written.")
    db.commit()
    write_audit(db, user, "housekeeping.viewing_card_cancel", "card", card.id,
                after={"room_id": room_id, "room_number": room.room_number,
                       "minutes_after_issue": round(age_min, 1)},
                client="desktop", commit=True)
    return {"room_id": room_id, "viewing_card": "none", "cancelled_card_id": card.id}


# ---------------------------------------------------------------- minibar -> folio

@router.post("/minibar-restock")
def minibar_restock(data: MinibarRestockRequest, db: Session = Depends(get_db),
                    user=Depends(require_housekeeper_or_admin)):
    """Post a minibar consumption charge to the in-house guest's open folio."""
    item = db.query(BookingItem).join(Booking, BookingItem.booking_id == Booking.booking_id).filter(
        BookingItem.room_id == data.room_id,
        BookingItem.checked_out_at.is_(None),   # v8z.8: this ROOM has not left
        Booking.status == "checked_in",
    ).order_by(Booking.checked_in_at.desc()).first()
    if not item:
        raise HTTPException(status_code=409, detail="No in-house guest in this room")
    # v6e: a minibar line is unambiguously the ROOM's - housekeeping posts it from inside the
    # room. `item` is that room's booking item, so on a per-room stay it goes on that room's bill.
    _bk = db.query(Booking).filter(Booking.booking_id == item.booking_id).first()
    folio = folio_resolver.folio_for_item(db, _bk, item) if _bk is not None else None
    if not folio:
        raise HTTPException(status_code=409, detail="No folio for this stay")
    if folio.status != "open":
        raise HTTPException(status_code=409, detail="Folio is settled — cannot post a charge")
    # v4b6: a fully complimentary stay is charged nothing. The stock ledger below still moves —
    # the bottle physically left the fridge whether or not anyone paid for it.
    booking = db.query(Booking).filter(Booking.booking_id == item.booking_id).first()
    comped = booking is not None and getattr(booking, "comp_mode", "none") == "all"

    if data.client_ref:
        marker = f"[{data.client_ref}] {data.description}"
        dup = db.query(FolioCharge).filter(FolioCharge.folio_id == folio.id,
                                           FolioCharge.type == "minibar",
                                           FolioCharge.description == marker).first()
        if dup:
            return {"charge_id": dup.id, "duplicate": True, "folio_id": folio.id,
                    "balance": float(folio.balance or 0)}

    amount = 0.0 if comped else round(data.qty * data.unit_price, 2)
    desc = f"[{data.client_ref}] {data.description}" if data.client_ref else data.description
    charge = None
    if not comped:
        charge = FolioCharge(
            folio_id=folio.id, type="minibar", description=desc,
            qty=data.qty, unit_price=data.unit_price, amount=amount,
            gst_percent=data.gst_percent, posted_by=_resolve_user_id(db, user),
        )
        db.add(charge)
        _recompute(db, folio)   # flushes, so charge.id is available for the movement link below

    # Inventory (prompt 18c slice 8): if this minibar line names a stock item, record the
    # consumption on the stock ledger so the item's quantity decrements. Best-effort and
    # non-blocking — an unmatched description (or no inventory at all) just skips it.
    stock_item_id = None
    try:
        from routers.stock import record_movement
        from models import StockItem
        name = (data.description or "").strip()
        stock_item = (db.query(StockItem).filter(
            StockItem.is_active == True, StockItem.name.ilike(name)).first()   # noqa: E712
            if name else None)
        if stock_item is not None:
            mv = record_movement(db, stock_item, "consume", -abs(data.qty), user=user,
                                 reason=f"Minibar — room {data.room_id}",
                                 folio_charge_id=(charge.id if charge else None),
                                 client_ref=(f"minibar_consume:{charge.id}" if charge
                                             else f"minibar_comp:{item.booking_id}:{data.room_id}:"
                                                  f"{(data.description or '').strip()}"),
                                 commit=False)
            stock_item_id = stock_item.id
    except Exception as e:  # inventory is a soft add-on; never fail a folio post over it
        logger.warning(f"minibar stock consume skipped: {e}")

    db.commit()
    write_audit(db, user, "housekeeping.minibar_restock", "folio", folio.id,
                after={"charge_id": (charge.id if charge else None), "room_id": data.room_id,
                       "amount": amount, "complimentary": comped,
                       "description": data.description, "stock_item_id": stock_item_id},
                client="housekeeper", commit=True)
    return {"charge_id": (charge.id if charge else None), "duplicate": False,
            "folio_id": folio.id, "complimentary": comped,
            "amount": amount, "balance": float(folio.balance or 0),
            "stock_item_id": stock_item_id}


# ---------------------------------------------------------------- config

@router.get("/config")
def get_config(db: Session = Depends(get_db), user=Depends(require_housekeeper_or_admin)):
    return get_housekeeping_config(db)


@router.put("/config")
def update_config(data: HousekeepingConfigUpdate, db: Session = Depends(get_db),
                  user=Depends(require_admin)):
    """Admin toggles auto-inspect."""
    set_setting(db, HK_AUTO_INSPECT_KEY, "true" if data.auto_inspect else "false", user=user, commit=True)
    write_audit(db, user, "housekeeping.config", "app_settings", HK_AUTO_INSPECT_KEY,
                after={"auto_inspect": data.auto_inspect}, client="web", commit=True)
    return get_housekeeping_config(db)
