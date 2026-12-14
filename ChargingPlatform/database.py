"""
PlagSini EV — Database Models & Session

SQLAlchemy ORM models and session factory. Configured via DATABASE_URL env.

Models:
  - User, Wallet, WalletTransaction — user accounts and wallet
  - Charger, ChargingSession, MeterValue, Fault — OCPP charger data
  - Pricing, Payment, PaymentTransaction — billing
  - SupportTicket, TicketMessage, SupportStaff, StaffSession — support
  - OTPVerification, PaymentGatewayConfig, AuditLog — auth & audit

Usage:
    from database import SessionLocal, get_db, User, Charger
    db = SessionLocal()
    user = db.query(User).filter(User.email == "x@y.com").first()
"""
import hashlib
import os
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import (
    Boolean, Column, DateTime, Float, ForeignKey, Index, Integer, Numeric, String, Text,
    UniqueConstraint, create_engine, event, inspect as sa_inspect, text,
)
from sqlalchemy.orm import backref, declarative_base, relationship, sessionmaker

Base = declarative_base()


def _utcnow():
    """Timezone-safe replacement for deprecated datetime.utcnow()"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _now_myt():
    """Server clock as Malaysia wall time, naive — the session/meter convention."""
    return (datetime.now(timezone.utc) + timedelta(hours=8)).replace(tzinfo=None)


# ─── User & Wallet ────────────────────────────────────────────────────────
# User: App/mobile user; SupportStaff is separate for staff portal
class User(Base):
    __tablename__ = "users"
    
    id = Column(Integer, primary_key=True, index=True)
    email = Column(String(255), unique=True, index=True, nullable=False)
    phone = Column(String(20), unique=True, index=True, nullable=True)
    password_hash = Column(String(255), nullable=False)
    
    # Profile info
    name = Column(String(255), default="")
    avatar_url = Column(String(500), nullable=True)
    
    # Status & Role
    is_active = Column(Boolean, default=True)
    is_verified = Column(Boolean, default=False)
    is_admin = Column(Boolean, default=False)  # Admin flag for dashboard access
    
    # Security: track failed login attempts
    failed_login_attempts = Column(Integer, default=0)
    locked_until = Column(DateTime, nullable=True)
    
    # Timestamps
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)
    last_login = Column(DateTime, nullable=True)
    
    # Relationships
    wallet = relationship("Wallet", back_populates="user", uselist=False)
    wallet_transactions = relationship("WalletTransaction", back_populates="user")
    vehicles = relationship("Vehicle", back_populates="user")
    charger_reviews    = relationship("ChargerReview",    back_populates="user")
    charger_bookings   = relationship("ChargerBooking",   back_populates="user")
    push_subscriptions = relationship("PushSubscription", back_populates="user")
    
    def set_password(self, password: str):
        """Hash and set password using PBKDF2-SHA256 with 100k iterations."""
        salt = secrets.token_hex(16)
        hash_obj = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 100000)
        self.password_hash = f"{salt}${hash_obj.hex()}"
    
    def verify_password(self, password: str) -> bool:
        """Verify password against hash."""
        try:
            salt, stored_hash = self.password_hash.split('$')
            hash_obj = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 100000)
            return hash_obj.hex() == stored_hash
        except (ValueError, AttributeError):
            return False

    def is_locked(self) -> bool:
        """Check if account is temporarily locked due to failed login attempts."""
        if self.locked_until and self.locked_until > _utcnow():
            return True
        return False

    def record_failed_login(self):
        """Increment failed login counter and lock if threshold reached."""
        self.failed_login_attempts = (self.failed_login_attempts or 0) + 1
        if self.failed_login_attempts >= 5:
            # Lock for 15 minutes after 5 failed attempts
            from datetime import timedelta
            self.locked_until = _utcnow() + timedelta(minutes=15)

    def reset_failed_logins(self):
        """Reset failed login counter on successful login."""
        self.failed_login_attempts = 0
        self.locked_until = None


# Wallet: One per user; balance in MYR (Numeric for precision)
class Wallet(Base):
    __tablename__ = "wallets"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), unique=True, nullable=False)
    
    # Use Numeric(12,2) for precise currency — no floating point errors
    balance = Column(Numeric(12, 2), default=Decimal("0.00"))  # Current balance in MYR
    points = Column(Integer, default=0)   # Reward points
    currency = Column(String(10), default="MYR")
    
    # Timestamps
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)
    
    # Relationships
    user = relationship("User", back_populates="wallet")
    transactions = relationship("WalletTransaction", back_populates="wallet")


class WalletTransaction(Base):
    __tablename__ = "wallet_transactions"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    wallet_id = Column(Integer, ForeignKey("wallets.id"), nullable=False)
    
    # Transaction type: topup, charge_payment, refund, points_earned, points_redeemed
    transaction_type = Column(String(50), nullable=False)
    
    # Amount details — Numeric for precision
    amount = Column(Numeric(12, 2), nullable=False)  # Positive for credit, negative for debit
    balance_before = Column(Numeric(12, 2), nullable=False)
    balance_after = Column(Numeric(12, 2), nullable=False)
    
    # Points (if applicable)
    points_amount = Column(Integer, default=0)
    points_before = Column(Integer, default=0)
    points_after = Column(Integer, default=0)
    
    # Reference to charging session (if applicable)
    session_id = Column(Integer, ForeignKey("charging_sessions.id"), nullable=True)
    
    # Idempotency key — prevents duplicate transactions
    idempotency_key = Column(String(100), unique=True, nullable=True, index=True)
    
    # Payment gateway info (for top-ups)
    payment_method = Column(String(50), nullable=True)  # fpx, tng, grabpay, card
    payment_gateway = Column(String(50), nullable=True)  # billplz, stripe
    gateway_reference = Column(String(255), nullable=True)
    
    # Status
    status = Column(String(50), default="completed")  # pending, completed, failed, refunded
    
    # Description
    description = Column(Text, nullable=True)
    
    # Timestamps
    created_at = Column(DateTime, default=_utcnow)
    
    # Relationships
    user = relationship("User", back_populates="wallet_transactions")
    wallet = relationship("Wallet", back_populates="transactions")


class Vehicle(Base):
    """User's registered vehicles"""
    __tablename__ = "vehicles"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    
    # Vehicle info
    plate_number = Column(String(20), nullable=True)
    brand = Column(String(100), nullable=True)  # Tesla, BYD, etc.
    model = Column(String(100), nullable=True)  # Model 3, Atto 3, etc.
    year = Column(Integer, nullable=True)
    
    # EV specs
    battery_capacity_kwh = Column(Float, nullable=True)  # e.g., 60 kWh
    connector_type = Column(String(50), nullable=True)   # Type 2, CCS, CHAdeMO
    
    # Status
    is_primary = Column(Boolean, default=False)
    
    # Timestamps
    created_at = Column(DateTime, default=_utcnow)
    
    # Relationships
    user = relationship("User", back_populates="vehicles")


# ==================== OTP VERIFICATION ====================

class PushSubscription(Base):
    """Browser Web Push subscriptions for PWA notifications."""
    __tablename__ = "push_subscriptions"

    id         = Column(Integer, primary_key=True, index=True)
    user_id    = Column(Integer, ForeignKey("users.id"), nullable=True)
    endpoint   = Column(String(512), nullable=False, unique=True)  # VARCHAR for MySQL UNIQUE index
    p256dh     = Column(Text, nullable=False)   # browser public key
    auth       = Column(Text, nullable=False)   # auth secret
    user_agent = Column(String(255), nullable=True)
    created_at = Column(DateTime, default=_utcnow)

    user = relationship("User", back_populates="push_subscriptions")


class PaymentTerminal(Base):
    """Self-service payment kiosk mounted at a charging station.

    A tablet (or dedicated POS in future) running the terminal kiosk
    web page. User picks a charger on screen → TNG QR shown → user
    scans with TNG app on phone → backend triggers OCPP RemoteStart.

    One terminal can be assigned multiple chargers (a 4-bay location
    uses one terminal for all four).
    """
    __tablename__ = "payment_terminals"

    id              = Column(Integer, primary_key=True, index=True)
    device_id       = Column(String(64), nullable=False, unique=True, index=True)
    api_key         = Column(String(128), nullable=False)
    display_name    = Column(String(128), nullable=False)
    location_label  = Column(String(256), nullable=True)
    location_lat    = Column(Numeric(10, 7), nullable=True)
    location_lng    = Column(Numeric(10, 7), nullable=True)
    status          = Column(String(16), nullable=False, default="active")  # active|offline|disabled
    test_mode       = Column(Boolean, nullable=False, default=False)         # skip TNG; fake-pay after 5s then RemoteStart
    # TNG extendInfo fields — sent to TNGD with every OrderCode Create request.
    shop_name       = Column(String(128), nullable=True)
    brand           = Column(String(128), nullable=True)
    street          = Column(String(256), nullable=True)
    city            = Column(String(64),  nullable=True)
    state           = Column(String(64),  nullable=True)
    postcode        = Column(String(16),  nullable=True)
    mcc             = Column(String(8),   nullable=True)
    last_heartbeat  = Column(DateTime, nullable=True)
    notes           = Column(Text, nullable=True)
    created_at      = Column(DateTime, default=_utcnow)
    updated_at      = Column(DateTime, default=_utcnow, onupdate=_utcnow)


class TerminalCharger(Base):
    """Assignment of chargers to terminals (many-to-many)."""
    __tablename__ = "terminal_chargers"

    terminal_id   = Column(Integer, ForeignKey("payment_terminals.id", ondelete="CASCADE"), primary_key=True, index=True)
    charger_id    = Column(Integer, ForeignKey("chargers.id", ondelete="CASCADE"), primary_key=True, index=True)
    display_order = Column(Integer, nullable=False, default=0)
    created_at    = Column(DateTime, default=_utcnow)


class Notification(Base):
    """In-app notification feed (per-user).

    Created by app events: session complete, top-up success, low balance,
    booking reminders, system broadcasts. Read by the AppEV notifications
    screen and the bell-badge unread count.
    """
    __tablename__ = "notifications"

    id          = Column(Integer, primary_key=True, index=True)
    user_id     = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    type        = Column(String(32), nullable=False)   # 'success'|'wallet'|'promo'|'info'|'reward'|'warning'
    title       = Column(String(120), nullable=False)
    message     = Column(Text, nullable=False)
    related_id  = Column(String(64), nullable=True)    # session id, txn id, charger id, etc.
    is_read     = Column(Boolean, default=False, nullable=False, index=True)
    created_at  = Column(DateTime, default=_utcnow, index=True)


class OTPVerification(Base):
    """Store OTP codes for email verification during registration."""
    __tablename__ = "otp_verifications"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String(255), index=True, nullable=False)
    otp_code = Column(String(6), nullable=False)
    is_verified = Column(Boolean, default=False)
    attempts = Column(Integer, default=0)  # Track failed attempts
    expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, default=_utcnow)

    def is_expired(self) -> bool:
        return _utcnow() > self.expires_at


# ==================== CHARGER & SESSIONS ====================

# The tenant a charger has before anyone has decided which fleet it belongs
# to. A sentinel string rather than NULL: the column is nullable=False and
# roughly thirty places read `charger.tenant` expecting a string, so NULL
# would turn one billing bug into a scatter of AttributeErrors. It matches
# no row in the tenants table, so a per-tenant report or invoice cannot pick
# it up by accident, which is the whole point.
UNASSIGNED_TENANT = "unassigned"


def tenant_is_assigned(charger) -> bool:
    """True when somebody has decided which fleet this charger bills to.

    Read this rather than comparing to the sentinel at a call site, so the
    sentinel's spelling stays in one place.
    """
    tenant = getattr(charger, "tenant", None)
    return bool(tenant) and tenant != UNASSIGNED_TENANT


class Charger(Base):
    __tablename__ = "chargers"
    
    id = Column(Integer, primary_key=True, index=True)
    charge_point_id = Column(String(255), unique=True, index=True, nullable=False)
    vendor = Column(String(255))
    model = Column(String(255))
    firmware_version = Column(String(255))
    status = Column(String(50), default="offline")  # online, offline
    availability = Column(String(50), default="unknown")  # available, charging, faulted, unavailable
    # Per-connector OCPP status as a JSON string, e.g. {"1": "available", "2": "faulted"}.
    # `availability` above stays as the derived "best usable" status for backward compat.
    connector_status = Column(Text, nullable=True)
    # When anything a roaming partner can see about this charger last changed:
    # its connector status, its address, its tariff. Locations and Tariffs are
    # filtered on it for the same reason sessions are.
    last_updated = Column(DateTime, nullable=True, index=True)
    last_heartbeat = Column(DateTime)
    created_at = Column(DateTime, default=_utcnow)
    
    # Configuration parameters (matching SteVe OCPP)
    number_of_connectors = Column(Integer, default=1)
    # When true, number_of_connectors is the operator's word and the
    # charger's own reports cannot raise it. DC3001 announces a second
    # gun it does not physically have, and the auto-grow below had no
    # way to be told otherwise.
    connectors_locked = Column(Boolean, nullable=False, default=False, server_default='0')
    heartbeat_interval = Column(Integer, default=7200)  # 2 hours default
    meter_value_sample_interval = Column(Integer, default=10)  # 10 seconds
    transaction_message_attempts = Column(Integer, default=3)
    transaction_message_retry_interval = Column(Integer, default=120)  # 2 minutes

    # Physical / location info (set via admin API or directly in DB)
    location = Column(String(500), nullable=True)        # Human-readable address
    # OCPI models an address in parts, and we only ever had the street line.
    # City and postcode came from OCPI_LOCATION_CITY / OCPI_LOCATION_POSTAL,
    # one value for the whole platform, so every published charger claimed to
    # be in Kuala Lumpur 50000 however far from it the coordinates pointed.
    # NULL falls back to those settings, which is what every charger did
    # before these columns existed.
    city = Column(String(100), nullable=True)
    postal_code = Column(String(20), nullable=True)
    latitude = Column(Float, nullable=True)
    longitude = Column(Float, nullable=True)
    connector_type = Column(String(100), nullable=True)  # e.g. "Type 2", "CCS2", "CHAdeMO"
    max_power_kw = Column(Float, nullable=True)          # e.g. 7.4, 22, 50

    # OCPP version negotiated on the WebSocket handshake ("1.6" or "2.0.1"),
    # recorded on every connect. Persisted rather than read live so the
    # dashboard can still say what a charger speaks while it is offline.
    ocpp_version = Column(String(16), nullable=True)

    # How the charger presented credentials on its last handshake, and whether
    # they would be accepted if enforcement were switched on. Enforcement is
    # currently off fleet-wide and cannot be enabled blind — a charger that
    # sends nothing would drop the moment it reconnects. Recording the verdict
    # here turns "can we turn auth on yet" into something readable on the
    # dashboard instead of a log-grepping exercise.
    auth_method = Column(String(48), nullable=True)   # e.g. "HTTP Basic", "query-string", "none"
    auth_ok = Column(Boolean, nullable=True)          # True = would pass enforcement

    # How the charger reaches the internet. OCPP 1.6 BootNotification carries
    # the SIM's ICCID and IMSI when there is a modem, and 2.0.1 carries them
    # under chargingStation.modem; both were being dropped. A charger that
    # sends neither is not thereby on WiFi (plenty of firmware simply omits
    # them), so `connectivity_override` lets an operator say what it really
    # uses: "cellular", "wifi" or "ethernet". See connectivity.py.
    iccid = Column(String(32), nullable=True)
    imsi = Column(String(20), nullable=True)
    connectivity_override = Column(String(16), nullable=True)
    # Where the last WebSocket came from, as the charger's public address.
    last_remote_ip = Column(String(64), nullable=True)

    # Whether this charger is published over OCPI to roaming partners.
    #   True  → publish to roaming partners, including while offline
    #   False → never publish
    #   None  → never set; treated as False
    # None used to mean "decide from heartbeat age", which published any
    # charger that had checked in recently. That is how three Proton home
    # chargers reached Voltality. Publication is opt-in now: see _publishable
    # in ocpi/router.py, which requires True outright.
    #
    # A charger created from a BootNotification therefore starts hidden, and
    # since 2026-11-18 it starts explicitly False rather than None, so the
    # dashboard shows a deliberate "hidden" instead of an ambiguous blank.
    is_public = Column(Boolean, nullable=True)

    # Friendly metadata (Jeffrey spec: charging point name, supported vehicle)
    name = Column(String(255), nullable=True)            # e.g. "Bangsar Mall L2 Bay 3"
    supported_vehicle = Column(String(255), nullable=True)  # e.g. "Tesla, BYD, Ora — Type 2"

    # Pricing — RM per kWh charged. Default RM 0.10/kWh for testing/staging.
    # Production tariffs typically RM 0.80–1.50/kWh. Editable per-charger via admin UI.
    #
    # PHASE 2 MIGRATION PATH (when fleet ≥ 5 chargers):
    #   1. Create `tariff_plans` table (id, name, rate_per_kwh, description)
    #      Seed with: "DC Standard 30-50kW" (1.20), "DC Fast 60-150kW" (1.50), etc.
    #   2. Add `tariff_plan_id` FK column on chargers (nullable).
    #   3. Resolution order in billing code: plan rate (if set) → tariff_per_kwh override → 0.10 fallback.
    #   4. Per-charger tariff_per_kwh stays as PREMIUM-LOCATION OVERRIDE.
    # Dual-gun chargers don't need schema changes — each connector_id is a separate
    # OCPP transaction with its own energy_kwh_limit, auto-stop fires independently.
    tariff_per_kwh = Column(Numeric(8, 4), nullable=False, default=Decimal("0.10"))

    # Operator-initiated maintenance flag — independent of OCPP availability.
    # Set via /api/admin/charger/{id}/disable. While true, /pay page rejects new
    # transactions with 503 + reason regardless of OCPP state. Survives charger
    # disconnect (DB-level), so we can disable a crashed/offline unit too.
    maintenance_mode = Column(Boolean, default=False, nullable=False)
    maintenance_reason = Column(String(255), nullable=True)
    maintenance_started_at = Column(DateTime, nullable=True)
    maintenance_started_by = Column(String(100), nullable=True)  # admin username/email

    # Idle-fee config (post-charge penalty for occupying bay after charging done).
    # Disabled by default so new chargers don't surprise customers; ops opts in
    # per charger via /admin. Rate = RM/min, grace = minutes after charge complete
    # before the meter starts.
    idle_fee_enabled = Column(Boolean, nullable=False, default=False)
    idle_fee_per_min = Column(Numeric(6, 2), nullable=False, default=Decimal("0.40"))
    idle_grace_minutes = Column(Integer, nullable=False, default=15)

    # Partner fleet ownership — scopes which partner API key can control this charger.
    # Matches env PARTNER_OWNER_ID on the calling side. NULL = not owned by any partner
    # (available to admin + TNG walk-up flow only, partner endpoints will 403).
    # Example values: "PERODUA_MY_PUB", "PERODUA_SANDBOX".
    partner_owner_id = Column(String(50), nullable=True, index=True)

    # Tenant — the fleet operator this charger reports to. Coarser-grained than
    # partner_owner_id (which identifies an individual owner within a tenant).
    # Drives the admin dashboard's global tenant filter + per-tenant reporting.
    # Seed values: "czero-tng" (walk-up + TNG), "perodua" (Perodua public network).
    # Not FK'd — free-form string so new tenants can be added by seeding.
    #
    # The default is UNASSIGNED_TENANT, deliberately not a real fleet. It used
    # to be "czero-tng", which is Touch 'n Go's: a charger that connected
    # before anyone configured it put its energy on a roaming partner's
    # invoice, silently. One charger a week was a nuisance someone caught; at
    # fifty a week during a Perodua rollout it is a billing dispute with a
    # partner. An unassigned charger refuses to charge instead — see
    # tenant_is_assigned, and its three call sites in on_authorize (both OCPP
    # versions), start_charging and quick_pay.
    tenant = Column(String(50), nullable=False,
                    default=UNASSIGNED_TENANT, server_default=UNASSIGNED_TENANT,
                    index=True)

    # Whether energy from this charger is real revenue at all.
    #
    # False marks a device that is not ours to bill for: a partner's own
    # simulator, a bench rig, a demo unit. VOLTALITYTEST1 is the case this
    # exists for. It is Voltality's simulator running on a Macbook, so a
    # charge on it moved no electricity through any charger of ours, and six
    # of its sessions reached a Touch 'n Go settlement in November.
    #
    # Deliberately NOT the same thing as is_public. Roaming visibility says
    # whether a partner may see the charger, and VOLTALITYTEST1 is visible
    # again right now because Voltality asked for it back for UAT. Visible
    # and billable are different questions, and tying them together would
    # mean every UAT request silently reopened the billing hole.
    billable = Column(Boolean, nullable=False, default=True,
                      server_default=text("1"), index=True)

    # Relationships
    sessions = relationship("ChargingSession", back_populates="charger")
    meter_values = relationship("MeterValue", back_populates="charger")
    faults = relationship("Fault", back_populates="charger")
    maintenance_records = relationship("MaintenanceRecord", back_populates="charger")
    reviews  = relationship("ChargerReview",  back_populates="charger")
    bookings = relationship("ChargerBooking", back_populates="charger")


class PartnerAPIKey(Base):
    """Registered partner keys for the /api/partner/* server-to-server API.

    Raw keys are never stored — only the SHA-256 hex digest, so an attacker with
    read access to this table cannot forge a valid header. Partners identify by
    hitting the API with the raw key; we hash the header and look it up here.
    """
    __tablename__ = "partner_api_keys"

    id = Column(Integer, primary_key=True, index=True)
    partner_name = Column(String(50), unique=True, nullable=False, index=True)
    key_hash = Column(String(64), unique=True, nullable=False, index=True)  # sha256 hex
    active = Column(Boolean, nullable=False, default=True, index=True)
    notes = Column(String(255), nullable=True)  # e.g. "Perodua P2 Superapp — issued 2026-07-10"

    # Tenant this key is scoped to. NULL = no restriction (backwards compatible
    # for existing partners). When set, the guard rejects any request touching a
    # charger whose chargers.tenant does not match this value. Prevents a partner
    # from accidentally driving OCPP commands on another operator's fleet.
    controls_tenant = Column(String(50), nullable=True, index=True)

    created_at = Column(DateTime, nullable=False, default=_utcnow)
    revoked_at = Column(DateTime, nullable=True)
    last_used_at = Column(DateTime, nullable=True)


class ChargerConnectionEvent(Base):
    """
    One row per WebSocket connect, disconnect or BootNotification.

    Connection drops were visible only in the container log, which is capped
    and rotated, so "how often does this charger lose its link" could not be
    answered for more than a day or two back, and not at all from the
    dashboard. A charger on a weak SIM signal was seen dropping every two
    minutes with close code 1006 while looking "online" in between.

    Times are UTC, like heartbeats and faults. `duration_seconds` is how long
    the connection that just closed had lasted (on "disconnected") or how long
    the charger had been gone (on "connected"), so the log reads without
    arithmetic. Rows older than 30 days are pruned (connectivity.py).
    """
    __tablename__ = "charger_connection_events"

    id = Column(Integer, primary_key=True, index=True)
    charge_point_id = Column(String(255), nullable=False)
    event = Column(String(16), nullable=False)        # connected | disconnected | boot
    at = Column(DateTime, nullable=False, default=_utcnow)
    close_code = Column(Integer, nullable=True)       # WebSocket close code on disconnect
    close_reason = Column(String(255), nullable=True)
    remote_ip = Column(String(64), nullable=True)
    duration_seconds = Column(Integer, nullable=True)
    detail = Column(String(255), nullable=True)

    __table_args__ = (Index("ix_conn_events_cp_at", "charge_point_id", "at"),)


class VendorAccount(Base):
    """
    A charger manufacturer's login to the vendor test portal (/vendor).

    Vendors integrating a new charger asked for "a test account", and the only
    login the dashboard had was an administrator's, which shows every charger,
    customer and payment on the platform. This is the narrow alternative: an
    account that sees and drives only the charge points listed on it.

    `charge_point_ids` is a comma-separated list rather than a join to
    chargers, because a pile ID has to be assignable before the charger has
    ever connected, which is exactly when a vendor needs the page.
    """
    __tablename__ = "vendor_accounts"

    id = Column(Integer, primary_key=True, index=True)
    company = Column(String(120), nullable=False)
    contact_name = Column(String(120), nullable=True)
    email = Column(String(255), unique=True, nullable=False, index=True)
    password_hash = Column(String(255), nullable=False)
    charge_point_ids = Column(Text, nullable=False, default="")
    is_active = Column(Boolean, nullable=False, default=True)
    # NULL = no end date. Access stops at this instant (UTC) without anyone
    # having to remember to switch the account off after a test campaign.
    expires_at = Column(DateTime, nullable=True)
    notes = Column(String(255), nullable=True)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    last_login = Column(DateTime, nullable=True)

    def set_password(self, password: str):
        salt = secrets.token_hex(16)
        hash_obj = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 100000)
        self.password_hash = f"{salt}${hash_obj.hex()}"

    def check_password(self, password: str) -> bool:
        try:
            salt, stored_hash = self.password_hash.split("$", 1)
            hash_obj = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 100000)
            return secrets.compare_digest(hash_obj.hex(), stored_hash)
        except (ValueError, AttributeError):
            return False

    def charger_ids(self) -> list:
        return [c.strip() for c in (self.charge_point_ids or "").split(",") if c.strip()]

    def is_usable(self) -> bool:
        if not self.is_active:
            return False
        return self.expires_at is None or self.expires_at > _utcnow()


class VendorSession(Base):
    """Login sessions for the vendor portal, in the database like StaffSession
    so a deploy does not sign every vendor out."""
    __tablename__ = "vendor_sessions"

    id = Column(Integer, primary_key=True, index=True)
    vendor_id = Column(Integer, ForeignKey("vendor_accounts.id", ondelete="CASCADE"), nullable=False, index=True)
    token = Column(String(128), unique=True, nullable=False, index=True)
    expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, nullable=False, default=_utcnow)


class OcppMessageLog(Base):
    """
    Raw OCPP frames for chargers under vendor test (ocpp_trace.py).

    Only chargers assigned to a vendor account are recorded, so this stays a
    few rows a minute rather than the whole fleet's traffic. Times are UTC.
    `action` is filled in on replies as well, from the call they answer, so
    the log reads without matching message ids by hand. Pruned after 14 days.
    """
    __tablename__ = "ocpp_message_log"

    id = Column(Integer, primary_key=True, index=True)
    charge_point_id = Column(String(255), nullable=False)
    at = Column(DateTime, nullable=False, default=_utcnow)
    direction = Column(String(3), nullable=False)     # in = from charger, out = to charger
    message_type = Column(Integer, nullable=True)     # 2 Call, 3 CallResult, 4 CallError
    unique_id = Column(String(64), nullable=True)
    action = Column(String(64), nullable=True)
    payload = Column(Text, nullable=True)             # the frame as sent, truncated

    __table_args__ = (Index("ix_ocpp_msg_cp_id", "charge_point_id", "id"),)


class ChargingSession(Base):
    __tablename__ = "charging_sessions"
    
    id = Column(Integer, primary_key=True, index=True)
    charger_id = Column(Integer, ForeignKey("chargers.id"))
    transaction_id = Column(Integer, unique=True, index=True, nullable=False)
    # OCPP 2.0.1 lets the *charger* mint the transaction id, and it is a string
    # (up to 36 chars) rather than the integer the Central System assigns in
    # 1.6. Rather than widen transaction_id — which every billing, metering,
    # idle-fee and OCPI query reads as an int — 2.0.1 sessions keep a generated
    # integer for internal use and record the charger's own id here. NULL for
    # every 1.6 session.
    ocpp_transaction_id = Column(String(64), nullable=True, index=True)
    # A roaming partner's own reference, sent with StartSession and echoed back
    # when it polls the session, so it can tie the two together. NULL for any
    # session we did not start on a partner's behalf.
    authorization_reference = Column(String(64), nullable=True)
    # Which roaming partner this session belongs to. NULL means it is ours: an
    # app user, a kiosk walk-in or a local RFID start. The OCPI Sessions and
    # CDRs endpoints filter on this, because without it every partner was
    # served every session on the platform, including our own customers'
    # phone numbers in cdr_token.uid.
    ocpi_partner_id = Column(Integer, ForeignKey("ocpi_partners.id"), nullable=True, index=True)
    connector_id = Column(Integer, nullable=True)  # OCPP StartTransaction connector
    # 2.0.1 addresses a socket as (evse_id, connector_id); 1.6 has only the
    # connector. NULL for 1.6 sessions.
    evse_id = Column(Integer, nullable=True)
    start_time = Column(DateTime, nullable=False)
    stop_time = Column(DateTime)
    energy_consumed = Column(Float, default=0.0)  # in kWh
    # OCPP meter readings (Wh) — authoritative for billing accuracy
    meter_start = Column(Integer, nullable=True)   # Wh at session start
    meter_stop = Column(Integer, nullable=True)    # Wh at session end (preferred over last MeterValues)
    stop_reason = Column(String(50), nullable=True)  # Local, Remote, EmergencyStop, PowerLoss, etc.
    # Who ended the charge: platform, charger or vehicle. The reason
    # above is what the charger said, and DC3001 answers "Other" both
    # when the driver stops from the car and when it finishes by itself.
    # Whether we asked for the stop is known only in the process that
    # asked, and only while it is in flight, so it is decided at
    # StopTransaction by ocpp_server.stop_initiator and kept here.
    stop_initiator = Column(String(16), nullable=True)
    status = Column(String(50), default="active")  # active, completed, stopped
    # Pre-paid quota (quick-pay flow): kWh purchased = paid_amount / tariff.
    # When energy delivered hits this, OCPP server auto-fires RemoteStopTransaction
    # so user never overshoots their paid amount → no balance/refund handling needed.
    energy_kwh_limit = Column(Float, nullable=True)
    auto_stopped = Column(Boolean, default=False)  # True once RemoteStop sent on quota hit
    user_id = Column(String(255), nullable=True)  # User identifier (phone, email, etc)
    payment_id = Column(Integer, ForeignKey("payments.id"), nullable=True)

    # Hold/refund flow (terminal kiosk):
    #   - energy_budget_rm = what the customer picked (e.g. RM 10) — auto-stop here
    #   - hold_amount_rm   = full deposit captured up-front (default RM 150, ops-tunable)
    #   - charge_complete_at = first time charger transitions to SuspendedEV/Finishing
    #   - idle_started_at  = same instant; we count idle minutes from this point
    #   - idle_minutes / idle_fee_amount = accrual after grace ends
    #   - refund_amount   = hold - actual_energy_cost - idle_fee, capped at >= 0
    #   - refund_status   = pending|sent|failed (TNG order.refund response)
    #   - refund_txn_ref  = our requestId for the TNG refund call (idempotency key)
    energy_budget_rm = Column(Numeric(8, 2), nullable=True)
    hold_amount_rm   = Column(Numeric(8, 2), nullable=True)
    charge_complete_at = Column(DateTime, nullable=True)
    idle_started_at  = Column(DateTime, nullable=True)
    # When the cable actually came out. Idle has to be billed up to this point,
    # not up to stop_time: a stop from the app or from a roaming partner closes
    # the transaction while the car stays plugged in, so measuring to stop_time
    # scored every remotely-stopped session as zero idle minutes however long
    # the bay stayed blocked. NULL on a stopped session means we are still
    # waiting for the connector to report Available.
    unplugged_at     = Column(DateTime, nullable=True)
    idle_minutes     = Column(Integer, nullable=False, default=0)
    idle_fee_amount  = Column(Numeric(8, 2), nullable=False, default=Decimal("0"))
    refund_amount    = Column(Numeric(8, 2), nullable=True)
    refund_status    = Column(String(32), nullable=True)
    refund_txn_ref   = Column(String(64), nullable=True)
    refund_at        = Column(DateTime, nullable=True)
    # The prices that applied when this session began, copied off the charger
    # at insert by _stamp_session_prices.
    #
    # A CDR is rebuilt from the session row every time a partner reads it, and
    # it used to take the rates from the charger as it stands today. Editing a
    # charger's price therefore rewrote every bill it had ever issued: session
    # 588 was published to Voltality at RM1.60 of parking, and raising the idle
    # rate to RM0.30 would have turned that same record into RM2.40 the next
    # time they pulled it. Our own terms promise the opposite, that a price
    # change "will never affect a session already in progress".
    #
    # Null on every row written before this existed, and the readers fall back
    # to the charger for those, which is exactly what they did before.
    # Which fleet the charge belonged to when it ran. The rate was already
    # frozen onto the session; the owner was not, so a report filtered by
    # tenant read `chargers.tenant` as it stands today and every past session
    # of a charger followed it to its new fleet. Re-running last month's
    # invoice after a move returned different money. An invoice that has been
    # sent has to be reproducible.
    tenant_at_start             = Column(String(50), nullable=True, index=True)
    tariff_per_kwh_at_start     = Column(Numeric(8, 4), nullable=True)
    idle_fee_enabled_at_start   = Column(Boolean, nullable=True)
    idle_fee_per_min_at_start   = Column(Numeric(6, 2), nullable=True)
    idle_grace_minutes_at_start = Column(Integer, nullable=True)

    # Kept out of a roaming settlement by a human, with the reason recorded.
    #
    # The charger-level `billable` flag handles a device that is never ours
    # to bill for. This handles the other case: a real charge, on real
    # hardware, through a real partner, that both sides nonetheless agree
    # was a test. Three of November's six Voltality sessions were go-live
    # testing on DC3001 on 25 November, indistinguishable in the data from a
    # paying customer because they went through the production party.
    #
    # Settlement only. A session excluded here still appears in the fleet's
    # own internal report, because the energy did leave our charger and
    # hiding it would make the internal numbers lie. What it must not do is
    # reach another company's invoice.
    #
    # The note is not optional in practice: an exclusion nobody can explain
    # six months later is indistinguishable from an invoice being quietly
    # trimmed, which is exactly the accusation this has to survive.
    settlement_excluded = Column(Boolean, nullable=False, default=False,
                                 server_default=text("0"), index=True)
    settlement_exclusion_note = Column(String(255), nullable=True)
    settlement_excluded_at = Column(DateTime, nullable=True)
    settlement_excluded_by = Column(String(255), nullable=True)

    # When anything about this session last changed, in Malaysia wall time like
    # every other clock on this row. A roaming partner filters on it to decide
    # what to re-read, so it has to be a real stored value and not something
    # computed at render time: OCPI's date_from and date_to select on
    # last_updated, and you cannot put an expression in a WHERE clause that
    # depends on a subquery per row without the query falling apart.
    last_updated     = Column(DateTime, nullable=True, index=True)

    charger = relationship("Charger", back_populates="sessions")
    payment = relationship("Payment", back_populates="session")


class SystemSetting(Base):
    """Generic key/value store for ops-tunable knobs that shouldn't require
    a redeploy. Read via get_setting(); write via /admin endpoints."""
    __tablename__ = "system_settings"

    id          = Column(Integer, primary_key=True, index=True)
    key         = Column(String(64), nullable=False, unique=True, index=True)
    value       = Column(Text, nullable=True)
    description = Column(String(256), nullable=True)
    updated_at  = Column(DateTime, default=_utcnow, onupdate=_utcnow)


def get_setting(db, key: str, default=None):
    """Fetch a system_settings value. Always returns the raw string (or
    `default`) — callers cast as needed."""
    row = db.query(SystemSetting).filter(SystemSetting.key == key).first()
    if row is None or row.value is None:
        return default
    return row.value


def get_hold_amount_rm(db) -> float:
    """Convenience: deposit-per-session in RM. Defaults to 150.00 if the
    setting is missing or unparseable so the kiosk never breaks on a
    fresh deploy."""
    raw = get_setting(db, "payment_hold_amount_rm", "150")
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 150.0


class Payment(Base):
    __tablename__ = "payments"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(String(255), nullable=False, index=True)
    amount = Column(Numeric(12, 2), nullable=False)
    currency = Column(String(10), default="MYR")
    payment_method = Column(String(100))  # credit_card, e_wallet, qr_code, etc
    payment_status = Column(String(50), default="pending")  # pending, completed, failed, refunded
    payment_gateway = Column(String(100))  # stripe, paypal, etc
    gateway_transaction_id = Column(String(255))
    created_at = Column(DateTime, default=_utcnow)
    completed_at = Column(DateTime)
    
    session = relationship("ChargingSession", back_populates="payment")


class OcpiPartner(Base):
    """A roaming partner we have exchanged credentials with.

    The handshake gives us their versions URL and the token we must present
    when calling them. We used to log a truncated token and keep nothing, so
    we could receive their traffic but never initiate any of our own.
    """

    __tablename__ = "ocpi_partners"

    id = Column(Integer, primary_key=True, index=True)
    country_code = Column(String(2), nullable=False)
    party_id = Column(String(3), nullable=False)
    role = Column(String(16), nullable=True)
    business_name = Column(String(128), nullable=True)
    versions_url = Column(String(512), nullable=False)
    token = Column(String(256), nullable=False)  # secret: never log in full
    # OCPI calls these Token B and Token C. `token` above is Token B, what we
    # present when calling them. This is Token C, what they present to us, and
    # it is how we tell one caller from another. NULL falls back to the single
    # shared OCPI_TOKEN, which identifies nobody.
    token_inbound = Column(String(256), nullable=True)  # secret: never log in full
    registered_at = Column(DateTime, nullable=True)
    last_updated = Column(DateTime, nullable=True)
    # Where the settlement invoice is addressed. The credentials handshake
    # gives us a business name and nothing else, and a name on its own is not
    # an invoice a finance team can file. Newlines separate the lines as they
    # should print.
    billing_address = Column(String(512), nullable=True)
    # What this partner's roaming agreement discounts off the settlement, as
    # a percentage of each session.
    #
    # Voltality's Appendix A, signed 21 July 2026, is a flat 5% on "the net
    # revenue of each charging session ... including but not limited to fees
    # as calculated by energy consumed, time spent, parking costs, idling
    # fees ... and all taxes". So it comes off the session total, not off the
    # energy line, and it is applied per session rather than to the month's
    # sum, which is what the clause says and what makes each line provable.
    #
    # NULL means no discount has been recorded, and the settlement is drawn
    # at face value. That is the honest default in both directions: a partner
    # whose agreement nobody has read must not be quietly discounted, and one
    # whose agreement grants a discount must not be quietly billed the full
    # amount. Entering it is a deliberate act by whoever read the contract.
    settlement_discount_pct = Column(Numeric(5, 2), nullable=True)

    __table_args__ = (UniqueConstraint("country_code", "party_id", name="uq_ocpi_partner"),)


class Tenant(Base):
    """A fleet operator the dashboard can be scoped to.

    `chargers.tenant` holds the key rather than a foreign key, because it
    predates this table and is deliberately free-form: a charger can carry a
    key that was never registered here without breaking anything. This table
    exists so the list is editable from the dashboard instead of living in a
    hardcoded array in static/tenant.js, which is where it used to be.
    """

    __tablename__ = "tenants"

    id = Column(Integer, primary_key=True, index=True)
    # Matches chargers.tenant. Lowercase slug; changing it would orphan every
    # charger pointing at the old value, so the API refuses to rename.
    key = Column(String(50), unique=True, nullable=False, index=True)
    label = Column(String(120), nullable=False)
    # Short tag on the charger card, e.g. TNG or P2. Optional.
    badge = Column(String(12), nullable=True)
    hint = Column(String(255), nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    sort_order = Column(Integer, default=100, nullable=False)
    # A fleet that is being invoiced against a live contract. Moving a charger
    # into or out of one is refused unless the caller says outright that it
    # means to, because the move changes which fleet earns from that charger
    # from then on. It cannot change what a past invoice said: that is what
    # charging_sessions.tenant_at_start is for, and this flag is the second
    # guard rather than the one doing the work.
    billing_locked = Column(Boolean, default=False, nullable=False,
                            server_default="0")
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)


class Pricing(Base):
    __tablename__ = "pricing"
    
    id = Column(Integer, primary_key=True, index=True)
    charger_id = Column(Integer, ForeignKey("chargers.id"), nullable=True)  # None = default pricing
    price_per_kwh = Column(Numeric(8, 4), nullable=False, default=Decimal("0.5000"))  # RM per kWh
    price_per_minute = Column(Numeric(8, 4), default=Decimal("0.0000"))  # RM per minute
    minimum_charge = Column(Numeric(8, 2), default=Decimal("0.00"))  # Minimum amount
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=_utcnow)


class MeterValue(Base):
    __tablename__ = "meter_values"
    
    id = Column(Integer, primary_key=True, index=True)
    charger_id = Column(Integer, ForeignKey("chargers.id"))
    # Which gun the reading came from. MeterValues.req always carries
    # connectorId, but transactionId is optional — clock-aligned readings
    # arrive with no transaction at all. Without this column those readings
    # cannot be attributed to a gun on a multi-connector charger.
    connector_id = Column(Integer, nullable=True, index=True)
    transaction_id = Column(Integer, nullable=True)
    timestamp = Column(DateTime, default=_utcnow, nullable=False)
    voltage = Column(Float)  # in V
    current = Column(Float)  # in A
    power = Column(Float)  # kW — ocpp_server normalises W → kW on ingest
    total_kwh = Column(Float)  # in kWh
    # Vehicle state of charge, percent. Chargers have always reported
    # this; we simply never read it, so the dashboard could not show
    # what the charger's own screen shows.
    soc = Column(Float, nullable=True)
    
    charger = relationship("Charger", back_populates="meter_values")


class Fault(Base):
    __tablename__ = "faults"
    
    id = Column(Integer, primary_key=True, index=True)
    charger_id = Column(Integer, ForeignKey("chargers.id"))
    fault_type = Column(String(100), nullable=False)  # overcurrent, ground_fault, emergency_stop, cp_error
    message = Column(Text)
    timestamp = Column(DateTime, default=_utcnow, nullable=False)
    cleared = Column(Boolean, default=False)
    cleared_at = Column(DateTime)
    
    charger = relationship("Charger", back_populates="faults")


class ChargingSchedule(Base):
    """Scheduled charging sessions set by users via AppEV.
    Background worker checks every minute and triggers RemoteStart / RemoteStop
    at the configured times on matching days."""
    __tablename__ = "charging_schedules"

    id             = Column(Integer, primary_key=True, index=True)
    user_id        = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    charger_id     = Column(Integer, ForeignKey("chargers.id"), nullable=False, index=True)
    charge_point_id = Column(String(255), nullable=False, index=True)  # denormalized for fast worker lookup
    connector_id   = Column(Integer, default=1)
    id_tag         = Column(String(255), default="APP_USER")

    # Time stored as HH:MM (24h, Asia/Kuala_Lumpur local time)
    start_time     = Column(String(5), nullable=False)    # e.g. "23:00"
    stop_time      = Column(String(5), nullable=False)    # e.g. "06:00"

    # Days of week — comma-separated 0=Sunday..6=Saturday, or "daily"
    days_of_week   = Column(String(50), default="daily")

    enabled        = Column(Boolean, default=True)
    last_triggered_start = Column(DateTime, nullable=True)  # prevent double-trigger within same minute
    last_triggered_stop  = Column(DateTime, nullable=True)

    created_at     = Column(DateTime, default=_utcnow)
    updated_at     = Column(DateTime, default=_utcnow, onupdate=_utcnow)


class ChargerReview(Base):
    """User ratings and reviews for chargers"""
    __tablename__ = "charger_reviews"

    id         = Column(Integer, primary_key=True, index=True)
    charger_id = Column(Integer, ForeignKey("chargers.id"), nullable=False)
    user_id    = Column(Integer, ForeignKey("users.id"), nullable=True)
    rating     = Column(Integer, nullable=False)          # 1–5 stars
    comment    = Column(String(1000), nullable=True)
    created_at = Column(DateTime, default=_utcnow)

    charger = relationship("Charger", back_populates="reviews")
    user    = relationship("User", back_populates="charger_reviews")


class ChargerBooking(Base):
    """Charger slot reservations made by users"""
    __tablename__ = "charger_bookings"

    id           = Column(Integer, primary_key=True, index=True)
    charger_id   = Column(Integer, ForeignKey("chargers.id"), nullable=False)
    user_id      = Column(Integer, ForeignKey("users.id"), nullable=False)
    connector_id = Column(Integer, default=1)
    start_time   = Column(DateTime, nullable=False)
    end_time     = Column(DateTime, nullable=False)
    # pending → confirmed → completed | cancelled
    status       = Column(String(50), default="confirmed")
    notes        = Column(String(500), nullable=True)
    created_at   = Column(DateTime, default=_utcnow)

    charger = relationship("Charger", back_populates="bookings")
    user    = relationship("User",    back_populates="charger_bookings")


class MaintenanceRecord(Base):
    """Maintenance history for chargers"""
    __tablename__ = "maintenance_records"
    
    id = Column(Integer, primary_key=True, index=True)
    charger_id = Column(Integer, ForeignKey("chargers.id"), nullable=False)
    
    # Maintenance type: repair, part_replacement, inspection, cleaning, firmware_update, other
    maintenance_type = Column(String(50), nullable=False)
    
    # What was the issue/reason for maintenance
    issue_description = Column(Text, nullable=True)
    
    # What was done
    work_performed = Column(Text, nullable=False)
    
    # Parts replaced (if any)
    parts_replaced = Column(Text, nullable=True)
    
    # Cost of maintenance (optional)
    cost = Column(Numeric(10, 2), nullable=True)
    
    # Who performed the maintenance
    technician_name = Column(String(255), nullable=True)
    
    # Status: scheduled, in_progress, completed, cancelled
    status = Column(String(50), default="completed")
    
    # Dates
    date_reported = Column(DateTime, default=_utcnow)
    date_scheduled = Column(DateTime, nullable=True)
    date_completed = Column(DateTime, nullable=True)
    
    # Additional notes
    notes = Column(Text, nullable=True)
    
    # Timestamps
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)
    
    # Relationships
    charger = relationship("Charger", back_populates="maintenance_records")


# ==================== DEPARTMENTS & STAFF ====================

# Category → Department mapping
CATEGORY_DEPARTMENT_MAP = {
    "login_account": "IT",
    "app_issue": "IT",
    "charging": "Operations",
    "vehicle": "Operations",
    "wallet_payment": "Finance",
    "rewards": "Marketing",
    "general": "Customer Service",
}

DEPARTMENTS = ["IT", "Operations", "Finance", "Marketing", "Customer Service"]

# Staff roles hierarchy: admin > manager > staff
STAFF_ROLES = ["admin", "manager", "staff"]


class SupportStaff(Base):
    """Support staff members who handle tickets."""
    __tablename__ = "support_staff"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)

    name = Column(String(255), nullable=False)
    email = Column(String(255), unique=True, nullable=False, index=True)
    password_hash = Column(String(255), nullable=False)

    department = Column(String(50), nullable=False, index=True)
    role = Column(String(20), nullable=False, default="staff", index=True)
    # role: admin | manager | staff

    is_active = Column(Boolean, default=True)
    max_tickets = Column(Integer, default=10)  # max concurrent open tickets

    created_at = Column(DateTime, default=_utcnow)
    last_login = Column(DateTime, nullable=True)

    def set_password(self, password: str):
        """Hash password using PBKDF2-SHA256 (same strength as User model)."""
        salt = secrets.token_hex(16)
        hash_obj = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 100000)
        self.password_hash = f"{salt}${hash_obj.hex()}"

    def check_password(self, password: str) -> bool:
        """Verify password — supports both new PBKDF2 and legacy SHA256 format."""
        if not self.password_hash:
            return False

        # New format: salt$pbkdf2_hash
        if "$" in self.password_hash:
            try:
                salt, stored_hash = self.password_hash.split("$", 1)
                hash_obj = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 100000)
                return hash_obj.hex() == stored_hash
            except (ValueError, AttributeError):
                return False

        # Legacy format: salt:sha256_hash (auto-upgrade on next login)
        if ":" in self.password_hash:
            salt, stored = self.password_hash.split(":", 1)
            if hashlib.sha256(f"{salt}{password}".encode()).hexdigest() == stored:
                # Auto-upgrade to PBKDF2 on successful legacy login
                self.set_password(password)
                return True
            return False

        return False


class StaffSession(Base):
    """Persistent staff login sessions stored in DB (survives container restarts)."""
    __tablename__ = "staff_sessions"

    id = Column(Integer, primary_key=True, index=True)
    staff_id = Column(Integer, ForeignKey("support_staff.id", ondelete="CASCADE"), nullable=False, index=True)
    token = Column(String(128), unique=True, nullable=False, index=True)
    expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, default=_utcnow)

    staff = relationship(
        "SupportStaff",
        backref=backref("sessions", passive_deletes=True, cascade="all, delete-orphan"),
    )


# ==================== SUPPORT TICKETS ====================

class SupportTicket(Base):
    """Customer support tickets."""
    __tablename__ = "support_tickets"

    id = Column(Integer, primary_key=True, index=True)
    ticket_number = Column(String(20), unique=True, index=True, nullable=False)

    user_id = Column(Integer, nullable=True, index=True)
    user_email = Column(String(255), nullable=False, index=True)
    user_name = Column(String(255), nullable=True)

    category = Column(String(50), nullable=False, index=True)
    subject = Column(String(255), nullable=False)
    description = Column(Text, nullable=False)
    priority = Column(String(20), default="medium", index=True)
    status = Column(String(20), default="open", index=True)

    assigned_to = Column(String(255), nullable=True)
    assigned_staff_id = Column(Integer, ForeignKey("support_staff.id"), nullable=True, index=True)
    department = Column(String(50), nullable=True, index=True)
    source = Column(String(30), default="manual")
    resolution_notes = Column(Text, nullable=True)
    satisfaction_rating = Column(Integer, nullable=True)

    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)
    resolved_at = Column(DateTime, nullable=True)
    first_response_at = Column(DateTime, nullable=True)

    # SLA / Reminder fields
    due_at = Column(DateTime, nullable=True, index=True)  # SLA deadline
    reminder_sent_at = Column(DateTime, nullable=True)    # last reminder email sent
    escalated = Column(Boolean, default=False)             # has been escalated due to overdue

    messages = relationship("TicketMessage", back_populates="ticket", order_by="TicketMessage.created_at")

# SLA deadlines (hours) per priority
TICKET_SLA_HOURS = {
    "urgent": 4,
    "high": 12,
    "medium": 24,
    "low": 48,
}


class TicketMessage(Base):
    """Messages within a ticket thread."""
    __tablename__ = "ticket_messages"

    id = Column(Integer, primary_key=True, index=True)
    ticket_id = Column(Integer, ForeignKey("support_tickets.id"), nullable=False, index=True)

    sender_type = Column(String(20), nullable=False)
    sender_name = Column(String(255), nullable=True)
    message = Column(Text, nullable=False)
    attachment_url = Column(String(500), nullable=True)

    created_at = Column(DateTime, default=_utcnow)

    ticket = relationship("SupportTicket", back_populates="messages")


# ==================== PAYMENT GATEWAY CONFIG ====================

class PaymentGatewayConfig(Base):
    """Payment gateway metadata.

    Note:
    - Runtime gateway secrets should come from environment variables.
    - api_key/api_secret columns are kept for backward compatibility/migration only.
    """
    __tablename__ = "payment_gateway_config"

    id = Column(Integer, primary_key=True, index=True)
    
    # Gateway identity
    gateway_name = Column(String(50), nullable=False, unique=True)  # ocbc, fpx, billplz, stripe, manual
    display_name = Column(String(100), nullable=False)  # "OCBC Payment Gateway"
    
    # Legacy credential fields (do not use for new deployments)
    merchant_id = Column(String(255), nullable=True)
    api_key = Column(String(500), nullable=True)
    api_secret = Column(String(500), nullable=True)
    
    # Environment
    is_sandbox = Column(Boolean, default=True)  # True = test mode, False = live
    sandbox_url = Column(String(500), nullable=True)
    production_url = Column(String(500), nullable=True)
    
    # Callback/Webhook URL (your server endpoint)
    callback_url = Column(String(500), nullable=True)
    redirect_url = Column(String(500), nullable=True)
    
    # Supported methods
    supports_fpx = Column(Boolean, default=False)
    supports_card = Column(Boolean, default=False)
    supports_ewallet = Column(Boolean, default=False)  # TNG, GrabPay
    supports_duitnow = Column(Boolean, default=False)
    
    # Extra config (JSON string for gateway-specific fields)
    extra_config = Column(Text, nullable=True)
    
    # Status
    is_active = Column(Boolean, default=False)
    is_default = Column(Boolean, default=False)
    
    # Timestamps
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)


class PaymentTransaction(Base):
    """Track all payment gateway transactions."""
    __tablename__ = "payment_transactions"

    id = Column(Integer, primary_key=True, index=True)
    
    # Reference
    transaction_ref = Column(String(50), unique=True, nullable=False, index=True)  # TXN-20260216-XXXXX
    
    # User
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    user_email = Column(String(255), nullable=False)
    
    # Amount — Numeric for precision
    amount = Column(Numeric(12, 2), nullable=False)
    currency = Column(String(10), default="MYR")
    
    # Payment details
    payment_method = Column(String(50), nullable=True)  # fpx, card, tng, grabpay, duitnow
    gateway_name = Column(String(50), nullable=False)  # ocbc, billplz, stripe, manual
    
    # Gateway response
    gateway_transaction_id = Column(String(255), nullable=True)
    gateway_reference = Column(String(255), nullable=True)
    gateway_status = Column(String(50), nullable=True)
    gateway_response = Column(Text, nullable=True)  # Full JSON response
    
    # Status: pending, processing, success, failed, expired, refunded
    status = Column(String(20), default="pending", index=True)
    
    # Purpose: topup, charge_payment, subscription
    purpose = Column(String(50), default="topup")

    # Charger linkage (only set when purpose == "charge_payment" — quick-pay flow)
    charger_id = Column(String(100), nullable=True, index=True)
    connector_id = Column(Integer, nullable=True)
    customer_email = Column(String(255), nullable=True)  # for guest QR-pay (no login)
    
    # Idempotency key — prevent duplicate payment creation
    idempotency_key = Column(String(100), unique=True, nullable=True, index=True)
    
    # Linked wallet transaction (created on success)
    wallet_transaction_id = Column(Integer, ForeignKey("wallet_transactions.id"), nullable=True)
    
    # URLs
    payment_url = Column(String(1000), nullable=True)  # URL user is redirected to
    
    # Timestamps
    created_at = Column(DateTime, default=_utcnow)
    paid_at = Column(DateTime, nullable=True)
    expired_at = Column(DateTime, nullable=True)
    
    # IP and device info
    ip_address = Column(String(50), nullable=True)
    user_agent = Column(String(500), nullable=True)


# ==================== AUDIT LOG ====================

class AuditLog(Base):
    """Immutable audit trail for security-sensitive and financial operations."""
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, index=True)
    timestamp = Column(DateTime, default=_utcnow, nullable=False, index=True)

    # Who
    user_id = Column(Integer, nullable=True, index=True)
    user_email = Column(String(255), nullable=True)
    staff_id = Column(Integer, nullable=True)

    # What
    action = Column(String(100), nullable=False, index=True)
    # e.g. "login", "login_failed", "topup", "wallet_debit", "reward_redeem",
    #       "admin_update_user", "password_changed", "payment_callback"

    # Details
    resource_type = Column(String(50), nullable=True)  # user, wallet, payment, ticket
    resource_id = Column(Integer, nullable=True)
    description = Column(Text, nullable=True)
    amount = Column(Numeric(12, 2), nullable=True)

    # Context
    ip_address = Column(String(50), nullable=True)
    user_agent = Column(String(500), nullable=True)

    # Old / new values for change tracking (JSON)
    old_value = Column(Text, nullable=True)
    new_value = Column(Text, nullable=True)


# ─── Database Engine & Session ─────────────────────────────────────────────
# DATABASE_URL: mysql+pymysql://user:pass@host:3306/db or sqlite:///local.db

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "mysql+pymysql://charging_user:charging_password@localhost:3306/charging_platform"
)

if DATABASE_URL.startswith("mysql"):
    engine = create_engine(
        DATABASE_URL, pool_pre_ping=True, pool_recycle=3600, echo=False
    )
else:
    engine = create_engine(
        DATABASE_URL, connect_args={"check_same_thread": False}
    )

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _ensure_charging_session_connector_id_column():
    """Add connector_id to existing DBs (create_all does not alter tables)."""
    try:
        from sqlalchemy import inspect, text

        insp = inspect(engine)
        if not insp.has_table("charging_sessions"):
            return
        cols = {c["name"] for c in insp.get_columns("charging_sessions")}
        if "connector_id" in cols:
            return
        dialect = engine.dialect.name
        with engine.begin() as conn:
            if dialect == "mysql":
                conn.execute(
                    text("ALTER TABLE charging_sessions ADD COLUMN connector_id INT NULL")
                )
            elif dialect == "sqlite":
                conn.execute(
                    text("ALTER TABLE charging_sessions ADD COLUMN connector_id INTEGER")
                )
            else:
                conn.execute(
                    text("ALTER TABLE charging_sessions ADD COLUMN connector_id INTEGER")
                )
    except Exception:
        pass


def init_db():
    """Create all tables if they don't exist."""
    Base.metadata.create_all(bind=engine)
    _ensure_charging_session_connector_id_column()


# ─── last_updated bookkeeping ─────────────────────────────────────────────
# OCPI filters Sessions, CDRs, Locations and Tariffs on last_updated, so the
# column has to be right every time, not only where somebody remembered to set
# it. A session is written from a dozen places across two OCPP stacks and the
# API, and a charger from more, so this is a mapper event rather than a dozen
# assignments: one that cannot be forgotten by the next person to add a write.

@event.listens_for(ChargingSession, "before_insert")
@event.listens_for(ChargingSession, "before_update")
def _stamp_session_last_updated(mapper, connection, target):
    target.last_updated = _now_myt()


@event.listens_for(ChargingSession, "before_insert")
def _stamp_session_prices(mapper, connection, target):
    """Freeze the charger's prices onto the session as it is created.

    Sessions are created from six places across two OCPP stacks, the API and
    the edge sync, so this is a mapper event for the same reason last_updated
    is: the next person to add a seventh must not have to remember.

    Only on insert. A price edited later is a new price, and the whole point
    of the snapshot is that it does not reach back into a session that has
    already started. A caller that has set a value itself is left alone, which
    is what lets a test or a correction state the rates explicitly.

    The tenant is frozen here for the same reason and is decided separately,
    so a caller that states the rates explicitly still gets an owner stamped
    on the row.
    """
    if target.charger_id is None:
        return
    want_prices = target.tariff_per_kwh_at_start is None
    want_tenant = target.tenant_at_start is None
    if not (want_prices or want_tenant):
        return
    row = connection.execute(
        text(
            "SELECT tariff_per_kwh, idle_fee_enabled, idle_fee_per_min, "
            "idle_grace_minutes, tenant FROM chargers WHERE id = :cid"
        ),
        {"cid": target.charger_id},
    ).first()
    if row is None:
        return
    if want_prices:
        target.tariff_per_kwh_at_start = row[0]
        target.idle_fee_enabled_at_start = bool(row[1])
        target.idle_fee_per_min_at_start = row[2]
        target.idle_grace_minutes_at_start = row[3]
    if want_tenant:
        target.tenant_at_start = row[4]


# What a roaming partner can actually see about a charger. Heartbeats are
# deliberately absent: they land every thirty seconds and would make every
# location look freshly changed, so a partner polling on last_updated would
# re-read the whole list continuously and learn nothing.
_PARTNER_VISIBLE_CHARGER_FIELDS = frozenset({
    "charge_point_id", "connector_status", "availability", "status",
    "number_of_connectors", "connector_type", "max_power_kw",
    "location", "city", "postal_code", "latitude", "longitude",
    "tariff_per_kwh", "idle_fee_enabled", "idle_fee_per_min",
    "idle_grace_minutes", "is_public", "tenant",
})


# UTC, not Malaysia time. Every other clock on the chargers table is UTC —
# last_heartbeat, created_at — and a column that holds one zone for rows the
# migration filled and another for rows written since is the same defect this
# file has already produced twice. Sessions are the opposite convention and
# their stamp follows theirs.
@event.listens_for(Charger, "before_insert")
def _stamp_charger_created(mapper, connection, target):
    target.last_updated = _utcnow()


@event.listens_for(Charger, "before_insert")
def _new_charger_starts_hidden(mapper, connection, target):
    """A charger nobody has decided about is not advertised to a partner.

    Chargers are created from a BootNotification on both OCPP stacks, by the
    edge sync, and from the dashboard, so the guarantee belongs here rather
    than at five call sites that each have to remember it. A sixth will be
    added one day and this still holds.

    Leaving the column NULL would be equally hidden, since _publishable
    requires True outright. Writing False says it on purpose: the operator
    sees "hidden" rather than a blank, and nobody has to know what a NULL
    means in order to trust it.
    """
    if target.is_public is None:
        target.is_public = False


@event.listens_for(Charger, "before_insert")
def _new_charger_has_no_tenant(mapper, connection, target):
    """A charger nobody has assigned bills to nobody.

    The column default covers the common case, where a caller passes no
    tenant at all. It does not cover a caller that passes None or "",
    because an explicit value suppresses the default and then the insert
    fails on nullable=False instead. edge_sync and both OCPP stacks build a
    Charger from whatever a device sent, so an empty string is a realistic
    input rather than a hypothetical one.

    Normalising here rather than at the five creation sites follows the same
    reasoning as _new_charger_starts_hidden: a sixth site will be added and
    this still holds.
    """
    tenant = (target.tenant or "").strip()
    target.tenant = tenant or UNASSIGNED_TENANT


@event.listens_for(Charger, "before_update")
def _stamp_charger_last_updated(mapper, connection, target):
    state = sa_inspect(target)
    for field in _PARTNER_VISIBLE_CHARGER_FIELDS:
        attr = state.attrs.get(field)
        if attr is not None and attr.history.has_changes():
            target.last_updated = _utcnow()
            return


def get_db():
    """FastAPI dependency that yields a database session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
