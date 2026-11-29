"""WhatsApp & automated alerts (prompt 15).

Admin console + automation control + the Meta inbound webhook:
  - GET/PUT /whatsapp/config      -- automation toggles, timing, owner recipient, review link (admin)
  - GET  /whatsapp/messages       -- delivery log with filters (admin)
  - GET  /whatsapp/templates      -- the pre-approved template catalog (admin)
  - opt-out list CRUD             -- GET/POST /whatsapp/opt-outs, DELETE /whatsapp/opt-outs/{phone}
  - POST /whatsapp/send-test      -- send one template for manual verification (admin)
  - POST /whatsapp/jobs/run       -- run the automation sweep inline (admin; mirrors /fraud/reconcile)
  - GET/POST /whatsapp/webhook    -- PUBLIC: Meta verification + inbound replies / delivery callbacks.
    A complaint keyword/reply creates a source='guest' ticket (prompt 13) + acknowledges, and the
    open complaint suppresses review requests until it's resolved. An EXTEND reply (promised by
    checkout_reminder) is acknowledged and left in the inbox for the desk. Quick-reply BUTTON
    taps are routed through the same keyword matcher as typed text -- see _inbound_text_of.

The message provider is OFF by default (stub/log) until WHATSAPP_* env is set — see whatsapp_service.
"""
import json
import logging
import os
import re
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import PlainTextResponse, Response
from sqlalchemy import func
from sqlalchemy.orm import Session

from database import SessionLocal
from models import WhatsAppMessage, WhatsAppConversationRead, Booking, BookingItem, Guest, GuestRequest
from schemas import WhatsAppConfigUpdate, OptOutCreate, WhatsAppTestSend, WhatsAppReplyRequest
from utils.auth_utils import require_admin, require_reception_or_admin
from utils.audit import write_audit, _resolve_user_id
from utils import settings as app_settings
from utils import whatsapp_service as wa
from utils.whatsapp_templates import catalog, get_template, fill_sample_params
from utils.whatsapp_jobs import run_whatsapp_jobs

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/whatsapp", tags=["WhatsApp"])

# Inbound keyword routing. Every rule below is matched against _normalize_keyword_text()
# output -- lowercased, punctuation/emoji stripped -- never against the raw message, so
# "STOP.", "Stop 🙏" and a button labelled "Stop promotions" all land the same way.
_OPTOUT_WORDS = {
    "stop", "unsubscribe", "optout", "opt out",
    "stop promotions", "stop promotion", "stop messages", "stop messaging",
    "unsubscribe me", "remove me", "no more messages",
}
# A message is also an opt-out when it OPENS with one of these AND is at most two words long.
# The word cap is the safety valve: it accepts "Stop promotions" and "unsubscribe me" while
# leaving "can you stop the AC" and "please stop by room 204" alone.
_OPTOUT_LEAD = {"stop", "unsubscribe", "optout"}
_OPTOUT_MAX_WORDS = 2

# Word-boundary, NOT substring. The old `any(w in lowered ...)` test matched "issue" inside
# "tissue", so "can I get more tissues" silently opened a complaint ticket and fired
# complaint_ack at the guest.
_COMPLAINT_RE = re.compile(
    r"\b(problem|problems|complaint|complaints|complain|issue|issues|bad|unhappy)\b")
# v8q (owner, 5 Nov): a guest who is IN the hotel rarely writes "complaint" - they write "AC not
# working" or "no hot water". For an in-house guest these words count too. Kept off for anyone else
# so "is an AC room free?" from a stranger never becomes a complaint.
_INHOUSE_PROBLEM_RE = re.compile(
    r"\b(not working|isn'?t working|doesn'?t work|stopped working|no water|no hot water|hot water|"
    r"leak|leaking|leakage|broken|dirty|smell|smells|smelly|stink|stinks|noisy|noise|disturb\w*|"
    r"cockroach\w*|bed ?bugs?|insects?|mosquito\w*|repair|ac|a/?c|aircon|cooling|fan|light|lights|"
    r"tv|wifi|wi-?fi|geyser|heater|toilet|flush|tap|shower|blocked|clogged|power cut|no power|"
    r"no current|towel|towels|bedsheet|bedsheets|blanket)\b")
# checkout_reminder invites "Reply EXTEND" -- see _handle_extend_request.
_EXTEND_RE = re.compile(r"\bextend\b")

_PUNCT_RE = re.compile(r"[^\w\s]", re.UNICODE)
_WS_RE = re.compile(r"\s+")


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# --------------------------------------------------------------------- config
@router.get("/config")
def get_config_ep(db: Session = Depends(get_db), user=Depends(require_admin)):
    """Automation config + read-only provider status (which driver is live, no secrets)."""
    cfg = app_settings.get_whatsapp_config(db)
    cfg["provider_status"] = wa.provider_status()
    return cfg


_CONFIG_KEYS = {
    "checkout_reminder_enabled": app_settings.WA_CHECKOUT_REMINDER_KEY,
    "checkout_reminder_lead_minutes": app_settings.WA_CHECKOUT_LEAD_MINUTES_KEY,
    "overstay_enabled": app_settings.WA_OVERSTAY_KEY,
    "confirmation_enabled": app_settings.WA_CONFIRMATION_KEY,
    "receipt_enabled": app_settings.WA_RECEIPT_KEY,
    "room_ready_enabled": app_settings.WA_ROOM_READY_KEY,
    "portal_link_enabled": app_settings.WA_PORTAL_LINK_KEY,
    "review_enabled": app_settings.WA_REVIEW_KEY,
    "review_delay_minutes": app_settings.WA_REVIEW_DELAY_MINUTES_KEY,
    "owner_alerts_enabled": app_settings.WA_OWNER_ALERTS_KEY,
    "owner_whatsapp": app_settings.WA_OWNER_NUMBER_KEY,
    "owner_email": app_settings.OWNER_EMAIL_KEY,      # email fallback (FE-11)
    "google_review_url": app_settings.WA_REVIEW_URL_KEY,
    "job_interval_minutes": app_settings.WA_JOB_INTERVAL_KEY,
    "daily_digest_hour": app_settings.WA_DIGEST_HOUR_KEY,
    "weekly_digest_enabled": app_settings.WA_WEEKLY_DIGEST_KEY,
    "weekly_digest_weekday": app_settings.WA_WEEKLY_WEEKDAY_KEY,
}


@router.put("/config")
def update_config_ep(data: WhatsAppConfigUpdate, db: Session = Depends(get_db),
                     user=Depends(require_admin)):
    """Admin edits automation toggles / timing / owner number at runtime (no redeploy)."""
    before = app_settings.get_whatsapp_config(db)
    payload = data.model_dump(exclude_none=True)
    for field, value in payload.items():
        key = _CONFIG_KEYS.get(field)
        if not key:
            continue
        if isinstance(value, bool):
            value = "true" if value else "false"
        app_settings.set_setting(db, key, value, user)
    db.commit()
    after = app_settings.get_whatsapp_config(db)
    write_audit(db, user, "settings.whatsapp_update", "app_settings", None,
                before=before, after=after, client="web", commit=True)
    after["provider_status"] = wa.provider_status()
    return after


# --------------------------------------------------------------------- templates
@router.get("/templates")
def list_templates_ep(db: Session = Depends(get_db), user=Depends(require_reception_or_admin)):
    """The template catalog (name, category, sample body, opt-out policy). v5l: reception too —
    the desk's template picker (out-of-window replies, new chats) loaded empty for reception logins
    because this was admin-only, while the reply endpoint already let reception send templates."""
    return {"templates": catalog(), "provider_status": wa.provider_status()}


# --------------------------------------------------------------------- message log
def _msg_dict(m: WhatsAppMessage) -> dict:
    return {
        "id": m.id, "direction": m.direction, "to": m.to_number, "template": m.template,
        "status": m.status, "provider": m.provider, "provider_id": m.provider_id,
        "error": m.error, "body": m.body, "guest_id": m.guest_id, "booking_id": m.booking_id,
        "sent_by": m.sent_by,
        "created_at": m.created_at.isoformat() if m.created_at else None,
        "media": _media_public(m),
    }


def _media_public(m: WhatsAppMessage):
    """v8z.3: what the inbox needs to show and open a photo / voice note / video / file."""
    md = wa.media_of(m)
    if not md:
        return None
    return {"kind": md.get("kind"), "mime": md.get("mime"), "filename": md.get("filename"),
            "caption": md.get("caption"), "url": f"/whatsapp/media/{m.id}",
            "openable": md.get("id") not in (None, "stub")}


@router.get("/messages")
def list_messages_ep(status: str = Query(None), direction: str = Query(None),
                     limit: int = Query(100, ge=1, le=500),
                     db: Session = Depends(get_db), user=Depends(require_admin)):
    """Delivery log with optional status/direction filters (newest first)."""
    q = db.query(WhatsAppMessage)
    if status:
        q = q.filter(WhatsAppMessage.status == status)
    if direction:
        q = q.filter(WhatsAppMessage.direction == direction)
    rows = q.order_by(WhatsAppMessage.id.desc()).limit(limit).all()
    return {"data": [_msg_dict(m) for m in rows], "count": len(rows)}


# --------------------------------------------------------------------- inbox (conversations)
# Reception + admin: the front desk answers guest WhatsApp messages here.
def _guest_name(db, num, guest_id):
    """Name for a conversation: the linked guest, else a phone match (exact / last-10), else None."""
    if guest_id:
        g = db.query(Guest).filter(Guest.guest_id == guest_id).first()
        if g:
            return g.name
    from routers.crm import match_guest
    g = match_guest(db, num)
    if g is None and num and len(num) > 10:
        g = match_guest(db, num[-10:])
    return g.name if g else None


# v8z.4 (owner, 29 Nov, prod room 58): the owners' own WhatsApp threads were listed in the desk
# inbox - an owner had replied once, which made their number a "conversation" - and that thread
# carries every approval code ("872149 is your Hotel Bhimas approval code"), fraud alert and
# report the hotel sends the owner. Reception read the codes there and approved its own
# discounts. The inbox is the GUEST inbox, so owner threads and owner-only messages are left out
# for EVERY login - an admin signed in at the shared desk PC must not put the codes on screen
# either (the desk sends no marker the server could tell apart from the web). The owner already
# has these on their phone; the admin web's WhatsApp delivery log (GET /whatsapp/messages,
# admin-only) still lists every one of them.
OWNER_ONLY_TEMPLATES = frozenset({
    "owner_otp", "owner_approval_request", "fraud_alert", "cash_variance", "daily_digest",
    "operational_summary", "daily_report_doc", "weekly_report_doc", "complaint_escalation",
})


def _hidden_numbers(db, user=None) -> set:
    """The owners' numbers - never shown in the inbox."""
    return set(wa.owner_numbers(db))


def _not_owner_only():
    return func.coalesce(WhatsAppMessage.template, "").notin_(OWNER_ONLY_TEMPLATES)


def _visible_query(db, user=None):
    """WhatsAppMessage query with owner threads and owner-only messages filtered out."""
    q = db.query(WhatsAppMessage).filter(_not_owner_only())
    hidden = _hidden_numbers(db)
    if hidden:
        q = q.filter(WhatsAppMessage.to_number.notin_(hidden))
    return q


def _refuse_owner_number(db, user, num):
    if num in _hidden_numbers(db, user):
        raise HTTPException(status_code=404, detail="Conversation not found")


def _conversation_numbers(db, user=None):
    """Numbers that are real staff conversations: any inbound, OR any staff-sent outbound
    (sent_by set). Automated one-way blasts (OTP/confirmations) never appear on their own.
    v8z.4: the owners' numbers are left out for a non-admin login."""
    nums = {r[0] for r in db.query(WhatsAppMessage.to_number)
            .filter(WhatsAppMessage.direction == "in").distinct()}
    nums |= {r[0] for r in db.query(WhatsAppMessage.to_number)
             .filter(WhatsAppMessage.direction == "out",
                     WhatsAppMessage.sent_by.isnot(None)).distinct()}
    hidden = _hidden_numbers(db, user) if user is not None else set()
    return [n for n in nums if n and n not in hidden]


@router.get("/conversations")
def list_conversations_ep(db: Session = Depends(get_db), user=Depends(require_reception_or_admin)):
    """Conversation list: one row per customer number, newest activity first, with unread counts."""
    nums = _conversation_numbers(db, user)
    if not nums:
        return {"data": []}
    _last_q = db.query(WhatsAppMessage.to_number, func.max(WhatsAppMessage.id)).filter(
        WhatsAppMessage.to_number.in_(nums))
    _last_q = _last_q.filter(_not_owner_only())   # v8z.4: the preview line is never owner-only
    last_ids = dict(_last_q.group_by(WhatsAppMessage.to_number).all())
    last_rows = {m.to_number: m for m in db.query(WhatsAppMessage)
                 .filter(WhatsAppMessage.id.in_(list(last_ids.values()))).all()}
    unread = dict(db.query(WhatsAppMessage.to_number, func.count(WhatsAppMessage.id))
                  .outerjoin(WhatsAppConversationRead,
                             WhatsAppConversationRead.phone == WhatsAppMessage.to_number)
                  .filter(WhatsAppMessage.direction == "in",
                          WhatsAppMessage.to_number.in_(nums),
                          WhatsAppMessage.id > func.coalesce(WhatsAppConversationRead.last_read_message_id, 0))
                  .group_by(WhatsAppMessage.to_number).all())
    out = []
    for num in nums:
        last = last_rows.get(num)
        ok, expires = wa.within_window(db, num)
        out.append({
            "phone": num,
            "guest_id": last.guest_id if last else None,
            "guest_name": _guest_name(db, num, last.guest_id if last else None),
            "last_body": last.body if last else None,
            "last_direction": last.direction if last else None,
            "last_at": last.created_at.isoformat() if last and last.created_at else None,
            "last_status": last.status if last else None,
            "unread_count": int(unread.get(num, 0)),
            "within_window": ok,
            "window_expires_at": expires.isoformat() if expires else None,
        })
    out.sort(key=lambda c: c["last_at"] or "", reverse=True)
    return {"data": out}


@router.get("/conversations/{phone}")
def get_conversation_ep(phone: str, db: Session = Depends(get_db),
                        user=Depends(require_reception_or_admin)):
    """The full thread (in + out, chronological) for one number, plus the 24h-window state."""
    num = wa.normalize_number(phone) or phone
    _refuse_owner_number(db, user, num)   # v8z.4
    rows = (_visible_query(db, user).filter(WhatsAppMessage.to_number == num)
            .order_by(WhatsAppMessage.id.asc()).all())
    ok, expires = wa.within_window(db, num)
    gid = next((m.guest_id for m in reversed(rows) if m.guest_id), None)
    return {
        "phone": num,
        "guest_name": _guest_name(db, num, gid),
        "within_window": ok,
        "window_expires_at": expires.isoformat() if expires else None,
        "messages": [_msg_dict(m) for m in rows],
    }


def _mark_read(db, num, uid):
    max_id = (db.query(func.max(WhatsAppMessage.id))
              .filter(WhatsAppMessage.to_number == num).scalar()) or 0
    r = db.query(WhatsAppConversationRead).filter(WhatsAppConversationRead.phone == num).first()
    if r is None:
        db.add(WhatsAppConversationRead(phone=num, last_read_message_id=max_id, updated_by=uid))
    else:
        r.last_read_message_id = max(r.last_read_message_id or 0, max_id)
        r.updated_by = uid
        r.last_read_at = datetime.utcnow()
    db.commit()


@router.post("/conversations/{phone}/read")
def mark_conversation_read_ep(phone: str, db: Session = Depends(get_db),
                              user=Depends(require_reception_or_admin)):
    """Mark a conversation read up to its latest message (clears its unread badge)."""
    num = wa.normalize_number(phone) or phone
    _refuse_owner_number(db, user, num)   # v8z.4
    _mark_read(db, num, _resolve_user_id(db, user))
    return {"phone": num, "ok": True}


@router.post("/conversations/{phone}/reply")
def reply_conversation_ep(phone: str, data: WhatsAppReplyRequest, db: Session = Depends(get_db),
                          user=Depends(require_reception_or_admin)):
    """Send a reply. Free `text` needs the 24h window open; a `template` works any time (also used
    to reopen a closed window and to start a brand-new chat)."""
    num = wa.normalize_number(phone)
    if not num:
        raise HTTPException(status_code=400, detail="Invalid phone number")
    _refuse_owner_number(db, user, num)   # v8z.4: the owners' thread is not the desk's to write in
    uid = _resolve_user_id(db, user)
    if data.template:
        if not get_template(data.template):
            raise HTTPException(status_code=400, detail=f"Unknown template '{data.template}'")
        row = wa.send_template(db, num, data.template, data.params or {},
                               sent_by=uid, respect_optout=False)
    elif data.text:
        ok, _ = wa.within_window(db, num)
        if not ok:
            raise HTTPException(
                status_code=409,
                detail="The 24-hour reply window has closed — send an approved template to reopen the chat.")
        row = wa.send_text(db, num, data.text, sent_by=uid)
    else:
        raise HTTPException(status_code=400, detail="Provide either text or a template.")
    if row is None:
        raise HTTPException(status_code=502, detail="Send failed unexpectedly")
    write_audit(db, user, "whatsapp.reply", "whatsapp_message", row.id,
                after={"to": num, "kind": "template" if data.template else "text",
                       "status": row.status}, client="desktop", commit=True)
    _mark_read(db, num, uid)
    return _msg_dict(row)


@router.get("/media/{message_id}")
def get_media_ep(message_id: int, download: bool = Query(False), db: Session = Depends(get_db),
                 user=Depends(require_reception_or_admin)):
    """v8z.3: the photo / voice note / video / file of one message, fetched from WhatsApp (which
    keeps it about 30 days). Staff-sent media opens the same way."""
    # v8z.4 rule carried over: nothing from an owner thread / owner-only message opens from the inbox
    row = _visible_query(db, user).filter(WhatsAppMessage.id == message_id).first()
    md = wa.media_of(row)
    if not md:
        raise HTTPException(status_code=404, detail="This message has no attachment.")
    if md.get("id") == "stub":
        raise HTTPException(status_code=404, detail="Test message - WhatsApp was not connected, no file was kept.")
    try:
        data, mime = wa.fetch_media(md["id"])
    except wa.MediaError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    name = _download_name(md, mime, message_id)
    disp = "attachment" if download else "inline"
    return Response(content=data, media_type=mime,
                    headers={"Content-Disposition": f'{disp}; filename="{name}"',
                             "Cache-Control": "private, max-age=3600"})


_EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "video/mp4": ".mp4",
        "video/3gpp": ".3gp", "audio/ogg": ".ogg", "audio/mpeg": ".mp3", "audio/mp4": ".m4a",
        "audio/aac": ".aac", "audio/amr": ".amr", "application/pdf": ".pdf"}


def _download_name(md, mime, message_id):
    fn = (md.get("filename") or "").strip()
    fn = re.sub(r'[^\w.\- ]', "_", fn)[:100]
    if fn:
        return fn
    ext = _EXT.get((mime or "").split(";")[0].strip().lower(), "")
    return f"whatsapp-{md.get('kind') or 'file'}-{message_id}{ext}"


@router.post("/conversations/{phone}/media")
async def send_media_ep(phone: str, file: UploadFile = File(...), caption: str = Form(None),
                        db: Session = Depends(get_db), user=Depends(require_reception_or_admin)):
    """v8z.3: send a photo (jpg/png, 5 MB), video (mp4, 16 MB), voice note / audio (mp3, m4a,
    ogg, aac, amr; 16 MB) or any other file as a document (16 MB). Like free text, only inside the
    guest's 24h window - WhatsApp's rule."""
    num = wa.normalize_number(phone)
    if not num:
        raise HTTPException(status_code=400, detail="Invalid phone number")
    _refuse_owner_number(db, user, num)   # v8z.4 rule carried over
    ok, _ = wa.within_window(db, num)
    if not ok:
        raise HTTPException(
            status_code=409,
            detail="The 24-hour reply window has closed — send an approved template to reopen the chat.")
    data = await file.read()
    import mimetypes
    mime = (file.content_type or "").split(";")[0].strip().lower()
    if not mime or mime == "application/octet-stream":
        mime = mimetypes.guess_type(file.filename or "")[0] or "application/octet-stream"
    uid = _resolve_user_id(db, user)
    try:
        row = wa.send_media(db, num, data, (file.filename or "file")[:120], mime,
                            (caption or "")[:1000], sent_by=uid)
    except wa.MediaError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    write_audit(db, user, "whatsapp.reply", "whatsapp_message", row.id,
                after={"to": num, "kind": "media", "media_kind": (wa.media_of(row) or {}).get("kind"),
                       "status": row.status}, client="desktop", commit=True)
    _mark_read(db, num, uid)
    return _msg_dict(row)


@router.get("/webhook/health")
def webhook_health_ep(db: Session = Depends(get_db), user=Depends(require_reception_or_admin)):
    """v5l: is the Meta webhook actually delivering? Guest replies AND delivery ticks both arrive
    through the `messages` webhook subscription, so if nothing has ever come in, the inbox stays
    empty and every outbound row sits at 'sent' forever — and the desk just looks like nobody replied.
    This makes that state visible (admin Inbox banner, desk Messages banner)."""
    week = datetime.utcnow() - timedelta(days=7)
    last_in = db.query(func.max(WhatsAppMessage.created_at)).filter(WhatsAppMessage.direction == "in").scalar()
    last_status = (db.query(func.max(WhatsAppMessage.updated_at))
                   .filter(WhatsAppMessage.direction == "out",
                           WhatsAppMessage.status.in_(("delivered", "read"))).scalar())
    inbound_7d = (db.query(func.count(WhatsAppMessage.id))
                  .filter(WhatsAppMessage.direction == "in", WhatsAppMessage.created_at >= week).scalar()) or 0
    ticks_7d = (db.query(func.count(WhatsAppMessage.id))
                .filter(WhatsAppMessage.direction == "out", WhatsAppMessage.status.in_(("delivered", "read")),
                        WhatsAppMessage.updated_at >= week).scalar()) or 0
    never = last_in is None and last_status is None
    hint = None
    if never:
        hint = ("No webhook event has ever been received. In the Meta app: WhatsApp -> Configuration -> "
                "Webhook: callback URL <backend>/whatsapp/webhook, verify token = WHATSAPP_VERIFY_TOKEN, "
                "and subscribe to the 'messages' field (docs/setup-whatsapp-and-ota-mailbox.md section 1.6).")
    elif not os.getenv("WHATSAPP_VERIFY_TOKEN"):
        hint = "WHATSAPP_VERIFY_TOKEN is not set — Meta's verification handshake will fail on re-subscribe."
    return {
        "provider_status": wa.provider_status(),
        "verify_token_set": bool(os.getenv("WHATSAPP_VERIFY_TOKEN")),
        "callback_path": "/whatsapp/webhook",
        "last_inbound_at": last_in.isoformat() if last_in else None,
        "last_status_update_at": last_status.isoformat() if last_status else None,
        "inbound_7d": int(inbound_7d),
        "status_updates_7d": int(ticks_7d),
        "never_received": never,
        "hint": hint,
    }


@router.get("/unread-count")
def unread_count_ep(db: Session = Depends(get_db), user=Depends(require_reception_or_admin)):
    """Total unread inbound messages across all conversations (for the nav badge)."""
    q = (db.query(func.count(WhatsAppMessage.id))
         .outerjoin(WhatsAppConversationRead,
                    WhatsAppConversationRead.phone == WhatsAppMessage.to_number)
         .filter(WhatsAppMessage.direction == "in",
                 WhatsAppMessage.id > func.coalesce(WhatsAppConversationRead.last_read_message_id, 0)))
    hidden = _hidden_numbers(db, user)   # v8z.4: an owner's reply is not a desk unread
    if hidden:
        q = q.filter(WhatsAppMessage.to_number.notin_(hidden))
    total = q.scalar() or 0
    return {"unread": int(total)}


# --------------------------------------------------------------------- opt-outs
@router.get("/opt-outs")
def list_optouts_ep(db: Session = Depends(get_db), user=Depends(require_admin)):
    rows = wa.list_optouts(db)
    return {"data": [{"phone": r.phone, "reason": r.reason, "source": r.source,
                      "created_at": r.created_at.isoformat() if r.created_at else None}
                     for r in rows]}


@router.post("/opt-outs")
def add_optout_ep(data: OptOutCreate, db: Session = Depends(get_db), user=Depends(require_admin)):
    row = wa.set_optout(db, data.phone, source="admin", reason=data.reason)
    if row is None:
        raise HTTPException(status_code=400, detail="Invalid phone number")
    write_audit(db, user, "whatsapp.optout_add", "whatsapp_optout", None,
                after={"phone": row.phone}, client="web", commit=True)
    return {"phone": row.phone, "reason": row.reason, "source": row.source}


@router.delete("/opt-outs/{phone}")
def remove_optout_ep(phone: str, db: Session = Depends(get_db), user=Depends(require_admin)):
    ok = wa.remove_optout(db, phone)
    if not ok:
        raise HTTPException(status_code=404, detail="Not on the opt-out list")
    write_audit(db, user, "whatsapp.optout_remove", "whatsapp_optout", None,
                after={"phone": phone}, client="web", commit=True)
    return {"removed": True, "phone": phone}


# --------------------------------------------------------------------- manual send / run
@router.post("/send-test")
def send_test_ep(data: WhatsAppTestSend, db: Session = Depends(get_db), user=Depends(require_admin)):
    """Send one template to a number for verification (respects opt-out per the catalog).

    Every catalog template has at least one variable, and the admin UI posts no params, so any
    the caller omits are filled with sample values -- Meta rejects an empty body parameter with
    (#131008) and would fail the whole send.
    """
    if not get_template(data.template):
        raise HTTPException(status_code=400, detail=f"Unknown template '{data.template}'")
    row = wa.send_template(db, data.to, data.template,
                           fill_sample_params(data.template, data.params))
    if row is None:
        raise HTTPException(status_code=502, detail="Send failed unexpectedly")
    return _msg_dict(row)


@router.post("/jobs/run")
def run_jobs_ep(db: Session = Depends(get_db), user=Depends(require_admin)):
    """Run the automation sweep inline (the 'automatic' fallback + a test hook)."""
    return {"ran": True, "result": run_whatsapp_jobs(db)}


# --------------------------------------------------------------------- webhook (PUBLIC)
@router.get("/webhook")
def verify_webhook(request: Request):
    """Meta webhook verification handshake (echo hub.challenge when the verify token matches)."""
    params = request.query_params
    mode = params.get("hub.mode")
    token = params.get("hub.verify_token")
    challenge = params.get("hub.challenge")
    expected = os.getenv("WHATSAPP_VERIFY_TOKEN")
    if mode == "subscribe" and expected and token == expected:
        return PlainTextResponse(challenge or "")
    raise HTTPException(status_code=403, detail="verification failed")


def _latest_booking_for_guest(db, guest_id):
    return (db.query(Booking)
            .filter(Booking.guest_id == guest_id)
            .order_by(Booking.booking_id.desc()).first())


def _normalize_keyword_text(text):
    """Lowercase, drop punctuation/emoji, collapse whitespace. Keyword rules match on this, so
    "STOP.", "Stop 🙏" and "Stop  promotions" all reduce to the same comparable string."""
    return _WS_RE.sub(" ", _PUNCT_RE.sub(" ", (text or "").lower())).strip()


def _inbound_text_of(msg):
    """The keyword-matchable text of an inbound webhook message, or None when it carries none
    (image/audio/location/...), which keeps the "[image]"-style log fallback.

    A quick-reply button tap on a TEMPLATE does not arrive as type "text" -- it arrives as type
    "button" with the label under button.text -- so routing on "text" alone left every template
    button (the review_feedback opt-out button included) dead on arrival no matter how it was
    labelled. Interactive replies use a third shape again: interactive.button_reply /
    interactive.list_reply, carrying id + title."""
    mtype = msg.get("type")
    if mtype == "text":
        return (msg.get("text") or {}).get("body", "")
    if mtype == "button":
        btn = msg.get("button") or {}
        return btn.get("text") or btn.get("payload") or ""
    if mtype == "interactive":
        inter = msg.get("interactive") or {}
        inner = inter.get(inter.get("type") or "") or {}
        return inner.get("title") or inner.get("id") or ""
    return None


def _inbound_media_of(msg):
    """v8z.3: (display text, media dict, caption) for a non-text inbound message, or None.
    Photos / videos / voice notes / documents / stickers keep their Meta media id so the inbox can
    open them; a location, contact card or reaction becomes readable text."""
    mtype = msg.get("type")
    if mtype in wa.MEDIA_KINDS:
        o = msg.get(mtype) or {}
        caption = (o.get("caption") or "").strip() or None
        kind = "audio" if mtype == "audio" else mtype
        media = {"kind": kind, "id": o.get("id"), "mime": o.get("mime_type"),
                 "filename": o.get("filename"), "caption": caption,
                 "voice": bool(o.get("voice")) if mtype == "audio" else None}
        if not media["id"]:
            return None
        return wa.media_label(kind, o.get("filename"), caption), media, caption
    if mtype == "location":
        o = msg.get("location") or {}
        lat, lng = o.get("latitude"), o.get("longitude")
        where = " ".join(x for x in (o.get("name"), o.get("address")) if x)
        text = "\U0001F4CD Location" + (f": {where}" if where else "")
        if lat is not None and lng is not None:
            text += f"\nhttps://maps.google.com/?q={lat},{lng}"
        return text, None, None
    if mtype == "contacts":
        parts = []
        for c in msg.get("contacts") or []:
            name = ((c.get("name") or {}).get("formatted_name")) or "Contact"
            phones = ", ".join(p.get("phone") for p in (c.get("phones") or []) if p.get("phone"))
            parts.append(f"{name}{(' - ' + phones) if phones else ''}")
        return "\U0001F464 Contact: " + ("; ".join(parts) or "(empty)"), None, None
    if mtype == "reaction":
        emoji = (msg.get("reaction") or {}).get("emoji")
        return (f"Reacted {emoji} to a message" if emoji else "Removed a reaction"), None, None
    return None


def _resolve_guest_and_booking(db, from_number):
    """(normalised number, guest, booking_id) for an inbound sender: match the stored phone
    exactly, then on the last 10 digits, then take their latest booking. Shared by the complaint
    and extend paths."""
    norm = wa.normalize_number(from_number)
    guest = wa.match_guest_by_number(db, norm)   # v5l: digit match ("+91…" stored vs bare "91…" inbound)
    booking = None
    if guest:
        # v5l: prefer the stay that is actually in the building — an EXTEND from a returning
        # guest must attach to the current stay, not to whichever booking has the highest id.
        booking = (db.query(Booking).filter(Booking.guest_id == guest.guest_id,
                                            Booking.status == "checked_in")
                   .order_by(Booking.booking_id.desc()).first()
                   or _latest_booking_for_guest(db, guest.guest_id))
    return norm, guest, (booking.booking_id if booking else None)


EXTEND_REQUEST_NOTE = "WhatsApp: guest tapped 'Extend my stay' — extend the stay and re-encode the key card"


def _record_extend_request(db, guest, booking_id, provider_id=None):
    """v5l: put the extend request on the desk's Guest requests board (the same board the QR-portal
    requests use — Complete / Dismiss, room + guest, chime), instead of only a toast that named
    nobody. One request per Meta message id (Meta retries webhooks), None when we can't tie the
    number to a stay."""
    if not booking_id:
        return None
    client_ref = f"wa_extend:{provider_id}" if provider_id else None
    if client_ref:
        dup = db.query(GuestRequest).filter(GuestRequest.client_ref == client_ref).first()
        if dup is not None:
            return dup
    # v5n: the request row carries ONE room (the board shows a room per row), but a group booking
    # may be several — so name them all in the note, or the desk re-encodes one card and stops.
    rooms = [r for (r,) in db.query(BookingItem.room_id)
             .filter(BookingItem.booking_id == booking_id, BookingItem.room_id.isnot(None))
             .order_by(BookingItem.booking_item_id).all()]
    room_id = rooms[0] if rooms else None
    note = EXTEND_REQUEST_NOTE
    if len(rooms) > 1:
        from models import Room as _Room
        nums = [n for (n,) in db.query(_Room.room_number).filter(_Room.room_id.in_(rooms)).all() if n]
        if nums:
            note += f" This stay is {len(rooms)} rooms: {', '.join(sorted(nums))} — re-encode each one."
    r = GuestRequest(booking_id=booking_id, room_id=room_id,
                     guest_id=guest.guest_id if guest else None,
                     type="extend", status="requested", note=note,
                     source="whatsapp", client_ref=client_ref)
    db.add(r)
    db.commit()
    return r


def _handle_extend_request(db, from_number, guest, booking_id, provider_id=None):
    """The guest tapped "Extend my stay" (or typed EXTEND) on checkout_reminder.

    Their own inbound message just opened the 24h customer-service window, so a free-text reply is
    allowed here and no extra Meta template is needed. v5l: the request is recorded on the desk's
    Guest requests board, and the guest is asked to come to reception — an extension changes the
    checkout moment, so the room key card has to be re-encoded at the desk (the extend overlay ends
    on exactly that step)."""
    req = _record_extend_request(db, guest, booking_id, provider_id)
    wa.send_text(
        db, from_number,
        "Thanks! To extend your stay, please visit the reception desk - they'll confirm the room "
        "and the rate for the extra night(s) and re-encode your room key card.",
        guest_id=guest.guest_id if guest else None, booking_id=booking_id)
    logger.info("WhatsApp EXTEND request from %s (guest=%s, booking=%s, request=%s)",
                from_number, guest.guest_id if guest else None, booking_id,
                req.id if req is not None else None)


def _handle_inbound_text(db, from_number, text, provider_id=None, media=None, body=None):
    """Route an inbound reply: opt-out keyword, extension request, or complaint -> ticket + ack.
    v8z.3: a photo's caption is routed too ("AC not working" + a photo is still a complaint); the
    logged row then carries the media and `body` (the "Photo - caption" label)."""
    from routers.maintenance import create_guest_ticket

    norm_text = _normalize_keyword_text(text)
    inbound_row = wa.log_inbound(db, from_number, body or text, provider_id, media=media)

    # Opt-out: whole-message match, or a short message opening with a stop word.
    words = norm_text.split()
    if norm_text in _OPTOUT_WORDS or (
            words and words[0] in _OPTOUT_LEAD and len(words) <= _OPTOUT_MAX_WORDS):
        wa.set_optout(db, from_number, source="guest",
                      reason=f"replied: {(text or '')[:60]}")
        return

    # Extension request. Checked BEFORE the complaint words on purpose: with overstay auto-billing
    # live (v4b3), a missed "I have an issue, can I extend?" costs the guest money, and the desk
    # still reads the full text in the inbox either way.
    if _EXTEND_RE.search(norm_text):
        _, guest, booking_id = _resolve_guest_and_booking(db, from_number)
        # Tag the inbound row so the desk's notification poll can flag it as a distinct EXTEND
        # request (a "Guest wants to extend" alert), not just another inbox message.
        if inbound_row is not None:
            try:
                inbound_row.template = "extend_request"
                inbound_row.booking_id = booking_id      # v5l: tie the row to the stay
                db.commit()
            except Exception:
                db.rollback()
        _handle_extend_request(db, from_number, guest, booking_id, provider_id)
        return

    # Complaint keywords -> raise a guest complaint (with its timers) + acknowledge.
    norm, guest, booking_id = _resolve_guest_and_booking(db, from_number)
    booking = db.query(Booking).filter(Booking.booking_id == booking_id).first() if booking_id else None
    in_house = booking is not None and booking.status == "checked_in"
    if _COMPLAINT_RE.search(norm_text) or (in_house and _INHOUSE_PROBLEM_RE.search(norm_text)):
        from routers.complaints import log_guest_complaint   # lazy: routers import each other
        session = None
        if in_house:
            try:
                from routers.portal import _get_or_create_session
                session = _get_or_create_session(db, booking)
            except Exception as e:
                logger.warning(f"WhatsApp complaint: no guest-app session for booking {booking_id}: {e}")
        room_id = session.room_id if session is not None else None
        # One OPEN complaint per stay from WhatsApp: follow-up messages land on it. Once it is
        # resolved, the next complaint is a new one (it used to be swallowed by the old ref).
        ref = None
        if booking_id:
            from models import MaintenanceTicket
            from routers.maintenance import TERMINAL_STATUSES
            base_ref = f"wa_complaint:{norm}:{booking_id}"
            prev = (db.query(MaintenanceTicket)
                    .filter((MaintenanceTicket.client_ref == base_ref)
                            | MaintenanceTicket.client_ref.like(base_ref + ":%"))
                    .order_by(MaintenanceTicket.id.desc()).all())
            open_prev = next((t for t in prev if t.status not in TERMINAL_STATUSES), None)
            ref = open_prev.client_ref if open_prev else (base_ref if not prev else f"{base_ref}:{len(prev) + 1}")
        ticket, dup = log_guest_complaint(
            db, issue=f"Guest WhatsApp complaint: {text[:400]}", booking_id=booking_id,
            room_id=room_id, category="other", priority="high" if in_house else "normal",
            client_ref=ref)
        if not dup and session is not None:
            try:
                from routers.portal import record_complaint_request
                record_complaint_request(db, session, booking, ticket, "WhatsApp", text[:200], source="whatsapp")
            except Exception as e:
                logger.warning(f"WhatsApp complaint #{ticket.id}: desk board entry failed: {e}")
        if guest and guest.phone and not dup:
            wa.send_template(db, guest.phone, "complaint_ack", {"guest_name": guest.name},
                             guest_id=guest.guest_id, booking_id=booking_id,
                             respect_optout=False)
            # v8q (owner): tell them the guest app does this too - their message just opened the
            # 24h window, so a free-text reply needs no extra Meta template.
            if session is not None:
                try:
                    from routers.portal import _portal_url
                    wa.send_text(db, guest.phone,
                                 "You can also report a problem - and see what we are doing about it - "
                                 f"anytime in your Hotel Bhimas guest app: {_portal_url(session.token)}",
                                 guest_id=guest.guest_id, booking_id=booking_id)
                except Exception as e:
                    logger.warning(f"guest-app tip not sent for booking {booking_id}: {e}")
        logger.info(f"WhatsApp complaint -> ticket #{ticket.id} (guest={guest.guest_id if guest else None}, "
                    f"in_house={in_house}, duplicate={dup})")


@router.post("/webhook")
async def receive_webhook(request: Request, db: Session = Depends(get_db)):
    """Inbound Meta events: delivery statuses -> update the log; inbound messages -> route.
    Always returns 200 so Meta doesn't retry-storm; errors are logged."""
    try:
        payload = await request.json()
    except Exception:
        return {"received": True}
    try:
        for entry in payload.get("entry", []):
            for change in entry.get("changes", []):
                value = change.get("value", {}) or {}
                # v5l: each event in its own try so one bad status/message can't drop the rest
                # of the batch, and an INFO line per arrival so the Railway log proves delivery.
                for st in value.get("statuses", []) or []:
                    try:
                        wa.update_delivery_status(db, st.get("id"), st.get("status"))
                    except Exception as e:
                        db.rollback()
                        logger.error(f"whatsapp status event failed ({st.get('id')}): {e}")
                for msg in value.get("messages", []) or []:
                    logger.info("whatsapp inbound %s from %s", msg.get("type"), msg.get("from"))
                    try:
                        body = _inbound_text_of(msg)
                        other = _inbound_media_of(msg) if body is None else None
                        if body is not None:
                            _handle_inbound_text(db, msg.get("from"), body, msg.get("id"))
                        elif other is not None and other[2]:
                            # media WITH a caption: the caption goes through the keyword routing
                            _handle_inbound_text(db, msg.get("from"), other[2], msg.get("id"),
                                                 media=other[1], body=other[0])
                        elif other is not None:
                            wa.log_inbound(db, msg.get("from"), other[0], msg.get("id"), media=other[1])
                        else:
                            wa.log_inbound(db, msg.get("from"), f"[{msg.get('type')}]", msg.get("id"))
                    except Exception as e:
                        db.rollback()
                        logger.error(f"whatsapp inbound event failed ({msg.get('id')}): {e}")
    except Exception as e:
        logger.error(f"whatsapp webhook processing error: {e}")
    return {"received": True}
