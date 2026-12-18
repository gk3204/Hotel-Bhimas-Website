from fastapi import FastAPI, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from database import Base, engine
from dotenv import load_dotenv
import os
import logging
from contextlib import asynccontextmanager
from routers import room_types, admin, users, adminsecurity, payments
from routers import backup   # v4b10: /admin/backup/* (pg_dump export for the admin PC)
from routers import documents   # v5j: admin document index (invoices / receipts / slips / reports)
from routers import booking_lifecycle   # v5m: no-show / reinstate / admin re-date

# Bumped once per shipped batch so /health tells you which build is live (Railway also injects
# the git sha). "Is it deployed yet?" used to be unanswerable from outside.
APP_BUILD = "v8z.12"   # v8z.12: blocked dates apply to the website only - desk, agent and OTA bookings go through (rooms + overbooking still decide); v8z.11: checkout with never-arrived rooms keeps the credit so it can be returned, a second refund on one payment, by-room excess, overstay per room from its own check-out; v8z.10: per-room bills - overstay recomputes every bill, checkout gate recomputes first, cards still with the guest after an overstay are asked for at checkout; arrival report: room free 30 min before arrival; v8z.9: Go-MMT extranet payments file upload (accountant when the admin allows); v8z.8: a room that checked out is free while its booking is still in house; v8z.7: only a bill that closed at checkout is invoiced (no invoice while a room is still in); v8z.6: a room leaving early is covered by the stay's own advance; v8z.3: WhatsApp media (open/send photos, voice notes, files); v8z.2: AC-as-Non-AC shift upgrade choice; v8z.4: owner threads hidden from the desk inbox, never-arrived release matches a whole-rupee discount; v8u: website early arrival keeps its nights; v8v: multi-room stays on the cashier reports; v8w: every non-OTA booking; v8x: complimentary extend/shift/overstay; v8y: key-card loopholes
from routers.bookings import router as booking_router
from routers.room_type_availability import router as availability_router
from routers.enquiry import router as enquiry_router
from routers.promotions import router as promotions_router
# --- PMS foundation routers (Milestone 0, prompt 01) ---
from routers import reception, folio, cards, cash_shift, housekeeping, fraud
# --- PMS Milestone 1 routers ---
from routers import rooms
# --- PMS Milestone 3 routers (prompt 13: maintenance tickets) ---
from routers import maintenance
# --- PMS Milestone 5 routers (prompt 10: rates & travel-agent pricing) ---
from routers import agents
# --- PMS Milestone 4 routers (prompt 14: customer / guest CRM) ---
from routers import crm
# --- PMS Milestone 2/4 routers (prompt 15: WhatsApp & automated alerts) ---
from routers import whatsapp
# --- PMS Milestone 5 routers (prompt 16: reports & dashboard) ---
from routers import reports
# --- PMS Milestone 6 routers (prompt 17: OTA tracking) ---
from routers import ota
# --- PMS Milestone 7 routers (prompt 18: India compliance / Tally / 2FA) ---
from routers import compliance, twofa
from routers import reviews
# --- PMS round-2 back office (prompt 18 slices 7/13/12/9: corporate billing, vendors, staff) ---
from routers import companies, vendors, roster
# --- PMS round-2 batch B (prompt 18c slices 8/11: inventory, guest complaints) ---
from routers import stock, complaints
# --- PMS round-2 batch C part 1 (prompt 18d slice 10: guest extras / in-room QR portal) ---
from routers import portal
# --- Room service: tablet/desk ordering + KOT + thermal bill (backlog v2 TBC-4) ---
from routers import roomservice
# --- Admin audit-log viewer (read-only surface over the append-only audit trail) ---
from routers import audit

# --- Editable operational settings: category lists + reg-slip rules (F-A backbone) ---
from routers import opsettings

# --- Linen / laundry tracking (FE-9) ---
from routers import linen

# Load environment variables
load_dotenv()

# Setup logging
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger(__name__)
def _start_whatsapp_scheduler():
    """In-process APScheduler for WhatsApp automations (prompt 15). Fires the sweep every
    `wa_job_interval_minutes`. Disabled with WHATSAPP_SCHEDULER_ENABLED=false. Each send is
    idempotent, so a missed/overlapping tick is harmless. Returns the scheduler (or None)."""
    if os.getenv("WHATSAPP_SCHEDULER_ENABLED", "true").strip().lower() in ("false", "0", "no"):
        logger.info("WhatsApp scheduler disabled (WHATSAPP_SCHEDULER_ENABLED=false)")
        return None
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        from database import SessionLocal
        from utils.settings import get_whatsapp_config
        from utils.whatsapp_jobs import run_whatsapp_jobs

        db = SessionLocal()
        try:
            interval = get_whatsapp_config(db)["job_interval_minutes"]
        finally:
            db.close()

        def _tick():
            # v6m.6: ONE worker at a time. uvicorn runs 4 workers and each started this scheduler, so
            # every owner alert / reminder went out four times. The lock lives on its own connection
            # (closing it always releases the lock - see the OTA poller note on pooled connections).
            # v7l: utils/job_lock - close() alone left the lock on the pooled connection.
            from utils.job_lock import job_lock
            _db = SessionLocal()
            try:
                with job_lock(_db, 7140215, "WhatsApp sweep") as got:
                    if got:
                        run_whatsapp_jobs(_db)
            except Exception as e:
                logger.error(f"WhatsApp scheduled sweep failed: {e}")
            finally:
                _db.close()

        sched = BackgroundScheduler(daemon=True, timezone="UTC")
        sched.add_job(_tick, "interval", minutes=interval, id="whatsapp_sweep",
                      max_instances=1, coalesce=True)
        sched.start()
        logger.info(f"✅ WhatsApp scheduler started (every {interval} min)")
        return sched
    except Exception as e:
        logger.error(f"❌ WhatsApp scheduler failed to start: {e}")
        return None


def _start_night_audit_scheduler():
    """In-process APScheduler for the automated night-audit / day-close (prompt 16). Fires once a
    day at `night_audit_hour` (IST) — posts pending room charges, snapshots the day-close, and rolls
    the business date. Disabled with NIGHT_AUDIT_SCHEDULER_ENABLED=false or the `night_audit_enabled`
    app_setting. Idempotent, so a missed/duplicate run is harmless. Returns the scheduler (or None)."""
    if os.getenv("NIGHT_AUDIT_SCHEDULER_ENABLED", "true").strip().lower() in ("false", "0", "no"):
        logger.info("Night-audit scheduler disabled (NIGHT_AUDIT_SCHEDULER_ENABLED=false)")
        return None
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        from database import SessionLocal
        from utils.settings import get_reports_config
        from utils.night_audit import run_night_audit

        db = SessionLocal()
        try:
            cfg = get_reports_config(db)
        finally:
            db.close()
        if not cfg["night_audit_enabled"]:
            logger.info("Night-audit scheduler disabled (app_setting night_audit_enabled=false)")
            return None
        hour = cfg["night_audit_hour"]

        def _tick():
            _db = SessionLocal()
            try:
                run_night_audit(_db, generated_by="scheduler")
            except Exception as e:
                logger.error(f"Night-audit scheduled run failed: {e}")
            finally:
                _db.close()

        # Cron in India time (single property, no DST) so "3 AM" means 3 AM local.
        sched = BackgroundScheduler(daemon=True, timezone="Asia/Kolkata")
        sched.add_job(_tick, "cron", hour=hour, minute=0, id="night_audit",
                      max_instances=1, coalesce=True)
        sched.start()
        logger.info(f"✅ Night-audit scheduler started (daily at {hour:02d}:00 IST)")
        return sched
    except Exception as e:
        logger.error(f"❌ Night-audit scheduler failed to start: {e}")
        return None


def _start_overstay_scheduler():
    """In-process APScheduler for automatic overstay billing (v4b3). Every N minutes it finds
    in-house stays past their checkout moment + grace, charges the next night, and kills the
    key card.

    Interval, not cron: grace expiry is per-booking (checked_in_at + nights x 24h + grace in
    24h mode), so there is no single hour to fire at.

    ⚠️ Two things to know before touching this:
      * The sweep itself takes a Postgres advisory lock. This process is one of FOUR uvicorn
        workers, each running its own copy of this scheduler — the other four jobs survive
        that by being upsert-idempotent, but a biller must not.
      * `overstay_auto_charge_enabled` ships FALSE. The scheduler still starts and no-ops, so
        arming it is a Settings toggle rather than a redeploy.
    Disabled entirely with OVERSTAY_SCHEDULER_ENABLED=false."""
    if os.getenv("OVERSTAY_SCHEDULER_ENABLED", "true").strip().lower() in ("false", "0", "no"):
        logger.info("Overstay scheduler disabled (OVERSTAY_SCHEDULER_ENABLED=false)")
        return None
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        from database import SessionLocal
        from utils.settings import get_overstay_config
        from services.overstay_billing import sweep_overstays

        db = SessionLocal()
        try:
            cfg = get_overstay_config(db)
        finally:
            db.close()
        minutes = cfg["sweep_interval_minutes"]

        def _tick():
            _db = SessionLocal()
            try:
                sweep_overstays(_db, generated_by="scheduler")
            except Exception as e:
                logger.error(f"Overstay sweep failed: {e}")
            finally:
                _db.close()

        sched = BackgroundScheduler(daemon=True, timezone="Asia/Kolkata")
        sched.add_job(_tick, "interval", minutes=minutes, id="overstay_sweep",
                      max_instances=1, coalesce=True)
        sched.start()
        state = "ARMED" if cfg["enabled"] else "dry (auto-charge off)"
        logger.info(f"✅ Overstay scheduler started (every {minutes} min, {state})")
        return sched
    except Exception as e:
        logger.error(f"❌ Overstay scheduler failed to start: {e}")
        return None


def _start_ota_scheduler():
    """In-process APScheduler for the OTA email auto-draft poller (prompt 17). Polls the configured
    IMAP mailbox every `OTA_IMAP_POLL_INTERVAL_MINUTES` and upserts drafts for reception to confirm.
    NO-OP unless OTA_IMAP_* env is set (poll_mailbox short-circuits) — the poller is off by default,
    matching the WhatsApp/R2/OCR pluggable idiom. Disabled with OTA_IMAP_SCHEDULER_ENABLED=false.
    Returns the scheduler (or None)."""
    if os.getenv("OTA_IMAP_SCHEDULER_ENABLED", "true").strip().lower() in ("false", "0", "no"):
        logger.info("OTA IMAP scheduler disabled (OTA_IMAP_SCHEDULER_ENABLED=false)")
        return None
    try:
        from services import ota_service
        if not ota_service.is_imap_configured():
            logger.info("OTA IMAP scheduler idle (OTA_IMAP_* env not set — poller off)")
            return None
        from apscheduler.schedulers.background import BackgroundScheduler
        from database import SessionLocal

        try:
            interval = max(1, int(os.getenv("OTA_IMAP_POLL_INTERVAL_MINUTES", "15") or 15))
        except (TypeError, ValueError):
            interval = 15

        def _tick():
            _db = SessionLocal()
            try:
                ota_service.poll_mailbox(_db)
            except Exception as e:
                logger.error(f"OTA IMAP scheduled poll failed: {e}")
            finally:
                _db.close()

        sched = BackgroundScheduler(daemon=True, timezone="UTC")
        sched.add_job(_tick, "interval", minutes=interval, id="ota_imap_poll",
                      max_instances=1, coalesce=True)
        sched.start()
        logger.info(f"✅ OTA IMAP scheduler started (every {interval} min)")
        return sched
    except Exception as e:
        logger.error(f"❌ OTA IMAP scheduler failed to start: {e}")
        return None


def _start_razorpay_reconcile_scheduler():
    """v6m: every 15 minutes, ask Razorpay about the last two days' website orders still marked
    unpaid, and settle any that were paid. The backstop for a webhook that never arrives (production
    had received none) and a guest who closed the tab after paying. Advisory-locked, so only one
    worker runs it. Off with RAZORPAY_RECONCILE_ENABLED=false."""
    if os.getenv("RAZORPAY_RECONCILE_ENABLED", "true").strip().lower() in ("false", "0", "no"):
        return None
    if not (os.getenv("RAZORPAY_KEY_ID") and os.getenv("RAZORPAY_KEY_SECRET")):
        logger.info("Razorpay reconcile idle (keys not set)")
        return None
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        from database import SessionLocal
        from services import late_payments

        def _tick(days=2, kind="quick"):
            _db = SessionLocal()
            try:
                res = late_payments.reconcile_razorpay_locked(_db, days=days, kind=kind)
                if res and res.get("found"):
                    logger.warning(f"Razorpay reconcile ({kind}) settled {len(res['found'])} missed payment(s)")
            finally:
                _db.close()

        sched = BackgroundScheduler(daemon=True, timezone="UTC")
        sched.add_job(_tick, "interval", minutes=15, id="razorpay_reconcile",
                      max_instances=1, coalesce=True)
        # v6m.15 (owner): every 12 hours, a deeper look - the last 14 days - so a payment the guest
        # made after the quick sweep's 2-day window still reinstates the booking and confirms it.
        # First run 10 minutes after start, so a deploy does not wait half a day for it.
        from datetime import datetime as _dt, timedelta as _td
        sched.add_job(_tick, "interval", hours=12, kwargs={"days": 14, "kind": "deep"},
                      id="razorpay_reconcile_deep", max_instances=1, coalesce=True,
                      next_run_time=_dt.utcnow() + _td(minutes=10))
        sched.start()
        logger.info("✅ Razorpay reconcile scheduler started (every 15 min)")
        return sched
    except Exception as e:
        logger.error(f"❌ Razorpay reconcile scheduler failed to start: {e}")
        return None


def _start_email_outbox_scheduler():
    """v7d: every 30 minutes, re-send the e-mails Mailjet refused (daily limit, outage). Advisory-
    locked, so one worker runs it. Off with EMAIL_OUTBOX_ENABLED=false."""
    if os.getenv("EMAIL_OUTBOX_ENABLED", "true").strip().lower() in ("false", "0", "no"):
        return None
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        from database import SessionLocal
        from services import email_outbox

        def _tick():
            _db = SessionLocal()
            try:
                res = email_outbox.retry_due_locked(_db)
                if res and res.get("sent"):
                    logger.warning(f"email outbox re-sent {res['sent']} e-mail(s)")
            finally:
                _db.close()

        sched = BackgroundScheduler(daemon=True, timezone="UTC")
        sched.add_job(_tick, "interval", minutes=30, id="email_outbox", max_instances=1, coalesce=True)
        sched.start()
        logger.info("✅ e-mail outbox sweep started (every 30 min)")
        return sched
    except Exception as e:
        logger.error(f"❌ e-mail outbox sweep failed to start: {e}")
        return None


def _start_review_scheduler():
    """In-process APScheduler for the Google-review pipeline (prompt 20). Every
    `review_poll_interval_minutes` it runs poll → generate → post. It still ticks when GBP is not
    configured (poll is a no-op, but the generate/delay/approval/post-stub pipeline drives injected
    test reviews), matching the pluggable idiom. Disabled with REVIEW_SCHEDULER_ENABLED=false.
    Returns the scheduler (or None)."""
    if os.getenv("REVIEW_SCHEDULER_ENABLED", "true").strip().lower() in ("false", "0", "no"):
        logger.info("Review scheduler disabled (REVIEW_SCHEDULER_ENABLED=false)")
        return None
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        from database import SessionLocal
        from utils import settings as app_settings
        from utils import review_jobs

        _db0 = SessionLocal()
        try:
            interval = app_settings.get_review_config(_db0)["poll_interval_minutes"]
        finally:
            _db0.close()

        def _tick():
            _db = SessionLocal()
            try:
                review_jobs.run_review_jobs(_db)
            except Exception as e:
                logger.error(f"Review scheduled sweep failed: {e}")
            finally:
                _db.close()

        sched = BackgroundScheduler(daemon=True, timezone="UTC")
        sched.add_job(_tick, "interval", minutes=max(1, interval), id="review_poll",
                      max_instances=1, coalesce=True)
        sched.start()
        logger.info(f"✅ Review scheduler started (every {interval} min)")
        return sched
    except Exception as e:
        logger.error(f"❌ Review scheduler failed to start: {e}")
        return None


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        Base.metadata.create_all(bind=engine)
        logger.info("✅ Database connected and tables created")
    except Exception as e:
        logger.error(f"❌ Database connection failed: {e}")

    scheduler = _start_whatsapp_scheduler()
    night_audit_scheduler = _start_night_audit_scheduler()
    ota_scheduler = _start_ota_scheduler()
    review_scheduler = _start_review_scheduler()
    overstay_scheduler = _start_overstay_scheduler()
    razorpay_scheduler = _start_razorpay_reconcile_scheduler()
    email_outbox_scheduler = _start_email_outbox_scheduler()

    yield  # app runs here

    # Optional shutdown logic
    for sched in (scheduler, night_audit_scheduler, ota_scheduler, review_scheduler,
                  overstay_scheduler, razorpay_scheduler, email_outbox_scheduler):
        if sched is not None:
            try:
                sched.shutdown(wait=False)
            except Exception:
                pass
    logger.info("🔻 App shutting down")

app = FastAPI(lifespan=lifespan)

# -------------------------
# CORS Configuration (from environment)
# -------------------------
cors_origins = os.getenv("CORS_ORIGINS", "http://localhost:5173").split(",")
cors_origins = [origin.strip() for origin in cors_origins]

logger.info(f"CORS enabled for origins: {cors_origins}")


# -------------------------
# Unhandled errors must still carry CORS headers
# -------------------------
# F-19: an exception that escapes a route reaches Starlette's ServerErrorMiddleware, which sits
# OUTSIDE CORSMiddleware, so the 500 it returns has no `access-control-allow-origin` — and the
# browser reports `TypeError: Failed to fetch` instead of the status. The admin UI's own handler
# (frontend/src/api/reports.js) would have shown a readable "HTTP 500", but it never gets the
# chance: a missing route and a broken query look identical to whoever is standing at the desk.
# Measured on a database whose migrations lagged the code: 35 endpoints answered 500 with no
# CORS header, including the desk board, the dashboard and the whole compliance section.
#
# ⚠️ ORDER MATTERS, and it is the opposite of how it reads. `add_middleware` INSERTS AT THE FRONT,
# so the LAST one added is the OUTERMOST. This catcher is therefore added BEFORE CORSMiddleware so
# that it ends up INSIDE it — CORS then decorates the JSONResponse below on its way out. Registering
# an `@app.exception_handler(Exception)` instead does NOT work here, whatever it looks like: that
# handler is installed on ServerErrorMiddleware, which is outside CORS again. This was verified, not
# assumed — the exception-handler version left the header off and the suite caught it.
class CatchUnhandledErrors(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        try:
            return await call_next(request)
        except Exception:
            logger.exception("Unhandled error on %s %s", request.method, request.url.path)
            return JSONResponse(status_code=500, content={"detail": "Server error"})


app.add_middleware(CatchUnhandledErrors)

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# -------------------------
# Create Tables
# -------------------------
# Base.metadata.create_all(bind=engine)

# -------------------------
# Admin IP Restriction Middleware (Production-Safe)
# -------------------------
def get_client_ip(request: Request) -> str:
    """Get real client IP, handling proxies"""
    # Check X-Forwarded-For header (set by proxies like Nginx, CloudFlare)
    x_forwarded_for = request.headers.get("X-Forwarded-For")
    if x_forwarded_for:
        return x_forwarded_for.split(",")[0].strip()
    # Fallback to direct connection
    return request.client.host if request.client else "unknown"

def is_ip_in_network(ip: str, networks: list) -> bool:
    """Check if IP is in allowed CIDR networks"""
    from ipaddress import ip_address, ip_network
    try:
        client_ip = ip_address(ip)
        for network_str in networks:
            if "/" in network_str:
                network = ip_network(network_str, strict=False)
            else:
                network = ip_network(f"{network_str}/32", strict=False)
            if client_ip in network:
                return True
        return False
    except Exception as e:
        logger.warning(f"IP validation error: {e}")
        return False

@app.middleware("http")
async def restrict_admin_access(request: Request, call_next):
    """Restrict admin routes to allowed networks (configurable)"""
    if request.url.path.startswith("/admin"):
        # Check if admin restriction is enabled
        # Default: false (open in production, can enable with env var)
        restrict_admin = os.getenv("RESTRICT_ADMIN_ACCESS", "false").lower() == "true"
        
        if restrict_admin:
            allowed_networks = os.getenv("ALLOWED_ADMIN_NETWORKS", "192.168.0.0/16,127.0.0.1").split(",")
            allowed_networks = [net.strip() for net in allowed_networks]
            
            client_ip = get_client_ip(request)
            
            if not is_ip_in_network(client_ip, allowed_networks):
                logger.warning(f"Unauthorized admin access attempt from IP: {client_ip}")
                raise HTTPException(status_code=403, detail="Admin access restricted to allowed networks")

    response = await call_next(request)
    return response


# -------------------------
# Routers
# -------------------------
app.include_router(room_types.router)
app.include_router(booking_router)
app.include_router(availability_router)
app.include_router(enquiry_router)
app.include_router(admin.router)
app.include_router(backup.router)
app.include_router(users.router)
app.include_router(adminsecurity.router)
app.include_router(payments.router)
app.include_router(promotions_router)
# --- PMS foundation routers (Milestone 0, prompt 01) ---
app.include_router(reception.router)
app.include_router(folio.router)
app.include_router(cards.router)
app.include_router(cash_shift.router)
app.include_router(housekeeping.router)
app.include_router(fraud.router)
app.include_router(rooms.router)
app.include_router(agents.router)
app.include_router(maintenance.router)
app.include_router(crm.router)
app.include_router(whatsapp.router)
app.include_router(reports.router)
app.include_router(ota.router)
app.include_router(compliance.router)
app.include_router(twofa.router)
app.include_router(reviews.router)
app.include_router(companies.router)
app.include_router(companies.invoice_router)   # /company-invoices/* (addresses an invoice, not a company)
app.include_router(vendors.router)
app.include_router(roster.router)
app.include_router(stock.router)
app.include_router(complaints.router)
app.include_router(portal.router)
app.include_router(roomservice.router)
app.include_router(audit.router)
app.include_router(opsettings.router)
app.include_router(booking_lifecycle.router)
app.include_router(linen.router)
app.include_router(documents.router)
from routers import email_outbox as _email_outbox_router   # v7d
app.include_router(_email_outbox_router.router)
from routers import dues as _dues_router   # v7s: pay-later dues (agent bookings)
app.include_router(_dues_router.router)


# -------------------------
# Every route must be guarded, or be on this list
# -------------------------
# F-04: five endpoints shipped with no authentication at all — `PUT /room-types/{id}` (a probe set a
# nightly rate to Rs 7.00), `POST`/`PATCH /room-types/`, and the two booking reads that together
# returned every guest's name, phone and e-mail by sequential id. Each file already imported the
# right guard and applied it to NEIGHBOURING routes; these were simply missed, and nothing could
# notice. This makes "public" a decision someone has to write down.
#
# Paths are the ROUTE TEMPLATES as FastAPI stores them. Add to this list only with a reason.
PUBLIC_ROUTES = {
    ("GET", "/health"),                       # uptime + which build is live
    ("POST", "/admin/login"),                 # you cannot hold a token before you log in
    ("POST", "/admin/login/2fa"),
    ("POST", "/admin-security/validate-secret"),
    ("POST", "/bookings/"),                   # the public website creates bookings here
    ("GET", "/room-types/"),                  # public site: rooms + prices
    ("GET", "/promotions/active"),            # public site: current offers
    ("GET", "/room-type-availability/{room_type_id}"),
    ("GET", "/room-type-availability/check-availability/{room_type_id}"),
    ("POST", "/enquiry/send"),                # public contact form
    # Gateway + WhatsApp callbacks: authenticated by SIGNATURE, not by a bearer token.
    ("POST", "/payments/webhook"),
    ("POST", "/payments/phonepe/webhook"),
    ("GET", "/whatsapp/webhook"),
    ("POST", "/whatsapp/webhook"),
    # Razorpay's browser-side return path: the guest has no login.
    ("POST", "/payments/create-order/{booking_id}"),
    ("POST", "/payments/verify"),
    ("POST", "/payments/mark-failed/{booking_id}"),
    ("POST", "/payments/retry/{booking_id}"),
}

# Route FAMILIES whose secret IS the URL — a one-time token in the path, held only by that guest.
PUBLIC_PREFIXES = ("/portal/{token}", "/crm/pre-arrival/{token}", "/crm/files/")


def _audit_route_guards(application) -> list:
    """Return [(method, path)] for routes that carry no auth dependency and are not declared public.

    A guard counts when the route's dependant tree mentions one of our `require_*` helpers or
    `get_current_user` — that covers both spellings in use: `dependencies=[Depends(require_admin)]`
    and `user=Depends(require_reception_or_admin)` in the signature.
    """
    unguarded = []
    for route in application.routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        if not path or not methods:
            continue
        if path.startswith(("/docs", "/redoc", "/openapi")):
            continue
        if any(path.startswith(pfx) for pfx in PUBLIC_PREFIXES):
            continue
        names = ""
        dependant = getattr(route, "dependant", None)
        if dependant is not None:
            stack = [dependant]
            while stack:
                d = stack.pop()
                call = getattr(d, "call", None)
                if call is not None:
                    names += getattr(call, "__name__", "") + " "
                stack.extend(getattr(d, "dependencies", []) or [])
        guarded = "require_" in names or "get_current_user" in names
        for m in methods:
            if m in ("HEAD", "OPTIONS"):
                continue
            if not guarded and (m, path) not in PUBLIC_ROUTES:
                unguarded.append((m, path))
    return sorted(unguarded)


_unguarded = _audit_route_guards(app)
if _unguarded:
    # Loud, and at startup, because this class of miss is invisible in review: the route works
    # perfectly for the logged-in staff member who tests it. Deliberately a WARNING rather than a
    # hard exit — refusing to boot would turn one missed decorator into an outage for the whole
    # hotel — but it is the first thing in the deploy log.
    logger.warning("=" * 78)
    logger.warning("UNGUARDED ROUTES (%d) — no auth dependency and not in PUBLIC_ROUTES:", len(_unguarded))
    for _m, _p in _unguarded:
        logger.warning("    %-6s %s", _m, _p)
    logger.warning("Add the right require_* guard, or declare it public in main.PUBLIC_ROUTES.")
    logger.warning("=" * 78)
else:
    logger.info("Route guard audit: every route is authenticated or declared public.")

# -------------------------
# Health Check
# -------------------------
@app.get("/health")
def health():
    return {
        "status": "ok",
        "build": APP_BUILD,
        "commit": (os.getenv("RAILWAY_GIT_COMMIT_SHA") or "")[:7],
        "deployment": os.getenv("RAILWAY_DEPLOYMENT_ID") or "",
    }
