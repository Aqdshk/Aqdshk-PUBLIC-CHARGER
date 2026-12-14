"""
PlagSini EV — Charging Platform REST API

Main FastAPI application. Handles:
  - Dashboard routes (/, /chargers, /sessions, etc.)
  - OCPP operations (RemoteStart, UpdateFirmware, etc.)
  - User auth, wallet, charging, rewards
  - Admin & staff endpoints
  - Payment gateway callbacks
  - OCPI integration (via router)
"""
import asyncio
import json
import logging
import os
import re
import secrets
import threading
import uuid
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from urllib.parse import quote, urlparse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_serializer
from sqlalchemy import and_, case, desc, func, or_, text
from sqlalchemy.orm import Session

import idle_billing
from database import (
    CATEGORY_DEPARTMENT_MAP, DEPARTMENTS, STAFF_ROLES, TICKET_SLA_HOURS,
    AuditLog,
    Charger, ChargerConnectionEvent, ChargerReview, ChargerBooking, ChargingSchedule, ChargingSession, Fault, MaintenanceRecord, MeterValue,
    Notification,
    OcpiPartner,
    OTPVerification, PartnerAPIKey, PaymentGatewayConfig, PaymentTerminal, PaymentTransaction, TerminalCharger,
    Pricing, StaffSession, SupportStaff, SupportTicket, SystemSetting, Tenant, TicketMessage,
    User, Vehicle, Wallet, WalletTransaction,
    SessionLocal, get_db, init_db, get_hold_amount_rm,
    UNASSIGNED_TENANT, tenant_is_assigned,
)
from email_service import generate_otp, send_otp_email, send_ticket_confirmation, send_ticket_update, send_ticket_reminder, send_ticket_notification_to_staff, send_charging_receipt
from ocpp_server import (
    get_active_charge_point, active_charge_points, firmware_events,
    force_close_charge_point, ocpp_state_healer_loop, orphan_session_watchdog,
)
from ocpp_server_v201 import OcppOperationUnsupported
import connectivity as conn_info
from payment_gateway import (
    get_gateway,
    generate_transaction_ref,
    GATEWAY_REGISTRY,
    is_callback_already_processed,
    build_tng_spi_ack,
)
from security import (
    create_tokens,
    verify_access_token,
    verify_refresh_token,
    get_current_user,
    get_current_user_optional,
    require_admin,
    verify_resource_owner,
    validate_topup_amount,
    validate_topup_daily_limit,
    get_wallet_with_lock,
    audit_log,
    get_client_ip,
    create_access_token,
)

# Nothing configured logging, so Python's default left the root logger at
# WARNING and every logger.info in the OCPP handlers went nowhere. That is the
# entire message trace for a charging session — StatusNotification,
# TransactionEvent, every remote command — invisible, which is why diagnosing a
# live charger meant guessing. Default to INFO and let the environment lower it
# if the volume ever becomes a problem.
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)

logger = logging.getLogger(__name__)


def _utcnow():
    """Timezone-safe replacement for deprecated _utcnow()"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ─── Charger metadata helpers ─────────────────────────────────────────────────

def _parse_power_from_model(model: Optional[str]) -> Optional[float]:
    """Extract kW rating from model name, e.g. '30kW' → 30.0, '7.4kw' → 7.4."""
    if not model:
        return None
    match = re.search(r'(\d+\.?\d*)\s*kw', model, re.IGNORECASE)
    if match:
        return float(match.group(1))
    return None


def _infer_connector_type(max_power_kw: Optional[float]) -> Optional[str]:
    """Infer connector type from power rating. >22kW = DC CCS2, else AC Type 2."""
    if max_power_kw is None:
        return None
    return "CCS2" if max_power_kw > 22 else "Type 2"


def _effective_charger_specs(
    max_power_kw: Optional[float],
    connector_type: Optional[str],
    model: Optional[str],
) -> tuple[Optional[float], Optional[str]]:
    """Return (max_power_kw, connector_type) filling blanks from model name heuristics."""
    power = max_power_kw
    if power is None:
        power = _parse_power_from_model(model)
    ctype = connector_type
    if ctype is None:
        ctype = _infer_connector_type(power)
    return power, ctype


# Base path for templates/static — use __file__ so paths work regardless of CWD
_BASE_DIR = Path(__file__).resolve().parent

# ─── App & Configuration ──────────────────────────────────────────────────
# /docs and /redoc are gated behind HTTP Basic auth in production.
# Set DOCS_USER + DOCS_PASS in .env to enable; if both empty, docs are disabled entirely.
# This prevents arbitrary parties (e.g. payment-gateway integrators) from enumerating
# the full admin surface area of the API.
_DOCS_USER = os.getenv("DOCS_USER", "")
_DOCS_PASS = os.getenv("DOCS_PASS", "")
_DOCS_ENABLED = bool(_DOCS_USER and _DOCS_PASS)

app = FastAPI(
    title="Charging Platform Management System",
    docs_url=None,           # disable default /docs (re-mounted below with auth)
    redoc_url=None,          # disable default /redoc
    openapi_url=None,        # disable default — re-mounted below with auth
)


# ─── Gated API docs (HTTP Basic) ───────────────────────────────────────────────
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.openapi.docs import get_swagger_ui_html, get_redoc_html

_docs_basic = HTTPBasic()


def _check_docs_auth(creds: HTTPBasicCredentials = Depends(_docs_basic)):
    if not _DOCS_ENABLED:
        raise HTTPException(status_code=404, detail="Not found")
    user_ok = secrets.compare_digest(creds.username, _DOCS_USER)
    pass_ok = secrets.compare_digest(creds.password, _DOCS_PASS)
    if not (user_ok and pass_ok):
        raise HTTPException(
            status_code=401,
            detail="Invalid credentials",
            headers={"WWW-Authenticate": "Basic"},
        )
    return creds.username


@app.get("/docs", include_in_schema=False)
async def gated_swagger(_: str = Depends(_check_docs_auth)):
    return get_swagger_ui_html(openapi_url="/openapi.json", title="PlagSini API — Swagger")


@app.get("/redoc", include_in_schema=False)
async def gated_redoc(_: str = Depends(_check_docs_auth)):
    return get_redoc_html(openapi_url="/openapi.json", title="PlagSini API — ReDoc")


@app.get("/openapi.json", include_in_schema=False)
async def gated_openapi(_: str = Depends(_check_docs_auth)):
    """Gated openapi schema. Without DOCS_USER+DOCS_PASS the entire endpoint
    catalogue is hidden — payment integrators / outsiders can't enumerate."""
    return app.openapi()

# Charger status: consider offline if no heartbeat within this many minutes
OFFLINE_THRESHOLD_MINUTES = int(os.getenv("OFFLINE_THRESHOLD_MINUTES", "5"))
# Pending sessions: include in "active" list if started within this many minutes
PENDING_SESSION_WINDOW_MINUTES = int(os.getenv("PENDING_SESSION_WINDOW_MINUTES", "10"))

# Malaysia time for OCPP-derived naive datetimes (charger sends +08, DB stores naive wall time)
MYT = timezone(timedelta(hours=8))
UTC = timezone.utc


def _connector_state(charger, connector_id) -> Optional[str]:
    """The stored state of one gun, from the per-connector map."""
    if not charger or not getattr(charger, "connector_status", None):
        return None
    try:
        return (json.loads(charger.connector_status) or {}).get(str(connector_id))
    except Exception:
        return None


def _iso_myt_naive_local(v: Optional[datetime]) -> Optional[str]:
    """Serialize naive datetimes as Malaysia wall time (sessions, meter samples from OCPP)."""
    if v is None:
        return None
    if v.tzinfo is None:
        return v.replace(tzinfo=MYT).isoformat()
    return v.astimezone(MYT).isoformat()


def _iso_utc_naive_to_myt(v: Optional[datetime]) -> Optional[str]:
    """Serialize naive datetimes stored from _utcnow() as UTC, then show as MYT."""
    if v is None:
        return None
    if v.tzinfo is None:
        return v.replace(tzinfo=UTC).astimezone(MYT).isoformat()
    return v.astimezone(MYT).isoformat()


def _want_online_only_list(online_only_param: Optional[str]) -> bool:
    """
    True when the client asks for a short list (metering/sessions/ops dropdowns).
    Uses string parsing so proxies/CDNs cannot break bool coercion (?online_only=true).
    """
    if online_only_param is None:
        return False
    s = str(online_only_param).strip().lower()
    return s in ("1", "true", "yes", "on")

# ─── Rate Limiting (in-memory; single-instance only) ────────────────────────
_RATE_LIMIT_BUCKETS: Dict[str, List[float]] = {}
_RATE_LIMIT_LOCK = threading.Lock()
_RATE_LIMIT_LAST_CLEANUP: float = 0.0
_RATE_LIMIT_CLEANUP_INTERVAL = 300  # sweep stale keys every 5 minutes


def _rate_limit_cleanup() -> None:
    """Remove expired entries from _RATE_LIMIT_BUCKETS to prevent unbounded growth."""
    global _RATE_LIMIT_LAST_CLEANUP
    now = time.time()
    if now - _RATE_LIMIT_LAST_CLEANUP < _RATE_LIMIT_CLEANUP_INTERVAL:
        return
    cutoff = now - 3600  # remove buckets with no requests in the last hour
    with _RATE_LIMIT_LOCK:
        stale = [k for k, v in _RATE_LIMIT_BUCKETS.items() if not v or max(v) < cutoff]
        for k in stale:
            del _RATE_LIMIT_BUCKETS[k]
        _RATE_LIMIT_LAST_CLEANUP = now
        if stale:
            logger.debug(f"Rate-limit cleanup: removed {len(stale)} stale buckets")


def _require_callback_secret(request: Request, gateway_name: str) -> None:
    """
    Enforce shared-secret protection for payment callbacks.
    Reject callbacks unless PAYMENT_CALLBACK_SECRET is configured and matches.
    """
    expected_secret = os.getenv("PAYMENT_CALLBACK_SECRET", "").strip()
    if not expected_secret:
        raise HTTPException(
            status_code=503,
            detail="Payment callback secret is not configured on the server",
        )

    provided_secret = request.headers.get("X-Callback-Secret", "").strip()
    if not provided_secret or not secrets.compare_digest(provided_secret, expected_secret):
        logger.warning("Rejected callback for gateway '%s': invalid callback secret", gateway_name)
        raise HTTPException(status_code=401, detail="Invalid callback secret")


def _gateway_env_prefix(gateway_name: str) -> str:
    normalized = re.sub(r"[^a-zA-Z0-9]+", "_", (gateway_name or "").strip().lower()).strip("_")
    return f"PAYMENT_{(normalized or 'UNKNOWN').upper()}"


def _gateway_env_name(gateway_name: str, field: str) -> str:
    return f"{_gateway_env_prefix(gateway_name)}_{field}"


def _allow_legacy_db_gateway_secrets() -> bool:
    """If True, fall back to DB-stored api_key/api_secret when env vars are empty."""
    return os.getenv("ALLOW_DB_GATEWAY_SECRETS", "0").strip().lower() in ("1", "true", "yes")


def _resolve_gateway_runtime_config(gw: PaymentGatewayConfig) -> Dict[str, Any]:
    """
    Build runtime gateway config with env-first credentials.
    By default, DB-stored secrets are ignored for security.
    """
    gateway_name = (gw.gateway_name or "").strip().lower()
    api_key_env = _gateway_env_name(gateway_name, "API_KEY")
    api_secret_env = _gateway_env_name(gateway_name, "API_SECRET")

    api_key = os.getenv(api_key_env, "").strip()
    api_secret = os.getenv(api_secret_env, "").strip()

    if _allow_legacy_db_gateway_secrets():
        if not api_key:
            api_key = (gw.api_key or "").strip()
        if not api_secret:
            api_secret = (gw.api_secret or "").strip()

    return {
        "gateway_name": gw.gateway_name,
        "merchant_id": gw.merchant_id,
        "api_key": api_key,
        "api_secret": api_secret,
        "is_sandbox": gw.is_sandbox,
        "sandbox_url": gw.sandbox_url,
        "production_url": gw.production_url,
        "callback_url": gw.callback_url,
        "redirect_url": gw.redirect_url,
        "extra_config": gw.extra_config,
        "api_key_env": api_key_env,
        "api_secret_env": api_secret_env,
    }


def _gateway_credential_status(gw: PaymentGatewayConfig) -> Dict[str, str]:
    runtime = _resolve_gateway_runtime_config(gw)
    key_ok = bool((runtime.get("api_key") or "").strip())
    secret_ok = bool((runtime.get("api_secret") or "").strip())
    if key_ok or secret_ok:
        source = "env" if not _allow_legacy_db_gateway_secrets() else "env_or_legacy_db"
    else:
        source = "missing"
    return {
        "api_key": "configured" if key_ok else "missing",
        "api_secret": "configured" if secret_ok else "missing",
        "credential_source": source,
        "api_key_env": runtime["api_key_env"],
        "api_secret_env": runtime["api_secret_env"],
    }


def _request_headers_to_dict(request: Request) -> Dict[str, str]:
    """Normalize request headers to a case-insensitive plain dict."""
    out: Dict[str, str] = {}
    for k, v in request.headers.items():
        out[k] = v
        out[k.lower()] = v
    return out


async def _extract_callback_payload(request: Request) -> Dict[str, Any]:
    """
    Support JSON and form-url-encoded callback payloads.
    Some providers send callbacks as application/x-www-form-urlencoded.
    """
    content_type = (request.headers.get("content-type") or "").lower()

    if "application/json" in content_type:
        data = await request.json()
        return data if isinstance(data, dict) else {}

    if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
        form = await request.form()
        return {str(k): str(v) for k, v in form.items()}

    try:
        data = await request.json()
        if isinstance(data, dict):
            return data
    except Exception as e:
        logger.debug("Could not extract JSON body: %s", e)

    try:
        form = await request.form()
        return {str(k): str(v) for k, v in form.items()}
    except Exception as e:
        logger.debug("Could not extract form body: %s", e)
        return {}


def _enforce_rate_limit(
    request: Request,
    key: str,
    max_requests: int,
    window_seconds: int,
) -> None:
    """
    Simple in-memory sliding-window rate limiter by IP + key.
    Used for login, forgot-password, reset-password, staff-login.
    Raises HTTPException(429) if limit exceeded.
    """
    _rate_limit_cleanup()
    now = time.time()
    client_ip = get_client_ip(request)
    bucket_key = f"{key}:{client_ip}"
    cutoff = now - float(window_seconds)
    with _RATE_LIMIT_LOCK:
        bucket = _RATE_LIMIT_BUCKETS.get(bucket_key, [])
        bucket = [ts for ts in bucket if ts >= cutoff]
        if len(bucket) >= max_requests:
            raise HTTPException(status_code=429, detail="Too many requests. Please try again later.")
        bucket.append(now)
        _RATE_LIMIT_BUCKETS[bucket_key] = bucket


def _normalize_and_validate_email(raw_email: str) -> str:
    """Normalize basic email input and reject obviously invalid values."""
    email = (raw_email or "").strip().lower()
    if not email or len(email) > 254:
        raise HTTPException(status_code=400, detail="Invalid email address")
    if "@" not in email:
        raise HTTPException(status_code=400, detail="Invalid email address")
    local, domain = email.rsplit("@", 1)
    if not local or not domain or "." not in domain:
        raise HTTPException(status_code=400, detail="Invalid email address")
    return email


_STAFF_SESSION_TTL_DAYS = 7  # sessions last 7 days


def _extract_staff_token(request: Request) -> Optional[str]:
    """Extract staff session token from header only.
    Query-string tokens are not accepted — they leak into server logs and browser history.
    """
    header_token = request.headers.get("X-Staff-Token")
    if header_token:
        return header_token.strip()
    return None


def _get_staff_session_db(token: str, db: Session) -> Optional[dict]:
    """Look up a staff session from the database. Returns staff info dict or None."""
    now = _utcnow()
    row = (
        db.query(StaffSession)
        .filter(StaffSession.token == token, StaffSession.expires_at > now)
        .first()
    )
    if not row:
        return None
    staff = db.query(SupportStaff).filter(SupportStaff.id == row.staff_id).first()
    if not staff or not staff.is_active:
        return None
    return {
        "id": staff.id,
        "name": staff.name,
        "email": staff.email,
        "department": staff.department,
        "role": staff.role,
    }


async def require_admin_or_staff_admin(
    request: Request,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user_optional),
):
    """
    Authorize admin APIs using either:
    1) JWT admin user (mobile/user auth), or
    2) Staff portal session token with admin role.
    """
    if current_user and current_user.is_admin:
        return {"mode": "jwt_admin", "user_id": current_user.id}

    staff_token = _extract_staff_token(request)
    if staff_token:
        session = _get_staff_session_db(staff_token, db)
        if session and session.get("role") == "admin":
            return {"mode": "staff_admin", "staff_id": session.get("id")}

    raise HTTPException(status_code=401, detail="Admin authentication required")


async def require_admin_or_staff_manager(
    request: Request,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user_optional),
):
    """
    Authorize charging operations: admin or manager.
    Less restrictive than require_admin_or_staff_admin for Start/Stop.
    """
    if current_user and current_user.is_admin:
        return {"mode": "jwt_admin", "user_id": current_user.id}

    staff_token = _extract_staff_token(request)
    if staff_token:
        session = _get_staff_session_db(staff_token, db)
        if session and session.get("role") in ("admin", "manager"):
            return {"mode": "staff_admin", "staff_id": session.get("id")}

    raise HTTPException(status_code=401, detail="Authentication required")


async def require_charging_caller(
    request: Request,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user_optional),
):
    """Authorize a start or stop: operator staff, or an ordinary app customer.

    Every charging path used to demand admin or manager. AppEV calls these
    endpoints, so a real customer received 401 on start, on the session list
    and on live metering, and the app degraded silently to a screen of zeros.
    Of four accounts two were admins, which is why it was never noticed.

    Returns the caller's mode. "user" is deliberately weaker than the operator
    modes: the endpoints below restrict a customer to a free connector and to
    their own session, whereas staff keep the operator-wide behaviour.
    """
    if current_user and current_user.is_admin:
        return {"mode": "jwt_admin", "user_id": current_user.id, "user": current_user}

    staff_token = _extract_staff_token(request)
    if staff_token:
        session = _get_staff_session_db(staff_token, db)
        if session and session.get("role") in ("admin", "manager"):
            return {"mode": "staff_admin", "staff_id": session.get("id"), "user": None}

    if current_user:
        return {"mode": "user", "user_id": current_user.id, "user": current_user}

    raise HTTPException(status_code=401, detail="Authentication required")


def _session_belongs_to(sess: "ChargingSession", user: User) -> bool:
    """Whether an app customer owns this session.

    Sessions record `user_id` as the OCPP id_tag. A customer start now sends
    the numeric user id, so ownership is an exact match. The generic
    'APP_USER' and 'DASHBOARD_USER' labels predate that and belong to nobody.
    """
    return bool(user) and str(sess.user_id or "") == str(user.id)

# ── CORS — restrict origins in production ──
_allowed_origins = os.getenv("CORS_ORIGINS", "").split(",")
_allowed_origins = [o.strip() for o in _allowed_origins if o.strip()]
_app_env = os.getenv("APP_ENV", "development").strip().lower()
if not _allowed_origins and _app_env in {"prod", "production"}:
    # Production fail-safe: deny cross-origin unless explicitly configured.
    _allowed_origins = []
elif not _allowed_origins:
    # Default: allow localhost for development
    _allowed_origins = [
        "http://localhost",
        "http://localhost:8000",
        "http://localhost:8080",
        "http://localhost:3000",
        "http://localhost:5000",
        "http://127.0.0.1:8000",
        "http://127.0.0.1:8080",
    ]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Requested-With", "X-Idempotency-Key", "X-Staff-Token"],
)


# ── Audit log middleware ──────────────────────────────────────────────────
# Writes one structured line per privileged request (admin / OCPP control /
# OCPI commands) to a dedicated 'audit' logger. Configure handlers in your
# logging.conf to route this to a file or shipper (Loki etc). Captures:
#   ts ip method path status user
# We intentionally skip GET reads — too noisy and not state-changing.
# Reuse the module logger (handler already attached via uvicorn config)
# instead of creating a fresh "plagsini.audit" logger that would have no
# handler under uvicorn's logging setup. AUDIT messages are differentiated
# by the "AUDIT" prefix so they're trivially greppable.
_audit_logger = logging.getLogger(__name__)
_AUDIT_PATH_PREFIXES = ("/api/admin/", "/api/ocpp/", "/api/charging/start",
                        "/api/charging/stop", "/ocpi/2.2.1/commands/",
                        "/api/vendor/")


@app.middleware("http")
async def audit_log_middleware(request, call_next):
    response = await call_next(request)
    try:
        path = request.url.path
        method = request.method
        # Skip noisy GETs and non-privileged paths
        if method in ("GET", "HEAD", "OPTIONS"):
            return response
        if not any(path.startswith(p) for p in _AUDIT_PATH_PREFIXES):
            return response
        ip = (request.headers.get("x-forwarded-for", "").split(",")[0].strip()
              or (request.client.host if request.client else "?"))
        # Best-effort user identity — peek at the staff token last 6 chars
        # (don't log the whole token!). Real identity lookup would need a
        # DB call which would double-cost every privileged write — defer
        # to a future iteration if richer auditing is needed.
        token = (request.headers.get("x-staff-token") or
                 request.headers.get("authorization", "")).strip()
        user_hint = f"token:...{token[-6:]}" if len(token) >= 6 else "anon"
        # WARNING level so it isn't filtered by the default WARN root config
        # under uvicorn — audit lines must always surface.
        _audit_logger.warning(
            "AUDIT %s %s status=%d ip=%s user=%s",
            method, path, response.status_code, ip, user_hint,
        )
    except Exception:
        # Never let audit failure break the actual response.
        pass
    return response

# Mount static files (resolve path relative to this file)
app.mount("/static", StaticFiles(directory=str(_BASE_DIR / "static")), name="static")

# OCPI 2.2.1 - CPO interface for roaming (TNG integration)
from ocpi import router as ocpi_router, aion_router
# From the module, not the package: `ocpi.router` the name bound in
# ocpi/__init__ is the APIRouter object, so ocpi_router.publishes would be an
# attribute error at request time rather than import time.
from ocpi.router import publishes as _ocpi_publishes
app.include_router(ocpi_router)
app.include_router(aion_router)

# Edge Sync - receive charger/session data pushed from local OCPP edge servers (Banana Pi)
from edge_sync import router as edge_sync_router
app.include_router(edge_sync_router)

# App Features — reviews, bookings, cost estimate, carbon footprint, kW graph, issue report
from features_router import router as features_router
app.include_router(features_router)


# ─── Health Check & Global Exception Handler ───────────────────────────────

@app.api_route("/health", methods=["GET", "HEAD"], tags=["Health"])
async def health_check() -> dict:
    """
    Health check endpoint for load balancers and monitoring.
    Returns 200 if the API is up and can connect to the database.

    Accepts both GET (returns JSON body) and HEAD (status code only) —
    many uptime monitors (UptimeRobot, Pingdom, etc.) send HEAD by default
    to save bandwidth, and the previous GET-only registration returned
    405 Method Not Allowed on every HEAD probe, falsely marking the
    service as down.
    """
    try:
        db = SessionLocal()
        db.execute(text("SELECT 1"))
        db.close()
        return {"status": "ok", "database": "connected"}
    except Exception as e:
        logger.error("Health check failed: %s", e)
        raise HTTPException(status_code=503, detail="Service unavailable")


@app.exception_handler(OcppOperationUnsupported)
async def _ocpp_unsupported_handler(request: Request, exc: OcppOperationUnsupported) -> Any:
    """An OCPP operation the 2.0.1 handler does not implement yet.

    The console offers one button per 1.6 operation regardless of which
    protocol the selected charger speaks, so this is reachable by ordinary
    use. Answering 501 with the reason tells the operator the platform is
    missing the feature — a generic 500 would read as the charger failing.
    """
    logger.info(f"Unsupported OCPP operation requested: {exc}")
    return JSONResponse(
        status_code=501,
        content={"success": False, "message": str(exc), "detail": str(exc)},
    )


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception) -> Any:
    """
    Catch-all handler for unhandled exceptions.
    Logs the error and returns a consistent 500 response.
    HTTPException is re-raised so FastAPI handles it normally.
    """
    if isinstance(exc, HTTPException):
        raise exc
    logger.exception("Unhandled exception: %s", exc)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error", "success": False},
    )


# ─── Pydantic Models & Dashboard Routes ───────────────────────────────────
class ChargerStatus(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    charge_point_id: str
    vendor: Optional[str]
    model: Optional[str]
    firmware_version: Optional[str]
    # OCPP version negotiated at the last handshake — "1.6" or "2.0.1".
    ocpp_version: Optional[str] = None
    # OCPI publication: True publishes, False and None do not.
    is_public: Optional[bool] = None
    # Whether a roaming partner actually sees this charger, which is the flag
    # above AND a tenant we publish from. Declared here because the route
    # carries response_model=List[ChargerStatus], and FastAPI drops any key
    # the model does not name: the handler returned this field and the
    # browser never received it, so every card read it as hidden.
    roaming_published: Optional[bool] = None
    # Whether energy from this charger is real revenue. False marks a
    # partner's simulator or a bench rig, which is left out of every
    # report. Declared here for the same reason as the field above: the
    # route carries response_model, and a key the model does not name
    # never reaches the browser.
    billable: Optional[bool] = None
    # How the charger authenticated on its last handshake, and whether it
    # would survive enforcement being switched on.
    auth_method: Optional[str] = None
    auth_ok: Optional[bool] = None
    status: str
    availability: str
    connector_status: Optional[Dict[str, str]] = None  # {"1": "available", "2": "faulted"}
    # Live transaction per gun, e.g. {"1": 252}. Lets the dashboard put a Stop
    # button on the right connector of a multi-gun charger.
    active_transactions: Optional[Dict[str, int]] = None
    last_heartbeat: Optional[datetime]
    active_transaction_id: Optional[int] = None
    number_of_connectors: Optional[int] = None
    # Physical / location info.
    #
    # city, postal_code and name are declared here because the route carries
    # response_model=List[ChargerStatus] and FastAPI drops any key the model
    # does not name. Leaving them out did real damage rather than merely
    # hiding something: the Edit dialog populated city and postcode from this
    # payload, got nothing, and its save sends those two fields unconditionally
    # so that clearing a box can clear the value. Opening Edit and saving any
    # unrelated change therefore wiped the charger's city and postcode, and
    # that address is what a roaming partner publishes to its drivers.
    location: Optional[str] = None
    city: Optional[str] = None
    postal_code: Optional[str] = None
    # What a roaming partner's app shows as the station's name. Empty for
    # almost every charger, and then the charge point id is published
    # instead, which is what every Location carried before this existed.
    name: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    connector_type: Optional[str] = None
    max_power_kw: Optional[float] = None
    # Pricing (filled at query time) — from the `pricing` table, used by
    # analytics/reporting. Falls back to RM 0.50 when that table is empty.
    price_per_kwh: Optional[float] = None
    # The rate the kiosk and OCPP auto-stop actually bill on. Editable per
    # charger from the Payment Terminals page. Distinct from price_per_kwh above.
    tariff_per_kwh: Optional[float] = None
    ws_connected: Optional[bool] = None  # True = live OCPP WebSocket in pool
    # Idle-fee config (terminal kiosk feature) — surfaced so admin UI can edit
    idle_fee_enabled: Optional[bool] = None
    idle_fee_per_min: Optional[float] = None
    idle_grace_minutes: Optional[int] = None
    # Multi-tenant tag — drives sidebar filter + badge on the charger card
    tenant: Optional[str] = None
    # How the charger reaches us and how often its link dropped in the last
    # 24h: {type, label, source, operator, drops_24h, abnormal_drops_24h}.
    # The SIM's ICCID/IMSI are deliberately not here; they are served only by
    # the authenticated connectivity endpoint.
    connectivity: Optional[Dict[str, Any]] = None

    @field_serializer("last_heartbeat")
    def _ser_hb(self, v: Optional[datetime], _info) -> Optional[str]:
        return _iso_utc_naive_to_myt(v)


class CreateChargerRequest(BaseModel):
    """Request to manually register a charger (e.g. before OCPP BootNotification)."""
    charge_point_id: str
    vendor: Optional[str] = None
    model: Optional[str] = None
    firmware_version: Optional[str] = None
    # Which tenant the new charger joins. The dashboard sends whichever tenant
    # is selected, because adding a charger while scoped to one and then not
    # finding it in the list reads as the add having failed.
    tenant: Optional[str] = None


class ChargingSessionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    transaction_id: int
    connector_id: Optional[int] = None
    start_time: datetime
    stop_time: Optional[datetime]
    energy_consumed: float
    status: str
    # Why the session ended, as the charger reported it. status is "completed"
    # for anything the charger closed cleanly, so on its own it cannot tell a
    # finished charge from one the vehicle cut short — three DC3001 sessions on
    # 17 August all read COMPLETED when only the last had actually finished.
    stop_reason: Optional[str] = None
    # Who ended it: platform, charger or vehicle. The reason above is
    # the charger's own word for it, and DC3001 says "Other" both when
    # the driver stops from the car and when it finishes by itself.
    # Declared here because the route carries a response_model, which
    # silently drops any key the model does not name.
    stop_initiator: Optional[str] = None
    charger_id: int
    charge_point_id: str
    # A charge ends in two steps and the dashboard only knew about the first.
    # The transaction closes when the car stops drawing, and the session is
    # not finished until the cable comes out: the idle fee runs in between,
    # and the CDR is held until the unplug. A row sitting at "completed" with
    # no unplug is still accruing, which is the state Aqid asked to see.
    unplugged_at: Optional[datetime] = None
    idle_minutes: Optional[int] = None
    idle_fee_amount: Optional[float] = None
    # Where the charge came from, in words: the roaming partner that sent
    # it, or the fleet whose charger it ran on. Six sessions reached a
    # Touch 'n Go invoice in November and the only way to tell which were
    # real was to open each one, so the list says it now.
    source_label: Optional[str] = None
    # Whether a human has kept this session out of a roaming settlement,
    # and why. Both declared here because the route carries a
    # response_model, which silently drops any key the model does not name.
    settlement_excluded: Optional[bool] = None
    settlement_exclusion_note: Optional[str] = None

    @field_serializer("start_time", "stop_time", "unplugged_at")
    def _ser_session_dt(self, v: Optional[datetime], _info) -> Optional[str]:
        return _iso_myt_naive_local(v)


class MeterValueResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    timestamp: datetime
    voltage: Optional[float]
    current: Optional[float]
    power: Optional[float]
    total_kwh: Optional[float]
    transaction_id: Optional[int]
    # Vehicle state of charge, when the charger reports it. Stored since the
    # meter_soc migration but never returned, so no client could show it.
    soc: Optional[float] = None

    @field_serializer("timestamp")
    def _ser_mv_ts(self, v: datetime, _info) -> str:
        out = _iso_myt_naive_local(v)
        return out if out is not None else ""


class ConnectorMeterReading(BaseModel):
    """Latest meter reading for one gun of a charger.

    MeterValue has no connector_id — it is tied to a transaction — so the gun
    is resolved through the session that owns that transaction. Field names
    carry their unit because the stored columns do not: `power` is already kW
    and `total_kwh` is kWh (ocpp_server normalises both on ingest).
    """
    connector_id: Optional[int] = None
    transaction_id: Optional[int] = None
    voltage: Optional[float] = None
    current: Optional[float] = None
    power_kw: Optional[float] = None
    # Vehicle battery percentage, as the charger's own screen shows it.
    soc: Optional[float] = None
    # The charger's cumulative lifetime meter register, not this session's
    # energy. The console labelled this one "Energy (session)" and so showed
    # 512 kWh for a session that had delivered nothing.
    energy_kwh: Optional[float] = None
    # What this session has actually delivered, from the session's own tally.
    session_kwh: Optional[float] = None
    timestamp: Optional[str] = None


class FaultResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    fault_type: str
    message: Optional[str]
    timestamp: datetime
    cleared: bool
    cleared_at: Optional[datetime]
    charger_id: int
    charge_point_id: str

    @field_serializer("timestamp", "cleared_at")
    def _ser_fault_dt(self, v: Optional[datetime], _info) -> Optional[str]:
        return _iso_utc_naive_to_myt(v)


class DeviceInfo(BaseModel):
    charge_point_id: str
    vendor: Optional[str]
    model: Optional[str]
    firmware_version: Optional[str]
    
    class Config:
        from_attributes = True


class ConfigurationKey(BaseModel):
    key: str
    readonly: Optional[bool] = None
    value: Optional[str] = None


class ConfigurationResponse(BaseModel):
    success: bool
    message: str
    configuration: List[ConfigurationKey] = []


class ChangeConfigurationRequest(BaseModel):
    key: str
    value: str


class ChangeConfigurationResponse(BaseModel):
    success: bool
    message: str


# ─── Maintenance Models ────────────────────────────────────────────────────

class MaintenanceCreate(BaseModel):
    charger_id: str  # charge_point_id
    maintenance_type: str  # repair, part_replacement, inspection, cleaning, firmware_update, other
    issue_description: Optional[str] = None
    work_performed: str
    parts_replaced: Optional[str] = None
    cost: Optional[float] = None
    technician_name: Optional[str] = None
    status: str = "completed"  # scheduled, in_progress, completed, cancelled
    date_scheduled: Optional[datetime] = None
    date_completed: Optional[datetime] = None
    notes: Optional[str] = None


class MaintenanceUpdate(BaseModel):
    maintenance_type: Optional[str] = None
    issue_description: Optional[str] = None
    work_performed: Optional[str] = None
    parts_replaced: Optional[str] = None
    cost: Optional[float] = None
    technician_name: Optional[str] = None
    status: Optional[str] = None
    date_scheduled: Optional[datetime] = None
    date_completed: Optional[datetime] = None
    notes: Optional[str] = None


class MaintenanceResponse(BaseModel):
    id: int
    charger_id: int
    charge_point_id: str
    maintenance_type: str
    issue_description: Optional[str]
    work_performed: str
    parts_replaced: Optional[str]
    cost: Optional[float]
    technician_name: Optional[str]
    status: str
    date_reported: datetime
    date_scheduled: Optional[datetime]
    date_completed: Optional[datetime]
    notes: Optional[str]
    created_at: datetime
    updated_at: datetime
    
    class Config:
        from_attributes = True


# ─── Dashboard & HTML Page Routes ─────────────────────────────────────────
@app.get("/")
async def root():
    """Serve the dashboard"""
    try:
        file_path = _BASE_DIR / "templates" / "dashboard.html"
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="Dashboard template not found")
        return FileResponse(file_path, media_type="text/html")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error loading dashboard: {str(e)}")


@app.get("/chargers")
async def chargers_page():
    """Serve the chargers page"""
    try:
        file_path = _BASE_DIR / "templates" / "chargers.html"
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="Chargers template not found")
        return FileResponse(file_path, media_type="text/html")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error loading chargers page: {str(e)}")


@app.get("/sessions")
async def sessions_page():
    """Serve the sessions page"""
    try:
        file_path = _BASE_DIR / "templates" / "sessions.html"
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="Sessions template not found")
        return FileResponse(file_path, media_type="text/html")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error loading sessions page: {str(e)}")


@app.get("/metering")
async def metering_page():
    """Serve the metering page"""
    try:
        file_path = _BASE_DIR / "templates" / "metering.html"
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="Metering template not found")
        return FileResponse(file_path, media_type="text/html")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error loading metering page: {str(e)}")


@app.get("/faults")
async def faults_page():
    """Serve the faults page"""
    try:
        file_path = _BASE_DIR / "templates" / "faults.html"
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="Faults template not found")
        return FileResponse(file_path, media_type="text/html")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error loading faults page: {str(e)}")


@app.get("/settings")
async def settings_page():
    """Serve the settings/configuration page"""
    try:
        file_path = _BASE_DIR / "templates" / "settings.html"
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="Settings template not found")
        return FileResponse(file_path, media_type="text/html")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error loading settings page: {str(e)}")


@app.get("/payment-settings")
async def payment_settings_page():
    """Serve the payment gateway settings page"""
    file_path = Path("templates/payment_settings.html")
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Payment settings template not found")
    return FileResponse(file_path, media_type="text/html")


@app.get("/admin/terminals")
async def admin_terminals_page():
    """Serve the admin terminals management page (self-service kiosks)."""
    file_path = Path("templates/terminals.html")
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Terminals template not found")
    return FileResponse(file_path, media_type="text/html")


def _conn_status_dict(raw):
    """Parse the chargers.connector_status JSON string column into a dict."""
    if not raw:
        return None
    try:
        d = json.loads(raw)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


_CHARGERS_CACHE: dict = {}
_CHARGERS_CACHE_TTL = 5.0  # seconds. With ~440 chargers polled every 5s by
# every active client, this collapses N requests/5s into 1 DB query/5s.


def invalidate_chargers_cache() -> None:
    """Bust the /api/chargers cache. Call after any mutation that affects the
    list (add/remove charger, status change). Safe to call from any module."""
    _CHARGERS_CACHE.clear()


@app.get("/api/chargers", response_model=List[ChargerStatus])
async def get_chargers(
    request: Request,
    db: Session = Depends(get_db),
    online_only: Optional[str] = Query(
        None,
        description="If 1/true: only chargers that are OCPP-online OR charging/preparing OR have an active transaction id.",
    ),
    tenant: Optional[str] = Query(
        None,
        description="Filter chargers by tenant (fleet operator). Omit or pass 'all' for the combined view.",
    ),
):
    """Get all chargers with their status. Use online_only=1 for dropdowns (metering, sessions, operations).

    Cached in-memory for `_CHARGERS_CACHE_TTL` seconds: a single dashboard
    user polls this every 5s, so without caching N concurrent users produce
    N DB queries per 5s. With the cache it's always 1 query per 5s regardless
    of N. Filter parameters are part of the cache key.
    """
    import time
    _now = time.time()
    # Auth-aware caching: anon and admin get the same DB result but the
    # response payload differs (stripped vs full). Splitting the cache key
    # avoids serving admin-only fields to an anonymous follow-up request.
    _is_admin = bool(request.headers.get("x-staff-token") or request.headers.get("authorization"))
    _tenant_norm = (tenant or "").strip().lower()
    _tenant_key = _tenant_norm if _tenant_norm and _tenant_norm != "all" else "all"
    _cache_key = (
        ("online" if (online_only in ("1", "true", "True")) else "all")
        + ("|admin" if _is_admin else "|anon")
        + f"|t:{_tenant_key}"
    )
    _cached = _CHARGERS_CACHE.get(_cache_key)
    if _cached and _cached["exp"] > _now:
        return _cached["data"]

    q = db.query(Charger)
    if _tenant_key != "all":
        q = q.filter(Charger.tenant == _tenant_key)
    chargers = q.all()

    # Load pricing once: per-charger entries keyed by charger_id; fallback = charger_id IS NULL
    all_pricing = db.query(Pricing).filter(Pricing.is_active == True).all()
    pricing_by_charger: dict[Optional[int], float] = {}
    default_price: float = 0.50
    for p in all_pricing:
        if p.charger_id is None:
            default_price = float(p.price_per_kwh)
        else:
            pricing_by_charger[p.charger_id] = float(p.price_per_kwh)

    # Link drops per charger over the last 24h, in one grouped query rather
    # than one per card.
    drops_24h: dict[str, tuple[int, int]] = {}
    try:
        _since = _utcnow() - timedelta(hours=24)
        for cp_id, total, abnormal in (
            db.query(
                ChargerConnectionEvent.charge_point_id,
                func.count(ChargerConnectionEvent.id),
                func.sum(case((ChargerConnectionEvent.close_code == 1006, 1), else_=0)),
            )
            .filter(
                ChargerConnectionEvent.event == "disconnected",
                ChargerConnectionEvent.at >= _since,
            )
            .group_by(ChargerConnectionEvent.charge_point_id)
            .all()
        ):
            drops_24h[cp_id] = (int(total or 0), int(abnormal or 0))
    except Exception as e:
        logger.warning(f"[chargers] could not read connection drops: {e}")

    # Add active transaction_id for each charger
    result = []
    for charger in chargers:
        # Find active session for this charger
        # Include both active and recent pending sessions (within PENDING_SESSION_WINDOW_MINUTES)
        pending_cutoff = _utcnow() - timedelta(minutes=PENDING_SESSION_WINDOW_MINUTES)
        # Include interrupted/stopping so Stop button still gets a real OCPP transaction id
        # .all() rather than .first(): a multi-gun charger can hold one live
        # session per connector, and the dashboard needs a transaction id for
        # each so Stop can target the right gun.
        active_sessions = db.query(ChargingSession).filter(
            ChargingSession.charger_id == charger.id,
            ChargingSession.transaction_id > 0,
            or_(
                ChargingSession.status.in_(["active", "interrupted", "stopping"]),
                and_(
                    ChargingSession.status == "pending",
                    ChargingSession.start_time >= pending_cutoff
                ),
            ),
        ).order_by(desc(ChargingSession.start_time)).all()
        active_session = active_sessions[0] if active_sessions else None

        # {connector_id: transaction_id}. Sessions arrive newest-first, so the
        # first hit per connector wins. Rows with no connector_id are skipped —
        # they cannot be attributed to a gun.
        active_txn_by_conn: dict[str, int] = {}
        for _s in active_sessions:
            if _s.connector_id is None:
                continue
            try:
                _txn = int(_s.transaction_id)
            except (TypeError, ValueError):
                continue
            if _txn > 0:
                active_txn_by_conn.setdefault(str(int(_s.connector_id)), _txn)

        # Compute effective status: recent heartbeat = online.
        # active_charge_points is in-memory and can desync on race conditions;
        # last_heartbeat in DB is the reliable source of truth.
        # If heartbeat is stale (> threshold), charger is offline regardless.
        heartbeat_age_ok = False
        if charger.last_heartbeat:
            age = _utcnow() - charger.last_heartbeat.replace(tzinfo=None)
            heartbeat_age_ok = age.total_seconds() < (OFFLINE_THRESHOLD_MINUTES * 60)

        if heartbeat_age_ok:
            effective_status = "online"
        else:
            effective_status = "offline"

        # Only expose a valid active transaction id (>0). Pending placeholders (<=0) shouldn't drive UI.
        active_txn_id = None
        if active_session and getattr(active_session, "transaction_id", None):
            if int(active_session.transaction_id) > 0:
                active_txn_id = int(active_session.transaction_id)

        # Trust charger.availability from StatusNotification (source of truth from device)
        # Don't use active_txn_id to force "charging" - session can be stale if charger stopped locally
        effective_availability = charger.availability or "unknown"
        if effective_status == "offline":
            effective_availability = "unavailable"

        if _want_online_only_list(online_only):
            include = (
                effective_status == "online"
                or effective_availability in ("charging", "preparing")
                or (active_txn_id is not None and active_txn_id > 0)
            )
            if not include:
                continue

        price_per_kwh = pricing_by_charger.get(charger.id, default_price)

        # Fill max_power_kw / connector_type from model name if not manually set
        eff_power, eff_connector = _effective_charger_specs(
            charger.max_power_kw, charger.connector_type, charger.model
        )

        charger_dict = {
            "id": charger.id,
            "charge_point_id": charger.charge_point_id,
            "vendor": charger.vendor,
            "model": charger.model,
            "firmware_version": charger.firmware_version,
            "status": effective_status,
            "availability": effective_availability,
            "connector_status": _conn_status_dict(charger.connector_status),
            "last_heartbeat": charger.last_heartbeat,
            "active_transaction_id": active_txn_id,
            "active_transactions": active_txn_by_conn or None,
            "number_of_connectors": charger.number_of_connectors,
            "location": charger.location,
            # The Edit dialog fills these from here and sends them back
            # unconditionally, so omitting them made saving wipe them.
            "city": charger.city,
            "postal_code": charger.postal_code,
            "name": charger.name,
            "latitude": charger.latitude,
            "longitude": charger.longitude,
            "connector_type": eff_connector,
            "max_power_kw": eff_power,
            "ocpp_version": charger.ocpp_version,
            "is_public": charger.is_public,
            # Whether a roaming partner actually sees it, answered by the same
            # predicate the OCPI endpoints use. The dashboard worked this out
            # for itself and still had the rule we retired in October, so a
            # charger with a recent heartbeat and no flag was labelled
            # "Published (auto)" while being withheld.
            "roaming_published": _ocpi_publishes(charger),
            "billable": charger.billable,
            "auth_method": charger.auth_method,
            "auth_ok": charger.auth_ok,
            "price_per_kwh": price_per_kwh,
            "tariff_per_kwh": float(charger.tariff_per_kwh) if charger.tariff_per_kwh is not None else None,
            # The idle-fee settings the Payment Terminals dialog edits. The
            # response model declared them but this dict never filled them, so
            # the dialog received undefined and fell back to its placeholder
            # defaults — showing RM0.40 and 15 minutes for a charger actually
            # set to RM0.15 and 10. Saving from that screen would have written
            # the placeholders over the real figures.
            "idle_fee_enabled": bool(charger.idle_fee_enabled) if charger.idle_fee_enabled is not None else None,
            "idle_fee_per_min": float(charger.idle_fee_per_min) if charger.idle_fee_per_min is not None else None,
            "idle_grace_minutes": int(charger.idle_grace_minutes) if charger.idle_grace_minutes is not None else None,
            "ws_connected": charger.charge_point_id in active_charge_points,
            # Declared on the response model but never filled, so every charger
            # came back with tenant null. The sidebar filter worked because it
            # is applied in SQL, but nothing could show which tenant a charger
            # belongs to, and the Edit dialog could not preselect it.
            "tenant": charger.tenant,
        }
        _c = conn_info.classify(charger)
        _d = drops_24h.get(charger.charge_point_id, (0, 0))
        charger_dict["connectivity"] = {
            "type": _c["type"],
            "label": _c["label"],
            "source": _c["source"],
            "operator": _c["operator"],
            "drops_24h": _d[0],
            "abnormal_drops_24h": _d[1],
        }
        result.append(ChargerStatus(**charger_dict))

    # Strip operational/competitive fields for unauthenticated callers.
    # Authenticated admin/staff (X-Staff-Token header) get the full payload;
    # everyone else (AppEV mobile, public map) gets only what a customer
    # needs to find an available charger nearby. We null the sensitive
    # fields rather than dropping the keys so the ChargerStatus response
    # model still validates.
    if _is_admin:
        out = result
    else:
        SENSITIVE = {"vendor", "model", "firmware_version", "last_heartbeat",
                     "active_transaction_id", "ws_connected", "connectivity"}
        out = []
        for cs in result:
            d = cs.model_dump()
            for k in SENSITIVE:
                d[k] = None
            out.append(ChargerStatus(**d))

    _CHARGERS_CACHE[_cache_key] = {"data": out, "exp": _now + _CHARGERS_CACHE_TTL}
    return out


@app.get("/api/chargers/{charge_point_id}/status", response_model=ChargerStatus)
async def get_charger_status(charge_point_id: str, db: Session = Depends(get_db)):
    """Get status of a specific charger"""
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail="Charger not found")

    heartbeat_age_ok = False
    if charger.last_heartbeat:
        age = _utcnow() - charger.last_heartbeat.replace(tzinfo=None)
        heartbeat_age_ok = age.total_seconds() < (OFFLINE_THRESHOLD_MINUTES * 60)

    if heartbeat_age_ok:
        effective_status = "online"
    else:
        effective_status = "offline"

    effective_availability = charger.availability or "unknown"
    if effective_status == "offline":
        effective_availability = "unavailable"

    return ChargerStatus(
        id=charger.id,
        charge_point_id=charger.charge_point_id,
        vendor=charger.vendor,
        model=charger.model,
        firmware_version=charger.firmware_version,
        status=effective_status,
        availability=effective_availability,
        connector_status=_conn_status_dict(charger.connector_status),
        last_heartbeat=charger.last_heartbeat,
        active_transaction_id=None,
    )


@app.get("/api/events/firmware")
async def get_firmware_events(since: str = ""):
    """
    Return recent firmware status events.
    Frontend polls this to show toast notifications.
    Optional ?since=<ISO timestamp> to get only events after that time.
    """
    if not since:
        return {"events": firmware_events[-20:]}
    try:
        from datetime import datetime, timezone, timedelta
        since_dt = datetime.fromisoformat(since)
        filtered = [e for e in firmware_events if datetime.fromisoformat(e["timestamp"]) > since_dt]
        return {"events": filtered}
    except Exception:
        return {"events": firmware_events[-20:]}


@app.post("/api/admin/chargers", response_model=ChargerStatus)
async def admin_create_charger(
    req: CreateChargerRequest,
    admin_ctx: dict = Depends(require_admin_or_staff_admin),
    db: Session = Depends(get_db),
):
    """
    Manually register a charger (e.g. ESP32) before it connects via OCPP.
    Charger will appear in dashboard; status becomes 'online' when it sends BootNotification.
    """
    import re
    cp_id = (req.charge_point_id or "").strip()
    if not cp_id or len(cp_id) < 3:
        raise HTTPException(status_code=400, detail="charge_point_id required (min 3 chars)")
    if not re.match(r"^[A-Za-z0-9._:-]{3,64}$", cp_id):
        raise HTTPException(status_code=400, detail="charge_point_id: alphanumeric, dots, _, -, : only")
    existing = db.query(Charger).filter(Charger.charge_point_id == cp_id).first()
    if existing:
        raise HTTPException(status_code=409, detail=f"Charger {cp_id} already exists")
    kwargs = dict(
        charge_point_id=cp_id,
        vendor=req.vendor or "Manual",
        model=req.model or "ESP32",
        firmware_version=req.firmware_version or "Unknown",
        status="offline",
        availability="unknown",
    )
    if req.tenant:
        key = req.tenant.strip()
        known = db.query(Tenant).filter(Tenant.key == key, Tenant.is_active == True).first()
        if not known:
            raise HTTPException(status_code=400, detail=f"Unknown tenant '{key}'")
        kwargs["tenant"] = key
    charger = Charger(**kwargs)
    db.add(charger)
    db.commit()
    db.refresh(charger)
    logger.info(f"Charger {cp_id} manually registered by admin")
    return charger


# ── Tenants ────────────────────────────────────────────────────────────────
# The dashboard's tenant switcher used to read a hardcoded array in
# static/tenant.js, so adding a fleet operator meant editing code and
# deploying. These endpoints back it with a table instead.

class TenantResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    key: str
    label: str
    badge: Optional[str] = None
    hint: Optional[str] = None
    is_active: bool = True
    sort_order: int = 100
    # A fleet invoiced against a live contract. Chargers do not move into or
    # out of one by accident.
    billing_locked: bool = False
    # How many chargers currently point at this key. Shown in the UI so an
    # operator can see what a tenant actually holds before removing it.
    charger_count: int = 0


class TenantWriteRequest(BaseModel):
    key: Optional[str] = None
    label: Optional[str] = None
    badge: Optional[str] = None
    hint: Optional[str] = None
    is_active: Optional[bool] = None
    sort_order: Optional[int] = None
    billing_locked: Optional[bool] = None


_TENANT_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,49}$")


def _tenant_counts(db: Session) -> dict:
    rows = (
        db.query(Charger.tenant, func.count(Charger.id))
        .group_by(Charger.tenant)
        .all()
    )
    return {k: n for k, n in rows}


@app.get("/api/tenants", response_model=List[TenantResponse])
async def list_tenants(
    include_inactive: bool = False,
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """Fleet operators the dashboard can be scoped to."""
    q = db.query(Tenant)
    if not include_inactive:
        q = q.filter(Tenant.is_active == True)
    counts = _tenant_counts(db)
    out = []
    for t in q.order_by(Tenant.sort_order, Tenant.label).all():
        row = TenantResponse.model_validate(t)
        row.charger_count = counts.get(t.key, 0)
        out.append(row)
    return out


@app.post("/api/tenants", response_model=TenantResponse, status_code=201)
async def create_tenant(
    req: TenantWriteRequest,
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    key = (req.key or "").strip().lower()
    label = (req.label or "").strip()
    if not _TENANT_KEY_RE.match(key):
        raise HTTPException(
            status_code=400,
            detail="Key must be lowercase letters, digits or hyphens, 2-50 characters.",
        )
    if not label:
        raise HTTPException(status_code=400, detail="Label is required.")
    if db.query(Tenant).filter(Tenant.key == key).first():
        raise HTTPException(status_code=409, detail=f"Tenant '{key}' already exists.")

    t = Tenant(
        key=key,
        label=label,
        badge=(req.badge or "").strip()[:12] or None,
        hint=(req.hint or "").strip()[:255] or None,
        is_active=True if req.is_active is None else req.is_active,
        sort_order=req.sort_order if req.sort_order is not None else 100,
        billing_locked=bool(req.billing_locked),
    )
    db.add(t)
    db.commit()
    db.refresh(t)
    logger.info("Tenant %s created", key)
    return TenantResponse.model_validate(t)


@app.patch("/api/tenants/{key}", response_model=TenantResponse)
async def update_tenant(
    key: str,
    req: TenantWriteRequest,
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """Rename or retag a tenant. The key itself is immutable: chargers store it
    directly, so changing it would orphan every charger pointing at the old
    value."""
    t = db.query(Tenant).filter(Tenant.key == key).first()
    if not t:
        raise HTTPException(status_code=404, detail="Tenant not found")
    if req.key is not None and req.key.strip().lower() != t.key:
        raise HTTPException(
            status_code=400,
            detail="A tenant key cannot be changed. Create a new tenant and move the chargers.",
        )
    if req.label is not None:
        if not req.label.strip():
            raise HTTPException(status_code=400, detail="Label cannot be empty.")
        t.label = req.label.strip()
    if req.badge is not None:
        t.badge = req.badge.strip()[:12] or None
    if req.hint is not None:
        t.hint = req.hint.strip()[:255] or None
    if req.sort_order is not None:
        t.sort_order = req.sort_order
    if req.is_active is not None:
        t.is_active = req.is_active
    if req.billing_locked is not None:
        t.billing_locked = bool(req.billing_locked)
    db.commit()
    db.refresh(t)
    out = TenantResponse.model_validate(t)
    out.charger_count = _tenant_counts(db).get(t.key, 0)
    return out


@app.delete("/api/tenants/{key}")
async def delete_tenant(
    key: str,
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """Remove a tenant, but only once nothing points at it.

    Deleting one that still holds chargers would leave them filtered out of
    every view, which reads as chargers having disappeared.
    """
    t = db.query(Tenant).filter(Tenant.key == key).first()
    if not t:
        raise HTTPException(status_code=404, detail="Tenant not found")
    count = _tenant_counts(db).get(key, 0)
    if count:
        raise HTTPException(
            status_code=409,
            detail=f"{count} charger(s) still belong to '{key}'. Move them to another tenant first.",
        )
    db.delete(t)
    db.commit()
    logger.info("Tenant %s deleted", key)
    return {"success": True, "key": key}


class UpdateChargerInfoRequest(BaseModel):
    location: Optional[str] = None
    # OCPI publishes an address in parts. These two used to come from a single
    # platform-wide setting, so every charger was labelled Kuala Lumpur 50000
    # whatever its street line and coordinates said. Empty string clears them
    # back to that setting; None leaves them alone.
    city: Optional[str] = None
    postal_code: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    connector_type: Optional[str] = None
    max_power_kw: Optional[float] = None
    # Which fleet operator this charger belongs to. Previously settable only by
    # an UPDATE against the database, so a charger could never be moved between
    # tenants from the dashboard.
    tenant: Optional[str] = None
    # The station's display name. Always sent by the dashboard, so clearing
    # the box clears it and the Location goes back to publishing the id.
    name: Optional[str] = None
    # Required to move a charger into or out of a fleet that is being invoiced
    # against a live contract. Not a formality: the move decides which fleet
    # earns from this charger from now on, and the caller has to say it means
    # it. It cannot affect an invoice already issued, because a session
    # records the fleet it ran under.
    confirm_tenant_change: bool = False
    # "cellular", "wifi" or "ethernet" to state how the charger connects, or
    # "auto" to go back to what the charger itself reports.
    connectivity: Optional[str] = None


@app.delete("/api/admin/chargers/{charge_point_id}")
async def delete_charger(
    charge_point_id: str,
    confirm: Optional[str] = Query(
        None,
        description="Must equal the charge point id. Typing it is the "
                    "confirmation; a delete cannot be undone.",
    ),
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """Remove a charger that has no charging history.

    **A charger that has ever run a session is never deleted.** Every report
    on this platform joins `chargers` to name the charge point and its
    address, so deleting one would take its sessions out of every report
    silently, including months already invoiced. That is the same failure as
    moving a charger between tenants used to be, and the answer is the same:
    history does not change because something about the hardware did. Hide
    it from the dashboard instead, which is what `maintenance_mode` and
    `is_public` are for.

    What this is actually for is the debris: a charger created by an
    internet scanner probing the OCPP endpoint, or by a test that is over.
    Those have no sessions at all, and leaving them in place inflates the
    fleet count and the tenant reports they landed in.

    Telemetry that only describes the charger goes with it in the same
    transaction: meter values, faults, its pricing row, schedules, bookings,
    reviews and maintenance records. None of them means anything once the
    charger they belong to is gone, and leaving them would orphan rows that
    point at an id nothing answers to.
    """
    charger = (
        db.query(Charger)
        .filter(Charger.charge_point_id == charge_point_id)
        .first()
    )
    if not charger:
        raise HTTPException(status_code=404, detail="Charger not found")

    if (confirm or "").strip() != charge_point_id:
        raise HTTPException(
            status_code=400,
            detail="Type the charge point id to confirm. This cannot be undone.",
        )

    # A live OCPP socket means the charger is out there and will simply
    # register itself again on its next BootNotification, so the delete would
    # achieve nothing and lose whatever was configured on it.
    if charge_point_id in active_charge_points:
        raise HTTPException(
            status_code=409,
            detail=("%s is connected over OCPP right now. It would register "
                    "itself again on its next boot. Disconnect it first."
                    % charge_point_id),
        )

    sessions = (
        db.query(func.count(ChargingSession.id))
        .filter(ChargingSession.charger_id == charger.id)
        .scalar() or 0
    )
    if sessions:
        active = (
            db.query(func.count(ChargingSession.id))
            .filter(ChargingSession.charger_id == charger.id)
            .filter(ChargingSession.status == "active")
            .scalar() or 0
        )
        raise HTTPException(
            status_code=409,
            detail=(
                "%s has %d charging session%s%s and cannot be deleted. Every "
                "report joins the charger to name it and its address, so "
                "removing it would take those sessions out of reports for "
                "months that have already been invoiced. Hide it instead: "
                "switch Roaming visibility off and put it in maintenance mode."
                % (charge_point_id, sessions, "" if sessions == 1 else "s",
                   " (%d still active)" % active if active else "")
            ),
        )

    removed = {}
    for model, label in (
        (MeterValue, "meter_values"),
        (Fault, "faults"),
        (Pricing, "pricing"),
        (MaintenanceRecord, "maintenance_records"),
        (ChargingSchedule, "charging_schedules"),
        (ChargerReview, "charger_reviews"),
        (ChargerBooking, "charger_bookings"),
    ):
        n = (
            db.query(model)
            .filter(model.charger_id == charger.id)
            .delete(synchronize_session=False)
        )
        if n:
            removed[label] = int(n)

    # Connection events key on the charge point id rather than the row id,
    # so they are not caught by the loop above and would otherwise be left
    # describing a charger that no longer exists. For a scanner's probe
    # these are the only rows it ever produced.
    n = (
        db.query(ChargerConnectionEvent)
        .filter(ChargerConnectionEvent.charge_point_id == charge_point_id)
        .delete(synchronize_session=False)
    )
    if n:
        removed["charger_connection_events"] = int(n)

    db.delete(charger)
    db.commit()
    _CHARGERS_CACHE.clear()
    logger.warning(
        "Charger %s deleted by admin (tenant=%s, rows removed: %s)",
        charge_point_id, charger.tenant, removed or "none",
    )
    return {
        "success": True,
        "charge_point_id": charge_point_id,
        "removed": removed,
        "message": "%s deleted." % charge_point_id,
    }


@app.patch("/api/admin/chargers/{charge_point_id}/info")
async def update_charger_info(
    charge_point_id: str,
    req: UpdateChargerInfoRequest,
    admin_ctx: dict = Depends(require_admin_or_staff_admin),
    db: Session = Depends(get_db),
):
    """Manually update charger physical info: location, GPS, connector type, max power."""
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail="Charger not found")
    if req.location is not None:
        charger.location = req.location
    if req.name is not None:
        charger.name = req.name.strip() or None
    if req.city is not None:
        charger.city = req.city.strip() or None
    if req.postal_code is not None:
        charger.postal_code = req.postal_code.strip() or None
    if req.latitude is not None:
        charger.latitude = req.latitude
    if req.longitude is not None:
        charger.longitude = req.longitude
    if req.connector_type is not None:
        charger.connector_type = req.connector_type
    if req.max_power_kw is not None:
        charger.max_power_kw = req.max_power_kw
    if req.tenant is not None:
        key = req.tenant.strip()
        # Must be a registered tenant. An unknown key would leave the charger
        # invisible under every filter, which looks exactly like it vanished.
        known = db.query(Tenant).filter(Tenant.key == key, Tenant.is_active == True).first()
        if not known:
            raise HTTPException(status_code=400, detail=f"Unknown tenant '{key}'")
        if key != charger.tenant and not req.confirm_tenant_change:
            # Either side of the move can object: taking a charger out of a
            # billed fleet reduces what it earns from here on, and putting one
            # in adds to what that fleet is invoiced for.
            locked = [
                t.key for t in db.query(Tenant).filter(
                    Tenant.key.in_([charger.tenant, key]),
                    Tenant.billing_locked == True,  # noqa: E712
                ).all()
            ]
            if locked:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "%s is invoiced against a live contract. Moving %s "
                        "from '%s' to '%s' changes which fleet earns from it "
                        "from now on. Invoices already issued are unaffected: "
                        "every session records the fleet it ran under. Send "
                        "confirm_tenant_change to proceed."
                        % (" and ".join(sorted(locked)), charge_point_id,
                           charger.tenant, key)
                    ),
                )
        charger.tenant = key
    if req.connectivity is not None:
        value = req.connectivity.strip().lower()
        if value not in ("auto", "cellular", "wifi", "ethernet"):
            raise HTTPException(status_code=400, detail="connectivity must be auto, cellular, wifi or ethernet")
        charger.connectivity_override = None if value == "auto" else value
    db.commit()
    _CHARGERS_CACHE.clear()
    logger.info(f"Charger {charge_point_id} info updated by admin")
    eff_power, eff_connector = _effective_charger_specs(charger.max_power_kw, charger.connector_type, charger.model)
    return {
        "success": True,
        "charge_point_id": charge_point_id,
        "name": charger.name,
        "location": charger.location,
        "city": charger.city,
        "postal_code": charger.postal_code,
        "latitude": charger.latitude,
        "longitude": charger.longitude,
        "connector_type": eff_connector,
        "max_power_kw": eff_power,
    }


@app.get("/api/admin/chargers/{charge_point_id}/connectivity")
async def get_charger_connectivity(
    charge_point_id: str,
    hours: int = Query(24, ge=1, le=24 * 30),
    _: dict = Depends(require_admin_or_staff_admin),
    db: Session = Depends(get_db),
):
    """How a charger connects, and its connect/disconnect log.

    Uptime, disconnect count and abnormal drops (close code 1006, the
    signature of a lost signal) over the last `hours`, with the events
    themselves, newest first. Staff only: the SIM identifiers are here.
    """
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail="Charger not found")
    return {
        "charge_point_id": charge_point_id,
        "connected_now": charge_point_id in active_charge_points,
        "connectivity": conn_info.classify(charger),
        **conn_info.summarize(db, charge_point_id, hours),
    }


@app.patch("/api/admin/chargers/{charge_point_id}/publish")
async def set_charger_ocpi_publication(
    charge_point_id: str,
    request: Request,
    admin_ctx: dict = Depends(require_admin_or_staff_admin),
    db: Session = Depends(get_db),
):
    """Control whether a charger is published to OCPI roaming partners.

    Body: { "is_public": true | false | null }
      true  → always publish, even while offline
      false → never publish
      null  → automatic: publish only while the heartbeat is recent
    """
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail="Charger not found")

    body = await request.json()
    if "is_public" not in body:
        raise HTTPException(status_code=400, detail="is_public is required (true, false or null)")
    value = body["is_public"]
    if value is not None and not isinstance(value, bool):
        raise HTTPException(status_code=400, detail="is_public must be true, false or null")

    charger.is_public = value
    db.commit()
    mode = {True: "always published", False: "never published", None: "automatic (by heartbeat)"}[value]
    logger.info(f"OCPI publication for {charge_point_id} set to {mode}")
    return {"success": True, "charge_point_id": charge_point_id, "is_public": value, "mode": mode}


@app.patch("/api/admin/chargers/{charge_point_id}/billable")
async def set_charger_billable(
    charge_point_id: str,
    request: Request,
    admin_ctx: dict = Depends(require_admin_or_staff_admin),
    db: Session = Depends(get_db),
):
    """Mark whether energy from this charger is real revenue.

    Body: { "billable": true | false }
      true  → normal. Counts in reports and partner settlements.
      false → a device that is not ours to bill for: a partner's own
              simulator, a bench rig, a demo unit. Left out of every
              report, internal included.

    Separate from /publish on purpose. Publication decides whether a
    partner can see the charger; this decides whether we may invoice for
    it. VOLTALITYTEST1 is published right now, at Voltality's request, and
    must still never be billed.
    """
    charger = db.query(Charger).filter(
        Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail="Charger not found")

    body = await request.json()
    if "billable" not in body or not isinstance(body["billable"], bool):
        raise HTTPException(status_code=400,
                            detail="billable is required and must be true or false")

    charger.billable = body["billable"]
    db.commit()
    logger.info("Charger %s marked %s", charge_point_id,
                "billable" if charger.billable else "NOT billable")
    return {
        "success": True,
        "charge_point_id": charge_point_id,
        "billable": charger.billable,
        "mode": "billable" if charger.billable else "not billable (test device)",
    }


@app.patch("/api/admin/sessions/{transaction_id}/settlement-exclusion")
async def set_session_settlement_exclusion(
    transaction_id: int,
    request: Request,
    admin_ctx: dict = Depends(require_admin_or_staff_admin),
    db: Session = Depends(get_db),
):
    """Keep one session out of a roaming partner's invoice, with a reason.

    Body: { "excluded": true | false, "note": "..." }

    For a real charge, on real hardware, through a real partner, that both
    sides agree was a test. The energy did leave the charger, so the
    fleet's own internal report still counts it; only the settlement drops
    it.

    A note is required when excluding. An exclusion nobody can explain six
    months later looks the same as an invoice being quietly trimmed, and
    this is the record that has to survive that question.
    """
    sess = db.query(ChargingSession).filter(
        ChargingSession.transaction_id == transaction_id).first()
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")

    body = await request.json()
    if "excluded" not in body or not isinstance(body["excluded"], bool):
        raise HTTPException(status_code=400,
                            detail="excluded is required and must be true or false")
    excluded = body["excluded"]
    note = (body.get("note") or "").strip()
    if excluded and not note:
        raise HTTPException(status_code=400,
                            detail="A reason is required when excluding a session")

    sess.settlement_excluded = excluded
    if excluded:
        sess.settlement_exclusion_note = note[:255]
        # MYT, like every other clock on the session row.
        sess.settlement_excluded_at = datetime.now(MYT).replace(tzinfo=None)
        # require_admin_or_staff_admin returns an id, not a name, and the two
        # id spaces are different: record which kind, or "user 3" is
        # ambiguous between a JWT admin and a staff account.
        sess.settlement_excluded_by = "%s:%s" % (
            admin_ctx.get("mode", "admin"),
            admin_ctx.get("user_id") or admin_ctx.get("staff_id") or "?",
        )
    else:
        # Keep nothing stale behind: a session put back into the settlement
        # carrying last month's reason reads as still excluded.
        sess.settlement_exclusion_note = None
        sess.settlement_excluded_at = None
        sess.settlement_excluded_by = None
    db.commit()

    logger.info("Session %s %s settlement%s", transaction_id,
                "EXCLUDED from" if excluded else "restored to",
                (": " + note) if excluded else "")
    return {
        "success": True,
        "transaction_id": transaction_id,
        "settlement_excluded": excluded,
        "note": sess.settlement_exclusion_note,
        "by": sess.settlement_excluded_by,
    }


@app.patch("/api/admin/chargers/{charge_point_id}/pricing")
@app.patch("/api/admin/chargers/{charge_point_id}/idle-fee")  # legacy path, same handler
async def update_charger_idle_fee(
    charge_point_id: str,
    request: Request,
    admin_ctx: dict = Depends(require_admin_or_staff_admin),
    db: Session = Depends(get_db),
):
    """Configure per-charger money settings: energy tariff and post-charge idle fee.

    Body: { tariff_per_kwh?: float, enabled?: bool, per_min?: float, grace_minutes?: int }
    Only fields supplied are updated.
    """
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail="Charger not found")
    body = await request.json()
    if "tariff_per_kwh" in body:
        try:
            v = float(body["tariff_per_kwh"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="tariff_per_kwh must be a number")
        # 0 is allowed (free / promotional charging). Upper bound is a sanity
        # guard — Malaysian market sits around RM 0.50–1.60/kWh.
        if v < 0 or v > 10:
            raise HTTPException(status_code=400, detail="tariff_per_kwh must be 0-10 RM")
        charger.tariff_per_kwh = Decimal(str(round(v, 4)))
    if "enabled" in body:
        charger.idle_fee_enabled = bool(body["enabled"])
    if "per_min" in body:
        try:
            v = float(body["per_min"])
            if v < 0 or v > 10:
                raise HTTPException(status_code=400, detail="per_min must be 0-10 RM")
            charger.idle_fee_per_min = Decimal(str(round(v, 2)))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="per_min must be a number")
    if "grace_minutes" in body:
        try:
            v = int(body["grace_minutes"])
            if v < 0 or v > 240:
                raise HTTPException(status_code=400, detail="grace_minutes must be 0-240")
            charger.idle_grace_minutes = v
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="grace_minutes must be an integer")
    db.commit()
    return {
        "success": True,
        "charge_point_id": charge_point_id,
        "tariff_per_kwh": float(charger.tariff_per_kwh or 0),
        "idle_fee_enabled": bool(charger.idle_fee_enabled),
        "idle_fee_per_min": float(charger.idle_fee_per_min or 0),
        "idle_grace_minutes": int(charger.idle_grace_minutes or 0),
    }


@app.get("/api/admin/sessions/{transaction_id}/timeline")
async def session_timeline(
    transaction_id: int,
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """Everything that happened during one session, facts and logs together.

    Built after the Voltality UAT, where answering "why did this session cost
    that" meant SSHing to the server and grepping container logs by hand.
    Nobody watching a partner test could see what the charger and the partner
    actually exchanged.
    """
    import session_timeline as _tl

    sess = (
        db.query(ChargingSession)
        .filter(ChargingSession.transaction_id == transaction_id)
        .order_by(ChargingSession.id.desc())
        .first()
    )
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")
    charger = db.query(Charger).filter(Charger.id == sess.charger_id).first()

    # Every figure here is the session's own, frozen when it started, never
    # the charger's price today.
    #
    # This panel used to read the charger, and on 30 November that made it
    # disagree with reality in the most alarming way available: session 639
    # was started at RM1.00/kWh, billed to Touch 'n Go at RM1.00, and issued
    # a CDR at RM1.00, and then the tariff was put back to RM1.40 seven
    # minutes after the car unplugged. The partner receipt and the invoice
    # were right the whole time. Only this panel said RM1.40, which is the
    # one place an operator looks to check the money.
    energy, rate, energy_cost, idle_cost = _session_money(sess, charger)
    idle_min = int(sess.idle_minutes or 0)

    def _frozen(at_start, live):
        """The session's value, falling back to the charger's for sessions
        that predate the freeze (before 2026-11-12) and carry none."""
        return at_start if at_start is not None else live

    idle_rate = _frozen(
        sess.idle_fee_per_min_at_start,
        charger.idle_fee_per_min if charger else None,
    )
    idle_rate = float(idle_rate) if idle_rate is not None else 0.0
    idle_grace = _frozen(
        sess.idle_grace_minutes_at_start,
        charger.idle_grace_minutes if charger else None,
    )
    idle_grace = int(idle_grace) if idle_grace is not None else 0
    idle_on = _frozen(
        sess.idle_fee_enabled_at_start,
        charger.idle_fee_enabled if charger else None,
    )
    idle_on = bool(idle_on)

    start_utc, end_utc = _tl._window(sess)
    lines = await _tl.fetch_log_lines(
        charger.charge_point_id if charger else "", start_utc, end_utc
    )

    return {
        "transaction_id": sess.transaction_id,
        "charge_point_id": charger.charge_point_id if charger else None,
        "status": sess.status,
        "stop_reason": sess.stop_reason,
        "stop_initiator": sess.stop_initiator,
        "times": {
            "start": sess.start_time.isoformat() if sess.start_time else None,
            "stop": sess.stop_time.isoformat() if sess.stop_time else None,
            "unplugged": sess.unplugged_at.isoformat() if sess.unplugged_at else None,
            "idle_started": sess.idle_started_at.isoformat() if sess.idle_started_at else None,
        },
        "money": {
            "energy_kwh": energy,
            "rate_per_kwh": rate,
            "energy_cost": energy_cost,
            "idle_minutes": idle_min,
            "idle_rate_per_min": idle_rate,
            "idle_grace_minutes": idle_grace,
            "idle_fee_enabled": idle_on,
            "idle_cost": idle_cost,
            "total": round(energy_cost + idle_cost, 2),
        },
        "partner": {
            "authorization_reference": sess.authorization_reference,
            "ocpi_partner_id": sess.ocpi_partner_id,
        },
        "events": _tl.build_events(lines),
        "log_lines_scanned": len(lines),
    }


@app.get("/api/admin/system-settings")
async def list_system_settings(
    admin_ctx: dict = Depends(require_admin_or_staff_admin),
    db: Session = Depends(get_db),
):
    """List all system_settings rows for the admin panel."""
    rows = db.query(SystemSetting).order_by(SystemSetting.key.asc()).all()
    return [
        {"key": r.key, "value": r.value, "description": r.description,
         "updated_at": r.updated_at.isoformat() if r.updated_at else None}
        for r in rows
    ]


@app.patch("/api/admin/system-settings/{key}")
async def update_system_setting(
    key: str,
    request: Request,
    admin_ctx: dict = Depends(require_admin_or_staff_admin),
    db: Session = Depends(get_db),
):
    """Update one system_settings key. Body: { value: string }.
    Whitelisted keys only so admin can't break unrelated settings."""
    ALLOWED = {"payment_hold_amount_rm"}
    if key not in ALLOWED:
        raise HTTPException(status_code=403, detail=f"Key '{key}' is not admin-editable")
    body = await request.json()
    value = str(body.get("value", "")).strip()
    if key == "payment_hold_amount_rm":
        try:
            v = float(value)
            if v < 1 or v > 1000:
                raise HTTPException(status_code=400, detail="Hold amount must be RM 1-1000")
        except ValueError:
            raise HTTPException(status_code=400, detail="Hold amount must be a number")
    row = db.query(SystemSetting).filter(SystemSetting.key == key).first()
    if not row:
        row = SystemSetting(key=key, value=value)
        db.add(row)
    else:
        row.value = value
    db.commit()
    return {"success": True, "key": key, "value": value}


@app.post("/api/admin/chargers/{charge_point_id}/auto-detect")
async def auto_detect_charger_info(
    charge_point_id: str,
    admin_ctx: dict = Depends(require_admin_or_staff_admin),
    db: Session = Depends(get_db),
):
    """
    Query the charger via OCPP GetConfiguration to auto-detect location (GPS keys)
    and update max_power_kw/connector_type from model name if not already set.
    """
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail="Charger not found")

    updates = {}

    # Auto-fill power + connector from model name if not manually set
    if charger.max_power_kw is None and charger.model:
        parsed = _parse_power_from_model(charger.model)
        if parsed:
            charger.max_power_kw = parsed
            updates["max_power_kw"] = parsed

    if charger.connector_type is None and charger.max_power_kw is not None:
        inferred = _infer_connector_type(charger.max_power_kw)
        if inferred:
            charger.connector_type = inferred
            updates["connector_type"] = inferred

    # Try GetConfiguration for GPS location keys
    cp = get_active_charge_point(charge_point_id)
    gps_found = False
    if cp:
        try:
            gps_keys = [
                "ChargePointLatitude", "ChargePointLongitude",
                "GPSLatitude", "GPSLongitude",
                "Latitude", "Longitude",
                "ChargePointLocation",
            ]
            config_resp = await cp.get_configuration(key=gps_keys)
            if config_resp and hasattr(config_resp, 'configuration_key'):
                config_map = {
                    item['key'].lower(): item.get('value', '')
                    for item in (config_resp.configuration_key or [])
                }
                lat_val = (
                    config_map.get('chargepointlatitude') or
                    config_map.get('gpslatitude') or
                    config_map.get('latitude')
                )
                lng_val = (
                    config_map.get('chargepointlongitude') or
                    config_map.get('gpslongitude') or
                    config_map.get('longitude')
                )
                if lat_val and lng_val:
                    try:
                        charger.latitude = float(lat_val)
                        charger.longitude = float(lng_val)
                        updates["latitude"] = charger.latitude
                        updates["longitude"] = charger.longitude
                        gps_found = True
                    except ValueError:
                        pass
        except Exception as e:
            logger.warning(f"GetConfiguration for GPS failed on {charge_point_id}: {e}")

    db.commit()
    return {
        "success": True,
        "charge_point_id": charge_point_id,
        "updates": updates,
        "gps_found_via_ocpp": gps_found,
        "message": "GPS not available via OCPP — please set location manually via PATCH /api/admin/chargers/{id}/info" if not gps_found else "GPS coordinates retrieved from charger",
    }


@app.get("/api/sessions", response_model=List[ChargingSessionResponse])
async def get_sessions(
    limit: int = 50,
    charger_id: Optional[int] = None,
    charge_point_id: Optional[str] = None,
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """Get charging sessions"""
    query = db.query(ChargingSession)
    
    if charger_id:
        query = query.filter(ChargingSession.charger_id == charger_id)
    elif charge_point_id:
        charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
        if charger:
            query = query.filter(ChargingSession.charger_id == charger.id)
        else:
            return []
    
    sessions = query.order_by(desc(ChargingSession.start_time)).limit(limit).all()

    # One lookup for the whole page rather than one per row. Two partners
    # exist and both are called "Voltality", so the party id has to be in
    # the label or production and test read identically.
    partners = {
        p.id: "%s (%s/%s)" % (p.business_name or p.party_id,
                              p.country_code, p.party_id)
        for p in db.query(OcpiPartner).all()
    }

    # Add charge_point_id to each session
    result = []
    for session in sessions:
        charger = db.query(Charger).filter(Charger.id == session.charger_id).first()
        # The frozen tenant, not the charger's current one: moving a charger
        # between fleets must not rewrite what an old session says.
        if session.ocpi_partner_id:
            source = "via " + partners.get(session.ocpi_partner_id,
                                           "partner #%s" % session.ocpi_partner_id)
        else:
            source = (session.tenant_at_start
                      or (charger.tenant if charger else None)
                      or "unknown")
        session_dict = {
            **session.__dict__,
            "charge_point_id": charger.charge_point_id if charger else "Unknown",
            "source_label": source,
        }
        result.append(ChargingSessionResponse(**session_dict))
    
    return result


@app.get("/api/metering/{charge_point_id}", response_model=List[MeterValueResponse])
async def get_metering(
    charge_point_id: str,
    limit: int = 100,
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """Get metering data for a charger"""
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail="Charger not found")
    
    meter_values = db.query(MeterValue).filter(
        MeterValue.charger_id == charger.id
    ).order_by(desc(MeterValue.timestamp)).limit(limit).all()
    
    return meter_values


@app.get("/api/metering/{charge_point_id}/latest", response_model=Optional[MeterValueResponse])
async def get_latest_metering(
    charge_point_id: str,
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """Get latest metering data for a charger.

    Returns the most recent MeterValue, or `null` (HTTP 200) if the charger
    exists but has never sent meter readings yet. Only an unknown charger id
    yields a 404 — so the dashboard does not paint red errors in the console
    for brand-new / never-charged chargers.
    """
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail="Charger not found")

    meter_value = db.query(MeterValue).filter(
        MeterValue.charger_id == charger.id
    ).order_by(desc(MeterValue.timestamp)).first()

    # Graceful empty: 200 with null body, NOT a 404. The frontend treats null
    # as "no readings yet" and keeps any cached state instead of flashing red.
    return meter_value


@app.get("/api/metering/{charge_point_id}/latest-by-connector",
         response_model=List[ConnectorMeterReading])
async def get_latest_metering_by_connector(
    charge_point_id: str,
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """Latest meter reading for each gun of a charger.

    /latest returns a single row for the whole charger, so on a dual-gun unit
    whichever gun reported most recently hides the other. This resolves each
    reading to its connector via the session that owns its transaction and
    returns one entry per gun, newest reading per gun.
    """
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail="Charger not found")

    conn_by_txn: dict[int, int] = {}
    energy_by_txn: dict[int, float] = {}
    for txn, conn, delivered in db.query(
        ChargingSession.transaction_id,
        ChargingSession.connector_id,
        ChargingSession.energy_consumed,
    ).filter(
        ChargingSession.charger_id == charger.id,
        ChargingSession.transaction_id > 0,
    ).all():
        if conn is not None:
            conn_by_txn[int(txn)] = int(conn)
        energy_by_txn[int(txn)] = float(delivered or 0)

    # Newest first, then keep the first hit per connector. The window is
    # bounded so a long-running charger does not scan its whole history;
    # at one sample per gun per minute this still covers a few hours.
    rows = db.query(MeterValue).filter(
        MeterValue.charger_id == charger.id
    ).order_by(desc(MeterValue.timestamp)).limit(400).all()

    seen: dict[Optional[int], ConnectorMeterReading] = {}
    # Not every sample carries SoC, so the newest reading for a gun may have
    # none even though one arrived a minute earlier. Remember the most recent
    # non-null value per gun rather than showing a blank.
    soc_by_conn: dict[Optional[int], float] = {}
    for mv in rows:
        # The reading's own connector is authoritative. Fall back to the
        # owning session only for rows written before connector_id existed.
        conn = mv.connector_id
        if conn is None and mv.transaction_id:
            conn = conn_by_txn.get(int(mv.transaction_id))
        conn = int(conn) if conn is not None else None
        if mv.soc is not None and conn not in soc_by_conn:
            soc_by_conn[conn] = mv.soc
        if conn in seen:
            continue
        seen[conn] = ConnectorMeterReading(
            connector_id=conn,
            transaction_id=mv.transaction_id,
            voltage=mv.voltage,
            current=mv.current,
            power_kw=mv.power,
            soc=mv.soc,
            energy_kwh=mv.total_kwh,
            session_kwh=(
                energy_by_txn.get(int(mv.transaction_id))
                if mv.transaction_id else None
            ),
            timestamp=_iso_myt_naive_local(mv.timestamp),
        )

    # The newest row for a gun may not have carried SoC even though a slightly
    # older one did. Fill those in only now: the loop above builds each gun's
    # entry on its first (newest) row, before the older rows that hold the
    # value have been seen.
    for conn, reading in seen.items():
        if reading.soc is None:
            reading.soc = soc_by_conn.get(conn)

    # Named guns first in order, then any reading we could not attribute.
    return sorted(seen.values(), key=lambda r: (r.connector_id is None, r.connector_id or 0))


class MySessionResponse(BaseModel):
    """The caller's own charging session, with live metering folded in.

    One call rather than three. AppEV previously read the operator endpoints
    /api/sessions and /api/metering/{id}/latest, both admin only, so a
    customer got 401 from each and the Live Charging screen rendered zeros.
    """

    transaction_id: Optional[int] = None
    charge_point_id: Optional[str] = None
    connector_id: Optional[int] = None
    status: Optional[str] = None
    start_time: Optional[str] = None
    energy: float = 0.0
    voltage: float = 0.0
    current: float = 0.0
    power: float = 0.0
    # None means the charger never reported it. The app shows no percentage at
    # all in that case, rather than an incorrect 0%.
    soc: Optional[float] = None
    tariff_per_kwh: Optional[float] = None
    cost: Optional[float] = None


@app.get("/api/me/session/active", response_model=Optional[MySessionResponse])
async def get_my_active_session(
    db: Session = Depends(get_db),
    me: User = Depends(get_current_user),
):
    """The caller's active session, or null when they are not charging.

    Scoped by user_id, which a customer start sets to their own numeric id, so
    one customer can never read another's meter.
    """
    sess = (
        db.query(ChargingSession)
        .filter(
            ChargingSession.user_id == str(me.id),
            ChargingSession.status.in_(["active", "pending"]),
        )
        .order_by(desc(ChargingSession.start_time))
        .first()
    )
    if not sess:
        return None

    charger = db.query(Charger).filter(Charger.id == sess.charger_id).first()

    out = MySessionResponse(
        transaction_id=sess.transaction_id,
        charge_point_id=charger.charge_point_id if charger else None,
        connector_id=sess.connector_id,
        status=sess.status,
        start_time=_iso_myt_naive_local(sess.start_time),
        energy=float(sess.energy_consumed or 0.0),
    )

    # Live electrical values come from the newest reading for this gun. SoC is
    # not present on every sample, so it is taken from the newest sample that
    # carried one instead of being blanked between readings.
    q = db.query(MeterValue).filter(MeterValue.charger_id == sess.charger_id)
    if sess.connector_id is not None:
        q = q.filter(
            or_(MeterValue.connector_id == sess.connector_id,
                MeterValue.connector_id.is_(None))
        )
    recent = q.order_by(desc(MeterValue.timestamp)).limit(30).all()
    if recent:
        newest = recent[0]
        out.voltage = float(newest.voltage or 0.0)
        out.current = float(newest.current or 0.0)
        out.power = float(newest.power or 0.0)
        for mv in recent:
            if mv.soc is not None:
                out.soc = float(mv.soc)
                break

    # The rate this charge started on, not the one the operator may have set
    # since. A price edit halfway through a charge must not change what the
    # customer watching their phone is told they owe.
    _rate = sess.tariff_per_kwh_at_start
    if _rate is None and charger is not None:
        _rate = charger.tariff_per_kwh
    if _rate is not None:
        out.tariff_per_kwh = float(_rate)
        out.cost = round(out.energy * out.tariff_per_kwh, 2)

    return out


@app.get("/api/faults", response_model=List[FaultResponse])
async def get_faults(
    cleared: Optional[bool] = None,
    charger_id: Optional[int] = None,
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """Get faults"""
    query = db.query(Fault)
    
    if cleared is not None:
        query = query.filter(Fault.cleared == cleared)
    
    if charger_id:
        query = query.filter(Fault.charger_id == charger_id)
    
    faults = query.order_by(desc(Fault.timestamp)).all()
    
    # Add charge_point_id to each fault
    result = []
    for fault in faults:
        charger = db.query(Charger).filter(Charger.id == fault.charger_id).first()
        fault_dict = {
            **fault.__dict__,
            "charge_point_id": charger.charge_point_id if charger else "Unknown"
        }
        result.append(FaultResponse(**fault_dict))
    
    return result


@app.get("/api/device/{charge_point_id}", response_model=DeviceInfo)
async def get_device_info(charge_point_id: str, db: Session = Depends(get_db)):
    """Get device information"""
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail="Charger not found")
    return charger


@app.get("/api/chargers/{charge_point_id}/configuration", response_model=ConfigurationResponse)
async def get_charger_configuration(
    charge_point_id: str,
    keys: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """
    Get charger configuration via OCPP GetConfiguration (like SteVe).

    - `keys` (optional, comma-separated): limit to specific keys
    - If no keys → request full configuration
    """
    try:
        logger.info(f"GetConfiguration API called for charger {charge_point_id} with keys={keys}")

        # Ensure charger exists
        charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
        if not charger:
            raise HTTPException(status_code=404, detail=f"Charger {charge_point_id} not found")

        # Ensure charger is connected to OCPP server
        cp = get_active_charge_point(charge_point_id)
        if not cp:
            return ConfigurationResponse(
                success=False,
                message=f"Charger {charge_point_id} is not currently connected to OCPP server.",
                configuration=[],
            )

        # Parse keys (comma-separated string → list)
        key_list: Optional[List[str]] = None
        if keys:
            key_list = [k.strip() for k in keys.split(",") if k.strip()]

        resp = await cp.get_configuration(key_list)
        if not resp:
            return ConfigurationResponse(
                success=False,
                message="No response from charger (GetConfiguration).",
                configuration=[],
            )

        config_items: List[ConfigurationKey] = []

        # `configuration_key` is a list of objects with: key, readonly, value
        for item in getattr(resp, "configuration_key", []) or []:
            try:
                config_items.append(
                    ConfigurationKey(
                        key=item.get("key") if isinstance(item, dict) else getattr(item, "key", None),
                        readonly=item.get("readonly") if isinstance(item, dict) else getattr(item, "readonly", None),
                        value=item.get("value") if isinstance(item, dict) else getattr(item, "value", None),
                    )
                )
            except Exception as e:
                logger.error(f"Error parsing configuration item {item}: {e}", exc_info=True)

        # Unknown keys (if any)
        unknown_keys = getattr(resp, "unknown_key", []) or []
        msg_suffix = ""
        if unknown_keys:
            msg_suffix = f" Some keys were unknown: {', '.join(unknown_keys)}"

        return ConfigurationResponse(
            success=True,
            message=f"Received {len(config_items)} configuration key(s).{msg_suffix}",
            configuration=config_items,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error handling GetConfiguration API for {charge_point_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error getting configuration: {str(e)}")


@app.post("/api/chargers/{charge_point_id}/configuration/change", response_model=ChangeConfigurationResponse)
async def change_charger_configuration(
    charge_point_id: str,
    request: ChangeConfigurationRequest,
    db: Session = Depends(get_db),
):
    """
    Change charger configuration via OCPP ChangeConfiguration.

    Example body:
    {
      "key": "HeartbeatInterval",
      "value": "10"
    }
    """
    try:
        logger.info(f"ChangeConfiguration API called for charger {charge_point_id}: {request.key}={request.value}")

        charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
        if not charger:
            raise HTTPException(status_code=404, detail=f"Charger {charge_point_id} not found")

        cp = get_active_charge_point(charge_point_id)
        if not cp:
            return ChangeConfigurationResponse(
                success=False,
                message=f"Charger {charge_point_id} is not currently connected to OCPP server.",
            )

        resp = await cp.change_configuration(request.key, request.value)
        if not resp:
            return ChangeConfigurationResponse(
                success=False,
                message="No response from charger (ChangeConfiguration).",
            )

        status = getattr(resp, "status", None) or "Unknown"
        if status != "Accepted":
            return ChangeConfigurationResponse(
                success=False,
                message=f"ChangeConfiguration rejected by charger: {status}",
            )

        # If HeartbeatInterval successfully changed, store it in DB too (for BootNotification interval)
        if request.key == "HeartbeatInterval":
            try:
                charger.heartbeat_interval = int(request.value)
                db.commit()
            except Exception as e:
                logger.error(f"Failed to persist HeartbeatInterval={request.value} for {charge_point_id}: {e}", exc_info=True)
                db.rollback()

        return ChangeConfigurationResponse(
            success=True,
            message=f"Configuration '{request.key}' updated to '{request.value}' (status={status}).",
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error handling ChangeConfiguration API for {charge_point_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error changing configuration: {str(e)}")


# ==================== OCPP 1.6 OPERATIONS API ====================

class OcppOperationResponse(BaseModel):
    success: bool
    message: str
    data: Optional[Dict] = None


class ChangeAvailabilityRequest(BaseModel):
    connector_id: int = 0
    type: str = "Inoperative"  # Operative or Inoperative


class ResetRequest(BaseModel):
    type: str = "Soft"  # Hard or Soft


class UnlockConnectorRequest(BaseModel):
    connector_id: int = 1


class GetDiagnosticsRequest(BaseModel):
    location: str  # URI where diagnostics file should be uploaded
    retries: Optional[int] = None
    retry_interval: Optional[int] = None
    start_time: Optional[str] = None
    stop_time: Optional[str] = None


class UpdateFirmwareRequest(BaseModel):
    location: str  # URI of firmware
    retrieve_date: str  # ISO 8601 datetime
    retries: Optional[int] = None
    retry_interval: Optional[int] = None


class BulkUpdateFirmwareRequest(BaseModel):
    charge_point_ids: List[str]  # list of charger IDs to update; empty = all connected
    location: str
    retrieve_date: str
    retries: Optional[int] = None
    retry_interval: Optional[int] = None
    delay_between_seconds: Optional[float] = 1.0  # stagger commands to avoid flood


class ReserveNowRequest(BaseModel):
    connector_id: int = 0
    expiry_date: str  # ISO 8601 datetime
    id_tag: str
    reservation_id: int


class CancelReservationRequest(BaseModel):
    reservation_id: int


class DataTransferRequest(BaseModel):
    vendor_id: str
    message_id: Optional[str] = None
    data: Optional[str] = None


class GacSetChargingScheduleRequest(BaseModel):
    """GAC vendor-specific SetChargingSchedule via DataTransfer.

    dateSchedule: list of day numbers — 1=Mon, 2=Tue, 3=Wed, 4=Thu, 5=Fri, 6=Sat, 7=Sun
    start_time / end_time: "HH:MM" 24-hour format (e.g. "08:00", "18:30") in MYT (UTC+8)
    date: optional "YYYY-MM-DD" — defaults to today in MYT. Use to schedule a future date.
    reservation_id: integer, default 1
    recurrency: true = repeats weekly on dateSchedule days; false = one-shot
    purpose: "set" to set schedule, "clear" to remove
    """
    start_time: str           # "HH:MM"
    end_time: str             # "HH:MM"
    date_schedule: list[int]  # e.g. [1,2,3,4,5] for weekdays
    date: Optional[str] = None  # "YYYY-MM-DD", defaults to today MYT
    reservation_id: int = 1
    recurrency: bool = True
    purpose: str = "set"


class SendLocalListRequest(BaseModel):
    list_version: int
    update_type: str = "Full"  # Full or Differential
    local_authorization_list: Optional[list] = None


class TriggerMessageRequest(BaseModel):
    requested_message: str  # e.g. BootNotification, StatusNotification, Heartbeat, MeterValues
    connector_id: Optional[int] = None


class GetCompositeScheduleRequest(BaseModel):
    connector_id: int = 1
    duration: int = 3600
    charging_rate_unit: Optional[str] = None  # W or A


class VariableRef(BaseModel):
    """One (component, variable) address in the 2.0.1 device model."""
    component: str
    variable: str


class GetVariablesRequest(BaseModel):
    items: List[VariableRef]


class VariableAssignment(VariableRef):
    value: str


class SetVariablesRequest(BaseModel):
    items: List[VariableAssignment]


class GetBaseReportRequest(BaseModel):
    report_base: str = "ConfigurationInventory"


class ClearChargingProfileRequest(BaseModel):
    id: Optional[int] = None
    connector_id: Optional[int] = None
    charging_profile_purpose: Optional[str] = None
    stack_level: Optional[int] = None


class SetChargingProfileRequest(BaseModel):
    connector_id: int = 1
    cs_charging_profiles: Dict


# Serve OCPP Operations page
@app.get("/operations")
async def operations_page():
    """Serve the OCPP 1.6 Operations page"""
    try:
        file_path = Path("templates/operations.html")
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="Operations template not found")
        return FileResponse(file_path, media_type="text/html")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error loading operations page: {str(e)}")


@app.get("/staff-portal")
async def staff_portal_page():
    """Serve the staff portal page"""
    try:
        file_path = Path("templates/staff_portal.html")
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="Staff portal template not found")
        return FileResponse(file_path, media_type="text/html")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error loading staff portal: {str(e)}")


@app.get("/vendor")
async def vendor_portal_page():
    """Vendor test portal. It has its own sign-in (vendor accounts, managed
    under /admin), so the page itself is public like /login."""
    file_path = _BASE_DIR / "templates" / "vendor.html"
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Vendor portal template not found")
    return FileResponse(file_path, media_type="text/html")


@app.get("/login")
async def login_page():
    """Centralized staff login page — redirects to appropriate portal based on role."""
    try:
        file_path = Path("templates/login.html")
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="Login page not found")
        return FileResponse(file_path, media_type="text/html")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error loading login page: {str(e)}")


@app.get("/my-tickets")
async def my_tickets_page():
    """My Tickets page — shows tickets assigned to the logged-in staff member."""
    try:
        file_path = Path("templates/my_tickets.html")
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="My Tickets page not found")
        return FileResponse(file_path, media_type="text/html")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error loading my tickets page: {str(e)}")


@app.get("/topup")
async def topup_page():
    """User-facing top-up page — login, select amount, pay via TNG QR."""
    try:
        file_path = Path("templates/topup.html")
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="Top-up page not found")
        return FileResponse(file_path, media_type="text/html")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error loading top-up page: {str(e)}")


@app.get("/admin/qr-generator")
async def qr_generator_page_legacy():
    """The address this page used to live at, kept as a redirect.

    It sat under /admin while it was a standalone tool with its own
    styling. It is a page of the dashboard now, reached from the sidebar
    like every other one, so it answers at /qr-generator. Printed notes,
    bookmarks and the handover document still carry the old path, and a
    404 for them would be a poor trade for a tidier route table.
    """
    return RedirectResponse(url="/qr-generator", status_code=301)


@app.get("/qr-generator")
async def qr_generator_page():
    """Generate printable QR stickers for the chargers in a tenant.

    Each QR encodes /pay?charger=<id>&connector=<n>. The charger list is
    read from /api/chargers scoped to the tenant chosen in the sidebar.
    """
    try:
        file_path = _BASE_DIR / "templates" / "qr_generator.html"
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="QR generator page not found")
        return FileResponse(file_path, media_type="text/html")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error loading QR generator: {str(e)}")


def _emsp_deeplink(charge_point_id: str, connector: str) -> Optional[str]:
    """Where a scanned charger sticker should send the driver, if not to us.

    The stickers already on the chargers encode our own /pay page, so a driver
    who holds a roaming partner's app still lands on our checkout instead of
    theirs. Rather than reprint every sticker, /pay can forward them.

    The destination is configuration, not code, because we do not control the
    partner's URL scheme and must not guess it: a wrong guess sends a driver
    standing at a charger to a broken page. QR_REDIRECT_TEMPLATE holds the
    partner's link with placeholders, and forwarding stays off until it is set.

    Supported placeholders: {charge_point_id} {connector} {evse_uid}
    {location_id}
    """
    template = (os.getenv("QR_REDIRECT_TEMPLATE") or "").strip()
    if not template:
        return None

    # Only ever forward to an absolute https destination. Without this an
    # edited template could turn the sticker into an open redirect.
    if not template.lower().startswith("https://"):
        logger.error(
            "QR_REDIRECT_TEMPLATE ignored: must start with https:// (got %r)",
            template[:40],
        )
        return None

    country = os.getenv("OCPI_COUNTRY_CODE", "MY")
    party = os.getenv("OCPI_PARTY_ID", "PLG")
    location_id = f"{country}{party}-{charge_point_id}"

    try:
        return template.format(
            charge_point_id=quote(charge_point_id, safe=""),
            connector=quote(str(connector), safe=""),
            location_id=quote(location_id, safe=""),
            evse_uid=quote(f"{location_id}-EVSE{connector}", safe=""),
        )
    except KeyError as e:
        logger.error("QR_REDIRECT_TEMPLATE uses unknown placeholder %s", e)
        return None


@app.get("/pay")
async def quick_pay_page(charger: str = "", connector: str = "1"):
    """Guest-facing quick-pay page — opened from the QR sticker on a charger.
    Reads ?charger=<id>&connector=<n> from the URL, asks for amount + email,
    creates a payment via /api/charging/quick-pay, then polls for completion
    while showing the TNG QR. On success the backend triggers RemoteStart.

    When QR_REDIRECT_TEMPLATE is configured the scan is forwarded to that
    partner instead, so the existing printed stickers reach their app without
    being reprinted."""
    if charger:
        target = _emsp_deeplink(charger, connector or "1")
        if target:
            logger.info("QR scan for %s gun %s forwarded to partner", charger, connector)
            return RedirectResponse(target, status_code=302)
    try:
        file_path = _BASE_DIR / "templates" / "pay.html"
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="Pay page not found")
        return FileResponse(file_path, media_type="text/html")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error loading pay page: {str(e)}")


@app.get("/terms")
async def terms_page():
    """Public terms and conditions.

    Needed by roaming partners, who link it from their own apps so a driver
    arriving through them can read whose network they are using and on what
    basis. Voltality asked for the URL on 2026-10-07. The quick-pay page has
    also told customers "By paying you agree to PlagSini's terms" since it was
    written, with nothing to point at.
    """
    file_path = _BASE_DIR / "templates" / "terms.html"
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Terms page not found")
    return FileResponse(file_path, media_type="text/html")


@app.get("/api/charger/{charger_id}/info")
async def public_charger_info(charger_id: str, db: Session = Depends(get_db)):
    """Public charger metadata used by the /pay landing page.

    Exposes only safe, user-facing fields (no internal IDs, status flags,
    OCPP details). Used by pay.html to show tariff (RM/kWh) and friendly
    name so the customer knows what they're paying for *before* committing.
    """
    charger = db.query(Charger).filter(Charger.charge_point_id == charger_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charger_id} not found")
    tariff = float(charger.tariff_per_kwh or Decimal("0.10"))
    return {
        "charger_id": charger.charge_point_id,
        "name": charger.name or charger.charge_point_id,
        "location": charger.location,
        "connector_type": charger.connector_type,
        "max_power_kw": charger.max_power_kw,
        "supported_vehicle": charger.supported_vehicle,
        "tariff_per_kwh": tariff,
        "currency": "MYR",
        "availability": charger.availability,
        "status": charger.status,
        "maintenance_mode": bool(charger.maintenance_mode),
        "maintenance_reason": charger.maintenance_reason if charger.maintenance_mode else None,
    }


# ─── Operator maintenance toggle (admin-gated) ────────────────────────────────
# Wraps OCPP ChangeAvailability with a DB-level maintenance flag so we can
# disable a charger even if it's offline / lost websocket. The /pay flow
# checks `maintenance_mode` before accepting payment regardless of OCPP state.

class MaintenanceDisableRequest(BaseModel):
    reason: str = Field(..., min_length=1, max_length=255,
                        description="Why the charger is being taken out of service")
    notify_charger: bool = Field(
        default=True,
        description="Also send OCPP ChangeAvailability=Inoperative if charger is online"
    )


@app.post("/api/admin/charger/{charger_id}/disable")
async def admin_disable_charger(
    charger_id: str,
    req: MaintenanceDisableRequest,
    db: Session = Depends(get_db),
    auth: dict = Depends(require_admin_or_staff_admin),
):
    """Operator-initiated soft disable. Charger refuses new payments
    immediately (DB-level), and if `notify_charger=true` and charger is
    online we also send OCPP ChangeAvailability=Inoperative for a clean
    lockout at the hardware level.

    Idempotent — calling on an already-disabled charger refreshes the
    reason/audit fields rather than erroring.
    """
    charger = db.query(Charger).filter(Charger.charge_point_id == charger_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charger_id} not found")

    actor = auth.get("username") or auth.get("email") or "admin"
    now = datetime.now(MYT).replace(tzinfo=None)

    charger.maintenance_mode = True
    charger.maintenance_reason = req.reason.strip()
    charger.maintenance_started_at = now
    charger.maintenance_started_by = str(actor)[:100]
    # Reflect in availability so admin dashboards/UI render correctly
    charger.availability = "unavailable"
    db.commit()

    ocpp_result = {"sent": False, "status": None}
    if req.notify_charger:
        cp = get_active_charge_point(charger_id)
        if cp:
            try:
                resp = await cp.change_availability(0, "Inoperative")  # connector 0 = whole charger
                status = getattr(resp, "status", None) if resp else None
                ocpp_result = {"sent": True, "status": status}
            except Exception as e:
                logger.warning(f"[admin disable] OCPP ChangeAvailability failed for {charger_id}: {e}")
                ocpp_result = {"sent": True, "status": "error", "error": str(e)}

    logger.info(
        f"[admin] {actor} DISABLED charger {charger_id} — reason: {req.reason!r} "
        f"(ocpp_notified={ocpp_result['sent']})"
    )
    return {
        "success": True,
        "charger_id": charger_id,
        "maintenance_mode": True,
        "reason": charger.maintenance_reason,
        "started_at": charger.maintenance_started_at.isoformat(),
        "started_by": charger.maintenance_started_by,
        "ocpp": ocpp_result,
    }


@app.post("/api/admin/charger/{charger_id}/enable")
async def admin_enable_charger(
    charger_id: str,
    db: Session = Depends(get_db),
    auth: dict = Depends(require_admin_or_staff_admin),
):
    """Re-enable a charger that was operator-disabled. Clears the maintenance
    flag and sends OCPP ChangeAvailability=Operative if charger is online.
    """
    charger = db.query(Charger).filter(Charger.charge_point_id == charger_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charger_id} not found")

    actor = auth.get("username") or auth.get("email") or "admin"

    was_in_maintenance = bool(charger.maintenance_mode)
    charger.maintenance_mode = False
    charger.maintenance_reason = None
    charger.maintenance_started_at = None
    charger.maintenance_started_by = None
    # Don't blindly set "available" — let OCPP StatusNotification report the truth.
    # We just clear "unavailable" if that was the maintenance-imposed state.
    if charger.availability == "unavailable":
        charger.availability = "available" if charger.status == "online" else "unknown"
    db.commit()

    ocpp_result = {"sent": False, "status": None}
    cp = get_active_charge_point(charger_id)
    if cp:
        try:
            resp = await cp.change_availability(0, "Operative")
            status = getattr(resp, "status", None) if resp else None
            ocpp_result = {"sent": True, "status": status}
        except Exception as e:
            logger.warning(f"[admin enable] OCPP ChangeAvailability failed for {charger_id}: {e}")
            ocpp_result = {"sent": True, "status": "error", "error": str(e)}

    logger.info(
        f"[admin] {actor} ENABLED charger {charger_id} "
        f"(was_in_maintenance={was_in_maintenance}, ocpp_notified={ocpp_result['sent']})"
    )
    return {
        "success": True,
        "charger_id": charger_id,
        "maintenance_mode": False,
        "was_in_maintenance": was_in_maintenance,
        "ocpp": ocpp_result,
    }


def _get_or_create_guest_user(db: Session) -> int:
    """Return the ID of the sentinel guest user used for unauthenticated
    charging payments (quick-pay / partner-initiated). Created once on
    first call. Avoids FK violations on payment_transactions.user_id.
    """
    GUEST_EMAIL = "guest@plagsini.local"
    guest = db.query(User).filter(User.email == GUEST_EMAIL).first()
    if guest:
        return guest.id
    # Random unusable password — never used to log in (is_active=False also blocks login)
    import hashlib as _hashlib
    guest = User(
        email=GUEST_EMAIL,
        password_hash=_hashlib.sha256(secrets.token_bytes(32)).hexdigest(),
        name="Guest (QR-pay / Partner)",
        is_active=False,  # cannot log in
        is_verified=False,
        is_admin=False,
    )
    db.add(guest)
    db.commit()
    db.refresh(guest)
    logger.info(f"Created sentinel guest user id={guest.id} for guest payments")
    return guest.id


# ─── Partner B2B API (server-to-server, API-key gated) ───────────────────────
# Per Jeffrey msg 12:25: "need another set of api to send to charging point
# to start/end charging session". Use case: BNB Ventures' app handles its own
# payment / user identity, and tells our platform "start charging on DC3001
# connector 1 for customer X for RM Y". We trigger OCPP RemoteStart and reply
# with a transaction reference they can later use to stop or query status.
#
# Auth: shared secret in `X-Partner-API-Key` header (env: PARTNER_API_KEY).
# Generate via `openssl rand -hex 32` and share securely with the partner.

def _hash_partner_key(raw: str) -> str:
    """Deterministic SHA-256 hex digest of a partner API key. Stored in DB so we
    never have to persist the raw secret."""
    import hashlib
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _require_partner_api_key(request: Request, db: Session) -> str:
    """Backwards-compat wrapper that returns just the partner_name.
    New code should call _authenticate_partner() to get the whole row."""
    return _authenticate_partner(request, db).partner_name


def _authenticate_partner(request: Request, db: Session) -> "PartnerAPIKey":
    """Validate the X-Partner-API-Key header against the partner_api_keys table
    and return the matched row. Raises 401 / 429."""
    provided = request.headers.get("X-Partner-API-Key", "").strip()
    if not provided:
        raise HTTPException(status_code=401, detail="Missing X-Partner-API-Key header")

    key_hash = _hash_partner_key(provided)
    row = (
        db.query(PartnerAPIKey)
        .filter(PartnerAPIKey.key_hash == key_hash, PartnerAPIKey.active.is_(True))
        .first()
    )
    if not row:
        logger.warning("Rejected partner API call from %s — invalid API key",
                       get_client_ip(request))
        raise HTTPException(status_code=401, detail="Invalid X-Partner-API-Key header")

    _enforce_rate_limit(request, "partner-any", max_requests=300, window_seconds=60)

    try:
        row.last_used_at = _utcnow()
        db.commit()
    except Exception:
        db.rollback()

    return row


def _enforce_tenant_guard(partner: "PartnerAPIKey", charger: "Charger") -> None:
    """403 if the key's controls_tenant is set and the charger belongs to a
    different tenant. NULL keeps existing partners unrestricted."""
    scope = (partner.controls_tenant or "").strip()
    if not scope:
        return  # unrestricted key — legacy partners keep working
    if (charger.tenant or "") != scope:
        raise HTTPException(
            status_code=404,
            detail=f"Charger {charger.charge_point_id} not found",
        )


@app.get("/api/partner/chargers")
async def partner_list_chargers(
    request: Request,
    db: Session = Depends(get_db),
):
    """Server-to-server: the chargers this partner key is allowed to drive.

    A partner app cannot show a bay list without this. It previously had to be
    hard-coded on the partner side, which meant a charger renamed or taken out
    of service here stayed visible over there until someone noticed.

    Scoping is the key's own controls_tenant, never a query parameter, so a
    partner cannot widen its own view by asking differently. An unscoped
    (legacy) key still sees everything, matching _enforce_tenant_guard.
    """
    partner_row = _authenticate_partner(request, db)
    scope = (partner_row.controls_tenant or "").strip()

    q = db.query(Charger)
    if scope:
        q = q.filter(Charger.tenant == scope)

    rows = q.order_by(Charger.charge_point_id).all()
    return {
        "count": len(rows),
        "tenant": scope or None,
        "chargers": [
            {
                "charger_id": c.charge_point_id,
                "name": c.name,
                "location": c.location,
                # The Edit charger dialog populates from this list, so the
                # address parts have to travel with it or the two new boxes
                # would open empty however often they are saved.
                "city": c.city,
                "postal_code": c.postal_code,
                "latitude": c.latitude,
                "longitude": c.longitude,
                "connector_type": c.connector_type,
                "number_of_connectors": c.number_of_connectors,
                "max_power_kw": c.max_power_kw,
                # status is the websocket link, availability is what the gun is
                # doing. A partner UI needs both to explain "why can't I start?".
                "status": c.status,
                "availability": c.availability,
                "maintenance_mode": bool(c.maintenance_mode),
                "tariff_per_kwh": float(c.tariff_per_kwh or Decimal("0.10")),
            }
            for c in rows
        ],
    }


class PartnerStartChargingRequest(BaseModel):
    charger_id: str = Field(..., description="charge_point_id, e.g. 'DC3001' or '0748911403000093'")
    customer_id: Optional[str] = Field(
        default=None, max_length=50,
        description="OPTIONAL. Partner-side user identifier (any format). Recorded in "
                    "audit logs so partner support can trace which of their users initiated "
                    "the session. PlagSini does not validate this value.",
    )
    connector_id: int = Field(default=1, ge=1, le=10)
    amount: Optional[float] = Field(
        default=None, gt=0, le=500,
        description="OPTIONAL. Amount partner has collected (RM). When present, PlagSini "
                    "computes a kWh auto-stop quota. When absent, session runs open-ended "
                    "until the partner (or user) explicitly calls /stop.",
    )
    customer_email: Optional[str] = Field(
        default=None, min_length=3, max_length=255,
        description="OPTIONAL. Where to email the receipt. Leave empty if the partner "
                    "handles their own receipts.",
    )
    external_ref: Optional[str] = Field(
        default=None, max_length=100,
        description="Partner's own reference (e.g. their payment txn ID) for cross-mapping"
    )


@app.post("/api/partner/charging/start")
async def partner_start_charging(
    req: PartnerStartChargingRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """Server-to-server: partner backend triggers a charging session.
    Partner is responsible for collecting payment on their side; we just
    enforce charger availability + maintenance state and fire OCPP RemoteStart.

    Returns a `transaction_ref` the partner stores for later stop/status calls.
    Same auto-stop quota logic as guest /pay flow applies (kWh = amount/tariff).
    """
    partner_row = _authenticate_partner(request, db)
    partner = partner_row.partner_name
    client_ip = get_client_ip(request)

    # Validate charger
    charger = db.query(Charger).filter(Charger.charge_point_id == req.charger_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {req.charger_id} not found")
    _enforce_tenant_guard(partner_row, charger)
    if charger.maintenance_mode:
        reason = (charger.maintenance_reason or "Under maintenance").strip()
        raise HTTPException(status_code=503, detail=f"Charger temporarily unavailable: {reason}")
    if charger.status != "online":
        raise HTTPException(status_code=409, detail=f"Charger is offline (status: {charger.status})")
    # Live websocket check — DB status may lag behind actual connection state.
    # This is the authoritative "can we actually send OCPP commands?" check.
    if get_active_charge_point(req.charger_id) is None:
        raise HTTPException(
            status_code=409,
            detail=f"Charger {req.charger_id} has no active OCPP connection — cannot start charging",
        )
    if charger.availability not in ("available", "preparing"):
        raise HTTPException(
            status_code=409,
            detail=f"Charger not available (state: {charger.availability})",
        )

    # Create a payment txn record marked as already-paid externally — gateway is
    # the partner, not TNG/Billplz. paid_at = now since partner has settled it.
    # amount = 0 signals "no auto-stop, run open-ended" downstream (RemoteStart helper).
    txn_ref = generate_transaction_ref()
    now = _utcnow()
    guest_user_id = _get_or_create_guest_user(db)
    stored_amount = float(req.amount) if req.amount is not None else 0.0
    real_email = (req.customer_email or "").strip() or None
    # user_email is NOT NULL in the payments table — fall back to a synthetic
    # per-partner placeholder so we can still record the txn when the partner
    # is a pure OCPP relay that runs its own billing/notification stack.
    stored_email = real_email or f"noemail+{partner}@partner.plagsini.local"
    txn = PaymentTransaction(
        transaction_ref=txn_ref,
        user_id=guest_user_id,  # external customer, no PlagSini account
        user_email=stored_email,
        amount=stored_amount,
        currency="MYR",
        payment_method="external",
        gateway_name=f"partner:{partner}",
        gateway_transaction_id=req.external_ref,
        gateway_reference=req.external_ref,
        gateway_status="external_paid",
        status="success",
        purpose="charge_payment",
        charger_id=req.charger_id,
        connector_id=req.connector_id,
        # customer_email is only set when the partner actually provided one —
        # this is what downstream receipt-sending logic checks before emailing.
        customer_email=real_email,
        ip_address=client_ip,
        paid_at=now,
        created_at=now,
    )
    db.add(txn)
    db.commit()
    db.refresh(txn)

    # Fire OCPP RemoteStart (reuses the same helper as quick-pay)
    try:
        await _trigger_remote_start_after_payment(db, txn)
        ocpp_status = "accepted_or_pending"
    except Exception as e:
        logger.error(f"[partner start] RemoteStart failed for {txn_ref}: {e}", exc_info=True)
        txn.gateway_status = "external_paid_remote_start_failed"
        db.commit()
        raise HTTPException(
            status_code=502,
            detail=f"RemoteStart failed: {e}. Partner should refund customer.",
        )

    # Compute kWh quota for response transparency (only if partner supplied amount).
    tariff = float(charger.tariff_per_kwh or Decimal("0.10"))
    kwh_quota = round(stored_amount / tariff, 4) if (stored_amount > 0 and tariff > 0) else None

    logger.info(
        f"[partner:{partner}] start charging on {req.charger_id} c{req.connector_id} "
        f"RM{stored_amount if stored_amount > 0 else '—'} → txn {txn_ref} "
        f"(caller={req.customer_id or '-'} external_ref={req.external_ref})"
    )
    return {
        "success": True,
        "message": "Charging started",
        "charger_id": req.charger_id,
        "transaction_ref": txn_ref,
    }


class PartnerStopChargingRequest(BaseModel):
    transaction_ref: str = Field(..., min_length=3, max_length=50)
    customer_id: Optional[str] = Field(
        default=None, max_length=50,
        description="OPTIONAL. Partner-side user identifier for audit logging.",
    )


@app.post("/api/partner/charging/stop")
async def partner_stop_charging(
    req: PartnerStopChargingRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """Server-to-server: partner asks us to stop a charging session early
    (e.g. customer requested stop in the partner's app). We send OCPP
    RemoteStopTransaction. Idempotent — if session already stopped, returns
    200 with current status."""
    partner_row = _authenticate_partner(request, db)
    partner = partner_row.partner_name

    txn = (
        db.query(PaymentTransaction)
        .filter(PaymentTransaction.transaction_ref == req.transaction_ref)
        .first()
    )
    if not txn:
        raise HTTPException(status_code=404, detail="Transaction not found")
    if not txn.charger_id:
        raise HTTPException(status_code=400, detail="Transaction has no charger linkage")

    charger = db.query(Charger).filter(Charger.charge_point_id == txn.charger_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {txn.charger_id} not found")
    _enforce_tenant_guard(partner_row, charger)

    # Find the session this payment started: the first real one on the charger
    # after the payment, the same rule /sessions/{ref} uses, so stop acts on
    # the session the partner has been polling.
    #
    # This used to take the latest row on the charger, placeholder included.
    # RemoteStart leaves a placeholder (negative transaction_id) stamped with
    # our clock, and it is marked completed once the charger's StartTransaction
    # arrives. The real session carries the charger's own timestamp, which can
    # be a few seconds earlier, and then the placeholder sorted first: the
    # endpoint answered "already stopped" and never sent RemoteStop, while the
    # car went on charging (2026-10-06, 73 minutes past the guest's stop).
    if txn.paid_at:
        # paid_at is naive UTC; start_time is naive Malaysian wall time.
        paid_utc = txn.paid_at if txn.paid_at.tzinfo else txn.paid_at.replace(tzinfo=UTC)
        paid_local = paid_utc.astimezone(MYT).replace(tzinfo=None)
        session = (
            db.query(ChargingSession)
            .filter(
                ChargingSession.charger_id == charger.id,
                ChargingSession.transaction_id > 0,
                ChargingSession.start_time >= paid_local - timedelta(minutes=2),
                ChargingSession.start_time <= paid_local + timedelta(hours=12),
                # Not one that was over before this payment was made; see
                # the same filter in _serialize_sync_transaction.
                or_(ChargingSession.stop_time.is_(None), ChargingSession.stop_time >= paid_local),
            )
            .order_by(ChargingSession.start_time.asc())
            .first()
        )
    else:
        session = None

    if not session:
        return {
            "success": False,
            "transaction_ref": txn.transaction_ref,
            "message": "No active session found for this transaction",
        }

    if session.status == "completed":
        return {
            "success": True,
            "message": "Charging already stopped",
            "charger_id": charger.charge_point_id,
            "transaction_ref": txn.transaction_ref,
        }

    # Send OCPP RemoteStopTransaction
    cp = get_active_charge_point(charger.charge_point_id)
    if not cp:
        raise HTTPException(
            status_code=503,
            detail=f"Charger {charger.charge_point_id} is not connected — cannot send RemoteStop",
        )
    try:
        ocpp_resp = await cp.remote_stop_transaction(transaction_id=session.transaction_id)
        ocpp_status = getattr(ocpp_resp, "status", None) if ocpp_resp else None
    except Exception as e:
        logger.error(f"[partner:{partner}] RemoteStop failed for {req.transaction_ref}: {e}",
                     exc_info=True)
        raise HTTPException(status_code=502, detail=f"RemoteStop failed: {e}")

    logger.info(
        f"[partner:{partner}] stop charging on {charger.charge_point_id} "
        f"txn={req.transaction_ref} caller={req.customer_id or '-'} "
        f"ocpp_status={ocpp_status}"
    )
    accepted = ocpp_status == "Accepted"
    return {
        "success": accepted,
        "message": "Charging stopped" if accepted else "Could not stop charging (session may not be active)",
        "charger_id": charger.charge_point_id,
        "transaction_ref": txn.transaction_ref,
    }


@app.get("/api/partner/charging/sessions/{transaction_ref}")
async def partner_get_session(
    transaction_ref: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """Server-to-server: query current state of a partner-initiated session.
    Returns the same rich payload shape as /api/sync/transactions/{ref}.
    Use this to poll progress (kWh delivered, auto-stop reached, etc.).

    Trust is enforced by the X-Partner-API-Key header — any authenticated partner
    call is allowed to inspect any session it created (transaction_ref is a
    server-generated opaque string, so a partner cannot guess someone else's).
    """
    _require_partner_api_key(request, db)

    txn = (
        db.query(PaymentTransaction)
        .filter(PaymentTransaction.transaction_ref == transaction_ref)
        .first()
    )
    if not txn:
        raise HTTPException(status_code=404, detail="Transaction not found")
    return {"success": True, "transaction": _serialize_sync_transaction(txn, db)}


# ─── Partner key management (admin-only) ─────────────────────────────────────
# Multi-tenant partner registry. Each partner (Perodua, bnb-ventures, future
# integrators) has their own key stored as SHA-256 hash. Admin issues, lists,
# rotates, and revokes keys through these endpoints. Raw keys are shown ONCE
# at issue time and never again.

class PartnerKeyCreateRequest(BaseModel):
    partner_name: str = Field(..., min_length=2, max_length=50)
    notes: Optional[str] = Field(default=None, max_length=255)
    controls_tenant: Optional[str] = Field(
        default=None, max_length=50,
        description="Restrict this key to one tenant (chargers.tenant). Leave "
                    "empty only for legacy partners that must reach every fleet.",
    )


@app.post("/api/admin/partners")
async def admin_create_partner_key(
    req: PartnerKeyCreateRequest,
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """Issue a new partner API key. The raw key is returned in the response
    ONCE — store it securely, it cannot be retrieved later. Only the SHA-256
    hash is persisted server-side.
    """
    if db.query(PartnerAPIKey).filter(PartnerAPIKey.partner_name == req.partner_name).first():
        raise HTTPException(status_code=409, detail=f"Partner '{req.partner_name}' already exists")

    raw = secrets.token_hex(32)  # 64 hex chars = 256-bit entropy
    row = PartnerAPIKey(
        partner_name=req.partner_name,
        key_hash=_hash_partner_key(raw),
        active=True,
        notes=req.notes,
        controls_tenant=(req.controls_tenant or "").strip() or None,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    logger.info(f"[admin] issued partner API key for '{req.partner_name}' (id={row.id})")
    return {
        "success": True,
        "id": row.id,
        "partner_name": row.partner_name,
        "api_key": raw,
        "notes": row.notes,
        "controls_tenant": row.controls_tenant,
        "created_at": row.created_at.isoformat(),
        "warning": "Store this key now — it will not be shown again.",
    }


@app.get("/api/admin/partners")
async def admin_list_partner_keys(
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """List all registered partners. Raw keys are NEVER returned — only metadata."""
    rows = db.query(PartnerAPIKey).order_by(PartnerAPIKey.id).all()
    return {
        "count": len(rows),
        "partners": [
            {
                "id": r.id,
                "partner_name": r.partner_name,
                "active": r.active,
                "notes": r.notes,
                "controls_tenant": r.controls_tenant,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "revoked_at": r.revoked_at.isoformat() if r.revoked_at else None,
                "last_used_at": r.last_used_at.isoformat() if r.last_used_at else None,
                "key_hint": r.key_hash[:8] + "…",
            }
            for r in rows
        ],
    }


@app.post("/api/admin/partners/{partner_id}/rotate")
async def admin_rotate_partner_key(
    partner_id: int,
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """Rotate an existing partner key. The old key stops working immediately;
    the new raw key is returned in the response ONCE.
    """
    row = db.query(PartnerAPIKey).filter(PartnerAPIKey.id == partner_id).first()
    if not row:
        raise HTTPException(status_code=404, detail=f"Partner id {partner_id} not found")
    raw = secrets.token_hex(32)
    row.key_hash = _hash_partner_key(raw)
    row.active = True
    row.revoked_at = None
    db.commit()
    logger.info(f"[admin] rotated partner API key for '{row.partner_name}' (id={row.id})")
    return {
        "success": True,
        "id": row.id,
        "partner_name": row.partner_name,
        "api_key": raw,
        "warning": "Store this key now — it will not be shown again.",
    }


@app.post("/api/admin/partners/{partner_id}/revoke")
async def admin_revoke_partner_key(
    partner_id: int,
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """Revoke a partner key. Sets active=false; subsequent calls with that key
    return 401. Metadata retained for audit.
    """
    row = db.query(PartnerAPIKey).filter(PartnerAPIKey.id == partner_id).first()
    if not row:
        raise HTTPException(status_code=404, detail=f"Partner id {partner_id} not found")
    row.active = False
    row.revoked_at = _utcnow()
    db.commit()
    logger.info(f"[admin] revoked partner API key for '{row.partner_name}' (id={row.id})")
    return {"success": True, "id": row.id, "partner_name": row.partner_name, "active": False}


# ─── Partner ownership management removed (v1.0) ────────────────────────────
# Assign/unassign/lookup/list-by-owner endpoints removed. Perodua manages the
# user↔charger mapping on their side; we act as a pure OCPP relay authenticated
# by X-Partner-API-Key alone. The chargers.partner_owner_id column is retained
# (nullable, unused for now) so we can re-introduce ownership guard in a future
# release without another migration.


# ─── Sync API for partner backends (Jeffrey's app) ───────────────────────────
# Step 5 of Jeffrey's payment flow spec: "sync transaction (incl. payment
# gateway txn details) to server". His app pulls completed transactions from
# us and mirrors them on his side. Designed for incremental polling — pass
# `since=<last_sync_ts>` and we return everything that paid_at after that.

def _serialize_sync_transaction(t: "PaymentTransaction", db: Session) -> dict:
    """Build the rich payload for one PaymentTransaction — includes the
    matched ChargingSession + Charger + parsed gateway response."""
    # Match charging session: same charger, start_time near paid_at (±30 min)
    session_payload = None
    charger_payload = None
    if t.charger_id:
        charger = db.query(Charger).filter(Charger.charge_point_id == t.charger_id).first()
        if charger:
            charger_payload = {
                "id": charger.charge_point_id,
                "name": charger.name,
                "connector_id": t.connector_id,
                "connector_type": charger.connector_type,
                "max_power_kw": charger.max_power_kw,
                "tariff_per_kwh": float(charger.tariff_per_kwh or Decimal("0.10")),
                "location": charger.location,
            }
            if t.paid_at:
                # paid_at is naive UTC (written by _utcnow); ChargingSession
                # .start_time is naive Malaysian wall time, as the charger
                # reports it. Comparing them directly put the window eight
                # hours early, so a payment at 10:29 MYT searched from 02:27
                # MYT and swept up every session since breakfast. Combined with
                # "earliest first" below, a second charge on the same charger
                # was answered with the first charge of that day: already
                # completed, with its kWh. A partner polling that reference saw
                # its live session finish seconds after it began.
                paid_utc = t.paid_at if t.paid_at.tzinfo else t.paid_at.replace(tzinfo=UTC)
                paid_local = paid_utc.astimezone(MYT).replace(tzinfo=None)
                # Two minutes back for a charger whose clock runs slightly
                # ahead of ours, then the first session to start after the
                # payment: that is the one this payment paid for.
                window_start = paid_local - timedelta(minutes=2)
                window_end = paid_local + timedelta(hours=12)
                session = (
                    db.query(ChargingSession)
                    .filter(
                        ChargingSession.charger_id == charger.id,
                        ChargingSession.start_time >= window_start,
                        ChargingSession.start_time <= window_end,
                        # A session that had already ended when the payment
                        # was made cannot be the one it paid for. Without
                        # this, two charges less than two minutes apart
                        # shared the look-back window above and the second
                        # was answered with the first: finished, with its
                        # kWh and stop reason (2026-10-10).
                        or_(ChargingSession.stop_time.is_(None), ChargingSession.stop_time >= paid_local),
                    )
                    .order_by(ChargingSession.start_time.asc())
                    .first()
                )
                if session:
                    duration = None
                    if session.start_time and session.stop_time:
                        duration = int((session.stop_time - session.start_time).total_seconds())
                    session_payload = {
                        "transaction_id": session.transaction_id,
                        "status": session.status,
                        "start_time": session.start_time.isoformat() if session.start_time else None,
                        "stop_time": session.stop_time.isoformat() if session.stop_time else None,
                        "duration_seconds": duration,
                        "energy_consumed_kwh": float(session.energy_consumed or 0),
                        "energy_kwh_limit": float(session.energy_kwh_limit) if session.energy_kwh_limit else None,
                        "auto_stopped": bool(session.auto_stopped),
                        "stop_reason": session.stop_reason,
                        "stop_initiator": session.stop_initiator,
                        "meter_start_wh": session.meter_start,
                        "meter_stop_wh": session.meter_stop,
                    }

                    # Live telemetry. Until now the partner payload carried
                    # energy and duration only, so a partner app could show how
                    # much had been delivered but not whether the car was still
                    # drawing. Everything below already exists in meter_values;
                    # it simply was not exposed on this side of the fence.
                    #
                    # Each field stays None when the charger never reported that
                    # measurand (SoC in particular is optional in OCPP), so a
                    # partner UI can say "not reported" instead of rendering a
                    # confident 0.0 kW into a driver's face.
                    latest_mv = (
                        db.query(MeterValue)
                        .filter(MeterValue.transaction_id == session.transaction_id)
                        .order_by(MeterValue.timestamp.desc())
                        .first()
                    )
                    peak_kw = (
                        db.query(func.max(MeterValue.power))
                        .filter(MeterValue.transaction_id == session.transaction_id)
                        .scalar()
                    )
                    session_payload.update(
                        {
                            "power_kw": latest_mv.power if latest_mv else None,
                            "current_a": latest_mv.current if latest_mv else None,
                            "voltage_v": latest_mv.voltage if latest_mv else None,
                            "soc": latest_mv.soc if latest_mv else None,
                            "peak_power_kw": float(peak_kw) if peak_kw is not None else None,
                            "reading_at": (
                                _iso_myt_naive_local(latest_mv.timestamp)
                                if latest_mv else None
                            ),
                        }
                    )

    # Parse gateway_response JSON safely
    raw_response = None
    if t.gateway_response:
        try:
            raw_response = json.loads(t.gateway_response)
        except (json.JSONDecodeError, TypeError):
            raw_response = {"_raw": t.gateway_response}

    return {
        "transaction_ref": t.transaction_ref,
        "purpose": t.purpose,
        "status": t.status,
        "amount": float(t.amount) if t.amount else 0.0,
        "currency": t.currency,
        "payment_method": t.payment_method,
        "user_id": t.user_id if t.user_id else None,
        "user_email": t.user_email,
        "customer_email": t.customer_email,
        "ip_address": t.ip_address,
        "created_at": t.created_at.isoformat() if t.created_at else None,
        "paid_at": t.paid_at.isoformat() if t.paid_at else None,
        "expired_at": t.expired_at.isoformat() if t.expired_at else None,
        "gateway": {
            "name": t.gateway_name,
            "transaction_id": t.gateway_transaction_id,
            "reference": t.gateway_reference,
            "status": t.gateway_status,
            "raw_response": raw_response,
        },
        "charger": charger_payload,
        "charging_session": session_payload,
    }


@app.get("/api/sync/transactions")
async def sync_list_transactions(
    since: Optional[str] = None,
    until: Optional[str] = None,
    charger_id: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """Partner-backend sync endpoint — incremental pull of payment + charging
    transactions.

    Typical usage from Jeffrey's app:
        GET /api/sync/transactions?since=2026-04-29T00:00:00Z&limit=200

    Returns every PaymentTransaction whose `paid_at` (fallback `created_at`)
    falls in [since, until], joined with the matched ChargingSession + Charger
    metadata + parsed gateway_response, so the partner mirrors a single rich
    record per charge.
    """
    if limit < 1 or limit > 500:
        raise HTTPException(status_code=400, detail="limit must be between 1 and 500")
    if offset < 0:
        raise HTTPException(status_code=400, detail="offset must be ≥ 0")

    def _parse_iso(s: str, field: str):
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None)
        except (ValueError, AttributeError):
            raise HTTPException(status_code=400, detail=f"Invalid ISO timestamp for {field}")

    q = db.query(PaymentTransaction)
    if since:
        since_dt = _parse_iso(since, "since")
        q = q.filter(
            or_(
                PaymentTransaction.paid_at >= since_dt,
                and_(PaymentTransaction.paid_at.is_(None), PaymentTransaction.created_at >= since_dt),
            )
        )
    if until:
        until_dt = _parse_iso(until, "until")
        q = q.filter(
            or_(
                PaymentTransaction.paid_at <= until_dt,
                and_(PaymentTransaction.paid_at.is_(None), PaymentTransaction.created_at <= until_dt),
            )
        )
    if charger_id:
        q = q.filter(PaymentTransaction.charger_id == charger_id)
    if status:
        statuses = [s.strip() for s in status.split(",") if s.strip()]
        q = q.filter(PaymentTransaction.status.in_(statuses))

    total = q.count()
    txns = (
        q.order_by(PaymentTransaction.created_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )

    return {
        "success": True,
        "total": total,
        "limit": limit,
        "offset": offset,
        "next_offset": offset + len(txns) if (offset + len(txns)) < total else None,
        "transactions": [_serialize_sync_transaction(t, db) for t in txns],
    }


@app.get("/api/sync/transactions/{transaction_ref}")
async def sync_get_transaction(
    transaction_ref: str,
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """Partner-backend sync endpoint — fetch ONE transaction with full detail.
    Use this after `/api/sync/transactions` returns a ref, to refresh the
    record (e.g. session may have completed since last poll)."""
    txn = (
        db.query(PaymentTransaction)
        .filter(PaymentTransaction.transaction_ref == transaction_ref)
        .first()
    )
    if not txn:
        raise HTTPException(status_code=404, detail="Transaction not found")
    return {"success": True, "transaction": _serialize_sync_transaction(txn, db)}


@app.get("/api/admin/charger/{charger_id}/status")
async def admin_charger_status(
    charger_id: str,
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """Rich operator-facing status snapshot — combines OCPP availability,
    operator maintenance flag, last heartbeat, and last fault for a single view.
    """
    charger = db.query(Charger).filter(Charger.charge_point_id == charger_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charger_id} not found")

    last_fault = (
        db.query(Fault)
        .filter(Fault.charger_id == charger.id)
        .order_by(desc(Fault.timestamp))
        .first()
    )
    cp_live = get_active_charge_point(charger_id) is not None

    return {
        "charger_id": charger.charge_point_id,
        "name": charger.name,
        "ocpp": {
            "connected": cp_live,
            "status": charger.status,
            "availability": charger.availability,
            "last_heartbeat": charger.last_heartbeat.isoformat() if charger.last_heartbeat else None,
        },
        "maintenance": {
            "mode": bool(charger.maintenance_mode),
            "reason": charger.maintenance_reason,
            "started_at": charger.maintenance_started_at.isoformat() if charger.maintenance_started_at else None,
            "started_by": charger.maintenance_started_by,
        },
        "last_fault": (
            {
                "fault_type": last_fault.fault_type,
                "message": last_fault.message,
                "timestamp": last_fault.timestamp.isoformat() if last_fault.timestamp else None,
                "cleared": bool(last_fault.cleared),
            }
            if last_fault else None
        ),
        "tariff_per_kwh": float(charger.tariff_per_kwh or Decimal("0.10")),
    }


@app.post("/api/ocpp/{charge_point_id}/change-availability", response_model=OcppOperationResponse)
async def ocpp_change_availability(charge_point_id: str, request: ChangeAvailabilityRequest, db: Session = Depends(get_db), _: dict = Depends(require_admin_or_staff_admin)):
    """OCPP 1.6 ChangeAvailability"""
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charge_point_id} not found")
    cp = get_active_charge_point(charge_point_id)
    if not cp:
        return OcppOperationResponse(success=False, message=f"Charger {charge_point_id} is not connected.")
    resp = await cp.change_availability(request.connector_id, request.type)
    if not resp:
        return OcppOperationResponse(success=False, message="No response from charger.")
    status = getattr(resp, "status", "Unknown")
    return OcppOperationResponse(success=status in ("Accepted", "Scheduled"), message=f"Status: {status}", data={"status": status})


@app.post("/api/ocpp/{charge_point_id}/clear-cache", response_model=OcppOperationResponse)
async def ocpp_clear_cache(charge_point_id: str, db: Session = Depends(get_db), _: dict = Depends(require_admin_or_staff_admin)):
    """OCPP 1.6 ClearCache"""
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charge_point_id} not found")
    cp = get_active_charge_point(charge_point_id)
    if not cp:
        return OcppOperationResponse(success=False, message=f"Charger {charge_point_id} is not connected.")
    resp = await cp.clear_cache()
    if not resp:
        return OcppOperationResponse(success=False, message="No response from charger.")
    status = getattr(resp, "status", "Unknown")
    return OcppOperationResponse(success=status == "Accepted", message=f"Status: {status}", data={"status": status})


@app.post("/api/ocpp/{charge_point_id}/reset", response_model=OcppOperationResponse)
async def ocpp_reset(charge_point_id: str, request: ResetRequest, db: Session = Depends(get_db), _: dict = Depends(require_admin_or_staff_admin)):
    """OCPP 1.6 Reset"""
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charge_point_id} not found")
    cp = get_active_charge_point(charge_point_id)
    if not cp:
        return OcppOperationResponse(success=False, message=f"Charger {charge_point_id} is not connected.")
    resp = await cp.reset(request.type)
    if not resp:
        return OcppOperationResponse(success=False, message="No response from charger.")
    status = getattr(resp, "status", "Unknown")
    return OcppOperationResponse(success=status == "Accepted", message=f"Status: {status}", data={"status": status})


@app.post("/api/ocpp/{charge_point_id}/unlock-connector", response_model=OcppOperationResponse)
async def ocpp_unlock_connector(charge_point_id: str, request: UnlockConnectorRequest, db: Session = Depends(get_db), _: dict = Depends(require_admin_or_staff_admin)):
    """OCPP 1.6 UnlockConnector"""
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charge_point_id} not found")
    cp = get_active_charge_point(charge_point_id)
    if not cp:
        return OcppOperationResponse(success=False, message=f"Charger {charge_point_id} is not connected.")
    resp = await cp.unlock_connector(request.connector_id)
    if not resp:
        return OcppOperationResponse(success=False, message="No response from charger.")
    status = getattr(resp, "status", "Unknown")
    return OcppOperationResponse(success=status == "Unlocked", message=f"Status: {status}", data={"status": status})


@app.post("/api/ocpp/{charge_point_id}/get-diagnostics", response_model=OcppOperationResponse)
async def ocpp_get_diagnostics(charge_point_id: str, request: GetDiagnosticsRequest, db: Session = Depends(get_db), _: dict = Depends(require_admin_or_staff_admin)):
    """OCPP 1.6 GetDiagnostics"""
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charge_point_id} not found")
    cp = get_active_charge_point(charge_point_id)
    if not cp:
        return OcppOperationResponse(success=False, message=f"Charger {charge_point_id} is not connected.")
    resp = await cp.get_diagnostics(
        location=request.location, retries=request.retries,
        retry_interval=request.retry_interval,
        start_time=request.start_time, stop_time=request.stop_time
    )
    if not resp:
        return OcppOperationResponse(success=False, message="No response from charger.")
    file_name = getattr(resp, "file_name", None)
    return OcppOperationResponse(success=True, message=f"Diagnostics file: {file_name or 'N/A'}", data={"file_name": file_name})


# IMPORTANT: bulk route MUST be registered BEFORE the {charge_point_id} variant.
# FastAPI/Starlette matches routes in registration order — if the parameterized
# route comes first, "bulk" gets bound to charge_point_id and the request hits
# the single-charger handler, which 404s because no charger has id "bulk".
@app.post("/api/ocpp/bulk/update-firmware")
async def ocpp_bulk_update_firmware(request: BulkUpdateFirmwareRequest, db: Session = Depends(get_db), _: dict = Depends(require_admin_or_staff_admin)):
    """Send UpdateFirmware to multiple chargers at once. If charge_point_ids is empty, targets all currently connected chargers."""
    from ocpp_server import active_charge_points

    if request.charge_point_ids:
        target_ids = request.charge_point_ids
    else:
        target_ids = list(active_charge_points.keys())

    if not target_ids:
        return {"success": False, "message": "No chargers specified and none are currently connected.", "results": []}

    delay = max(0.0, min(float(request.delay_between_seconds or 1.0), 10.0))
    results = []

    for idx, cp_id in enumerate(target_ids):
        if idx > 0 and delay > 0:
            await asyncio.sleep(delay)

        cp = get_active_charge_point(cp_id)
        if not cp:
            results.append({"charge_point_id": cp_id, "success": False, "message": "Not connected"})
            continue

        try:
            await cp.update_firmware(
                location=request.location,
                retrieve_date=request.retrieve_date,
                retries=request.retries,
                retry_interval=request.retry_interval,
            )
            results.append({"charge_point_id": cp_id, "success": True, "message": "Command sent"})
            logger.info(f"Bulk UpdateFirmware sent to {cp_id}")
        except Exception as e:
            results.append({"charge_point_id": cp_id, "success": False, "message": str(e)})
            logger.error(f"Bulk UpdateFirmware error for {cp_id}: {e}")

    sent = sum(1 for r in results if r["success"])
    failed = len(results) - sent
    return {
        "success": failed == 0,
        "message": f"Sent to {sent}/{len(results)} charger(s). {failed} failed.",
        "results": results,
    }


@app.post("/api/ocpp/{charge_point_id}/update-firmware", response_model=OcppOperationResponse)
async def ocpp_update_firmware(charge_point_id: str, request: UpdateFirmwareRequest, db: Session = Depends(get_db), _: dict = Depends(require_admin_or_staff_admin)):
    """OCPP 1.6 UpdateFirmware"""
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charge_point_id} not found")
    cp = get_active_charge_point(charge_point_id)
    if not cp:
        return OcppOperationResponse(success=False, message=f"Charger {charge_point_id} is not connected.")
    resp = await cp.update_firmware(
        location=request.location, retrieve_date=request.retrieve_date,
        retries=request.retries, retry_interval=request.retry_interval
    )
    return OcppOperationResponse(success=True, message="UpdateFirmware command sent (no response expected in OCPP 1.6).")


@app.post("/api/ocpp/{charge_point_id}/reserve-now", response_model=OcppOperationResponse)
async def ocpp_reserve_now(charge_point_id: str, request: ReserveNowRequest, db: Session = Depends(get_db), _: dict = Depends(require_admin_or_staff_admin)):
    """OCPP 1.6 ReserveNow"""
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charge_point_id} not found")
    cp = get_active_charge_point(charge_point_id)
    if not cp:
        return OcppOperationResponse(success=False, message=f"Charger {charge_point_id} is not connected.")
    resp = await cp.reserve_now(
        connector_id=request.connector_id, expiry_date=request.expiry_date,
        id_tag=request.id_tag, reservation_id=request.reservation_id
    )
    if not resp:
        return OcppOperationResponse(success=False, message="No response from charger.")
    status = getattr(resp, "status", "Unknown")
    return OcppOperationResponse(success=status == "Accepted", message=f"Status: {status}", data={"status": status})


@app.post("/api/ocpp/{charge_point_id}/cancel-reservation", response_model=OcppOperationResponse)
async def ocpp_cancel_reservation(charge_point_id: str, request: CancelReservationRequest, db: Session = Depends(get_db), _: dict = Depends(require_admin_or_staff_admin)):
    """OCPP 1.6 CancelReservation"""
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charge_point_id} not found")
    cp = get_active_charge_point(charge_point_id)
    if not cp:
        return OcppOperationResponse(success=False, message=f"Charger {charge_point_id} is not connected.")
    resp = await cp.cancel_reservation(request.reservation_id)
    if not resp:
        return OcppOperationResponse(success=False, message="No response from charger.")
    status = getattr(resp, "status", "Unknown")
    return OcppOperationResponse(success=status == "Accepted", message=f"Status: {status}", data={"status": status})


@app.post("/api/ocpp/{charge_point_id}/data-transfer", response_model=OcppOperationResponse)
async def ocpp_data_transfer(charge_point_id: str, request: DataTransferRequest, db: Session = Depends(get_db), _: dict = Depends(require_admin_or_staff_admin)):
    """OCPP 1.6 DataTransfer"""
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charge_point_id} not found")
    cp = get_active_charge_point(charge_point_id)
    if not cp:
        return OcppOperationResponse(success=False, message=f"Charger {charge_point_id} is not connected.")
    resp = await cp.data_transfer(vendor_id=request.vendor_id, message_id=request.message_id, data=request.data)
    if not resp:
        return OcppOperationResponse(success=False, message="No response from charger.")
    status = getattr(resp, "status", "Unknown")
    resp_data = getattr(resp, "data", None)
    if status == "Invalid":
        msg = (
            "Status: Invalid — charger rejected the vendor payload (wrong schedule fields, time window, "
            "or feature not enabled). GAC firmware uses non-standard OCPP DataTransfer status."
        )
    elif status == "Timeout":
        msg = (
            "Status: Timeout — no CallResult from the charger within 90s. "
            "Some GAC firmware only replies to Message ID ChargingSchedule (not SetChargingSchedule); "
            "if both time out, the station may not support this vendor command."
        )
    else:
        msg = f"Status: {status}"
    return OcppOperationResponse(success=status == "Accepted", message=msg, data={"status": status, "data": resp_data})


@app.post("/api/ocpp/{charge_point_id}/gac-set-charging-schedule", response_model=OcppOperationResponse)
async def ocpp_gac_set_charging_schedule(
    charge_point_id: str,
    request: GacSetChargingScheduleRequest,
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """GAC vendor-specific scheduled charging via DataTransfer.

    Sends SetChargingSchedule with base64-encoded JSON payload as required by GAC firmware.
    Confirmed format: full ISO datetime with timezone (e.g. "2026-04-13T11:30:00+08:00").

    dateSchedule day numbers: 1=Mon, 2=Tue, 3=Wed, 4=Thu, 5=Fri, 6=Sat, 7=Sun
    startTime / endTime: "HH:MM" 24-hour format — server builds full ISO datetime in MYT (UTC+8).
    """
    import base64, json as _json

    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charge_point_id} not found")
    cp = get_active_charge_point(charge_point_id)
    if not cp:
        return OcppOperationResponse(success=False, message=f"Charger {charge_point_id} is not connected.")

    # Validate time format
    time_pattern = re.compile(r'^\d{2}:\d{2}$')
    if not time_pattern.match(request.start_time) or not time_pattern.match(request.end_time):
        raise HTTPException(status_code=400, detail="startTime and endTime must be in HH:MM format (e.g. '08:00')")

    # Validate day numbers
    valid_days = set(range(1, 8))  # 1–7
    if not all(d in valid_days for d in request.date_schedule):
        raise HTTPException(status_code=400, detail="dateSchedule values must be 1–7 (1=Mon ... 7=Sun)")

    # Build full ISO datetime with MYT timezone (+08:00)
    myt = timezone(timedelta(hours=8))
    if request.date:
        try:
            base_date = datetime.strptime(request.date, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="date must be in YYYY-MM-DD format")
    else:
        base_date = datetime.now(myt).date()

    start_h, start_m = map(int, request.start_time.split(":"))
    end_h, end_m = map(int, request.end_time.split(":"))

    start_dt = datetime(base_date.year, base_date.month, base_date.day, start_h, start_m, 0, tzinfo=myt)
    end_dt = datetime(base_date.year, base_date.month, base_date.day, end_h, end_m, 0, tzinfo=myt)

    start_iso = start_dt.strftime("%Y-%m-%dT%H:%M:%S+08:00")
    end_iso = end_dt.strftime("%Y-%m-%dT%H:%M:%S+08:00")

    # Build payload and base64-encode as required by GAC firmware
    payload = {
        "purpose": request.purpose,
        "reservationId": request.reservation_id,
        "recurrency": request.recurrency,
        "startTime": start_iso,
        "endTime": end_iso,
        "dateSchedule": request.date_schedule,
    }
    encoded_data = base64.b64encode(_json.dumps(payload, separators=(',', ':')).encode()).decode()

    logger.info(
        f"GAC SetChargingSchedule → {charge_point_id}: "
        f"days={request.date_schedule} {start_iso}–{end_iso} "
        f"recurrency={request.recurrency} purpose={request.purpose}"
    )

    resp = await cp.data_transfer(
        vendor_id="GAC",
        message_id="SetChargingSchedule",
        data=encoded_data,
    )

    if not resp:
        return OcppOperationResponse(success=False, message="No response from charger.")

    status = getattr(resp, "status", "Unknown")
    resp_data = getattr(resp, "data", None)

    if status == "Accepted":
        day_names = {1:"Mon",2:"Tue",3:"Wed",4:"Thu",5:"Fri",6:"Sat",7:"Sun"}
        days_str = ", ".join(day_names.get(d, str(d)) for d in request.date_schedule)
        msg = f"Schedule set: {request.start_time}–{request.end_time} on {days_str}"
    elif status == "Invalid":
        msg = "Charger rejected the schedule (status: Invalid). Check time format or whether the feature is enabled on this unit."
    elif status == "Timeout":
        msg = "No response from charger within timeout. The unit may not support SetChargingSchedule."
    else:
        msg = f"Status: {status}"

    return OcppOperationResponse(
        success=status == "Accepted",
        message=msg,
        data={"status": status, "payload_sent": payload, "data": resp_data},
    )


@app.post("/api/ocpp/{charge_point_id}/get-local-list-version", response_model=OcppOperationResponse)
async def ocpp_get_local_list_version(charge_point_id: str, db: Session = Depends(get_db), _: dict = Depends(require_admin_or_staff_admin)):
    """OCPP 1.6 GetLocalListVersion"""
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charge_point_id} not found")
    cp = get_active_charge_point(charge_point_id)
    if not cp:
        return OcppOperationResponse(success=False, message=f"Charger {charge_point_id} is not connected.")
    resp = await cp.get_local_list_version()
    if not resp:
        return OcppOperationResponse(success=False, message="No response from charger.")
    version = getattr(resp, "list_version", None)
    return OcppOperationResponse(success=True, message=f"Local list version: {version}", data={"list_version": version})


@app.post("/api/ocpp/{charge_point_id}/send-local-list", response_model=OcppOperationResponse)
async def ocpp_send_local_list(charge_point_id: str, request: SendLocalListRequest, db: Session = Depends(get_db), _: dict = Depends(require_admin_or_staff_admin)):
    """OCPP 1.6 SendLocalList"""
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charge_point_id} not found")
    cp = get_active_charge_point(charge_point_id)
    if not cp:
        return OcppOperationResponse(success=False, message=f"Charger {charge_point_id} is not connected.")
    resp = await cp.send_local_list(
        list_version=request.list_version, update_type=request.update_type,
        local_authorization_list=request.local_authorization_list
    )
    if not resp:
        return OcppOperationResponse(success=False, message="No response from charger.")
    status = getattr(resp, "status", "Unknown")
    return OcppOperationResponse(success=status == "Accepted", message=f"Status: {status}", data={"status": status})


@app.post("/api/ocpp/{charge_point_id}/trigger-message", response_model=OcppOperationResponse)
async def ocpp_trigger_message(charge_point_id: str, request: TriggerMessageRequest, db: Session = Depends(get_db), _: dict = Depends(require_admin_or_staff_admin)):
    """OCPP 1.6 TriggerMessage"""
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charge_point_id} not found")
    cp = get_active_charge_point(charge_point_id)
    if not cp:
        return OcppOperationResponse(success=False, message=f"Charger {charge_point_id} is not connected.")
    resp = await cp.trigger_message(
        requested_message=request.requested_message, connector_id=request.connector_id
    )
    if not resp:
        return OcppOperationResponse(success=False, message="No response from charger.")
    status = getattr(resp, "status", "Unknown")
    return OcppOperationResponse(success=status in ("Accepted", "NotImplemented"), message=f"Status: {status}", data={"status": status})


@app.post("/api/ocpp/{charge_point_id}/get-composite-schedule", response_model=OcppOperationResponse)
async def ocpp_get_composite_schedule(charge_point_id: str, request: GetCompositeScheduleRequest, db: Session = Depends(get_db), _: dict = Depends(require_admin_or_staff_admin)):
    """OCPP 1.6 GetCompositeSchedule"""
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charge_point_id} not found")
    cp = get_active_charge_point(charge_point_id)
    if not cp:
        return OcppOperationResponse(success=False, message=f"Charger {charge_point_id} is not connected.")
    resp = await cp.get_composite_schedule(
        connector_id=request.connector_id, duration=request.duration,
        charging_rate_unit=request.charging_rate_unit
    )
    if not resp:
        return OcppOperationResponse(success=False, message="No response from charger.")
    status = getattr(resp, "status", "Unknown")
    # 1.6 returns the periods under charging_schedule; 2.0.1 wraps them in a
    # CompositeSchedule and calls the field `schedule`. Reading only the 1.6
    # name handed back a null schedule for every 2.0.1 charger, which defeats
    # the point of the call — this is how you confirm the limit that will
    # actually be applied.
    schedule = getattr(resp, "charging_schedule", None)
    if schedule is None:
        schedule = getattr(resp, "schedule", None)
    return OcppOperationResponse(success=status == "Accepted", message=f"Status: {status}", data={"status": status, "charging_schedule": schedule})


# ── OCPP 2.0.1 device model ──
# 2.0.1 replaces GetConfiguration/ChangeConfiguration with an addressed device
# model: every setting is a (component, variable) pair. There is no 1.6
# equivalent, so these three are the only operations in the console that are
# 2.0.1-only — the guard below is the mirror image of the ones in the 2.0.1
# handler that reject 1.6-only operations.

def _all_attributes_accepted(results: list) -> bool:
    """The library hands back the wire payload untouched, and chargers differ on
    whether they send attributeStatus or attribute_status. Accept either."""
    if not results:
        return False
    return all(
        (r or {}).get("attributeStatus", (r or {}).get("attribute_status")) == "Accepted"
        for r in results
    )


def _require_v201(cp: Any, charge_point_id: str, operation: str) -> None:
    if getattr(cp, "ocpp_version", "1.6") != "2.0.1":
        raise OcppOperationUnsupported(
            f"{operation} is an OCPP 2.0.1 operation and {charge_point_id} is "
            f"connected over OCPP {getattr(cp, 'ocpp_version', '1.6')}"
        )


@app.post("/api/ocpp/{charge_point_id}/get-variables", response_model=OcppOperationResponse)
async def ocpp_get_variables(charge_point_id: str, request: GetVariablesRequest, db: Session = Depends(get_db), _: dict = Depends(require_admin_or_staff_admin)):
    """OCPP 2.0.1 GetVariables — read settings out of the device model."""
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charge_point_id} not found")
    cp = get_active_charge_point(charge_point_id)
    if not cp:
        return OcppOperationResponse(success=False, message=f"Charger {charge_point_id} is not connected.")
    _require_v201(cp, charge_point_id, "GetVariables")
    resp = await cp.get_variables([(i.component, i.variable) for i in request.items])
    if not resp:
        return OcppOperationResponse(success=False, message="No response from charger.")
    results = getattr(resp, "get_variable_result", None) or []
    accepted = _all_attributes_accepted(results)
    return OcppOperationResponse(
        success=accepted,
        message=f"{len(results)} variable(s) read",
        data={"get_variable_result": results},
    )


@app.post("/api/ocpp/{charge_point_id}/set-variables", response_model=OcppOperationResponse)
async def ocpp_set_variables(charge_point_id: str, request: SetVariablesRequest, db: Session = Depends(get_db), _: dict = Depends(require_admin_or_staff_admin)):
    """OCPP 2.0.1 SetVariables — write settings into the device model."""
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charge_point_id} not found")
    cp = get_active_charge_point(charge_point_id)
    if not cp:
        return OcppOperationResponse(success=False, message=f"Charger {charge_point_id} is not connected.")
    _require_v201(cp, charge_point_id, "SetVariables")
    resp = await cp.set_variables([(i.component, i.variable, i.value) for i in request.items])
    if not resp:
        return OcppOperationResponse(success=False, message="No response from charger.")
    results = getattr(resp, "set_variable_result", None) or []
    accepted = _all_attributes_accepted(results)
    return OcppOperationResponse(
        success=accepted,
        message=f"{len(results)} variable(s) written",
        data={"set_variable_result": results},
    )


@app.post("/api/ocpp/{charge_point_id}/get-base-report", response_model=OcppOperationResponse)
async def ocpp_get_base_report(charge_point_id: str, request: GetBaseReportRequest, db: Session = Depends(get_db), _: dict = Depends(require_admin_or_staff_admin)):
    """OCPP 2.0.1 GetBaseReport.

    The reply only acknowledges the request; the device model itself arrives
    afterwards as a series of NotifyReport calls, which the 2.0.1 handler logs.
    """
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charge_point_id} not found")
    cp = get_active_charge_point(charge_point_id)
    if not cp:
        return OcppOperationResponse(success=False, message=f"Charger {charge_point_id} is not connected.")
    _require_v201(cp, charge_point_id, "GetBaseReport")
    resp = await cp.get_base_report(report_base=request.report_base)
    if not resp:
        return OcppOperationResponse(success=False, message="No response from charger.")
    status = getattr(resp, "status", "Unknown")
    return OcppOperationResponse(
        success=status == "Accepted",
        message=f"Status: {status} — contents follow as NotifyReport in the logs",
        data={"status": status},
    )


@app.post("/api/ocpp/{charge_point_id}/clear-charging-profile", response_model=OcppOperationResponse)
async def ocpp_clear_charging_profile(charge_point_id: str, request: ClearChargingProfileRequest, db: Session = Depends(get_db), _: dict = Depends(require_admin_or_staff_admin)):
    """OCPP 1.6 ClearChargingProfile"""
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charge_point_id} not found")
    cp = get_active_charge_point(charge_point_id)
    if not cp:
        return OcppOperationResponse(success=False, message=f"Charger {charge_point_id} is not connected.")
    resp = await cp.clear_charging_profile(
        id=request.id, connector_id=request.connector_id,
        charging_profile_purpose=request.charging_profile_purpose,
        stack_level=request.stack_level
    )
    if not resp:
        return OcppOperationResponse(success=False, message="No response from charger.")
    status = getattr(resp, "status", "Unknown")
    return OcppOperationResponse(success=status == "Accepted", message=f"Status: {status}", data={"status": status})


@app.post("/api/ocpp/{charge_point_id}/set-charging-profile", response_model=OcppOperationResponse)
async def ocpp_set_charging_profile(charge_point_id: str, request: SetChargingProfileRequest, db: Session = Depends(get_db), _: dict = Depends(require_admin_or_staff_admin)):
    """OCPP 1.6 SetChargingProfile"""
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charge_point_id} not found")
    cp = get_active_charge_point(charge_point_id)
    if not cp:
        return OcppOperationResponse(success=False, message=f"Charger {charge_point_id} is not connected.")
    resp = await cp.set_charging_profile(
        connector_id=request.connector_id,
        cs_charging_profiles=request.cs_charging_profiles
    )
    if not resp:
        return OcppOperationResponse(success=False, message="No response from charger.")
    status = getattr(resp, "status", "Unknown")
    return OcppOperationResponse(success=status == "Accepted", message=f"Status: {status}", data={"status": status})


# Charging Control Endpoints
class StartChargingRequest(BaseModel):
    charger_id: str  # charge_point_id
    connector_id: int = 1
    id_tag: str = "APP_USER"


class StopChargingRequest(BaseModel):
    transaction_id: int = 0
    charger_id: Optional[str] = None  # optional charge_point_id for best-effort stop


class ChargingResponse(BaseModel):
    success: bool
    message: str
    transaction_id: Optional[int] = None


@app.post("/api/charging/start", response_model=ChargingResponse, status_code=200)
async def start_charging(request: StartChargingRequest, db: Session = Depends(get_db), _auth: dict = Depends(require_charging_caller)):
    """
    Start charging session via RemoteStartTransaction

    Flow:
    1. AppEV sends request → ChargingPlatform API
    2. ChargingPlatform validates charger status
    3. ChargingPlatform sends RemoteStartTransaction to charger via OCPP
    4. Charger starts charging and sends StartTransaction back
    5. Returns success response to AppEV
    """
    try:
        # An ordinary customer may start, under two limits that do not apply to
        # staff. The id_tag is taken from the session rather than the request,
        # so a customer cannot start under someone else's identity, and it is
        # what makes the session theirs for /api/me/session/active. One active
        # session at a time also stops a single account occupying several guns.
        if _auth.get("mode") == "user":
            _me = _auth["user"]
            request.id_tag = str(_me.id)
            mine = db.query(ChargingSession).filter(
                ChargingSession.user_id == str(_me.id),
                ChargingSession.status.in_(["active", "pending"]),
            ).first()
            if mine:
                return ChargingResponse(
                    success=False,
                    message="You already have a charging session in progress.",
                )

        logger.info(f"Start charging request received: charger_id={request.charger_id}, connector_id={request.connector_id}, id_tag={request.id_tag}")
        
        # Check if charger exists
        charger = db.query(Charger).filter(Charger.charge_point_id == request.charger_id).first()
        if not charger:
            logger.warning(f"Charger {request.charger_id} not found")
            return ChargingResponse(
                success=False,
                message=f"Charger {request.charger_id} not found"
            )
        
        # A charger with no tenant has no invoice to bill, so it does not
        # start. Checked before the connector and online checks because this
        # one is about money rather than hardware: it should read the same
        # whether or not the gun happens to be plugged in.
        if not tenant_is_assigned(charger):
            logger.warning(
                "Start refused for %s: no tenant assigned", request.charger_id)
            return ChargingResponse(
                success=False,
                message="This charger is not commissioned yet. "
                        "Assign it to a fleet operator before charging.",
            )

        # Validate connector_id
        max_connectors = charger.number_of_connectors if hasattr(charger, 'number_of_connectors') and charger.number_of_connectors else 1
        if request.connector_id < 1 or request.connector_id > max_connectors:
            logger.warning(f"Invalid connector_id {request.connector_id} for charger with {max_connectors} connector(s)")
            return ChargingResponse(
                success=False,
                message=f"Invalid connector_id. Charger has {max_connectors} connector(s)"
            )
        
        # Check if charger is online
        if charger.status != "online":
            logger.warning(f"Charger {request.charger_id} is offline (status: {charger.status})")
            return ChargingResponse(
                success=False,
                message=f"Charger {request.charger_id} is offline"
            )
        
        # Check if charger is available.
        #
        # `availability` is one field for the whole charger, so on a dual-gun
        # unit the first gun to start charging sets it to "charging" and the
        # second gun can never be started. The guns are independent, so the
        # question that actually matters is whether *this* connector is busy.
        # Only fall back to the charger-wide verdict for states that really do
        # affect the whole unit (faulted, unavailable).
        #
        # A session whose connector is unknown counts as busy on every gun. The
        # TNG kiosk opens its pending session without one, and a paid session
        # must never be the reason this check decides a gun is free.
        # "finishing" belongs with the startable states. The transaction has
        # ended but the charger keeps the EV session alive for a short while and
        # will accept a fresh start — DC3001 accepted three in a row from
        # Finishing on 17 August, each within forty seconds, and only refused one
        # attempted fifteen minutes later. Blocking it here would remove a
        # working path; let the charger be the one to decide it has timed out.
        if charger.availability not in ["available", "preparing", "finishing"]:
            connector_busy = db.query(ChargingSession).filter(
                ChargingSession.charger_id == charger.id,
                or_(
                    ChargingSession.connector_id == request.connector_id,
                    ChargingSession.connector_id.is_(None),
                ),
                ChargingSession.status.in_(["active", "pending"]),
            ).first()
            if charger.availability == "charging" and not connector_busy:
                logger.info(
                    f"Charger {request.charger_id} is charging on another connector; "
                    f"connector {request.connector_id} is free — allowing start"
                )
            else:
                logger.warning(f"Charger {request.charger_id} is not available (status: {charger.availability})")
                return ChargingResponse(
                    success=False,
                    message=f"Charger {request.charger_id} is not available (status: {charger.availability})"
                )

        # Get active charge point connection
        charge_point = get_active_charge_point(request.charger_id)
        if not charge_point:
            logger.error(f"Charger {request.charger_id} is not connected to OCPP server")
            return ChargingResponse(
                success=False,
                message=f"Charger {request.charger_id} is not connected. Please ensure charger is connected to OCPP server."
            )
        
        # Send RemoteStartTransaction to charger via OCPP
        logger.info(f"Sending RemoteStartTransaction to charger {request.charger_id}")
        response = await charge_point.remote_start_transaction(
            connector_id=request.connector_id,
            id_tag=request.id_tag
        )
        
        if response and response.status == "Accepted":
            # Create charging session record
            # Note: Transaction ID will be updated when StartTransaction is received from charger
            # Don't create session with transaction_id = 0 (unique constraint violation)
            # Instead, create pending session without transaction_id, or wait for StartTransaction
            try:
                # Check if pending session already exists. Scoped to the
                # connector: a pending session on gun 1 must not be mistaken
                # for gun 2's, or gun 2 never gets a session of its own and
                # its StartTransaction later adopts gun 1's row.
                existing_pending = db.query(ChargingSession).filter(
                    ChargingSession.charger_id == charger.id,
                    ChargingSession.connector_id == request.connector_id,
                    ChargingSession.status == "pending"
                ).first()

                if not existing_pending:
                    # Create pending session using a unique negative transaction_id.
                    # We flush first to get the auto-increment PK, then set
                    # transaction_id = -session.id so it's unique and clearly temporary.
                    # on_start_transaction will overwrite it with the real assigned ID.
                    session = ChargingSession(
                        charger_id=charger.id,
                        connector_id=request.connector_id,
                        transaction_id=0,  # placeholder; replaced below after flush
                        start_time=datetime.now(MYT).replace(tzinfo=None),
                        status="pending",
                        user_id=request.id_tag
                    )
                    db.add(session)
                    db.flush()  # populate session.id from auto-increment
                    session.transaction_id = -session.id  # unique negative value
                    db.commit()
                
                # Update charger availability to "charging" or "unavailable" since it's now in use
                # This ensures dashboard and AppEV show correct state immediately
                charger.availability = "charging"  # Set to charging since we just started
                db.commit()
                
                logger.info(f"Charging started successfully for charger {request.charger_id}, availability set to 'charging'")
                return ChargingResponse(
                    success=True,
                    message="Charging started successfully. Charger is starting...",
                    transaction_id=0  # Will be updated when transaction starts
                )
            except Exception as e:
                logger.error(f"Error creating pending session: {e}", exc_info=True)
                db.rollback()
                # Still return success - charger might start charging anyway
                return ChargingResponse(
                    success=True,
                    message="Charging request sent. Waiting for charger to start...",
                    transaction_id=0
                )
        else:
            # Charger didn't respond or rejected
            if not response:
                # Timeout or no response - charger might still start charging locally
                # Don't fail, just log and return success
                logger.warning(f"Charger {request.charger_id} did not respond to RemoteStartTransaction. Charger may start charging locally.")
                # Update charger availability to preparing
                charger.availability = "preparing"
                db.commit()
                return ChargingResponse(
                    success=True,
                    message="Charging request sent. Charger may start charging locally. Waiting for confirmation...",
                    transaction_id=0
                )
            else:
                status = response.status if hasattr(response, 'status') else str(response)
                if status == "Rejected":
                    # This is where the unplug advice belongs — after the charger
                    # has actually refused, not before it has been asked. A
                    # connector that has been sitting in Finishing has usually
                    # timed out its EV session, and replugging is the remedy.
                    if _connector_state(charger, request.connector_id) == "finishing":
                        error_msg = (
                            f"The charger refused the start. Gun {request.connector_id} has finished "
                            f"its last session and appears to have timed out with the cable still in — "
                            f"unplug it and plug in again, then start."
                        )
                    else:
                        error_msg = "Charger rejected the start request. Charger may be unavailable or already charging."
                elif status == "NotSupported":
                    error_msg = "Charger does not support RemoteStartTransaction."
                else:
                    error_msg = f"Failed to start charging: {status}"
                
                logger.error(f"RemoteStartTransaction failed for {request.charger_id}: {error_msg}")
                return ChargingResponse(
                    success=False,
                    message=error_msg
                )
            
    except Exception as e:
        logger.error(f"Error starting charging: {e}", exc_info=True)
        return ChargingResponse(
            success=False,
            message="An unexpected error occurred"
        )


@app.post("/api/charging/stop", response_model=ChargingResponse, status_code=200)
async def stop_charging(request: StopChargingRequest, db: Session = Depends(get_db), _auth: dict = Depends(require_charging_caller)):
    """
    Stop charging session via RemoteStopTransaction
    
    Flow:
    1. AppEV sends stop request → ChargingPlatform API
    2. ChargingPlatform finds active session
    3. ChargingPlatform sends RemoteStopTransaction to charger via OCPP
    4. Charger stops charging and sends StopTransaction back
    5. Returns success response to AppEV
    """
    try:
        logger.info(f"Stop charging request received: transaction_id={request.transaction_id}, charger_id={request.charger_id}")
        
        session = None
        charger = None

        # 1) Normal path: have real transaction_id → look up session
        if request.transaction_id and request.transaction_id > 0:
            session = db.query(ChargingSession).filter(
                ChargingSession.transaction_id == request.transaction_id,
                ChargingSession.status.in_(["active", "pending", "interrupted", "stopping"]),
            ).first()
            if not session:
                logger.warning(f"Session with transaction_id {request.transaction_id} not found")
        # 2) Resolve charger + session when caller sends charger_id (dashboard often sends transaction_id=0)
        if not session and request.charger_id:
            logger.info(f"Resolving session by charger_id={request.charger_id}")
            charger = db.query(Charger).filter(Charger.charge_point_id == request.charger_id).first()
            if not charger:
                logger.error("Charger not found for fallback stop")
                return ChargingResponse(
                    success=False,
                    message=f"Charger {request.charger_id} not found"
                )
            session = (
                db.query(ChargingSession)
                .filter(
                    ChargingSession.charger_id == charger.id,
                    ChargingSession.transaction_id > 0,
                    ChargingSession.status.in_(
                        ["active", "pending", "interrupted", "stopping"]
                    ),
                )
                .order_by(desc(ChargingSession.start_time))
                .first()
            )
            if session:
                logger.info(
                    f"Using session transaction_id={session.transaction_id} status={session.status} for RemoteStop"
                )
        elif session:
            charger = db.query(Charger).filter(Charger.id == session.charger_id).first()
            if not charger:
                logger.error("Charger not found for session")
                return ChargingResponse(
                    success=False,
                    message="Charger not found"
                )
        
        if not charger:
            # Neither a valid session nor charger_id provided
            return ChargingResponse(
                success=False,
                message="No active charging session found and no charger_id provided for fallback stop"
            )

        # A customer may stop only their own session. Staff keep the operator
        # fallback that stops whatever is running on a charger, because that is
        # what a support call needs; a customer must never reach it, or sending
        # someone else's charger_id would cut their charge short.
        if _auth.get("mode") == "user":
            if session is None or not _session_belongs_to(session, _auth["user"]):
                logger.warning(
                    "Stop refused: user %s does not own session %s",
                    _auth.get("user_id"), getattr(session, "id", None),
                )
                return ChargingResponse(
                    success=False,
                    message="No charging session of yours is running on this charger.",
                )

        # Get active charge point connection
        charge_point = get_active_charge_point(charger.charge_point_id)
        if not charge_point:
            logger.error(f"Charger {charger.charge_point_id} is not connected to OCPP server")
            return ChargingResponse(
                success=False,
                message=f"Charger {charger.charge_point_id} is not connected"
            )
        
        # OCPP RemoteStopTransaction requires the charger's current transaction id — never send 0
        txn_id_for_stop = 0
        if session and session.transaction_id and int(session.transaction_id) > 0:
            txn_id_for_stop = int(session.transaction_id)
        elif request.transaction_id and request.transaction_id > 0:
            txn_id_for_stop = int(request.transaction_id)
        if txn_id_for_stop <= 0:
            # Desync recovery. Our session can be closed while the charger is
            # still running — a missed StopTransaction, a dropped socket, or a
            # StatusNotification that never came. The charger keeps stamping
            # its live transaction id on every MeterValues, so the newest
            # reading is direct evidence of what it still believes is open.
            # Meter timestamps are Malaysia wall time, so the window has to be
            # measured on that clock. Comparing them against utcnow made a
            # "last 30 minutes" filter reach back eight and a half hours.
            window_start = (datetime.now(UTC) + timedelta(hours=8)).replace(tzinfo=None) - timedelta(minutes=30)
            candidates = db.query(MeterValue).filter(
                MeterValue.charger_id == charger.id,
                MeterValue.transaction_id.isnot(None),
                MeterValue.transaction_id > 0,
                MeterValue.timestamp >= window_start,
            ).order_by(desc(MeterValue.timestamp)).limit(20).all()

            for mv in candidates:
                # A charger keeps sending meter values for a while after a
                # transaction ends, so the newest reading is not proof that its
                # transaction is still open. Stopping a finished one is refused
                # by the charger and leaves the live session running, which is
                # what happened on DC3001 when a second Stop was answered
                # Rejected. Skip any transaction we have already closed.
                closed = db.query(ChargingSession).filter(
                    ChargingSession.transaction_id == int(mv.transaction_id),
                    ChargingSession.status.in_(["completed", "interrupted"]),
                ).first()
                if closed:
                    continue
                txn_id_for_stop = int(mv.transaction_id)
                logger.warning(
                    f"RemoteStop desync recovery on {charger.charge_point_id}: no open session, "
                    f"using transaction_id={txn_id_for_stop} from a meter reading at {mv.timestamp}"
                )
                break

        if txn_id_for_stop <= 0:
            logger.error(
                f"Cannot RemoteStop: no transaction id (charger={charger.charge_point_id}, session={session})"
            )
            return ChargingResponse(
                success=False,
                message="No active transaction to stop. Refresh the page; if charging continues, check OCPP session state.",
            )

        logger.info(f"Sending RemoteStopTransaction to charger {charger.charge_point_id} using transaction_id={txn_id_for_stop}")
        response = await charge_point.remote_stop_transaction(
            transaction_id=txn_id_for_stop
        )
        
        status = getattr(response, "status", None) if response else None
        if response and status == "Accepted":
            if session:
                session.status = "stopping"
                db.commit()
            logger.info(f"Charging stop requested successfully for charger {charger.charge_point_id} (txn_id={txn_id_for_stop}, status={status})")

            # Fallback: some chargers ACK the RemoteStop but never send a
            # follow-up StopTransaction (DC3001 in test scenarios). That
            # leaves the session 'stopping' forever and the post-charge
            # email never fires. After 30s, if no StopTransaction has
            # arrived, force-close in DB + fire the invoice + settle.
            session_id = session.id if session else None
            charger_id_str = charger.charge_point_id
            if session_id:
                asyncio.create_task(
                    _fallback_close_if_charger_silent(session_id, charger_id_str, 30)
                )

            return ChargingResponse(
                success=True,
                message="Charging stop request sent to charger. It may take a few seconds to stop.",
                transaction_id=txn_id_for_stop,
            )
        if not response:
            logger.error("RemoteStopTransaction: no response from charger")
            return ChargingResponse(
                success=False,
                message="No response from charger for RemoteStopTransaction.",
            )
        logger.error(f"RemoteStopTransaction failed: {status}")
        # Say who refused and what it refused. "Failed to stop charging:
        # Rejected" reads as a platform fault, and on a gun that is plugged in
        # but not charging it is doubly confusing — there was no charging to
        # stop. The charger answered Rejected to a transaction id it issued
        # itself, which is a charger-side decision we cannot override.
        return ChargingResponse(
            success=False,
            message=(
                f"The charger refused the request ({status}). It was asked to end "
                f"transaction {txn_id_for_stop}, which the charger itself reported. "
                f"Nothing on the platform can override that — the charger has to "
                f"accept RequestStopTransaction, or end the transaction itself."
            ),
        )
    except Exception as e:
        logger.error(f"Error stopping charging: {e}", exc_info=True)
        return ChargingResponse(
            success=False,
            message="An unexpected error occurred"
        )


# ==================== VENDOR TEST PORTAL ====================
# Included here rather than with the other routers because it reuses the start
# and stop handlers above, so a vendor's start goes down the same path as the
# dashboard's and cannot drift from it.
from vendor_portal import build_router as _build_vendor_router

app.include_router(_build_vendor_router(
    require_admin=require_admin_or_staff_admin,
    enforce_rate_limit=_enforce_rate_limit,
    start_charging=start_charging,
    stop_charging=stop_charging,
    start_request_model=StartChargingRequest,
    stop_request_model=StopChargingRequest,
    offline_after_minutes=OFFLINE_THRESHOLD_MINUTES,
))


# ==================== CHARGING SCHEDULES ====================

class ChargingScheduleRequest(BaseModel):
    connector_id: int = 1
    id_tag: str = "APP_USER"
    start_time: str          # "HH:MM" 24h
    stop_time: str           # "HH:MM" 24h
    days_of_week: str = "daily"  # "daily" or "0,1,2,..." where 0=Sun
    enabled: bool = True


class ChargingScheduleResponse(BaseModel):
    id: int
    charge_point_id: str
    connector_id: int
    id_tag: str
    start_time: str
    stop_time: str
    days_of_week: str
    enabled: bool
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


def _validate_hhmm(s: str) -> bool:
    try:
        h, m = s.split(":")
        return 0 <= int(h) <= 23 and 0 <= int(m) <= 59
    except Exception:
        return False


@app.get("/api/chargers/{charge_point_id}/schedules", response_model=List[ChargingScheduleResponse])
async def list_charging_schedules(
    charge_point_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List all charging schedules for a charger belonging to the current user."""
    rows = db.query(ChargingSchedule).filter(
        ChargingSchedule.charge_point_id == charge_point_id,
        ChargingSchedule.user_id == current_user.id,
    ).order_by(ChargingSchedule.created_at.desc()).all()
    return rows


@app.post("/api/chargers/{charge_point_id}/schedules", response_model=ChargingScheduleResponse)
async def create_charging_schedule(
    charge_point_id: str,
    payload: ChargingScheduleRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create (or replace) a charging schedule for this charger.
    Simplest UX: one schedule per user per charger — if exists, update it."""
    if not _validate_hhmm(payload.start_time) or not _validate_hhmm(payload.stop_time):
        raise HTTPException(status_code=400, detail="Invalid time format. Use HH:MM (24h).")

    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {charge_point_id} not found")

    # Upsert: one schedule per user per charger
    existing = db.query(ChargingSchedule).filter(
        ChargingSchedule.charge_point_id == charge_point_id,
        ChargingSchedule.user_id == current_user.id,
    ).first()

    if existing:
        existing.connector_id  = payload.connector_id
        existing.id_tag        = payload.id_tag
        existing.start_time    = payload.start_time
        existing.stop_time     = payload.stop_time
        existing.days_of_week  = payload.days_of_week
        existing.enabled       = payload.enabled
        db.commit()
        db.refresh(existing)
        logger.info(f"Updated schedule #{existing.id} for user {current_user.id} / {charge_point_id}")
        await _push_schedule_to_aion_charger(charge_point_id, payload)
        return existing

    row = ChargingSchedule(
        user_id         = current_user.id,
        charger_id      = charger.id,
        charge_point_id = charge_point_id,
        connector_id    = payload.connector_id,
        id_tag          = payload.id_tag,
        start_time      = payload.start_time,
        stop_time       = payload.stop_time,
        days_of_week    = payload.days_of_week,
        enabled         = payload.enabled,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    logger.info(f"Created schedule #{row.id} for user {current_user.id} / {charge_point_id}")
    # Push the schedule to the physical charger too — otherwise the DB row is
    # a dead record. AION firmware >= V2.0.04 handles the actual timer.
    await _push_schedule_to_aion_charger(charge_point_id, payload)
    return row


async def _push_schedule_to_aion_charger(charge_point_id: str, payload) -> None:
    """Disable the charger's built-in scheduler and let the backend
    schedule_worker() loop drive RemoteStart / RemoteStop instead.

    AION firmware V2.0.04 only supports one day per schedule and its
    Sch_Day is a single 0..6 value — insufficient for the multi-day
    (daily / weekdays / weekends) UI the AppEV exposes. We disable the
    firmware timer (Sch_State=0) after every save so it can never fire
    on its own; the authoritative schedule lives in the ChargingSchedule
    DB rows and is enforced by schedule_worker() every minute.
    """
    cp = get_active_charge_point(charge_point_id)
    if cp is None:
        logger.info(f"[schedule-push] {charge_point_id} offline — firmware timer stays as-is; "
                    f"backend worker will drive the schedule when online")
        return
    try:
        resp = await cp.change_configuration("Sch_State", "0")
        status = getattr(resp, "status", None) if resp else None
        if status != "Accepted":
            logger.warning(f"[schedule-push] {charge_point_id} could not disable firmware "
                           f"Sch_State — status: {status}")
        else:
            logger.info(f"[schedule-push] {charge_point_id} firmware timer disabled; "
                        f"backend now owns schedule")
    except Exception as e:
        logger.error(f"[schedule-push] {charge_point_id} disable Sch_State failed: {e}")


@app.patch("/api/chargers/{charge_point_id}/schedules/{schedule_id}/toggle", response_model=ChargingScheduleResponse)
async def toggle_charging_schedule(
    charge_point_id: str,
    schedule_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    row = db.query(ChargingSchedule).filter(
        ChargingSchedule.id == schedule_id,
        ChargingSchedule.user_id == current_user.id,
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="Schedule not found")
    row.enabled = not row.enabled
    db.commit()
    db.refresh(row)
    return row


@app.delete("/api/chargers/{charge_point_id}/schedules/{schedule_id}")
async def delete_charging_schedule(
    charge_point_id: str,
    schedule_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    row = db.query(ChargingSchedule).filter(
        ChargingSchedule.id == schedule_id,
        ChargingSchedule.user_id == current_user.id,
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="Schedule not found")
    db.delete(row)
    db.commit()
    return {"success": True, "message": "Schedule deleted"}


# ==================== USER API MODELS ====================

class UserRegisterRequest(BaseModel):
    email: str
    password: str
    name: str = ""
    phone: Optional[str] = None


class UserLoginRequest(BaseModel):
    email: str
    password: str


class UserProfileResponse(BaseModel):
    id: int
    email: str
    phone: Optional[str]
    name: str
    avatar_url: Optional[str]
    is_verified: bool
    created_at: datetime
    wallet_balance: float = 0.0
    wallet_points: int = 0
    
    class Config:
        from_attributes = True


class UserUpdateRequest(BaseModel):
    name: Optional[str] = None
    phone: Optional[str] = None
    avatar_url: Optional[str] = None


class WalletResponse(BaseModel):
    balance: float
    points: int
    currency: str


class WalletTopUpRequest(BaseModel):
    amount: float
    payment_method: str = "manual"  # manual, fpx, tng, grabpay, card


class WalletTransactionResponse(BaseModel):
    id: int
    transaction_type: str
    amount: float
    balance_before: float
    balance_after: float
    points_amount: int
    description: Optional[str]
    status: str
    created_at: datetime
    
    class Config:
        from_attributes = True


class VehicleRequest(BaseModel):
    plate_number: Optional[str] = None
    brand: Optional[str] = None
    model: Optional[str] = None
    year: Optional[int] = None
    battery_capacity_kwh: Optional[float] = None
    connector_type: Optional[str] = None
    is_primary: bool = False


class VehicleResponse(BaseModel):
    id: int
    plate_number: Optional[str]
    brand: Optional[str]
    model: Optional[str]
    year: Optional[int]
    battery_capacity_kwh: Optional[float]
    connector_type: Optional[str]
    is_primary: bool
    created_at: datetime
    
    class Config:
        from_attributes = True


class AuthResponse(BaseModel):
    success: bool
    message: str
    user: Optional[UserProfileResponse] = None
    token: Optional[str] = None  # JWT access token
    access_token: Optional[str] = None
    refresh_token: Optional[str] = None
    token_type: Optional[str] = None
    expires_in: Optional[int] = None  # seconds


# ==================== OTP VERIFICATION ====================

class SendOTPRequest(BaseModel):
    email: str

class SendOTPResponse(BaseModel):
    success: bool
    message: str

class VerifyOTPRequest(BaseModel):
    email: str
    otp_code: str

class VerifyOTPResponse(BaseModel):
    success: bool
    message: str
    verified: bool = False


@app.post("/api/auth/send-otp", response_model=SendOTPResponse)
async def send_otp(request: SendOTPRequest, db: Session = Depends(get_db)):
    """Send OTP verification code to email."""
    email = request.email.strip().lower()

    if not email or "@" not in email:
        return SendOTPResponse(success=False, message="Invalid email address")

    # Check if email already registered — return generic message to prevent enumeration
    existing_user = db.query(User).filter(User.email == email).first()
    if existing_user:
        return SendOTPResponse(success=True, message="Verification code sent to your email")

    try:
        # Rate limit: max 1 OTP per email per 60 seconds
        recent_otp = (
            db.query(OTPVerification)
            .filter(
                OTPVerification.email == email,
                OTPVerification.created_at > _utcnow() - timedelta(seconds=60),
            )
            .first()
        )
        if recent_otp:
            return SendOTPResponse(
                success=False,
                message="Please wait 60 seconds before requesting a new code"
            )

        # Invalidate old OTPs for this email
        db.query(OTPVerification).filter(OTPVerification.email == email).delete()

        # Generate new OTP and hash before storing
        import hashlib
        otp_code = generate_otp()
        otp_hash = hashlib.sha256(otp_code.encode()).hexdigest()
        otp_record = OTPVerification(
            email=email,
            otp_code=otp_hash,  # store hash, not plaintext
            expires_at=_utcnow() + timedelta(minutes=5),
        )
        db.add(otp_record)
        db.commit()

        # Send email (send plaintext OTP to user, never store it)
        sent = await send_otp_email(email, otp_code)
        if not sent:
            return SendOTPResponse(
                success=False,
                message="Failed to send verification email. Please try again."
            )

        logger.info(f"📧 OTP sent to {email}")
        return SendOTPResponse(
            success=True,
            message="Verification code sent to your email"
        )

    except Exception as e:
        db.rollback()
        logger.error(f"Send OTP error: {e}", exc_info=True)
        return SendOTPResponse(success=False, message="Failed to send OTP")


@app.post("/api/auth/verify-otp", response_model=VerifyOTPResponse)
async def verify_otp(request: VerifyOTPRequest, db: Session = Depends(get_db)):
    """Verify OTP code for email verification."""
    email = request.email.strip().lower()
    otp_code = request.otp_code.strip()

    try:
        otp_record = (
            db.query(OTPVerification)
            .filter(OTPVerification.email == email, OTPVerification.is_verified == False)
            .order_by(OTPVerification.created_at.desc())
            .first()
        )

        if not otp_record:
            return VerifyOTPResponse(
                success=False, message="No OTP found. Please request a new code.", verified=False
            )

        # Check expiry
        if otp_record.is_expired():
            return VerifyOTPResponse(
                success=False, message="Code has expired. Please request a new code.", verified=False
            )

        # Check attempts (max 5)
        if otp_record.attempts >= 5:
            return VerifyOTPResponse(
                success=False, message="Too many attempts. Please request a new code.", verified=False
            )

        # Verify code — compare against stored hash
        import hashlib
        otp_record.attempts += 1
        if otp_record.otp_code != hashlib.sha256(otp_code.encode()).hexdigest():
            db.commit()
            remaining = 5 - otp_record.attempts
            return VerifyOTPResponse(
                success=False,
                message=f"Invalid code. {remaining} attempts remaining.",
                verified=False,
            )

        # Success — mark as verified
        otp_record.is_verified = True
        db.commit()

        logger.info(f"✅ OTP verified for {email}")
        return VerifyOTPResponse(
            success=True, message="Email verified successfully!", verified=True
        )

    except Exception as e:
        db.rollback()
        logger.error(f"Verify OTP error: {e}", exc_info=True)
        return VerifyOTPResponse(success=False, message="Verification failed", verified=False)


# ==================== FORGOT / RESET PASSWORD ====================

class ForgotPasswordRequest(BaseModel):
    email: str

class ResetPasswordRequest(BaseModel):
    email: str
    otp_code: str
    new_password: str

class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


@app.post("/api/auth/forgot-password")
async def forgot_password(request: ForgotPasswordRequest, req: Request, db: Session = Depends(get_db)):
    """Send OTP for password reset."""
    _enforce_rate_limit(req, "forgot-password", max_requests=5, window_seconds=300)
    email = _normalize_and_validate_email(request.email)

    user = db.query(User).filter(User.email == email).first()
    if not user:
        # Don't reveal whether email exists — always say "sent"
        return {"success": True, "message": "If that email is registered, a reset code has been sent."}

    try:
        otp_code = generate_otp()
        otp_record = OTPVerification(
            email=email,
            otp_code=otp_code,
            expires_at=_utcnow() + timedelta(minutes=5),
        )
        db.add(otp_record)
        db.commit()

        await send_otp_email(email, otp_code)
        logger.info(f"Password reset OTP sent to {email}")
        return {"success": True, "message": "If that email is registered, a reset code has been sent."}
    except Exception as e:
        db.rollback()
        logger.error(f"Forgot password error: {e}", exc_info=True)
        return {"success": False, "message": "Failed to send reset code"}


@app.post("/api/auth/reset-password")
async def reset_password(request: ResetPasswordRequest, req: Request, db: Session = Depends(get_db)):
    """Reset password using OTP code."""
    _enforce_rate_limit(req, "reset-password", max_requests=8, window_seconds=300)
    email = _normalize_and_validate_email(request.email)
    otp_code = request.otp_code.strip()

    if len(request.new_password) < 6:
        return {"success": False, "message": "Password must be at least 6 characters"}

    try:
        # Verify OTP
        otp_record = (
            db.query(OTPVerification)
            .filter(
                OTPVerification.email == email,
                OTPVerification.otp_code == otp_code,
                OTPVerification.is_verified == True,
            )
            .order_by(OTPVerification.created_at.desc())
            .first()
        )

        if not otp_record:
            # Also check unverified but mark as verified first (direct reset flow)
            otp_record = (
                db.query(OTPVerification)
                .filter(
                    OTPVerification.email == email,
                    OTPVerification.otp_code == otp_code,
                    OTPVerification.is_verified == False,
                    OTPVerification.expires_at > _utcnow(),
                )
                .order_by(OTPVerification.created_at.desc())
                .first()
            )
            if not otp_record:
                return {"success": False, "message": "Invalid or expired reset code"}
            otp_record.is_verified = True

        # Find user and reset password
        user = db.query(User).filter(User.email == email).first()
        if not user:
            return {"success": False, "message": "User not found"}

        user.set_password(request.new_password)
        db.commit()
        logger.info(f"Password reset for {email}")
        return {"success": True, "message": "Password has been reset successfully"}
    except Exception as e:
        db.rollback()
        logger.error(f"Reset password error: {e}", exc_info=True)
        return {"success": False, "message": "Failed to reset password"}


@app.put("/api/users/{user_id}/change-password")
async def change_password(
    user_id: int,
    request: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Change password for authenticated user (owner only)."""
    verify_resource_owner(current_user, user_id)
    try:
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            return {"success": False, "message": "User not found"}

        if not user.verify_password(request.current_password):
            return {"success": False, "message": "Current password is incorrect"}

        if len(request.new_password) < 6:
            return {"success": False, "message": "New password must be at least 6 characters"}

        user.set_password(request.new_password)
        db.commit()
        logger.info(f"Password changed for user {user_id}")
        return {"success": True, "message": "Password changed successfully"}
    except Exception as e:
        db.rollback()
        logger.error(f"Change password error: {e}", exc_info=True)
        return {"success": False, "message": "Failed to change password"}


# ==================== USER API ENDPOINTS ====================

class RegisterWithOTPRequest(BaseModel):
    email: str
    password: str
    name: str = ""
    phone: Optional[str] = None
    otp_code: str


@app.post("/api/users/register", response_model=AuthResponse)
async def register_user(request: UserRegisterRequest, db: Session = Depends(get_db)):
    """Register a new user (legacy — no OTP required)."""
    try:
        # Check if email already exists
        existing_user = db.query(User).filter(User.email == request.email).first()
        if existing_user:
            return AuthResponse(success=False, message="Email already registered")
        
        # Check if phone already exists (if provided)
        if request.phone:
            existing_phone = db.query(User).filter(User.phone == request.phone).first()
            if existing_phone:
                return AuthResponse(success=False, message="Phone number already registered")
        
        # Create new user
        new_user = User(
            email=request.email,
            name=request.name,
            phone=request.phone
        )
        new_user.set_password(request.password)
        
        db.add(new_user)
        db.flush()  # Get the user ID
        
        # Create wallet for user
        wallet = Wallet(user_id=new_user.id, balance=0.0, points=0)
        db.add(wallet)
        db.commit()
        db.refresh(new_user)
        
        logger.info(f"New user registered: {new_user.email} (ID: {new_user.id})")
        
        # Return user profile with wallet info
        user_profile = UserProfileResponse(
            id=new_user.id,
            email=new_user.email,
            phone=new_user.phone,
            name=new_user.name,
            avatar_url=new_user.avatar_url,
            is_verified=new_user.is_verified,
            created_at=new_user.created_at,
            wallet_balance=float(wallet.balance),
            wallet_points=wallet.points
        )
        
        tokens = create_tokens(new_user)
        return AuthResponse(
            success=True,
            message="Registration successful",
            user=user_profile,
            token=tokens["access_token"],
            access_token=tokens["access_token"],
            refresh_token=tokens["refresh_token"],
            token_type="bearer",
            expires_in=tokens["expires_in"],
        )
    except Exception as e:
        db.rollback()
        logger.error(f"Registration error: {e}", exc_info=True)
        return AuthResponse(success=False, message=f"Registration failed: {str(e)}")


@app.post("/api/users/register-with-otp", response_model=AuthResponse)
async def register_user_with_otp(request: RegisterWithOTPRequest, db: Session = Depends(get_db)):
    """Register a new user with email OTP verification."""
    email = request.email.strip().lower()
    otp_code = request.otp_code.strip()

    try:
        # 1. Verify OTP
        otp_record = (
            db.query(OTPVerification)
            .filter(
                OTPVerification.email == email,
                OTPVerification.otp_code == otp_code,
                OTPVerification.is_verified == True,
            )
            .order_by(OTPVerification.created_at.desc())
            .first()
        )

        if not otp_record:
            return AuthResponse(
                success=False,
                message="Email not verified. Please verify your email first."
            )

        # Check OTP not older than 10 minutes (grace period after verification)
        if otp_record.created_at < _utcnow() - timedelta(minutes=10):
            return AuthResponse(
                success=False,
                message="Verification expired. Please verify your email again."
            )

        # 2. Check if email already registered
        existing_user = db.query(User).filter(User.email == email).first()
        if existing_user:
            return AuthResponse(success=False, message="Email already registered")

        # Check phone
        if request.phone:
            existing_phone = db.query(User).filter(User.phone == request.phone).first()
            if existing_phone:
                return AuthResponse(success=False, message="Phone number already registered")

        # 3. Create user (verified!)
        new_user = User(
            email=email,
            name=request.name,
            phone=request.phone,
            is_verified=True,  # Email verified via OTP
        )
        new_user.set_password(request.password)

        db.add(new_user)
        db.flush()

        # Create wallet
        wallet = Wallet(user_id=new_user.id, balance=0.0, points=0)
        db.add(wallet)

        # Clean up OTP records for this email
        db.query(OTPVerification).filter(OTPVerification.email == email).delete()

        db.commit()
        db.refresh(new_user)

        logger.info(f"✅ New user registered (OTP verified): {new_user.email} (ID: {new_user.id})")

        user_profile = UserProfileResponse(
            id=new_user.id,
            email=new_user.email,
            phone=new_user.phone,
            name=new_user.name,
            avatar_url=new_user.avatar_url,
            is_verified=new_user.is_verified,
            created_at=new_user.created_at,
            wallet_balance=float(wallet.balance),
            wallet_points=wallet.points,
        )

        tokens = create_tokens(new_user)
        return AuthResponse(
            success=True,
            message="Registration successful! Email verified.",
            user=user_profile,
            token=tokens["access_token"],
            access_token=tokens["access_token"],
            refresh_token=tokens["refresh_token"],
            token_type="bearer",
            expires_in=tokens["expires_in"],
        )

    except Exception as e:
        db.rollback()
        logger.error(f"Registration (OTP) error: {e}", exc_info=True)
        return AuthResponse(success=False, message=f"Registration failed: {str(e)}")


@app.post("/api/users/login", response_model=AuthResponse)
async def login_user(request: UserLoginRequest, req: Request, db: Session = Depends(get_db)):
    """Login user — returns JWT access + refresh tokens."""
    try:
        _enforce_rate_limit(req, "user-login", max_requests=15, window_seconds=300)
        email = _normalize_and_validate_email(request.email)
        user = db.query(User).filter(User.email == email).first()
        client_ip = get_client_ip(req)
        
        if not user:
            return AuthResponse(success=False, message="Invalid email or password")
        
        # Check if account is locked
        if user.is_locked():
            audit_log("login_locked", user.id, f"Account locked, IP={client_ip}", client_ip)
            return AuthResponse(success=False, message="Account temporarily locked. Please try again in 15 minutes.")
        
        if not user.verify_password(request.password):
            user.record_failed_login()
            db.commit()
            audit_log("login_failed", user.id, f"Wrong password, IP={client_ip}", client_ip)
            return AuthResponse(success=False, message="Invalid email or password")
        
        if not user.is_active:
            return AuthResponse(success=False, message="Account is deactivated")
        
        # Successful login — reset failed attempts
        user.reset_failed_logins()
        user.last_login = _utcnow()
        db.commit()
        
        # Get wallet
        wallet = db.query(Wallet).filter(Wallet.user_id == user.id).first()
        
        # Create JWT tokens
        tokens = create_tokens(user)
        
        logger.info(f"User logged in: {user.email} (ID: {user.id})")
        audit_log("login", user.id, f"Login success, IP={client_ip}", client_ip)
        
        user_profile = UserProfileResponse(
            id=user.id,
            email=user.email,
            phone=user.phone,
            name=user.name,
            avatar_url=user.avatar_url,
            is_verified=user.is_verified,
            created_at=user.created_at,
            wallet_balance=float(wallet.balance) if wallet else 0.0,
            wallet_points=wallet.points if wallet else 0
        )
        
        return AuthResponse(
            success=True,
            message="Login successful",
            user=user_profile,
            token=tokens["access_token"],  # backward compat
            access_token=tokens["access_token"],
            refresh_token=tokens["refresh_token"],
            token_type="bearer",
            expires_in=tokens["expires_in"],
        )
    except Exception as e:
        logger.error(f"Login error: {e}", exc_info=True)
        return AuthResponse(success=False, message=f"Login failed: {str(e)}")


# ── Token Refresh ──
class RefreshTokenRequest(BaseModel):
    refresh_token: str


@app.post("/api/auth/refresh")
async def refresh_access_token(request: RefreshTokenRequest, db: Session = Depends(get_db)):
    """Exchange a valid refresh token for a new access token."""
    payload = verify_refresh_token(request.refresh_token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired refresh token")

    user_id = int(payload["sub"])
    user = db.query(User).filter(User.id == user_id, User.is_active == True).first()
    if not user:
        raise HTTPException(status_code=401, detail="User not found or deactivated")

    new_access = create_access_token(user.id, user.email, user.is_admin)
    return {
        "success": True,
        "access_token": new_access,
        "token_type": "bearer",
        "expires_in": 30 * 60,
    }


@app.get("/api/users/{user_id}", response_model=AuthResponse)
async def get_user_profile(
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get user profile by ID (authenticated, owner or admin)."""
    try:
        verify_resource_owner(current_user, user_id)
        user = db.query(User).filter(User.id == user_id).first()
        
        if not user:
            return AuthResponse(success=False, message="User not found")
        
        wallet = db.query(Wallet).filter(Wallet.user_id == user.id).first()
        
        user_profile = UserProfileResponse(
            id=user.id,
            email=user.email,
            phone=user.phone,
            name=user.name,
            avatar_url=user.avatar_url,
            is_verified=user.is_verified,
            created_at=user.created_at,
            wallet_balance=float(wallet.balance) if wallet else 0.0,
            wallet_points=wallet.points if wallet else 0
        )
        
        return AuthResponse(success=True, message="Profile retrieved", user=user_profile)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get profile error: {e}", exc_info=True)
        return AuthResponse(success=False, message="An unexpected error occurred")


@app.put("/api/users/{user_id}", response_model=AuthResponse)
async def update_user_profile(
    user_id: int,
    request: UserUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update user profile (authenticated, owner or admin)."""
    try:
        verify_resource_owner(current_user, user_id)
        user = db.query(User).filter(User.id == user_id).first()
        
        if not user:
            return AuthResponse(success=False, message="User not found")
        
        # Update fields if provided
        if request.name is not None:
            user.name = request.name
        if request.phone is not None:
            # Check if phone is already used by another user
            existing = db.query(User).filter(User.phone == request.phone, User.id != user_id).first()
            if existing:
                return AuthResponse(success=False, message="Phone number already in use")
            user.phone = request.phone
        if request.avatar_url is not None:
            user.avatar_url = request.avatar_url
        
        db.commit()
        db.refresh(user)
        
        wallet = db.query(Wallet).filter(Wallet.user_id == user.id).first()
        
        user_profile = UserProfileResponse(
            id=user.id,
            email=user.email,
            phone=user.phone,
            name=user.name,
            avatar_url=user.avatar_url,
            is_verified=user.is_verified,
            created_at=user.created_at,
            wallet_balance=float(wallet.balance) if wallet else 0.0,
            wallet_points=wallet.points if wallet else 0
        )
        
        logger.info(f"User profile updated: {user.email} (ID: {user.id})")
        return AuthResponse(success=True, message="Profile updated", user=user_profile)
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Update profile error: {e}", exc_info=True)
        return AuthResponse(success=False, message="An unexpected error occurred")


# ==================== WALLET API ENDPOINTS ====================

@app.get("/api/users/{user_id}/wallet", response_model=WalletResponse)
async def get_wallet(
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get user wallet balance (authenticated, owner or admin)."""
    verify_resource_owner(current_user, user_id)
    wallet = db.query(Wallet).filter(Wallet.user_id == user_id).first()
    
    if not wallet:
        raise HTTPException(status_code=404, detail="Wallet not found")
    
    return WalletResponse(
        balance=float(wallet.balance),
        points=wallet.points,
        currency=wallet.currency
    )


@app.post("/api/users/{user_id}/wallet/topup")
async def topup_wallet(
    user_id: int,
    request: WalletTopUpRequest,
    req: Request,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """
    Admin-only manual wallet top-up (e.g. cash/bank-transfer adjustments).
    Regular users must top up via /api/payment/topup (payment gateway flow).
    """
    try:
        client_ip = get_client_ip(req)

        # Validate amount with financial safeguards
        dec_amount = validate_topup_amount(request.amount)
        validate_topup_daily_limit(db, user_id, dec_amount)

        # Row-level locking to prevent race conditions
        wallet = get_wallet_with_lock(db, user_id)
        
        balance_before = wallet.balance
        wallet.balance = Decimal(str(wallet.balance)) + dec_amount
        balance_after = wallet.balance
        
        # Create transaction record with idempotency
        transaction = WalletTransaction(
            user_id=user_id,
            wallet_id=wallet.id,
            transaction_type="topup",
            amount=dec_amount,
            balance_before=balance_before,
            balance_after=balance_after,
            points_before=wallet.points,
            points_after=wallet.points,
            payment_method=request.payment_method,
            status="completed",
            description=f"Top-up via {request.payment_method}"
        )
        db.add(transaction)

        # Audit log
        audit_log("topup", user_id, f"RM{dec_amount} via {request.payment_method}", client_ip, float(dec_amount), db=db)

        db.commit()

        # In-app notification — pinged immediately so the bell badge fires
        # before the user even sees the success toast.
        _create_notification(
            db,
            user_id=user_id,
            notif_type="wallet",
            title="Wallet Top-Up Successful",
            message=f"RM {float(dec_amount):.2f} added to your PlagSini wallet. Current balance: RM {float(balance_after):.2f}",
            related_id=str(transaction.id),
        )
        
        logger.info(f"Wallet top-up: User {user_id}, Amount RM{dec_amount}, New balance RM{wallet.balance}")
        
        return {
            "success": True,
            "message": f"Successfully topped up RM{dec_amount:.2f}",
            "new_balance": float(wallet.balance),
            "transaction_id": transaction.id
        }
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Top-up error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@app.get("/api/users/{user_id}/wallet/transactions", response_model=List[WalletTransactionResponse])
async def get_wallet_transactions(
    user_id: int,
    limit: int = 20,
    offset: int = 0,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get wallet transaction history (authenticated, owner or admin)."""
    verify_resource_owner(current_user, user_id)
    transactions = db.query(WalletTransaction).filter(
        WalletTransaction.user_id == user_id
    ).order_by(desc(WalletTransaction.created_at)).offset(offset).limit(limit).all()
    
    return [
        WalletTransactionResponse(
            id=t.id,
            transaction_type=t.transaction_type,
            amount=t.amount,
            balance_before=t.balance_before,
            balance_after=t.balance_after,
            points_amount=t.points_amount,
            description=t.description,
            status=t.status,
            created_at=t.created_at
        )
        for t in transactions
    ]


# ==================== REWARDS API ENDPOINTS ====================

class RedeemRewardRequest(BaseModel):
    reward_type: str  # voucher_10, free_charge, premium_membership
    points_cost: int


class RedeemRewardResponse(BaseModel):
    success: bool
    message: str
    reward_type: Optional[str] = None
    points_before: int = 0
    points_after: int = 0
    wallet_credit: Optional[float] = None


class RewardHistoryItem(BaseModel):
    id: int
    reward_type: str
    reward_title: str
    points_cost: int
    wallet_credit: Optional[float]
    status: str
    redeemed_at: datetime

    class Config:
        from_attributes = True


# Reward catalog
REWARD_CATALOG = {
    "voucher_10": {
        "title": "RM 10 Voucher",
        "description": "Get RM 10 off your next charging",
        "points_cost": 1000,
        "wallet_credit": 10.0,
        "icon": "card_giftcard",
    },
    "free_charge": {
        "title": "Free Charging Session",
        "description": "One free charging session up to 50 kWh",
        "points_cost": 2000,
        "wallet_credit": 25.0,  # RM25 equivalent credit
        "icon": "bolt",
    },
    "premium_membership": {
        "title": "Premium Membership",
        "description": "Coming soon — 1 month premium membership with discounts",
        "points_cost": 5000,
        "wallet_credit": 0.0,
        "icon": "star",
        "unavailable": True,
    },
    "voucher_5": {
        "title": "RM 5 Voucher",
        "description": "Get RM 5 off your next charging",
        "points_cost": 500,
        "wallet_credit": 5.0,
        "icon": "local_offer",
    },
    "voucher_25": {
        "title": "RM 25 Voucher",
        "description": "Get RM 25 off your next charging",
        "points_cost": 2500,
        "wallet_credit": 25.0,
        "icon": "card_giftcard",
    },
}


@app.get("/api/rewards/catalog")
async def get_reward_catalog():
    """Get available rewards catalog"""
    catalog = []
    for reward_type, info in REWARD_CATALOG.items():
        catalog.append({
            "reward_type": reward_type,
            **info,
        })
    return catalog


@app.post("/api/users/{user_id}/rewards/redeem", response_model=RedeemRewardResponse)
async def redeem_reward(
    user_id: int,
    request: RedeemRewardRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Redeem a reward using points (authenticated, owner only)."""
    verify_resource_owner(current_user, user_id)
    try:
        # Validate reward type
        reward_info = REWARD_CATALOG.get(request.reward_type)
        if not reward_info:
            return RedeemRewardResponse(
                success=False, message="Invalid reward type",
                reward_type=request.reward_type
            )

        if reward_info.get("unavailable"):
            return RedeemRewardResponse(
                success=False,
                message=f"{reward_info['title']} is not yet available. Your points have not been deducted.",
                reward_type=request.reward_type,
            )

        # Validate points cost matches catalog
        expected_cost = reward_info["points_cost"]
        if request.points_cost != expected_cost:
            return RedeemRewardResponse(
                success=False,
                message=f"Points cost mismatch. Expected {expected_cost}, got {request.points_cost}",
                reward_type=request.reward_type
            )

        # Get user wallet
        wallet = db.query(Wallet).filter(Wallet.user_id == user_id).first()
        if not wallet:
            return RedeemRewardResponse(
                success=False, message="Wallet not found",
                reward_type=request.reward_type
            )

        # Check sufficient points
        if wallet.points < expected_cost:
            return RedeemRewardResponse(
                success=False,
                message=f"Insufficient points. You have {wallet.points} points but need {expected_cost}.",
                reward_type=request.reward_type,
                points_before=wallet.points,
                points_after=wallet.points,
            )

        # Deduct points
        points_before = wallet.points
        wallet.points -= expected_cost
        points_after = wallet.points

        # Credit wallet if applicable (vouchers)
        wallet_credit = reward_info.get("wallet_credit", 0.0)
        balance_before = wallet.balance
        if wallet_credit and wallet_credit > 0:
            wallet.balance = Decimal(str(wallet.balance)) + Decimal(str(wallet_credit))

        # Create transaction record
        transaction = WalletTransaction(
            user_id=user_id,
            wallet_id=wallet.id,
            transaction_type="points_redeemed",
            amount=wallet_credit if wallet_credit else 0.0,
            balance_before=balance_before,
            balance_after=wallet.balance,
            points_amount=-expected_cost,
            points_before=points_before,
            points_after=points_after,
            status="completed",
            description=f"Redeemed: {reward_info['title']}"
        )
        db.add(transaction)
        db.commit()

        logger.info(
            f"Reward redeemed: User {user_id}, {request.reward_type}, "
            f"-{expected_cost} pts, +RM{wallet_credit}"
        )

        return RedeemRewardResponse(
            success=True,
            message=f"Successfully redeemed {reward_info['title']}!",
            reward_type=request.reward_type,
            points_before=points_before,
            points_after=points_after,
            wallet_credit=wallet_credit if wallet_credit else None,
        )
    except Exception as e:
        db.rollback()
        logger.error(f"Redeem reward error: {e}", exc_info=True)
        return RedeemRewardResponse(
            success=False,
            message=f"Error redeeming reward: {str(e)}",
            reward_type=request.reward_type,
        )


@app.get("/api/users/{user_id}/rewards/history")
async def get_reward_history(
    user_id: int,
    limit: int = 50,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get user's reward redemption history (authenticated, owner or admin)."""
    verify_resource_owner(current_user, user_id)
    try:
        transactions = db.query(WalletTransaction).filter(
            WalletTransaction.user_id == user_id,
            WalletTransaction.transaction_type == "points_redeemed",
        ).order_by(desc(WalletTransaction.created_at)).limit(limit).all()

        result = []
        for t in transactions:
            # Parse reward type from description
            desc_text = t.description or ""
            reward_title = desc_text.replace("Redeemed: ", "") if desc_text.startswith("Redeemed: ") else desc_text

            # Try to find reward type from catalog
            reward_type = "unknown"
            for rtype, rinfo in REWARD_CATALOG.items():
                if rinfo["title"] == reward_title:
                    reward_type = rtype
                    break

            result.append({
                "id": t.id,
                "reward_type": reward_type,
                "reward_title": reward_title,
                "points_cost": abs(t.points_amount) if t.points_amount else 0,
                "wallet_credit": float(t.amount) if t.amount and t.amount > 0 else None,
                "status": t.status,
                "redeemed_at": t.created_at.isoformat(),
            })

        return result
    except Exception as e:
        logger.error(f"Get reward history error: {e}", exc_info=True)
        return []


# ==================== VEHICLE API ENDPOINTS ====================

@app.get("/api/users/{user_id}/vehicles", response_model=List[VehicleResponse])
async def get_user_vehicles(
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get user's vehicles (authenticated, owner or admin)."""
    verify_resource_owner(current_user, user_id)
    vehicles = db.query(Vehicle).filter(Vehicle.user_id == user_id).all()
    return vehicles


@app.post("/api/users/{user_id}/vehicles", response_model=VehicleResponse)
async def add_vehicle(
    user_id: int,
    request: VehicleRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Add a new vehicle for user (authenticated, owner or admin)."""
    verify_resource_owner(current_user, user_id)
    try:
        # If this is set as primary, unset other primary vehicles
        if request.is_primary:
            db.query(Vehicle).filter(
                Vehicle.user_id == user_id,
                Vehicle.is_primary == True
            ).update({"is_primary": False})
        
        vehicle = Vehicle(
            user_id=user_id,
            plate_number=request.plate_number,
            brand=request.brand,
            model=request.model,
            year=request.year,
            battery_capacity_kwh=request.battery_capacity_kwh,
            connector_type=request.connector_type,
            is_primary=request.is_primary
        )
        db.add(vehicle)
        db.commit()
        db.refresh(vehicle)
        
        logger.info(f"Vehicle added: User {user_id}, Plate {request.plate_number}")
        return vehicle
    except Exception as e:
        db.rollback()
        logger.error(f"Add vehicle error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@app.delete("/api/users/{user_id}/vehicles/{vehicle_id}")
async def delete_vehicle(
    user_id: int,
    vehicle_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete a vehicle (authenticated, owner or admin)."""
    verify_resource_owner(current_user, user_id)
    vehicle = db.query(Vehicle).filter(
        Vehicle.id == vehicle_id,
        Vehicle.user_id == user_id
    ).first()
    
    if not vehicle:
        raise HTTPException(status_code=404, detail="Vehicle not found")
    
    db.delete(vehicle)
    db.commit()
    
    return {"success": True, "message": "Vehicle deleted"}


# ==================== ADMIN API MODELS ====================

class AdminLoginRequest(BaseModel):
    email: str
    password: str


class AdminLoginResponse(BaseModel):
    success: bool
    message: str
    is_admin: bool = False
    admin_token: Optional[str] = None
    user_id: Optional[int] = None
    name: Optional[str] = None


class AdminUserResponse(BaseModel):
    id: int
    email: str
    phone: Optional[str]
    name: str
    is_active: bool
    is_verified: bool
    is_admin: bool
    created_at: datetime
    last_login: Optional[datetime]
    wallet_balance: float = 0.0
    wallet_points: int = 0
    
    class Config:
        from_attributes = True


class AdminUserCreateRequest(BaseModel):
    email: str
    password: str
    name: str = ""
    phone: Optional[str] = None
    is_admin: bool = False


class AdminUserUpdateRequest(BaseModel):
    name: Optional[str] = None
    phone: Optional[str] = None
    is_active: Optional[bool] = None
    is_verified: Optional[bool] = None
    is_admin: Optional[bool] = None
    wallet_balance: Optional[float] = None
    wallet_points: Optional[int] = None
    new_password: Optional[str] = None


# Simple admin token storage (in production, use JWT or session)
# Format: {token: user_id}
admin_sessions = {}


def verify_admin_token(admin_token: str, db: Session) -> Optional[User]:
    """Verify admin token and return admin user if valid.

    Checks legacy admin_sessions dict AND the DB-backed staff sessions.
    """
    if not admin_token:
        return None
    
    # 1. Check legacy admin_sessions (in-memory, kept for backwards compat)
    if admin_token in admin_sessions:
        user_id = admin_sessions[admin_token]
        user = db.query(User).filter(User.id == user_id, User.is_admin == True).first()
        if user:
            return user

    # 2. Check DB-backed staff sessions (admin role)
    staff_session = _get_staff_session_db(admin_token, db)
    if staff_session and staff_session.get("role") == "admin":
        # Try to find a User account matching the staff email (admin users who log in via staff portal)
        staff_email = staff_session.get("email")
        if staff_email:
            matched_user = db.query(User).filter(User.email == staff_email, User.is_admin == True).first()
            if matched_user:
                return matched_user
        # Staff member without a matching admin User account — return first admin as fallback
        return db.query(User).filter(User.is_admin == True).first()

    return None


def get_admin_token_from_request(
    request: Request,
    admin_token: Optional[str] = Query(None),
) -> str:
    """Resolve legacy admin API token from query `admin_token` or `X-Staff-Token` header."""
    raw = (admin_token or "").strip() or (request.headers.get("X-Staff-Token") or "").strip()
    if not raw:
        raise HTTPException(status_code=401, detail="Admin token required")
    return raw


def get_admin_token_from_request_optional(
    request: Request,
    admin_token: Optional[str] = Query(None),
) -> Optional[str]:
    raw = (admin_token or "").strip() or (request.headers.get("X-Staff-Token") or "").strip()
    return raw or None


# ==================== ADMIN API ENDPOINTS ====================

@app.post("/api/admin/login", response_model=AdminLoginResponse)
async def admin_login(request: AdminLoginRequest, db: Session = Depends(get_db)):
    """Admin login - only admins can access"""
    try:
        user = db.query(User).filter(User.email == request.email).first()
        
        if not user:
            return AdminLoginResponse(success=False, message="Invalid credentials", is_admin=False)
        
        if not user.verify_password(request.password):
            return AdminLoginResponse(success=False, message="Invalid credentials", is_admin=False)
        
        if not user.is_admin:
            return AdminLoginResponse(success=False, message="Access denied. Admin only.", is_admin=False)
        
        if not user.is_active:
            return AdminLoginResponse(success=False, message="Account is deactivated", is_admin=False)
        
        admin_token = secrets.token_hex(32)
        admin_sessions[admin_token] = user.id
        
        # Update last login
        user.last_login = _utcnow()
        db.commit()
        
        logger.info(f"Admin logged in: {user.email} (ID: {user.id})")
        
        return AdminLoginResponse(
            success=True,
            message="Admin login successful",
            is_admin=True,
            admin_token=admin_token,
            user_id=user.id,
            name=user.name
        )
    except Exception as e:
        logger.error(f"Admin login error: {e}", exc_info=True)
        return AdminLoginResponse(success=False, message="Login failed", is_admin=False)


@app.post("/api/admin/logout")
async def admin_logout(
    admin_token: Optional[str] = Depends(get_admin_token_from_request_optional),
):
    """Admin logout"""
    if admin_token and admin_token in admin_sessions:
        del admin_sessions[admin_token]
    return {"success": True, "message": "Logged out"}


@app.get("/api/admin/users", response_model=List[AdminUserResponse])
async def admin_list_users(
    search: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    db: Session = Depends(get_db),
    admin_token: str = Depends(get_admin_token_from_request),
):
    """List all users (admin only)"""
    admin = verify_admin_token(admin_token, db)
    if not admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    
    # Hide system users (guest placeholder for terminal/partner walk-up flows)
    # from the User Management UI — they aren't real accounts and shouldn't
    # be edited or deleted from there.
    query = db.query(User).filter(User.email != "guest@plagsini.local")

    # Search by email or name
    if search:
        query = query.filter(
            (User.email.ilike(f"%{search}%")) |
            (User.name.ilike(f"%{search}%")) |
            (User.phone.ilike(f"%{search}%"))
        )
    
    users = query.order_by(desc(User.created_at)).offset(offset).limit(limit).all()
    
    result = []
    for user in users:
        wallet = db.query(Wallet).filter(Wallet.user_id == user.id).first()
        result.append(AdminUserResponse(
            id=user.id,
            email=user.email,
            phone=user.phone,
            name=user.name,
            is_active=user.is_active,
            is_verified=user.is_verified,
            is_admin=user.is_admin,
            created_at=user.created_at,
            last_login=user.last_login,
            wallet_balance=float(wallet.balance) if wallet else 0.0,
            wallet_points=wallet.points if wallet else 0
        ))
    
    return result


@app.get("/api/admin/users/{user_id}", response_model=AdminUserResponse)
async def admin_get_user(
    user_id: int,
    db: Session = Depends(get_db),
    admin_token: str = Depends(get_admin_token_from_request),
):
    """Get single user details (admin only)"""
    admin = verify_admin_token(admin_token, db)
    if not admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    wallet = db.query(Wallet).filter(Wallet.user_id == user.id).first()
    
    return AdminUserResponse(
        id=user.id,
        email=user.email,
        phone=user.phone,
        name=user.name,
        is_active=user.is_active,
        is_verified=user.is_verified,
        is_admin=user.is_admin,
        created_at=user.created_at,
        last_login=user.last_login,
        wallet_balance=float(wallet.balance) if wallet else 0.0,
        wallet_points=wallet.points if wallet else 0
    )


@app.post("/api/admin/users", response_model=AdminUserResponse)
async def admin_create_user(
    request: AdminUserCreateRequest,
    db: Session = Depends(get_db),
    admin_token: str = Depends(get_admin_token_from_request),
):
    """Create new user (admin only)"""
    admin = verify_admin_token(admin_token, db)
    if not admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    
    # Check if email exists
    if db.query(User).filter(User.email == request.email).first():
        raise HTTPException(status_code=400, detail="Email already registered")
    
    # Check if phone exists
    if request.phone and db.query(User).filter(User.phone == request.phone).first():
        raise HTTPException(status_code=400, detail="Phone already registered")
    
    try:
        user = User(
            email=request.email,
            name=request.name,
            phone=request.phone,
            is_admin=request.is_admin,
            is_verified=True  # Admin-created users are auto-verified
        )
        user.set_password(request.password)
        
        db.add(user)
        db.flush()
        
        # Create wallet
        wallet = Wallet(user_id=user.id, balance=0.0, points=0)
        db.add(wallet)
        db.commit()
        db.refresh(user)
        
        logger.info(f"Admin created user: {user.email} (ID: {user.id}) by admin {admin.email}")
        
        return AdminUserResponse(
            id=user.id,
            email=user.email,
            phone=user.phone,
            name=user.name,
            is_active=user.is_active,
            is_verified=user.is_verified,
            is_admin=user.is_admin,
            created_at=user.created_at,
            last_login=user.last_login,
            wallet_balance=float(wallet.balance),
            wallet_points=wallet.points
        )
    except Exception as e:
        db.rollback()
        logger.error(f"Admin create user error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@app.put("/api/admin/users/{user_id}", response_model=AdminUserResponse)
async def admin_update_user(
    user_id: int,
    request: AdminUserUpdateRequest,
    db: Session = Depends(get_db),
    admin_token: str = Depends(get_admin_token_from_request),
):
    """Update user (admin only)"""
    admin = verify_admin_token(admin_token, db)
    if not admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    try:
        # Update user fields
        if request.name is not None:
            user.name = request.name
        if request.phone is not None:
            # Check if phone is used by another user
            existing = db.query(User).filter(User.phone == request.phone, User.id != user_id).first()
            if existing:
                raise HTTPException(status_code=400, detail="Phone already in use")
            user.phone = request.phone
        if request.is_active is not None:
            user.is_active = request.is_active
        if request.is_verified is not None:
            user.is_verified = request.is_verified
        if request.is_admin is not None:
            # Prevent removing own admin status
            if user.id == admin.id and not request.is_admin:
                raise HTTPException(status_code=400, detail="Cannot remove your own admin status")
            user.is_admin = request.is_admin
        if request.new_password:
            user.set_password(request.new_password)
        
        # Update wallet if needed
        wallet = db.query(Wallet).filter(Wallet.user_id == user.id).first()
        if wallet:
            if request.wallet_balance is not None:
                wallet.balance = request.wallet_balance
            if request.wallet_points is not None:
                wallet.points = request.wallet_points
        
        db.commit()
        db.refresh(user)
        
        logger.info(f"Admin updated user: {user.email} (ID: {user.id}) by admin {admin.email}")
        
        return AdminUserResponse(
            id=user.id,
            email=user.email,
            phone=user.phone,
            name=user.name,
            is_active=user.is_active,
            is_verified=user.is_verified,
            is_admin=user.is_admin,
            created_at=user.created_at,
            last_login=user.last_login,
            wallet_balance=float(wallet.balance) if wallet else 0.0,
            wallet_points=wallet.points if wallet else 0
        )
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Admin update user error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@app.delete("/api/admin/users/{user_id}")
async def admin_delete_user(
    user_id: int,
    db: Session = Depends(get_db),
    admin_token: str = Depends(get_admin_token_from_request),
):
    """Delete user (admin only)"""
    admin = verify_admin_token(admin_token, db)
    if not admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    
    # Prevent self-deletion
    if user_id == admin.id:
        raise HTTPException(status_code=400, detail="Cannot delete your own account")
    
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    try:
        # Delete related data
        db.query(WalletTransaction).filter(WalletTransaction.user_id == user_id).delete()
        db.query(Wallet).filter(Wallet.user_id == user_id).delete()
        db.query(Vehicle).filter(Vehicle.user_id == user_id).delete()
        
        # Delete user
        db.delete(user)
        db.commit()
        
        logger.info(f"Admin deleted user: {user.email} (ID: {user.id}) by admin {admin.email}")
        
        return {"success": True, "message": f"User {user.email} deleted"}
    except Exception as e:
        db.rollback()
        logger.error(f"Admin delete user error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@app.get("/api/admin/stats")
async def admin_get_stats(
    db: Session = Depends(get_db),
    admin_token: str = Depends(get_admin_token_from_request),
):
    """Get dashboard statistics (admin only)"""
    admin = verify_admin_token(admin_token, db)
    if not admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    
    # Exclude system guest user from counts so the dashboard reflects real signups.
    real_users = db.query(User).filter(User.email != "guest@plagsini.local")
    total_users = real_users.count()
    active_users = real_users.filter(User.is_active == True).count()
    admin_users = real_users.filter(User.is_admin == True).count()
    
    total_balance = float(db.query(func.sum(Wallet.balance)).scalar() or 0)
    
    # Recent registrations (last 7 days)
    week_ago = _utcnow() - timedelta(days=7)
    recent_registrations = db.query(User).filter(User.created_at >= week_ago).count()
    
    return {
        "total_users": total_users,
        "active_users": active_users,
        "admin_users": admin_users,
        "total_wallet_balance": round(total_balance, 2),
        "recent_registrations": recent_registrations
    }


@app.get("/api/admin/reports/users")
async def admin_user_report(
    db: Session = Depends(get_db),
    admin_token: str = Depends(get_admin_token_from_request),
):
    """Detailed user analytics report."""
    admin = verify_admin_token(admin_token, db)
    if not admin:
        raise HTTPException(status_code=403, detail="Admin access required")

    total = db.query(User).count()
    active = db.query(User).filter(User.is_active == True).count()
    verified = db.query(User).filter(User.is_verified == True).count()
    admins = db.query(User).filter(User.is_admin == True).count()
    inactive = total - active
    unverified = total - verified

    # Registration trend (last 30 days, grouped by day)
    now = _utcnow()
    trend = []
    for i in range(29, -1, -1):
        day_start = (now - timedelta(days=i)).replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        count = db.query(User).filter(User.created_at >= day_start, User.created_at < day_end).count()
        trend.append({"date": day_start.strftime("%Y-%m-%d"), "count": count})

    # Recent logins (last 7 days)
    week_ago = now - timedelta(days=7)
    recent_logins = db.query(User).filter(User.last_login >= week_ago).count()
    never_logged_in = db.query(User).filter(User.last_login == None).count()

    # Top 10 newest users
    newest = db.query(User).order_by(desc(User.created_at)).limit(10).all()
    newest_list = [{"id": u.id, "name": u.name or "N/A", "email": u.email, "created_at": u.created_at.isoformat() if u.created_at else None} for u in newest]

    return {
        "totals": {"total": total, "active": active, "inactive": inactive, "verified": verified, "unverified": unverified, "admins": admins},
        "registration_trend": trend,
        "login_stats": {"recent_logins_7d": recent_logins, "never_logged_in": never_logged_in},
        "newest_users": newest_list,
    }


@app.get("/api/admin/reports/wallet")
async def admin_wallet_report(
    db: Session = Depends(get_db),
    admin_token: str = Depends(get_admin_token_from_request),
):
    """Detailed wallet/financial report."""
    admin = verify_admin_token(admin_token, db)
    if not admin:
        raise HTTPException(status_code=403, detail="Admin access required")

    total_balance = float(db.query(func.sum(Wallet.balance)).scalar() or 0)
    total_points = int(db.query(func.sum(Wallet.points)).scalar() or 0)
    wallet_count = db.query(Wallet).count()
    avg_balance = round(float(total_balance) / max(wallet_count, 1), 2)

    # Top 10 wallet holders
    top_wallets = db.query(User, Wallet).join(Wallet, Wallet.user_id == User.id).order_by(desc(Wallet.balance)).limit(10).all()
    top_list = [{"name": u.name or u.email, "email": u.email, "balance": float(round(w.balance, 2)), "points": w.points} for u, w in top_wallets]

    # Recent transactions (last 20)
    from database import WalletTransaction
    recent_txns = db.query(WalletTransaction).order_by(desc(WalletTransaction.created_at)).limit(20).all()
    txn_list = []
    for t in recent_txns:
        user = db.query(User).filter(User.id == t.user_id).first()
        txn_list.append({
            "id": t.id,
            "user": user.name or user.email if user else "Unknown",
            "type": t.transaction_type,
            "amount": float(round(t.amount, 2)),
            "description": t.description,
            "created_at": t.created_at.isoformat() if t.created_at else None,
        })

    # Balance distribution
    zero = db.query(Wallet).filter(Wallet.balance == 0).count()
    low = db.query(Wallet).filter(Wallet.balance > 0, Wallet.balance <= 10).count()
    mid = db.query(Wallet).filter(Wallet.balance > 10, Wallet.balance <= 50).count()
    high = db.query(Wallet).filter(Wallet.balance > 50, Wallet.balance <= 100).count()
    premium = db.query(Wallet).filter(Wallet.balance > 100).count()

    return {
        "summary": {"total_balance": round(total_balance, 2), "total_points": total_points, "wallet_count": wallet_count, "avg_balance": avg_balance},
        "top_wallets": top_list,
        "recent_transactions": txn_list,
        "distribution": {"zero": zero, "low_1_10": low, "mid_10_50": mid, "high_50_100": high, "premium_100_plus": premium},
    }


@app.get("/api/admin/reports/activity")
async def admin_activity_report(
    db: Session = Depends(get_db),
    admin_token: str = Depends(get_admin_token_from_request),
):
    """Activity/audit log — recent system events."""
    admin = verify_admin_token(admin_token, db)
    if not admin:
        raise HTTPException(status_code=403, detail="Admin access required")

    events = []

    # Recent registrations (last 20)
    recent_users = db.query(User).order_by(desc(User.created_at)).limit(20).all()
    for u in recent_users:
        events.append({"time": u.created_at.isoformat() if u.created_at else None, "type": "registration", "icon": "👤", "desc": f"New user registered: {u.name or u.email}", "detail": u.email})

    # Recent logins (last 20)
    recent_logins = db.query(User).filter(User.last_login != None).order_by(desc(User.last_login)).limit(20).all()
    for u in recent_logins:
        events.append({"time": u.last_login.isoformat() if u.last_login else None, "type": "login", "icon": "🔑", "desc": f"User logged in: {u.name or u.email}", "detail": u.email})

    # Recent charging sessions (last 20)
    recent_sessions = db.query(ChargingSession).order_by(desc(ChargingSession.start_time)).limit(20).all()
    for s in recent_sessions:
        charger = db.query(Charger).filter(Charger.id == s.charger_id).first()
        cp_id = charger.charge_point_id if charger else "Unknown"
        events.append({"time": s.start_time.isoformat() if s.start_time else None, "type": "session", "icon": "⚡", "desc": f"Charging session on {cp_id}", "detail": f"Status: {s.status}, Energy: {round(s.energy_consumed or 0, 2)} kWh"})

    # Recent tickets (last 20)
    recent_tickets = db.query(SupportTicket).order_by(desc(SupportTicket.created_at)).limit(20).all()
    for t in recent_tickets:
        events.append({"time": t.created_at.isoformat() if t.created_at else None, "type": "ticket", "icon": "🎫", "desc": f"Ticket {t.ticket_number}: {t.subject}", "detail": f"By {t.user_email} — {t.status}"})

    # Recent maintenance (last 20)
    recent_maint = db.query(MaintenanceRecord).order_by(desc(MaintenanceRecord.date_reported)).limit(20).all()
    for m in recent_maint:
        charger = db.query(Charger).filter(Charger.id == m.charger_id).first()
        cp_id = charger.charge_point_id if charger else "Unknown"
        events.append({"time": m.date_reported.isoformat() if m.date_reported else None, "type": "maintenance", "icon": "🔧", "desc": f"Maintenance on {cp_id}: {m.issue_description[:60] if m.issue_description else 'N/A'}", "detail": f"Status: {m.status}, Cost: RM {float(round(m.cost or 0, 2)):.2f}"})

    # Recent staff logins
    staff_list = db.query(SupportStaff).filter(SupportStaff.last_login != None).order_by(desc(SupportStaff.last_login)).limit(10).all()
    for s in staff_list:
        events.append({"time": s.last_login.isoformat() if s.last_login else None, "type": "staff_login", "icon": "🏢", "desc": f"Staff login: {s.name}", "detail": f"{s.department} — {s.role}"})

    # Sort all events by time (descending)
    events.sort(key=lambda e: e["time"] or "", reverse=True)

    return {"events": events[:100]}


# Serve admin page
@app.get("/admin")
async def admin_page():
    """Serve the admin dashboard"""
    try:
        file_path = Path("templates/admin.html")
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="Admin template not found")
        return FileResponse(file_path, media_type="text/html")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error loading admin page: {str(e)}")


# ==================== MAINTENANCE API ====================

@app.get("/maintenance")
async def maintenance_page():
    """Serve the maintenance page"""
    try:
        file_path = Path("templates/maintenance.html")
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="Maintenance template not found")
        return FileResponse(file_path, media_type="text/html")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error loading maintenance page: {str(e)}")


@app.get("/api/maintenance", response_model=List[MaintenanceResponse])
async def get_all_maintenance(
    charger_id: Optional[str] = None,
    status: Optional[str] = None,
    db: Session = Depends(get_db),
    _auth: dict = Depends(require_admin_or_staff_admin),
):
    """Get all maintenance records, optionally filtered by charger or status"""
    query = db.query(MaintenanceRecord)
    
    if charger_id:
        charger = db.query(Charger).filter(Charger.charge_point_id == charger_id).first()
        if charger:
            query = query.filter(MaintenanceRecord.charger_id == charger.id)
    
    if status:
        query = query.filter(MaintenanceRecord.status == status)
    
    records = query.order_by(desc(MaintenanceRecord.date_reported)).all()
    
    result = []
    for record in records:
        charger = db.query(Charger).filter(Charger.id == record.charger_id).first()
        result.append(MaintenanceResponse(
            id=record.id,
            charger_id=record.charger_id,
            charge_point_id=charger.charge_point_id if charger else "Unknown",
            maintenance_type=record.maintenance_type,
            issue_description=record.issue_description,
            work_performed=record.work_performed,
            parts_replaced=record.parts_replaced,
            cost=record.cost,
            technician_name=record.technician_name,
            status=record.status,
            date_reported=record.date_reported,
            date_scheduled=record.date_scheduled,
            date_completed=record.date_completed,
            notes=record.notes,
            created_at=record.created_at,
            updated_at=record.updated_at
        ))
    
    return result


@app.get("/api/maintenance/{record_id}", response_model=MaintenanceResponse)
async def get_maintenance_record(record_id: int, db: Session = Depends(get_db), _auth: dict = Depends(require_admin_or_staff_admin)):
    """Get a specific maintenance record"""
    record = db.query(MaintenanceRecord).filter(MaintenanceRecord.id == record_id).first()
    if not record:
        raise HTTPException(status_code=404, detail="Maintenance record not found")
    
    charger = db.query(Charger).filter(Charger.id == record.charger_id).first()
    
    return MaintenanceResponse(
        id=record.id,
        charger_id=record.charger_id,
        charge_point_id=charger.charge_point_id if charger else "Unknown",
        maintenance_type=record.maintenance_type,
        issue_description=record.issue_description,
        work_performed=record.work_performed,
        parts_replaced=record.parts_replaced,
        cost=record.cost,
        technician_name=record.technician_name,
        status=record.status,
        date_reported=record.date_reported,
        date_scheduled=record.date_scheduled,
        date_completed=record.date_completed,
        notes=record.notes,
        created_at=record.created_at,
        updated_at=record.updated_at
    )


@app.post("/api/maintenance", response_model=MaintenanceResponse)
async def create_maintenance_record(data: MaintenanceCreate, db: Session = Depends(get_db), _auth: dict = Depends(require_admin_or_staff_admin)):
    """Create a new maintenance record"""
    # Find charger by charge_point_id
    charger = db.query(Charger).filter(Charger.charge_point_id == data.charger_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {data.charger_id} not found")
    
    record = MaintenanceRecord(
        charger_id=charger.id,
        maintenance_type=data.maintenance_type,
        issue_description=data.issue_description,
        work_performed=data.work_performed,
        parts_replaced=data.parts_replaced,
        cost=data.cost,
        technician_name=data.technician_name,
        status=data.status,
        date_scheduled=data.date_scheduled,
        date_completed=data.date_completed or (_utcnow() if data.status == "completed" else None),
        notes=data.notes
    )
    
    db.add(record)
    db.commit()
    db.refresh(record)
    
    return MaintenanceResponse(
        id=record.id,
        charger_id=record.charger_id,
        charge_point_id=charger.charge_point_id,
        maintenance_type=record.maintenance_type,
        issue_description=record.issue_description,
        work_performed=record.work_performed,
        parts_replaced=record.parts_replaced,
        cost=record.cost,
        technician_name=record.technician_name,
        status=record.status,
        date_reported=record.date_reported,
        date_scheduled=record.date_scheduled,
        date_completed=record.date_completed,
        notes=record.notes,
        created_at=record.created_at,
        updated_at=record.updated_at
    )


@app.put("/api/maintenance/{record_id}", response_model=MaintenanceResponse)
async def update_maintenance_record(record_id: int, data: MaintenanceUpdate, db: Session = Depends(get_db), _auth: dict = Depends(require_admin_or_staff_admin)):
    """Update a maintenance record"""
    record = db.query(MaintenanceRecord).filter(MaintenanceRecord.id == record_id).first()
    if not record:
        raise HTTPException(status_code=404, detail="Maintenance record not found")
    
    # Update fields if provided
    if data.maintenance_type is not None:
        record.maintenance_type = data.maintenance_type
    if data.issue_description is not None:
        record.issue_description = data.issue_description
    if data.work_performed is not None:
        record.work_performed = data.work_performed
    if data.parts_replaced is not None:
        record.parts_replaced = data.parts_replaced
    if data.cost is not None:
        record.cost = data.cost
    if data.technician_name is not None:
        record.technician_name = data.technician_name
    if data.status is not None:
        record.status = data.status
        # Auto-set date_completed when status changes to completed
        if data.status == "completed" and not record.date_completed:
            record.date_completed = _utcnow()
    if data.date_scheduled is not None:
        record.date_scheduled = data.date_scheduled
    if data.date_completed is not None:
        record.date_completed = data.date_completed
    if data.notes is not None:
        record.notes = data.notes
    
    db.commit()
    db.refresh(record)
    
    charger = db.query(Charger).filter(Charger.id == record.charger_id).first()
    
    return MaintenanceResponse(
        id=record.id,
        charger_id=record.charger_id,
        charge_point_id=charger.charge_point_id if charger else "Unknown",
        maintenance_type=record.maintenance_type,
        issue_description=record.issue_description,
        work_performed=record.work_performed,
        parts_replaced=record.parts_replaced,
        cost=record.cost,
        technician_name=record.technician_name,
        status=record.status,
        date_reported=record.date_reported,
        date_scheduled=record.date_scheduled,
        date_completed=record.date_completed,
        notes=record.notes,
        created_at=record.created_at,
        updated_at=record.updated_at
    )


@app.delete("/api/maintenance/{record_id}")
async def delete_maintenance_record(record_id: int, db: Session = Depends(get_db), _auth: dict = Depends(require_admin_or_staff_admin)):
    """Delete a maintenance record"""
    record = db.query(MaintenanceRecord).filter(MaintenanceRecord.id == record_id).first()
    if not record:
        raise HTTPException(status_code=404, detail="Maintenance record not found")
    
    db.delete(record)
    db.commit()
    
    return {"success": True, "message": "Maintenance record deleted"}


# ==================== INVOICE / REPORT API ====================

@app.get("/invoice")
async def invoice_page():
    """Serve the invoice/report page"""
    try:
        file_path = Path("templates/invoice.html")
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="Invoice template not found")
        return FileResponse(file_path, media_type="text/html")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error loading invoice page: {str(e)}")


def _invoice_window(start_date, end_date):
    """The reporting period, as two naive datetimes.

    A bare date as the end of a period means the whole of that day. The
    end-of-day widening used to sit in a `except ValueError` branch that
    `fromisoformat` stopped reaching in Python 3.11, where a plain
    "2026-07-15" parses happily as midnight. So the closing date silently
    dropped everything charged on it, which on a month-end report is the
    whole of the last day. The shape of the string decides it now, not which
    parser happened to raise.
    """
    def one(value, end=False):
        value = (value or "").strip()
        if not value:
            return None
        bare_date = len(value) == 10 and "T" not in value
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            dt = datetime.strptime(value[:10], "%Y-%m-%d")
            bare_date = True
        if end and bare_date:
            return dt.replace(hour=23, minute=59, second=59, microsecond=999999)
        return dt

    return one(start_date), one(end_date, end=True)


def _session_tenant_sql():
    """Which fleet a charge belonged to, as SQL.

    The session's own stamp wins. `chargers.tenant` is only the fallback, for
    a row written between the deploy and the migration; reading it first is
    what made a charger move rewrite history, because every past session
    followed the charger to its new fleet.
    """
    return func.coalesce(ChargingSession.tenant_at_start, Charger.tenant)


def _charger_address(c) -> str:
    """One line a finance team can put on an invoice.

    City and postcode fall back to the platform's own, which is where every
    charger sat before those columns existed.
    """
    return ", ".join(x for x in (
        c.location,
        c.city or os.getenv("OCPI_LOCATION_CITY", "").strip() or None,
        c.postal_code or os.getenv("OCPI_LOCATION_POSTAL", "").strip() or None,
    ) if x)


def _session_money(s, c) -> tuple:
    """What one session is worth: (kWh, rate, energy cost, idle cost).

    The rate is the one frozen onto the session when it started, so
    re-running last month's report after a price change returns last
    month's figures. Sessions that ran before 2026-11-12 carry no frozen
    rate and fall back to what their charger charges today.
    """
    kwh = float(s.energy_consumed or 0)
    rate = s.tariff_per_kwh_at_start
    if rate is None:
        # getattr, not c.tariff_per_kwh: a session whose charger row has been
        # deleted still has to price, and every caller reaching for the
        # fallback would otherwise need its own None check.
        rate = getattr(c, "tariff_per_kwh", None)
    rate = float(rate or 0)
    return kwh, rate, round(kwh * rate, 2), round(float(s.idle_fee_amount or 0), 2)


@app.get("/api/invoice/summary")
async def get_invoice_summary(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    charger_id: Optional[str] = None,
    tenant: Optional[str] = Query(
        None,
        description="Fleet operator key, e.g. czero-tng. Omit or pass 'all' for every fleet.",
    ),
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """Report totals, scoped to one fleet.

    Two faults here reached the printed report.

    The money was a guess. Every session was billed at a single rate read
    from the pricing table, which is empty, so the page fell back to
    RM0.50/kWh for all 503 chargers whatever they actually charge, and the
    idle fee was not counted at all. A session is now billed at the rate
    frozen onto it when it started, falling back to its charger's rate for
    anything that ran before 2026-11-12, plus the idle fee it collected.

    And one report covered every fleet at once, which cannot be sent to any
    of them. `tenant` scopes the sessions, the per-charger breakdown and the
    maintenance cost together, so a fleet's net profit is that fleet's
    revenue less that fleet's repairs rather than the platform's.
    """
    start_dt, end_dt = _invoice_window(start_date, end_date)
    tenant_key = (tenant or "").strip().lower()
    scoped = bool(tenant_key) and tenant_key != "all"

    q = (
        db.query(ChargingSession, Charger)
        .join(Charger, Charger.id == ChargingSession.charger_id)
    )
    if scoped:
        q = q.filter(_session_tenant_sql() == tenant_key)
    if charger_id:
        q = q.filter(Charger.charge_point_id == charger_id)
    if start_dt:
        q = q.filter(ChargingSession.start_time >= start_dt)
    if end_dt:
        q = q.filter(ChargingSession.start_time <= end_dt)

    rows = q.all()

    total_sessions = len(rows)
    completed_sessions = active_sessions = 0
    total_energy = energy_cost = idle_cost = total_duration_minutes = 0.0
    charger_breakdown = {}

    for s, c in rows:
        if s.status == "completed":
            completed_sessions += 1
        elif s.status == "active":
            active_sessions += 1

        kwh, rate, e_cost, i_cost = _session_money(s, c)
        total_energy += kwh
        energy_cost += e_cost
        idle_cost += i_cost

        minutes = 0.0
        if s.start_time and s.stop_time:
            minutes = (s.stop_time - s.start_time).total_seconds() / 60
        total_duration_minutes += minutes

        d = charger_breakdown.setdefault(c.charge_point_id, {
            "sessions": 0, "energy_kwh": 0.0, "revenue": 0.0,
            "energy_cost": 0.0, "idle_cost": 0.0, "duration_minutes": 0.0,
            "location": _charger_address(c),
            "tenant": s.tenant_at_start or c.tenant,
        })
        d["sessions"] += 1
        d["energy_kwh"] += kwh
        d["energy_cost"] += e_cost
        d["idle_cost"] += i_cost
        d["revenue"] += e_cost + i_cost
        d["duration_minutes"] += minutes

    for d in charger_breakdown.values():
        for k in ("energy_kwh", "revenue", "energy_cost", "idle_cost"):
            d[k] = float(round(d[k], 2))
        d["duration_minutes"] = float(round(d["duration_minutes"], 1))

    total_revenue = energy_cost + idle_cost
    # A single RM/kWh is no longer a setting; it is what this period actually
    # sold at across however many rates the chargers in scope carry.
    blended = (energy_cost / total_energy) if total_energy else 0.0

    maintenance_query = db.query(MaintenanceRecord)
    if scoped or charger_id:
        maintenance_query = maintenance_query.join(
            Charger, Charger.id == MaintenanceRecord.charger_id)
        if scoped:
            maintenance_query = maintenance_query.filter(Charger.tenant == tenant_key)
        if charger_id:
            maintenance_query = maintenance_query.filter(
                Charger.charge_point_id == charger_id)
    if start_dt:
        maintenance_query = maintenance_query.filter(
            MaintenanceRecord.date_reported >= start_dt)
    if end_dt:
        maintenance_query = maintenance_query.filter(
            MaintenanceRecord.date_reported <= end_dt)

    maintenance_records = maintenance_query.all()
    total_maintenance_cost = float(sum(float(m.cost or 0) for m in maintenance_records))

    return {
        "period": {
            "start": start_date or "All time",
            "end": end_date or "Present",
        },
        "scope": {
            "tenant": tenant_key if scoped else "all",
            "charger_id": charger_id or None,
        },
        "sessions": {
            "total": total_sessions,
            "completed": completed_sessions,
            "active": active_sessions,
        },
        "energy": {
            "total_kwh": float(round(total_energy, 2)),
            "price_per_kwh": float(round(blended, 4)),
        },
        "revenue": {
            "total": float(round(total_revenue, 2)),
            "energy": float(round(energy_cost, 2)),
            "idle": float(round(idle_cost, 2)),
            "currency": "MYR",
        },
        "duration": {
            "total_minutes": round(total_duration_minutes, 1),
            "total_hours": round(total_duration_minutes / 60, 2),
        },
        "maintenance": {
            "total_records": len(maintenance_records),
            "total_cost": float(round(total_maintenance_cost, 2)),
        },
        "net_profit": float(round(total_revenue - total_maintenance_cost, 2)),
        "charger_breakdown": charger_breakdown,
    }


# A partner registers its test and its live side as two separate OCPI
# parties, and both carry the same business name: Voltality is SG/VOL on
# api-uat.voltnet.io and SG/VLT on api.voltnet.io. A picker showing
# "Voltality" twice is an invitation to invoice the simulator, so the
# environment is read off the host it handshook from.
_TEST_HOST_LABELS = ("uat", "test", "staging", "stage", "sandbox", "sbx",
                     "dev", "demo", "qa", "preprod", "localhost")


def _partner_environment(versions_url: Optional[str]) -> str:
    host = (urlparse(versions_url or "").hostname or "").lower()
    labels = host.split(".")
    for label in labels:
        for part in label.replace("_", "-").split("-"):
            if part in _TEST_HOST_LABELS:
                return "test"
    return "production"


@app.get("/api/invoice/partners")
async def list_invoice_partners(
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """The roaming partners a settlement can be drawn for.

    Only those that have actually sent us a charge. A partner we exchanged
    credentials with but never received traffic from would be an empty
    option that looks like a broken report.
    """
    rows = (
        db.query(OcpiPartner, func.count(ChargingSession.id))
        .outerjoin(ChargingSession,
                   ChargingSession.ocpi_partner_id == OcpiPartner.id)
        .group_by(OcpiPartner.id)
        .all()
    )
    out = []
    for p, n in rows:
        if not n:
            continue
        env = _partner_environment(p.versions_url)
        out.append({
            "party_id": p.party_id,
            "country_code": p.country_code,
            "code": "%s/%s" % (p.country_code, p.party_id),
            "name": p.business_name or ("%s/%s" % (p.country_code, p.party_id)),
            "environment": env,
            "host": urlparse(p.versions_url or "").hostname or "",
            "registered_at": p.registered_at.isoformat() if p.registered_at else None,
            "sessions": int(n),
        })
    # Production first. A partner registers its test and live sides as two
    # separate parties, both carrying the same business name, and the one
    # that must never be invoiced should not be the one at the top of a list.
    out.sort(key=lambda r: (r["environment"] != "production", -r["sessions"]))
    return out


def _export_rows(db: Session, start_dt, end_dt, tenant=None, party_id=None,
                 charger_id=None):
    """The lines an export is built from, in one shape whoever asked.

    Two different populations, and confusing them is how an invoice stops
    matching the other side:

      * `party_id` draws the roaming settlement. Scoped by the partner
        recorded on the session, and only sessions whose CDR has been
        released, so every line has a counterpart the partner already
        holds. This is what goes to Voltality.
      * `tenant` draws a fleet's own report. Every charge on that fleet's
        chargers, walk-ins and app users included, which the partner has
        never seen. This is internal.
    """
    q = (
        db.query(ChargingSession, Charger)
        .join(Charger, Charger.id == ChargingSession.charger_id)
    )

    # A device that is not ours to bill for is not revenue in any report,
    # internal or outbound. VOLTALITYTEST1 is a simulator on the partner's
    # own Macbook: no electricity moved through anything of ours, so showing
    # its sessions as income would be wrong even on our own page.
    q = q.filter(Charger.billable.is_(True))

    bill_to = None
    scope_label, scope_value = "Tenant", "All tenants"
    discount_pct = None

    if party_id:
        from ocpi.router import _cdr_settled_sql
        partner = (
            db.query(OcpiPartner)
            .filter(OcpiPartner.party_id == party_id.strip().upper())
            .order_by(OcpiPartner.id.desc())
            .first()
        )
        if partner is None:
            raise HTTPException(status_code=404,
                                detail="No roaming partner '%s'" % party_id)
        q = q.filter(ChargingSession.ocpi_partner_id == partner.id)
        q = q.filter(_cdr_settled_sql())
        # Sessions a human has taken out of the settlement, with a reason.
        # Settlement only: the fleet's own report below still counts them,
        # because the energy did leave the charger.
        q = q.filter(ChargingSession.settlement_excluded.is_(False))
        bill_to = partner.business_name or "%s / %s" % (partner.country_code,
                                                        partner.party_id)
        # The address goes under the name, as it prints on the invoice.
        if getattr(partner, "billing_address", None):
            bill_to = bill_to + "\n" + partner.billing_address.strip()
        scope_label = "Roaming partner"
        scope_value = "%s/%s" % (partner.country_code, partner.party_id)
        discount_pct = getattr(partner, "settlement_discount_pct", None)
    else:
        key = (tenant or "").strip().lower()
        if key and key != "all":
            q = q.filter(_session_tenant_sql() == key)
            t = db.query(Tenant).filter(Tenant.key == key).first()
            bill_to = (t.label if t else key)
            scope_value = (t.label if t else key)

    if charger_id:
        q = q.filter(Charger.charge_point_id == charger_id)

    # Which clock the billing period is measured on, and the two answers are
    # not the same.
    #
    # A roaming settlement is dated by when the charge ENDED. Clause 4.8 of
    # the eRoaming Agreement: "a charging transaction shall be deemed to
    # belong to the calendar month upon which it ends", with the worked
    # example of one beginning 28 February 1900H and ending 1 March 0100H
    # belonging to March. Dating it by the start, as this did, would put a
    # charge plugged in at 23:50 on the last of the month in our invoice for
    # that month and in the partner's records for the next one. Six November
    # sessions, none of them across a month end, so nothing has gone wrong
    # yet; it is a matter of volume before one does.
    #
    # A tenant's report is our own and keeps the start time, which is what
    # every internal figure quoted so far has meant. Changing that basis
    # would silently restate past months for no contractual reason.
    if party_id:
        when = func.coalesce(ChargingSession.unplugged_at,
                             ChargingSession.stop_time,
                             ChargingSession.start_time)
        dating_basis = "End of charge"
    else:
        when = ChargingSession.start_time
        dating_basis = "Start of charge"
    if start_dt:
        q = q.filter(when >= start_dt)
    if end_dt:
        q = q.filter(when <= end_dt)

    rows, breakdown = [], {}
    for s, c in q.order_by(ChargingSession.start_time).all():
        kwh, rate, energy_cost, idle_cost = _session_money(s, c)
        ended = s.unplugged_at or s.stop_time
        address = _charger_address(c)
        minutes = 0.0
        if s.start_time and s.stop_time:
            minutes = (s.stop_time - s.start_time).total_seconds() / 60
        rows.append({
            "session_id": str(s.transaction_id),
            "start_time": s.start_time,
            "end_time": ended,
            "charger": c.charge_point_id,
            "location": address,
            "energy_kwh": round(kwh, 2),
            "rate_per_kwh": rate,
            "energy_cost": energy_cost,
            "idle_minutes": int(s.idle_minutes or 0),
            "idle_cost": idle_cost,
            "total": round(energy_cost + idle_cost, 2),
            "currency": "MYR",
            "status": s.status,
        })
        d = breakdown.setdefault(c.charge_point_id, {
            "charger": c.charge_point_id, "location": address, "sessions": 0,
            "energy_kwh": 0.0, "hours": 0.0, "energy_cost": 0.0,
            "idle_cost": 0.0, "revenue": 0.0,
        })
        d["sessions"] += 1
        d["energy_kwh"] += kwh
        d["hours"] += minutes / 60
        d["energy_cost"] += energy_cost
        d["idle_cost"] += idle_cost
        d["revenue"] += energy_cost + idle_cost

    for d in breakdown.values():
        for k in ("energy_kwh", "hours", "energy_cost", "idle_cost", "revenue"):
            d[k] = round(d[k], 2)

    return rows, sorted(breakdown.values(), key=lambda d: -d["revenue"]), {
        "bill_to": bill_to,
        "scope_label": scope_label,
        "scope_value": scope_value,
        "dating_basis": dating_basis,
        "settlement": _settlement(rows, discount_pct),
    }


def _settlement(rows, discount_pct) -> Optional[dict]:
    """What the partner owes after their agreement's discount.

    Returns None when no discount is recorded for the partner, or when the
    report is a tenant's own, which is internal and discounts nothing. The
    caller then invoices the gross, exactly as before.

    The percentage is taken off each session and the results are summed,
    rather than taken off the month's total. Voltality's Appendix A prices
    it that way — "applied to the net revenue of each charging session" —
    and a per-session figure is one the partner can check against the CDRs
    they already hold. The two differ by a few sen, which is precisely the
    kind of difference that costs an afternoon to explain.
    """
    if discount_pct is None:
        return None
    pct = float(discount_pct)
    gross = round(sum(r["total"] for r in rows), 2)
    discount = round(sum(round(r["total"] * pct / 100.0, 2) for r in rows), 2)
    return {
        "discount_pct": pct,
        "gross": gross,
        "discount": discount,
        "net": round(gross - discount, 2),
    }


@app.get("/api/invoice/export")
async def export_invoice(
    format: str = Query("xlsx", pattern="^(json|csv|xlsx|pdf)$"),
    tenant: Optional[str] = None,
    party_id: Optional[str] = Query(
        None, description="A roaming partner, e.g. VLT. Overrides tenant."),
    charger_id: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """One export, three formats, built on the server.

    The page used to assemble the CSV in the browser, which is why it could
    not carry a logo, a column width or a page layout, and why the figures
    in it were a second implementation that had drifted from the ones on
    screen. There is one set of numbers now, and the file is whichever
    container the reader needs.
    """
    start_dt, end_dt = _invoice_window(start_date, end_date)
    rows, breakdown, scope = _export_rows(
        db, start_dt, end_dt, tenant=tenant, party_id=party_id,
        charger_id=charger_id)

    # Malaysia time: the document date on an invoice is the local calendar
    # day, and every other clock on this page is MYT.
    now = datetime.now(MYT)
    doc_no = "INV-%s-%s" % (now.strftime("%Y%m%d"),
                            (party_id or tenant or "ALL").upper()[:8])
    meta = {
        "document_no": doc_no,
        "generated": now.strftime("%d/%m/%Y"),
        "period": "%s to %s" % (start_date or "all", end_date or "all"),
        "count": len(rows),
        **scope,
    }
    stem = "PlagSini_%s_%s_%s" % (
        (party_id or tenant or "all").lower().replace(" ", "-"),
        (start_date or "all"), (end_date or "all"))

    if format == "json":
        # What the page shows for a partner scope. Same rows as the file it
        # will download, so the screen and the attachment cannot disagree,
        # which is how the old export came to bill RM1.20 a kWh while the
        # page above it showed something else.
        import invoice_export
        t = invoice_export._totals(rows)
        return {
            "meta": meta,
            "totals": t,
            "breakdown": breakdown,
            "sessions": [
                {**r,
                 "start_time": r["start_time"].isoformat() if r["start_time"] else None,
                 "end_time": r["end_time"].isoformat() if r["end_time"] else None}
                for r in rows
            ],
        }

    if format == "xlsx":
        import invoice_export
        data = invoice_export.build_xlsx(meta, rows, breakdown)
        return Response(
            content=data,
            media_type="application/vnd.openxmlformats-officedocument."
                       "spreadsheetml.sheet",
            headers={"Content-Disposition":
                     'attachment; filename="%s.xlsx"' % stem},
        )

    if format == "pdf":
        import invoice_export
        data = invoice_export.build_pdf(meta, rows, breakdown)
        return Response(
            content=data,
            media_type="application/pdf",
            headers={"Content-Disposition":
                     'attachment; filename="%s.pdf"' % stem},
        )

    import csv as _csv
    import io as _io

    import invoice_export

    buf = _io.StringIO()
    cols = [c[0] for c in invoice_export.COLUMNS]
    heads = [c[1] for c in invoice_export.COLUMNS]
    w = _csv.writer(buf)
    w.writerow([invoice_export.COMPANY_NAME])
    w.writerow([invoice_export.TAGLINE])
    w.writerow([])
    for k, v in (("Document No", doc_no), ("Generated", meta["generated"]),
                 ("Billing Period", meta["period"]),
                 ("Dated by", meta.get("dating_basis", "")),
                 (meta["scope_label"], meta["scope_value"]),
                 ("Sessions", len(rows))):
        w.writerow([k, v])
    w.writerow([])
    w.writerow(heads)
    for r in rows:
        w.writerow([
            invoice_export._dt(r[c]) if c in ("start_time", "end_time") else r[c]
            for c in cols
        ])
    t = {
        "energy_kwh": round(sum(r["energy_kwh"] for r in rows), 2),
        "energy_cost": round(sum(r["energy_cost"] for r in rows), 2),
        "idle_minutes": int(sum(r["idle_minutes"] for r in rows)),
        "idle_cost": round(sum(r["idle_cost"] for r in rows), 2),
        "total": round(sum(r["total"] for r in rows), 2),
    }
    w.writerow(["TOTAL"] + ["" if c not in t else t[c] for c in cols[1:]])
    st = meta.get("settlement")
    if st:
        # The three lines that turn a list of charges into an amount owed.
        # Without them a reader sums the column and invoices the gross, which
        # is the whole fault this was added to stop.
        w.writerow([])
        for label, value in (
            ("Subtotal (gross charges)", "%.2f" % st["gross"]),
            ("Less eRoaming discount %s%% (Appendix A)"
             % invoice_export.pct_text(st["discount_pct"]),
             "-%.2f" % st["discount"]),
            ("TOTAL PAYABLE (MYR)", "%.2f" % st["net"]),
        ):
            w.writerow([label, value])
    # BOM so Excel reads it as UTF-8 rather than mangling the address.
    return Response(
        content="\ufeff" + buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="%s.csv"' % stem},
    )


@app.get("/api/invoice/partner-sessions")
async def get_partner_invoice_sessions(
    party_id: Optional[str] = Query(None, description="e.g. VLT. Omit for every roaming partner."),
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    format: str = Query("json", pattern="^(json|csv)$"),
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """Settlement lines for a roaming partner, as Voltality asked for them.

    The existing /api/invoice/sessions cannot serve this. It bills every
    session on the platform at one flat rate read from an empty pricing
    table, carries no location, no idle breakdown, and no way to select one
    partner. Jia Hui asked for start, end, charger, location, kWh, a cost
    breakdown separating energy from idling, and a stable session id.

    Two things make this reconcile with what the partner already holds:

      * Only settled sessions appear, the same predicate that releases a
        CDR, so a line here matches a CDR they received. A session still
        parked, or an interrupted one still inside its hold, is not billed.
      * Money is the rate the session was sold at, preferring the rate
        frozen onto it, so re-running last month's invoice after a price
        change returns last month's figures.

    The identifier is `transaction_id`, which is what the OCPI Session and
    CDR publish as their `id`. The old export numbered rows S0001 upward,
    which matches nothing on their side.
    """
    start_dt, end_dt = _invoice_window(start_date, end_date)

    from ocpi.router import _cdr_settled_sql

    q = (
        db.query(ChargingSession, Charger, OcpiPartner)
        .join(Charger, Charger.id == ChargingSession.charger_id)
        .join(OcpiPartner, OcpiPartner.id == ChargingSession.ocpi_partner_id)
        .filter(_cdr_settled_sql())
    )
    if party_id:
        q = q.filter(OcpiPartner.party_id == party_id.strip().upper())
    if start_dt:
        q = q.filter(ChargingSession.start_time >= start_dt)
    if end_dt:
        q = q.filter(ChargingSession.start_time <= end_dt)

    rows = []
    for s, c, p in q.order_by(ChargingSession.start_time).all():
        kwh, rate, energy_cost, idle_cost = _session_money(s, c)
        address = _charger_address(c)
        rows.append({
            "session_id": str(s.transaction_id),
            "partner": "%s/%s" % (p.country_code, p.party_id),
            "start_time": s.start_time.isoformat() if s.start_time else None,
            "end_time": (s.unplugged_at or s.stop_time).isoformat()
                        if (s.unplugged_at or s.stop_time) else None,
            "charger": c.charge_point_id,
            "location": address,
            "energy_kwh": round(kwh, 3),
            "rate_per_kwh": rate,
            "energy_cost": energy_cost,
            "idle_minutes": int(s.idle_minutes or 0),
            "idle_cost": idle_cost,
            "total": round(energy_cost + idle_cost, 2),
            "currency": "MYR",
        })

    if format == "json":
        return {
            "party_id": party_id,
            "start_date": start_date,
            "end_date": end_date,
            "count": len(rows),
            "total_energy_kwh": round(sum(r["energy_kwh"] for r in rows), 3),
            "total_energy_cost": round(sum(r["energy_cost"] for r in rows), 2),
            "total_idle_cost": round(sum(r["idle_cost"] for r in rows), 2),
            "total": round(sum(r["total"] for r in rows), 2),
            "sessions": rows,
        }

    import csv as _csv
    import io as _io

    buf = _io.StringIO()
    cols = ["session_id", "partner", "start_time", "end_time", "charger",
            "location", "energy_kwh", "rate_per_kwh", "energy_cost",
            "idle_minutes", "idle_cost", "total", "currency"]
    w = _csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow(r)
    # A totals line, so the figure on the invoice is in the file the partner
    # reconciles against rather than only in the covering email.
    w.writerow({
        "session_id": "TOTAL",
        "energy_kwh": round(sum(r["energy_kwh"] for r in rows), 3),
        "energy_cost": round(sum(r["energy_cost"] for r in rows), 2),
        "idle_cost": round(sum(r["idle_cost"] for r in rows), 2),
        "total": round(sum(r["total"] for r in rows), 2),
        "currency": "MYR",
    })
    name = "PlagSini_settlement_%s_%s.csv" % (
        (party_id or "all").upper(), (start_date or "all"))
    # BOM so Excel opens it as UTF-8 rather than mangling the address.
    return Response(
        content="﻿" + buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="%s"' % name},
    )


@app.get("/api/invoice/sessions")
async def get_invoice_sessions(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    charger_id: Optional[str] = None,
    tenant: Optional[str] = Query(
        None,
        description="Fleet operator key, e.g. czero-tng. Omit or pass 'all' for every fleet.",
    ),
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """The session lines behind the report, scoped to one fleet.

    These rows are what the page exports, so they carry what Voltality's
    finance side asked for a charging record to show: start, end, charger,
    location, kWh, the cost split into energy and idling, and a session
    identifier that means something to the party being invoiced.

    `transaction_id` is that identifier. It is what the OCPI Session and CDR
    publish as their `id`, so a line here can be matched against a record
    the partner already holds. The old export numbered its rows S0001 upward
    and billed them at a hardcoded RM1.20, neither of which corresponded to
    anything.

    A session ends when the cable comes out, not when the car stopped
    drawing power: the idle fee runs in between, so an end time taken from
    `stop_time` would not account for the amount on the same line.
    """
    start_dt, end_dt = _invoice_window(start_date, end_date)
    tenant_key = (tenant or "").strip().lower()

    q = (
        db.query(ChargingSession, Charger)
        .join(Charger, Charger.id == ChargingSession.charger_id)
    )
    if tenant_key and tenant_key != "all":
        q = q.filter(_session_tenant_sql() == tenant_key)
    if charger_id:
        q = q.filter(Charger.charge_point_id == charger_id)
    if start_dt:
        q = q.filter(ChargingSession.start_time >= start_dt)
    if end_dt:
        q = q.filter(ChargingSession.start_time <= end_dt)

    result = []
    for s, c in q.order_by(desc(ChargingSession.start_time)).all():
        kwh, rate, energy_cost, idle_cost = _session_money(s, c)
        ended = s.unplugged_at or s.stop_time

        duration_minutes = 0.0
        if s.start_time and s.stop_time:
            duration_minutes = (s.stop_time - s.start_time).total_seconds() / 60

        result.append({
            "id": s.id,
            "transaction_id": s.transaction_id,
            "charge_point_id": c.charge_point_id,
            "tenant": s.tenant_at_start or c.tenant,
            "location": _charger_address(c),
            "start_time": s.start_time.isoformat() if s.start_time else None,
            "stop_time": s.stop_time.isoformat() if s.stop_time else None,
            "unplugged_at": s.unplugged_at.isoformat() if s.unplugged_at else None,
            "end_time": ended.isoformat() if ended else None,
            "duration_minutes": round(duration_minutes, 1),
            "energy_kwh": float(round(kwh, 2)),
            "price_per_kwh": rate,
            "energy_cost": energy_cost,
            "idle_minutes": int(s.idle_minutes or 0),
            "idle_cost": idle_cost,
            "amount": float(round(energy_cost + idle_cost, 2)),
            "currency": "MYR",
            "status": s.status,
            "user_id": s.user_id,
        })

    return result


# ============================================================
#  SUPPORT TICKET  APIs
# ============================================================

class CreateTicketRequest(BaseModel):
    user_email: str
    user_name: Optional[str] = None
    user_id: Optional[int] = None
    category: str
    subject: str
    description: str
    priority: str = "medium"
    source: str = "chatbot"


class TicketMessageRequest(BaseModel):
    sender_type: str  # "user" | "admin" | "system"
    sender_name: Optional[str] = None
    message: str


class UpdateTicketRequest(BaseModel):
    status: Optional[str] = None
    priority: Optional[str] = None
    assigned_to: Optional[str] = None
    assigned_staff_id: Optional[int] = None
    resolution_notes: Optional[str] = None


def _auto_assign_staff(db: Session, category: str, priority: str) -> Optional[SupportStaff]:
    """Auto-assign ticket to least-loaded active staff in the matching department."""
    department = CATEGORY_DEPARTMENT_MAP.get(category, "Customer Service")

    # Get active staff in the matching department only (don't assign to admins — they oversee)
    candidates = (
        db.query(SupportStaff)
        .filter(
            SupportStaff.is_active == True,
            SupportStaff.department == department,
            SupportStaff.role.in_(["manager", "staff"]),
        )
        .all()
    )
    if not candidates:
        return None

    # For urgent/high priority → prefer managers first
    if priority in ("urgent", "high"):
        managers = [s for s in candidates if s.role == "manager"]
        if managers:
            candidates = managers

    # Pick the one with the fewest open tickets (least-loaded)
    best = None
    best_count = 999999
    for staff in candidates:
        open_count = (
            db.query(SupportTicket)
            .filter(
                SupportTicket.assigned_staff_id == staff.id,
                SupportTicket.status.in_(["open", "in_progress"]),
            )
            .count()
        )
        if open_count < staff.max_tickets and open_count < best_count:
            best = staff
            best_count = open_count

    return best


def _generate_ticket_number(db: Session) -> str:
    """Generate a unique ticket number like TKT-20260215-0001."""
    today = _utcnow().strftime("%Y%m%d")
    prefix = f"TKT-{today}-"
    last = (
        db.query(SupportTicket)
        .filter(SupportTicket.ticket_number.like(f"{prefix}%"))
        .order_by(desc(SupportTicket.id))
        .first()
    )
    seq = 1
    if last:
        try:
            seq = int(last.ticket_number.split("-")[-1]) + 1
        except ValueError:
            seq = 1
    return f"{prefix}{seq:04d}"


@app.post("/api/tickets")
async def create_ticket(req: CreateTicketRequest, db: Session = Depends(get_db)):
    """Create a new support ticket and send confirmation email."""
    ticket_number = _generate_ticket_number(db)

    # Determine department from category
    department = CATEGORY_DEPARTMENT_MAP.get(req.category, "Customer Service")

    # Calculate SLA deadline
    sla_hours = TICKET_SLA_HOURS.get(req.priority, 24)
    due_at = _utcnow() + timedelta(hours=sla_hours)

    ticket = SupportTicket(
        ticket_number=ticket_number,
        user_id=req.user_id,
        user_email=req.user_email,
        user_name=req.user_name,
        category=req.category,
        subject=req.subject,
        description=req.description,
        priority=req.priority,
        department=department,
        source=req.source,
        due_at=due_at,
    )
    db.add(ticket)
    db.flush()

    # Auto-assign to staff
    staff = _auto_assign_staff(db, req.category, req.priority)
    if staff:
        ticket.assigned_staff_id = staff.id
        ticket.assigned_to = staff.name
        logger.info(f"Ticket {ticket_number} auto-assigned to {staff.name} ({staff.department})")

    # First message = user description
    msg = TicketMessage(
        ticket_id=ticket.id,
        sender_type="user",
        sender_name=req.user_name or req.user_email,
        message=req.description,
    )
    db.add(msg)

    # System message about assignment
    assign_note = f"Assigned to {staff.name} ({staff.department})" if staff else f"Routed to {department} department (no staff available)"
    sys_msg = TicketMessage(
        ticket_id=ticket.id,
        sender_type="system",
        sender_name="System",
        message=f"Ticket created. Department: {department}, Priority: {req.priority.upper()}. {assign_note}",
    )
    db.add(sys_msg)

    db.commit()
    db.refresh(ticket)

    # Auto email confirmation to customer
    try:
        await send_ticket_confirmation(req.user_email, ticket_number, req.subject, req.category)
    except Exception as e:
        logger.warning(f"Failed to send ticket confirmation email: {e}")

    # Notify assigned staff via email (so they don't need the dashboard open
    # to know a ticket landed). Only fires when auto-assignment succeeded
    # AND the staff record has a deliverable email address.
    if staff and getattr(staff, "email", None):
        try:
            await send_ticket_notification_to_staff(
                to_email=staff.email,
                staff_name=staff.name or "Staff",
                ticket_number=ticket_number,
                subject=req.subject,
                category=req.category,
                priority=req.priority,
                customer_email=req.user_email,
                description=req.description or "",
            )
        except Exception as e:
            logger.warning(f"Failed to notify staff {staff.email} of new ticket: {e}")

    return {
        "success": True,
        "ticket_number": ticket_number,
        "ticket_id": ticket.id,
        "department": department,
        "assigned_to": ticket.assigned_to,
        "message": f"Ticket {ticket_number} created successfully",
    }


@app.get("/api/tickets")
async def list_tickets(
    status: Optional[str] = None,
    category: Optional[str] = None,
    priority: Optional[str] = None,
    department: Optional[str] = None,
    staff_id: Optional[int] = None,
    search: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    db: Session = Depends(get_db),
    _auth: dict = Depends(require_admin_or_staff_admin),
):
    """List support tickets. Supports filtering by staff/department for hierarchy."""
    q = db.query(SupportTicket)
    if status:
        q = q.filter(SupportTicket.status == status)
    if category:
        q = q.filter(SupportTicket.category == category)
    if priority:
        q = q.filter(SupportTicket.priority == priority)
    if department:
        q = q.filter(SupportTicket.department == department)
    if staff_id:
        q = q.filter(SupportTicket.assigned_staff_id == staff_id)
    if search:
        pattern = f"%{search}%"
        q = q.filter(
            or_(
                SupportTicket.ticket_number.like(pattern),
                SupportTicket.user_email.like(pattern),
                SupportTicket.user_name.like(pattern),
                SupportTicket.subject.like(pattern),
            )
        )

    total = q.count()
    tickets = q.order_by(desc(SupportTicket.created_at)).offset(offset).limit(limit).all()

    return {
        "total": total,
        "tickets": [
            {
                "id": t.id,
                "ticket_number": t.ticket_number,
                "user_email": t.user_email,
                "user_name": t.user_name,
                "user_id": t.user_id,
                "category": t.category,
                "subject": t.subject,
                "description": t.description,
                "priority": t.priority,
                "status": t.status,
                "department": t.department,
                "assigned_to": t.assigned_to,
                "assigned_staff_id": t.assigned_staff_id,
                "source": t.source,
                "created_at": t.created_at.isoformat() if t.created_at else None,
                "updated_at": t.updated_at.isoformat() if t.updated_at else None,
                "resolved_at": t.resolved_at.isoformat() if t.resolved_at else None,
                "due_at": t.due_at.isoformat() if t.due_at else None,
                "escalated": t.escalated or False,
                "is_overdue": (t.due_at is not None and _utcnow() > t.due_at and t.status not in ("resolved", "closed")),
                "message_count": len(t.messages),
            }
            for t in tickets
        ],
    }


@app.get("/api/tickets/stats")
async def ticket_stats(
    db: Session = Depends(get_db),
    admin_ctx: dict = Depends(require_admin_or_staff_admin),
):
    """Get ticket statistics for admin dashboard."""
    total = db.query(SupportTicket).count()
    open_count = db.query(SupportTicket).filter(SupportTicket.status == "open").count()
    in_progress = db.query(SupportTicket).filter(SupportTicket.status == "in_progress").count()
    resolved = db.query(SupportTicket).filter(SupportTicket.status == "resolved").count()
    closed = db.query(SupportTicket).filter(SupportTicket.status == "closed").count()

    # By category
    categories = (
        db.query(SupportTicket.category, func.count(SupportTicket.id))
        .group_by(SupportTicket.category)
        .all()
    )
    # By priority
    priorities = (
        db.query(SupportTicket.priority, func.count(SupportTicket.id))
        .group_by(SupportTicket.priority)
        .all()
    )

    # Overdue count
    now = _utcnow()
    overdue_count = db.query(SupportTicket).filter(
        SupportTicket.due_at.isnot(None),
        SupportTicket.due_at < now,
        SupportTicket.status.notin_(["resolved", "closed"]),
    ).count()

    # Warning count (due within next 2 hours)
    warning_deadline = now + timedelta(hours=2)
    warning_count = db.query(SupportTicket).filter(
        SupportTicket.due_at.isnot(None),
        SupportTicket.due_at >= now,
        SupportTicket.due_at <= warning_deadline,
        SupportTicket.status.notin_(["resolved", "closed"]),
    ).count()

    return {
        "total": total,
        "open": open_count,
        "in_progress": in_progress,
        "resolved": resolved,
        "closed": closed,
        "overdue": overdue_count,
        "warning": warning_count,
        "by_category": {c: n for c, n in categories},
        "by_priority": {p: n for p, n in priorities},
        "sla_hours": TICKET_SLA_HOURS,
    }


@app.get("/api/tickets/overdue")
async def get_overdue_tickets(db: Session = Depends(get_db), _auth: dict = Depends(require_admin_or_staff_admin)):
    """Get all overdue and soon-due tickets for reminder dashboard."""
    now = _utcnow()
    warning_deadline = now + timedelta(hours=2)

    # Overdue tickets
    overdue = db.query(SupportTicket).filter(
        SupportTicket.due_at.isnot(None),
        SupportTicket.due_at < now,
        SupportTicket.status.notin_(["resolved", "closed"]),
    ).order_by(SupportTicket.due_at.asc()).all()

    # Warning tickets (approaching deadline)
    warning = db.query(SupportTicket).filter(
        SupportTicket.due_at.isnot(None),
        SupportTicket.due_at >= now,
        SupportTicket.due_at <= warning_deadline,
        SupportTicket.status.notin_(["resolved", "closed"]),
    ).order_by(SupportTicket.due_at.asc()).all()

    def _serialize(t):
        time_left = (t.due_at - now).total_seconds() if t.due_at else 0
        return {
            "id": t.id,
            "ticket_number": t.ticket_number,
            "subject": t.subject,
            "priority": t.priority,
            "status": t.status,
            "assigned_to": t.assigned_to,
            "department": t.department,
            "user_email": t.user_email,
            "created_at": t.created_at.isoformat() if t.created_at else None,
            "due_at": t.due_at.isoformat() if t.due_at else None,
            "time_left_seconds": time_left,
            "time_left_human": _humanize_seconds(time_left),
            "escalated": t.escalated or False,
        }

    return {
        "overdue_count": len(overdue),
        "warning_count": len(warning),
        "overdue": [_serialize(t) for t in overdue],
        "warning": [_serialize(t) for t in warning],
    }


def _humanize_seconds(seconds: float) -> str:
    """Convert seconds to human-readable time string."""
    if seconds <= 0:
        abs_s = abs(seconds)
        if abs_s < 3600:
            return f"{int(abs_s // 60)}m overdue"
        elif abs_s < 86400:
            return f"{int(abs_s // 3600)}h {int((abs_s % 3600) // 60)}m overdue"
        else:
            return f"{int(abs_s // 86400)}d {int((abs_s % 86400) // 3600)}h overdue"
    else:
        if seconds < 3600:
            return f"{int(seconds // 60)}m left"
        elif seconds < 86400:
            return f"{int(seconds // 3600)}h {int((seconds % 3600) // 60)}m left"
        else:
            return f"{int(seconds // 86400)}d {int((seconds % 86400) // 3600)}h left"


@app.get("/api/tickets/{ticket_id}")
async def get_ticket(ticket_id: int, db: Session = Depends(get_db), _auth: dict = Depends(require_admin_or_staff_admin)):
    """Get a single ticket with its messages."""
    ticket = db.query(SupportTicket).filter(SupportTicket.id == ticket_id).first()
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")

    return {
        "id": ticket.id,
        "ticket_number": ticket.ticket_number,
        "user_email": ticket.user_email,
        "user_name": ticket.user_name,
        "user_id": ticket.user_id,
        "category": ticket.category,
        "subject": ticket.subject,
        "description": ticket.description,
        "priority": ticket.priority,
        "status": ticket.status,
        "department": ticket.department,
        "assigned_to": ticket.assigned_to,
        "assigned_staff_id": ticket.assigned_staff_id,
        "source": ticket.source,
        "resolution_notes": ticket.resolution_notes,
        "created_at": ticket.created_at.isoformat() if ticket.created_at else None,
        "updated_at": ticket.updated_at.isoformat() if ticket.updated_at else None,
        "resolved_at": ticket.resolved_at.isoformat() if ticket.resolved_at else None,
        "due_at": ticket.due_at.isoformat() if ticket.due_at else None,
        "escalated": ticket.escalated or False,
        "is_overdue": (ticket.due_at is not None and _utcnow() > ticket.due_at and ticket.status not in ("resolved", "closed")),
        "sla_hours": TICKET_SLA_HOURS.get(ticket.priority, 24),
        "messages": [
            {
                "id": m.id,
                "sender_type": m.sender_type,
                "sender_name": m.sender_name,
                "message": m.message,
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in ticket.messages
        ],
    }


@app.put("/api/tickets/{ticket_id}")
async def update_ticket(ticket_id: int, req: UpdateTicketRequest, db: Session = Depends(get_db), _auth: dict = Depends(require_admin_or_staff_admin)):
    """Update a ticket (status, priority, assignment, etc.)."""
    ticket = db.query(SupportTicket).filter(SupportTicket.id == ticket_id).first()
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")

    old_status = ticket.status
    if req.status is not None:
        ticket.status = req.status
        if req.status in ("resolved", "closed") and not ticket.resolved_at:
            ticket.resolved_at = _utcnow()
    if req.priority is not None:
        ticket.priority = req.priority
        # Recalculate SLA deadline based on new priority
        sla_hours = TICKET_SLA_HOURS.get(req.priority, 24)
        ticket.due_at = ticket.created_at + timedelta(hours=sla_hours) if ticket.created_at else _utcnow() + timedelta(hours=sla_hours)
    if req.assigned_staff_id is not None:
        staff = db.query(SupportStaff).filter(SupportStaff.id == req.assigned_staff_id).first()
        if staff:
            ticket.assigned_staff_id = staff.id
            ticket.assigned_to = staff.name
    elif req.assigned_to is not None:
        ticket.assigned_to = req.assigned_to
    if req.resolution_notes is not None:
        ticket.resolution_notes = req.resolution_notes

    ticket.updated_at = _utcnow()
    db.commit()

    # Email user on status change
    if req.status and req.status != old_status:
        try:
            await send_ticket_update(ticket.user_email, ticket.ticket_number, ticket.subject, req.status)
        except Exception as e:
            logger.warning(f"Failed to send ticket update email: {e}")

    return {"success": True, "message": "Ticket updated"}


@app.post("/api/tickets/{ticket_id}/messages")
async def add_ticket_message(ticket_id: int, req: TicketMessageRequest, db: Session = Depends(get_db), _auth: dict = Depends(require_admin_or_staff_admin)):
    """Add a message to a ticket thread."""
    ticket = db.query(SupportTicket).filter(SupportTicket.id == ticket_id).first()
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")

    msg = TicketMessage(
        ticket_id=ticket_id,
        sender_type=req.sender_type,
        sender_name=req.sender_name,
        message=req.message,
    )
    db.add(msg)

    # If admin replies for the first time, record first response time
    if req.sender_type == "admin" and not ticket.first_response_at:
        ticket.first_response_at = _utcnow()
    if req.sender_type == "admin" and ticket.status == "open":
        ticket.status = "in_progress"

    ticket.updated_at = _utcnow()
    db.commit()

    # Notify user by email when admin replies
    if req.sender_type == "admin":
        try:
            await send_ticket_update(
                ticket.user_email,
                ticket.ticket_number,
                ticket.subject,
                "admin_reply",
            )
        except Exception as e:
            logger.warning(f"Failed to send admin reply notification: {e}")

    return {"success": True, "message_id": msg.id}


# ============================================================
#  STAFF MANAGEMENT APIs
# ============================================================

class CreateStaffRequest(BaseModel):
    name: str
    email: str
    password: str
    department: str
    role: str = "staff"
    max_tickets: int = 10


class UpdateStaffRequest(BaseModel):
    name: Optional[str] = None
    department: Optional[str] = None
    role: Optional[str] = None
    is_active: Optional[bool] = None
    max_tickets: Optional[int] = None
    new_password: Optional[str] = None


class StaffLoginRequest(BaseModel):
    email: str
    password: str


@app.post("/api/staff/login")
async def staff_login(req: StaffLoginRequest, request: Request, db: Session = Depends(get_db)):
    """Staff login — accepts SupportStaff accounts OR admin User accounts (is_admin=True)."""
    _enforce_rate_limit(request, "staff-login", max_requests=12, window_seconds=300)
    email = _normalize_and_validate_email(req.email)

    # 1. Try SupportStaff table first
    staff = db.query(SupportStaff).filter(SupportStaff.email == email).first()
    if staff and staff.check_password(req.password):
        if not staff.is_active:
            raise HTTPException(status_code=403, detail="Account disabled")
    else:
        # 2. Fallback: check User table for is_admin=True (unified admin login)
        admin_user = db.query(User).filter(User.email == email, User.is_admin == True).first()
        if not admin_user or not admin_user.verify_password(req.password):
            raise HTTPException(status_code=401, detail="Invalid credentials")
        if not admin_user.is_active:
            raise HTTPException(status_code=403, detail="Account disabled")

        # Auto-create or sync a SupportStaff record for this admin User
        staff = db.query(SupportStaff).filter(SupportStaff.email == email).first()
        if not staff:
            staff = SupportStaff(
                name=admin_user.name or "Admin",
                email=admin_user.email,
                department="Management",
                role="admin",
                is_active=True,
            )
            staff.set_password(req.password)
            db.add(staff)
            db.flush()
        elif not staff.is_active:
            raise HTTPException(status_code=403, detail="Account disabled")

    staff.last_login = _utcnow()

    token = secrets.token_hex(32)
    expires = _utcnow() + timedelta(days=_STAFF_SESSION_TTL_DAYS)
    db.add(StaffSession(staff_id=staff.id, token=token, expires_at=expires))
    db.commit()

    staff_info = {
        "id": staff.id,
        "name": staff.name,
        "email": staff.email,
        "department": staff.department,
        "role": staff.role,
    }
    return {"success": True, "token": token, "staff": staff_info}


@app.post("/api/staff/logout")
async def staff_logout(body: dict, db: Session = Depends(get_db)):
    token = body.get("token")
    if token:
        db.query(StaffSession).filter(StaffSession.token == token).delete()
        db.commit()
    return {"success": True}


@app.get("/api/staff/me")
async def staff_me(token: str, db: Session = Depends(get_db)):
    """Get current staff info from token."""
    session = _get_staff_session_db(token, db)
    if not session:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return {"success": True, "staff": session}


@app.get("/api/staff/my-tickets")
async def staff_my_tickets(
    token: str,
    status: Optional[str] = None,
    priority: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Get tickets visible to the current staff based on their role."""
    session = _get_staff_session_db(token, db)
    if not session:
        raise HTTPException(status_code=401, detail="Not authenticated")

    q = db.query(SupportTicket)

    role = session["role"]
    if role == "manager":
        # manager sees all tickets in their department (view only)
        q = q.filter(SupportTicket.department == session["department"])
    elif role != "admin":
        # staff sees only their own assigned tickets
        q = q.filter(SupportTicket.assigned_staff_id == session["id"])

    if status:
        q = q.filter(SupportTicket.status == status)
    if priority:
        q = q.filter(SupportTicket.priority == priority)

    tickets = q.order_by(desc(SupportTicket.created_at)).limit(100).all()

    return {
        "total": len(tickets),
        "role": role,
        "department": session["department"],
        "tickets": [
            {
                "id": t.id,
                "ticket_number": t.ticket_number,
                "user_email": t.user_email,
                "user_name": t.user_name,
                "category": t.category,
                "subject": t.subject,
                "description": t.description,
                "priority": t.priority,
                "status": t.status,
                "department": t.department,
                "assigned_to": t.assigned_to,
                "assigned_staff_id": t.assigned_staff_id,
                "created_at": t.created_at.isoformat() if t.created_at else None,
                "updated_at": t.updated_at.isoformat() if t.updated_at else None,
                "due_at": t.due_at.isoformat() if t.due_at else None,
                "escalated": t.escalated or False,
                "is_overdue": (t.due_at is not None and _utcnow() > t.due_at and t.status not in ("resolved", "closed")),
                "message_count": len(t.messages),
            }
            for t in tickets
        ],
    }


# ─── Staff CRUD (admin only) ───

@app.post("/api/staff")
async def create_staff(req: CreateStaffRequest, db: Session = Depends(get_db), _auth: dict = Depends(require_admin_or_staff_admin)):
    """Create a new support staff member."""
    if req.department not in DEPARTMENTS:
        raise HTTPException(status_code=400, detail=f"Invalid department. Must be one of: {DEPARTMENTS}")
    if req.role not in STAFF_ROLES:
        raise HTTPException(status_code=400, detail=f"Invalid role. Must be one of: {STAFF_ROLES}")

    existing = db.query(SupportStaff).filter(SupportStaff.email == req.email).first()
    if existing:
        raise HTTPException(status_code=400, detail="Email already registered as staff")

    staff = SupportStaff(
        name=req.name,
        email=req.email,
        department=req.department,
        role=req.role,
        max_tickets=req.max_tickets,
    )
    staff.set_password(req.password)
    db.add(staff)
    db.commit()
    db.refresh(staff)

    return {
        "success": True,
        "staff_id": staff.id,
        "message": f"Staff {staff.name} created in {staff.department}",
    }


@app.get("/api/staff")
async def list_staff(
    department: Optional[str] = None,
    role: Optional[str] = None,
    db: Session = Depends(get_db),
    _auth: dict = Depends(require_admin_or_staff_admin),
):
    """List all staff members."""
    q = db.query(SupportStaff)
    if department:
        q = q.filter(SupportStaff.department == department)
    if role:
        q = q.filter(SupportStaff.role == role)

    staff_list = q.order_by(SupportStaff.department, SupportStaff.name).all()

    result = []
    for s in staff_list:
        open_tickets = (
            db.query(SupportTicket)
            .filter(
                SupportTicket.assigned_staff_id == s.id,
                SupportTicket.status.in_(["open", "in_progress"]),
            )
            .count()
        )
        result.append({
            "id": s.id,
            "name": s.name,
            "email": s.email,
            "department": s.department,
            "role": s.role,
            "is_active": s.is_active,
            "max_tickets": s.max_tickets,
            "open_tickets": open_tickets,
            "created_at": s.created_at.isoformat() if s.created_at else None,
            "last_login": s.last_login.isoformat() if s.last_login else None,
        })

    return {"staff": result}


@app.get("/api/staff/{staff_id}")
async def get_staff(staff_id: int, db: Session = Depends(get_db), _auth: dict = Depends(require_admin_or_staff_admin)):
    staff = db.query(SupportStaff).filter(SupportStaff.id == staff_id).first()
    if not staff:
        raise HTTPException(status_code=404, detail="Staff not found")
    return {
        "id": staff.id,
        "name": staff.name,
        "email": staff.email,
        "department": staff.department,
        "role": staff.role,
        "is_active": staff.is_active,
        "max_tickets": staff.max_tickets,
    }


@app.put("/api/staff/{staff_id}")
async def update_staff(staff_id: int, req: UpdateStaffRequest, db: Session = Depends(get_db), _auth: dict = Depends(require_admin_or_staff_admin)):
    staff = db.query(SupportStaff).filter(SupportStaff.id == staff_id).first()
    if not staff:
        raise HTTPException(status_code=404, detail="Staff not found")
    if req.name is not None:
        staff.name = req.name
    if req.department is not None:
        staff.department = req.department
    if req.role is not None:
        staff.role = req.role
    if req.is_active is not None:
        staff.is_active = req.is_active
    if req.max_tickets is not None:
        staff.max_tickets = req.max_tickets
    if req.new_password:
        staff.set_password(req.new_password)
    db.commit()
    return {"success": True, "message": "Staff updated"}


@app.delete("/api/staff/{staff_id}")
async def delete_staff(staff_id: int, db: Session = Depends(get_db), _auth: dict = Depends(require_admin_or_staff_admin)):
    staff = db.query(SupportStaff).filter(SupportStaff.id == staff_id).first()
    if not staff:
        raise HTTPException(status_code=404, detail="Staff not found")
    # Unassign any tickets (clear FK refs before delete to avoid RESTRICT violation)
    db.query(SupportTicket).filter(SupportTicket.assigned_staff_id == staff_id).update(
        {SupportTicket.assigned_staff_id: None, SupportTicket.assigned_to: None},
        synchronize_session=False,
    )
    # Drop any active login sessions (defensive — FK is CASCADE but flush ensures order)
    db.query(StaffSession).filter(StaffSession.staff_id == staff_id).delete(
        synchronize_session=False,
    )
    db.flush()
    db.delete(staff)
    db.commit()
    return {"success": True, "message": "Staff deleted"}


@app.get("/api/departments")
async def list_departments():
    """List all departments and category mapping."""
    return {
        "departments": DEPARTMENTS,
        "category_map": CATEGORY_DEPARTMENT_MAP,
        "roles": STAFF_ROLES,
    }


# ╔════════════════════════════════════════════════════════════════╗
# ║              PAYMENT GATEWAY CONFIGURATION                    ║
# ╚════════════════════════════════════════════════════════════════╝

class GatewayConfigRequest(BaseModel):
    gateway_name: str
    display_name: str
    merchant_id: Optional[str] = ""
    # Deprecated for security hardening: credentials must come from env vars.
    api_key: Optional[str] = ""
    api_secret: Optional[str] = ""
    is_sandbox: bool = True
    sandbox_url: Optional[str] = ""
    production_url: Optional[str] = ""
    callback_url: Optional[str] = ""
    redirect_url: Optional[str] = ""
    supports_fpx: bool = False
    supports_card: bool = False
    supports_ewallet: bool = False
    supports_duitnow: bool = False
    extra_config: Optional[str] = "{}"
    is_active: bool = False
    is_default: bool = False


@app.get("/api/payment/gateways")
async def list_payment_gateways(db: Session = Depends(get_db), _auth: dict = Depends(require_admin_or_staff_admin)):
    """List all configured payment gateways."""
    gateways = db.query(PaymentGatewayConfig).order_by(PaymentGatewayConfig.created_at).all()
    result = []
    for gw in gateways:
        cred_status = _gateway_credential_status(gw)
        result.append({
            "id": gw.id,
            "gateway_name": gw.gateway_name,
            "display_name": gw.display_name,
            "merchant_id": gw.merchant_id or "",
            "api_key": cred_status["api_key"],
            "api_secret": cred_status["api_secret"],
            "credential_source": cred_status["credential_source"],
            "api_key_env": cred_status["api_key_env"],
            "api_secret_env": cred_status["api_secret_env"],
            "is_sandbox": gw.is_sandbox,
            "sandbox_url": gw.sandbox_url or "",
            "production_url": gw.production_url or "",
            "callback_url": gw.callback_url or "",
            "redirect_url": gw.redirect_url or "",
            "supports_fpx": gw.supports_fpx,
            "supports_card": gw.supports_card,
            "supports_ewallet": gw.supports_ewallet,
            "supports_duitnow": gw.supports_duitnow,
            "extra_config": gw.extra_config or "{}",
            "is_active": gw.is_active,
            "is_default": gw.is_default,
            "created_at": gw.created_at.isoformat() if gw.created_at else None,
            "updated_at": gw.updated_at.isoformat() if gw.updated_at else None,
        })
    return {"success": True, "gateways": result, "available_providers": list(GATEWAY_REGISTRY.keys())}


@app.post("/api/payment/gateways")
async def create_payment_gateway(req: GatewayConfigRequest, db: Session = Depends(get_db), _auth: dict = Depends(require_admin_or_staff_admin)):
    """Create/configure a new payment gateway."""
    if req.api_key or req.api_secret:
        logger.warning(
            "Gateway '%s' received API credentials in request; ignored by policy. Use env vars instead.",
            req.gateway_name,
        )

    existing = db.query(PaymentGatewayConfig).filter(
        PaymentGatewayConfig.gateway_name == req.gateway_name
    ).first()
    if existing:
        return {"success": False, "message": f"Gateway '{req.gateway_name}' already configured. Use PUT to update."}

    # If setting as default, unset other defaults
    if req.is_default:
        db.query(PaymentGatewayConfig).update({PaymentGatewayConfig.is_default: False})

    gw = PaymentGatewayConfig(
        gateway_name=req.gateway_name,
        display_name=req.display_name,
        merchant_id=req.merchant_id,
        api_key="",
        api_secret="",
        is_sandbox=req.is_sandbox,
        sandbox_url=req.sandbox_url,
        production_url=req.production_url,
        callback_url=req.callback_url,
        redirect_url=req.redirect_url,
        supports_fpx=req.supports_fpx,
        supports_card=req.supports_card,
        supports_ewallet=req.supports_ewallet,
        supports_duitnow=req.supports_duitnow,
        extra_config=req.extra_config,
        is_active=req.is_active,
        is_default=req.is_default,
    )
    db.add(gw)
    db.commit()
    db.refresh(gw)
    audit_log("admin_gateway_create", _auth.get("user_id") or _auth.get("staff_id"), f"Created payment gateway '{req.gateway_name}'")
    logger.info(f"Payment gateway configured: {req.gateway_name}")
    return {"success": True, "message": f"Gateway '{req.display_name}' configured", "id": gw.id}


@app.put("/api/payment/gateways/{gateway_id}")
async def update_payment_gateway(gateway_id: int, req: GatewayConfigRequest, db: Session = Depends(get_db), _auth: dict = Depends(require_admin_or_staff_admin)):
    """Update payment gateway configuration."""
    if req.api_key or req.api_secret:
        logger.warning(
            "Gateway '%s' received API credentials in update request; ignored by policy. Use env vars instead.",
            req.gateway_name,
        )

    gw = db.query(PaymentGatewayConfig).filter(PaymentGatewayConfig.id == gateway_id).first()
    if not gw:
        raise HTTPException(status_code=404, detail="Gateway not found")

    if req.is_default:
        db.query(PaymentGatewayConfig).filter(PaymentGatewayConfig.id != gateway_id).update(
            {PaymentGatewayConfig.is_default: False}
        )

    gw.display_name = req.display_name
    gw.merchant_id = req.merchant_id
    # Purge DB-stored credentials; runtime reads from env vars.
    gw.api_key = ""
    gw.api_secret = ""
    gw.is_sandbox = req.is_sandbox
    gw.sandbox_url = req.sandbox_url
    gw.production_url = req.production_url
    gw.callback_url = req.callback_url
    gw.redirect_url = req.redirect_url
    gw.supports_fpx = req.supports_fpx
    gw.supports_card = req.supports_card
    gw.supports_ewallet = req.supports_ewallet
    gw.supports_duitnow = req.supports_duitnow
    gw.extra_config = req.extra_config
    gw.is_active = req.is_active
    gw.is_default = req.is_default
    
    db.commit()
    audit_log("admin_gateway_update", _auth.get("user_id") or _auth.get("staff_id"), f"Updated payment gateway '{gw.gateway_name}'")
    logger.info(f"Payment gateway updated: {gw.gateway_name}")
    return {"success": True, "message": f"Gateway '{gw.display_name}' updated"}


@app.delete("/api/payment/gateways/{gateway_id}")
async def delete_payment_gateway(gateway_id: int, db: Session = Depends(get_db), _auth: dict = Depends(require_admin_or_staff_admin)):
    """Delete a payment gateway configuration."""
    gw = db.query(PaymentGatewayConfig).filter(PaymentGatewayConfig.id == gateway_id).first()
    if not gw:
        raise HTTPException(status_code=404, detail="Gateway not found")
    gateway_name = gw.gateway_name
    db.delete(gw)
    db.commit()
    audit_log("admin_gateway_delete", _auth.get("user_id") or _auth.get("staff_id"), f"Deleted payment gateway '{gateway_name}'")
    return {"success": True, "message": f"Gateway '{gw.display_name}' deleted"}


# ╔════════════════════════════════════════════════════════════════╗
# ║          PAYMENT METHODS & PROCESSING (App-facing)            ║
# ╚════════════════════════════════════════════════════════════════╝

@app.get("/api/payment/methods")
async def list_payment_methods(db: Session = Depends(get_db)):
    """
    List available payment methods for the mobile app.
    Derives methods from active payment gateways.
    """
    gateways = db.query(PaymentGatewayConfig).filter(
        PaymentGatewayConfig.is_active == True
    ).all()

    methods = []
    method_id = 1

    for gw in gateways:
        if gw.supports_fpx:
            methods.append({
                "id": method_id,
                "type": "fpx",
                "name": "FPX Online Banking",
                "details": f"via {gw.display_name}",
                "gateway": gw.gateway_name,
                "is_default": gw.is_default,
            })
            method_id += 1
        if gw.supports_card:
            methods.append({
                "id": method_id,
                "type": "card",
                "name": "Credit / Debit Card",
                "details": f"via {gw.display_name}",
                "gateway": gw.gateway_name,
                "is_default": False,
            })
            method_id += 1
        if gw.supports_ewallet:
            methods.append({
                "id": method_id,
                "type": "ewallet",
                "name": "E-Wallet",
                "details": f"via {gw.display_name}",
                "gateway": gw.gateway_name,
                "is_default": False,
            })
            method_id += 1
        if gw.supports_duitnow:
            methods.append({
                "id": method_id,
                "type": "duitnow",
                "name": "DuitNow QR",
                "details": f"via {gw.display_name}",
                "gateway": gw.gateway_name,
                "is_default": False,
            })
            method_id += 1

    # Always include manual as a fallback
    methods.append({
        "id": method_id,
        "type": "manual",
        "name": "Manual / Bank Transfer",
        "details": "Admin will verify",
        "gateway": "manual",
        "is_default": len(gateways) == 0,
    })

    return methods


class ProcessPaymentRequest(BaseModel):
    amount: float
    payment_method_id: str
    charger_id: str


@app.post("/api/payment/process")
async def process_payment(
    req: ProcessPaymentRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Process a charging payment. Deducts from the user's wallet balance.
    Called by the app after a charging session to settle payment.
    """
    # Validate amount
    if req.amount <= 0:
        raise HTTPException(status_code=400, detail="Invalid amount")

    # Get user wallet
    wallet = db.query(Wallet).filter(Wallet.user_id == current_user.id).first()
    if not wallet:
        return {"success": False, "message": "Wallet not found"}

    current_balance = Decimal(str(wallet.balance))
    charge_amount = Decimal(str(req.amount))

    if current_balance < charge_amount:
        return {"success": False, "message": "Insufficient balance"}

    # Deduct from wallet
    balance_before = wallet.balance
    wallet.balance = current_balance - charge_amount

    # Record transaction
    wt = WalletTransaction(
        user_id=current_user.id,
        wallet_id=wallet.id,
        transaction_type="charge_payment",
        amount=-float(charge_amount),
        balance_before=float(balance_before),
        balance_after=float(wallet.balance),
        payment_method=req.payment_method_id,
        status="completed",
        description=f"Charging payment for charger {req.charger_id}",
    )
    db.add(wt)
    db.commit()

    logger.info(f"Payment processed: RM{req.amount:.2f} for user {current_user.id} on charger {req.charger_id}")
    return {
        "success": True,
        "message": f"Payment of RM{req.amount:.2f} processed",
        "new_balance": float(wallet.balance),
    }


# ╔════════════════════════════════════════════════════════════════╗
# ║              PAYMENT TRANSACTIONS (Top-Up Flow)               ║
# ╚════════════════════════════════════════════════════════════════╝

class TopUpRequest(BaseModel):
    user_id: int
    amount: float
    payment_method: Optional[str] = None  # fpx, card, tng, grabpay, duitnow
    gateway_name: Optional[str] = None  # specific gateway, or use default


@app.post("/api/payment/topup")
async def create_topup(
    req: TopUpRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Create a top-up payment request (authenticated).
    Returns a payment URL for the user to complete payment.
    """
    verify_resource_owner(current_user, req.user_id)
    client_ip = get_client_ip(request)

    # Validate user
    user = db.query(User).filter(User.id == req.user_id).first()
    if not user:
        return {"success": False, "message": "User not found"}

    # Validate amount with financial safeguards
    dec_amount = validate_topup_amount(req.amount)

    # Get gateway config
    if req.gateway_name:
        gw_config = db.query(PaymentGatewayConfig).filter(
            PaymentGatewayConfig.gateway_name == req.gateway_name,
            PaymentGatewayConfig.is_active == True,
        ).first()
    else:
        gw_config = db.query(PaymentGatewayConfig).filter(
            PaymentGatewayConfig.is_default == True,
            PaymentGatewayConfig.is_active == True,
        ).first()

    if not gw_config:
        # Fallback to manual
        gw_config_dict = {"gateway_name": "manual"}
    else:
        gw_config_dict = _resolve_gateway_runtime_config(gw_config)

    # Generate transaction reference
    txn_ref = generate_transaction_ref()

    # Create transaction record
    txn = PaymentTransaction(
        transaction_ref=txn_ref,
        user_id=user.id,
        user_email=user.email,
        amount=req.amount,
        currency="MYR",
        payment_method=req.payment_method,
        gateway_name=gw_config_dict["gateway_name"],
        status="pending",
        purpose="topup",
        expired_at=_utcnow() + timedelta(hours=1),
    )
    db.add(txn)
    db.commit()
    db.refresh(txn)

    # Call gateway to create payment
    gateway = get_gateway(gw_config_dict)
    result = await gateway.create_payment(
        transaction_ref=txn_ref,
        amount=req.amount,
        currency="MYR",
        description=f"PlagSini EV Top-Up RM{req.amount:.2f}",
        customer_email=user.email,
        customer_name=user.name or "Customer",
        payment_method=req.payment_method,
    )

    # Update transaction with gateway response
    txn.gateway_transaction_id = result.get("gateway_transaction_id")
    txn.gateway_reference = result.get("gateway_reference")
    txn.payment_url = result.get("payment_url")
    txn.gateway_response = json.dumps(result.get("raw_response", {}))

    # TNG OrderCode returns qr_code for user to scan — include in response
    qr_code = result.get("qr_code") if result.get("success") else None

    if gw_config_dict["gateway_name"] == "manual":
        # Manual gateway — admin will verify and approve
        txn.status = "pending_approval"
    elif result.get("success"):
        txn.status = "processing"
    else:
        txn.status = "failed"
        txn.gateway_status = "creation_failed"

    db.commit()

    return {
        "success": result.get("success", False) or gw_config_dict["gateway_name"] == "manual",
        "transaction_ref": txn_ref,
        "payment_url": result.get("payment_url"),
        "qr_code": qr_code,
        "gateway": gw_config_dict["gateway_name"],
        "amount": req.amount,
        "status": txn.status,
        "message": result.get("message", "Payment created"),
    }


# ─────────────────────────────────────────────────────────────────────────────
# QUICK-PAY (guest QR-scan flow — no login required)
# ─────────────────────────────────────────────────────────────────────────────
class QuickPayRequest(BaseModel):
    charger_id: str
    connector_id: int = 1
    amount: float  # MYR
    email: str
    gateway_name: Optional[str] = "tng"
    # Optional per-request merchant overrides — used by terminal kiosk flow
    # to pass the terminal's shop_name/brand/MCC/address into TNG extendInfo
    # without touching the global PaymentGatewayConfig row.
    merchant_info: Optional[dict] = None


@app.post("/api/charging/quick-pay")
async def quick_pay(
    req: QuickPayRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Guest pay-and-start endpoint (no auth).

    Flow:
      1. User scans QR at physical charger → /pay?charger=X&connector=Y page
      2. Page collects amount + email, POSTs here
      3. We validate charger is online & available
      4. Create PaymentTransaction (purpose="charge_payment", charger_id set)
      5. Call gateway create_payment → return TNG QR / payment URL to page
      6. Page displays QR; user pays in TNG eWallet
      7. TNG → /api/payment/callback/tng → we trigger OCPP RemoteStartTransaction
      8. Email invoice on charging completion
    """
    client_ip = get_client_ip(request)

    # Basic validation
    if req.amount < 1.0 or req.amount > 500.0:
        raise HTTPException(status_code=400, detail="Amount must be between RM 1 and RM 500")
    if "@" not in req.email or len(req.email) > 255:
        raise HTTPException(status_code=400, detail="Invalid email address")

    # Validate charger
    charger = db.query(Charger).filter(Charger.charge_point_id == req.charger_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail=f"Charger {req.charger_id} not found")
    # Refuse before taking money, not after. A sticker can be scanned the
    # moment it is glued on, which is often before anyone has assigned the
    # charger to a fleet. Taking a payment for a charger with no tenant
    # means a refund and a driver standing at a charger that will not start.
    if not tenant_is_assigned(charger):
        logger.warning(
            "quick_pay refused for %s from %s: no tenant assigned",
            req.charger_id, client_ip)
        raise HTTPException(
            status_code=409,
            detail="This charger is not in service yet. Please use another charger.",
        )
    # Operator-initiated maintenance overrides everything else (DB-level, survives offline)
    if charger.maintenance_mode:
        reason = (charger.maintenance_reason or "Under maintenance").strip()
        raise HTTPException(
            status_code=503,
            detail=f"Charger temporarily unavailable: {reason}",
        )
    if charger.status != "online":
        raise HTTPException(status_code=409, detail=f"Charger is offline (status: {charger.status})")
    # Live websocket check — DB status may lag behind actual connection state.
    # Critical for TNG flow: don't accept a real payment if we can't actually
    # talk to the charger to fire RemoteStart afterwards.
    if get_active_charge_point(req.charger_id) is None:
        raise HTTPException(
            status_code=409,
            detail=f"Charger {req.charger_id} has no active OCPP connection — payment refused to avoid stuck transaction",
        )
    if charger.availability not in ("available", "preparing"):
        raise HTTPException(status_code=409, detail=f"Charger not available (state: {charger.availability})")

    # Get gateway config
    gw_config = db.query(PaymentGatewayConfig).filter(
        PaymentGatewayConfig.gateway_name == req.gateway_name,
        PaymentGatewayConfig.is_active == True,
    ).first()
    if not gw_config:
        raise HTTPException(status_code=503, detail=f"Gateway {req.gateway_name} not configured/active")

    runtime_cfg = _resolve_gateway_runtime_config(gw_config)
    gw_config_dict = {
        "gateway_name": gw_config.gateway_name,
        "merchant_id": runtime_cfg.get("merchant_id"),
        "api_key": runtime_cfg.get("api_key"),
        "api_secret": runtime_cfg.get("api_secret"),
        "extra_config": gw_config.extra_config,
        "is_sandbox": runtime_cfg.get("is_sandbox", True),
    }

    # Create txn record
    txn_ref = generate_transaction_ref()
    guest_user_id = _get_or_create_guest_user(db)
    txn = PaymentTransaction(
        transaction_ref=txn_ref,
        user_id=guest_user_id,  # guest — no user account
        user_email=req.email,
        amount=req.amount,
        currency="MYR",
        payment_method=req.gateway_name,
        gateway_name=req.gateway_name,
        status="pending",
        purpose="charge_payment",
        charger_id=req.charger_id,
        connector_id=req.connector_id,
        customer_email=req.email,
        ip_address=client_ip,
        expired_at=_utcnow() + timedelta(minutes=15),
    )
    db.add(txn)
    db.commit()
    db.refresh(txn)

    # Call gateway
    gateway = get_gateway(gw_config_dict)
    # Inject per-request merchant overrides (used by terminal kiosk flow so the
    # terminal's shop/brand/address fields land in TNG extendInfo).
    if req.merchant_info and hasattr(gateway, "extra_config"):
        gateway.extra_config = {**(gateway.extra_config or {}), "merchant_info": req.merchant_info}
    result = await gateway.create_payment(
        transaction_ref=txn_ref,
        amount=req.amount,
        currency="MYR",
        description=f"PlagSini EV Charging — {req.charger_id} (RM {req.amount:.2f})",
        customer_email=req.email,
        customer_name=req.email.split("@")[0],
        payment_method=req.gateway_name,
    )

    txn.gateway_transaction_id = result.get("gateway_transaction_id")
    txn.gateway_reference = result.get("gateway_reference")
    txn.payment_url = result.get("payment_url")
    txn.gateway_response = json.dumps(result.get("raw_response", {}))
    if result.get("success"):
        txn.status = "processing"
    else:
        txn.status = "failed"
        txn.gateway_status = "creation_failed"
    db.commit()

    if not result.get("success"):
        raise HTTPException(
            status_code=502,
            detail=f"Gateway create_payment failed: {result.get('message', 'unknown')}",
        )

    return {
        "success": True,
        "transaction_ref": txn_ref,
        "payment_url": result.get("payment_url"),
        "qr_code": result.get("qr_code"),
        "amount": req.amount,
        "currency": "MYR",
        "gateway": req.gateway_name,
        "expires_in_seconds": 900,
        "status_check_url": f"/api/charging/quick-pay/status/{txn_ref}",
    }


@app.get("/api/charging/quick-pay/status/{transaction_ref}")
async def quick_pay_status(transaction_ref: str, db: Session = Depends(get_db)):
    """Polled by mini-pay webpage to check if payment confirmed & charging started."""
    txn = db.query(PaymentTransaction).filter(
        PaymentTransaction.transaction_ref == transaction_ref
    ).first()
    if not txn:
        raise HTTPException(status_code=404, detail="Transaction not found")
    return {
        "transaction_ref": txn.transaction_ref,
        "status": txn.status,
        "gateway_status": txn.gateway_status,
        "amount": float(txn.amount),
        "charger_id": txn.charger_id,
        "connector_id": txn.connector_id,
        "paid_at": txn.paid_at.isoformat() if txn.paid_at else None,
    }


@app.post("/api/payment/callback/{gateway_name}")
async def payment_callback(gateway_name: str, request: Request, db: Session = Depends(get_db)):
    """
    Payment gateway callback/webhook handler.
    Each gateway posts here when payment is completed.
    """
    logger.info("Payment callback received from %s", gateway_name)

    # Manual top-ups are approved via admin endpoint only, never by public callback.
    if gateway_name == "manual":
        raise HTTPException(status_code=403, detail="Manual gateway callbacks are not allowed")

    # TNG uses RSA signature in payload — skip X-Callback-Secret, verify in verify_callback
    if gateway_name.lower() != "tng":
        _require_callback_secret(request, gateway_name)
    payload = await _extract_callback_payload(request)
    if not payload:
        raise HTTPException(status_code=400, detail="Empty or unsupported callback payload")
    headers = _request_headers_to_dict(request)

    # Get gateway config
    gw_config = db.query(PaymentGatewayConfig).filter(
        PaymentGatewayConfig.gateway_name == gateway_name
    ).first()

    if not gw_config:
        logger.error(f"Unknown gateway callback: {gateway_name}")
        raise HTTPException(status_code=400, detail="Unknown gateway")

    runtime_cfg = _resolve_gateway_runtime_config(gw_config)
    gw_config_dict = {
        "gateway_name": gw_config.gateway_name,
        "api_key": runtime_cfg.get("api_key"),
        "api_secret": runtime_cfg.get("api_secret"),
        "extra_config": gw_config.extra_config,
    }

    # Verify callback
    gateway = get_gateway(gw_config_dict)
    verification = gateway.verify_callback(payload, headers=headers)

    if not verification.get("valid"):
        logger.warning(f"Invalid callback from {gateway_name}: {verification.get('message')}")
        raise HTTPException(status_code=400, detail="Invalid callback")

    # Find transaction
    txn_ref = verification.get("transaction_ref", "")
    txn = (
        db.query(PaymentTransaction)
        .filter(PaymentTransaction.transaction_ref == txn_ref)
        .with_for_update()
        .first()
    )

    if not txn:
        # Try by gateway transaction ID
        gw_txn_id = verification.get("gateway_transaction_id", "")
        txn = (
            db.query(PaymentTransaction)
            .filter(PaymentTransaction.gateway_transaction_id == gw_txn_id)
            .with_for_update()
            .first()
        )

    if not txn:
        logger.error(f"Transaction not found for callback: {txn_ref}")
        raise HTTPException(status_code=404, detail="Transaction not found")

    # Already processed or already credited?
    if is_callback_already_processed(txn):
        audit_log(
            "payment_callback_replay",
            txn.user_id,
            f"Replay callback ignored for {txn.transaction_ref} ({gateway_name})",
            amount=float(txn.amount or 0),
        )
        # TNG needs a signed SPI ACK or it will retry forever. Even on replay,
        # respond with success so it stops re-sending.
        if gateway_name.lower() == "tng":
            req_head = verification.get("_tng_request_head") or {}
            priv = (gw_config.extra_config or {}).get("merchant_private_key") or os.getenv("PAYMENT_TNG_PRIVATE_KEY", "")
            return build_tng_spi_ack(req_head, priv, success=True)
        return {"success": True, "message": "Already processed"}

    # Update transaction
    callback_status = verification.get("status", "failed")
    txn.gateway_status = callback_status
    txn.gateway_response = json.dumps(verification.get("raw_response", {}))
    txn.payment_method = verification.get("payment_method") or txn.payment_method

    if callback_status == "success":
        txn.status = "success"
        txn.paid_at = _utcnow()

        # Branch on purpose: top-up credits wallet, charge_payment triggers OCPP RemoteStart
        if txn.purpose == "charge_payment" and txn.charger_id:
            logger.info(
                f"✅ Charge payment success {txn.transaction_ref} — triggering "
                f"RemoteStart on {txn.charger_id}/connector {txn.connector_id}"
            )
            try:
                await _trigger_remote_start_after_payment(db, txn)
            except Exception as e:  # never block callback ack on OCPP failure
                logger.error(
                    f"RemoteStart trigger failed for {txn.transaction_ref}: {e}",
                    exc_info=True,
                )
                txn.gateway_status = f"paid_but_remote_start_failed: {e}"

            # Send receipt + "charger starting" email (non-blocking on failure)
            recipient = txn.customer_email or txn.user_email
            if recipient:
                try:
                    await send_charging_receipt(
                        to_email=recipient,
                        transaction_ref=txn.transaction_ref,
                        amount=float(txn.amount or 0),
                        charger_id=txn.charger_id or "—",
                        connector_id=int(txn.connector_id or 1),
                        paid_at_str=(txn.paid_at.strftime("%Y-%m-%d %H:%M:%S UTC") if txn.paid_at else "—"),
                        gateway=(txn.gateway_name or "TNG").upper(),
                    )
                except Exception as e:
                    logger.error(f"Receipt email failed for {txn.transaction_ref}: {e}")
        else:
            # Credit user's wallet (legacy top-up flow)
            _credit_wallet(db, txn)
        logger.info(f"✅ Payment success: {txn.transaction_ref} RM{txn.amount}")
    else:
        txn.status = "failed"
        logger.warning(f"❌ Payment failed: {txn.transaction_ref}")

    audit_log(
        "payment_callback_processed",
        txn.user_id,
        f"Callback processed for {txn.transaction_ref}: status={txn.status}, gateway={gateway_name}",
        amount=float(txn.amount or 0),
    )
    db.commit()
    if gateway_name.lower() == "tng":
        # TNG SPI requires a signed response in their schema. Without it,
        # TNG retries the notification per their idempotence rules until
        # we either ACK or give up after N attempts.
        req_head = verification.get("_tng_request_head") or {}
        priv = (gw_config.extra_config or {}).get("merchant_private_key") or os.getenv("PAYMENT_TNG_PRIVATE_KEY", "")
        return build_tng_spi_ack(req_head, priv, success=(txn.status == "success"))
    return {"success": True, "status": txn.status}


def _credit_wallet(db: Session, txn: PaymentTransaction):
    """Credit user's wallet after successful payment (uses Decimal)."""
    if txn.wallet_transaction_id:
        return

    existing_wt = (
        db.query(WalletTransaction)
        .filter(
            WalletTransaction.gateway_reference == txn.transaction_ref,
            WalletTransaction.transaction_type == "topup",
            WalletTransaction.status == "completed",
        )
        .first()
    )
    if existing_wt:
        txn.wallet_transaction_id = existing_wt.id
        return

    try:
        wallet = get_wallet_with_lock(db, txn.user_id)
    except HTTPException:
        wallet = None
    if not wallet:
        wallet = Wallet(user_id=txn.user_id, balance=Decimal("0.00"), points=0)
        db.add(wallet)
        db.flush()

    balance_before = wallet.balance
    points_before = wallet.points

    # Credit balance (Decimal safe)
    txn_amount = Decimal(str(txn.amount))
    wallet.balance = Decimal(str(wallet.balance)) + txn_amount

    # Bonus points: 10 points per RM1 + bonus for RM50+
    points_earned = int(txn_amount) * 10
    if txn_amount >= 50:
        points_earned += 50  # Bonus

    wallet.points += points_earned

    # Create wallet transaction
    wt = WalletTransaction(
        user_id=txn.user_id,
        wallet_id=wallet.id,
        transaction_type="topup",
        amount=txn_amount,
        balance_before=balance_before,
        balance_after=wallet.balance,
        points_amount=points_earned,
        points_before=points_before,
        points_after=wallet.points,
        payment_method=txn.payment_method or txn.gateway_name,
        payment_gateway=txn.gateway_name,
        gateway_reference=txn.transaction_ref,
        status="completed",
        description=f"Top-up via {txn.gateway_name.upper()} ({txn.payment_method or 'N/A'})",
    )
    db.add(wt)
    db.flush()

    txn.wallet_transaction_id = wt.id
    audit_log("payment_credited", txn.user_id, f"Credited RM{txn_amount} via {txn.gateway_name}", amount=float(txn_amount))


def _energy_budget_for_txn(txn: PaymentTransaction) -> float:
    """Look up the customer's picked energy budget for a paid txn. With the
    deposit/refund flow, txn.amount is the DEPOSIT (e.g. RM 150), NOT the
    energy budget — that's stashed as JSON metadata on gateway_response.
    Falls back to txn.amount for the legacy single-amount flow."""
    raw = txn.gateway_response or ""
    if raw:
        try:
            meta = json.loads(raw)
            v = meta.get("_meta", {}).get("energy_budget_rm")
            if v is not None:
                return float(v)
        except Exception:
            pass
    return float(txn.amount or 0)


async def _trigger_remote_start_after_payment(db: Session, txn: PaymentTransaction):
    """
    Quick-pay flow: after payment success, fire OCPP RemoteStartTransaction
    on the linked charger and create a pending ChargingSession that on_start_transaction
    will later upgrade with the real transaction_id.

    Raises on hard failures so the caller can record `paid_but_remote_start_failed`
    on the payment row (and we'll have to refund / retry manually). Soft cases
    (timeout, charger-will-start-locally) are logged but treated as success.
    """
    if not txn.charger_id:
        raise RuntimeError("payment has no charger_id linkage")

    connector_id = int(txn.connector_id or 1)

    # 1) Look up the charger row
    charger = (
        db.query(Charger)
        .filter(Charger.charge_point_id == txn.charger_id)
        .first()
    )
    if not charger:
        raise RuntimeError(f"charger {txn.charger_id} not found in DB")

    # 2) Get the live OCPP websocket connection
    cp = get_active_charge_point(txn.charger_id)
    if not cp:
        raise RuntimeError(
            f"charger {txn.charger_id} not connected to OCPP server"
        )

    # 3) id_tag — RFID-like identifier OCPP uses to attribute the transaction.
    #    Must be a tag the charger will recognise. Some firmwares (e.g.
    #    Gresgying DC3001) keep a LocalAuthList and reject any RemoteStart
    #    whose idTag isn't already cached — that wipes out dynamic per-txn
    #    tags like "PAY42". We use the same DASHBOARD_USER tag the manual
    #    Start button uses (known to be whitelisted everywhere) and rely on
    #    charger_id + paid_at recency to correlate the incoming
    #    StartTransaction back to a PaymentTransaction.
    id_tag = "DASHBOARD_USER"

    logger.info(
        f"[quick-pay] RemoteStartTransaction → {txn.charger_id} "
        f"connector {connector_id} id_tag={id_tag} (txn {txn.transaction_ref})"
    )

    response = await cp.remote_start_transaction(
        connector_id=connector_id,
        id_tag=id_tag,
    )

    status = getattr(response, "status", None) if response else None

    if status == "Rejected":
        raise RuntimeError("charger rejected RemoteStartTransaction")
    if status == "NotSupported":
        raise RuntimeError("charger does not support RemoteStartTransaction")

    # Either Accepted, or no response (charger may still start locally).
    # Create a pending ChargingSession so the live screen / banner can pick it up.
    try:
        # Scoped to the gun that was paid for. Unscoped, a customer paying at
        # gun 2 while gun 1 already has a pending session would have their
        # money attached to gun 1's session — wrong quota, wrong receipt, and
        # gun 2 left with no session of its own.
        existing_pending = (
            db.query(ChargingSession)
            .filter(
                ChargingSession.charger_id == charger.id,
                ChargingSession.connector_id == connector_id,
                ChargingSession.status == "pending",
            )
            .first()
        )
        # Compute kWh quota from the customer's PICKED energy budget (not the
        # full deposit). OCPP server uses this in on_meter_values to auto-stop
        # the moment delivered energy matches what they paid for.
        try:
            tariff = float(charger.tariff_per_kwh or Decimal("0.10"))
            budget_amount = _energy_budget_for_txn(txn)
            # No cap when partner didn't supply an amount (budget_amount == 0) —
            # session runs open-ended until they explicitly call /stop.
            kwh_limit = round(budget_amount / tariff, 4) if (budget_amount > 0 and tariff > 0) else None
        except Exception:
            kwh_limit = None
        hold_amount = float(txn.amount or 0)

        if not existing_pending:
            session = ChargingSession(
                charger_id=charger.id,
                connector_id=connector_id,
                transaction_id=0,  # placeholder, replaced below
                start_time=datetime.now(MYT).replace(tzinfo=None),
                status="pending",
                user_id=0,  # guest pay — not tied to an account
                energy_kwh_limit=kwh_limit,
                energy_budget_rm=Decimal(str(budget_amount)) if 'budget_amount' in locals() else None,
                hold_amount_rm=Decimal(str(hold_amount)),
                auto_stopped=False,
            )
            db.add(session)
            db.flush()
            session.transaction_id = -session.id  # unique negative placeholder
        else:
            # Refresh quota in case user re-paid
            existing_pending.energy_kwh_limit = kwh_limit
            if 'budget_amount' in locals() and budget_amount:
                existing_pending.energy_budget_rm = Decimal(str(budget_amount))
            existing_pending.hold_amount_rm = Decimal(str(hold_amount))
            existing_pending.auto_stopped = False

        charger.availability = "charging"
        # Stash id_tag on the payment row's gateway_status for traceability
        txn.gateway_status = f"paid_remote_start_{(status or 'sent').lower()}"
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(
            f"[quick-pay] failed to create pending session for {txn.transaction_ref}: {e}",
            exc_info=True,
        )
        # Don't re-raise — RemoteStart already accepted; session row is best-effort.

    if status == "Accepted":
        logger.info(
            f"[quick-pay] ✅ RemoteStart Accepted for {txn.charger_id} (txn {txn.transaction_ref})"
        )
    else:
        logger.warning(
            f"[quick-pay] ⚠️ no RemoteStart response from {txn.charger_id} — "
            f"charger may start locally (txn {txn.transaction_ref})"
        )


@app.post("/api/payment/approve/{transaction_ref}")
async def approve_manual_payment(
    transaction_ref: str,
    _auth: dict = Depends(require_admin_or_staff_admin),
    db: Session = Depends(get_db),
):
    """Admin approves a manual/bank transfer top-up."""
    txn = db.query(PaymentTransaction).filter(
        PaymentTransaction.transaction_ref == transaction_ref
    ).first()
    if not txn:
        raise HTTPException(status_code=404, detail="Transaction not found")
    if txn.status == "success":
        return {"success": False, "message": "Already approved"}
    if txn.gateway_name != "manual":
        return {"success": False, "message": "Only manual payments can be approved"}

    txn.status = "success"
    txn.paid_at = _utcnow()
    txn.gateway_status = "admin_approved"

    _credit_wallet(db, txn)
    db.commit()
    audit_log("admin_manual_payment_approve", _auth.get("user_id") or _auth.get("staff_id"), f"Approved manual payment {txn.transaction_ref}", amount=float(txn.amount or 0))

    logger.info(f"✅ Manual payment approved: {txn.transaction_ref} RM{txn.amount} for user {txn.user_id}")
    return {"success": True, "message": f"Payment approved. RM{txn.amount:.2f} credited to user."}


@app.get("/api/payment/transactions")
async def list_payment_transactions(
    user_id: Optional[int] = None,
    status: Optional[str] = None,
    limit: int = 50,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List payment transactions (authenticated — user sees own, admin sees all)."""
    # Non-admin users can only see their own transactions
    if not current_user.is_admin:
        user_id = current_user.id
    q = db.query(PaymentTransaction).order_by(PaymentTransaction.created_at.desc())
    if user_id:
        q = q.filter(PaymentTransaction.user_id == user_id)
    if status:
        q = q.filter(PaymentTransaction.status == status)
    txns = q.limit(limit).all()

    result = []
    for t in txns:
        result.append({
            "id": t.id,
            "transaction_ref": t.transaction_ref,
            "user_id": t.user_id,
            "user_email": t.user_email,
            "amount": float(t.amount) if t.amount else 0.0,
            "currency": t.currency,
            "payment_method": t.payment_method,
            "gateway_name": t.gateway_name,
            "status": t.status,
            "purpose": t.purpose,
            "payment_url": t.payment_url,
            "created_at": t.created_at.isoformat() if t.created_at else None,
            "paid_at": t.paid_at.isoformat() if t.paid_at else None,
        })
    return {"success": True, "transactions": result}


@app.get("/api/payment/transactions/{transaction_ref}")
async def get_payment_transaction(
    transaction_ref: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get details of a specific payment transaction (authenticated, owner or admin)."""
    txn = db.query(PaymentTransaction).filter(
        PaymentTransaction.transaction_ref == transaction_ref
    ).first()
    if not txn:
        raise HTTPException(status_code=404, detail="Transaction not found")
    # Non-admin can only see own transactions
    verify_resource_owner(current_user, txn.user_id)

    return {
        "success": True,
        "transaction": {
            "transaction_ref": txn.transaction_ref,
            "user_id": txn.user_id,
            "user_email": txn.user_email,
            "amount": float(txn.amount) if txn.amount else 0.0,
            "currency": txn.currency,
            "payment_method": txn.payment_method,
            "gateway_name": txn.gateway_name,
            "gateway_transaction_id": txn.gateway_transaction_id,
            "status": txn.status,
            "purpose": txn.purpose,
            "payment_url": txn.payment_url,
            "created_at": txn.created_at.isoformat() if txn.created_at else None,
            "paid_at": txn.paid_at.isoformat() if txn.paid_at else None,
        },
    }


# ╔════════════════════════════════════════════════════════════════╗
# ║                  ANALYTICS & AI INSIGHTS                      ║
# ╚════════════════════════════════════════════════════════════════╝

@app.get("/analytics")
async def analytics_page():
    """Serve the Analytics & Insights dashboard."""
    file_path = Path("templates/analytics.html")
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Analytics template not found")
    return FileResponse(file_path, media_type="text/html")


def _session_revenue_sql():
    """What a session earned, as SQL: energy at its own rate, plus idle.

    `tariff_per_kwh_at_start` is the rate frozen onto the session when it
    began; it is NULL for anything before 2026-11-12, which falls back to the
    charger's rate today. Callers must join Charger for that fallback to
    resolve.
    """
    return (
        func.coalesce(ChargingSession.energy_consumed, 0)
        * func.coalesce(ChargingSession.tariff_per_kwh_at_start,
                        Charger.tariff_per_kwh, 0)
        + func.coalesce(ChargingSession.idle_fee_amount, 0)
    )


def _tenant_breakdown(db: Session, month_ago: datetime) -> List[dict]:
    """The same figures as the overview, split by fleet.

    Four grouped queries rather than a pass per tenant, and deliberately not
    the per-charger loop this endpoint already does, which costs three
    queries for each of 503 chargers.

    Only what genuinely belongs to a fleet is split. Wallet top-ups and user
    counts are platform-wide: a customer does not belong to a tenant, so
    apportioning their balance across fleets would be an invention.
    """
    chargers = {
        row[0]: row
        for row in db.query(
            Charger.tenant,
            func.count(Charger.id),
            func.coalesce(func.sum(case((Charger.status == "online", 1), else_=0)), 0),
            func.coalesce(func.sum(case((Charger.availability == "faulted", 1), else_=0)), 0),
            func.coalesce(func.sum(case((Charger.is_public.is_(True), 1), else_=0)), 0),
        ).group_by(Charger.tenant).all()
    }

    sessions = {
        row[0]: row
        for row in db.query(
            _session_tenant_sql(),
            func.count(ChargingSession.id),
            func.coalesce(func.sum(ChargingSession.energy_consumed), 0),
            func.coalesce(func.sum(_session_revenue_sql()), 0),
            func.coalesce(func.sum(case((ChargingSession.start_time >= month_ago, 1), else_=0)), 0),
            func.coalesce(func.sum(case((ChargingSession.start_time >= month_ago,
                                         ChargingSession.energy_consumed), else_=0)), 0),
            func.coalesce(func.sum(ChargingSession.idle_fee_amount), 0),
        )
        .join(Charger, Charger.id == ChargingSession.charger_id)
        .group_by(_session_tenant_sql()).all()
    }

    faults = dict(
        db.query(Charger.tenant, func.count(Fault.id))
        .join(Charger, Charger.id == Fault.charger_id)
        .filter(Fault.cleared == False)  # noqa: E712
        .group_by(Charger.tenant).all()
    )

    # The registry gives a label and an order. A charger may carry a tenant
    # key that was never registered, which is deliberate, so fall back to the
    # key itself rather than dropping the row and losing its sessions.
    registry = {t.key: t for t in db.query(Tenant).all()}

    out = []
    for key in set(chargers) | set(sessions):
        c = chargers.get(key)
        s = sessions.get(key)
        t = registry.get(key)
        out.append({
            "key": key,
            "label": (t.label if t else None) or (key or "Unassigned"),
            "badge": t.badge if t else None,
            "registered": t is not None,
            "chargers": {
                "total": int(c[1]) if c else 0,
                "online": int(c[2]) if c else 0,
                "faulted": int(c[3]) if c else 0,
                "published": int(c[4]) if c else 0,
            },
            "sessions": {
                "total": int(s[1]) if s else 0,
                "this_month": int(s[4]) if s else 0,
            },
            "energy": {
                "total_kwh": round(float(s[2]), 2) if s else 0.0,
                "this_month_kwh": round(float(s[5]), 2) if s else 0.0,
            },
            "revenue": {
                "total": round(float(s[3]), 2) if s else 0.0,
                "idle": round(float(s[6]), 2) if s else 0.0,
            },
            "active_faults": int(faults.get(key, 0)),
        })

    order = {k: (registry[k].sort_order if k in registry else 999) for k in registry}
    out.sort(key=lambda r: (order.get(r["key"], 999), -r["revenue"]["total"], r["label"]))
    return out


@app.get("/api/analytics/overview")
async def analytics_overview(
    db: Session = Depends(get_db),
    admin_ctx: dict = Depends(require_admin_or_staff_admin),
):
    """
    Comprehensive analytics overview — aggregates ALL platform data.
    Returns revenue, traffic, charger utilization, user growth, and more.
    """
    now = _utcnow()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_ago = now - timedelta(days=7)
    month_ago = now - timedelta(days=30)
    prev_month_start = now - timedelta(days=60)
    prev_month_end = now - timedelta(days=30)

    # ── REVENUE ──
    total_revenue_all = float(
        db.query(func.coalesce(func.sum(WalletTransaction.amount), 0))
        .filter(WalletTransaction.transaction_type == "topup",
                WalletTransaction.status == "completed")
        .scalar()
    )
    revenue_this_month = float(
        db.query(func.coalesce(func.sum(WalletTransaction.amount), 0))
        .filter(WalletTransaction.transaction_type == "topup",
                WalletTransaction.status == "completed",
                WalletTransaction.created_at >= month_ago)
        .scalar()
    )
    revenue_prev_month = float(
        db.query(func.coalesce(func.sum(WalletTransaction.amount), 0))
        .filter(WalletTransaction.transaction_type == "topup",
                WalletTransaction.status == "completed",
                WalletTransaction.created_at >= prev_month_start,
                WalletTransaction.created_at < prev_month_end)
        .scalar()
    )
    revenue_today = float(
        db.query(func.coalesce(func.sum(WalletTransaction.amount), 0))
        .filter(WalletTransaction.transaction_type == "topup",
                WalletTransaction.status == "completed",
                WalletTransaction.created_at >= today_start)
        .scalar()
    )
    revenue_growth = (
        round(((revenue_this_month - revenue_prev_month) / revenue_prev_month) * 100, 1)
        if revenue_prev_month > 0 else 0.0
    )

    # ── DAILY REVENUE (last 30 days) ──
    daily_revenue = []
    for i in range(30):
        day = now - timedelta(days=29 - i)
        day_start = day.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        amt = float(
            db.query(func.coalesce(func.sum(WalletTransaction.amount), 0))
            .filter(WalletTransaction.transaction_type == "topup",
                    WalletTransaction.status == "completed",
                    WalletTransaction.created_at >= day_start,
                    WalletTransaction.created_at < day_end)
            .scalar()
        )
        daily_revenue.append({"date": day_start.strftime("%Y-%m-%d"), "amount": round(amt, 2)})

    # ── USERS ──
    total_users = db.query(User).count()
    active_users = db.query(User).filter(User.is_active == True).count()
    new_users_this_month = db.query(User).filter(User.created_at >= month_ago).count()
    new_users_prev_month = db.query(User).filter(
        User.created_at >= prev_month_start, User.created_at < prev_month_end
    ).count()
    user_growth = (
        round(((new_users_this_month - new_users_prev_month) / new_users_prev_month) * 100, 1)
        if new_users_prev_month > 0 else 0.0
    )

    # Daily user registrations (last 30 days)
    daily_users = []
    for i in range(30):
        day = now - timedelta(days=29 - i)
        day_start = day.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        cnt = db.query(User).filter(
            User.created_at >= day_start, User.created_at < day_end
        ).count()
        daily_users.append({"date": day_start.strftime("%Y-%m-%d"), "count": cnt})

    # ── CHARGING SESSIONS ──
    total_sessions = db.query(ChargingSession).count()
    sessions_this_month = db.query(ChargingSession).filter(
        ChargingSession.start_time >= month_ago
    ).count()
    sessions_today = db.query(ChargingSession).filter(
        ChargingSession.start_time >= today_start
    ).count()
    active_sessions = db.query(ChargingSession).filter(
        ChargingSession.status == "active"
    ).count()
    completed_sessions = db.query(ChargingSession).filter(
        ChargingSession.status == "completed"
    ).count()

    # Daily sessions (last 30 days)
    daily_sessions = []
    for i in range(30):
        day = now - timedelta(days=29 - i)
        day_start = day.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        cnt = db.query(ChargingSession).filter(
            ChargingSession.start_time >= day_start,
            ChargingSession.start_time < day_end
        ).count()
        daily_sessions.append({"date": day_start.strftime("%Y-%m-%d"), "count": cnt})

    # ── ENERGY ──
    total_energy = float(
        db.query(func.coalesce(func.sum(ChargingSession.energy_consumed), 0)).scalar()
    )
    energy_this_month = float(
        db.query(func.coalesce(func.sum(ChargingSession.energy_consumed), 0))
        .filter(ChargingSession.start_time >= month_ago)
        .scalar()
    )

    # ── CHARGERS ──
    total_chargers = db.query(Charger).count()
    online_chargers = db.query(Charger).filter(Charger.status == "online").count()
    offline_chargers = db.query(Charger).filter(Charger.status == "offline").count()
    faulted_chargers = db.query(Charger).filter(Charger.availability == "faulted").count()

    # Charger utilization: sessions per charger
    charger_stats = []
    chargers = db.query(Charger).all()
    for c in chargers:
        c_sessions = db.query(ChargingSession).filter(
            ChargingSession.charger_id == c.id
        ).count()
        c_energy = float(
            db.query(func.coalesce(func.sum(ChargingSession.energy_consumed), 0))
            .filter(ChargingSession.charger_id == c.id)
            .scalar()
        )
        c_faults = db.query(Fault).filter(
            Fault.charger_id == c.id, Fault.cleared == False
        ).count()
        charger_stats.append({
            "id": c.id,
            "charge_point_id": c.charge_point_id,
            "vendor": c.vendor,
            "status": c.status,
            "availability": c.availability,
            "total_sessions": c_sessions,
            "total_energy_kwh": round(c_energy, 2),
            "active_faults": c_faults,
        })

    # ── WALLET ──
    total_wallet_balance = float(
        db.query(func.coalesce(func.sum(Wallet.balance), 0)).scalar()
    )
    total_topups = db.query(WalletTransaction).filter(
        WalletTransaction.transaction_type == "topup",
        WalletTransaction.status == "completed"
    ).count()

    # Top-up by payment method
    topup_by_method = (
        db.query(
            WalletTransaction.payment_method,
            func.count(WalletTransaction.id),
            func.coalesce(func.sum(WalletTransaction.amount), 0)
        )
        .filter(WalletTransaction.transaction_type == "topup",
                WalletTransaction.status == "completed")
        .group_by(WalletTransaction.payment_method)
        .all()
    )
    payment_methods = [
        {"method": m or "unknown", "count": c, "total": round(float(t), 2)}
        for m, c, t in topup_by_method
    ]

    # ── FAULTS ──
    total_faults = db.query(Fault).count()
    active_faults = db.query(Fault).filter(Fault.cleared == False).count()
    faults_this_month = db.query(Fault).filter(Fault.timestamp >= month_ago).count()

    # Faults by type
    fault_types = (
        db.query(Fault.fault_type, func.count(Fault.id))
        .group_by(Fault.fault_type)
        .all()
    )
    fault_breakdown = [{"type": ft, "count": c} for ft, c in fault_types]

    # ── MAINTENANCE ──
    total_maintenance = db.query(MaintenanceRecord).count()
    total_maintenance_cost = float(
        db.query(func.coalesce(func.sum(MaintenanceRecord.cost), 0)).scalar()
    )
    maintenance_this_month = db.query(MaintenanceRecord).filter(
        MaintenanceRecord.created_at >= month_ago
    ).count()

    # ── SUPPORT TICKETS ──
    total_tickets = db.query(SupportTicket).count()
    open_tickets = db.query(SupportTicket).filter(SupportTicket.status == "open").count()
    resolved_tickets = db.query(SupportTicket).filter(
        SupportTicket.status.in_(["resolved", "closed"])
    ).count()

    tickets_by_category = (
        db.query(SupportTicket.category, func.count(SupportTicket.id))
        .group_by(SupportTicket.category)
        .all()
    )
    ticket_categories = [{"category": cat, "count": cnt} for cat, cnt in tickets_by_category]

    # ── PEAK HOURS (from sessions) ──
    peak_hours = {}
    sessions_with_time = db.query(ChargingSession).filter(
        ChargingSession.start_time.isnot(None)
    ).all()
    for s in sessions_with_time:
        hour = s.start_time.hour
        peak_hours[hour] = peak_hours.get(hour, 0) + 1
    hourly_traffic = [{"hour": h, "sessions": peak_hours.get(h, 0)} for h in range(24)]

    # ── PRICING ──
    pricing = db.query(Pricing).filter(Pricing.is_active == True).first()
    price_per_kwh = float(pricing.price_per_kwh) if pricing else 0.50

    # Charging revenue used to be total_energy * price_per_kwh, and the
    # pricing table has never had a row, so every kWh on the platform was
    # valued at the RM0.50 fallback. DC3001 sells at RM1.40 and the Proton
    # and Perodua fleets at RM0.10, so the figure was wrong in both
    # directions at once, and idle fees were left out altogether. All-time it
    # read RM1,135 against RM3,938 actually billed.
    #
    # _session_revenue_sql values each session at the rate it was sold at,
    # preferring the rate frozen onto the session over the charger's rate
    # today, so a later price change cannot rewrite history. Refunds are not
    # deducted: there are none, and a refund belongs against the month it was
    # issued rather than the month of the session.
    charging_revenue = round(float(
        db.query(func.coalesce(func.sum(_session_revenue_sql()), 0))
        .join(Charger, Charger.id == ChargingSession.charger_id)
        .scalar() or 0
    ), 2)

    # ── PER TENANT ──
    tenants_breakdown = _tenant_breakdown(db, month_ago)

    return {
        "generated_at": now.isoformat(),
        # Per fleet, before the platform-wide figures below. Only chargers,
        # sessions, energy, revenue and faults are split; top-ups and users
        # have no tenant to belong to.
        "tenants": tenants_breakdown,
        "revenue": {
            "total": round(total_revenue_all, 2),
            "this_month": round(revenue_this_month, 2),
            "prev_month": round(revenue_prev_month, 2),
            "today": round(revenue_today, 2),
            "growth_pct": revenue_growth,
            "charging_revenue": charging_revenue,
            "daily": daily_revenue,
        },
        "users": {
            "total": total_users,
            "active": active_users,
            "new_this_month": new_users_this_month,
            "growth_pct": user_growth,
            "daily": daily_users,
        },
        "sessions": {
            "total": total_sessions,
            "this_month": sessions_this_month,
            "today": sessions_today,
            "active": active_sessions,
            "completed": completed_sessions,
            "daily": daily_sessions,
        },
        "energy": {
            "total_kwh": round(total_energy, 2),
            "this_month_kwh": round(energy_this_month, 2),
            "price_per_kwh": price_per_kwh,
        },
        "chargers": {
            "total": total_chargers,
            "online": online_chargers,
            "offline": offline_chargers,
            "faulted": faulted_chargers,
            "details": charger_stats,
        },
        "wallet": {
            "total_balance": round(total_wallet_balance, 2),
            "total_topups": total_topups,
            "payment_methods": payment_methods,
        },
        "faults": {
            "total": total_faults,
            "active": active_faults,
            "this_month": faults_this_month,
            "by_type": fault_breakdown,
        },
        "maintenance": {
            "total": total_maintenance,
            "total_cost": round(total_maintenance_cost, 2),
            "this_month": maintenance_this_month,
        },
        "tickets": {
            "total": total_tickets,
            "open": open_tickets,
            "resolved": resolved_tickets,
            "by_category": ticket_categories,
        },
        "traffic": {
            "peak_hours": hourly_traffic,
        },
        "financials": {
            "gross_revenue": round(total_revenue_all + charging_revenue, 2),
            "maintenance_cost": round(total_maintenance_cost, 2),
            "net_profit": round(total_revenue_all + charging_revenue - total_maintenance_cost, 2),
        },
    }


@app.get("/api/analytics/insights")
async def analytics_insights(
    db: Session = Depends(get_db),
    admin_ctx: dict = Depends(require_admin_or_staff_admin),
):
    """
    AI-powered insights and recommendations engine.
    Analyzes all platform data and generates actionable suggestions.
    """
    now = _utcnow()
    month_ago = now - timedelta(days=30)
    week_ago = now - timedelta(days=7)
    prev_month_start = now - timedelta(days=60)
    prev_month_end = now - timedelta(days=30)

    insights = []  # {"type": "warning|success|info|action", "category": "...", "title": "...", "message": "...", "priority": 1-5}

    # ═══ 1. REVENUE INSIGHTS ═══
    revenue_this_month = float(
        db.query(func.coalesce(func.sum(WalletTransaction.amount), 0))
        .filter(WalletTransaction.transaction_type == "topup",
                WalletTransaction.status == "completed",
                WalletTransaction.created_at >= month_ago)
        .scalar()
    )
    revenue_prev_month = float(
        db.query(func.coalesce(func.sum(WalletTransaction.amount), 0))
        .filter(WalletTransaction.transaction_type == "topup",
                WalletTransaction.status == "completed",
                WalletTransaction.created_at >= prev_month_start,
                WalletTransaction.created_at < prev_month_end)
        .scalar()
    )

    if revenue_prev_month > 0:
        rev_change = ((revenue_this_month - revenue_prev_month) / revenue_prev_month) * 100
        if rev_change > 20:
            insights.append({
                "type": "success", "category": "Revenue", "priority": 2,
                "title": f"Revenue up {rev_change:.0f}% this month!",
                "message": f"Revenue grew from RM {revenue_prev_month:.2f} to RM {revenue_this_month:.2f}. Great momentum — consider expanding charger network to capture more demand."
            })
        elif rev_change < -15:
            insights.append({
                "type": "warning", "category": "Revenue", "priority": 1,
                "title": f"Revenue dropped {abs(rev_change):.0f}% this month",
                "message": f"Revenue fell from RM {revenue_prev_month:.2f} to RM {revenue_this_month:.2f}. Suggested actions: run promotional campaigns, review pricing, check for charger downtime."
            })
    elif revenue_this_month == 0:
        insights.append({
            "type": "action", "category": "Revenue", "priority": 1,
            "title": "No revenue recorded yet",
            "message": "No completed top-ups found. Ensure payment gateways are active and promote the platform to EV drivers in your area."
        })

    # ═══ 2. CHARGER HEALTH INSIGHTS ═══
    # Use the SAME effective-online logic as /api/chargers (last_heartbeat
    # fresh within OFFLINE_THRESHOLD_MINUTES). The raw `status` column can
    # be stale: a charger that goes offline never updates its row, so
    # filtering on DB `status='offline'` undercounts, and filtering on
    # `availability='faulted'` over-counts (includes long-dead chargers
    # that happened to be faulted before disappearing).
    online_cutoff = now - timedelta(minutes=OFFLINE_THRESHOLD_MINUTES)
    total_chargers = db.query(Charger).count()
    offline_chargers = db.query(Charger).filter(
        (Charger.last_heartbeat == None) | (Charger.last_heartbeat < online_cutoff)  # noqa: E711
    ).count()
    # Actionable faults only: charger is currently reachable AND reports faulted.
    faulted_chargers = db.query(Charger).filter(
        Charger.availability == "faulted",
        Charger.last_heartbeat != None,  # noqa: E711
        Charger.last_heartbeat >= online_cutoff,
    ).count()

    if total_chargers == 0:
        insights.append({
            "type": "action", "category": "Infrastructure", "priority": 1,
            "title": "No chargers registered",
            "message": "Register your EV chargers to start accepting charging sessions. Go to OCPP Operations to add chargers."
        })
    else:
        offline_pct = (offline_chargers / total_chargers) * 100
        if offline_pct > 50:
            insights.append({
                "type": "warning", "category": "Infrastructure", "priority": 1,
                "title": f"{offline_chargers}/{total_chargers} chargers are offline ({offline_pct:.0f}%)",
                "message": "More than half your chargers are offline. Check network connectivity, power supply, and OCPP configuration. Each offline charger is lost revenue."
            })
        elif offline_pct > 20:
            insights.append({
                "type": "warning", "category": "Infrastructure", "priority": 2,
                "title": f"{offline_chargers} chargers are offline",
                "message": f"{offline_pct:.0f}% of chargers are down. Schedule maintenance checks and verify OCPP heartbeats."
            })

        if faulted_chargers > 0:
            insights.append({
                "type": "warning", "category": "Maintenance", "priority": 1,
                "title": f"{faulted_chargers} charger(s) reporting faults",
                "message": "Faulted chargers need immediate attention. Review fault logs and schedule repairs to minimize downtime."
            })

    # ═══ 3. UTILIZATION INSIGHTS ═══
    sessions_this_month = db.query(ChargingSession).filter(
        ChargingSession.start_time >= month_ago
    ).count()

    if total_chargers > 0 and sessions_this_month > 0:
        avg_sessions_per_charger = sessions_this_month / total_chargers
        if avg_sessions_per_charger < 5:
            insights.append({
                "type": "info", "category": "Utilization", "priority": 3,
                "title": f"Low utilization: {avg_sessions_per_charger:.1f} sessions/charger this month",
                "message": "Consider marketing campaigns, partnerships with nearby businesses, or listing on EV charging apps (PlugShare, ChargePoint) to increase visibility."
            })
        elif avg_sessions_per_charger > 100:
            insights.append({
                "type": "success", "category": "Utilization", "priority": 2,
                "title": f"High utilization: {avg_sessions_per_charger:.0f} sessions/charger this month!",
                "message": "Your chargers are in high demand. Consider adding more chargers at this location or expanding to nearby areas to reduce wait times and capture unserved demand."
            })

    # Peak hour analysis
    sessions_with_time = db.query(ChargingSession).filter(
        ChargingSession.start_time.isnot(None),
        ChargingSession.start_time >= month_ago
    ).all()
    peak_hours = {}
    for s in sessions_with_time:
        h = s.start_time.hour
        peak_hours[h] = peak_hours.get(h, 0) + 1

    if peak_hours:
        peak_hour = max(peak_hours, key=peak_hours.get)
        off_peak = min(peak_hours, key=peak_hours.get) if len(peak_hours) > 1 else None
        insights.append({
            "type": "info", "category": "Traffic", "priority": 3,
            "title": f"Peak charging hour: {peak_hour}:00 - {peak_hour + 1}:00",
            "message": f"Most sessions happen around {peak_hour}:00. Consider dynamic pricing — charge premium rates during peak and offer discounts during off-peak"
            + (f" ({off_peak}:00)" if off_peak is not None else "") + " to balance load."
        })

    # ═══ 4. USER GROWTH INSIGHTS ═══
    total_users = db.query(User).count()
    new_users_month = db.query(User).filter(User.created_at >= month_ago).count()
    new_users_prev = db.query(User).filter(
        User.created_at >= prev_month_start, User.created_at < prev_month_end
    ).count()

    if total_users > 0:
        # Users with wallet but zero balance
        empty_wallets = (
            db.query(Wallet)
            .filter(Wallet.balance <= 0)
            .count()
        )
        empty_pct = (empty_wallets / total_users) * 100
        if empty_pct > 60:
            insights.append({
                "type": "action", "category": "Users", "priority": 2,
                "title": f"{empty_pct:.0f}% of users have empty wallets",
                "message": f"{empty_wallets} users have RM 0 balance. Consider offering first-time top-up bonus (e.g., top up RM 20 get RM 5 free) to encourage spending."
            })

        if new_users_month == 0 and total_users > 1:
            insights.append({
                "type": "warning", "category": "Users", "priority": 2,
                "title": "No new user registrations this month",
                "message": "User growth has stalled. Suggested: social media campaigns, referral programs, partnerships with EV dealerships, and listing on charging aggregators."
            })
        elif new_users_prev > 0:
            user_change = ((new_users_month - new_users_prev) / new_users_prev) * 100
            if user_change > 30:
                insights.append({
                    "type": "success", "category": "Users", "priority": 3,
                    "title": f"User growth up {user_change:.0f}%!",
                    "message": f"{new_users_month} new users this month vs {new_users_prev} last month. Keep the momentum going!"
                })

    # ═══ 5. MAINTENANCE & COST INSIGHTS ═══
    total_maintenance_cost = float(
        db.query(func.coalesce(func.sum(MaintenanceRecord.cost), 0)).scalar()
    )
    total_revenue = revenue_this_month
    if total_revenue > 0 and total_maintenance_cost > 0:
        cost_ratio = (total_maintenance_cost / total_revenue) * 100
        if cost_ratio > 40:
            insights.append({
                "type": "warning", "category": "Costs", "priority": 2,
                "title": f"High maintenance costs ({cost_ratio:.0f}% of revenue)",
                "message": f"Maintenance costs (RM {total_maintenance_cost:.2f}) are {cost_ratio:.0f}% of revenue. Review recurring issues, consider preventive maintenance schedules, and negotiate better rates with service providers."
            })

    # ═══ 6. SUPPORT TICKET INSIGHTS ═══
    open_tickets = db.query(SupportTicket).filter(SupportTicket.status == "open").count()
    if open_tickets > 10:
        insights.append({
            "type": "warning", "category": "Support", "priority": 2,
            "title": f"{open_tickets} unresolved support tickets",
            "message": "High volume of open tickets may indicate a systemic issue. Review common categories and consider hiring more support staff or improving self-service options."
        })

    # Top complaint category
    top_category = (
        db.query(SupportTicket.category, func.count(SupportTicket.id).label("cnt"))
        .filter(SupportTicket.status.in_(["open", "in_progress"]))
        .group_by(SupportTicket.category)
        .order_by(desc("cnt"))
        .first()
    )
    if top_category and top_category[1] > 3:
        insights.append({
            "type": "info", "category": "Support", "priority": 3,
            "title": f"Most common issue: '{top_category[0]}' ({top_category[1]} open tickets)",
            "message": f"Consider creating FAQ entries, in-app guides, or a dedicated knowledge base article about '{top_category[0]}' issues to reduce repeat tickets."
        })

    # ═══ 7. PAYMENT GATEWAY INSIGHTS ═══
    active_gateways = db.query(PaymentGatewayConfig).filter(
        PaymentGatewayConfig.is_active == True
    ).count()
    if active_gateways == 0:
        insights.append({
            "type": "action", "category": "Payments", "priority": 1,
            "title": "No payment gateways configured",
            "message": "Users cannot top up their wallets without an active payment gateway. Set up at least one gateway (OCBC, Billplz, or Manual) in Payment Settings."
        })

    failed_payments = db.query(PaymentTransaction).filter(
        PaymentTransaction.status == "failed",
        PaymentTransaction.created_at >= week_ago
    ).count()
    total_payments_week = db.query(PaymentTransaction).filter(
        PaymentTransaction.created_at >= week_ago
    ).count()
    if total_payments_week > 0:
        fail_rate = (failed_payments / total_payments_week) * 100
        if fail_rate > 20:
            insights.append({
                "type": "warning", "category": "Payments", "priority": 1,
                "title": f"{fail_rate:.0f}% payment failure rate this week",
                "message": f"{failed_payments}/{total_payments_week} payments failed. Check gateway configuration, API keys, and connectivity. High failure rates drive users away."
            })

    # ═══ 8. FUTURE RECOMMENDATIONS ═══
    insights.append({
        "type": "info", "category": "Strategy", "priority": 4,
        "title": "Expand to OCPP 2.0.1",
        "message": "OCPP 2.0.1 supports device management, ISO 15118 Plug & Charge, and improved security. Plan your upgrade roadmap for 2027 to stay competitive."
    })

    if total_chargers > 0 and total_chargers < 5:
        insights.append({
            "type": "info", "category": "Growth", "priority": 4,
            "title": "Scale your network",
            "message": f"You have {total_chargers} charger(s). Industry data shows networks with 10+ chargers see 3x more repeat users. Target high-traffic locations: malls, offices, highways."
        })

    total_energy = float(
        db.query(func.coalesce(func.sum(ChargingSession.energy_consumed), 0)).scalar()
    )
    if total_energy > 0:
        co2_saved = total_energy * 0.585  # kg CO2 per kWh saved vs petrol
        insights.append({
            "type": "success", "category": "Impact", "priority": 5,
            "title": f"🌿 {co2_saved:.0f} kg CO₂ emissions avoided",
            "message": f"Your platform has delivered {total_energy:.1f} kWh of clean energy, preventing approximately {co2_saved:.0f} kg of CO₂ emissions. Feature this in your marketing!"
        })

    # Sort by priority (1 = highest)
    insights.sort(key=lambda x: x["priority"])

    return {
        "generated_at": now.isoformat(),
        "total_insights": len(insights),
        "insights": insights,
    }


# ============================================================
#  TICKET SLA REMINDER — Background Scheduler
# ============================================================

REMINDER_CHECK_INTERVAL = int(os.getenv("REMINDER_CHECK_MINUTES", "15"))  # minutes
# Minimum gap between reminders to the same staff for the same ticket
REMINDER_COOLDOWN_HOURS = 2

async def _ticket_reminder_loop():
    """Background loop: check for overdue / approaching-deadline tickets and email staff."""
    logger.info(f"Ticket SLA reminder scheduler started (every {REMINDER_CHECK_INTERVAL} min)")
    while True:
        await asyncio.sleep(REMINDER_CHECK_INTERVAL * 60)
        try:
            await _check_and_send_reminders()
        except Exception as e:
            logger.error(f"Reminder scheduler error: {e}", exc_info=True)


async def _check_and_send_reminders():
    """Check all open tickets and send reminders for overdue / approaching SLA."""
    from database import SessionLocal
    db = SessionLocal()
    try:
        now = _utcnow()
        warning_deadline = now + timedelta(hours=2)
        cooldown_cutoff = now - timedelta(hours=REMINDER_COOLDOWN_HOURS)

        # Get tickets that are overdue OR approaching deadline, still open/in_progress
        tickets = db.query(SupportTicket).filter(
            SupportTicket.due_at.isnot(None),
            SupportTicket.due_at <= warning_deadline,
            SupportTicket.status.notin_(["resolved", "closed"]),
            # Only send if no reminder was sent recently (cooldown)
            or_(
                SupportTicket.reminder_sent_at.is_(None),
                SupportTicket.reminder_sent_at < cooldown_cutoff,
            ),
        ).all()

        if not tickets:
            return

        sent_count = 0
        for ticket in tickets:
            is_overdue = now > ticket.due_at
            staff_email = None
            staff_name = ticket.assigned_to or "Team"

            # Find assigned staff email
            if ticket.assigned_staff_id:
                staff = db.query(SupportStaff).filter(SupportStaff.id == ticket.assigned_staff_id).first()
                if staff:
                    staff_email = staff.email
                    staff_name = staff.name

            if not staff_email:
                # No staff assigned — skip (or could email department lead in future)
                continue

            due_str = ticket.due_at.strftime("%d %b %Y, %H:%M UTC") if ticket.due_at else "N/A"

            try:
                await send_ticket_reminder(
                    to_email=staff_email,
                    staff_name=staff_name,
                    ticket_number=ticket.ticket_number,
                    subject=ticket.subject,
                    priority=ticket.priority,
                    due_at_str=due_str,
                    is_overdue=is_overdue,
                )
                ticket.reminder_sent_at = now
                if is_overdue and not ticket.escalated:
                    ticket.escalated = True
                sent_count += 1
            except Exception as e:
                logger.warning(f"Failed to send reminder for {ticket.ticket_number}: {e}")

        if sent_count > 0:
            db.commit()
            logger.info(f"Sent {sent_count} ticket SLA reminders")
    finally:
        db.close()


async def _fallback_close_if_charger_silent(session_id: int, charger_id: str, delay_s: int):
    """Some chargers ACK RemoteStop but never send StopTransaction back.
    After a grace period, force-close the session in DB and run the same
    settlement + invoice email path the StopTransaction handler would have."""
    await asyncio.sleep(delay_s)
    db = SessionLocal()
    try:
        sess = db.query(ChargingSession).filter(ChargingSession.id == session_id).first()
        if not sess or sess.status not in ("stopping", "active") or sess.stop_time:
            return  # charger followed up, or session already settled
        logger.warning(
            f"[stop-fallback] session {session_id} on {charger_id}: charger "
            f"did not send StopTransaction within {delay_s}s — force-closing"
        )
        # Session times are stored as Malaysia wall time, the same basis the
        # charger's own timestamps land on after normalisation. Writing UTC
        # here put the close eight hours before the start.
        sess.stop_time = (datetime.now(UTC) + timedelta(hours=8)).replace(tzinfo=None)
        sess.status = "completed"
        sess.stop_reason = sess.stop_reason or "Local"
        charger = db.query(Charger).filter(Charger.charge_point_id == charger_id).first()
        if charger:
            charger.availability = "available"

        # Settlement math (same as ocpp_server on_stop_transaction)
        try:
            if charger and charger.idle_fee_enabled and sess.hold_amount_rm:
                tariff = float(charger.tariff_per_kwh or 0.10)
                kwh = float(sess.energy_consumed or 0)
                energy_cost = round(kwh * tariff, 2)
                # This path is a stop requested from the app, so the cable is
                # almost certainly still in. Start the clock here if the
                # connector never reported Suspended/Finishing, and accrue to
                # the unplug rather than to stop_time, which is now.
                if not sess.idle_started_at:
                    sess.idle_started_at = sess.stop_time
                idle_min, idle_fee = idle_billing.compute_idle(sess, charger)
                hold = float(sess.hold_amount_rm)
                total = min(hold, energy_cost + idle_fee)
                refund = round(hold - total, 2)
                sess.idle_minutes = idle_min
                sess.idle_fee_amount = Decimal(str(idle_fee))
                sess.refund_amount = Decimal(str(refund))
                sess.refund_status = "pending" if refund > 0 else "not_required"
        except Exception as e:
            logger.error(f"[stop-fallback] settlement failed for {session_id}: {e}")
        db.commit()

        # Fire invoice email — recency lookup against UTC paid_at (sess.start_time
        # is MYT-naive, so anchoring on it would drift 8 hours and miss the txn).
        try:
            cutoff = _utcnow() - timedelta(hours=12)
            txn = (
                db.query(PaymentTransaction)
                .filter(
                    PaymentTransaction.charger_id == charger_id,
                    PaymentTransaction.status == "success",
                    PaymentTransaction.purpose == "charge_payment",
                    PaymentTransaction.paid_at >= cutoff,
                )
                .order_by(PaymentTransaction.id.desc())
                .first()
            )
            recipient = (txn.customer_email or txn.user_email) if txn else None
            if txn and recipient and charger:
                if sess.start_time and sess.stop_time:
                    delta = sess.stop_time - sess.start_time
                    total_s = int(delta.total_seconds())
                    hh, rem = divmod(total_s, 3600)
                    mm, ss = divmod(rem, 60)
                    dur_str = f"{hh:02d}:{mm:02d}:{ss:02d}"
                else:
                    dur_str = "—"
                hold_amt = float(sess.hold_amount_rm) if sess.hold_amount_rm else None
                energy_cost_v = None
                if hold_amt is not None:
                    tariff = float(charger.tariff_per_kwh or 0.10)
                    energy_cost_v = round(float(sess.energy_consumed or 0) * tariff, 2)
                idle_min_v = int(sess.idle_minutes or 0)
                idle_fee_v = float(sess.idle_fee_amount or 0)
                refund_amt = float(sess.refund_amount) if sess.refund_amount is not None else None
                from email_service import send_charging_invoice
                await send_charging_invoice(
                    to_email=recipient,
                    transaction_ref=txn.transaction_ref,
                    charger_id=charger.charge_point_id,
                    connector_id=int(sess.connector_id or txn.connector_id or 1),
                    started_at_str=sess.start_time.strftime("%Y-%m-%d %H:%M:%S") if sess.start_time else "—",
                    stopped_at_str=sess.stop_time.strftime("%Y-%m-%d %H:%M:%S") if sess.stop_time else "—",
                    duration_str=dur_str,
                    energy_kwh=float(sess.energy_consumed or 0),
                    amount_paid=float(txn.amount or 0),
                    stop_reason="Local (fallback)",
                    hold_amount=hold_amt,
                    energy_cost=energy_cost_v,
                    idle_minutes=idle_min_v if idle_min_v > 0 else None,
                    idle_fee=idle_fee_v if idle_fee_v > 0 else None,
                    refund_amount=refund_amt,
                )
                logger.info(f"[stop-fallback] invoice email sent to {recipient}")
        except Exception as e:
            logger.error(f"[stop-fallback] invoice email failed: {e}", exc_info=True)
    finally:
        db.close()


async def _refund_worker_loop():
    """Background worker: every 30s, find sessions whose refund_status is
    'pending' and call the TNG refund API. Idempotent — re-uses refund_txn_ref
    as the requestId so retries don't double-refund. Marks status as 'sent'
    on success, 'failed' on hard failure (ops will need to retry manually)."""
    await asyncio.sleep(15)  # let the app fully start
    while True:
        try:
            db = SessionLocal()
            try:
                pending = (
                    db.query(ChargingSession)
                    .filter(
                        ChargingSession.refund_status == "pending",
                        ChargingSession.refund_amount.isnot(None),
                        ChargingSession.refund_amount > 0,
                    )
                    .limit(20)
                    .all()
                )
                for sess in pending:
                    try:
                        await _process_session_refund(db, sess)
                    except Exception as e:
                        logger.error(f"[refund-worker] session {sess.id}: {e}", exc_info=True)
            finally:
                db.close()
        except Exception as e:
            logger.error(f"[refund-worker] loop error: {e}", exc_info=True)
        await asyncio.sleep(30)


async def _process_session_refund(db: Session, sess: ChargingSession):
    """Issue one TNG refund for a single completed session. Caller has the
    DB session open. Idempotent on refund_txn_ref."""
    # Find the originating PaymentTransaction by walking back from the session.
    # quick-pay's id_tag is f"PAY{txn.id}", but here we use the session's
    # charger_id + the pending refund window. Simpler: match by charger_id +
    # paid_at within session window.
    charger = db.query(Charger).filter(Charger.id == sess.charger_id).first()
    if not charger:
        sess.refund_status = "failed"
        db.commit()
        return
    txn = (
        db.query(PaymentTransaction)
        .filter(
            PaymentTransaction.charger_id == charger.charge_point_id,
            PaymentTransaction.status == "success",
            PaymentTransaction.gateway_name == "tng",
        )
        .order_by(PaymentTransaction.id.desc())
        .first()
    )
    if not txn or not txn.gateway_transaction_id:
        # No real TNG txn (test mode etc.) — just mark refund as not_required
        sess.refund_status = "skipped_no_tng_txn"
        db.commit()
        logger.info(f"[refund-worker] session {sess.id}: no TNG txn, skipping")
        return

    # Idempotency: stable requestId per session
    if not sess.refund_txn_ref:
        sess.refund_txn_ref = f"RFD-{sess.id}-{uuid.uuid4().hex[:8]}"
        db.commit()

    # Load TNG gateway
    gw_config = db.query(PaymentGatewayConfig).filter(PaymentGatewayConfig.gateway_name == "tng").first()
    if not gw_config:
        sess.refund_status = "failed_no_gateway"
        db.commit()
        return
    runtime_cfg = _resolve_gateway_runtime_config(gw_config)
    gateway = get_gateway({
        "gateway_name": "tng",
        "api_key": runtime_cfg.get("api_key"),
        "api_secret": runtime_cfg.get("api_secret"),
        "extra_config": gw_config.extra_config,
    })
    if not hasattr(gateway, "refund_order"):
        sess.refund_status = "failed_no_refund_support"
        db.commit()
        return

    result = await gateway.refund_order(
        acquirement_id=txn.gateway_transaction_id,
        refund_amount_rm=float(sess.refund_amount or 0),
        request_id=sess.refund_txn_ref,
        refund_reason=f"PlagSini EV session {sess.id} — unused deposit refund",
    )
    if result.get("success"):
        sess.refund_status = "sent"
        sess.refund_at = _utcnow()
        db.commit()
        logger.info(
            f"[refund-worker] session {sess.id}: refunded RM{sess.refund_amount} "
            f"to TNG (txn {txn.transaction_ref})"
        )
    elif result.get("status") == "pending":
        # leave as 'pending' — worker will retry next tick
        logger.info(f"[refund-worker] session {sess.id}: TNG returned pending, will retry")
    else:
        sess.refund_status = "failed"
        db.commit()
        logger.error(f"[refund-worker] session {sess.id}: refund failed — {result.get('message')}")


@app.on_event("startup")
async def _start_ocpi_push_worker():
    """Drain the OCPI push queue in the background.

    Call sites only enqueue, so nothing on the OCPP path waits on a roaming
    partner's API. Without this worker those enqueues are silently dropped,
    which is the correct behaviour for any process that is not the API.
    """
    from ocpi.push import start_worker
    await start_worker()


@app.on_event("startup")
async def _start_reminder_scheduler():
    """Start the background SLA reminder task on app startup."""
    asyncio.create_task(_ticket_reminder_loop())


@app.on_event("startup")
async def _start_refund_worker():
    """Background loop that processes pending TNG refunds from completed
    deposit/refund-flow sessions."""
    asyncio.create_task(_refund_worker_loop())


@app.on_event("startup")
async def _start_orphan_session_watchdog():
    """Close sessions the charger will never close itself.

    This loop already existed but was only ever launched from
    ChargingPlatform/main.py, which is not the entrypoint of any running
    service, so it had never run. Sessions that opened and never charged
    therefore stayed active forever and blocked their gun, which is what a
    driver hits as "charger not available".

    It belongs here rather than there: this is the process holding the OCPP
    connections, so active_charge_points is populated and the loop can tell an
    absent charger from a present one.
    """
    asyncio.create_task(orphan_session_watchdog(interval_seconds=120))


@app.on_event("startup")
async def _start_ocpp_state_healer():
    """Background loop that detects + cleans state mismatch between the
    in-memory active_charge_points pool and DB heartbeat. Saves admins
    from SSHing to fix 'DB says online, RemoteStart says not connected'."""
    asyncio.create_task(ocpp_state_healer_loop(interval_seconds=60))


@app.on_event("startup")
async def _start_schedule_worker():
    """Background loop that drives the ChargingSchedule DB rows — fires
    RemoteStart at start_time and RemoteStop at stop_time on each matched
    day. Owns scheduling completely so the AppEV UI can offer daily /
    weekdays / weekends without depending on AION firmware limitations."""
    asyncio.create_task(_schedule_worker_loop())


# ─── Charging Schedule Worker ────────────────────────────────────────────────
# In-memory dedup: (schedule_id, "start"|"stop", YYYY-MM-DD HH:MM) → True
# once fired for a given minute we don't re-fire until the minute rolls over.
_SCHEDULE_FIRED: dict = {}
_SCHEDULE_FIRED_MAX_ENTRIES = 2000  # bound the dict so it never grows unbounded


def _schedule_matches_today(days_of_week: str, today_dow: int) -> bool:
    """days_of_week format:
       - "" or "daily"    → every day
       - "weekdays"       → 1..5 (Mon..Fri)
       - "weekends"       → 0, 6  (Sun, Sat)
       - "0,1,3"          → comma list of ints 0..6 (0=Sun … 6=Sat)
    """
    dow = (days_of_week or "").strip().lower()
    if dow in ("", "daily", "everyday", "all"):
        return True
    if dow == "weekdays":
        return 1 <= today_dow <= 5
    if dow == "weekends":
        return today_dow in (0, 6)
    try:
        days = {int(x.strip()) for x in dow.split(",") if x.strip()}
    except ValueError:
        return False
    return today_dow in days


async def _schedule_worker_loop() -> None:
    """Every 30s: scan enabled schedules; fire RemoteStart at start_time,
    RemoteStop at stop_time when the current MYT day/time matches. Dedup
    per (schedule_id, action, minute-bucket) so a slow tick doesn't double
    fire within the same minute."""
    await asyncio.sleep(20)  # let the app fully start
    while True:
        try:
            now_my = datetime.now(MYT)
            hhmm = now_my.strftime("%H:%M")
            # Python weekday(): Mon=0..Sun=6. We use Sun=0..Sat=6 to match
            # AION firmware convention, so remap.
            today_dow = (now_my.weekday() + 1) % 7
            minute_bucket = now_my.strftime("%Y-%m-%d %H:%M")

            db = SessionLocal()
            try:
                due_start = (
                    db.query(ChargingSchedule)
                    .filter(
                        ChargingSchedule.enabled.is_(True),
                        ChargingSchedule.start_time == hhmm,
                    )
                    .all()
                )
                due_stop = (
                    db.query(ChargingSchedule)
                    .filter(
                        ChargingSchedule.enabled.is_(True),
                        ChargingSchedule.stop_time == hhmm,
                    )
                    .all()
                )
                for sch in due_start:
                    if not _schedule_matches_today(sch.days_of_week, today_dow):
                        continue
                    dedup_key = (sch.id, "start", minute_bucket)
                    if _SCHEDULE_FIRED.get(dedup_key):
                        continue
                    await _fire_scheduled_start(sch)
                    _SCHEDULE_FIRED[dedup_key] = True
                for sch in due_stop:
                    if not _schedule_matches_today(sch.days_of_week, today_dow):
                        continue
                    dedup_key = (sch.id, "stop", minute_bucket)
                    if _SCHEDULE_FIRED.get(dedup_key):
                        continue
                    await _fire_scheduled_stop(sch, db)
                    _SCHEDULE_FIRED[dedup_key] = True

                # Bound the dedup dict — drop oldest entries when large
                if len(_SCHEDULE_FIRED) > _SCHEDULE_FIRED_MAX_ENTRIES:
                    keep = dict(list(_SCHEDULE_FIRED.items())[-_SCHEDULE_FIRED_MAX_ENTRIES // 2:])
                    _SCHEDULE_FIRED.clear()
                    _SCHEDULE_FIRED.update(keep)
            finally:
                db.close()
        except Exception as e:
            logger.error(f"[schedule-worker] tick failed: {e}", exc_info=True)
        await asyncio.sleep(30)


async def _fire_scheduled_start(sch: "ChargingSchedule") -> None:
    """Fire OCPP RemoteStartTransaction for a scheduled row."""
    cp = get_active_charge_point(sch.charge_point_id)
    if cp is None:
        logger.warning(f"[schedule-worker] schedule #{sch.id} start due on "
                       f"{sch.charge_point_id} but charger offline — skipped")
        return
    try:
        resp = await cp.remote_start_transaction(
            connector_id=int(sch.connector_id or 1),
            id_tag=sch.id_tag or "DASHBOARD_USER",
        )
        status = getattr(resp, "status", None) if resp else None
        logger.info(f"[schedule-worker] schedule #{sch.id} START → "
                    f"{sch.charge_point_id} c{sch.connector_id} status={status}")
    except Exception as e:
        logger.error(f"[schedule-worker] schedule #{sch.id} start on "
                     f"{sch.charge_point_id} failed: {e}", exc_info=True)


async def _fire_scheduled_stop(sch: "ChargingSchedule", db: Session) -> None:
    """Fire OCPP RemoteStopTransaction for the active session on this
    charger — best effort. No-op if there's no active session."""
    cp = get_active_charge_point(sch.charge_point_id)
    if cp is None:
        logger.warning(f"[schedule-worker] schedule #{sch.id} stop due on "
                       f"{sch.charge_point_id} but charger offline — skipped")
        return
    active = (
        db.query(ChargingSession)
        .filter(
            ChargingSession.charger_id == sch.charger_id,
            ChargingSession.transaction_id > 0,
            ChargingSession.status.in_(["active", "interrupted", "stopping"]),
        )
        .order_by(ChargingSession.start_time.desc())
        .first()
    )
    if not active:
        logger.info(f"[schedule-worker] schedule #{sch.id} stop due on "
                    f"{sch.charge_point_id} but no active session")
        return
    try:
        resp = await cp.remote_stop_transaction(transaction_id=active.transaction_id)
        status = getattr(resp, "status", None) if resp else None
        logger.info(f"[schedule-worker] schedule #{sch.id} STOP → "
                    f"{sch.charge_point_id} txn={active.transaction_id} status={status}")
    except Exception as e:
        logger.error(f"[schedule-worker] schedule #{sch.id} stop on "
                     f"{sch.charge_point_id} failed: {e}", exc_info=True)


@app.post("/api/admin/chargers/{charge_point_id}/force-reconnect")
async def admin_force_reconnect_charger(
    charge_point_id: str,
    admin_ctx: dict = Depends(require_admin_or_staff_admin),
    db: Session = Depends(get_db),
):
    """Drop the server-side WebSocket so the charger reconnects fresh.

    Use this when the charger appears online (recent heartbeat) but RemoteStart
    fails with 'not connected to OCPP server'. Closes any zombie socket on our
    side and flips the charger to offline so the next reconnect is treated as
    a fresh boot. The charger's OCPP retry loop typically reopens within 30s.
    """
    charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
    if not charger:
        raise HTTPException(status_code=404, detail="Charger not found")
    result = await force_close_charge_point(charge_point_id)
    return {
        "success": True,
        "charge_point_id": charge_point_id,
        "closed_socket": result["closed_socket"],
        "remaining_active": result["remaining_active"],
        "message": (
            "Socket closed. Charger should auto-reconnect within ~30s."
            if result["closed_socket"]
            else "No active socket found (already disconnected). "
                 "Charger should still auto-reconnect on its retry interval."
        ),
    }


@app.on_event("startup")
async def _capture_api_loop_for_ocpp_dispatch():
    """
    Publish the FastAPI event loop to ocpp_server so the scheduled
    charging worker (running inside the OCPP thread's loop) can
    dispatch ChargePoint calls here.

    Why: python-ocpp's ChargePoint binds its internal Queue/Lock to
    whichever loop first touches it. API handlers are that first
    toucher, so all subsequent calls must come from this loop too,
    otherwise we get 'Queue bound to a different event loop'.
    """
    import ocpp_server  # local import avoids circular
    ocpp_server.API_LOOP = asyncio.get_running_loop()
    logger.info("API_LOOP captured for OCPP scheduler dispatch")


@app.on_event("startup")
async def _dev_auto_init():
    """
    When running via 'uvicorn api:app --reload' (Docker dev mode),
    handle DB init, default admin/staff creation, and OCPP server
    that would normally be done by main.py.

    Triggered by DEV_AUTO_INIT=1 env var (set in docker-compose.yml).
    """
    if not os.getenv("DEV_AUTO_INIT"):
        return

    import threading

    def _is_weak_password(password: str) -> bool:
        p = (password or "").strip()
        weak_values = {"", "1", "123456", "password", "admin", "admin123"}
        return len(p) < 12 or p.lower() in weak_values

    def _ensure_legacy_schema_columns():
        """Best-effort schema patch for older databases during dev startup."""
        db_local = SessionLocal()
        try:
            missing_users = []
            failed_col = db_local.execute(
                text("SHOW COLUMNS FROM users LIKE 'failed_login_attempts'")
            ).first()
            locked_col = db_local.execute(
                text("SHOW COLUMNS FROM users LIKE 'locked_until'")
            ).first()
            if not failed_col:
                missing_users.append("ADD COLUMN failed_login_attempts INT DEFAULT 0")
            if not locked_col:
                missing_users.append("ADD COLUMN locked_until DATETIME NULL")
            if missing_users:
                db_local.execute(text(f"ALTER TABLE users {', '.join(missing_users)}"))
                db_local.commit()
                logger.info("Patched users table with missing security columns")

            # Ticket SLA/reminder fields introduced in newer versions.
            missing_tickets = []
            due_at_col = db_local.execute(
                text("SHOW COLUMNS FROM support_tickets LIKE 'due_at'")
            ).first()
            reminder_col = db_local.execute(
                text("SHOW COLUMNS FROM support_tickets LIKE 'reminder_sent_at'")
            ).first()
            escalated_col = db_local.execute(
                text("SHOW COLUMNS FROM support_tickets LIKE 'escalated'")
            ).first()
            if not due_at_col:
                missing_tickets.append("ADD COLUMN due_at DATETIME NULL")
            if not reminder_col:
                missing_tickets.append("ADD COLUMN reminder_sent_at DATETIME NULL")
            if not escalated_col:
                missing_tickets.append("ADD COLUMN escalated BOOLEAN DEFAULT FALSE")
            if missing_tickets:
                db_local.execute(text(f"ALTER TABLE support_tickets {', '.join(missing_tickets)}"))
                db_local.commit()
                logger.info("Patched support_tickets table with missing SLA columns")
        except Exception as e:
            db_local.rollback()
            logger.warning(f"Could not patch legacy schema columns automatically: {e}")
        finally:
            db_local.close()

    # Initialize database tables
    init_db()
    _ensure_legacy_schema_columns()
    logger.info("Database initialized (dev auto-init)")

    # Create default admin user
    db = SessionLocal()
    try:
        admin_email = os.getenv("ADMIN_EMAIL", "").strip()
        admin_password = os.getenv("ADMIN_PASSWORD", "")
        admin_name = os.getenv("ADMIN_NAME", "Admin")

        if not admin_email or _is_weak_password(admin_password):
            logger.warning(
                "Skipping default admin auto-init: ADMIN_EMAIL/ADMIN_PASSWORD missing or weak "
                "(password must be >=12 chars and non-default)"
            )
        else:
            existing = db.query(User).filter(User.email == admin_email).first()
            if existing:
                existing.set_password(admin_password)
                existing.is_admin = True
                db.commit()
            else:
                admin = User(
                    email=admin_email, name=admin_name,
                    is_active=True, is_verified=True, is_admin=True,
                )
                admin.set_password(admin_password)
                db.add(admin)
                db.flush()
                wallet = Wallet(user_id=admin.id, balance=0.0, points=0)
                db.add(wallet)
                db.commit()
                logger.info(f"Default admin created: {admin_email}")
    except Exception as e:
        db.rollback()
        logger.error(f"Dev auto-init admin error: {e}")
    finally:
        db.close()

    # Create default staff
    db = SessionLocal()
    try:
        staff_email = os.getenv("STAFF_EMAIL", "").strip()
        staff_password = os.getenv("STAFF_PASSWORD", "")
        if not staff_email or _is_weak_password(staff_password):
            logger.warning(
                "Skipping default staff auto-init: STAFF_EMAIL/STAFF_PASSWORD missing or weak "
                "(password must be >=12 chars and non-default)"
            )
        else:
            existing = db.query(SupportStaff).filter(SupportStaff.email == staff_email).first()
            if not existing:
                staff = SupportStaff(
                    name=os.getenv("STAFF_NAME", "Staff Admin"),
                    email=staff_email, department="IT", role="admin", max_tickets=20,
                )
                staff.set_password(staff_password)
                db.add(staff)
                db.commit()
                logger.info(f"Default staff created: {staff_email}")
    except Exception as e:
        db.rollback()
        logger.error(f"Dev auto-init staff error: {e}")
    finally:
        db.close()

    # Start OCPP WebSocket server in background thread
    try:
        from ocpp_server import on_connect
        try:
            from websockets.asyncio.server import serve
        except ImportError:
            from websockets.server import serve

        async def _ocpp():
            async with serve(
                on_connect, "0.0.0.0", 9000,
                subprotocols=["ocpp1.6", "ocpp2.0.1"],
                ping_interval=None, close_timeout=10, compression=None,
            ):
                await asyncio.Future()

        threading.Thread(target=lambda: asyncio.run(_ocpp()), daemon=True).start()
        logger.info("OCPP WebSocket server started on ws://0.0.0.0:9000 (dev auto-init)")
    except Exception as e:
        logger.error(f"Dev auto-init OCPP error: {e}")


# ═══════════════════════════════════════════════════════════════════════════
# NOTIFICATIONS — in-app feed (per user). Trigger points elsewhere call
# `_create_notification(db, user_id, ...)`. The AppEV notifications screen
# reads /api/notifications and the bell badge polls /api/notifications/count.
# ═══════════════════════════════════════════════════════════════════════════

def _create_notification(
    db,
    user_id: int,
    notif_type: str,
    title: str,
    message: str,
    related_id: Optional[str] = None,
) -> None:
    """Best-effort insert. Wrapped in try so a notification failure never
    breaks the primary action (top-up, session stop, etc.)."""
    try:
        n = Notification(
            user_id=user_id,
            type=notif_type,
            title=title[:120],
            message=message,
            related_id=related_id,
        )
        db.add(n)
        db.commit()
    except Exception as e:
        logger.warning(f"create_notification failed (user={user_id}): {e}")
        try:
            db.rollback()
        except Exception:
            pass


@app.get("/api/notifications")
async def list_notifications(
    limit: int = 50,
    unread_only: bool = False,
    current_user: User = Depends(get_current_user),
    db = Depends(get_db),
):
    """Return the current user's notifications (newest first)."""
    q = db.query(Notification).filter(Notification.user_id == current_user.id)
    if unread_only:
        q = q.filter(Notification.is_read == False)  # noqa: E712
    rows = q.order_by(Notification.created_at.desc()).limit(max(1, min(limit, 200))).all()
    return [
        {
            "id": n.id,
            "type": n.type,
            "title": n.title,
            "message": n.message,
            "related_id": n.related_id,
            "is_read": bool(n.is_read),
            "created_at": n.created_at.isoformat() if n.created_at else None,
        }
        for n in rows
    ]


@app.get("/api/notifications/count")
async def notifications_count(
    current_user: User = Depends(get_current_user),
    db = Depends(get_db),
):
    """Lightweight unread-count endpoint for the bell badge."""
    unread = db.query(Notification).filter(
        Notification.user_id == current_user.id,
        Notification.is_read == False,  # noqa: E712
    ).count()
    total = db.query(Notification).filter(Notification.user_id == current_user.id).count()
    return {"unread": unread, "total": total}


@app.post("/api/notifications/{notif_id}/read")
async def mark_notification_read(
    notif_id: int,
    current_user: User = Depends(get_current_user),
    db = Depends(get_db),
):
    n = db.query(Notification).filter(
        Notification.id == notif_id,
        Notification.user_id == current_user.id,
    ).first()
    if not n:
        raise HTTPException(status_code=404, detail="Notification not found")
    n.is_read = True
    db.commit()
    return {"ok": True}


@app.post("/api/notifications/read-all")
async def mark_all_notifications_read(
    current_user: User = Depends(get_current_user),
    db = Depends(get_db),
):
    db.query(Notification).filter(
        Notification.user_id == current_user.id,
        Notification.is_read == False,  # noqa: E712
    ).update({"is_read": True})
    db.commit()
    return {"ok": True}


@app.delete("/api/notifications/{notif_id}")
async def delete_notification(
    notif_id: int,
    current_user: User = Depends(get_current_user),
    db = Depends(get_db),
):
    n = db.query(Notification).filter(
        Notification.id == notif_id,
        Notification.user_id == current_user.id,
    ).first()
    if not n:
        raise HTTPException(status_code=404, detail="Notification not found")
    db.delete(n)
    db.commit()
    return {"ok": True}


# ═══════════════════════════════════════════════════════════════════════════
# PAYMENT TERMINALS — self-service kiosks at charging stations
# ═══════════════════════════════════════════════════════════════════════════

def _terminal_auth(device_id: str, x_terminal_key: Optional[str], db) -> PaymentTerminal:
    """Authenticate a terminal request via device_id (URL) + X-Terminal-Key
    header. Updates last_heartbeat as a side-effect."""
    if not x_terminal_key:
        raise HTTPException(status_code=401, detail="Missing X-Terminal-Key header")
    term = db.query(PaymentTerminal).filter(PaymentTerminal.device_id == device_id).first()
    if not term or term.api_key != x_terminal_key:
        raise HTTPException(status_code=403, detail="Invalid terminal credentials")
    if term.status == "disabled":
        raise HTTPException(status_code=403, detail="Terminal disabled")
    term.last_heartbeat = _utcnow()
    db.commit()
    return term


@app.get("/api/terminal/{device_id}/chargers")
async def terminal_list_chargers(
    device_id: str,
    x_terminal_key: Optional[str] = Header(None),
    db = Depends(get_db),
):
    """Return chargers assigned to this terminal, in display order, with
    live status for the kiosk UI."""
    term = _terminal_auth(device_id, x_terminal_key, db)
    rows = (
        db.query(TerminalCharger, Charger)
        .join(Charger, Charger.id == TerminalCharger.charger_id)
        .filter(TerminalCharger.terminal_id == term.id)
        .order_by(TerminalCharger.display_order.asc(), Charger.charge_point_id.asc())
        .all()
    )
    # Use last_heartbeat for effective online status (same as /api/chargers)
    online_cutoff = _utcnow() - timedelta(minutes=OFFLINE_THRESHOLD_MINUTES)
    out = []
    for tc, c in rows:
        is_online = c.last_heartbeat is not None and c.last_heartbeat >= online_cutoff
        avail = (c.availability or "unknown").lower()
        available_for_payment = (
            is_online
            and not c.maintenance_mode
            and avail in ("available", "preparing")
        )
        out.append({
            "charge_point_id": c.charge_point_id,
            "display_name": c.charge_point_id,
            "vendor": c.vendor,
            "model": c.model,
            "max_power_kw": float(c.max_power_kw) if c.max_power_kw else None,
            "is_online": is_online,
            "availability": avail,
            "available_for_payment": available_for_payment,
            "tariff_per_kwh": float(c.tariff_per_kwh) if c.tariff_per_kwh else None,
            "connector_id": 1,  # default — TODO: per-connector when multi-socket
        })
    return {
        "terminal": {"display_name": term.display_name, "location_label": term.location_label},
        "chargers": out,
        # Surface the global deposit so the kiosk's amount-picker disclosure
        # always shows the live figure (admin can tune it without redeploy).
        "hold_amount_rm": get_hold_amount_rm(db),
    }


@app.post("/api/terminal/{device_id}/payment/start")
async def terminal_payment_start(
    device_id: str,
    request: Request,
    x_terminal_key: Optional[str] = Header(None),
    db = Depends(get_db),
):
    """Create a TNG payment session for a charger picked on the terminal.
    Returns the QR string for the kiosk to render."""
    term = _terminal_auth(device_id, x_terminal_key, db)
    body = await request.json()
    cp_id = (body.get("charge_point_id") or "").strip()
    energy_budget = float(body.get("amount") or 0)  # what the customer picked — auto-stop at this RM of energy
    connector_id = int(body.get("connector_id") or 1)
    user_email = (body.get("email") or "").strip().lower()
    if not cp_id:
        raise HTTPException(status_code=400, detail="charge_point_id required")
    if energy_budget < 1.0 or energy_budget > 500.0:
        raise HTTPException(status_code=400, detail="Amount must be RM 1–500")
    # Email is optional — if supplied it gets used for the receipt; if blank
    # we fall back to the per-terminal placeholder so receipts still route to ops.
    if user_email and ("@" not in user_email or len(user_email) > 255):
        raise HTTPException(status_code=400, detail="Invalid email address")

    # The TNG charge is always the DEPOSIT (system_settings.payment_hold_amount_rm),
    # NOT what the customer picked. The picked figure is the energy budget — the
    # OCPP server auto-stops charging when energy delivered reaches that RM
    # value. After the user unplugs we refund hold − (energy used + idle fee)
    # back to their TNG wallet. This way one TNG transaction covers both
    # the energy and any post-charge idle penalty without a second user prompt.
    hold_amount = get_hold_amount_rm(db)
    amount = hold_amount  # what we actually capture from TNG
    # Confirm charger is assigned to THIS terminal (no cross-terminal abuse)
    assigned = (
        db.query(TerminalCharger)
        .join(Charger, Charger.id == TerminalCharger.charger_id)
        .filter(TerminalCharger.terminal_id == term.id, Charger.charge_point_id == cp_id)
        .first()
    )
    if not assigned:
        raise HTTPException(status_code=403, detail=f"Charger {cp_id} not assigned to this terminal")

    # The customer's real email (if they typed it) gets used for the receipt;
    # the terminal placeholder is the fallback so receipts still go somewhere.
    fake_email = f"terminal-{term.id}@plagsini.local"
    receipt_email = user_email or fake_email

    # ── TEST MODE ─────────────────────────────────────────────────────────
    # Skip TNG entirely. Mint a "paid" PaymentTransaction, schedule a 5-sec
    # delay then fire OCPP RemoteStart for real. The kiosk's status poll
    # will flip to "paid" after the delay and the charger will start.
    if term.test_mode:
        txn_ref = generate_transaction_ref()
        now = _utcnow()
        guest_user_id = _get_or_create_guest_user(db)
        # Stash the picked energy budget alongside the deposit so the OCPP
        # auto-stop helper knows when to cut power. See _energy_budget_for_txn.
        meta_json = json.dumps({"_meta": {
            "energy_budget_rm": energy_budget,
            "hold_amount_rm": hold_amount,
            "deposit_flow": True,
        }})
        txn = PaymentTransaction(
            transaction_ref=txn_ref,
            user_id=guest_user_id,
            user_email=receipt_email,
            amount=amount,
            currency="MYR",
            payment_method="test",
            gateway_name=f"terminal_test:{term.id}",
            gateway_status="test_pending",
            gateway_response=meta_json,
            status="pending",
            purpose="charge_payment",
            charger_id=cp_id,
            connector_id=connector_id,
            customer_email=receipt_email,
            created_at=now,
        )
        db.add(txn)
        db.commit()
        db.refresh(txn)
        txn_id = txn.id

        async def _fake_pay_then_start():
            await asyncio.sleep(5)
            # Re-open a fresh DB session — the request-scoped one is closed.
            from database import SessionLocal
            s = SessionLocal()
            try:
                t = s.query(PaymentTransaction).filter(PaymentTransaction.id == txn_id).first()
                if not t or (t.status or "").lower() not in ("pending", "processing"):
                    return  # cancelled in the meantime
                t.status = "success"
                t.gateway_status = "test_paid"
                t.paid_at = _utcnow()
                s.commit()
                s.refresh(t)
                try:
                    await _trigger_remote_start_after_payment(s, t)
                except Exception as e:
                    logger.error(f"[terminal test] RemoteStart failed for {txn_ref}: {e}", exc_info=True)
                    t.gateway_status = "test_paid_remote_start_failed"
                    s.commit()
            finally:
                s.close()

        asyncio.create_task(_fake_pay_then_start())
        return {
            "transaction_ref": txn_ref,
            # Display string — qrcode.js will render this; user won't actually scan,
            # the test loop auto-completes in 5s.
            "qr_code": f"TEST MODE — auto-pay in 5s · {txn_ref}",
            "payment_url": None,
            "amount": amount,                  # deposit (what TNG captures)
            "hold_amount": hold_amount,        # alias used by the kiosk UI
            "energy_budget": energy_budget,    # picked amount, energy auto-stop target
            "expires_in_sec": 600,
            "charger_id": cp_id,
            "test_mode": True,
        }

    # ── REAL TNG FLOW ─────────────────────────────────────────────────────
    # Re-use quick-pay's gateway machinery to keep one source of truth.
    # Forward terminal location/brand/MCC into TNG extendInfo per TPA v1.6.
    merchant_info = {
        "terminal_id": term.device_id,
        "display_name": term.display_name,
        "shop_name": term.shop_name,
        "brand": term.brand,
        "street": term.street,
        "city": term.city,
        "state": term.state,
        "postcode": term.postcode,
        "mcc": term.mcc,
        "latitude": float(term.location_lat) if term.location_lat is not None else None,
        "longitude": float(term.location_lng) if term.location_lng is not None else None,
    }
    pay_req = QuickPayRequest(
        charger_id=cp_id,
        connector_id=connector_id,
        amount=amount,
        email=receipt_email,
        gateway_name="tng",
        merchant_info={k: v for k, v in merchant_info.items() if v is not None},
    )
    result = await quick_pay(pay_req, request, db)
    if not isinstance(result, dict) or not result.get("success"):
        msg = result.get("message") if isinstance(result, dict) else "Payment session creation failed"
        raise HTTPException(status_code=502, detail=msg)

    # After quick_pay creates the PaymentTransaction, stash the energy budget
    # + deposit flag in gateway_response so the OCPP-trigger helper later
    # finds the right kWh limit (deposit/refund flow, not single-amount).
    txn_ref = result.get("transaction_ref")
    if txn_ref:
        created = db.query(PaymentTransaction).filter(
            PaymentTransaction.transaction_ref == txn_ref
        ).first()
        if created:
            try:
                existing = json.loads(created.gateway_response or "{}")
            except Exception:
                existing = {}
            existing["_meta"] = {
                "energy_budget_rm": energy_budget,
                "hold_amount_rm": hold_amount,
                "deposit_flow": True,
            }
            created.gateway_response = json.dumps(existing)
            db.commit()

    return {
        "transaction_ref": txn_ref,
        "qr_code": result.get("qr_code"),
        "payment_url": result.get("payment_url"),
        "amount": amount,                  # deposit (TNG capture)
        "hold_amount": hold_amount,
        "energy_budget": energy_budget,
        "expires_in_sec": 600,
        "charger_id": cp_id,
    }


@app.get("/api/terminal/{device_id}/payment/{txn_ref}/status")
async def terminal_payment_status(
    device_id: str,
    txn_ref: str,
    x_terminal_key: Optional[str] = Header(None),
    db = Depends(get_db),
):
    """Poll payment status. Terminal polls this every 2–3s while showing QR."""
    _terminal_auth(device_id, x_terminal_key, db)
    txn = db.query(PaymentTransaction).filter(PaymentTransaction.transaction_ref == txn_ref).first()
    if not txn:
        raise HTTPException(status_code=404, detail="Transaction not found")
    # Map internal status → simple kiosk states
    raw = (txn.status or "pending").lower()
    if raw in ("completed", "success", "paid"):
        kiosk = "paid"
    elif raw in ("expired", "cancelled", "failed"):
        kiosk = "failed"
    else:
        kiosk = "pending"
    return {
        "transaction_ref": txn_ref,
        "status": kiosk,
        "raw_status": raw,
        "amount": float(txn.amount) if txn.amount else 0.0,
        "charger_id": txn.charger_id,
    }


@app.post("/api/terminal/{device_id}/payment/{txn_ref}/cancel")
async def terminal_payment_cancel(
    device_id: str,
    txn_ref: str,
    x_terminal_key: Optional[str] = Header(None),
    db = Depends(get_db),
):
    """User tapped back / kiosk timed out before payment completed."""
    _terminal_auth(device_id, x_terminal_key, db)
    txn = db.query(PaymentTransaction).filter(PaymentTransaction.transaction_ref == txn_ref).first()
    if not txn:
        raise HTTPException(status_code=404, detail="Transaction not found")
    if (txn.status or "").lower() not in ("pending", "processing"):
        return {"ok": True, "already_terminal": True}
    txn.status = "cancelled"
    db.commit()
    return {"ok": True}


# ── Terminal kiosk web page ──────────────────────────────────────────────
@app.get("/terminal/{device_id}")
async def terminal_kiosk_page(device_id: str):
    """Serve the kiosk HTML. The page reads ?key=<api_key> from URL once,
    stashes it in sessionStorage, then drives the API. Designed for
    Chrome in kiosk mode on a tablet/POS."""
    file_path = Path(__file__).parent / "templates" / "terminal_kiosk.html"
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Terminal page not found")
    return HTMLResponse(
        file_path.read_text(encoding="utf-8"),
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


# ── Admin: manage terminals ──────────────────────────────────────────────

@app.get("/api/admin/terminals")
async def admin_list_terminals(
    db = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """List all terminals for the admin dashboard."""
    rows = db.query(PaymentTerminal).order_by(PaymentTerminal.created_at.desc()).all()
    out = []
    for t in rows:
        assignments = (
            db.query(TerminalCharger, Charger)
              .join(Charger, Charger.id == TerminalCharger.charger_id)
              .filter(TerminalCharger.terminal_id == t.id)
              .order_by(TerminalCharger.display_order.asc())
              .all()
        )
        chargers = [{"id": c.id, "charge_point_id": c.charge_point_id} for _, c in assignments]
        out.append({
            "id": t.id,
            "device_id": t.device_id,
            "display_name": t.display_name,
            "location_label": t.location_label,
            "status": t.status,
            "test_mode": bool(t.test_mode),
            "last_heartbeat": t.last_heartbeat.isoformat() if t.last_heartbeat else None,
            "chargers": chargers,
            "charger_count": len(chargers),
            "kiosk_url": f"/terminal/{t.device_id}?key={t.api_key}",
            "created_at": t.created_at.isoformat() if t.created_at else None,
            "shop_name": t.shop_name,
            "brand": t.brand,
            "street": t.street,
            "city": t.city,
            "state": t.state,
            "postcode": t.postcode,
            "mcc": t.mcc,
            "location_lat": float(t.location_lat) if t.location_lat is not None else None,
            "location_lng": float(t.location_lng) if t.location_lng is not None else None,
        })
    return {"terminals": out}


@app.post("/api/admin/terminals")
async def admin_create_terminal(
    request: Request,
    db = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """Create a new terminal. Returns generated device_id + api_key —
    save them in your records; the kiosk URL embeds the key."""
    body = await request.json()
    display_name = (body.get("display_name") or "").strip()
    if not display_name:
        raise HTTPException(status_code=400, detail="display_name required")
    device_id = f"term_{uuid.uuid4().hex[:12]}"
    api_key   = secrets.token_urlsafe(32)
    t = PaymentTerminal(
        device_id=device_id,
        api_key=api_key,
        display_name=display_name,
        location_label=body.get("location_label"),
        location_lat=body.get("location_lat"),
        location_lng=body.get("location_lng"),
        shop_name=body.get("shop_name"),
        brand=body.get("brand"),
        street=body.get("street"),
        city=body.get("city"),
        state=body.get("state"),
        postcode=body.get("postcode"),
        mcc=body.get("mcc"),
        status="active",
    )
    db.add(t)
    db.commit()
    db.refresh(t)
    # Inline-assign chargers if the request included them, so the admin UI
    # can create a fully-provisioned terminal in one round-trip.
    charger_ids = body.get("charger_ids") or []
    for idx, cid in enumerate(charger_ids):
        try:
            db.add(TerminalCharger(terminal_id=t.id, charger_id=int(cid), display_order=idx))
        except Exception:
            pass
    if charger_ids:
        db.commit()
    return {
        "id": t.id,
        "device_id": device_id,
        "api_key": api_key,
        "display_name": display_name,
        "kiosk_url": f"/terminal/{device_id}?key={api_key}",
    }


@app.post("/api/admin/terminals/{terminal_id}/chargers")
async def admin_set_terminal_chargers(
    terminal_id: int,
    request: Request,
    db = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """Replace the charger assignments for a terminal.
    Body: { charger_ids: [int, ...] } — order = display_order."""
    t = db.query(PaymentTerminal).filter(PaymentTerminal.id == terminal_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Terminal not found")
    body = await request.json()
    charger_ids = body.get("charger_ids") or []
    db.query(TerminalCharger).filter(TerminalCharger.terminal_id == terminal_id).delete()
    for idx, cid in enumerate(charger_ids):
        db.add(TerminalCharger(terminal_id=terminal_id, charger_id=int(cid), display_order=idx))
    db.commit()
    return {"ok": True, "count": len(charger_ids)}


@app.patch("/api/admin/terminals/{terminal_id}")
async def admin_update_terminal(
    terminal_id: int,
    request: Request,
    db = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    """Patch terminal fields. Currently supports: test_mode (bool)."""
    t = db.query(PaymentTerminal).filter(PaymentTerminal.id == terminal_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Terminal not found")
    body = await request.json()
    if "test_mode" in body:
        t.test_mode = bool(body["test_mode"])
    for field in ("display_name", "location_label", "shop_name", "brand",
                  "street", "city", "state", "postcode", "mcc",
                  "location_lat", "location_lng"):
        if field in body:
            setattr(t, field, body[field])
    db.commit()
    return {"ok": True, "test_mode": bool(t.test_mode)}


@app.delete("/api/admin/terminals/{terminal_id}")
async def admin_delete_terminal(
    terminal_id: int,
    db = Depends(get_db),
    _: dict = Depends(require_admin_or_staff_admin),
):
    t = db.query(PaymentTerminal).filter(PaymentTerminal.id == terminal_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Terminal not found")
    db.delete(t)
    db.commit()
    return {"ok": True}
