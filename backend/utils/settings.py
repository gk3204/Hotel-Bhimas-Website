"""Generic runtime-editable settings store (prompt 12).

The codebase's config idiom is env vars read at call time (see fraud_detection.get_config).
That works for values only the operator changes at deploy time, but some settings must be
changeable by an admin *without a redeploy* — starting with the cash-shift cycle and the
variance-alert threshold (prompt 12). Those live in the `app_settings` table (key -> text value)
and are read/written through the small typed helpers here.

Values are stored as text and typed by the accessor. Defaults are returned when a key is absent
(the migration seeds the cash keys, but the getters are defensive so a fresh DB still works).
This also unblocks prompt 11's deferred "live-editable thresholds" follow-up — future prompts can
migrate more env flags here.
"""
import json
import logging
import os
import re
from datetime import datetime

from models import AppSetting
from utils.audit import _resolve_user_id

logger = logging.getLogger(__name__)

# Cash-shift config keys + defaults (mirrored by the seed in migration 010).
CASH_CYCLE_KEY = "cash_cycle"
CASH_VARIANCE_THRESHOLD_KEY = "cash_variance_threshold"
CASH_VARIANCE_ALERT_KEY = "cash_variance_alert_enabled"

# Housekeeping config keys + defaults (prompt 13; seeded in migration 011).
HK_AUTO_INSPECT_KEY = "housekeeping_auto_inspect"

# Customer CRM config keys + defaults (prompt 14; seeded in migration 012).
LOYALTY_ENABLED_KEY = "loyalty_enabled"                     # master on/off for the loyalty programme
LOYALTY_POINTS_PER_RUPEE_KEY = "loyalty_points_per_rupee"   # points earned per ₹1 of stay spend
LOYALTY_RUPEE_PER_POINT_KEY = "loyalty_rupee_per_point"     # ₹ value of 1 point on redemption
BLACKLIST_ENFORCEMENT_KEY = "blacklist_enforcement"         # warn | block
# v6i: durations are stored in MINUTES. Minutes can express an hour; hours could not express
# ten minutes, and several of these were whole-hour integers so a half hour was not merely
# awkward to type but unrepresentable. `fraud_cleaning_min_minutes` was already in minutes for
# exactly that reason; this brings the rest into line so the settings screen has ONE unit.
# ⚠️ `fraud_allowed_issue_hours` (a clock RANGE) and `wa_daily_digest_hour` (an hour OF THE DAY)
# are NOT durations and keep their names. Migration 051 renames the keys and x60s the values.
CRM_LINK_TTL_MINUTES_KEY = "crm_registration_link_ttl_minutes"

# WhatsApp automation config keys + defaults (prompt 15; seeded in migration 013).
# Message-provider SECRETS live in ENV (WHATSAPP_*), not here — these are the admin-editable
# business toggles: which automations are on, their timing, the owner recipient, review link.
WA_CHECKOUT_REMINDER_KEY = "wa_checkout_reminder_enabled"
WA_CHECKOUT_LEAD_MINUTES_KEY = "wa_checkout_reminder_lead_minutes"
WA_OVERSTAY_KEY = "wa_overstay_enabled"
WA_CONFIRMATION_KEY = "wa_confirmation_enabled"
WA_RECEIPT_KEY = "wa_receipt_enabled"
WA_ROOM_READY_KEY = "wa_room_ready_enabled"
WA_PORTAL_LINK_KEY = "wa_portal_link_enabled"
WA_REVIEW_KEY = "wa_review_enabled"
WA_REVIEW_DELAY_MINUTES_KEY = "wa_review_delay_minutes"
WA_OWNER_ALERTS_KEY = "wa_owner_alerts_enabled"
WA_OWNER_NUMBER_KEY = "owner_whatsapp"
# Owner's email — the fallback when WhatsApp is unavailable (backlog v2 FE-11). There is
# no email column on User anywhere in the schema, so this setting is the only source.
OWNER_EMAIL_KEY = "owner_email"
WA_REVIEW_URL_KEY = "wa_google_review_url"
WA_JOB_INTERVAL_KEY = "wa_job_interval_minutes"
WA_DIGEST_HOUR_KEY = "wa_daily_digest_hour"
WA_WEEKLY_DIGEST_KEY = "wa_weekly_digest_enabled"
WA_WEEKLY_WEEKDAY_KEY = "wa_weekly_digest_weekday"   # 0=Mon … 6=Sun

# Reports / night-audit config keys + defaults (prompt 16; seeded in migration 014).
# `business_date` is the PMS's rolling business day (advanced by the night audit);
# empty until the first day-close runs, then set to that date's ISO string.
BUSINESS_DATE_KEY = "business_date"
NIGHT_AUDIT_HOUR_KEY = "night_audit_hour"        # IST hour (0-23) the day-close runs
NIGHT_AUDIT_ENABLED_KEY = "night_audit_enabled"  # master toggle for the scheduled routine
# v5d-C: end-of-day accounting email + 6-hourly owner-WhatsApp operational summary
ACCOUNTING_EMAIL_KEY = "accounting_email"        # comma-separated recipients for the EOD report email
EOD_EMAIL_ENABLED_KEY = "eod_email_enabled"      # send the selected reports by email at day-close
EOD_REPORT_KEYS_KEY = "eod_report_keys"          # comma list of report keys to email (see reports.EOD_REPORT_CHOICES)
OPS_SUMMARY_ENABLED_KEY = "ops_summary_enabled"  # 6-hourly owner-WhatsApp operational summary

# India compliance / Tally / e-invoicing / 2FA config keys + defaults (prompt 18; seeded in migration 016).
# The e-invoicing SECRETS live in ENV (GST_EINVOICE_*), not here — these are admin-editable business values.
POLICE_STATION_NAME_KEY = "police_station_name"
POLICE_STATION_CODE_KEY = "police_station_code"
FRRO_OFFICE_KEY = "frro_office"
HOTEL_REGISTRATION_NO_KEY = "hotel_registration_no"
TALLY_COMPANY_KEY = "tally_company_name"
TALLY_SALES_LEDGER_KEY = "tally_sales_ledger"
TALLY_CGST_LEDGER_KEY = "tally_cgst_ledger"
TALLY_SGST_LEDGER_KEY = "tally_sgst_ledger"
TALLY_CASH_LEDGER_KEY = "tally_cash_ledger"
TALLY_BANK_LEDGER_KEY = "tally_bank_ledger"
TALLY_DEBTORS_LEDGER_KEY = "tally_debtors_ledger"
ADMIN_2FA_REQUIRED_KEY = "admin_2fa_required"          # if true, admins are nudged to enrol TOTP
ADMIN_IDLE_LOGOUT_MIN_KEY = "admin_idle_logout_minutes"  # client-side idle auto-logout window

# Integrated desk-payment config keys + defaults (prompt 19; seeded in migration 017).
# Which desk collection methods are offered + the per-method convenience-fee policy. The
# Razorpay SECRETS (RAZORPAY_KEY_ID/SECRET, RAZORPAY_WEBHOOK_SECRET) live in ENV, not here.
DESK_PAY_UPI_QR_ENABLED_KEY = "desk_pay_upi_qr_enabled"
DESK_PAY_LINK_ENABLED_KEY = "desk_pay_link_enabled"
DESK_PAY_CASH_ENABLED_KEY = "desk_pay_cash_enabled"
DESK_PAY_FEE_CARD_PERCENT_KEY = "desk_pay_fee_card_percent"   # % MDR passed to guest on card
DESK_PAY_FEE_GST_PERCENT_KEY = "desk_pay_fee_gst_percent"     # GST charged on the convenience fee
DESK_PAY_FEE_ON_CARD_KEY = "desk_pay_fee_on_card"
DESK_PAY_FEE_ON_UPI_KEY = "desk_pay_fee_on_upi"
DESK_PAY_FEE_ON_LINK_KEY = "desk_pay_fee_on_link"
DESK_PAY_QR_EXPIRY_MIN_KEY = "desk_pay_qr_expiry_minutes"     # dynamic-QR lifetime before it expires
DESK_PAY_VPA_ENABLED_KEY = "desk_pay_vpa_enabled"             # own-bank UPI VPA (0%) mode — DEFERRED, off
# v5q: which gateway raises a desk UPI QR. "razorpay" (2% + GST) or "phonepe" (0% on UPI).
# Desk payment LINKS and the website stay on Razorpay whatever this says — see services/phonepe_client.
# A DB setting rather than env alone so the owner can switch back mid-shift without a redeploy.
DESK_PAY_GATEWAY_KEY = "desk_pay_gateway"

# OTA auto-confirm policy (v5r; seeded in migration 046). The owner asked for the choice between
# confirming vouchers automatically and by hand, separately for single- and multi-room bookings.
OTA_AUTO_CONFIRM_MODE_KEY = "ota_auto_confirm_mode"              # off | single_only | all
OTA_AUTO_CONFIRM_VARIANCE_KEY = "ota_auto_confirm_max_variance_percent"

# P1 Go-MMT payment tracking (owner, 4-5 Nov). Read by services/ota_payments.py only.
OTA_PAYMENT_ACCOUNTS_KEY = "ota_payment_accounts"            # JSON {"HTLDOM014889": "this", ...: "ignore"}
OTA_PAYMENT_HOTEL_NAME_KEY = "ota_payment_hotel_name"        # every payment row must name this hotel
OTA_PAYMENT_BANK_ACCOUNT_KEY = "ota_payment_bank_account"    # the account Go-MMT must pay into
OTA_PAYMENT_OVERDUE_DAYS_KEY = "ota_payment_overdue_days"    # unpaid N days after checkout = overdue
OTA_PAYMENT_TOLERANCE_KEY = "ota_payment_tolerance"          # ₹ per booking (Go-MMT rounds to the rupee)
OTA_PAYMENT_TRACKING_START_KEY = "ota_payment_tracking_start"  # YYYY-MM-DD; blank = first OTA stay in the PMS
# Comma list of the hotel's own addresses allowed to send Go-MMT payment mails in as Gmail "Forward as
# attachment" (the history backfill). Blank = attachments are never read - anyone can send a mail.
OTA_PAYMENT_FORWARDERS_KEY = "ota_payment_forwarders"
# P2a Yatra: the hotel's Yatra vendor ID as printed on Yatra's YES Bank payment advice (owner's samples:
# 58270). An advice naming any other vendor is not this hotel's money and is never stored.
OTA_PAYMENT_YATRA_VENDOR_KEY = "ota_payment_yatra_vendor_id"

# Front-desk policy (v5n; seeded in migration 045). How much KYC the desk must capture before a
# check-in can complete, and the date from which an unarrived booking becomes an automatic no-show.
CHECKIN_ID_SCOPE_KEY = "checkin_id_scope"              # lead | per_room | all_adults
CHECKIN_SCANS_REQUIRED_KEY = "checkin_scans_required"
# v6m: WHOSE ID must be scanned, separately from whose ID must be shown (owner: details for every
# room, scans for the lead only). "all" = everyone who must show an ID (the old behaviour).
CHECKIN_SCANS_SCOPE_KEY = "checkin_scans_scope"
# v6x: how long a room-VIEWING card (showing a vacant room to a prospective guest) opens the door.
VIEWING_CARD_MINUTES_KEY = "viewing_card_minutes"
VIEWING_CARD_MINUTES_DEFAULT = 15
SCANS_SCOPES = ("all", "lead")
# v6f: a travel agent arriving with thirty rooms cannot produce thirty IDs at the counter, so an
# agent booking asks for the lead guest's only. On by default, because it is what the owner asked
# for; turn it off and agent bookings obey `checkin_id_scope` like everything else.
AGENT_LEAD_ID_ONLY_KEY = "checkin_agent_lead_id_only"
# v6f: what a guest is charged for losing a key card, and the slab it is taxed at. The amount
# SHIPS AT 0 - upgrading must not start charging guests on its own - so the feature does nothing
# until the owner sets it. The registration slip has promised "a lost/unreturned card is
# chargeable" since v4b1; this is what finally bills it.
LOST_CARD_FEE_KEY = "lost_card_fee_amount"
LOST_CARD_FEE_GST_KEY = "lost_card_fee_gst_percent"  # front+back scans for whoever must show an ID
NO_SHOW_FROM_DATE_KEY = "no_show_from_date"            # ISO date; the sweep ignores stays that ended earlier

# Google review auto-reply config keys + defaults (prompt 20; seeded in migration 018).
# GBP OAuth + Claude SECRETS live in ENV (GBP_*, ANTHROPIC_API_KEY), not here — these are the
# admin-editable business toggles: which ratings auto-post, the delay window, LLM on/off, cadence.
REVIEW_AUTO_REPLY_KEY = "review_auto_reply_enabled"          # master toggle for auto-posting thank-yous
REVIEW_THRESHOLD_KEY = "review_auto_reply_threshold"        # rating >= this auto-posts; below -> approval queue
REVIEW_LOW_BAND_SPLIT_KEY = "review_low_band_split"          # ratings <= this use the 1-2 apology band vs the 3 band
REVIEW_DELAY_MIN_MINUTES_KEY = "review_post_delay_min_minutes"   # randomized posting delay (lower)
REVIEW_DELAY_MAX_MINUTES_KEY = "review_post_delay_max_minutes"   # randomized posting delay (upper)
REVIEW_LOW_AUTO_SEND_KEY = "review_low_auto_send"            # auto-send low-rating drafts (default off = approval)
REVIEW_LLM_ENABLED_KEY = "review_llm_enabled"               # Claude generation on (still needs ANTHROPIC_API_KEY)
REVIEW_POLL_INTERVAL_KEY = "review_poll_interval_minutes"    # GBP poller cadence
REVIEW_OWNER_ALERTS_KEY = "review_owner_alerts_enabled"     # WhatsApp the owner on a <4 review

# Back-office config keys + defaults (prompt 18 slices 7/13/12/9; seeded in migration 019).
# Corporate credit control, vendor/AMC renewal alerts, roster + attendance behaviour.
COMPANY_CREDIT_BLOCK_KEY = "company_credit_block"            # refuse an over-credit-limit routing (409)
COMPANY_DEFAULT_CREDIT_DAYS_KEY = "company_default_credit_days"
COMPANY_INVOICE_PREFIX_KEY = "company_invoice_prefix"        # consolidated invoice number prefix
VENDOR_RENEWAL_ALERTS_KEY = "vendor_renewal_alerts_enabled"
VENDOR_RENEWAL_LEAD_DAYS_KEY = "vendor_renewal_lead_days"    # fallback when a contract sets no window
ROSTER_DEFAULT_SHIFT_TYPE_KEY = "roster_default_shift_type"
ATTENDANCE_PIN_ENABLED_KEY = "attendance_pin_enabled"        # allow PIN clock-in/out at the desk
ATTENDANCE_AUTO_CLOSE_MINUTES_KEY = "attendance_auto_close_minutes"  # forgotten clock-out cap

# Inventory / stock config keys + defaults (prompt 18c slice 8; seeded in migration 020).
LOW_STOCK_ALERTS_ENABLED_KEY = "low_stock_alerts_enabled"        # owner WhatsApp on a low-stock episode
LOW_STOCK_DEFAULT_THRESHOLD_KEY = "low_stock_default_threshold"  # fallback reorder point when an item sets none

# Guest-complaint config keys + defaults (prompt 18c slice 11; seeded in migration 020).
# SLA hours are per-priority (respond-by + resolve-by), used to stamp due-times at create and to
# drive the escalation sweep. Auto-compensation is OFF by default — compensation is always an
# admin, reason-required, audited action.
COMPLAINT_SLA_RESPONSE_PREFIX = "complaint_sla_response_minutes_"   # + urgent|high|normal|low
COMPLAINT_SLA_RESOLVE_PREFIX = "complaint_sla_resolve_minutes_"     # + urgent|high|normal|low
COMPLAINT_ESCALATION_ENABLED_KEY = "complaint_escalation_enabled"
COMPLAINT_AUTO_COMPENSATION_ENABLED_KEY = "complaint_auto_compensation_enabled"

# Guest portal / in-room QR config keys + defaults (prompt 18d slice 10; seeded in migration 021).
BILL_ROUND_OFF_KEY = "bill_round_off_enabled"                       # v8t: bills to the rupee
GUEST_PORTAL_ENABLED_KEY = "guest_portal_enabled"                 # master toggle
PORTAL_ROOM_SERVICE_ENABLED_KEY = "portal_room_service_enabled"
PORTAL_WIFI_ENABLED_KEY = "portal_wifi_enabled"
PORTAL_WAKEUP_ENABLED_KEY = "portal_wakeup_enabled"
PORTAL_CAB_ENABLED_KEY = "portal_cab_enabled"
PORTAL_CONTACTLESS_CHECKOUT_ENABLED_KEY = "portal_contactless_checkout_enabled"
WIFI_SSID_KEY = "wifi_ssid"
WIFI_VOUCHER_MODE_KEY = "wifi_voucher_mode"                       # auto (show a per-stay code) | manual (desk issues)

# ⚠️ Backup and scan-archive STATE keys (backup_last_*, backup_offsite_*, scans_last_*,
# scans_offsite_*) are deliberately ABSENT from this dict. They record what has actually
# happened, so "never backed up" must read as missing. Seeding them with a value would turn a
# system that has never run a backup into a permanent, convincing green.
_DEFAULTS = {
    CASH_CYCLE_KEY: "shift",
    CASH_VARIANCE_THRESHOLD_KEY: "100",
    CASH_VARIANCE_ALERT_KEY: "true",
    HK_AUTO_INSPECT_KEY: "false",
    LOYALTY_ENABLED_KEY: "true",
    LOYALTY_POINTS_PER_RUPEE_KEY: "0.01",
    LOYALTY_RUPEE_PER_POINT_KEY: "1",
    BLACKLIST_ENFORCEMENT_KEY: "warn",
    CRM_LINK_TTL_MINUTES_KEY: "4320",        # 72 h
    WA_CHECKOUT_REMINDER_KEY: "true",
    WA_CHECKOUT_LEAD_MINUTES_KEY: "120",     # 2 h
    WA_OVERSTAY_KEY: "true",
    WA_CONFIRMATION_KEY: "true",
    WA_RECEIPT_KEY: "true",
    WA_ROOM_READY_KEY: "true",
    WA_PORTAL_LINK_KEY: "true",
    WA_REVIEW_KEY: "true",
    WA_REVIEW_DELAY_MINUTES_KEY: "180",      # 3 h
    WA_OWNER_ALERTS_KEY: "true",
    WA_OWNER_NUMBER_KEY: "",
    WA_REVIEW_URL_KEY: "",
    WA_JOB_INTERVAL_KEY: "15",
    WA_DIGEST_HOUR_KEY: "9",
    WA_WEEKLY_DIGEST_KEY: "true",
    WA_WEEKLY_WEEKDAY_KEY: "0",
    BUSINESS_DATE_KEY: "",
    NIGHT_AUDIT_HOUR_KEY: "3",
    NIGHT_AUDIT_ENABLED_KEY: "true",
    ACCOUNTING_EMAIL_KEY: "",
    EOD_EMAIL_ENABLED_KEY: "true",
    EOD_REPORT_KEYS_KEY: "occupancy_analysis,cashier_summary,checkout_summary",
    OPS_SUMMARY_ENABLED_KEY: "true",
    POLICE_STATION_NAME_KEY: "",
    POLICE_STATION_CODE_KEY: "",
    FRRO_OFFICE_KEY: "",
    HOTEL_REGISTRATION_NO_KEY: "",
    TALLY_COMPANY_KEY: "Hotel Bhimas",
    TALLY_SALES_LEDGER_KEY: "Room Sales",
    TALLY_CGST_LEDGER_KEY: "CGST Output",
    TALLY_SGST_LEDGER_KEY: "SGST Output",
    TALLY_CASH_LEDGER_KEY: "Cash",
    TALLY_BANK_LEDGER_KEY: "Bank",
    TALLY_DEBTORS_LEDGER_KEY: "Sundry Debtors",
    ADMIN_2FA_REQUIRED_KEY: "false",
    ADMIN_IDLE_LOGOUT_MIN_KEY: "15",
    DESK_PAY_UPI_QR_ENABLED_KEY: "true",
    DESK_PAY_LINK_ENABLED_KEY: "true",
    DESK_PAY_CASH_ENABLED_KEY: "true",
    DESK_PAY_FEE_CARD_PERCENT_KEY: "2.0",
    DESK_PAY_FEE_GST_PERCENT_KEY: "18.0",
    DESK_PAY_FEE_ON_CARD_KEY: "true",
    DESK_PAY_FEE_ON_UPI_KEY: "false",
    DESK_PAY_FEE_ON_LINK_KEY: "false",
    DESK_PAY_QR_EXPIRY_MIN_KEY: "15",
    DESK_PAY_VPA_ENABLED_KEY: "false",
    REVIEW_AUTO_REPLY_KEY: "true",
    REVIEW_THRESHOLD_KEY: "4",
    REVIEW_LOW_BAND_SPLIT_KEY: "2",
    REVIEW_DELAY_MIN_MINUTES_KEY: "120",     # 2 h
    REVIEW_DELAY_MAX_MINUTES_KEY: "360",     # 6 h
    REVIEW_LOW_AUTO_SEND_KEY: "false",
    REVIEW_LLM_ENABLED_KEY: "false",
    REVIEW_POLL_INTERVAL_KEY: "15",
    REVIEW_OWNER_ALERTS_KEY: "true",
    COMPANY_CREDIT_BLOCK_KEY: "true",
    COMPANY_DEFAULT_CREDIT_DAYS_KEY: "30",
    COMPANY_INVOICE_PREFIX_KEY: "CINV",
    VENDOR_RENEWAL_ALERTS_KEY: "true",
    VENDOR_RENEWAL_LEAD_DAYS_KEY: "30",
    ROSTER_DEFAULT_SHIFT_TYPE_KEY: "general",
    ATTENDANCE_PIN_ENABLED_KEY: "true",
    ATTENDANCE_AUTO_CLOSE_MINUTES_KEY: "960",   # 16 h
    LOW_STOCK_ALERTS_ENABLED_KEY: "true",
    LOW_STOCK_DEFAULT_THRESHOLD_KEY: "5",
    COMPLAINT_SLA_RESPONSE_PREFIX + "urgent": "1",
    COMPLAINT_SLA_RESPONSE_PREFIX + "high": "2",
    COMPLAINT_SLA_RESPONSE_PREFIX + "normal": "4",
    COMPLAINT_SLA_RESPONSE_PREFIX + "low": "8",
    COMPLAINT_SLA_RESOLVE_PREFIX + "urgent": "4",
    COMPLAINT_SLA_RESOLVE_PREFIX + "high": "8",
    COMPLAINT_SLA_RESOLVE_PREFIX + "normal": "24",
    COMPLAINT_SLA_RESOLVE_PREFIX + "low": "48",
    COMPLAINT_ESCALATION_ENABLED_KEY: "true",
    COMPLAINT_AUTO_COMPENSATION_ENABLED_KEY: "false",
    GUEST_PORTAL_ENABLED_KEY: "true",
    BILL_ROUND_OFF_KEY: "true",
    PORTAL_ROOM_SERVICE_ENABLED_KEY: "true",
    PORTAL_WIFI_ENABLED_KEY: "true",
    PORTAL_WAKEUP_ENABLED_KEY: "true",
    PORTAL_CAB_ENABLED_KEY: "true",
    PORTAL_CONTACTLESS_CHECKOUT_ENABLED_KEY: "true",
    WIFI_SSID_KEY: "HotelBhimas-Guest",
    WIFI_VOUCHER_MODE_KEY: "auto",
    CHECKIN_ID_SCOPE_KEY: "per_room",
    CHECKIN_SCANS_REQUIRED_KEY: "true",
    OTA_AUTO_CONFIRM_MODE_KEY: "single_only",
    OTA_AUTO_CONFIRM_VARIANCE_KEY: "5",
}


_CACHE_KEY = "_app_settings_cache"


class settings_cache:
    """Opt-in, per-session memo for `get_setting`, for read-heavy endpoints.

        with app_settings.settings_cache(db):
            ...build the desk board...

    v6l.1: the desk board read app_settings 87 times in ONE build (an is-OTA check, the overstay
    config, the arrival rules... once per booking row). On production every query is a slow
    round trip, so the board ran past the desk's 20-second timeout. Opt-in rather than global so
    nothing else changes behaviour: code that writes an AppSetting row directly and reads it back
    in the same session (a test does) never sees a stale value. `set_setting` keeps it current."""

    def __init__(self, db):
        self.db = db
        self.owner = False

    def __enter__(self):
        info = getattr(self.db, "info", None)
        if info is not None and _CACHE_KEY not in info:
            info[_CACHE_KEY] = {}
            self.owner = True
        return self

    def __exit__(self, *exc):
        if self.owner:
            self.db.info.pop(_CACHE_KEY, None)
        return False


# v8a (owner, 18 Oct): which reports the ACCOUNTANT login may open - chosen by the admin in Settings.
# Keys are the report paths (/reports/<key>), the same keys the web Reports page uses.
ACCOUNTANT_REPORTS_KEY = "accountant_reports"
ACCOUNTANT_REPORT_CATALOGUE = [
    ("cashier-summary", "Cashier Summary"), ("checkout-summary", "Check-Out Summary"),
    ("sales/daily", "Daily Sales"), ("payments-daily", "Payments Daily"), ("gst", "GST"),
    ("shift-payments", "Shift Payments"), ("cash-shift", "Cash / Shift"), ("room-service/daily", "Room Service Daily"),
    ("room-service/items", "Room Service Items"), ("room-service/by-room", "Room Service by Room"),
    ("travel-agents", "Travel Agents"), ("ota", "OTA"), ("occupancy", "Occupancy"),
    ("occupancy-analysis", "Occupancy Analysis"), ("arrivals-departures", "Arrivals & Departures"),
    ("in-house", "In-House"), ("arrival-exceptions", "Arrival Exceptions"), ("room-detail", "Room Detail (HK + frauds)"),
    ("maintenance-detail", "Maintenance Detail"), ("lost-cards", "Lost Cards"), ("card-audit", "Card Audit"),
    ("room-turnaround", "Room Turnaround & Cards"), ("fraud-summary", "Fraud Summary"),
    ("staff-performance", "Staff Performance"), ("documents-zip", "Documents ZIP (a day's receipts / invoices / slips)"),
]
ACCOUNTANT_REPORTS_DEFAULT = ["cashier-summary", "checkout-summary", "sales/daily", "payments-daily", "gst",
                              "shift-payments", "cash-shift", "room-service/daily", "travel-agents", "ota",
                              "documents-zip"]


# v8z.9 (owner, 1 Dec): may the ACCOUNTANT upload the Go-MMT extranet payment file? Off unless the
# admin ticks it in Settings -> Accountant access. The admin can always upload.
ACCOUNTANT_GOMMT_UPLOAD_KEY = "accountant_gommt_payment_upload"


def get_accountant_gommt_upload(db) -> bool:
    return _as_bool(get_setting(db, ACCOUNTANT_GOMMT_UPLOAD_KEY, "0"))


def get_accountant_reports(db) -> list:
    raw = get_setting(db, ACCOUNTANT_REPORTS_KEY, None)
    if raw in (None, ""):
        return list(ACCOUNTANT_REPORTS_DEFAULT)
    try:
        v = json.loads(raw)
    except Exception:
        return list(ACCOUNTANT_REPORTS_DEFAULT)
    keys = {k for k, _l in ACCOUNTANT_REPORT_CATALOGUE}
    return [k for k in v if k in keys] if isinstance(v, list) else list(ACCOUNTANT_REPORTS_DEFAULT)


def get_setting(db, key, default=None):
    """Raw text value for `key`, or `default` (falls back to a known seed default)."""
    cache = getattr(db, "info", {}).get(_CACHE_KEY)
    if cache is not None and key in cache:
        value = cache[key]
    else:
        row = db.query(AppSetting).filter(AppSetting.key == key).first()
        value = row.value if row is not None else None
        if cache is not None:
            cache[key] = value
    if value is not None:
        return value
    if default is not None:
        return default
    return _DEFAULTS.get(key)


def set_setting(db, key, value, user=None, commit=False):
    """Upsert a setting. Joins the caller's transaction unless commit=True."""
    row = db.query(AppSetting).filter(AppSetting.key == key).first()
    if row is None:
        row = AppSetting(key=key)
        db.add(row)
    row.value = None if value is None else str(value)
    cache = getattr(db, "info", {}).get(_CACHE_KEY)
    if cache is not None:
        cache[key] = row.value
    row.updated_by = _resolve_user_id(db, user)
    row.updated_at = datetime.utcnow()
    if commit:
        db.commit()
    return row


def bill_round_off_enabled(db) -> bool:
    """v8t (owner, 6 Nov): round every guest bill to the nearest rupee (a "Round off" line)."""
    return _as_bool(get_setting(db, BILL_ROUND_OFF_KEY, "true"))


def _as_bool(v) -> bool:
    return str(v).strip().lower() not in ("false", "0", "no", "")


def get_cash_config(db) -> dict:
    """Typed cash-shift config: cycle ('shift'|'day'), variance threshold (float, ₹),
    and whether an over-threshold variance raises an owner alert."""
    cycle = (get_setting(db, CASH_CYCLE_KEY) or "shift").strip().lower()
    if cycle not in ("shift", "day"):
        cycle = "shift"
    try:
        threshold = float(get_setting(db, CASH_VARIANCE_THRESHOLD_KEY) or 100)
    except (TypeError, ValueError):
        threshold = 100.0
    if threshold < 0:
        threshold = 0.0
    return {
        "cycle": cycle,
        "variance_threshold": round(threshold, 2),
        "variance_alert_enabled": _as_bool(get_setting(db, CASH_VARIANCE_ALERT_KEY, "true")),
    }


ID_SCOPES = ("lead", "per_room", "all_adults")
OTA_AUTO_CONFIRM_MODES = ("off", "single_only", "all")


def get_ota_config(db) -> dict:
    """v5r OTA intake policy.

    `auto_confirm_mode`:
      off          — every voucher waits on the drafts screen;
      single_only  — a one-room voucher becomes a booking by itself (the default): multi-room vouchers
                     wait, because the room count and the commission/payout figures on those are exactly
                     where the email parsers are least trustworthy;
      all          — multi-room vouchers are created automatically too, using the parsed room count.

    `max_variance_percent` — when the voucher states a total and the PMS prices the same rooms more than
    this far from it, the draft is held for the desk instead of creating a booking whose money disagrees
    with the channel. 0 disables the check.
    """
    mode = (get_setting(db, OTA_AUTO_CONFIRM_MODE_KEY, "single_only") or "single_only").strip().lower()
    if mode not in OTA_AUTO_CONFIRM_MODES:
        mode = "single_only"
    return {
        "auto_confirm_mode": mode,
        "max_variance_percent": _as_float(get_setting(db, OTA_AUTO_CONFIRM_VARIANCE_KEY, "5"), 5.0),
    }


# Go-MMT pays two properties from one mailbox: HTLDOM014889 is Hotel Bhimas, HTLDOM014793 is Bhimas
# Paradise (owner, notes.txt 4 Nov). An account code not listed here is ignored too, never guessed.
_OTA_PAYMENT_ACCOUNTS_DEFAULT = {"HTLDOM014889": "this", "HTLDOM014793": "ignore"}


def get_ota_payment_config(db) -> dict:
    """P1 Go-MMT payment tracking policy (see services/ota_payments.py)."""
    try:
        accounts = json.loads(get_setting(db, OTA_PAYMENT_ACCOUNTS_KEY) or "null") or _OTA_PAYMENT_ACCOUNTS_DEFAULT
        if not isinstance(accounts, dict):
            accounts = _OTA_PAYMENT_ACCOUNTS_DEFAULT
    except (TypeError, ValueError):
        accounts = _OTA_PAYMENT_ACCOUNTS_DEFAULT
    start = (get_setting(db, OTA_PAYMENT_TRACKING_START_KEY) or "").strip()
    try:
        start = datetime.strptime(start, "%Y-%m-%d").date() if start else None
    except ValueError:
        start = None
    return {
        "accounts": {str(k).strip().upper(): str(v).strip().lower() for k, v in accounts.items()},
        "hotel_name": (get_setting(db, OTA_PAYMENT_HOTEL_NAME_KEY) or "Hotel Bhimas").strip(),
        "bank_account": re.sub(r"\D", "", get_setting(db, OTA_PAYMENT_BANK_ACCOUNT_KEY) or "3124969778"),
        "overdue_days": max(0, _as_int(get_setting(db, OTA_PAYMENT_OVERDUE_DAYS_KEY, "3"), 3)),
        "tolerance": max(0.0, _as_float(get_setting(db, OTA_PAYMENT_TOLERANCE_KEY, "1"), 1.0)),
        "tracking_start": start,
        "forwarders": [a.strip().lower() for a in (get_setting(db, OTA_PAYMENT_FORWARDERS_KEY) or "").split(",")
                       if "@" in a],
        "yatra_vendor_id": re.sub(r"\D", "", get_setting(db, OTA_PAYMENT_YATRA_VENDOR_KEY) or "58270"),
    }


def get_frontdesk_config(db) -> dict:
    """v5n front-desk policy.

    `id_scope` decides how many guests must be identified before a check-in may complete:
      lead       — the guest the booking is in, and nobody else;
      per_room   — one responsible guest for EACH room being assigned (the property's default);
      all_adults — one per adult the booking was made for (the pre-v5n behaviour).
    Whoever must show an ID must also have both sides scanned while `scans_required` is on.
    Everyone beyond the required count is optional: name only, no ID, no scan.

    `per_room` deliberately ignores bookings.adults — the website asks for a single occupancy
    number per booking, so a three-room reservation routinely arrives with adults = 1.

    `no_show_from_date` is the go-live cutoff for the AUTOMATIC sweep (utils/night_audit); a desk
    or admin can still mark any stay a no-show by hand. None = no cutoff (sweep everything), which
    is only the case on a database that predates migration 045.
    """
    scope = (get_setting(db, CHECKIN_ID_SCOPE_KEY, "per_room") or "per_room").strip().lower()
    if scope not in ID_SCOPES:
        scope = "per_room"
    raw_date = (get_setting(db, NO_SHOW_FROM_DATE_KEY) or "").strip()
    cutoff = None
    if raw_date:
        try:
            cutoff = datetime.strptime(raw_date[:10], "%Y-%m-%d").date()
        except ValueError:
            logger.warning(f"no_show_from_date is not a date ({raw_date!r}); ignoring the cutoff")
    from utils.phone import BLOCKED_PHONES_KEY
    return {
        "id_scope": scope,
        # v6f: agent group bookings fall back to lead-only. See AGENT_LEAD_ID_ONLY_KEY.
        "agent_lead_id_only": _as_bool(get_setting(db, AGENT_LEAD_ID_ONLY_KEY, "true")),
        # v6f: shipped at 0 = no charge. The desk reads this off the board so it can name the
        # amount in the confirm before anybody presses anything.
        "lost_card_fee_amount": max(0.0, _as_float(get_setting(db, LOST_CARD_FEE_KEY, "0"), 0.0)),
        "lost_card_fee_gst_percent": max(0.0, _as_float(
            get_setting(db, LOST_CARD_FEE_GST_KEY, "18"), 18.0)),
        "scans_required": _as_bool(get_setting(db, CHECKIN_SCANS_REQUIRED_KEY, "true")),
        "scans_scope": ((get_setting(db, CHECKIN_SCANS_SCOPE_KEY, "all") or "all").strip().lower()
                        if (get_setting(db, CHECKIN_SCANS_SCOPE_KEY, "all") or "all").strip().lower()
                        in SCANS_SCOPES else "all"),
        "no_show_from_date": cutoff.isoformat() if cutoff else None,
        "viewing_card_minutes": min(240, max(1, int(_as_float(
            get_setting(db, VIEWING_CARD_MINUTES_KEY, str(VIEWING_CARD_MINUTES_DEFAULT)),
            VIEWING_CARD_MINUTES_DEFAULT)))),
        # v5r: numbers that may never be stored as a guest contact (the OTAs' own lines).
        "blocked_guest_phones": (get_setting(db, BLOCKED_PHONES_KEY, "") or "").strip(),
    }


def no_show_cutoff(db):
    """The go-live cutoff as a `date`, or None when the sweep should consider every stay."""
    raw = get_frontdesk_config(db)["no_show_from_date"]
    return datetime.strptime(raw, "%Y-%m-%d").date() if raw else None


def get_housekeeping_config(db) -> dict:
    """Typed housekeeping config: whether marking a room clean also auto-inspects it
    (skipping the supervisor gate). Default off = a supervisor/admin must inspect before
    a room is re-sellable."""
    return {
        "auto_inspect": _as_bool(get_setting(db, HK_AUTO_INSPECT_KEY, "false")),
        # Surfaced read-only so the admin UI can show the fraud threshold. It is EDITED on
        # the fraud tab; read it from the same place so the two screens can't disagree (FE-12).
        "cleaning_max_minutes": float(get_fraud_config(db)["cleaning_max_minutes"]),
    }


def _as_float(v, default: float) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def get_crm_config(db) -> dict:
    """Typed Customer-CRM config (prompt 14): loyalty accrual/redemption rates,
    blacklist enforcement mode ('warn' surfaces a banner, 'block' 409s at booking/
    check-in), and the pre-arrival link lifetime."""
    ppr = _as_float(get_setting(db, LOYALTY_POINTS_PER_RUPEE_KEY), 0.01)
    rpp = _as_float(get_setting(db, LOYALTY_RUPEE_PER_POINT_KEY), 1.0)
    enforcement = (get_setting(db, BLACKLIST_ENFORCEMENT_KEY) or "warn").strip().lower()
    if enforcement not in ("warn", "block"):
        enforcement = "warn"
    ttl = _as_float(get_setting(db, CRM_LINK_TTL_MINUTES_KEY), 4320.0)
    return {
        "loyalty_enabled": _bool_or(get_setting(db, LOYALTY_ENABLED_KEY), True),
        "loyalty_points_per_rupee": max(0.0, ppr),
        "loyalty_rupee_per_point": max(0.0, rpp),
        "blacklist_enforcement": enforcement,
        "registration_link_ttl_minutes": max(1.0, ttl),
    }


def _as_int(v, default: int) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def get_whatsapp_config(db) -> dict:
    """Typed WhatsApp automation config (prompt 15): which automations fire, their timing,
    the owner recipient, the Google-review link, and the scheduler cadence. Message-provider
    credentials are ENV-owned (WHATSAPP_*) and surfaced read-only via whatsapp_service.provider_status()."""
    return {
        "checkout_reminder_enabled": _as_bool(get_setting(db, WA_CHECKOUT_REMINDER_KEY, "true")),
        "checkout_reminder_lead_minutes": max(1.0, _as_float(get_setting(db, WA_CHECKOUT_LEAD_MINUTES_KEY), 120.0)),
        "overstay_enabled": _as_bool(get_setting(db, WA_OVERSTAY_KEY, "true")),
        "confirmation_enabled": _as_bool(get_setting(db, WA_CONFIRMATION_KEY, "true")),
        "receipt_enabled": _as_bool(get_setting(db, WA_RECEIPT_KEY, "true")),
        "room_ready_enabled": _as_bool(get_setting(db, WA_ROOM_READY_KEY, "true")),
        "portal_link_enabled": _as_bool(get_setting(db, WA_PORTAL_LINK_KEY, "true")),
        "review_enabled": _as_bool(get_setting(db, WA_REVIEW_KEY, "true")),
        "review_delay_minutes": max(0.0, _as_float(get_setting(db, WA_REVIEW_DELAY_MINUTES_KEY), 180.0)),
        "owner_alerts_enabled": _as_bool(get_setting(db, WA_OWNER_ALERTS_KEY, "true")),
        "owner_whatsapp": (get_setting(db, WA_OWNER_NUMBER_KEY, "") or "").strip(),
        # Fallback address for owner alerts when WhatsApp is unavailable (FE-11).
        "owner_email": (get_setting(db, OWNER_EMAIL_KEY, "") or "").strip(),
        "google_review_url": (get_setting(db, WA_REVIEW_URL_KEY, "") or "").strip(),
        "job_interval_minutes": max(1, _as_int(get_setting(db, WA_JOB_INTERVAL_KEY), 15)),
        "daily_digest_hour": min(23, max(0, _as_int(get_setting(db, WA_DIGEST_HOUR_KEY), 9))),
        "weekly_digest_enabled": _as_bool(get_setting(db, WA_WEEKLY_DIGEST_KEY, "true")),
        "weekly_digest_weekday": min(6, max(0, _as_int(get_setting(db, WA_WEEKLY_WEEKDAY_KEY), 0))),
    }


def get_reports_config(db) -> dict:
    """Typed reports / night-audit config (prompt 16): the current business date (ISO string
    or None until the first day-close runs), the IST hour the scheduled day-close fires, and
    whether the scheduled routine is enabled. Manual trigger via POST /reports/day-close/run
    works regardless of the enabled flag."""
    bd = (get_setting(db, BUSINESS_DATE_KEY, "") or "").strip()
    raw_keys = (get_setting(db, EOD_REPORT_KEYS_KEY,
                            "occupancy_analysis,cashier_summary,checkout_summary,receipts_zip") or "")
    eod_keys = [k.strip() for k in raw_keys.replace(";", ",").split(",") if k.strip()]
    return {
        "business_date": bd or None,
        "night_audit_hour": min(23, max(0, _as_int(get_setting(db, NIGHT_AUDIT_HOUR_KEY), 3))),
        "night_audit_enabled": _as_bool(get_setting(db, NIGHT_AUDIT_ENABLED_KEY, "true")),
        # v5d-C delivery config
        "accounting_email": (get_setting(db, ACCOUNTING_EMAIL_KEY, "") or "").strip(),
        "eod_email_enabled": _as_bool(get_setting(db, EOD_EMAIL_ENABLED_KEY, "true")),
        "eod_report_keys": eod_keys,
        "ops_summary_enabled": _as_bool(get_setting(db, OPS_SUMMARY_ENABLED_KEY, "true")),
    }


# Keys an admin may edit through PUT /compliance/config (secrets stay in ENV, never here).
COMPLIANCE_EDITABLE_KEYS = (
    POLICE_STATION_NAME_KEY, POLICE_STATION_CODE_KEY, FRRO_OFFICE_KEY, HOTEL_REGISTRATION_NO_KEY,
    TALLY_COMPANY_KEY, TALLY_SALES_LEDGER_KEY, TALLY_CGST_LEDGER_KEY, TALLY_SGST_LEDGER_KEY,
    TALLY_CASH_LEDGER_KEY, TALLY_BANK_LEDGER_KEY, TALLY_DEBTORS_LEDGER_KEY,
    ADMIN_2FA_REQUIRED_KEY, ADMIN_IDLE_LOGOUT_MIN_KEY,
)


def get_compliance_config(db) -> dict:
    """Typed India-compliance config (prompt 18): police/FRRO identity for the guest-register and
    Form C exports, the Tally company + ledger names for the accounting export, and the admin-2FA
    business toggles. e-Invoicing provider secrets are ENV-owned (GST_EINVOICE_*)."""
    return {
        "police_station_name": (get_setting(db, POLICE_STATION_NAME_KEY, "") or "").strip(),
        "police_station_code": (get_setting(db, POLICE_STATION_CODE_KEY, "") or "").strip(),
        "frro_office": (get_setting(db, FRRO_OFFICE_KEY, "") or "").strip(),
        "hotel_registration_no": (get_setting(db, HOTEL_REGISTRATION_NO_KEY, "") or "").strip(),
        "tally_company_name": (get_setting(db, TALLY_COMPANY_KEY) or "Hotel Bhimas").strip(),
        "tally_sales_ledger": (get_setting(db, TALLY_SALES_LEDGER_KEY) or "Room Sales").strip(),
        "tally_cgst_ledger": (get_setting(db, TALLY_CGST_LEDGER_KEY) or "CGST Output").strip(),
        "tally_sgst_ledger": (get_setting(db, TALLY_SGST_LEDGER_KEY) or "SGST Output").strip(),
        "tally_cash_ledger": (get_setting(db, TALLY_CASH_LEDGER_KEY) or "Cash").strip(),
        "tally_bank_ledger": (get_setting(db, TALLY_BANK_LEDGER_KEY) or "Bank").strip(),
        "tally_debtors_ledger": (get_setting(db, TALLY_DEBTORS_LEDGER_KEY) or "Sundry Debtors").strip(),
        "tally_round_off_ledger": (get_setting(db, "tally_round_off_ledger") or "Round Off").strip(),   # v8t
        "admin_2fa_required": _as_bool(get_setting(db, ADMIN_2FA_REQUIRED_KEY, "false")),
        "admin_idle_logout_minutes": max(1, _as_int(get_setting(db, ADMIN_IDLE_LOGOUT_MIN_KEY), 15)),
    }


def get_desk_pay_config(db) -> dict:
    """Typed integrated desk-payment config (prompt 19): which collection methods are offered,
    the per-method convenience-fee policy (percent + GST-on-fee + on/off per method), the dynamic
    UPI-QR lifetime, and the deferred own-bank VPA flag. Razorpay credentials/webhook secret are
    ENV-owned (RAZORPAY_*) and never live here."""
    return {
        "upi_qr_enabled": _as_bool(get_setting(db, DESK_PAY_UPI_QR_ENABLED_KEY, "true")),
        "link_enabled": _as_bool(get_setting(db, DESK_PAY_LINK_ENABLED_KEY, "true")),
        "cash_enabled": _as_bool(get_setting(db, DESK_PAY_CASH_ENABLED_KEY, "true")),
        "fee_card_percent": max(0.0, _as_float(get_setting(db, DESK_PAY_FEE_CARD_PERCENT_KEY), 2.0)),
        "fee_gst_percent": max(0.0, _as_float(get_setting(db, DESK_PAY_FEE_GST_PERCENT_KEY), 18.0)),
        "fee_on_card": _as_bool(get_setting(db, DESK_PAY_FEE_ON_CARD_KEY, "true")),
        "fee_on_upi": _as_bool(get_setting(db, DESK_PAY_FEE_ON_UPI_KEY, "false")),
        "fee_on_link": _as_bool(get_setting(db, DESK_PAY_FEE_ON_LINK_KEY, "false")),
        "qr_expiry_minutes": min(60, max(2, _as_int(get_setting(db, DESK_PAY_QR_EXPIRY_MIN_KEY), 15))),
        "vpa_enabled": _as_bool(get_setting(db, DESK_PAY_VPA_ENABLED_KEY, "false")),
        "gateway": _desk_gateway(db),
    }


def _desk_gateway(db) -> str:
    """Which gateway raises desk UPI QRs: the DB row, else DESK_PAY_GATEWAY, else Razorpay.

    Resolved by hand rather than through get_setting's default chain because the env fallback has
    to sit BETWEEN the row and the hard default — a deployment can select PhonePe before anyone
    has touched the settings screen, and an unrecognised value must never silently disable desk
    payments: it falls back to the gateway that has always worked."""
    row = db.query(AppSetting).filter(AppSetting.key == DESK_PAY_GATEWAY_KEY).first()
    value = (row.value if row is not None and row.value else os.getenv("DESK_PAY_GATEWAY")) or "razorpay"
    value = value.strip().lower()
    return value if value in ("razorpay", "phonepe") else "razorpay"


# Keys an admin may edit through PUT /payments/desk/config. The gateway CREDENTIALS
# (RAZORPAY_*, PHONEPE_*) stay in ENV — this list only chooses between what is configured.
DESK_PAY_EDITABLE_KEYS = (
    DESK_PAY_UPI_QR_ENABLED_KEY, DESK_PAY_LINK_ENABLED_KEY, DESK_PAY_CASH_ENABLED_KEY,
    DESK_PAY_FEE_CARD_PERCENT_KEY, DESK_PAY_FEE_GST_PERCENT_KEY,
    DESK_PAY_FEE_ON_CARD_KEY, DESK_PAY_FEE_ON_UPI_KEY, DESK_PAY_FEE_ON_LINK_KEY,
    DESK_PAY_QR_EXPIRY_MIN_KEY, DESK_PAY_VPA_ENABLED_KEY, DESK_PAY_GATEWAY_KEY,
)


# Keys an admin may edit through PUT /reviews/config (GBP OAuth + Claude secrets stay in ENV).
REVIEW_EDITABLE_KEYS = (
    REVIEW_AUTO_REPLY_KEY, REVIEW_THRESHOLD_KEY, REVIEW_LOW_BAND_SPLIT_KEY,
    REVIEW_DELAY_MIN_MINUTES_KEY, REVIEW_DELAY_MAX_MINUTES_KEY, REVIEW_LOW_AUTO_SEND_KEY,
    REVIEW_LLM_ENABLED_KEY, REVIEW_POLL_INTERVAL_KEY, REVIEW_OWNER_ALERTS_KEY,
)


def get_review_config(db) -> dict:
    """Typed Google-review auto-reply config (prompt 20): the auto-post rating threshold, the
    low-rating apology band split, the randomized posting-delay window, whether low ratings
    auto-send (default off = approval queue), optional Claude LLM generation, the poller cadence,
    and owner alerts. GBP OAuth + ANTHROPIC_API_KEY are ENV-owned and never live here.

    `delay_min_minutes`/`delay_max_minutes` are clamped so max >= min (a 0-width window = post-now)."""
    threshold = min(5, max(1, _as_int(get_setting(db, REVIEW_THRESHOLD_KEY), 4)))
    split = min(5, max(1, _as_int(get_setting(db, REVIEW_LOW_BAND_SPLIT_KEY), 2)))
    dmin = max(0.0, _as_float(get_setting(db, REVIEW_DELAY_MIN_MINUTES_KEY), 120.0))
    dmax = max(dmin, _as_float(get_setting(db, REVIEW_DELAY_MAX_MINUTES_KEY), 360.0))
    return {
        "auto_reply_enabled": _as_bool(get_setting(db, REVIEW_AUTO_REPLY_KEY, "true")),
        "auto_reply_threshold": threshold,
        "low_band_split": split,
        "delay_min_minutes": dmin,
        "delay_max_minutes": dmax,
        "low_auto_send": _as_bool(get_setting(db, REVIEW_LOW_AUTO_SEND_KEY, "false")),
        "llm_enabled": _as_bool(get_setting(db, REVIEW_LLM_ENABLED_KEY, "false")),
        "poll_interval_minutes": max(1, _as_int(get_setting(db, REVIEW_POLL_INTERVAL_KEY), 15)),
        "owner_alerts_enabled": _as_bool(get_setting(db, REVIEW_OWNER_ALERTS_KEY, "true")),
    }


# Keys an admin may edit through PUT /companies/config (shared back-office settings screen).
# v4b8: every new maintenance ticket goes to this technician automatically. 0 / unset keeps
# the old behaviour (unassigned, and the technician self-claims).
MAINTENANCE_DEFAULT_ASSIGNEE_KEY = "maintenance_default_assignee_id"

BACKOFFICE_EDITABLE_KEYS = (
    COMPANY_CREDIT_BLOCK_KEY, COMPANY_DEFAULT_CREDIT_DAYS_KEY, COMPANY_INVOICE_PREFIX_KEY,
    VENDOR_RENEWAL_ALERTS_KEY, VENDOR_RENEWAL_LEAD_DAYS_KEY,
    ROSTER_DEFAULT_SHIFT_TYPE_KEY, ATTENDANCE_PIN_ENABLED_KEY, ATTENDANCE_AUTO_CLOSE_MINUTES_KEY,
    MAINTENANCE_DEFAULT_ASSIGNEE_KEY,
)


def get_backoffice_config(db) -> dict:
    """Typed back-office config (prompt 18 slices 7/13/12/9): corporate credit enforcement +
    invoice numbering, vendor/AMC renewal alerting, and roster/attendance behaviour.

    `company_credit_block` is the hard gate — when true, routing a folio to a company that would
    breach its credit limit is refused (409). An admin can still override with a reason, which is
    audited, matching the void/discount idiom. When false the breach is reported but allowed."""
    prefix = (get_setting(db, COMPANY_INVOICE_PREFIX_KEY) or "CINV").strip().upper() or "CINV"
    shift_type = (get_setting(db, ROSTER_DEFAULT_SHIFT_TYPE_KEY) or "general").strip().lower()
    if shift_type not in ("morning", "evening", "night", "general"):
        shift_type = "general"
    return {
        "maintenance_default_assignee_id": _as_int(
            get_setting(db, MAINTENANCE_DEFAULT_ASSIGNEE_KEY), 0),
        "company_credit_block": _as_bool(get_setting(db, COMPANY_CREDIT_BLOCK_KEY, "true")),
        "company_default_credit_days": max(0, _as_int(get_setting(db, COMPANY_DEFAULT_CREDIT_DAYS_KEY), 30)),
        "company_invoice_prefix": prefix,
        "vendor_renewal_alerts_enabled": _as_bool(get_setting(db, VENDOR_RENEWAL_ALERTS_KEY, "true")),
        "vendor_renewal_lead_days": max(1, _as_int(get_setting(db, VENDOR_RENEWAL_LEAD_DAYS_KEY), 30)),
        "roster_default_shift_type": shift_type,
        "attendance_pin_enabled": _as_bool(get_setting(db, ATTENDANCE_PIN_ENABLED_KEY, "true")),
        "attendance_auto_close_minutes": min(2880, max(1, _as_int(get_setting(db, ATTENDANCE_AUTO_CLOSE_MINUTES_KEY), 960))),
    }


# Keys an admin may edit through PUT /stock/config.
STOCK_EDITABLE_KEYS = (
    LOW_STOCK_ALERTS_ENABLED_KEY, LOW_STOCK_DEFAULT_THRESHOLD_KEY,
)


def get_stock_config(db) -> dict:
    """Typed inventory config (prompt 18c slice 8): whether low-stock episodes alert the owner,
    and the fallback reorder threshold used when an item leaves its own threshold at 0."""
    return {
        "low_stock_alerts_enabled": _as_bool(get_setting(db, LOW_STOCK_ALERTS_ENABLED_KEY, "true")),
        "low_stock_default_threshold": max(0.0, _as_float(get_setting(db, LOW_STOCK_DEFAULT_THRESHOLD_KEY), 5.0)),
    }


# =====================================================================
# ANTI-FRAUD THRESHOLDS + OTP GATES (backlog v2 FE-12)
# =====================================================================
# These were env-only and READ-ONLY in the admin UI, so turning a gate on meant a
# redeploy. They are now settings-backed with the ENV VALUE AS THE DEFAULT, which
# means an untouched install behaves exactly as before; the first admin save takes
# over. Every enforcement site reads get_fraud_config() so the screen can never
# claim a gate is on while the code checks something else.
FRAUD_CLEANING_MAX_MINUTES_KEY = "fraud_cleaning_max_minutes"
FRAUD_CLEANING_MIN_MINUTES_KEY = "fraud_cleaning_min_minutes"  # cleaned suspiciously fast
FRAUD_INSPECTION_MAX_MINUTES_KEY = "fraud_inspection_max_minutes"
FRAUD_ALLOWED_ISSUE_HOURS_KEY = "fraud_allowed_issue_hours"
FRAUD_ALLOWED_STATIONS_KEY = "fraud_allowed_stations"
FRAUD_REPEAT_REFUND_THRESHOLD_KEY = "fraud_repeat_refund_threshold"
FRAUD_REFUND_OTP_KEY = "fraud_refund_requires_owner_otp"
FRAUD_DISCOUNT_OTP_KEY = "fraud_discount_otp_required"
FRAUD_VOID_OTP_KEY = "fraud_void_otp_required"
FRAUD_CARD_ISSUE_OTP_KEY = "fraud_card_issue_otp_required"
FRAUD_OTP_TTL_MINUTES_KEY = "fraud_owner_otp_ttl_minutes"

# v4b0: the gates FE-12 left behind. AC_DOWNGRADE_OTP_REQUIRED was read with os.getenv at
# reception.py, so the Settings screen could not arm it — an owner had a gate with no switch
# (one of the four reasons FE-10 "wasn't working"). The rest are the v4 gates; they are
# declared here so every one of them is armable from the same screen from day one.
FRAUD_AC_DOWNGRADE_OTP_KEY = "fraud_ac_downgrade_otp_required"
FRAUD_ALT_ROOM_TYPE_OTP_KEY = "fraud_alt_room_type_otp_required"
FRAUD_COMP_OTP_KEY = "fraud_comp_otp_required"
FRAUD_OVERSTAY_REVERSE_OTP_KEY = "fraud_overstay_reverse_otp_required"
FRAUD_RS_CANCEL_OTP_KEY = "fraud_rs_cancel_otp_required"
FRAUD_CHECKOUT_NO_CARD_OTP_KEY = "fraud_checkout_no_card_otp_required"
FRAUD_OTA_UNVERIFIED_OTP_KEY = "fraud_ota_unverified_otp_required"  # v5: unverified OTA id needs owner approval

FRAUD_EDITABLE_KEYS = (
    FRAUD_CLEANING_MAX_MINUTES_KEY, FRAUD_CLEANING_MIN_MINUTES_KEY,
    FRAUD_INSPECTION_MAX_MINUTES_KEY,
    FRAUD_ALLOWED_ISSUE_HOURS_KEY, FRAUD_ALLOWED_STATIONS_KEY,
    FRAUD_REPEAT_REFUND_THRESHOLD_KEY, FRAUD_REFUND_OTP_KEY, FRAUD_DISCOUNT_OTP_KEY,
    FRAUD_CARD_ISSUE_OTP_KEY, FRAUD_OTP_TTL_MINUTES_KEY,
    FRAUD_AC_DOWNGRADE_OTP_KEY, FRAUD_ALT_ROOM_TYPE_OTP_KEY, FRAUD_COMP_OTP_KEY,
    FRAUD_OVERSTAY_REVERSE_OTP_KEY, FRAUD_RS_CANCEL_OTP_KEY, FRAUD_CHECKOUT_NO_CARD_OTP_KEY,
    FRAUD_OTA_UNVERIFIED_OTP_KEY,
)

_ALLOWED_HOURS_RE = re.compile(r"^\d{1,2}-\d{1,2}$")


def _env_bool(name: str, default: str = "false") -> bool:
    return (os.getenv(name, default) or default).strip().lower() not in ("false", "0", "no")


def _bool_or(v, default: bool) -> bool:
    """Like _as_bool, but an ABSENT setting falls back to `default` instead of being
    coerced (plain _as_bool maps None -> True, which would silently arm a gate)."""
    if v is None or str(v).strip() == "":
        return default
    return str(v).strip().lower() not in ("false", "0", "no")


def get_fraud_config(db) -> dict:
    """Typed anti-fraud config. Each value falls back to its historical env var, so an
    install that has never opened the Settings screen keeps its current behaviour."""
    raw_stations = get_setting(db, FRAUD_ALLOWED_STATIONS_KEY, os.getenv("ALLOWED_STATIONS", ""))
    stations = [s.strip() for s in (raw_stations or "").split(",") if s.strip()]

    hours = (get_setting(db, FRAUD_ALLOWED_ISSUE_HOURS_KEY,
                         os.getenv("ALLOWED_ISSUE_HOURS", "06-23")) or "06-23").strip()
    if not _ALLOWED_HOURS_RE.match(hours):
        hours = "06-23"

    return {
        # 0 disables the cleaning-too-long detector's alerting window.
        "cleaning_max_minutes": max(0, _as_int(get_setting(db, FRAUD_CLEANING_MAX_MINUTES_KEY),
                                             _as_int(os.getenv("CLEANING_MAX_MINUTES"), 360))),
        # A room "cleaned" in fewer than this many minutes is flagged (probably not really cleaned).
        # 0 disables the cleaning-too-fast detector.
        "cleaning_min_minutes": max(0, _as_int(get_setting(db, FRAUD_CLEANING_MIN_MINUTES_KEY),
                                               _as_int(os.getenv("CLEANING_MIN_MINUTES"), 10))),
        "inspection_max_minutes": max(0, _as_int(get_setting(db, FRAUD_INSPECTION_MAX_MINUTES_KEY),
                                               _as_int(os.getenv("INSPECTION_MAX_MINUTES"), 360))),
        "allowed_issue_hours": hours,
        "allowed_stations": stations,
        "repeat_refund_threshold": max(1, _as_int(get_setting(db, FRAUD_REPEAT_REFUND_THRESHOLD_KEY),
                                                  _as_int(os.getenv("REPEAT_REFUND_THRESHOLD"), 3))),
        # Money-touching folio gates ship ARMED (owner asked every refund/discount/void to need a
        # code); the owner can still switch any off in Settings.
        "refund_requires_owner_otp": _bool_or(get_setting(db, FRAUD_REFUND_OTP_KEY),
                                              _env_bool("REFUND_REQUIRES_OWNER_OTP", "true")),
        "discount_otp_required": _bool_or(get_setting(db, FRAUD_DISCOUNT_OTP_KEY),
                                          _env_bool("DISCOUNT_OTP_REQUIRED", "true")),
        "void_otp_required": _bool_or(get_setting(db, FRAUD_VOID_OTP_KEY),
                                      _env_bool("VOID_OTP_REQUIRED", "true")),
        "card_issue_otp_required": _bool_or(get_setting(db, FRAUD_CARD_ISSUE_OTP_KEY),
                                            _env_bool("CARD_ISSUE_OTP_REQUIRED")),
        "owner_otp_ttl_minutes": max(1, _as_int(get_setting(db, FRAUD_OTP_TTL_MINUTES_KEY),
                                                _as_int(os.getenv("OWNER_OTP_TTL_MINUTES"), 10))),
        # v4b0 gates. Each keeps its historical env var as the default so an untouched
        # install is byte-for-byte unchanged.
        "ac_downgrade_otp_required": _bool_or(get_setting(db, FRAUD_AC_DOWNGRADE_OTP_KEY),
                                              _env_bool("AC_DOWNGRADE_OTP_REQUIRED")),
        "alt_room_type_otp_required": _bool_or(get_setting(db, FRAUD_ALT_ROOM_TYPE_OTP_KEY),
                                               _env_bool("ALT_ROOM_TYPE_OTP_REQUIRED")),
        # A comp is 100% of the stay and has no floor to fall back on, so unlike the other
        # gates this one ships ARMED.
        "comp_otp_required": _bool_or(get_setting(db, FRAUD_COMP_OTP_KEY),
                                      _env_bool("COMP_OTP_REQUIRED", "true")),
        # Likewise: an automatic charge must never be reversible without approval.
        "overstay_reverse_otp_required": _bool_or(get_setting(db, FRAUD_OVERSTAY_REVERSE_OTP_KEY),
                                                  _env_bool("OVERSTAY_REVERSE_OTP_REQUIRED", "true")),
        "rs_cancel_otp_required": _bool_or(get_setting(db, FRAUD_RS_CANCEL_OTP_KEY),
                                           _env_bool("RS_CANCEL_OTP_REQUIRED")),
        "checkout_no_card_otp_required": _bool_or(get_setting(db, FRAUD_CHECKOUT_NO_CARD_OTP_KEY),
                                                  _env_bool("CHECKOUT_NO_CARD_OTP_REQUIRED")),
        # v5: ships ARMED — an OTA booking id with no confirming email needs owner approval before
        # the stay is treated as prepaid (blocks a fabricated "OTA prepaid" walk-in).
        "ota_unverified_otp_required": _bool_or(get_setting(db, FRAUD_OTA_UNVERIFIED_OTP_KEY),
                                                _env_bool("OTA_UNVERIFIED_OTP_REQUIRED", "true")),
    }


# ---------------------------------------------------------------------------
# Overstay auto-billing (v4b3)
# ---------------------------------------------------------------------------
OVERSTAY_ENABLED_KEY = "overstay_auto_charge_enabled"
OVERSTAY_GRACE_KEY = "overstay_grace_minutes"
OVERSTAY_INTERVAL_KEY = "overstay_sweep_interval_minutes"
OVERSTAY_MAX_DAYS_KEY = "overstay_max_auto_days"

OVERSTAY_EDITABLE_KEYS = (
    OVERSTAY_ENABLED_KEY, OVERSTAY_GRACE_KEY, OVERSTAY_INTERVAL_KEY, OVERSTAY_MAX_DAYS_KEY,
)


def get_overstay_config(db) -> dict:
    """Automatic overstay billing (v4b3).

    ⚠️ `enabled` ships **false**. This is the only job in the system that spends a guest's
    money unattended, so the owner arms it from the Settings screen after watching
    `POST /reports/overstay/run?dry_run=true` for a while.

    `grace_minutes` is deliberately its own key rather than reusing CARD_GRACE_MINUTES: the
    card grace is a lock-clock drift buffer, the billing grace is a courtesy window, and a
    hotel may well want the card to die at +60 but not bill until +90.
    ⚠️ The grace only decides WHEN the sweep acts. The night it charges always runs from the
    booking's own checkout moment, never from grace expiry — see overstay_billing.
    """
    return {
        "enabled": _bool_or(get_setting(db, OVERSTAY_ENABLED_KEY),
                            _env_bool("OVERSTAY_AUTO_CHARGE_ENABLED")),
        "grace_minutes": max(0, _as_int(get_setting(db, OVERSTAY_GRACE_KEY),
                                        _as_int(os.getenv("OVERSTAY_GRACE_MINUTES"), 60))),
        "sweep_interval_minutes": max(1, _as_int(get_setting(db, OVERSTAY_INTERVAL_KEY),
                                                 _as_int(os.getenv("OVERSTAY_SWEEP_INTERVAL_MINUTES"), 15))),
        "max_auto_days": max(1, _as_int(get_setting(db, OVERSTAY_MAX_DAYS_KEY),
                                        _as_int(os.getenv("OVERSTAY_MAX_AUTO_DAYS"), 3))),
    }


# ---------------------------------------------------------------------------
# Extra person (v6l)
# ---------------------------------------------------------------------------
# v7q (owner): "each room has Hotel Building with a dropdown, values set in settings (normally 1,2,3),
# and Hotel Floor as another dropdown". The VALUE stays a number - it is written onto the key card
# (BBFFRR) - and may carry a name ("Main block"). Stored as JSON:
#   {"buildings": [{"value": 1, "name": "Main block"}], "floors": [{"value": 0, "name": "Ground"}, ...]}
ROOM_LAYOUT_KEY = "room_layout"


def _layout_list(raw, used):
    out, seen = [], set()
    for e in (raw or []):
        try:
            v = int(e.get("value"))
        except (TypeError, ValueError, AttributeError):
            continue
        if v in seen or not (1 <= v <= 99):
            continue
        seen.add(v)
        out.append({"value": v, "name": str(e.get("name") or "").strip()[:30]})
    for v in used:                         # a value a room uses is never missing from the list
        if v not in seen:
            out.append({"value": v, "name": ""})
            seen.add(v)
    return sorted(out, key=lambda x: x["value"])


def get_room_layout(db) -> dict:
    """Buildings and floors for the Rooms dropdowns and the desk housekeeping grid. Until the owner
    saves a layout it is built from the values the rooms already use (or 1 / 1 with no rooms)."""
    from models import Room
    used_b = sorted({int(b) for (b,) in db.query(Room.building).distinct().all() if b is not None})
    used_f = sorted({int(f) for (f,) in db.query(Room.floor).distinct().all() if f is not None})
    raw = get_setting(db, ROOM_LAYOUT_KEY)
    try:
        d = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        d = {}
    if not isinstance(d, dict):
        d = {}
    b = _layout_list(d.get("buildings"), used_b) or [{"value": 1, "name": ""}]
    f = _layout_list(d.get("floors"), used_f) or [{"value": 1, "name": ""}]
    return {"buildings": b, "floors": f, "used": {"buildings": used_b, "floors": used_f}}


def validate_room_layout(d) -> list:
    errs = []
    if not isinstance(d, dict):
        return ["expected an object with buildings and floors"]
    for key, label in (("buildings", "Building"), ("floors", "Floor")):
        items = d.get(key)
        if not isinstance(items, list) or not items:
            errs.append(f"add at least one {label.lower()}")
            continue
        seen = set()
        for e in items:
            try:
                v = int((e or {}).get("value"))
            except (TypeError, ValueError, AttributeError):
                errs.append(f"{label} numbers must be whole numbers")
                continue
            if not 1 <= v <= 99:
                errs.append(f"{label} {v}: must be 1-99 (it is written on the key card)")
            if v in seen:
                errs.append(f"{label} {v} is listed twice")
            seen.add(v)
            if len(str((e or {}).get("name") or "")) > 30:
                errs.append(f"{label} {v}: name too long (30 characters max)")
    return errs


def room_layout_names(db) -> tuple:
    """({building: name}, {floor: name}) - '' where no name was given."""
    lay = get_room_layout(db)
    return ({x["value"]: x["name"] for x in lay["buildings"]}, {x["value"]: x["name"] for x in lay["floors"]})


EXTRA_PERSON_KEY = "extra_person_charge"
EXTRA_PERSON_CHARGE_TYPE = "extra_person"


def get_extra_person_config(db) -> dict:
    """The one-time charge per extra person, by room type AC / non-AC.

    Both prices are BEFORE GST; `gst_percent` is added on top and the folio line carries that slab
    (the folio stores every rupee GST-inclusive, see utils/gst.py). 0 / 0 = not configured, and the
    desk says so instead of posting a free line."""
    raw = get_setting(db, EXTRA_PERSON_KEY)
    try:
        d = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        d = {}
    if not isinstance(d, dict):
        d = {}

    def _money(v):
        try:
            return round(max(0.0, float(v)), 2)
        except (TypeError, ValueError):
            return 0.0

    gst = _money(d.get("gst_percent"))
    return {"ac_amount": _money(d.get("ac_amount")),
            "non_ac_amount": _money(d.get("non_ac_amount")),
            "gst_percent": min(28.0, gst)}


def validate_extra_person_config(d) -> list[str]:
    errs = []
    if not isinstance(d, dict):
        return ["expected an object"]
    for k, label in (("ac_amount", "AC price"), ("non_ac_amount", "Non-AC price")):
        try:
            if float(d.get(k, 0)) < 0:
                errs.append(f"{label} must be >= 0")
        except (TypeError, ValueError):
            errs.append(f"{label} must be a number")
    try:
        if not (0 <= float(d.get("gst_percent", 0)) <= 28):
            errs.append("GST % must be 0-28")
    except (TypeError, ValueError):
        errs.append("GST % must be a number")
    return errs


def extra_person_unit_price(cfg: dict, is_ac: bool) -> tuple[float, float]:
    """(price before GST, price GST-inclusive) for one extra person in an AC / non-AC room."""
    base = float(cfg["ac_amount"] if is_ac else cfg["non_ac_amount"])
    return base, round(base * (1 + float(cfg["gst_percent"]) / 100.0), 2)


def allowed_issue_hours_window(db):
    """Parse the configured 'HH-HH' window -> (start, end); allowed = start <= hour < end."""
    try:
        a, b = get_fraud_config(db)["allowed_issue_hours"].split("-")
        start, end = int(a), int(b)
        if 0 <= start <= 24 and 0 <= end <= 24 and start < end:
            return start, end
    except (ValueError, AttributeError):
        pass
    return 6, 23


# Keys an admin may edit through PUT /complaints/config.
COMPLAINT_EDITABLE_KEYS = tuple(
    [COMPLAINT_SLA_RESPONSE_PREFIX + p for p in ("urgent", "high", "normal", "low")]
    + [COMPLAINT_SLA_RESOLVE_PREFIX + p for p in ("urgent", "high", "normal", "low")]
    + [COMPLAINT_ESCALATION_ENABLED_KEY, COMPLAINT_AUTO_COMPENSATION_ENABLED_KEY]
)

# Fallback SLA hours if a key is somehow missing (mirror the migration seeds).
# v6i: minutes. Same durations as before - 1/2/4/8 h to respond, 4/8/24/48 h to resolve.
_COMPLAINT_SLA_RESPONSE_DEFAULTS = {"urgent": 60, "high": 120, "normal": 240, "low": 480}
_COMPLAINT_SLA_RESOLVE_DEFAULTS = {"urgent": 240, "high": 480, "normal": 1440, "low": 2880}


def get_complaints_config(db) -> dict:
    """Typed guest-complaint config (prompt 18c slice 11): per-priority respond-by and resolve-by
    SLA hours (used to stamp due-times at create and drive the escalation sweep), whether SLA
    escalation is active, and whether compensation may auto-post (default off — compensation is an
    admin, reason-required, audited action)."""
    resp, res = {}, {}
    for p in ("urgent", "high", "normal", "low"):
        resp[p] = max(1, _as_int(get_setting(db, COMPLAINT_SLA_RESPONSE_PREFIX + p),
                                 _COMPLAINT_SLA_RESPONSE_DEFAULTS[p]))
        res[p] = max(1, _as_int(get_setting(db, COMPLAINT_SLA_RESOLVE_PREFIX + p),
                                _COMPLAINT_SLA_RESOLVE_DEFAULTS[p]))
    return {
        "sla_response_minutes": resp,
        "sla_resolve_minutes": res,
        "escalation_enabled": _as_bool(get_setting(db, COMPLAINT_ESCALATION_ENABLED_KEY, "true")),
        "auto_compensation_enabled": _as_bool(get_setting(db, COMPLAINT_AUTO_COMPENSATION_ENABLED_KEY, "false")),
    }


# Keys an admin may edit through PUT /portal/config.
PORTAL_EDITABLE_KEYS = (
    GUEST_PORTAL_ENABLED_KEY, PORTAL_ROOM_SERVICE_ENABLED_KEY, PORTAL_WIFI_ENABLED_KEY,
    PORTAL_WAKEUP_ENABLED_KEY, PORTAL_CAB_ENABLED_KEY, PORTAL_CONTACTLESS_CHECKOUT_ENABLED_KEY,
    WIFI_SSID_KEY, WIFI_VOUCHER_MODE_KEY,
)


def get_portal_config(db) -> dict:
    """Typed guest-portal config (prompt 18d slice 10): the master on/off, the per-feature toggles
    the in-room QR page reads to decide what to show, and the WiFi SSID + voucher mode. `enabled`
    is the master gate — when false the whole portal is off regardless of the feature toggles."""
    mode = (get_setting(db, WIFI_VOUCHER_MODE_KEY) or "auto").strip().lower()
    if mode not in ("auto", "manual"):
        mode = "auto"
    return {
        "enabled": _as_bool(get_setting(db, GUEST_PORTAL_ENABLED_KEY, "true")),
        "room_service_enabled": _as_bool(get_setting(db, PORTAL_ROOM_SERVICE_ENABLED_KEY, "true")),
        "wifi_enabled": _as_bool(get_setting(db, PORTAL_WIFI_ENABLED_KEY, "true")),
        "wakeup_enabled": _as_bool(get_setting(db, PORTAL_WAKEUP_ENABLED_KEY, "true")),
        "cab_enabled": _as_bool(get_setting(db, PORTAL_CAB_ENABLED_KEY, "true")),
        "contactless_checkout_enabled": _as_bool(get_setting(db, PORTAL_CONTACTLESS_CHECKOUT_ENABLED_KEY, "true")),
        "wifi_ssid": (get_setting(db, WIFI_SSID_KEY, "") or "").strip(),
        "wifi_voucher_mode": mode,
    }


# =====================================================================
# Editable option-lists / taxonomies + printed text (F-A settings backbone).
# The owner-facing category families below were hard-coded as Pydantic regexes in
# schemas.py. They now live here as JSON lists so an admin can add/rename options
# WITHOUT a redeploy. The schemas were loosened to a slug pattern; list membership
# is enforced in the create endpoints via validate_category(). Defaults mirror the
# original regex values, so a fresh DB behaves exactly as before.
# =====================================================================
CATEGORY_FAMILIES = {
    "expense":     ["supplies", "staff", "vendor", "misc"],
    "maintenance": ["electrical", "plumbing", "carpentry", "appliance", "lock", "other"],
    "complaint":   ["cleanliness", "noise", "maintenance", "service", "billing", "amenities", "staff", "other"],
    "menu":        ["food", "beverage", "snack", "service"],
    # Backlog v2 FE-6 — the last two hard-coded option lists in the web admin
    # (Inventory.jsx and Vendors.jsx each shipped their own array).
    "stock":       ["minibar", "toiletries", "linen", "supplies", "fnb", "cleaning", "other"],
    "vendor":      ["laundry", "lock_amc", "linen", "electrical", "plumbing", "it",
                    "fnb", "security", "other"],
    # v3 item 2 — the remaining hard-coded desk dropdowns. Defaults mirror the C# arrays
    # in ReceptionApp exactly, so an untouched install behaves byte-for-byte as before.
    "id_type":     ["aadhaar", "passport", "driving_licence", "voter_id", "other"],
    "booking_source": ["walk_in", "frontdesk", "agent", "makemytrip", "goibibo",
                       "booking_com", "agoda", "yatra", "other_ota", "other"],
    # Subset of booking_source. Exists so the desk's "is this an OTA booking?" flag stays
    # in sync with the source list instead of being a second hard-coded array.
    "ota_source":  ["makemytrip", "goibibo", "booking_com", "agoda", "yatra", "other_ota"],
    "charge_type": ["food", "misc", "minibar", "laundry", "extra_bed"],
    "priority":    ["low", "normal", "high", "urgent"],
    # v4b8: who cleaned / who inspected, as editable NAME lists. Deliberately names rather
    # than user accounts, so a contract cleaner can be recorded without creating them a login.
    # ⚠️ Parallel to the login-derived name from HousekeepingTask.assigned_to — see
    # housekeeping.inspect_room. One is "which login did the work", this is "whose name goes
    # on the sheet". The store, endpoints and validator are already generic, so adding the
    # families here is all that is needed server-side.
    "cleaned_by":   ["housekeeping_team"],
    "inspected_by": ["housekeeping_team"],
    # NOT here, deliberately — these look like dropdowns but are contracts, and an admin
    # adding a value would break money handling or the encoder rather than add a label:
    #   payment / refund / collect method -> Payment.method, the cash-drawer gate
    #     (payments.py) and the four hard-coded buckets in reports.py.
    #   staff card scope -> the StaffCardScope enum the 32-bit encoder DLL accepts; a card
    #     type the lock firmware does not implement cannot be cut.
    #   bill-to scope -> a client-side behaviour switch (which lines to bill), not data.
}
_CATEGORY_KEY_PREFIX = "categories_"     # + family; stored as a JSON array of slugs
_SLUG_RE = re.compile(r"^[a-z0-9_]{2,40}$")

# Folio charge types the reports layer treats specially (reports.py `sales_by_date` splits
# room revenue out and skips payment/discount rows). They are POSTED BY THE SYSTEM, never
# chosen from the desk dropdown, so they must never enter the editable `charge_type` family
# — an admin adding "room" there would silently corrupt every revenue report.
RESERVED_CHARGE_TYPES = ("room", "payment", "discount")

# Families that must stay a subset of another family: {family: parent_family}.
SUBSET_FAMILIES = {"ota_source": "booking_source"}

# Registration-slip rules/terms printed on the guest reg-slip (FE-2). Admin-editable text.
REGISTRATION_RULES_KEY = "registration_rules_text"
_REGISTRATION_RULES_DEFAULT = (
    "1. Check-out time is 24 hours from the time of check-in unless otherwise agreed.\n"
    "2. The room key-card must be returned at check-out; a lost/unreturned card is chargeable.\n"
    "3. A valid government photo ID is mandatory for every guest staying in the room.\n"
    "4. The hotel is not responsible for cash/valuables not deposited at the reception.\n"
    "5. Guests are liable for any damage to hotel property during their stay."
)


def _clean_slug(v) -> str | None:
    """Normalise a user-supplied category to a safe slug, or None if unusable."""
    s = str(v or "").strip().lower().replace(" ", "_").replace("-", "_")
    return s if _SLUG_RE.match(s) else None


def get_category_list(db, family: str) -> list:
    """Configured option-list for a category family, else its seed default. Always non-empty."""
    default = CATEGORY_FAMILIES.get(family, [])
    raw = get_setting(db, _CATEGORY_KEY_PREFIX + family)
    if raw:
        try:
            items = [c for c in (json.loads(raw) or []) if isinstance(c, str) and _SLUG_RE.match(c)]
            if items:
                return items
        except (ValueError, TypeError):
            pass
    return list(default)


def get_all_category_lists(db) -> dict:
    """{family: [slugs]} for every editable family (current value or default)."""
    return {fam: get_category_list(db, fam) for fam in CATEGORY_FAMILIES}


def set_category_list(db, family: str, items, user=None, commit=False) -> list:
    """Replace a family's option-list. Slugs are cleaned/deduped and must stay non-empty."""
    if family not in CATEGORY_FAMILIES:
        raise ValueError(f"Unknown category family: {family}")
    cleaned, seen = [], set()
    for it in (items or []):
        s = _clean_slug(it)
        if s and s not in seen:
            seen.add(s)
            cleaned.append(s)
    if not cleaned:
        raise ValueError("A category list cannot be empty.")
    if family == "charge_type":
        clash = [c for c in cleaned if c in RESERVED_CHARGE_TYPES]
        if clash:
            raise ValueError(
                f"{', '.join(clash)} {'are' if len(clash) > 1 else 'is'} reserved for system-posted "
                f"lines and cannot be a manual charge type.")
    parent = SUBSET_FAMILIES.get(family)
    if parent:
        allowed = get_category_list(db, parent)
        extra = [c for c in cleaned if c not in allowed]
        if extra:
            raise ValueError(
                f"{', '.join(extra)} must first exist in the {parent} list "
                f"(it currently holds: {', '.join(allowed)}).")
    set_setting(db, _CATEGORY_KEY_PREFIX + family, json.dumps(cleaned), user=user, commit=commit)
    return cleaned


def validate_category(db, family: str, value: str) -> str:
    """Return the normalised value if it's in the family's configured list, else raise 422.
    Called by create endpoints after their schema loosened its regex to a plain slug."""
    from fastapi import HTTPException
    allowed = get_category_list(db, family)
    v = (value or "").strip().lower()
    if v in allowed:
        return v
    raise HTTPException(
        status_code=422,
        detail=f"'{value}' is not a valid {family} category. Allowed: {', '.join(allowed)}")


def get_registration_rules(db) -> str:
    """Admin-editable rules/terms text printed on the guest registration slip (FE-2)."""
    return (get_setting(db, REGISTRATION_RULES_KEY, _REGISTRATION_RULES_DEFAULT) or "").strip()
