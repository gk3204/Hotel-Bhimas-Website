"""Admin-editable operational settings (F-A settings backbone).

Surfaces the option-lists / taxonomies (expense / maintenance / complaint / menu
categories) and the printed registration-slip rules that used to be hard-coded, so an
admin can change them from the web Settings screen WITHOUT a redeploy.

  * GET is reception-or-admin — the front desk reads the lists to populate its dropdowns.
  * Writes are admin-only and audited (append-only trail, same idiom as the other config PUTs).

Membership is enforced at the point of use: the create endpoints call
`utils.settings.validate_category(db, family, value)` after their Pydantic schema was
loosened from a fixed enum-regex to a plain slug pattern.
"""
import logging

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy.orm import Session

from database import SessionLocal
from utils import settings as app_settings
from utils.audit import write_audit
from utils.auth_utils import (require_admin, require_reception_or_admin, get_current_user,
                              require_admin_or_accountant)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/settings", tags=["Settings"])


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@router.get("/health", dependencies=[Depends(require_reception_or_admin)])
def health():
    return {"status": "ok", "module": "opsettings"}


# ---------------------------------------------------------------- category lists

# v6m.1: readable by EVERY signed-in staff role. It was reception/admin only, so the
# housekeeping app's "Cleaned by" / "Inspected by" dropdowns (and the maintenance and
# room-service category pickers) got a 403 and silently fell back to the shipped default -
# the names the owner added in Settings never appeared. The lists are just labels; editing
# them (PUT below) stays admin-only.
@router.get("/categories", dependencies=[Depends(get_current_user)])
def get_categories(db: Session = Depends(get_db)):
    """Every editable category family with its current option-list, plus the seed defaults
    (so the UI can offer a 'reset to default' and show what shipped)."""
    return {
        "families": app_settings.get_all_category_lists(db),
        "defaults": app_settings.CATEGORY_FAMILIES,
    }


@router.put("/categories/{family}")
def set_categories(family: str,
                   items: list[str] = Body(..., embed=True),
                   db: Session = Depends(get_db),
                   user=Depends(require_admin)):
    """Replace a family's option-list. Slugs are normalised/deduped and cannot be empty."""
    if family not in app_settings.CATEGORY_FAMILIES:
        raise HTTPException(status_code=404, detail=f"Unknown category family: {family}")
    before = app_settings.get_category_list(db, family)
    try:
        after = app_settings.set_category_list(db, family, items, user=user, commit=True)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    write_audit(db, user, "settings.categories_update", "app_settings", None,
                before={"family": family, "items": before},
                after={"family": family, "items": after}, client="web", commit=True)
    return {"family": family, "items": after}


# ---------------------------------------------------------------- registration-slip rules

@router.get("/registration-rules", dependencies=[Depends(require_reception_or_admin)])
def get_registration_rules(db: Session = Depends(get_db)):
    return {"text": app_settings.get_registration_rules(db)}


@router.put("/registration-rules")
def set_registration_rules(text: str = Body(..., embed=True, max_length=4000),
                           db: Session = Depends(get_db),
                           user=Depends(require_admin)):
    app_settings.set_setting(db, app_settings.REGISTRATION_RULES_KEY,
                             (text or "").strip(), user=user, commit=True)
    write_audit(db, user, "settings.registration_rules_update", "app_settings", None,
                after={"length": len(text or "")}, client="web", commit=True)
    return {"text": app_settings.get_registration_rules(db)}


@router.get("/desk-public-key", dependencies=[Depends(require_reception_or_admin)])
def desk_public_key():
    """The key the front desk seals ID scans with when it is OFFLINE.

    Public by construction — it only lets the desk ENCRYPT. Sealing with it produces an envelope
    only the server's ID_SCAN_DESK_PRIVATE_KEY can open (utils/scan_envelope.py). The desk fetches
    this at login and caches it beside the outbox, so a desk that has been online once can capture
    scans with the internet down. 503 means offline capture is simply not configured yet; the
    online path is unaffected."""
    from utils import scan_envelope
    pk = scan_envelope.public_key()
    if pk is None:
        raise HTTPException(status_code=503,
                            detail="Offline scan capture is not configured on the server.")
    return pk


# --- Arrival & departure rules (v5m) -------------------------------------------------------------
# One JSON document (utils/arrival_rules.py documents the shape). GET is reception-or-admin so the
# desk can show "free up to 30 min" hints; PUT is admin-only, validated, audited.

@router.get("/arrival-rules", dependencies=[Depends(require_reception_or_admin)])
def get_arrival_rules(db: Session = Depends(get_db)):
    from utils import arrival_rules
    return {"rules": arrival_rules.load_rules(db), "defaults": arrival_rules.DEFAULT_RULES}


@router.put("/arrival-rules")
def set_arrival_rules(rules: dict = Body(..., embed=True),
                      db: Session = Depends(get_db),
                      user=Depends(require_admin)):
    import json
    from utils import arrival_rules
    errs = arrival_rules.validate(rules)
    if errs:
        raise HTTPException(status_code=422, detail="; ".join(errs))
    clean = arrival_rules.normalise(rules)
    before = arrival_rules.load_rules(db)
    app_settings.set_setting(db, arrival_rules.RULES_KEY, json.dumps(clean), user=user, commit=True)
    write_audit(db, user, "settings.arrival_rules_update", "app_settings", None,
                before=before, after=clean, client="web", commit=True)
    return {"rules": clean}


# --- Room layout (v7q) ----------------------------------------------------------------------
# Buildings and floors offered on web Rooms (dropdowns) and used by the desk housekeeping grid.
# GET for the desk too; PUT admin-only, validated, audited. A value a room still uses cannot go.

@router.get("/accountant-access", dependencies=[Depends(require_admin_or_accountant)])
def get_accountant_access(db: Session = Depends(get_db)):
    """v8a: which reports the accountant may open (+ every report that can be offered)."""
    return {"reports": app_settings.get_accountant_reports(db),
            "catalogue": [{"key": k, "label": l} for k, l in app_settings.ACCOUNTANT_REPORT_CATALOGUE],
            # v8z.9: may the accountant upload the Go-MMT extranet payment file
            "gommt_payment_upload": app_settings.get_accountant_gommt_upload(db)}


@router.put("/accountant-access")
def set_accountant_access(reports: list = Body(..., embed=True), gommt_payment_upload: bool = Body(None, embed=True),
                          db: Session = Depends(get_db), user=Depends(require_admin)):
    import json
    keys = {k for k, _l in app_settings.ACCOUNTANT_REPORT_CATALOGUE}
    bad = [str(k) for k in reports if k not in keys]
    if bad:
        raise HTTPException(status_code=422, detail=f"Unknown report(s): {', '.join(bad[:5])}")
    before = {"reports": app_settings.get_accountant_reports(db),
              "gommt_payment_upload": app_settings.get_accountant_gommt_upload(db)}
    clean = [k for k, _l in app_settings.ACCOUNTANT_REPORT_CATALOGUE if k in set(reports)]
    app_settings.set_setting(db, app_settings.ACCOUNTANT_REPORTS_KEY, json.dumps(clean), user=user, commit=True)
    after = {"reports": clean, "gommt_payment_upload": before["gommt_payment_upload"]}
    if gommt_payment_upload is not None:
        app_settings.set_setting(db, app_settings.ACCOUNTANT_GOMMT_UPLOAD_KEY, "1" if gommt_payment_upload else "0",
                                 user=user, commit=True)
        after["gommt_payment_upload"] = bool(gommt_payment_upload)
    write_audit(db, user, "settings.accountant_access_update", "app_settings", None,
                before=before, after=after, client="web", commit=True)
    return get_accountant_access(db)


@router.get("/room-layout", dependencies=[Depends(require_reception_or_admin)])
def get_room_layout(db: Session = Depends(get_db)):
    return app_settings.get_room_layout(db)


@router.put("/room-layout")
def set_room_layout(config: dict = Body(..., embed=True), db: Session = Depends(get_db),
                    user=Depends(require_admin)):
    import json
    from models import Room
    errs = app_settings.validate_room_layout(config)
    if errs:
        raise HTTPException(status_code=422, detail="; ".join(errs))
    before = app_settings.get_room_layout(db)
    clean = {k: [{"value": int(e["value"]), "name": str(e.get("name") or "").strip()[:30]} for e in config[k]]
             for k in ("buildings", "floors")}
    for k, col, label in (("buildings", Room.building, "Building"), ("floors", Room.floor, "Floor")):
        keep = {e["value"] for e in clean[k]}
        for v in before["used"][k]:
            if v not in keep:
                rooms = [n for (n,) in db.query(Room.room_number).filter(col == v).order_by(Room.room_number).all()]
                raise HTTPException(status_code=422,
                                    detail=f"{label} {v} is used by room(s) {', '.join(rooms[:12])} - move them first")
    app_settings.set_setting(db, app_settings.ROOM_LAYOUT_KEY, json.dumps(clean), user=user, commit=True)
    write_audit(db, user, "settings.room_layout_update", "app_settings", None,
                before={k: before[k] for k in ("buildings", "floors")}, after=clean, client="web", commit=True)
    return app_settings.get_room_layout(db)


# --- Extra person (v6l) ---------------------------------------------------------------------
# One-time charge per extra person, priced by the room type's AC flag, BEFORE GST. GET is
# reception-or-admin (the desk shows the price), PUT is admin-only, validated and audited.

@router.get("/extra-person", dependencies=[Depends(require_reception_or_admin)])
def get_extra_person(db: Session = Depends(get_db)):
    return app_settings.get_extra_person_config(db)


@router.put("/extra-person")
def set_extra_person(config: dict = Body(..., embed=True),
                     db: Session = Depends(get_db),
                     user=Depends(require_admin)):
    import json
    errs = app_settings.validate_extra_person_config(config)
    if errs:
        raise HTTPException(status_code=422, detail="; ".join(errs))
    before = app_settings.get_extra_person_config(db)
    clean = {"ac_amount": round(float(config.get("ac_amount", 0)), 2),
             "non_ac_amount": round(float(config.get("non_ac_amount", 0)), 2),
             "gst_percent": round(float(config.get("gst_percent", 0)), 2)}
    app_settings.set_setting(db, app_settings.EXTRA_PERSON_KEY, json.dumps(clean), user=user, commit=True)
    write_audit(db, user, "settings.extra_person_update", "app_settings", None,
                before=before, after=clean, client="web", commit=True)
    return app_settings.get_extra_person_config(db)


# --- Front-desk policy (v5n) ----------------------------------------------------------------
# How much KYC the desk must capture, and the go-live cutoff for automatic no-shows. GET is
# reception-or-admin because the DESK enforces the same rule in its wizard (it also receives this
# block on every board poll); PUT is admin-only and audited.

@router.get("/frontdesk-config", dependencies=[Depends(require_reception_or_admin)])
def get_frontdesk_config(db: Session = Depends(get_db)):
    return app_settings.get_frontdesk_config(db)


@router.put("/frontdesk-config")
def set_frontdesk_config(id_scope: str | None = Body(None),
                         agent_lead_id_only: bool | None = Body(None),
                         lost_card_fee_amount: float | None = Body(None),
                         lost_card_fee_gst_percent: float | None = Body(None),
                         scans_required: bool | None = Body(None),
                         scans_scope: str | None = Body(None),
                         viewing_card_minutes: int | None = Body(None),
                         no_show_from_date: str | None = Body(None),
                         blocked_guest_phones: str | None = Body(None),
                         db: Session = Depends(get_db),
                         user=Depends(require_admin)):
    from datetime import datetime as _dt
    before = app_settings.get_frontdesk_config(db)
    if id_scope is not None:
        scope = (id_scope or "").strip().lower()
        if scope not in app_settings.ID_SCOPES:
            raise HTTPException(status_code=422,
                                detail="id_scope must be one of: " + ", ".join(app_settings.ID_SCOPES))
        app_settings.set_setting(db, app_settings.CHECKIN_ID_SCOPE_KEY, scope, user=user)
    if agent_lead_id_only is not None:
        app_settings.set_setting(db, app_settings.AGENT_LEAD_ID_ONLY_KEY,
                                 "true" if agent_lead_id_only else "false", user=user)
    if lost_card_fee_amount is not None:
        if lost_card_fee_amount < 0:
            raise HTTPException(status_code=422, detail="lost_card_fee_amount cannot be negative")
        app_settings.set_setting(db, app_settings.LOST_CARD_FEE_KEY,
                                 str(round(float(lost_card_fee_amount), 2)), user=user)
    if lost_card_fee_gst_percent is not None:
        if not 0 <= lost_card_fee_gst_percent <= 100:
            raise HTTPException(status_code=422,
                                detail="lost_card_fee_gst_percent must be between 0 and 100")
        app_settings.set_setting(db, app_settings.LOST_CARD_FEE_GST_KEY,
                                 str(round(float(lost_card_fee_gst_percent), 2)), user=user)
    if scans_required is not None:
        app_settings.set_setting(db, app_settings.CHECKIN_SCANS_REQUIRED_KEY,
                                 "true" if scans_required else "false", user=user)
    if scans_scope is not None:
        sc = (scans_scope or "").strip().lower()
        if sc not in app_settings.SCANS_SCOPES:
            raise HTTPException(status_code=422,
                                detail="scans_scope must be one of: " + ", ".join(app_settings.SCANS_SCOPES))
        app_settings.set_setting(db, app_settings.CHECKIN_SCANS_SCOPE_KEY, sc, user=user)
    if viewing_card_minutes is not None:
        if not 1 <= int(viewing_card_minutes) <= 240:
            raise HTTPException(status_code=422, detail="viewing_card_minutes must be between 1 and 240")
        app_settings.set_setting(db, app_settings.VIEWING_CARD_MINUTES_KEY, str(int(viewing_card_minutes)),
                                 user=user)
    if no_show_from_date is not None:
        raw = (no_show_from_date or "").strip()
        if raw:
            try:
                raw = _dt.strptime(raw[:10], "%Y-%m-%d").date().isoformat()
            except ValueError:
                raise HTTPException(status_code=422, detail="no_show_from_date must be YYYY-MM-DD")
        app_settings.set_setting(db, app_settings.NO_SHOW_FROM_DATE_KEY, raw, user=user)
    if blocked_guest_phones is not None:
        # Stored as the admin typed it (free text, comma/semicolon separated); normalised on read by
        # utils.phone.blocked_numbers, so "+91 124 462 8747" and "1244628747" block the same line.
        from utils.phone import BLOCKED_PHONES_KEY
        app_settings.set_setting(db, BLOCKED_PHONES_KEY, (blocked_guest_phones or "").strip(), user=user)
    db.commit()
    after = app_settings.get_frontdesk_config(db)
    write_audit(db, user, "settings.frontdesk_config_update", "app_settings", None,
                before=before, after=after, client="web", commit=True)
    return after


# --- OTA intake policy (v5r) -----------------------------------------------------------------
# Whether a voucher becomes a booking on its own, and whether that includes multi-room vouchers.
# Reception can read it (the drafts screen explains why a draft is held); only an admin may change it.

@router.get("/ota-config", dependencies=[Depends(require_reception_or_admin)])
def get_ota_config(db: Session = Depends(get_db)):
    return app_settings.get_ota_config(db)


@router.put("/ota-config")
def set_ota_config(auto_confirm_mode: str | None = Body(None),
                   max_variance_percent: float | None = Body(None),
                   db: Session = Depends(get_db),
                   user=Depends(require_admin)):
    before = app_settings.get_ota_config(db)
    if auto_confirm_mode is not None:
        mode = (auto_confirm_mode or "").strip().lower()
        if mode not in app_settings.OTA_AUTO_CONFIRM_MODES:
            raise HTTPException(status_code=422,
                                detail="auto_confirm_mode must be one of: "
                                       + ", ".join(app_settings.OTA_AUTO_CONFIRM_MODES))
        app_settings.set_setting(db, app_settings.OTA_AUTO_CONFIRM_MODE_KEY, mode, user=user)
    if max_variance_percent is not None:
        pct = max(0.0, min(100.0, float(max_variance_percent)))
        app_settings.set_setting(db, app_settings.OTA_AUTO_CONFIRM_VARIANCE_KEY, f"{pct:g}", user=user)
    db.commit()
    after = app_settings.get_ota_config(db)
    write_audit(db, user, "settings.ota_config_update", "app_settings", None,
                before=before, after=after, client="web", commit=True)
    return after
