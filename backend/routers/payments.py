# backend/routers/payment.py
from fastapi import APIRouter, Depends, HTTPException, Query, Request, BackgroundTasks
from fastapi.responses import FileResponse, Response
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from decimal import Decimal
import os
import json
import uuid
import logging
import re
from datetime import datetime, timedelta
import hmac
import hashlib
from database import SessionLocal
from models import Booking, Payment, BookingItem, RoomType, WebhookEvent, Folio, FolioCharge, CashShift, User
from utils import clock          # v6m.12: receipt / refund times
from sqlalchemy.orm import object_session   # v6m.13: booking_pdf_payload has no db
from schemas import DeskPaymentRecord, PaymentRefundRequest, ExcessReturnRequest, DeskCollectRequest
from utils.pdf_generator import generate_booking_pdf, generate_payment_receipt_pdf
from utils.email_service import send_booking_email
from utils.auth_utils import require_reception_or_admin, require_admin, get_current_user, require_staff_or_accountant
from services import folio_resolver, payment_split
from utils.audit import write_audit, _resolve_user_id
from utils.owner_otp import consume_otp, consume_otp_for_booking
from utils.doc_rooms import payment_rooms_label     # v7m
from utils.settings import (get_desk_pay_config, set_setting,
                            DESK_PAY_EDITABLE_KEYS, DESK_PAY_GATEWAY_KEY)
from services import phonepe_client
from utils import settings as app_settings
from routers.folio import _recompute as _folio_recompute

# Try to import razorpay, but allow app to run without it
try:
    import razorpay
    RAZORPAY_AVAILABLE = True
except ImportError:
    RAZORPAY_AVAILABLE = False
    logging.warning("⚠️ Razorpay not available - payment features may be limited")

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/payments",
    tags=["Payments"]
)

# DB dependency
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_razorpay_client(proxy=None):
    """`proxy` (v8z.1): an http(s) proxy URL every call of THIS client goes through. Only the refund
    path passes one (refund_proxy_url) - all other Razorpay calls leave Railway directly as before."""
    if not RAZORPAY_AVAILABLE:
        return None

    key = os.getenv("RAZORPAY_KEY_ID")
    secret = os.getenv("RAZORPAY_KEY_SECRET")

    if not key or not secret:
        logger.error("❌ Razorpay keys missing")
        return None

    try:
        if proxy:
            import requests as _requests
            session = _requests.Session()
            session.proxies = {"http": proxy, "https": proxy}
            session.trust_env = False      # the proxy above, never one from the environment
            return razorpay.Client(session=session, auth=(key, secret))
        return razorpay.Client(auth=(key, secret))
    except Exception as e:
        logger.error(f"❌ Razorpay init failed: {_scrub_secrets(e)}")
        return None


# v8z.1 (owner, 26-27 Nov; Razorpay ticket #22072214): Razorpay now accepts REFUND (and Linked Account)
# API calls only from whitelisted static IPs - every refund failed "Access is forbidden" (prod #1659).
# Railway's Hobby plan has no static outbound IP, so refunds go through a static-IP proxy (Fixie) named
# by RAZORPAY_REFUND_PROXY. Unset = straight from Railway, exactly as before.
def refund_proxy_url():
    return (os.getenv("RAZORPAY_REFUND_PROXY") or "").strip() or None


_CRED_IN_URL = re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^/@\s:]+:[^/@\s]+@", re.I)


def _scrub_secrets(err) -> str:
    """An error text with any user:password@ in a URL masked - a proxy failure names the proxy URL,
    and this text reaches the admin's screen and the logs."""
    return _CRED_IN_URL.sub(r"\1***@", str(err))


def process_razorpay_refund(db: Session, payment_id: int, refund_amount: float, reason: str):
    """
    Process a refund through Razorpay API
    Returns: (success: bool, refund_id: str, message: str)
    """
    try:
        # Fetch payment from database
        payment = db.query(Payment).filter(Payment.payment_id == payment_id).first()
        if not payment:
            return False, None, "Payment not found"
        
        # Check if payment was successful
        if payment.status != "paid":
            return False, None, f"Cannot refund payment with status: {payment.status}"
        
        # Check if already refunded
        if payment.refund_status and payment.refund_status != "failed":
            return False, payment.refund_id, "Payment already refunded"
        
        # Get Razorpay client - v8z.1: through the static-IP proxy when one is configured
        proxy = refund_proxy_url()
        razorpay_client = get_razorpay_client(proxy=proxy)
        if not razorpay_client:
            return False, None, "Razorpay service unavailable"
        
        # Call Razorpay refund API
        refund_response = razorpay_client.refund.create(
            data={
                "payment_id": payment.payment_id_gateway,  # Razorpay payment ID
                "amount": int(refund_amount * 100),  # Razorpay expects amount in paise
                "notes": {
                    "reason": reason,
                    "refund_type": "admin_initiated"
                }
            }
        )
        
        # Update payment record with refund details
        payment.refund_id = refund_response.get("id")
        payment.refund_amount = Decimal(str(refund_amount))
        payment.refund_status = "completed"
        payment.refund_reason = reason
        # v7e: every completed refund carries its moment - the admin-cancel path never set it, so its
        # voucher was dated (and reported) on the day the guest PAID, not the day of the refund
        payment.refunded_at = payment.refunded_at or clock.now_utc()
        db.commit()
        
        logger.info(f"✅ Refund processed: Payment {payment_id}, Refund ID: {payment.refund_id}, Amount: ₹{refund_amount}")
        return True, payment.refund_id, "Refund processed successfully"

    except Exception as e:
        msg = _scrub_secrets(e)
        logger.error(f"❌ Refund failed for payment {payment_id} (proxy={'on' if refund_proxy_url() else 'off'}): {msg}")
        if "access is forbidden" in msg.lower():
            msg += (" - Razorpay accepts refunds only from whitelisted IP addresses"
                    + (": check the proxy's IPs are whitelisted with Razorpay" if refund_proxy_url()
                       else " (RAZORPAY_REFUND_PROXY is not set)"))
        return False, None, f"Refund failed: {msg}"


def process_phonepe_refund(db: Session, payment_id: int, refund_amount: float, reason: str):
    """Refund a PhonePe desk collection. Same (ok, refund_id, message) contract as the Razorpay one.

    One difference that matters: PhonePe frequently ACCEPTS a refund as PENDING and completes it
    minutes later, so refund_status records what PhonePe actually said rather than optimistically
    claiming "completed". Nothing polls a pending refund yet — the owner confirms it in the
    PhonePe dashboard, which the runbook says."""
    try:
        payment = db.query(Payment).filter(Payment.payment_id == payment_id).first()
        if not payment:
            return False, None, "Payment not found"
        if payment.status != "paid":
            return False, None, f"Cannot refund payment with status: {payment.status}"
        if payment.refund_status and payment.refund_status != "failed":
            return False, payment.refund_id, "Payment already refunded"
        if not payment.order_id:
            return False, None, "This PhonePe payment has no order reference to refund against"

        refund_ref = f"BHSR-{payment.payment_id}-{uuid.uuid4().hex[:6]}"
        result = phonepe_client.refund(refund_ref, payment.order_id, int(round(refund_amount * 100)))

        payment.refund_id = refund_ref
        payment.refund_amount = Decimal(str(refund_amount))
        payment.refund_status = "completed" if result.get("state") == "COMPLETED" else "pending"
        payment.refund_reason = reason
        payment.refunded_at = payment.refunded_at or clock.now_utc()   # v7e
        db.commit()
        logger.info(f"✅ PhonePe refund {payment.refund_status}: payment {payment_id}, "
                    f"ref {refund_ref}, ₹{refund_amount}")
        return True, refund_ref, ("Refund processed successfully" if payment.refund_status == "completed"
                                  else "Refund accepted by PhonePe — it settles within a few minutes")
    except Exception as e:
        db.rollback()
        logger.error(f"❌ PhonePe refund failed for payment {payment_id}: {e}")
        return False, None, f"Refund failed: {e}"


def process_gateway_refund(db: Session, payment_id: int, refund_amount: float, reason: str):
    """Refund through whichever gateway actually took the money.

    Two gateways run at once in production (Razorpay for the website and desk links, PhonePe for
    desk UPI QRs), so the gateway can no longer be assumed. Before this existed, the admin-cancel
    path in routers/bookings.py took the booking's first paid payment and handed it to Razorpay
    regardless — which would have sent a PhonePe transaction id to Razorpay and failed, with the
    booking already cancelled."""
    payment = db.query(Payment).filter(Payment.payment_id == payment_id).first()
    if not payment:
        return False, None, "Payment not found"
    if payment.gateway == "phonepe":
        return process_phonepe_refund(db, payment_id, refund_amount, reason)
    return process_razorpay_refund(db, payment_id, refund_amount, reason)


# 📊 GET all payments (admin only)
@router.get("/", dependencies=[Depends(require_staff_or_accountant)])     # v8a: + accountant (read-only list)
def get_all_payments(db: Session = Depends(get_db)):
    """Get all payments"""
    try:
        payments = db.query(Payment).order_by(Payment.created_at.desc()).all()
        return payments
    except Exception as e:
        logger.error(f"Error fetching payments: {str(e)}")
        raise HTTPException(status_code=500, detail="Failed to fetch payments")


# 📊 GET payment details
@router.get("/{payment_id}", dependencies=[Depends(require_reception_or_admin)])
def get_payment(payment_id: int, db: Session = Depends(get_db)):
    """Get specific payment details (reception/admin only — financial + refund data)."""
    payment = db.query(Payment).filter(
        Payment.payment_id == payment_id
    ).first()

    if not payment:
        raise HTTPException(status_code=404, detail="Payment not found")

    return payment


@router.post("/create-order/{booking_id}")
def create_payment_order(booking_id: int, db: Session = Depends(get_db)):
    razorpay_client = get_razorpay_client()

    if not razorpay_client:
        logger.error("Razorpay is not available")
        raise HTTPException(status_code=503, detail="Payment service unavailable")
    try:
        booking = db.query(Booking).filter(
            Booking.booking_id == booking_id,
            Booking.status == "pending_payment"  # booking must be pending
        ).first()

        if not booking:
            logger.warning(f"Payment order creation failed for booking {booking_id}: Not found or already confirmed")
            raise HTTPException(status_code=404, detail="Booking not found or already confirmed")

        # Amount in paise (Razorpay expects integer paise)
        amount_paise = int(Decimal(booking.grand_total) * 100)

        # Create Razorpay order
        order = razorpay_client.order.create({
            "amount": amount_paise,
            "currency": "INR",
            "payment_capture": 1  # auto capture
        })

        # 🔒 Check if payment order already exists (prevent duplicate orders)
        existing_payment = db.query(Payment).filter(
            Payment.booking_id == booking.booking_id,
            Payment.status.in_(["created", "paid"])
        ).first()
        
        if existing_payment:
            logger.warning(f"Duplicate payment order attempt for booking {booking_id}")
            raise HTTPException(
                status_code=409, 
                detail="Payment already in progress for this booking. Please complete or cancel it first."
            )
        
        # Save payment record
        payment = Payment(
            booking_id=booking.booking_id,
            gateway="razorpay",
            order_id=order["id"],
            amount=booking.grand_total,
            currency="INR",
            status="created",
            created_at=datetime.utcnow()
        )
        db.add(payment)
        db.commit()
        db.refresh(payment)

        logger.info(f"Payment order {order['id']} created for booking {booking_id}")
        
        return {
            "order_id": order["id"],
            "amount": amount_paise,
            "currency": "INR",
            "key": os.getenv("RAZORPAY_KEY_ID")
        }
    except Exception as e:
        logger.error(f"Error creating payment order for booking {booking_id}: {str(e)}")
        raise HTTPException(status_code=500, detail="Failed to create payment order")


@router.post("/verify")
async def verify_payment(
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db)
):
    data = await request.json()

    razorpay_order_id = data.get("razorpay_order_id")
    razorpay_payment_id = data.get("razorpay_payment_id")
    razorpay_signature = data.get("razorpay_signature")
    payment_status = data.get("status")

    if not razorpay_order_id:
        raise HTTPException(status_code=400, detail="Invalid payload")

    payment = db.query(Payment).filter(
        Payment.order_id == razorpay_order_id
    ).with_for_update().first()  # 🔒 Lock to prevent double-verify

    if not payment:
        raise HTTPException(status_code=404, detail="Payment record not found")
    
    # 🔒 Prevent double verification
    if payment.status in ["paid", "failed"]:
        logger.warning(f"Attempt to re-verify already processed payment: {razorpay_order_id}")
        raise HTTPException(
            status_code=400,
            detail="Payment has already been processed"
        )

    # 🔒 Lock booking WITHOUT joinedload (PostgreSQL limitation with FOR UPDATE + outer joins)
    booking = db.query(Booking).filter(
        Booking.booking_id == payment.booking_id
    ).with_for_update().first()  # 🔒 Lock to prevent concurrent modification

    # Guard: a payment with no matching booking would NPE on the status writes below.
    if not booking:
        logger.error(f"Payment {payment.payment_id} references missing booking {payment.booking_id}")
        raise HTTPException(status_code=404, detail="Booking for this payment not found")

    # ❌ If payment failed
    if payment_status != "success":
        payment.status = "failed"
        booking.status = "payment_pending"   # 🔒 Keep booking reserved for retry, don't free rooms
        db.commit()
        return {"message": "Payment failed"}

    # ✅ Verify signature
    generated_signature = hmac.new(
        key=os.getenv("RAZORPAY_KEY_SECRET").encode(),
        msg=f"{razorpay_order_id}|{razorpay_payment_id}".encode(),
        digestmod=hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(generated_signature, razorpay_signature):
        payment.status = "failed"
        booking.status = "cancelled"   # 🔒 Cancel to free rooms
        booking.cancelled_at = datetime.utcnow()
        booking.cancel_reason = "Invalid payment signature"
        db.commit()
        raise HTTPException(status_code=400, detail="Invalid signature")

    # ✅ Payment success
    # v6m: settled in ONE place (services/late_payments). A payment that arrives after the 15-minute
    # hold expired used to be marked FAILED here - the guest's money, recorded as a failure (booking
    # 181). Now the booking is reinstated if its rooms are still free, else the money is recorded
    # and the owner is alerted to refund.
    from services import late_payments
    settled = late_payments.settle_website_payment(db, payment, booking, razorpay_payment_id,
                                                   source="verify")
    db.commit()
    if settled["outcome"] == "paid_no_room":
        raise HTTPException(
            status_code=409,
            detail=("We have received your payment, but the booking had timed out and the room has "
                    "since been taken. The hotel has been alerted and will contact you to rebook or "
                    "refund the full amount."))

    # v6m.7: e-mail AND WhatsApp (with the confirmation PDF), through the one sender every
    # settlement path uses.
    from services.booking_confirmation import send_website_confirmation
    logger.info(f"✅ Payment verified for booking {booking.booking_id}. Sending the confirmation...")
    background_tasks.add_task(send_website_confirmation, booking.booking_id)

    return {"message": "Payment successful"}

@router.post("/bookings/{booking_id}/resend-confirmation", dependencies=[Depends(require_admin)])
def resend_booking_confirmation(booking_id: int, db: Session = Depends(get_db),
                                user=Depends(require_admin)):
    """v6m.6: e-mail a paid website booking's confirmation again (guest + hotel). Booking 381 paid
    on 4 Oct while the Mailjet day was used up by repeated owner alerts, so neither copy went out."""
    booking = db.query(Booking).filter(Booking.booking_id == booking_id).first()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    payment = (db.query(Payment).filter(Payment.booking_id == booking_id, Payment.status == "paid")
               .order_by(Payment.payment_id.desc()).first())
    if not payment:
        raise HTTPException(status_code=409, detail="This booking has no paid payment to confirm.")
    if booking.status not in ("confirmed", "checked_in", "checked_out"):
        raise HTTPException(status_code=409, detail=f"The booking is '{booking.status}' - nothing to confirm.")
    from services.booking_confirmation import send_website_confirmation
    res = send_website_confirmation(booking_id)
    em = res.get("email") or {"ok": False, "error": "not attempted"}
    wa = res.get("whatsapp") or {}
    guest_email = booking.guest.email if booking.guest else None
    write_audit(db, user, "booking.confirmation_resend", "booking", booking_id,
                after={"email_ok": em["ok"], "email_error": em["error"], "to": guest_email,
                       "whatsapp": wa.get("detail")}, client="web", commit=True)
    if not em["ok"]:
        raise HTTPException(status_code=502, detail=f"The e-mail could not be sent: {em['error']}")
    return {"booking_id": booking_id, "sent_to": [guest_email, "hotelbhimas@gmail.com"],
            "whatsapp": wa.get("detail")}


@router.post("/razorpay/reconcile", dependencies=[Depends(require_admin)])
def razorpay_reconcile(days: int = Query(14, ge=1, le=120), dry_run: bool = Query(True),
                       db: Session = Depends(get_db)):
    """v6m: ask Razorpay about every recent website order we still think is unpaid.

    Production had never received a single Razorpay webhook, so a guest who paid and did not make it
    back to the site (booking 181) was recorded nowhere. Dry run lists what Razorpay says was paid;
    dry_run=false settles each one (reinstating the booking when its rooms are still free)."""
    from services import late_payments
    return late_payments.reconcile_razorpay(db, days=days, dry_run=dry_run)


@router.get("/razorpay/reconcile/status", dependencies=[Depends(require_admin)])
def razorpay_reconcile_status(db: Session = Depends(get_db)):
    """v6m.15: when the automatic missed-payment checks last ran, and what they found."""
    from services import late_payments
    return late_payments.last_runs(db)


@router.post("/mark-failed/{booking_id}")
def mark_failed(booking_id: int, db: Session = Depends(get_db)):
    booking = db.query(Booking).filter(
        Booking.booking_id == booking_id
    ).first()

    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")

    booking.status = "payment_pending"
    db.commit()

    return {"message": "Booking marked as payment pending"}

@router.post("/retry/{booking_id}")
def retry_payment(booking_id: int, db: Session = Depends(get_db)):
    razorpay_client = get_razorpay_client()
    booking = db.query(Booking).options(
        joinedload(Booking.booking_items)
    ).filter(
        Booking.booking_id == booking_id
    ).first()

    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")

    # Allow retry for payment_pending or pending_payment bookings
    if booking.status not in ["payment_pending", "pending_payment"]:
        raise HTTPException(status_code=400, detail="Retry not allowed for this booking status")

    # 🔒 Re-validate availability before allowing retry (prevent overbooking)
    for item in booking.booking_items:
        # Check if this room type is still available for the dates
        booked = db.query(func.sum(BookingItem.quantity)).filter(
            BookingItem.room_type_id == item.room_type_id,
            BookingItem.booking_id.in_(
                db.query(Booking.booking_id).filter(
                    Booking.status.in_(["confirmed", "pending_payment"]),
                    Booking.booking_id != booking_id,  # Exclude current booking
                    Booking.check_in < booking.check_out,
                    Booking.check_out > booking.check_in
                )
            )
        ).scalar() or 0
        
        # Check room type availability  
        room_type = db.query(RoomType).filter(
            RoomType.room_type_id == item.room_type_id
        ).first()
        
        if booked + item.quantity > room_type.total_rooms:
            raise HTTPException(
                status_code=409, 
                detail=f"Rooms no longer available for selected dates. Please create a new booking."
            )

    amount_paise = int(Decimal(booking.grand_total) * 100)

    order = razorpay_client.order.create({
        "amount": amount_paise,
        "currency": "INR",
        "payment_capture": 1
    })

    payment = Payment(
        booking_id=booking.booking_id,
        gateway="razorpay",
        order_id=order["id"],
        amount=booking.grand_total,
        currency="INR",
        status="created",
        created_at=datetime.utcnow()
    )

    # Reactivate the booking for retry
    booking.status = "pending_payment"

    db.add(payment)
    db.commit()
    db.refresh(payment)

    logger.info(f"Payment retry initiated for booking {booking_id} with new order {order['id']}")

    return {
        "order_id": order["id"],
        "amount": amount_paise,
        "currency": "INR",
        "key": os.getenv("RAZORPAY_KEY_ID")
    }

# 🔒 WEBHOOK ENDPOINT FOR RAZORPAY PAYMENT UPDATES
@router.post("/webhook")
async def payment_webhook(request: Request, db: Session = Depends(get_db)):
    """
    Razorpay webhook endpoint for payment status updates.
    Handles: payment.authorized / payment.failed (website checkout) and
    payment.captured / qr_code.credited / payment_link.paid (desk collect, prompt 19).
    Implements idempotency (WebhookEvent.event_id) to prevent duplicate processing.
    Requires RAZORPAY_WEBHOOK_SECRET in the environment.
    """
    
    try:
        # Get raw body for signature verification
        body = await request.body()
        data = await request.json()
        
        # 🔒 Verify webhook signature (CRITICAL for security)
        razorpay_signature = request.headers.get("X-Razorpay-Signature")
        webhook_secret = os.getenv("RAZORPAY_WEBHOOK_SECRET")
        
        if not webhook_secret:
            logger.error("❌ RAZORPAY_WEBHOOK_SECRET not configured")
            raise HTTPException(status_code=500, detail="Webhook secret not configured")
        
        # Recreate signature to verify it's from Razorpay
        generated_signature = hmac.new(
            key=webhook_secret.encode(),
            msg=body,
            digestmod=hashlib.sha256
        ).hexdigest()
        
        if not hmac.compare_digest(generated_signature, razorpay_signature):
            logger.warning(f"🚫 Invalid webhook signature from {request.client.host}")
            raise HTTPException(status_code=400, detail="Invalid signature")
        
        # Extract event details
        event = data.get("event")
        event_id = data.get("id")  # Unique webhook event ID from Razorpay
        created = data.get("created_at")
        
        logger.info(f"📥 Webhook received: {event} (ID: {event_id})")
        
        # 🔒 Idempotency check - prevent duplicate processing
        existing_event = db.query(WebhookEvent).filter(
            WebhookEvent.event_id == event_id
        ).first()
        
        if existing_event:
            logger.info(f"⚠️ Webhook {event_id} already processed - skipping")
            return {"status": "already_processed", "event_id": event_id}
        
        # Extract entities (Razorpay nests the real object under payload.<kind>.entity).
        payload = data.get("payload", {}) or {}
        payment_entity = (payload.get("payment", {}) or {}).get("entity", {}) or {}
        razorpay_order_id = payment_entity.get("order_id")
        razorpay_payment_id = payment_entity.get("id")

        # Locate our Payment row per event type. Website checkout matches by order_id;
        # desk-collect (prompt 19) has no order_id — a UPI QR matches by qr_code_id and a
        # payment link by payment_link_id.
        payment = None
        if event in ("payment.authorized", "payment.failed", "payment.captured"):
            if razorpay_order_id:
                payment = db.query(Payment).filter(Payment.order_id == razorpay_order_id).first()
        elif event == "qr_code.credited":
            qr_id = (payload.get("qr_code", {}) or {}).get("entity", {}).get("id")
            if qr_id:
                payment = db.query(Payment).filter(Payment.qr_code_id == qr_id).first()
        elif event == "payment_link.paid":
            pl_id = (payload.get("payment_link", {}) or {}).get("entity", {}).get("id")
            if pl_id:
                payment = db.query(Payment).filter(Payment.payment_link_id == pl_id).first()

        if not payment:
            # Unknown/irrelevant event or a payment we don't track (e.g. a duplicate
            # payment.captured for a QR we match via qr_code.credited). Record it so it is
            # never reprocessed, and ack.
            reason = "payment_not_found" if event in (
                "payment.authorized", "payment.failed", "payment.captured",
                "qr_code.credited", "payment_link.paid") else "ignored"
            db.add(WebhookEvent(event_id=event_id, event_type=event,
                                payment_id=razorpay_payment_id, status=reason, raw_data=str(data)))
            db.commit()
            return {"status": reason, "event_id": event_id}

        booking = db.query(Booking).filter(Booking.booking_id == payment.booking_id).first()

        # 🎯 Success events
        if event == "payment.authorized":
            # Website checkout: v6m - settled through late_payments, so an expired hold is reinstated
            # (or, with the rooms gone, recorded + flagged for refund) instead of marked failed.
            from services import late_payments
            res = late_payments.settle_website_payment(db, payment, booking, razorpay_payment_id,
                                                       source="webhook")
            webhook_event_status = ("processed" if res["outcome"] != "paid_no_room"
                                    else "paid_no_room")
            db.commit()
            if res["outcome"] in ("confirmed", "reinstated"):
                late_payments.confirm_in_background(res["booking_id"])

        elif event in ("payment.captured", "qr_code.credited", "payment_link.paid"):
            # qr_code.credited / payment_link.paid are always desk-collect. payment.captured also
            # fires for WEBSITE orders (which payment.authorized already settled) — only a payment
            # raised at the desk carries a collect_method, so gate the desk-collect handling on it.
            is_desk = payment.collect_method in ("upi_qr", "link")
            if is_desk:
                # Desk-collect (prompt 19): the folio is marked paid ONLY here, by the gateway.
                logger.info(f"✅ Desk collection captured: payment {payment.payment_id} via {event}")
                _mark_payment_paid(db, payment, razorpay_payment_id)
                webhook_event_status = "processed"
                db.commit()
                write_audit(db, None, "payment.desk_collect_captured", "payment", payment.payment_id,
                            after={"event": event, "gateway_payment_id": razorpay_payment_id,
                                   "booking_id": payment.booking_id, "amount": float(payment.amount or 0)},
                            client="system", commit=True)
            else:
                # Website capture: usually already settled by payment.authorized. v6m: when it was
                # NOT (the authorized event never came), settle it the same way.
                logger.info(f"↩️ Website capture for payment {payment.payment_id} via {event}")
                from services import late_payments
                _res = late_payments.settle_website_payment(db, payment, booking, razorpay_payment_id,
                                                            source="webhook_capture")
                webhook_event_status = "processed"
                db.commit()
                if _res["outcome"] in ("confirmed", "reinstated"):
                    late_payments.confirm_in_background(_res["booking_id"])

        # 🎯 Handle payment.failed event
        elif event == "payment.failed":
            logger.warning(f"❌ Payment failed: {razorpay_payment_id} for booking {payment.booking_id}")
            payment.status = "failed"
            if booking and booking.status not in ("checked_in", "checked_out"):
                booking.status = "payment_pending"  # keep the reservation for retry (website flow)
            db.commit()
            webhook_event_status = "processed"

        else:
            logger.info(f"⏭️ Ignoring event type: {event}")
            webhook_event_status = "ignored"

        # 🔒 Store webhook event to prevent duplicate processing
        db.add(WebhookEvent(
            event_id=event_id,
            event_type=event,
            booking_id=booking.booking_id if booking else None,
            payment_id=razorpay_payment_id,
            status=webhook_event_status,
            raw_data=str(data)
        ))
        db.commit()

        logger.info(f"✅ Webhook {event_id} processed successfully")

        return {
            "status": "received",
            "event_id": event_id,
            "event": event,
            "booking_id": booking.booking_id if booking else None
        }
    
    except Exception as e:
        logger.error(f"❌ Webhook processing error: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Webhook processing failed")


@router.post("/phonepe/webhook")
async def phonepe_webhook(request: Request, db: Session = Depends(get_db)):
    """PhonePe's payment callback — the thing that makes a 0% UPI QR self-confirming (v5q).

    Shape differs from Razorpay's in every respect, which is why it is a separate endpoint rather
    than a branch: no body signature (a shared username/password digest in `Authorization`
    instead), flat `payload` with no `.entity` nesting, and `merchantOrderId` — an id we minted —
    as the match key.

    Answers 200 to everything it understood, including events it deliberately ignores: a non-2xx
    makes PhonePe retry, and retrying is pointless for an event we will ignore again. The one
    exception is bad auth, which must be a 401 so a misconfigured secret is loud rather than
    silently accepted.

    Dropping a callback is survivable: `_reconcile_phonepe` picks the payment up on the desk's
    next status poll."""
    body = await request.body()
    if not phonepe_client.verify_webhook(request.headers, body):
        logger.warning("📥 PhonePe webhook rejected: bad or missing Authorization")
        raise HTTPException(status_code=401, detail="Invalid webhook credentials")

    try:
        data = json.loads(body or b"{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="Malformed webhook body")

    event = (data.get("event") or "").strip()
    payload = data.get("payload") or {}
    order_ref = payload.get("merchantOrderId")
    state = (payload.get("state") or "").upper()
    details = payload.get("paymentDetails") or []
    txn_id = (details[0] or {}).get("transactionId") if details else None
    logger.info(f"📥 PhonePe webhook: {event} order={order_ref} state={state}")

    if not order_ref:
        return {"status": "ignored", "reason": "no merchantOrderId"}

    # One order can legitimately notify more than once (PENDING then COMPLETED), so the event key
    # is order+state rather than order alone — a retry of the SAME state is the duplicate we want
    # to drop. VARCHAR(100) is ample: "phonepe:BHS-123456-deadbeef:COMPLETED" is ~40.
    event_id = f"phonepe:{order_ref}:{state}"[:100]
    if db.query(WebhookEvent).filter(WebhookEvent.event_id == event_id).first():
        logger.info(f"⚠️ PhonePe webhook {event_id} already processed — skipping")
        return {"status": "already_processed", "event_id": event_id}

    payment = db.query(Payment).filter(Payment.order_id == order_ref,
                                       Payment.gateway == "phonepe").first()
    status = "ignored"
    if payment is None:
        status = "payment_not_found"
        logger.warning(f"⚠️ PhonePe webhook for unknown order {order_ref}")
    elif state == "COMPLETED":
        if payment.status != "paid":
            _mark_payment_paid(db, payment, txn_id or order_ref, method="upi")
            db.commit()
            write_audit(db, None, "payment.desk_collect_captured", "payment", payment.payment_id,
                        after={"event": event, "gateway": "phonepe", "gateway_payment_id": txn_id,
                               "booking_id": payment.booking_id, "amount": float(payment.amount or 0)},
                        client="system", commit=True)
            logger.info(f"✅ Desk collection captured on PhonePe: payment {payment.payment_id}")
        status = "processed"
    elif state in ("FAILED", "EXPIRED"):
        if payment.status == "created":
            payment.status = "failed" if state == "FAILED" else "expired"
            db.commit()
        status = "processed"

    db.add(WebhookEvent(event_id=event_id, event_type=event or f"phonepe.{state.lower()}",
                        booking_id=payment.booking_id if payment else None,
                        payment_id=txn_id, status=status, raw_data=str(data)))
    db.commit()
    return {"status": "received", "event_id": event_id, "state": state}


# =====================================================================
# DESK PAYMENTS & REFUNDS (prompts 06 + 08).
# Records payments taken at the front desk (cash / card-machine / UPI / bank),
# issues receipt PDFs, processes refunds, and links cash to the open cash shift.
# Conventions (prompt 08 — LOCKED):
#   - Refunds are per-PAYMENT and single-shot: one refund per Payment row,
#     retryable only after refund_status == 'failed'. Amount <= payment amount.
#   - Refund approval: REFUND_REQUIRES_ADMIN env (default true, read at call
#     time) -> the caller's own JWT must be role 'admin'. Prompt 11 swaps this
#     interim gate for owner WhatsApp OTP approval.
#   - Folio: payments post NEGATIVE type='payment' lines; refunds post POSITIVE
#     type='payment' lines (keeps folio.total = charges-only). Allowed while
#     folio.status == 'open' (invoicing does NOT freeze payments); a settled
#     folio is skipped silently for refunds (post-checkout refunds are legal)
#     but rejects new payments.
#   - Cash-shift linkage is LINK-ONLY: payments.shift_id / refund_shift_id
#     point at the most recent open cash_shifts row (or NULL if none). Prompt 12
#     computes drawer totals from these links at shift close — nothing here
#     mutates CashShift counters.
# =====================================================================


def _open_shift(db: Session):
    """Most recent open cash shift, or None. Station-agnostic (single property);
    prompt 12 adds open/close endpoints and per-station scoping if needed."""
    return (db.query(CashShift).filter(CashShift.status == "open")
            .order_by(CashShift.opened_at.desc()).first())


def require_refund_permission(user=Depends(get_current_user), db: Session = Depends(get_db)):
    """Refund gate. Two approval modes, read at call time so flags change without a restart:
      - the owner-OTP refund gate (default false, prompt 11): owner OTP IS the approval, so
        reception+admin pass the gate and the endpoint consumes the OTP in its body. Now
        admin-editable in Settings, defaulting to REFUND_REQUIRES_OWNER_OTP (FE-12).
      - else REFUND_REQUIRES_ADMIN (default true, prompt 08 interim): admin JWT required.
    """
    if app_settings.get_fraud_config(db)["refund_requires_owner_otp"]:
        if user.get("role") not in ["admin", "reception"]:
            raise HTTPException(status_code=403, detail="Access denied")
        return user
    requires_admin = os.getenv("REFUND_REQUIRES_ADMIN", "true").strip().lower() not in ("false", "0", "no")
    if requires_admin:
        if user.get("role") != "admin":
            raise HTTPException(status_code=403, detail="Refund requires admin approval")
    elif user.get("role") not in ["admin", "reception"]:
        raise HTTPException(status_code=403, detail="Access denied")
    return user


def require_excess_return_permission(user=Depends(get_current_user)):
    """Excess-return gate: EXCESS_RETURN_REQUIRES_ADMIN (default FALSE) -> reception may
    return an overpaid deposit. Unlike an arbitrary refund, the amount is computed
    server-side and capped at the folio's genuine credit, so it is structurally safe."""
    requires_admin = os.getenv("EXCESS_RETURN_REQUIRES_ADMIN", "false").strip().lower() not in ("false", "0", "no")
    if requires_admin:
        if user.get("role") != "admin":
            raise HTTPException(status_code=403, detail="Excess return requires admin approval")
    elif user.get("role") not in ["admin", "reception"]:
        raise HTTPException(status_code=403, detail="Access denied")
    return user

def _bank_payments(db: Session, booking_id: int) -> list:
    """v7j: the booking's live payments taken by bank transfer."""
    return (db.query(Payment).filter(Payment.booking_id == booking_id, Payment.status == "paid",
                                     Payment.method == "bank").all())


def total_paid(db: Session, booking_id: int) -> float:
    """Sum of MONEY THE HOTEL RECEIVED for a booking. Recorded = Payment.status == 'paid'.

    ⚠️ Do NOT widen this to include a prepayment collected by an OTA. This is the number the
    payment/refund screens, collections_summary and the cash reports mean by "we were paid".
    The anti-fraud gates want total_paid_including_prepaid() instead.
    """
    total = (
        db.query(func.coalesce(func.sum(Payment.amount), 0))
        .filter(Payment.booking_id == booking_id, Payment.status == "paid")
        .scalar()
    )
    return float(total or 0)


def total_paid_including_prepaid(db: Session, booking_id: int) -> float:
    """What the guest has paid ANYONE for this stay — the hotel, or the channel that sold it.

    That is the right question for the anti-fraud gates ("has this booking been paid for, so
    may we check them in and cut a key card?") and the wrong one for the cash reports.

    v4b1 (R9): an OTA booking records NO Payment row, because the channel took the money, not
    the hotel. total_paid() therefore returned 0 for every OTA stay, and four things broke off
    that single fact — the folio showed the full room amount due (so the desk collected it a
    second time), check-in saw an unpaid booking, card issue tripped `card_without_payment`,
    and fraud_detection raised an alert on every single OTA guest.
    """
    prepaid = (
        db.query(func.coalesce(func.sum(Booking.prepaid_amount), 0))
        .filter(Booking.booking_id == booking_id)
        .scalar()
    )
    return round(total_paid(db, booking_id) + float(prepaid or 0), 2)


def prepaid_slice(db: Session, booking, *, paid: float | None = None) -> dict:
    """v4b9 (R9): the prepaid facts every guest-facing surface needs, decided in ONE place.

    `is_prepaid` is the flag the desk chips on, and it is computed here rather than on the
    desktop for the same reason the rest of this codebase prices on the server: the desk would
    have to re-derive "fully covered" from three numbers, and the day someone changes what
    counts, the two answers diverge — in the direction of asking a guest to pay twice.

    A complimentary stay is deliberately NOT prepaid: nobody paid anything, and it carries its
    own chip (v4b6).

    `paid` lets a caller that has already summed this booking's Payments (the desk board does,
    once per row) pass it in rather than making this re-query it — one rule, no N+1.
    """
    if booking is None:
        return {"prepaid_amount": 0.0, "prepaid_source": None, "is_prepaid": False}
    amount = float(getattr(booking, "prepaid_amount", 0) or 0)
    grand = float(booking.grand_total or 0)
    covered = (round(paid + amount, 2) if paid is not None
               else total_paid_including_prepaid(db, booking.booking_id))
    return {
        "prepaid_amount": amount,
        "prepaid_source": getattr(booking, "prepaid_source", None),
        # +0.01 absorbs the rounding of a per-night split against a stored grand total.
        "is_prepaid": bool(amount > 0 and grand > 0 and covered + 0.01 >= grand),
    }


# =====================================================================
# INTEGRATED DESK PAYMENTS — UPI QR + Razorpay link (prompt 19).
# A gateway-confirmed collection raised at the desk: the guest scans a
# dynamic UPI QR or opens a payment link; Razorpay's WEBHOOK (not staff)
# marks the Payment paid and posts the folio credit. Cash falls back to
# the proven recorded-cash path (record_desk_payment). Anti-fraud: the
# folio is settled only by the gateway event, never by a staff assertion.
# Fee policy is config-driven (get_desk_pay_config): UPI QR ~0% (fee off),
# cards/links may pass ~2% + GST (fee on). Reuses Payment / WebhookEvent /
# _open_shift / total_paid / _folio_recompute — no new subsystems.
# =====================================================================


def _compute_desk_fee(cfg: dict, method: str, base: float, apply_fee_override=None) -> float:
    """Convenience fee (GST-inclusive) the guest pays on top of `base` for a non-cash desk
    collection, per config. UPI QR is ~0% MDR so its fee is off by default; cards/links can
    pass the ~2% MDR + GST-on-fee. Cash is always 0. `apply_fee_override` (from the request)
    forces the per-method toggle on/off when not None."""
    if method == "cash":
        return 0.0
    enabled = {"upi_qr": cfg["fee_on_upi"], "link": cfg["fee_on_link"]}.get(method, False)
    if apply_fee_override is not None:
        enabled = bool(apply_fee_override)
    if not enabled or cfg["fee_card_percent"] <= 0:
        return 0.0
    fee = base * cfg["fee_card_percent"] / 100.0
    fee_with_gst = fee * (1.0 + cfg["fee_gst_percent"] / 100.0)
    return round(fee_with_gst, 2)


def _mark_payment_paid(db: Session, payment: Payment, gateway_payment_id, method=None):
    """Shared 'a gateway payment succeeded' routine for the desk-collect webhook events
    (qr_code.credited / payment_link.paid / payment.captured) and the live-reconcile fallback.
    Idempotent: a Payment already 'paid' is left untouched. If the booking's folio is open it
    posts the convenience-fee charge (if any) + the NEGATIVE 'payment' credit line and recomputes
    the balance — mirroring record_desk_payment. Does NOT commit (the caller owns the txn)."""
    if payment.status == "paid":
        return
    if gateway_payment_id:
        payment.payment_id_gateway = gateway_payment_id
    payment.status = "paid"
    if method:                       # desk QR/link already carry method='upi'; website path passes None
        payment.method = method
    # v6e: the gateway settles the BOOKING, so with a bill per room the money is spread across
    # the open bills. The convenience fee is the gateway's, not a room's, and stays on the first.
    _bk = db.query(Booking).filter(Booking.booking_id == payment.booking_id).first()
    folio = folio_resolver.primary_folio(db, _bk) if _bk is not None else None
    if folio and folio.status == "open":
        fee = float(payment.convenience_fee_amount or 0)
        if fee > 0:
            # v5i: the fee already carries GST at the configured rate (default 18%), so file it in
            # that slab instead of 0% — otherwise the GST invoice shows a spurious "0%" row.
            fee_gst = get_desk_pay_config(db)["fee_gst_percent"]
            db.add(FolioCharge(
                folio_id=folio.id, type="misc",
                description=f"Convenience fee ({payment.collect_method or payment.method})",
                qty=1, unit_price=fee, amount=fee, gst_percent=fee_gst,
                posted_by=payment.collected_by))
        amt = round(float(payment.amount or 0), 2)
        ref = f" ({gateway_payment_id})" if gateway_payment_id else ""
        db.add(FolioCharge(
            folio_id=folio.id, type="payment",
            description=f"Desk {payment.collect_method or 'payment'} — {payment.method}{ref}",
            qty=1, unit_price=-amt, amount=-amt, gst_percent=0,
            posted_by=payment.collected_by, payment_id=payment.payment_id))   # v7e
        _folio_recompute(db, folio)


def _reconcile_phonepe(db: Session, payment: Payment):
    """The PhonePe half of the live reconcile. Never raises.

    This is what makes the webhook credentials optional rather than load-bearing: with
    PHONEPE_WEBHOOK_* unset, every callback is rejected and confirmation still arrives here,
    within one poll interval. Slower, never wrong."""
    try:
        st = phonepe_client.fetch_status(payment.order_id) if payment.order_id else None
        if not st:
            return
        state = st.get("state")
        if state == "COMPLETED":
            gw_id = st.get("transaction_id") or payment.order_id
            _mark_payment_paid(db, payment, gw_id, method="upi")
            db.commit()
            write_audit(db, None, "payment.desk_collect_reconciled", "payment", payment.payment_id,
                        after={"gateway_payment_id": gw_id, "gateway": "phonepe", "source": "poll"},
                        client="system", commit=True)
        elif state in ("FAILED", "EXPIRED") and payment.status == "created":
            payment.status = "failed" if state == "FAILED" else "expired"
            db.commit()
    except Exception as e:
        db.rollback()
        logger.warning(f"PhonePe reconcile failed for payment {getattr(payment, 'payment_id', '?')}: {e}")


def _try_live_reconcile(db: Session, payment: Payment):
    """Best-effort belt-and-suspenders to the webhook: ask the gateway directly whether a still-
    pending desk-collect payment has been captured (or has expired). The webhook is primary; this
    covers webhook delay/misconfiguration when the desktop polls GET /{id}/status. Never raises."""
    if payment.gateway == "phonepe":
        return _reconcile_phonepe(db, payment)
    try:
        client = get_razorpay_client()
        if not client:
            return
        captured_gw_id = None
        expired = False
        if payment.qr_code_id:
            pays = client.qrcode.fetch_all_payments(payment.qr_code_id)
            for item in (pays.get("items") or []):
                if item.get("status") == "captured":
                    captured_gw_id = item.get("id")
                    break
            if not captured_gw_id:
                qr = client.qrcode.fetch(payment.qr_code_id)
                if qr.get("status") == "closed":   # single-use QR auto-closes on pay; else expired
                    expired = True
        elif payment.payment_link_id:
            pl = client.payment_link.fetch(payment.payment_link_id)
            if pl.get("status") == "paid":
                pmts = pl.get("payments") or []
                captured_gw_id = (pmts[0].get("payment_id") if pmts else None) or payment.payment_id_gateway or "paid"
            elif pl.get("status") in ("expired", "cancelled"):
                expired = True
        if captured_gw_id:
            _mark_payment_paid(db, payment, captured_gw_id, method="upi")
            db.commit()
            write_audit(db, None, "payment.desk_collect_reconciled", "payment", payment.payment_id,
                        after={"gateway_payment_id": captured_gw_id, "source": "poll"},
                        client="system", commit=True)
        elif expired and payment.status == "created":
            payment.status = "expired"
            db.commit()
    except Exception as e:
        db.rollback()
        logger.warning(f"live reconcile failed for payment {getattr(payment, 'payment_id', '?')}: {e}")


DUP_WINDOW_MINUTES = 10   # v7h


@router.post("/record")
def record_desk_payment(data: DeskPaymentRecord, db: Session = Depends(get_db),
                        user=Depends(require_reception_or_admin)):
    """Record a desk payment against a booking. Idempotent on client_ref (offline
    outbox re-flushes return the original row). If the booking has an open folio,
    a matching negative 'payment' line is posted so the balance updates."""
    try:
        # Idempotency: an outbox re-flush with the same client_ref returns the original.
        if data.client_ref:
            existing = db.query(Payment).filter(Payment.client_ref == data.client_ref).first()
            if existing:
                return _desk_payment_response(db, existing, duplicate=True)

        booking = db.query(Booking).filter(Booking.booking_id == data.booking_id).first()
        if not booking:
            raise HTTPException(status_code=404, detail="Booking not found")
        if booking.status not in ("confirmed", "checked_in"):
            raise HTTPException(
                status_code=409,
                detail=f"Cannot record a payment against a '{booking.status}' booking")

        # v7h (owner): "record + reg slip is done once but when I close and open it shows again, the
        # receptionist presses it multiple times and receipts were added". On production 5 bookings
        # have the same amount recorded twice within 26 s - 6 min (#396: Rs 2,050 cash twice, a
        # no-show). The same booking, amount and mode inside the window is a double press until the
        # desk says otherwise.
        if not data.confirm_duplicate:
            _dup = (db.query(Payment)
                    .filter(Payment.booking_id == booking.booking_id, Payment.status == "paid",
                            Payment.gateway == "desk", Payment.method == data.method,
                            Payment.amount == Decimal(str(round(data.amount, 2))),
                            Payment.created_at >= clock.now_utc() - timedelta(minutes=DUP_WINDOW_MINUTES))
                    .order_by(Payment.created_at.desc()).all())
            # a stay billed per room: room 10 and room 11 paying the same amount is two bills
            # settling, not a double press - only the same ROOM's bill counts (v7e payment_id)
            if _dup and data.room_id and folio_resolver.is_per_room(booking):
                _target = folio_resolver.folio_by_room(db, booking).get(data.room_id)
                _dup = [p for p in _dup if _target is None or db.query(FolioCharge).filter(
                    FolioCharge.payment_id == p.payment_id, FolioCharge.folio_id == _target.id).first()]
            _dup = _dup[0] if _dup else None
            if _dup is not None and data.client_ref and _dup.client_ref == data.client_ref:
                # the SAME press arriving twice at once (outbox re-flush racing the first) - it
                # committed between the idempotency lookup above and here: hand back the original
                return _desk_payment_response(db, _dup, duplicate=True)
            if _dup is not None:
                _who = db.query(User).filter(User.user_id == _dup.collected_by).first() if _dup.collected_by else None
                raise HTTPException(
                    status_code=409,
                    detail=(f"duplicate_payment: Rs {float(_dup.amount):,.2f} by {_dup.method} was already recorded "
                            f"for this booking at {clock.to_local(_dup.created_at):%H:%M} by "
                            f"{(_who.full_name or _who.username) if _who else 'the desk'} (receipt RCPT-{_dup.payment_id}). "
                            f"If this is a SECOND payment, confirm it."))

        payment = Payment(
            booking_id=booking.booking_id,
            gateway="desk",
            method=data.method,
            payment_id_gateway=data.reference,
            amount=Decimal(str(round(data.amount, 2))),
            currency="INR",
            status="paid",
            client_ref=data.client_ref,
            collected_by=_resolve_user_id(db, user),
        )
        # Attribute EVERY desk payment to the open shift, not just cash (v3 item 6) — the
        # owner reconciles a shift by method, and a card/UPI row with a NULL shift_id is
        # invisible to that report. The HARD GATE stays cash-only: a card payment must not be
        # refused because no drawer is open, so non-cash simply records with shift_id = NULL
        # in that case, exactly as it did before.
        shift = _open_shift(db)
        if data.method == "cash" and not shift:
            raise HTTPException(
                status_code=409,
                detail="No cash shift is open — open a cash shift before recording cash.")
        if shift:
            payment.shift_id = shift.id
        db.add(payment)
        db.flush()

        # Post a credit line on the open folio (payments stay allowed after invoicing;
        # a settled folio takes no more money).
        #
        # v6e: a stay can have a bill per room. `payment_split.post` puts the money on the room
        # the desk named, or spreads it across the open bills oldest-first, and records where it
        # landed so a refund can be unwound from the same places. In group mode it posts the one
        # credit line this has always posted.
        folio = folio_resolver.primary_folio(db, booking)
        if folio:
            _open = [f for f in folio_resolver.folios_for_booking(db, booking.booking_id)
                     if f.status == "open"]
            if not _open:
                raise HTTPException(status_code=409, detail="Folio is settled — no further payments")
            ref = f" ({data.reference})" if data.reference else ""
            _splits = payment_split.post(
                db, booking, payment, round(data.amount, 2),
                description=f"Desk payment — {data.method}{ref}",
                posted_by=_resolve_user_id(db, user),
                room_id=getattr(data, "room_id", None))
            for _f, _amt in _splits:
                _folio_recompute(db, _f)

        db.commit()
        write_audit(db, user, "payment.desk_record", "payment", payment.payment_id,
                    after={"booking_id": booking.booking_id, "amount": float(payment.amount),
                           "method": data.method, "reference": data.reference,
                           "client_ref": data.client_ref, "shift_id": payment.shift_id},
                    client="desktop", commit=True)
        logger.info(f"✅ Desk payment ₹{payment.amount} ({data.method}) recorded for booking {booking.booking_id}")
        # Best-effort WhatsApp payment receipt (prompt 15) — must not break the payment.
        try:
            from utils.settings import get_setting
            guest = booking.guest
            if guest and guest.phone and \
               str(get_setting(db, "wa_receipt_enabled", "true")).strip().lower() not in ("false", "0", "no", ""):
                amount = f"{float(payment.amount):.2f}"
                # The desk already generates this receipt as a PDF; send the guest the same file
                # rather than a text line. Falls back to the text template automatically.
                pdf_path = None
                try:
                    pdf_path = generate_payment_receipt_pdf(receipt_payload(db, payment, "payment"))
                except Exception as e:
                    logger.warning(f"receipt PDF for WhatsApp failed (sending text instead): {e}")
                from services import notify as notify_service
                notify_service.notify_guest_document(
                    db, guest,
                    doc_template="payment_receipt_doc", text_template="payment_receipt",
                    doc_params={"guest_name": guest.name, "amount": amount},
                    text_params={"guest_name": guest.name, "amount": amount,
                                 "method": data.method, "booking_ref": str(booking.booking_id)},
                    pdf_path=pdf_path,
                    filename=f"receipt-{payment.payment_id}.pdf",
                    caption=f"Receipt for Rs. {amount} \u2014 Hotel Bhimas",
                    booking_id=booking.booking_id,
                    client_ref=f"receipt:{payment.payment_id}")
        except Exception as e:
            logger.warning(f"payment receipt WhatsApp failed: {e}")
        return _desk_payment_response(db, payment)

    except HTTPException:
        db.rollback()
        raise
    except IntegrityError as e:
        # F-09: the same client_ref arriving CONCURRENTLY. The pre-check above is a plain SELECT, so
        # two in-flight requests both miss it and the unique index on payments.client_ref catches the
        # loser. The money was never at risk — one row is written — but answering 500 was, because the
        # desk's offline outbox (ReceptionApp.Desktop/Services/SyncService.cs) treats 4xx as permanent
        # and 5xx as RETRYABLE and then `break`s to preserve FIFO: a payment that is already recorded
        # would be re-posted for ever and every later item queued behind it would never send.
        # The real-world trigger is not concurrency in the lab, it is one post whose response is lost
        # after the server committed, retried while the first is still in flight.
        db.rollback()
        if data.client_ref and "client_ref" in str(getattr(e, "orig", e)):
            existing = db.query(Payment).filter(Payment.client_ref == data.client_ref).first()
            if existing:
                logger.info("Desk payment %s already recorded (concurrent re-flush) — returning it",
                            data.client_ref)
                return _desk_payment_response(db, existing, duplicate=True)
        logger.error(f"❌ Desk payment integrity error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to record payment")
    except Exception as e:
        logger.error(f"❌ Desk payment failed: {e}", exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="Failed to record payment")


def _desk_payment_response(db: Session, payment: Payment, duplicate: bool = False):
    folio = folio_resolver.primary_folio(db, payment.booking_id)
    return {
        "payment_id": payment.payment_id,
        "booking_id": payment.booking_id,
        "amount": float(payment.amount),
        "method": payment.method,
        "status": payment.status,
        "duplicate": duplicate,
        "shift_id": payment.shift_id,
        "total_paid": total_paid(db, payment.booking_id),
        "folio_id": folio.id if folio else None,
        "folio_balance": float(folio.balance or 0) if folio else None,
    }


# --------------------------------------------------- desk collect (UPI QR / link)

def _desk_collect_response(db: Session, payment: Payment, short_url=None, expires_at=None):
    folio = folio_resolver.primary_folio(db, payment.booking_id)
    return {
        "payment_id": payment.payment_id,
        "booking_id": payment.booking_id,
        "collect_method": payment.collect_method,
        "method": payment.method,
        "status": payment.status,
        "amount": float(payment.amount or 0),
        "fee": float(payment.convenience_fee_amount or 0),
        "qr_code_id": payment.qr_code_id,
        "payment_link_id": payment.payment_link_id,
        "short_url": short_url,
        "expires_at": expires_at,
        "total_paid": total_paid(db, payment.booking_id),
        "folio_id": folio.id if folio else None,
        "folio_balance": float(folio.balance or 0) if folio else None,
    }


def _desk_collect_phonepe_qr(db: Session, booking, fee, charge, cfg: dict,
                             data: DeskCollectRequest, user):
    """Raise a PhonePe UPI QR. Returns the desk response, or None to fall back to Razorpay.

    The Payment row is inserted and flushed BEFORE PhonePe is called, because the merchant order
    id embeds our own payment id — that is what lets the webhook find the row with one indexed
    lookup instead of scanning notes. The uuid tail keeps it unique if a payment is ever retried
    against a fresh row.

    On refusal the row is rolled back rather than left behind as a `created` payment nobody can
    pay: an orphan would sit in the desk's poll loop until it expired.
    """
    payment = Payment(
        booking_id=booking.booking_id, gateway="phonepe", method="upi",
        collect_method="upi_qr", amount=Decimal(str(charge)),
        convenience_fee_amount=Decimal(str(fee)), currency="INR", status="created",
        client_ref=data.client_ref, collected_by=_resolve_user_id(db, user))
    db.add(payment)
    db.flush()

    order_ref = f"BHS-{payment.payment_id}-{uuid.uuid4().hex[:8]}"
    expiry_seconds = cfg["qr_expiry_minutes"] * 60
    try:
        qr = phonepe_client.create_upi_qr(
            order_ref, int(round(charge * 100)), expiry_seconds,
            meta={"booking_id": booking.booking_id, "desk": "reception"})
    except phonepe_client.PhonePeError as e:
        db.rollback()
        logger.error(f"❌ PhonePe QR create failed for booking {booking.booking_id}: {e}")
        # Hand back to the Razorpay path, which tries its own QR and then a link. A guest is at
        # the counter: a 2% collection beats no collection. But only if Razorpay is actually
        # configured — otherwise the receptionist would be told "Razorpay not configured" for a
        # PhonePe failure, which sends them looking in the wrong place.
        if get_razorpay_client() is None:
            raise HTTPException(status_code=502, detail=f"UPI QR is unavailable: {e}")
        return None

    payment.order_id = order_ref
    payment.upi_intent = qr["intent_url"]
    # PhonePe's own order id is not how we match the webhook (merchantOrderId is), but keeping it
    # makes a support conversation with PhonePe possible from the payment row alone.
    if qr.get("order_id"):
        payment.qr_code_id = str(qr["order_id"])[:50]
    db.commit()
    write_audit(db, user, "payment.desk_collect", "payment", payment.payment_id,
                after={"booking_id": booking.booking_id, "method": "upi_qr", "gateway": "phonepe",
                       "amount": float(charge), "fee": float(fee), "order_ref": order_ref},
                client="desktop", commit=True)
    logger.info(f"🧾 Desk UPI QR ₹{charge} raised on PhonePe for booking {booking.booking_id} ({order_ref})")
    expires_at = qr.get("expire_at") or int((datetime.utcnow() + timedelta(seconds=expiry_seconds)).timestamp())
    return _desk_collect_response(db, payment, expires_at=expires_at)


@router.post("/desk/collect")
def desk_collect(data: DeskCollectRequest, db: Session = Depends(get_db),
                 user=Depends(require_reception_or_admin)):
    """Raise a gateway-confirmed desk collection for the exact amount (prompt 19).
      - upi_qr -> a Razorpay dynamic UPI QR (near-0% MDR; preferred). Poll GET /{id}/status.
      - link   -> a Razorpay payment link (send via WhatsApp/SMS). Confirmed by the same webhook.
      - cash   -> falls back to the proven recorded-cash path (shift gate + folio credit + receipt).
    A convenience fee is added per config for card-like methods (off on UPI by default) and shown
    transparently. For upi_qr/link the folio is marked paid ONLY by the webhook, never here."""
    cfg = get_desk_pay_config(db)

    # Idempotency: an outbox re-flush / double-click with the same client_ref returns the original.
    if data.client_ref:
        existing = db.query(Payment).filter(Payment.client_ref == data.client_ref).first()
        if existing:
            return _desk_collect_response(db, existing)

    booking = db.query(Booking).filter(Booking.booking_id == data.booking_id).first()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    if booking.status not in ("confirmed", "checked_in"):
        raise HTTPException(status_code=409,
                            detail=f"Cannot collect against a '{booking.status}' booking")

    base = round(data.amount, 2)

    # ---- cash fallback: reuse the recorded-cash path unchanged (shift gate + folio + receipt) ----
    if data.method == "cash":
        if not cfg["cash_enabled"]:
            raise HTTPException(status_code=409, detail="Cash collection is disabled")
        rec = record_desk_payment(
            DeskPaymentRecord(booking_id=data.booking_id, amount=base, method="cash",
                              reference=data.reference, client_ref=data.client_ref),
            db=db, user=user)
        rec["collect_method"] = "cash"
        return rec

    fee = _compute_desk_fee(cfg, data.method, base, data.apply_fee)
    charge = round(base + fee, 2)
    guest = booking.guest

    # ---- PhonePe UPI QR (v5q): 0% on UPI, so this is the cheap path when it is selected ----
    # QR only. Links and the website stay on Razorpay — which is why the Razorpay client is now
    # resolved AFTER this branch rather than being a precondition for collecting at all.
    if data.method == "upi_qr" and cfg["gateway"] == "phonepe":
        if not cfg["upi_qr_enabled"]:
            raise HTTPException(status_code=409, detail="UPI QR collection is disabled")
        if not phonepe_client.is_configured():
            raise HTTPException(status_code=503,
                                detail="Online payments are unavailable (PhonePe not configured)")
        result = _desk_collect_phonepe_qr(db, booking, fee, charge, cfg, data, user)
        if result is not None:
            return result
        # PhonePe refused. Fall through to the Razorpay path below, which tries its own QR first
        # and a payment link after that — a 2% collection beats telling a waiting guest "no".

    client = get_razorpay_client()
    if not client:
        raise HTTPException(status_code=503, detail="Online payments are unavailable (Razorpay not configured)")

    # ---- UPI dynamic QR ----
    if data.method == "upi_qr":
        if not cfg["upi_qr_enabled"]:
            raise HTTPException(status_code=409, detail="UPI QR collection is disabled")
        close_by = int((datetime.utcnow() + timedelta(minutes=cfg["qr_expiry_minutes"])).timestamp())
        qr = None
        try:
            qr = client.qrcode.create({
                "type": "upi_qr",
                "name": ((guest.name if guest else "") or "Hotel Bhimas guest")[:40],
                "usage": "single_use",
                "fixed_amount": True,
                "payment_amount": int(round(charge * 100)),
                "description": f"Booking {booking.booking_id} — Hotel Bhimas",
                "close_by": close_by,
                "notes": {"booking_id": str(booking.booking_id), "desk": "reception"},
            })
        except Exception as e:
            # QR Codes may not be enabled on this Razorpay account (the API returns "URL not
            # found"). Don't fail the collection — fall through to a payment link when one is
            # available; only surface an error if links are disabled too.
            logger.error(f"❌ Razorpay QR create failed for booking {booking.booking_id}: {e} "
                         f"— QR Codes may not be enabled on the account; falling back to a payment link",
                         exc_info=True)
            if not cfg["link_enabled"]:
                raise HTTPException(
                    status_code=502,
                    detail="UPI QR is unavailable (enable QR Codes on your Razorpay account), and "
                           "payment links are disabled — cannot collect online.")
        if qr is not None:
            payment = Payment(
                booking_id=booking.booking_id, gateway="razorpay", method="upi",
                collect_method="upi_qr", amount=Decimal(str(charge)),
                convenience_fee_amount=Decimal(str(fee)), currency="INR", status="created",
                client_ref=data.client_ref, collected_by=_resolve_user_id(db, user),
                qr_code_id=qr.get("id"), qr_image_url=qr.get("image_url"))
            db.add(payment)
            db.commit()
            write_audit(db, user, "payment.desk_collect", "payment", payment.payment_id,
                        after={"booking_id": booking.booking_id, "method": "upi_qr",
                               "amount": float(charge), "fee": float(fee), "qr_code_id": payment.qr_code_id},
                        client="desktop", commit=True)
            logger.info(f"🧾 Desk UPI QR ₹{charge} raised for booking {booking.booking_id} (qr {payment.qr_code_id})")
            return _desk_collect_response(db, payment, expires_at=close_by)
        # QR failed but links are enabled — fall through to the payment-link path below.

    # ---- Razorpay payment link ----
    if not cfg["link_enabled"]:
        raise HTTPException(status_code=409, detail="Payment link collection is disabled")
    try:
        plink = client.payment_link.create({
            "amount": int(round(charge * 100)), "currency": "INR",
            "description": f"Booking {booking.booking_id} — Hotel Bhimas",
            "customer": {"name": (guest.name if guest else "") or "",
                         "contact": (guest.phone if guest else "") or "",
                         "email": (guest.email if guest else "") or ""},
            "notify": {"sms": False, "email": False},
            "reminder_enable": False,
            "notes": {"booking_id": str(booking.booking_id), "desk": "reception"},
        })
    except Exception as e:
        logger.error(f"❌ Razorpay payment link create failed for booking {booking.booking_id}: {e}", exc_info=True)
        raise HTTPException(status_code=502, detail="Failed to create the payment link")
    payment = Payment(
        booking_id=booking.booking_id, gateway="razorpay", method="upi",
        collect_method="link", amount=Decimal(str(charge)),
        convenience_fee_amount=Decimal(str(fee)), currency="INR", status="created",
        client_ref=data.client_ref, collected_by=_resolve_user_id(db, user),
        payment_link_id=plink.get("id"))
    db.add(payment)
    db.commit()
    write_audit(db, user, "payment.desk_collect", "payment", payment.payment_id,
                after={"booking_id": booking.booking_id, "method": "link",
                       "amount": float(charge), "fee": float(fee), "payment_link_id": payment.payment_link_id},
                client="desktop", commit=True)
    logger.info(f"🔗 Desk payment link ₹{charge} raised for booking {booking.booking_id} (plink {payment.payment_link_id})")
    return _desk_collect_response(db, payment, short_url=plink.get("short_url"))


@router.get("/desk/config")
def get_desk_config(db: Session = Depends(get_db), user=Depends(require_reception_or_admin)):
    """Desk payment policy + which gateways are actually usable (v5q).

    `*_configured` are derived from ENV, not from the settings rows, so the admin screen can say
    "PhonePe is selected but has no credentials on this server" instead of silently 503-ing the
    receptionist at the moment a guest is waiting."""
    cfg = get_desk_pay_config(db)
    cfg["phonepe_configured"] = phonepe_client.is_configured()
    cfg["razorpay_configured"] = bool(get_razorpay_client())
    return cfg


@router.put("/desk/config", dependencies=[Depends(require_admin)])
def update_desk_config(data: dict, db: Session = Depends(get_db), user=Depends(require_admin)):
    """Change desk payment policy — including which gateway raises UPI QRs — without a redeploy.

    Refuses to select a gateway this server has no credentials for. That check is the whole point
    of the endpoint existing rather than the owner editing app_settings by hand: switching to a
    gateway that cannot authenticate breaks desk collection at the counter, and the error would
    surface hours later to a receptionist rather than now to the person making the change."""
    gateway = data.get(DESK_PAY_GATEWAY_KEY)
    if gateway is not None:
        gateway = str(gateway).strip().lower()
        if gateway not in ("razorpay", "phonepe"):
            raise HTTPException(status_code=400, detail="gateway must be 'razorpay' or 'phonepe'")
        if gateway == "phonepe" and not phonepe_client.is_configured():
            raise HTTPException(status_code=409,
                                detail="PhonePe is not configured on this server (PHONEPE_CLIENT_ID / "
                                       "PHONEPE_CLIENT_SECRET / PHONEPE_CLIENT_VERSION)")
        if gateway == "razorpay" and not get_razorpay_client():
            raise HTTPException(status_code=409, detail="Razorpay is not configured on this server")
        data[DESK_PAY_GATEWAY_KEY] = gateway

    applied = {}
    for key, value in data.items():
        if key in DESK_PAY_EDITABLE_KEYS:
            set_setting(db, key, value, user=user)
            applied[key] = value
    if not applied:
        raise HTTPException(status_code=400, detail="No editable desk-payment settings in the request")
    db.commit()
    write_audit(db, user, "payment.desk_config_update", "app_settings", None, after=applied,
                client="web", commit=True)
    return get_desk_config(db=db, user=user)


@router.post("/desk/link")
def desk_link(data: DeskCollectRequest, db: Session = Depends(get_db),
              user=Depends(require_reception_or_admin)):
    """Create a Razorpay payment link for the exact amount (prompt 19). Thin alias of
    /desk/collect with method='link' so the desktop can call a clear URL; returns short_url."""
    data.method = "link"
    return desk_collect(data, db=db, user=user)


@router.get("/{payment_id}/status")
def payment_status(payment_id: int, db: Session = Depends(get_db),
                   user=Depends(require_reception_or_admin)):
    """Poll a desk-collect payment until it is paid/failed/expired (prompt 19). While still
    'created' it also does a best-effort live Razorpay reconcile as a fallback to the webhook."""
    payment = db.query(Payment).filter(Payment.payment_id == payment_id).first()
    if not payment:
        raise HTTPException(status_code=404, detail="Payment not found")
    if payment.status == "created" and (payment.qr_code_id or payment.payment_link_id
                                        or payment.gateway == "phonepe"):
        _try_live_reconcile(db, payment)
        payment = db.query(Payment).filter(Payment.payment_id == payment_id).first()
    folio = folio_resolver.primary_folio(db, payment.booking_id)
    return {
        "payment_id": payment.payment_id,
        "booking_id": payment.booking_id,
        "collect_method": payment.collect_method,
        "method": payment.method,
        "status": payment.status,          # created | paid | failed | expired
        "amount": float(payment.amount or 0),
        "fee": float(payment.convenience_fee_amount or 0),
        "total_paid": total_paid(db, payment.booking_id),
        "folio_id": folio.id if folio else None,
        "folio_balance": float(folio.balance or 0) if folio else None,
    }


@router.get("/{payment_id}/qr.png")
def payment_qr_png(payment_id: int, db: Session = Depends(get_db),
                   user=Depends(require_reception_or_admin)):
    """Serve the QR image bytes for a UPI-QR desk collection (prompt 19).

    Two sources, one URL, so the desk never learns which gateway raised the charge:
      * PhonePe (v5q) hands back a `upi://pay?...` intent, which we render here with segno — the
        same library the 2FA enrolment and guest-portal QRs already use. Local render means no
        third-party fetch while a guest waits at the counter.
      * Razorpay hosts a PNG, which we proxy so the desktop can reuse its authed byte-download
        channel (no direct CDN hit from the desk).
    """
    payment = db.query(Payment).filter(Payment.payment_id == payment_id).first()
    if not payment:
        raise HTTPException(status_code=404, detail="Payment not found")
    if payment.upi_intent:
        import io as _io
        import segno
        buf = _io.BytesIO()
        segno.make(payment.upi_intent, error="m").save(buf, kind="png", scale=8, border=3)
        return Response(content=buf.getvalue(), media_type="image/png")
    if not payment.qr_image_url:
        raise HTTPException(status_code=404, detail="No QR image for this payment")
    try:
        import requests
        r = requests.get(payment.qr_image_url, timeout=10)
        r.raise_for_status()
        content = r.content
        ctype = r.headers.get("Content-Type", "image/png")
    except Exception as e:
        logger.error(f"❌ QR image fetch failed for payment {payment_id}: {e}", exc_info=True)
        raise HTTPException(status_code=502, detail="Failed to fetch the QR image")
    return Response(content=content, media_type=ctype)


@router.post("/{payment_id}/send-link")
def send_payment_link(payment_id: int, db: Session = Depends(get_db),
                      user=Depends(require_reception_or_admin)):
    """WhatsApp the Razorpay payment link to the guest (prompt 19 + 15). Best-effort/stub-off
    when WhatsApp env is unset (a message row is still logged). Idempotent on the payment."""
    payment = db.query(Payment).filter(Payment.payment_id == payment_id).first()
    if not payment:
        raise HTTPException(status_code=404, detail="Payment not found")
    if payment.collect_method != "link" or not payment.payment_link_id:
        raise HTTPException(status_code=409, detail="This payment is not a payment link")
    booking = db.query(Booking).filter(Booking.booking_id == payment.booking_id).first()
    guest = booking.guest if booking else None
    if not guest or not guest.phone:
        raise HTTPException(status_code=400, detail="The guest has no phone number on file")
    short_url = None
    try:
        client = get_razorpay_client()
        if client:
            pl = client.payment_link.fetch(payment.payment_link_id)
            short_url = pl.get("short_url")
    except Exception as e:
        logger.warning(f"payment link fetch failed for send-link {payment_id}: {e}")
    if not short_url:
        raise HTTPException(status_code=502, detail="Could not fetch the payment link URL")
    try:
        from utils import whatsapp_service
        whatsapp_service.send_template(
            db, guest.phone, "payment_link",
            {"guest_name": guest.name, "amount": f"{float(payment.amount):.2f}", "link": short_url},
            guest_id=guest.guest_id, booking_id=booking.booking_id,
            client_ref=f"paylink:{payment.payment_id}")
    except Exception as e:
        logger.warning(f"payment link WhatsApp send failed for {payment_id}: {e}")
        raise HTTPException(status_code=502, detail="Failed to send the WhatsApp message")
    return {"sent": True, "short_url": short_url, "phone": guest.phone}


# ------------------------------------------------------------------ refunds

@router.post("/refund")
def refund_payment(data: PaymentRefundRequest, db: Session = Depends(get_db),
                   user=Depends(require_refund_permission)):
    """Refund a recorded payment (prompt 08). Razorpay originals go through the
    existing gateway refund; desk originals are recorded as a desk payout
    (mode cash|upi|bank). Posts a POSITIVE 'payment' line on the open folio.
    Online-only from the desktop (no offline outbox)."""
    payment = db.query(Payment).filter(Payment.payment_id == data.payment_id).first()
    if not payment:
        raise HTTPException(status_code=404, detail="Payment not found")
    if payment.status != "paid":
        raise HTTPException(status_code=409,
                            detail=f"Cannot refund a payment with status '{payment.status}'")
    if payment.refund_status and payment.refund_status != "failed":
        raise HTTPException(status_code=409, detail="Payment already refunded")
    amount = round(data.amount, 2)
    if amount > float(payment.amount):
        raise HTTPException(status_code=400, detail="Refund exceeds payment amount")

    # Owner-approval OTP (prompt 11): opt-in, admin-editable in Settings (FE-12). Consumed here
    # so the code is only spent if the refund itself commits. 403 if missing/invalid/expired.
    if app_settings.get_fraud_config(db)["refund_requires_owner_otp"]:
        consume_otp(db, data.owner_otp_id, data.owner_otp_code,
                    ("refund", "bank_refund") if payment.method == "bank" else "refund", user)
    elif (user or {}).get("role") != "admin" and _bank_payments(db, payment.booking_id):
        # v7j: even with the general refund code switched off, a bank-paid booking needs one
        consume_otp_for_booking(db, data.owner_otp_id, data.owner_otp_code, "bank_refund",
                                payment.booking_id, user,
                                missing_detail="this guest paid by BANK transfer - a refund needs the owner's approval code")

    folio = folio_resolver.primary_folio(db, payment.booking_id)
    # Backlog v2 TBC-1: post the credit line to the folio even once the folio is
    # SETTLED. The common refund happens after checkout, and the old open-folio
    # guard meant those refunds never touched the folio at all — the ledger and the
    # folio disagreed forever. The folio is append-only in spirit, and the invoice's
    # GST snapshot stays frozen, so a late credit line is safe: `_invoice_payload`
    # lists anything posted after the invoice under its own heading.
    post_to_folio = bool(folio)

    if payment.gateway in ("razorpay", "phonepe"):
        # Gateway path: the helper validates again, calls whichever gateway took the money,
        # sets refund_* and COMMITS.
        ok, refund_id, message = process_gateway_refund(db, payment.payment_id, amount, data.reason)
        if not ok:
            raise HTTPException(status_code=502, detail=message)
        payment.refunded_at = clock.now_utc()                 # v6m.12
        payment.refunded_by = _resolve_user_id(db, user)
    else:
        # Desk path: record the payout (no gateway). All in one transaction below.
        refund_id = f"DESK-{uuid.uuid4().hex[:8].upper()}"
        payment.refund_id = refund_id
        payment.refund_amount = Decimal(str(amount))
        payment.refund_status = "completed"
        payment.refund_reason = data.reason
        payment.refund_mode = data.mode
        payment.refund_reference = data.reference
        payment.refunded_at = clock.now_utc()                 # v6m.12
        payment.refunded_by = _resolve_user_id(db, user)
        # Link the refund to the open shift whatever the mode (v3 item 6), so a shift's
        # money-out is reportable by mode. The DRAWER maths in cash_shift._compute_totals
        # still counts only refund_mode == "cash", so expected_cash is unchanged.
        shift = _open_shift(db)
        payment.refund_shift_id = shift.id if shift else None

    folio_posting_failed = False
    try:
        if post_to_folio:
            # v6e: the refund comes off the bills the payment went on, pro-rata, using the
            # allocations recorded when it was taken. Refunding a family's separate bills by
            # guesswork would credit the wrong person, and nobody would notice until they did.
            for _f, _part in payment_split.refund_targets(db, payment, amount):
                db.add(FolioCharge(
                    folio_id=_f.id,
                    type="payment",
                    description=f"Refund — {data.reason} ({refund_id})",
                    qty=1,
                    unit_price=_part,
                    amount=_part,
                    gst_percent=0,
                    posted_by=_resolve_user_id(db, user),
                    booking_item_id=_f.booking_item_id,
                    payment_id=payment.payment_id,   # v7e
                ))
                _folio_recompute(db, _f)
        db.commit()
        write_audit(db, user, "payment.refund", "payment", payment.payment_id,
                    before={"refund_status": None},
                    after={"booking_id": payment.booking_id, "refund_id": refund_id,
                           "refund_amount": amount, "refund_status": payment.refund_status,
                           "reason": data.reason, "mode": data.mode if payment.gateway != "razorpay" else None,
                           "reference": data.reference, "gateway": payment.gateway,
                           "refund_shift_id": payment.refund_shift_id},
                    client="desktop", commit=True)
    except Exception as e:
        db.rollback()
        if payment.gateway in ("razorpay", "phonepe"):
            # Money already moved at the gateway (helper committed) — don't 500 and
            # mislead the operator; surface the bookkeeping failure instead.
            logger.critical(f"❌ Refund folio/audit posting failed AFTER gateway refund "
                            f"(payment {payment.payment_id}, refund {refund_id}): {e}", exc_info=True)
            folio_posting_failed = True
        else:
            logger.error(f"❌ Desk refund failed for payment {payment.payment_id}: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail="Failed to record refund")

    db.expire_all()
    payment = db.query(Payment).filter(Payment.payment_id == data.payment_id).first()
    folio = folio_resolver.primary_folio(db, payment.booking_id)
    logger.info(f"✅ Refund ₹{amount} recorded for payment {payment.payment_id} "
                f"(booking {payment.booking_id}, {refund_id})")
    return {
        "payment_id": payment.payment_id,
        "booking_id": payment.booking_id,
        "refund_id": refund_id,
        "refund_amount": float(payment.refund_amount or amount),
        "refund_status": payment.refund_status,
        "gateway": payment.gateway,
        "folio_posting_failed": folio_posting_failed,
        "total_paid": total_paid(db, payment.booking_id),
        "folio_id": folio.id if folio else None,
        "folio_balance": float(folio.balance or 0) if folio else None,
    }


@router.post("/return-excess")
def return_excess(data: ExcessReturnRequest, db: Session = Depends(get_db),
                  user=Depends(require_excess_return_permission)):
    """Return an overpaid advance/deposit (prompt 08b). The amount is computed
    server-side (= the open folio's credit balance) and auto-allocated across the
    booking's refundable DESK payments newest-first, stamping the normal refund_*
    fields on each. Posts ONE positive 'payment' folio line so the balance lands
    on 0 and the standard checkout gate passes. Gateway (Razorpay) credits are
    deliberately not auto-returned — use POST /payments/refund per payment."""
    booking = db.query(Booking).filter(Booking.booking_id == data.booking_id).first()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    # v6e: "excess" is judged over the WHOLE stay. With a bill per room, one room can be in
    # credit while another still owes, and returning cash on the first while the second is unpaid
    # would hand back money the hotel is still owed.
    _folios = folio_resolver.folios_for_booking(db, data.booking_id)
    # v8z.11: ...except when a room with its OWN bill is leaving. The checkout asks that room to return
    # its own excess, and this refused because the rooms staying still owe - the room could not leave.
    if data.room_ids and folio_resolver.is_per_room(booking):
        _items = {i.booking_item_id for i in booking.booking_items if i.room_id in set(data.room_ids)}
        _folios = [f for f in _folios if f.booking_item_id in _items and f.status == "open"]
    folio = next((f for f in _folios if f.status == "open"), None)
    if not folio:
        raise HTTPException(status_code=409, detail="No open folio for this booking")

    balance = round(sum(float(f.balance or 0) for f in _folios), 2)
    excess = round(-balance, 2)
    if excess <= 0:
        raise HTTPException(status_code=409,
                            detail=f"No excess to return — folio balance is ₹{balance:,.2f}")

    # v6h: WHICH BILL the money comes off. Until now the whole return was posted to `folio`
    # alone - the oldest open one - while the excess was measured across every bill on the stay.
    # On a per-room stay that moved one room's credit onto another room's bill: the owner's
    # booking #38 read `room 5: +1,050.00` and `room 10: -1,050.00` afterwards, which is the same
    # money counted twice and the reason the folio screen was unreadable. Repay each bill the
    # credit it is actually holding, pro-rata, so every one of them lands on zero.
    _in_credit = [(f, round(-float(f.balance or 0), 2)) for f in _folios
                  if float(f.balance or 0) < 0]
    _credit_total = round(sum(c for _f, c in _in_credit), 2)
    if _credit_total <= 0:
        raise HTTPException(status_code=409,
                            detail=f"No excess to return - folio balance is {RS}{balance:,.2f}")
    _postings, _run = [], 0.0
    for _n, (_f, _c) in enumerate(_in_credit):
        _part = (round(excess - _run, 2) if _n == len(_in_credit) - 1
                 else round(excess * _c / _credit_total, 2))
        _run = round(_run + _part, 2)
        if _part:
            _postings.append((_f, _part))

    # Plan the allocation first (no side effects until it fully covers the excess).
    #
    # v8z.11 (prod #602): a payment that had Rs 1 returned was skipped for good, so the Rs 2,740 still due
    # back on the stay's only payment could not be returned at all. A second return adds to the first when
    # it is the same kind: a payment holds ONE refund (mode, shift, time), so cash must be in the same
    # open shift - the drawer counts it there - and upi / bank the same mode on the same day.
    _now_shift = _open_shift(db) if data.mode == "cash" else None

    def _already(p) -> float:
        return float(p.refund_amount or 0) if p.refund_status == "completed" else 0.0

    def _can_add(p) -> bool:
        if p.refund_status in (None, "failed"):
            return True
        if p.refund_status != "completed" or (p.refund_mode or "") != data.mode:
            return False
        if data.mode == "cash":
            return p.refund_shift_id == (_now_shift.id if _now_shift else None)
        return bool(p.refunded_at) and clock.business_date_of(p.refunded_at) == clock.business_today()

    _desk_paid = (db.query(Payment)
                  .filter(Payment.booking_id == data.booking_id,
                          Payment.gateway == "desk",
                          Payment.status == "paid")
                  .order_by(Payment.created_at.desc(), Payment.payment_id.desc())
                  .all())
    # untouched payments first, so a second return is only used when it is needed
    candidates = sorted((p for p in _desk_paid if _can_add(p)), key=lambda p: _already(p) > 0)
    allocations = []
    remaining = excess
    for p in candidates:
        if remaining <= 0:
            break
        take = round(min(remaining, float(p.amount or 0) - _already(p)), 2)
        if take <= 0:
            continue
        allocations.append((p, take))
        remaining = round(remaining - take, 2)
    if remaining > 0:
        if any(p not in candidates for p in _desk_paid):
            raise HTTPException(
                status_code=409,
                detail=f"₹{excess:,.2f} is due back, but this stay's payment already had a refund in another "
                       f"shift or another mode, so a second one cannot be added to it. Return it the same way as "
                       f"the first refund, or ask an admin to check the guest out with an override")
        raise HTTPException(
            status_code=409,
            detail=f"Excess ₹{excess:,.2f} exceeds refundable desk payments — "
                   f"refund the online payment via Refund (admin) instead")

    # v7j (owner): "room rent is 4000, they say the guest paid 5000 via bank but the guest paid only
    # 4000, and they refund 1000 cash - 1000 is lost". A bank transfer is the one payment the desk
    # cannot see arrive, so handing money back on a booking that has one needs the owner's code.
    _approval = None
    if (user or {}).get("role") != "admin" and _bank_payments(db, data.booking_id):
        _approval = consume_otp_for_booking(
            db, data.otp_id, data.otp_code, "bank_refund", data.booking_id, user,
            missing_detail=f"this guest paid by BANK transfer - returning Rs {excess:,.2f} needs the "
                           f"owner's approval code (the owner checks the bank statement first)")

    try:
        shift = _open_shift(db) if data.mode == "cash" else None
        alloc_out = []
        for p, take in allocations:
            _before = _already(p)                             # v8z.11: 0, or what was returned earlier
            if not _before:
                p.refund_id = f"DESK-{uuid.uuid4().hex[:8].upper()}"
            p.refund_amount = Decimal(str(round(_before + take, 2)))
            p.refund_status = "completed"
            p.refund_reason = "Excess deposit return"
            p.refund_mode = data.mode
            p.refund_reference = data.reference
            p.refunded_at = clock.now_utc()                   # v6m.12
            p.refunded_by = _resolve_user_id(db, user)
            if data.mode == "cash":
                p.refund_shift_id = shift.id if shift else None
            alloc_out.append({"payment_id": p.payment_id, "amount": take, "refund_id": p.refund_id})

        _returned = []
        # v7e: name the refund voucher(s) on the line; link it when one payment was refunded
        _rf_ids = [a["payment_id"] for a in alloc_out]
        _rf_label = ", ".join(f"RFND-{i}" for i in _rf_ids)
        for _f, _part in _postings:
            db.add(FolioCharge(
                folio_id=_f.id,
                type="payment",
                payment_id=(_rf_ids[0] if len(_rf_ids) == 1 else None),
                description=f"Deposit return — {data.mode}" + (f" ({_rf_label})" if _rf_label else ""),
                qty=1,
                unit_price=_part,
                amount=_part,
                gst_percent=0,
                posted_by=_resolve_user_id(db, user),
            ))
            _folio_recompute(db, _f)
            _returned.append({"folio_id": _f.id, "amount": _part})
        db.commit()
        write_audit(db, user, "payment.return_excess", "booking", booking.booking_id,
                    after={"excess": excess, "mode": data.mode, "reference": data.reference,
                           "allocations": alloc_out, "returned_to": _returned},
                    client="desktop", commit=True)
    except Exception as e:
        db.rollback()
        logger.error(f"❌ Excess return failed for booking {data.booking_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to record the excess return")

    logger.info(f"✅ Excess ₹{excess} returned ({data.mode}) for booking {booking.booking_id} "
                f"across {len(alloc_out)} payment(s)")
    return {
        "booking_id": booking.booking_id,
        "returned": excess,
        "mode": data.mode,
        "allocations": alloc_out,
        # v6h: which BILLS were repaid, so the desk can say so per room instead of showing one
        # room in credit and another in debit for the same money.
        "returned_to": _returned,
        "folio_id": folio.id,
        "folio_balance": float(folio.balance or 0),
        "total_paid": total_paid(db, booking.booking_id),
    }


# ------------------------------------------------------- history & receipts

@router.get("/by-booking/{booking_id}")
def payments_by_booking(booking_id: int, db: Session = Depends(get_db),
                        user=Depends(require_reception_or_admin)):
    """Payment history for a booking (desk 'Payments' overlay). Includes all
    statuses (created/failed rows shown for context) plus refund details."""
    booking = db.query(Booking).filter(Booking.booking_id == booking_id).first()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")

    payments = (db.query(Payment).filter(Payment.booking_id == booking_id)
                .order_by(Payment.created_at.desc()).all())
    total_refunded = round(sum(
        float(p.refund_amount or 0) for p in payments if p.refund_status == "completed"), 2)
    return {
        "booking_id": booking_id,
        "total_paid": total_paid(db, booking_id),
        "total_refunded": total_refunded,
        "payments": [{
            "payment_id": p.payment_id,
            "gateway": p.gateway,
            "method": p.method,
            "amount": float(p.amount or 0),
            "status": p.status,
            "reference": p.payment_id_gateway,
            "created_at": clock.to_local(p.created_at).isoformat() if p.created_at else None,
            "shift_id": p.shift_id,
            "collected_by": p.collected_by,
            "refund_id": p.refund_id,
            "refund_amount": float(p.refund_amount) if p.refund_amount is not None else None,
            "refund_status": p.refund_status,
            "refund_reason": p.refund_reason,
            "refund_mode": p.refund_mode,
            "receipt_available": p.status == "paid",
        } for p in payments],
    }


def booking_pdf_payload(booking) -> dict:
    """The dict generate_booking_pdf() expects. Lifted out of the online-payment flow so the DESK
    booking path (routers/reception.py) can attach the same confirmation PDF to its WhatsApp
    message. Read eagerly -- the online flow builds this before its session closes."""
    return {
        "booking_id": booking.booking_id,
        "guest_name": booking.display_guest_name,
        "guest_email": booking.guest.email,
        "guest_phone": booking.guest.phone,
        "check_in": booking.check_in,
        "check_in_time": str(booking.check_in_time) if booking.check_in_time else None,
        "check_out": booking.check_out,
        "status": booking.status,
        "base_amount": float(booking.base_amount or 0),
        "gst_amount": float(booking.gst_amount or 0),
        "discount_amount": float(booking.discount_amount or 0),
        "total_amount": float(booking.total_amount or 0),
        "convenience_fee": float(booking.convenience_fee or 0),
        "convenience_gst": float(booking.convenience_gst or 0),
        "grand_total": float(booking.grand_total or 0),
        # v6m.13 (owner, item 6): the source on every document
        "source_label": _src_label(object_session(booking), booking),
        "booking_items": [
            {
                "room_type_name": item.room_type.name,
                "room_type_id": item.room_type.room_type_id,
                "quantity": item.quantity,
                "base_amount": float(item.base_amount or 0),
                "gst_amount": float(item.gst_amount or 0),
                "total_amount": float(item.total_amount or 0),
                "price_per_night": float(item.room_type.price_per_night or 0)
            }
            for item in booking.booking_items
        ],
    }


def receipt_payload(db, payment, kind="payment") -> dict:
    """The dict generate_payment_receipt_pdf() expects. Shared by the receipt endpoint and the
    WhatsApp receipt send, so the PDF the guest gets is byte-identical to the desk's."""
    booking = db.query(Booking).filter(Booking.booking_id == payment.booking_id).first()
    guest = booking.guest if booking else None
    collector = (db.query(User).filter(User.user_id == payment.collected_by).first()
                 if payment.collected_by else None)
    refunder = (db.query(User).filter(User.user_id == payment.refunded_by).first()
                if getattr(payment, "refunded_by", None) else None)
    return {
        "kind": kind,
        "payment_id": payment.payment_id,
        "receipt_no": (f"RCPT-{payment.payment_id}" if kind == "payment"
                       else f"RFND-{payment.payment_id}"),
        "booking_id": payment.booking_id,
        "guest_name": guest.name if guest else "\u2014",
        "guest_phone": guest.phone if guest else None,
        # v6m.12: created_at is stored UTC (Postgres now()); the receipt printed it raw, 5 h 30 min
        # behind the time the guest actually paid.
        "date": clock.to_local(payment.created_at),
        "refunded_at": clock.to_local(getattr(payment, "refunded_at", None)),
        "refunded_by_name": (refunder.full_name or refunder.username) if refunder else None,
        "amount": float(payment.amount or 0),
        "method": payment.method or payment.gateway,
        "reference": payment.payment_id_gateway,
        "gateway": payment.gateway,
        "collected_by_name": (collector.full_name or collector.username) if collector else None,
        "refund_id": payment.refund_id,
        "refund_amount": float(payment.refund_amount) if payment.refund_amount is not None else None,
        "refund_reason": payment.refund_reason,
        "refund_mode": payment.refund_mode,
        "refund_reference": payment.refund_reference,
        # v6m.13 (owner, item 6): where the stay came from, from the booking itself
        "source": _src_label(db, booking),
        # v7m (owner): the room(s) the money was for
        "rooms": payment_rooms_label(db, payment),
        # v7t (owner): "with guest details etc" - the stay, and whether the booking was cancelled
        "guest_email": guest.email if guest else None,
        "stay": (f"{booking.check_in:%d-%m-%Y} to {booking.check_out:%d-%m-%Y}"
                 if booking and booking.check_in and booking.check_out else None),
        "cancelled_at": (clock.to_local(booking.admin_cancelled_at or booking.cancelled_at)
                         if booking and booking.status in ("cancelled", "admin_cancelled")
                         and (booking.admin_cancelled_at or booking.cancelled_at) else None),
        "booking_status": booking.status if booking else None,
        # v7t (owner): a website payment is the guest's ADVANCE, receipted on the day it was paid
        "website_advance": (payment.gateway or "") in ("razorpay", "phonepe") and not payment.collected_by
                           and not getattr(payment, "collect_method", None),
    }


def _src_label(db, booking):
    from utils.booking_source import source_label
    return source_label(db, booking)


@router.get("/booking/{booking_id}/prepaid-receipt")
def get_prepaid_receipt(booking_id: int, db: Session = Depends(get_db),
                        user=Depends(require_reception_or_admin)):
    """v6m.13: the booking's prepaid receipt (OTA / agent / website), or null when none was issued."""
    from models import PrepaidReceipt
    from services.prepaid_receipts import prepaid_receipt_summary
    pr = db.query(PrepaidReceipt).filter(PrepaidReceipt.booking_id == booking_id).first()
    return {"booking_id": booking_id, "prepaid_receipt": prepaid_receipt_summary(pr)}


@router.get("/prepaid-receipt/{receipt_id}/pdf")
def prepaid_receipt_pdf(receipt_id: int, db: Session = Depends(get_db),
                        user=Depends(require_staff_or_accountant)):        # v8a: + accountant
    """v6m.13: the PRE-<id> receipt as a PDF."""
    from models import PrepaidReceipt
    from services.prepaid_receipts import prepaid_receipt_payload
    pr = db.query(PrepaidReceipt).filter(PrepaidReceipt.id == receipt_id).first()
    if not pr:
        raise HTTPException(status_code=404, detail="Prepaid receipt not found")
    try:
        pdf_path = generate_payment_receipt_pdf(prepaid_receipt_payload(db, pr))
    except Exception as e:
        logger.error(f"Prepaid receipt PDF {receipt_id} failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to generate receipt PDF")
    return FileResponse(pdf_path, media_type="application/pdf", filename=f"prepaid-receipt-PRE-{receipt_id}.pdf")


@router.get("/{payment_id}/receipt/pdf")
def payment_receipt_pdf(payment_id: int, kind: str = "payment", db: Session = Depends(get_db),
                        user=Depends(require_staff_or_accountant)):        # v8a: + accountant
    """Receipt PDF for a payment (kind=payment) or refund voucher (kind=refund).
    Regenerated on demand into the temp dir, same as the folio invoice PDF."""
    if kind not in ("payment", "refund"):
        raise HTTPException(status_code=400, detail="kind must be 'payment' or 'refund'")
    payment = db.query(Payment).filter(Payment.payment_id == payment_id).first()
    if not payment:
        raise HTTPException(status_code=404, detail="Payment not found")
    if payment.status != "paid":
        raise HTTPException(status_code=400, detail="No receipt for an unpaid payment")
    if kind == "refund" and payment.refund_status != "completed":
        raise HTTPException(status_code=400, detail="Payment has no completed refund")

    receipt_data = receipt_payload(db, payment, kind)
    try:
        pdf_path = generate_payment_receipt_pdf(receipt_data)
    except Exception as e:
        logger.error(f"❌ Receipt PDF generation failed for payment {payment_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to generate receipt PDF")
    filename = f"{'receipt' if kind == 'payment' else 'refund-voucher'}-{payment_id}.pdf"
    return FileResponse(pdf_path, media_type="application/pdf", filename=filename)