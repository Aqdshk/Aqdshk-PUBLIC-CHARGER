"""
PlagSini EV — OCPP 1.6J WebSocket Server

Handles charger connections via WebSocket (ws://host:9000/{charge_point_id}).

Inbound (charger → server): BootNotification, Authorize, StatusNotification,
  StartTransaction, StopTransaction, MeterValues, Heartbeat,
  FirmwareStatusNotification, DiagnosticsStatusNotification.

Outbound (server → charger): RemoteStart/Stop, ChangeAvailability, Reset,
  UpdateFirmware, GetConfiguration, SendLocalList, etc.

Auth: OCPP_REQUIRE_AUTH, OCPP_SHARED_TOKEN, OCPP_CHARGER_TOKENS.
"""
import asyncio
import base64
import json
import logging
import os
import re
import secrets
import time
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs

import websockets.exceptions
from ocpp.exceptions import FormatViolationError
from sqlalchemy import desc
from ocpp.routing import on
from ocpp.v16 import ChargePoint as cp, call, call_result
from ocpp.v16.enums import AuthorizationStatus, RegistrationStatus

from database import SessionLocal, Charger, ChargingSchedule, ChargingSession, MeterValue, Fault, User, PaymentTransaction, tenant_is_assigned
from connectivity import record_event as record_connectivity_event, remote_ip_of
import ocpp_trace
import idle_billing

logger = logging.getLogger(__name__)

# ─── Edge Sync (Local Server Mode) ────────────────────────────────────────────
# When LOCAL_SERVER_MODE=true (Banana Pi), push data to VPS after each OCPP event.
_LOCAL = os.getenv("LOCAL_SERVER_MODE", "false").lower() == "true"
if _LOCAL:
    try:
        import vps_sync as _sync
        logger.info("Edge sync enabled — charger/session data will be pushed to VPS")
    except ImportError:
        _sync = None  # type: ignore
        logger.warning("LOCAL_SERVER_MODE=true but vps_sync.py not found — sync disabled")
else:
    _sync = None  # type: ignore


def _utcnow():
    """Timezone-safe replacement for deprecated _utcnow()"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


# Session and meter timestamps are stored as Malaysia wall time with no zone —
# that is what the API serialises them as (_iso_myt_naive_local) and what the
# dashboard renders. Charger heartbeats are stored as real UTC because online
# detection compares them against _utcnow(). Two conventions in one codebase,
# so both helpers below are named for the one they produce.
_MYT_OFFSET = timedelta(hours=8)


def _now_myt():
    """Server clock as Malaysia wall time, naive — the session/meter convention."""
    return (datetime.now(timezone.utc) + _MYT_OFFSET).replace(tzinfo=None)


def parse_sampled_values(sampled_value) -> tuple:
    """Read one MeterValues sample set into (voltage, current, power, kWh, soc).

    Pulled out of the handler so it can be tested against the payloads real
    chargers actually send, which is how the bug below went unnoticed: the
    handler needs a database session and a live websocket to exercise, so
    nobody ever ran a reading through it.

    OCPP 1.6 makes measurand optional and defines the default as
    Energy.Active.Import.Register, with Wh as the default unit. Voltality's
    test charger sends exactly that bare form, {"value": "431"} and nothing
    else. We required the field to be present, so every such reading was
    discarded: session 449 sent 22 over 21 minutes and stored energy on none of
    them, and the kWh only appeared at StopTransaction. The 2.0.1 handler had
    always applied the default.
    """
    voltage = current = power = total_kwh = soc = None

    for sv in sampled_value or []:
        try:
            value = float(sv.get('value', 0) or 0)
        except (ValueError, TypeError):
            value = 0.0
        measurand = sv.get('measurand') or 'Energy.Active.Import.Register'
        # Chargers send power in W or kW and energy in Wh or kWh. Respect the
        # unit so what we store is always kW and kWh.
        unit = (sv.get('unit') or '').strip()

        if measurand == 'Voltage':
            voltage = value
        elif measurand == 'Current.Import':
            current = value
        elif measurand == 'Power.Active.Import':
            # If the unit is absent, infer from magnitude: anything over 1000
            # is almost certainly watts.
            if unit.lower() == 'w' or (not unit and value > 1000):
                power = value / 1000.0
            else:
                power = value
        elif measurand == 'Energy.Active.Import.Register':
            total_kwh = value if unit.lower() == 'kwh' else value / 1000.0
        elif measurand == 'SoC':
            # Clamped: a charger with no vehicle sometimes reports a
            # placeholder outside 0-100.
            if 0 <= value <= 100:
                soc = value

    return voltage, current, power, total_kwh, soc


def _charger_ts_to_myt(value, fallback=None):
    """Normalise a charger's timestamp to Malaysia wall time.

    Chargers disagree about what "Z" means. DC3001 sends local time with a Z
    suffix; the Gresgying 2.0.1 unit sends genuine UTC. Storing either verbatim
    put two different zones in one column, which is how sessions ended up with
    a stop eight hours before their start.

    A live message is minutes old, so compare the parsed value against both
    readings of now and take whichever it is closer to. Anything far from both
    is a message the charger queued while offline; keep it as sent rather than
    inventing a correction.
    """
    if not value:
        return fallback if fallback is not None else _now_myt()
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return fallback if fallback is not None else _now_myt()

    naive = parsed.replace(tzinfo=None) if parsed.tzinfo else parsed
    as_utc = naive + _MYT_OFFSET      # charger meant UTC → shift to MYT
    as_local = naive                  # charger meant local time already

    now = _now_myt()
    if abs((as_utc - now).total_seconds()) <= abs((as_local - now).total_seconds()):
        return as_utc
    return as_local


# ─── Connector status ────────────────────────────────────────────────────
# How usable each socket state is, best first. charger.availability is the
# best socket the station has, so one faulted gun does not take a working
# station off the map.
_CONNECTOR_RANK = {'available': 0, 'preparing': 1, 'charging': 2,
                   'finishing': 3, 'reserved': 4, 'unavailable': 5,
                   'faulted': 6, 'unknown': 7}


def parse_connector_status(raw):
    """Read the chargers.connector_status JSON column into a dict."""
    if not raw:
        return {}
    try:
        return json.loads(raw) or {}
    except Exception:
        return {}


def best_connector_availability(conn_map):
    """The most usable socket in the map, or None if there are no sockets."""
    return min(conn_map.values(),
               key=lambda s: _CONNECTOR_RANK.get(s, 7), default=None)


def is_phantom_connector(charger, connector_id):
    """True when the charger reports a gun the operator says it does not have.

    Only trusted once connectors_locked is set — an unlocked charger is still
    allowed to teach us how many guns it has.
    """
    if not connector_id or connector_id < 1:
        return False
    if not bool(getattr(charger, "connectors_locked", False)):
        return False
    return connector_id > (charger.number_of_connectors or 1)


def forget_phantom_connector(charger, connector_id):
    """Erase a phantom gun's leftover status and re-derive availability.

    The phantom was recorded before it was recognised as one: DC3001 carried
    {"1": "available", "2": "faulted"} long after its count was locked to 1,
    and the station showed as faulted on the map. Returns True if the row
    changed.
    """
    conn_map = parse_connector_status(charger.connector_status)
    if str(connector_id) not in conn_map:
        return False
    conn_map.pop(str(connector_id))
    charger.connector_status = json.dumps(conn_map)
    best = best_connector_availability(conn_map)
    if best:
        charger.availability = best
    return True


# ─── Globals ─────────────────────────────────────────────────────────────
# Active charger WebSocket connections (charge_point_id → ChargePoint instance)
# Used by API to send RemoteStart, UpdateFirmware, etc. to connected chargers
active_charge_points: Dict[str, 'ChargePoint'] = {}
# Track the asyncio Task running each ChargePoint's message loop.
# Needed so force_close_charge_point() can cancel the loop — otherwise
# ws.close() alone doesn't always tear down the running cp.start() coroutine,
# and the "zombie" task keeps processing Heartbeats (updating DB) without
# the ChargePoint being in active_charge_points (so RemoteStart fails).
connection_tasks: Dict[str, "asyncio.Task"] = {}
# Per-charger mismatch counter for the healer's auto-recovery — increments
# each healer cycle the charger appears in pool/heartbeat mismatch state,
# resets when state is consistent. Auto-recovery fires at threshold.
_mismatch_strikes: Dict[str, int] = {}

# Reference to the FastAPI (main) event loop.
# Set by api.py startup handler. Used by the scheduled charging worker
# — which runs inside the OCPP background-thread loop — to dispatch
# ChargePoint.call() requests onto the same loop that API handlers use
# (ChargePoint's internal Queue/Lock get bound to whichever loop first
# touches them; the API binds them to its loop, so cross-loop calls
# from the worker would otherwise raise "bound to a different event loop").
API_LOOP: Optional[asyncio.AbstractEventLoop] = None

# Recent firmware events (last 50) — shared with API layer
firmware_events: List[Dict] = []

def _add_firmware_event(charger_id: str, status: str, firmware_version: str = ""):
    """Store a firmware event so the dashboard can poll and show toast."""
    from datetime import datetime, timezone, timedelta
    myt = timezone(timedelta(hours=8))
    firmware_events.append({
        "charger_id": charger_id,
        "status": status,
        "firmware_version": firmware_version,
        "timestamp": datetime.now(myt).isoformat(),
    })
    # Keep only last 50 events
    if len(firmware_events) > 50:
        firmware_events.pop(0)
# Charge point ID format: alphanumeric, dots, underscores, colons, hyphens; 3–64 chars
_CP_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{3,64}$")

# id_tags we have just asked a charger to start with, keyed by
# (charge_point_id, id_tag) and holding the moment the pass expires.
#
# A charger that receives RemoteStartTransaction may still send Authorize for
# the tag before it opens the transaction, and the answer has to be yes: we
# issued that tag ourselves a second earlier. Without this, a roaming start
# was accepted as a command and then refused as a card. On 2026-11-25, with
# Voltality live, their token `dc39aef7a92s73dn2590` was blocked three
# seconds after we asked the charger to start with it, and the car never
# charged while the partner was told ACCEPTED.
#
# Short-lived on purpose. The pass covers the handshake that follows our own
# command, not a tag anybody may present later.
_REMOTE_START_TAGS: Dict[tuple, float] = {}
_REMOTE_START_TTL_SECONDS = 180

# Transactions we have asked a charger to stop, keyed by
# (charge_point_id, transaction_id).
#
# OCPP 1.6 gives a reason on StopTransaction, but DC3001's firmware answers
# "Other" whether the driver ended the charge from the car or the charger
# decided by itself, so the reason alone cannot say who stopped it. Whether
# *we* asked is something only this process knows, and only while the stop
# is in flight, so it is recorded here and read once when the charger
# reports back.
_REMOTE_STOP_TXNS: Dict[tuple, float] = {}
_REMOTE_STOP_TTL_SECONDS = 300


def _remember_remote_stop(cp_id: str, transaction_id) -> None:
    """Note that the platform, not the driver, asked for this stop."""
    if not cp_id or transaction_id is None:
        return
    now = time.time()
    for key, expires in list(_REMOTE_STOP_TXNS.items()):
        if expires <= now:
            _REMOTE_STOP_TXNS.pop(key, None)
    _REMOTE_STOP_TXNS[(cp_id, int(transaction_id))] = now + _REMOTE_STOP_TTL_SECONDS


def _was_remote_stop(cp_id: str, transaction_id) -> bool:
    if transaction_id is None:
        return False
    key = (cp_id, int(transaction_id))
    expires = _REMOTE_STOP_TXNS.get(key)
    if expires is None:
        return False
    if expires <= time.time():
        _REMOTE_STOP_TXNS.pop(key, None)
        return False
    return True


def stop_initiator(cp_id: str, transaction_id, reason: Optional[str]) -> str:
    """Who ended the charge, from the reason plus what we know we asked for.

    The reason on its own is not enough. Voltality's live test on 2026-11-25
    ended two charges from the car and DC3001 reported "Other" for both,
    which is also what it reports when it simply finishes. The dashboard
    showed "reason: other" and told the operator nothing.

    `Remote` and a stop we issued are the platform. `Local` is somebody at
    the unit. `EVDisconnected` is the cable or the car. Anything else, when
    we did not ask, is the vehicle ending its own charge, which is the case
    that used to be invisible.
    """
    r = (reason or "").strip()
    if r == "Remote" or _was_remote_stop(cp_id, transaction_id):
        return "platform"
    if r == "Local":
        return "charger"
    if r == "EVDisconnected":
        return "vehicle"
    if r in ("PowerLoss", "EmergencyStop", "ImmediateReset", "HardReset",
             "SoftReset", "Reboot", "DeAuthorized", "QuotaReached",
             "NeverStarted"):
        return "charger"
    return "vehicle"


def _remember_remote_start(cp_id: str, id_tag: str) -> None:
    """Vouch for an id_tag we are about to send to a charger."""
    if not cp_id or not id_tag:
        return
    now = time.time()
    for key, expires in list(_REMOTE_START_TAGS.items()):
        if expires <= now:
            _REMOTE_START_TAGS.pop(key, None)
    _REMOTE_START_TAGS[(cp_id, id_tag)] = now + _REMOTE_START_TTL_SECONDS


def _is_our_remote_start(cp_id: str, id_tag: str) -> bool:
    """Whether this charger is asking about a tag we just sent it."""
    expires = _REMOTE_START_TAGS.get((cp_id, id_tag))
    if expires is None:
        return False
    if expires <= time.time():
        _REMOTE_START_TAGS.pop((cp_id, id_tag), None)
        return False
    return True


def _parse_token_map(raw_tokens: str) -> Dict[str, str]:
    """
    Parse OCPP charger token map from env:
    OCPP_CHARGER_TOKENS="CP001:tokenA,CP002:tokenB"
    """
    token_map: Dict[str, str] = {}
    if not raw_tokens:
        return token_map
    for pair in raw_tokens.split(","):
        item = pair.strip()
        if not item or ":" not in item:
            continue
        cp_id, token = item.split(":", 1)
        cp_id = cp_id.strip()
        token = token.strip()
        if cp_id and token:
            token_map[cp_id] = token
    return token_map


def _extract_ws_token(
    websocket: Any, raw_path: str, expected_identity: Optional[str] = None
) -> Optional[str]:
    """Extract the charger's token from the handshake.

    Accepts several shapes because chargers differ: a query parameter, a
    vendor header, a Bearer token, and HTTP Basic — the last being what the
    OCPP 2.0.1 security profiles actually mandate. `expected_identity` is the
    charge point id from the URL, used to reject Basic credentials presented
    under a different name.
    """
    # 1) Query string: ws://host:9000/CP001?token=xxx
    # Note: MicroOcpp may append /charge_point_id to path, giving token=xxx/CP001
    token = None
    if "?" in raw_path:
        query = raw_path.split("?", 1)[1]
        parsed = parse_qs(query, keep_blank_values=False)
        values = parsed.get("token")
        if values:
            raw_val = values[0].strip()
            # If token value contains "/" (e.g. "token123/ESP32-CP-01"), use only the token part
            if "/" in raw_val:
                token = raw_val.split("/", 1)[0].strip()
            else:
                token = raw_val
    if token:
        return token

    # 2) Header: X-CP-Token: xxx (websockets 12+: request.headers; legacy: request_headers)
    headers = None
    req = getattr(websocket, "request", None)
    if req and hasattr(req, "headers"):
        headers = req.headers
    if not headers:
        headers = getattr(websocket, "request_headers", None)
    if headers:
        x_cp_token = headers.get("X-CP-Token")
        if x_cp_token:
            return x_cp_token.strip()

        # 3) Authorization: Bearer xxx
        auth_header = headers.get("Authorization")
        if auth_header and auth_header.lower().startswith("bearer "):
            return auth_header[7:].strip()

        # 4) Authorization: Basic base64(identity:password)
        #    This is what OCPP 2.0.1 security profiles 1 and 2 actually
        #    specify: the charge point identity as the username and its
        #    configured BasicAuthPassword as the password. A charger built to
        #    the spec sends only this, so without it a by-the-book 2.0.1 unit
        #    is rejected at the handshake no matter how the token is set up.
        #    The password is the token; the username is checked against the
        #    identity in the URL so a per-charger token cannot be replayed
        #    under someone else's name.
        if auth_header and auth_header.lower().startswith("basic "):
            try:
                decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8", "strict")
            except Exception:
                logger.warning("Malformed Basic credentials in OCPP handshake")
                return None
            identity, _, password = decoded.partition(":")
            # The spec says the username is the charge point identity, but
            # vendors disagree: an AION unit sends its model string
            # ("HC-AION7KW-1010") while the URL carries the serial. Rejecting
            # on that mismatch would lock out working hardware, and it buys
            # nothing — the expected token is looked up by the id in the URL,
            # so one charger's password cannot authenticate as another
            # regardless of what username accompanies it. Note it and move on;
            # the password is what authenticates.
            if expected_identity and identity and identity != expected_identity:
                logger.warning(
                    "OCPP Basic auth username %r differs from charge point %r "
                    "(accepted — the password is what is checked)",
                    identity, expected_identity,
                )
            return password.strip() or None
    return None

def _auth_method_used(websocket: Any, raw_path: str) -> str:
    """Name how the charger presented credentials, for the observation log.

    Which mechanism a charger uses decides whether enforcement can be turned
    on for it, so the log has to say more than pass/fail. Basic is the one the
    OCPP security profiles mandate; the others are tolerated for older units.
    """
    if "?" in raw_path and "token=" in raw_path.split("?", 1)[1]:
        return "query-string"

    headers = None
    req = getattr(websocket, "request", None)
    if req and hasattr(req, "headers"):
        headers = req.headers
    if not headers:
        headers = getattr(websocket, "request_headers", None)
    if headers:
        if headers.get("X-CP-Token"):
            return "X-CP-Token header"
        auth = headers.get("Authorization") or ""
        low = auth.lower()
        if low.startswith("basic "):
            return "HTTP Basic (OCPP security profile)"
        if low.startswith("bearer "):
            return "Bearer header"
    return "none"


def _ocpi_push(kind, ref):
    """Hand a change to the OCPI push queue, never raising into OCPP.

    Roaming data going stale is a nuisance. A charger losing its session
    because a partner's API misbehaved is not, so nothing here is allowed to
    propagate.
    """
    try:
        from ocpi.push import enqueue
        enqueue(kind, ref)
    except Exception as e:
        logger.debug("[ocpi-push] enqueue %s %s skipped: %s", kind, ref, e)


def utc_now_iso_z() -> str:
    """Genuine UTC with a Z suffix, as OCPP requires for currentTime.

    This used to return Malaysia time with a +08:00 offset, on the theory that
    it would make the charger's own screen read local time. It did the
    opposite: the charger takes the value as UTC, ignores the offset, and adds
    its configured zone on top — so DC3001 displayed 23:19 when it was 16:19,
    and every timestamp it sent back carried local time under a Z suffix. We
    had taught it the wrong convention, and then had to guess the zone of
    everything it told us.

    Send UTC. What the screen shows is then the charger's own timezone setting,
    which is where that belongs.
    """
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ─── ChargePoint: OCPP 1.6 Message Handlers (Inbound) ─────────────────────
# Handles: BootNotification, Authorize, StatusNotification, StartTransaction,
#          StopTransaction, MeterValues, Heartbeat, FirmwareStatusNotification,
#          DiagnosticsStatusNotification
class ChargePoint(cp):
    # active_charge_points can now hold 1.6 or 2.0.1 handlers. Callers that
    # care which protocol they are talking to check this.
    ocpp_version = "1.6"

    def __init__(self, id, connection):
        super().__init__(id, connection)
        self.db = SessionLocal()
    
    def __del__(self):
        if hasattr(self, 'db'):
            self.db.close()
    
    @on('BootNotification')
    async def on_boot_notification(self, charge_point_model: str, charge_point_vendor: str, **kwargs):
        """Handle BootNotification from charging station"""
        logger.info(f"BootNotification received from {self.id}")
        try:
            # Get or create charger
            charger = self.db.query(Charger).filter(Charger.charge_point_id == self.id).first()
            
            if not charger:
                charger = Charger(
                    charge_point_id=self.id,
                    vendor=charge_point_vendor,
                    model=charge_point_model,
                    firmware_version=kwargs.get('firmware_version', 'Unknown'),
                    status="online",
                    ocpp_version=self.ocpp_version,
                    last_heartbeat=_utcnow()
                )
                self.db.add(charger)
            else:
                charger.vendor = charge_point_vendor
                charger.model = charge_point_model
                charger.firmware_version = kwargs.get('firmware_version', charger.firmware_version)
                charger.status = "online"
                # on_connect also records this, but a charger seen for the very
                # first time has no row until right here.
                charger.ocpp_version = self.ocpp_version
                charger.last_heartbeat = _utcnow()

                
                # BootNotification means charger just rebooted — any active/pending sessions
                # from before the reboot are orphaned (StopTransaction was never received).
                # Close them now using the last known meter value as final energy reading.
                orphaned = self.db.query(ChargingSession).filter(
                        ChargingSession.charger_id == charger.id,
                    ChargingSession.status.in_(['active', 'pending'])
                    ).all()
                    
                if orphaned:
                    now = _now_myt()
                    for s in orphaned:
                        last_meter = (
                            self.db.query(MeterValue)
                            .filter(MeterValue.transaction_id == s.transaction_id)
                            .order_by(desc(MeterValue.timestamp))
                            .first()
                        )
                        # The stored reading is the charger's cumulative register,
                        # so the session's delivery is the distance from where it
                        # opened. Taking the register raw billed the meter's whole
                        # life to one interrupted session.
                        if last_meter and last_meter.total_kwh is not None:
                            if s.meter_start is not None:
                                final_energy = max(0.0, last_meter.total_kwh - s.meter_start / 1000.0)
                            else:
                                final_energy = float(s.energy_consumed or 0.0)
                        else:
                            final_energy = float(s.energy_consumed or 0.0)
                        s.status = "interrupted"
                        s.stop_time = now
                        s.energy_consumed = final_energy
                        logger.warning(
                            f"Orphan session {s.id} (tx={s.transaction_id}) closed on charger reboot — "
                            f"energy={final_energy:.3f} kWh"
                        )
                    charger.availability = "available"
                    logger.info(f"Charger {self.id} rebooted — closed {len(orphaned)} orphan session(s)")
            
            # The SIM, if the charger has one. Only written when present: a
            # boot that leaves the fields out says nothing about the SIM being
            # gone, and plenty of firmware never sends them. See connectivity.py.
            if kwargs.get('iccid'):
                charger.iccid = str(kwargs['iccid']).strip()[:32]
            if kwargs.get('imsi'):
                charger.imsi = str(kwargs['imsi']).strip()[:20]
            # A reboot is part of the link's story: the log shows a charger that
            # restarts every night at the same minute, which is otherwise
            # indistinguishable from a network drop.
            record_connectivity_event(
                self.id, "boot",
                detail=f"{charge_point_vendor} {charge_point_model}, firmware {kwargs.get('firmware_version') or '?'}",
            )

            # Auto-populate max_power_kw from model name if not manually set (e.g. "30kW" → 30.0)
            if charger.max_power_kw is None and charge_point_model:
                match = re.search(r'(\d+\.?\d*)\s*kw', charge_point_model, re.IGNORECASE)
                if match:
                    charger.max_power_kw = float(match.group(1))

            # Auto-infer connector_type from power if not manually set (>22kW = DC CCS2, else AC Type 2)
            if charger.connector_type is None and charger.max_power_kw is not None:
                charger.connector_type = "CCS2" if charger.max_power_kw > 22 else "Type 2"

            self.db.commit()

            # Edge sync → push charger info to VPS
            if _sync:
                _sync.sync_charger(
                    self.id,
                    status="online",
                    availability=charger.availability or "available",
                    vendor=charger.vendor,
                    model=charger.model,
                    firmware_version=charger.firmware_version,
                    connector_type=charger.connector_type,
                    max_power_kw=charger.max_power_kw,
                    number_of_connectors=charger.number_of_connectors,
                    last_heartbeat=utc_now_iso_z(),
                )

            # Get charger configuration for heartbeat interval
            # Cap at 30s so ESP32 sends heartbeats frequently - DB default 7200 causes "offline" after 90s
            raw_interval = getattr(charger, 'heartbeat_interval', None) or 10
            heartbeat_interval = min(int(raw_interval), 30)
            
            return call_result.BootNotification(
                current_time=utc_now_iso_z(),
                interval=heartbeat_interval,
                status=RegistrationStatus.accepted
            )
        except Exception as e:
            logger.error(f"Error in BootNotification handler for {self.id}: {e}", exc_info=True)
            try:
                self.db.rollback()
            except Exception:
                pass
            return call_result.BootNotification(
                current_time=utc_now_iso_z(),
                interval=30,
                status=RegistrationStatus.accepted
            )

    @on('Authorize')
    async def on_authorize(self, id_tag: str, **kwargs):
        """
        Handle Authorize from charger — when user taps RFID card locally.
        Returns Accepted/Blocked based on id_tag validation.
        Without this handler, chargers requiring CSMS auth would reject local RFID taps.
        """
        logger.info(f"Authorize received from {self.id}: id_tag={id_tag}")
        try:
            # A charger nobody has assigned to a fleet cannot bill anyone, so
            # it does not charge. This sits above every accept below, the
            # blanket ones included: the point is that an uncommissioned
            # charger gives energy away to no invoice, and a shortcut that
            # accepts APP_USER before this check would do exactly that.
            #
            # Only a brand-new charger is in this state. Every charger in the
            # field has a tenant, so nothing already installed is affected.
            charger = self.db.query(Charger).filter(
                Charger.charge_point_id == self.id).first()
            if charger is not None and not tenant_is_assigned(charger):
                logger.warning(
                    "Authorize REJECTED for %s: charger has no tenant assigned. "
                    "Assign one in the dashboard before it can charge.", self.id)
                return call_result.Authorize(
                    id_tag_info={"status": AuthorizationStatus.blocked})

            # Known app-initiated id_tags (RemoteStart flow) — always accept
            if id_tag in ("APP_USER", "DASHBOARD_USER", "LOCAL_CHARGING", ""):
                return call_result.Authorize(id_tag_info={"status": AuthorizationStatus.accepted})

            # A tag we handed this charger ourselves, moments ago, in a
            # RemoteStartTransaction. A roaming partner's token is none of the
            # shapes below, so without this it falls through to Blocked and
            # the charge the partner asked for never begins.
            if _is_our_remote_start(self.id, id_tag):
                logger.info(
                    "Authorize accepted for %s: id_tag=%r is our own remote start",
                    self.id, id_tag)
                return call_result.Authorize(id_tag_info={"status": AuthorizationStatus.accepted})

            # quick-pay / terminal-kiosk id_tag format is "PAY{txn.id}".
            # Accept it only if there's a matching successful PaymentTransaction
            # for THIS charger — so a leaked tag from another site can't be reused.
            if id_tag and id_tag.startswith("PAY") and id_tag[3:].isdigit():
                pay_id = int(id_tag[3:])
                txn = self.db.query(PaymentTransaction).filter(
                    PaymentTransaction.id == pay_id,
                    PaymentTransaction.status == "success",
                    PaymentTransaction.charger_id == self.id,
                ).first()
                if txn:
                    return call_result.Authorize(id_tag_info={"status": AuthorizationStatus.accepted})
                logger.warning(f"Authorize: id_tag={id_tag!r} has no matching paid txn for {self.id}")

            # Numeric id_tag may be user_id from app
            if id_tag and id_tag.isdigit():
                user = self.db.query(User).filter(User.id == int(id_tag), User.is_active == True).first()
                if user:
                    return call_result.Authorize(id_tag_info={"status": AuthorizationStatus.accepted})

            # Unknown id_tag — block. Add RFID cards via admin dashboard to whitelist.
            logger.warning(f"Authorize BLOCKED unknown id_tag={id_tag!r} on charger {self.id}")
            return call_result.Authorize(id_tag_info={"status": AuthorizationStatus.blocked})
        except Exception as e:
            logger.error(f"Error in Authorize handler for {self.id}: {e}", exc_info=True)
            return call_result.Authorize(id_tag_info={"status": AuthorizationStatus.blocked})

    @on('StatusNotification')
    async def on_status_notification(self, connector_id: int, error_code: str, status: str, **kwargs):
        """Handle StatusNotification from charging station"""
        try:
            logger.info(f"StatusNotification from {self.id}: connector {connector_id}, status: {status}, error: {error_code}")
            
            charger = self.db.query(Charger).filter(Charger.charge_point_id == self.id).first()
            if not charger:
                logger.warning(f"StatusNotification received for unknown charger {self.id}")
                return call_result.StatusNotification()

            # OCPP: connector 0 = the charge point as a whole; connector >=1 =
            # the actual socket where the gun plugs in. A connector-0
            # "Available" only means the station box is operable — it must NOT
            # overwrite the socket's real status (Preparing / Charging), or the
            # app sees a charger as "available" while a gun is already plugged
            # in. Skip availability update for connector-0 "Available".
            if connector_id == 0 and status == 'Available':
                charger.last_heartbeat = _utcnow()
                charger.status = 'online'
                try:
                    self.db.commit()
                except Exception as e:
                    logger.error(f"Error committing connector-0 StatusNotification for {self.id}: {e}")
                    self.db.rollback()
                return call_result.StatusNotification()

            # A charger can announce a gun it does not physically have. DC3001
            # has one gun but reports a second connector as Faulted on every
            # status sweep, and that report must change nothing: not
            # availability, not connector_status, not the fault log.
            #
            # This has to run before the availability update below. The first
            # version of the check sat further down and only skipped the
            # connector_status write — by then availability was already
            # 'faulted' and the whole station showed red on the map while its
            # real gun sat available.
            if is_phantom_connector(charger, connector_id):
                logger.info(
                    f"[{self.id}] ignoring connector {connector_id}: only "
                    f"{charger.number_of_connectors or 1} declared and the "
                    f"count is locked"
                )
                # Clear whatever the phantom recorded before it was pinned, so
                # a stale status cannot outlive the lock.
                forget_phantom_connector(charger, connector_id)
                charger.last_heartbeat = _utcnow()
                charger.status = 'online'
                try:
                    self.db.commit()
                except Exception as e:
                    logger.error(f"Error committing phantom-connector StatusNotification for {self.id}: {e}")
                    self.db.rollback()
                return call_result.StatusNotification()

            # Map OCPP status to our availability status
            # If connector is "Charging", set availability to "charging" (charger might be charging locally)
            status_map = {
                'Available': 'available',
                'Preparing': 'preparing',
                'Charging': 'charging',   # Set to charging if connector status is Charging
                'SuspendedEVSE': 'preparing',
                'SuspendedEV': 'preparing',
                # Finishing is not Preparing. Both mean "plugged in, not
                # charging", but they call for opposite actions: from Preparing
                # a charge can be started, while Finishing needs the cable
                # pulled before the connector will accept anything. Collapsing
                # them showed a green Start button on a connector the charger
                # was about to refuse — which is exactly what DC3001 did on
                # 17 August. The rank table below already expects "finishing".
                'Finishing': 'finishing',
                'Reserved': 'unavailable',
                'Unavailable': 'unavailable',
                'Faulted': 'faulted'
            }
            
            # ── Idle-fee detection ────────────────────────────────────────
            # When the connector leaves "Charging" but the plug is still in
            # (Suspended* / Finishing), the EV has finished drawing power —
            # mark the active session's charge_complete_at + idle_started_at
            # so settlement can later compute the post-grace idle penalty.
            # When the plug is physically removed (Available), stamp it too
            # in case we missed the in-between state.
            if status in ('SuspendedEV', 'SuspendedEVSE', 'Finishing', 'Available'):
                try:
                    open_session = (
                        self.db.query(ChargingSession)
                        .filter(
                            ChargingSession.charger_id == charger.id,
                            ChargingSession.status == 'active',
                            ChargingSession.transaction_id > 0,
                            ChargingSession.charge_complete_at.is_(None),
                        )
                        .first()
                    )
                    if open_session:
                        # Must be the session clock: the idle fee is billed from
                        # stop_time - idle_started_at, and stop_time is Malaysia
                        # wall time. Starting the timer in UTC made every session
                        # look eight hours idle — 480 chargeable minutes deducted
                        # from the customer's refund before they had moved the car.
                        now = _now_myt()
                        open_session.charge_complete_at = now
                        open_session.idle_started_at = now
                        logger.info(
                            f"[idle-fee] {self.id}: charge complete "
                            f"(status={status}) — session {open_session.transaction_id}, "
                            f"idle timer started"
                        )
                except Exception as e:
                    logger.error(f"[idle-fee] failed to mark charge_complete_at for {self.id}: {e}")

            # ── Unplug detection ──────────────────────────────────────────
            # "Available" is the only signal we get that the cable actually
            # came out. A session stopped from the app or by a roaming partner
            # has already closed by now, so this is where its idle figure is
            # settled and where its CDR becomes issuable.
            if status == 'Available':
                _settled = None
                try:
                    # Bill to the instant the charger says the cable came out,
                    # not to the instant its message reached us. The two differ
                    # by however long the report took, and because idle rounds
                    # up to a whole block, a few seconds of lag can add a block
                    # the driver did not earn.
                    _unplugged_at = _charger_ts_to_myt(kwargs.get('timestamp'))
                    _settled = idle_billing.settle_unplug(
                        self.db, charger, now=_unplugged_at
                    )
                    if _settled is not None:
                        self.db.commit()
                        logger.info(
                            f"[idle-fee] {self.id}: unplugged — session "
                            f"{_settled.transaction_id}, idle={_settled.idle_minutes} min"
                        )
                except Exception as e:
                    self.db.rollback()
                    logger.error(f"[idle-fee] failed to mark unplug for {self.id}: {e}")
                # Outside the try: a failed push must not look like a failed
                # settlement, and the row is already committed either way.
                if _settled is not None:
                    _ocpi_push("session", _settled.id)
                    _ocpi_push("cdr", _settled.id)

            # Update availability based on actual connector status
            # Only set to "charging" if connector status is actually "Charging"
            if status == 'Charging':
                # Set availability to charging
                charger.availability = 'charging'
                # Check if we have an active session, if not, create one (charger might be charging locally)
                try:
                    active_session = self.db.query(ChargingSession).filter(
                        ChargingSession.charger_id == charger.id,
                        ChargingSession.status == 'active'
                    ).first()
                    
                    if not active_session:
                        # Charger is charging but no session exists - might be local charging
                        # Don't create session here - wait for StartTransaction
                        # Just update availability to charging
                        logger.info(f"Charger {self.id} is charging but no active session found. Will wait for StartTransaction.")
                        # Don't create placeholder session - it causes database conflicts
                        # Session will be created when StartTransaction is received
                except Exception as e:
                    logger.error(f"Error checking sessions for charger {self.id}: {e}", exc_info=True)
                    # Don't fail the StatusNotification - just log the error
            else:
                # For other statuses (Available, Preparing, etc.), sync availability with actual charger state
                # IMPORTANT: Trust the charger's actual status, not just database sessions
                # If charger says "Available" or "Preparing", it's not charging - sync accordingly
                try:
                    active_session = self.db.query(ChargingSession).filter(
                        ChargingSession.charger_id == charger.id,
                        ChargingSession.status == 'active',
                        ChargingSession.transaction_id > 0  # Only consider valid sessions
                    ).first()
                    
                    # Sync availability with actual charger status
                    # If charger status is "Available" or "Preparing", charger is NOT charging
                    # Update availability to match actual state, even if we have an active session
                    # (The session might be stale from before disconnect)
                    new_availability = status_map.get(status, 'unknown')
                    
                    if status in ['Available', 'Preparing']:
                        # Charger says it's NOT charging - trust the device (source of truth)
                        # Don't keep 'charging' based on stale session - user may have stopped locally
                        charger.availability = new_availability
                        if active_session:
                            logger.info(
                                f"Charger {self.id} reports '{status}' - completing stale session "
                                f"{active_session.transaction_id} (charger stopped charging)"
                            )
                            active_session.status = 'completed'
                            active_session.stop_time = _now_myt()  # session clock is MYT wall time, not UTC
                    else:
                        # Other statuses (Unavailable, Faulted, etc.) - update availability
                        charger.availability = new_availability
                    
                    # Clear placeholder sessions (transaction_id = 0 or negative) if charger is not charging
                    #
                    # Not on SuspendedEV / SuspendedEVSE. A connector only
                    # reports those inside a transaction, so they mean the
                    # start we asked for is under way, not that it failed.
                    # AION E7 units send SuspendedEV a few seconds before
                    # their StartTransaction. Clearing the placeholder then
                    # told the partner app its session was over with 0 kWh
                    # while the car charged on, and the real session lost the
                    # paid quota the placeholder was carrying (2026-10-10).
                    try:
                        placeholder_sessions = [] if status in ('SuspendedEV', 'SuspendedEVSE') else self.db.query(ChargingSession).filter(
                            ChargingSession.charger_id == charger.id,
                            ChargingSession.status.in_(['active', 'pending']),
                            ChargingSession.transaction_id <= 0  # Clear both 0 and negative transaction_ids
                        ).all()
                        for session in placeholder_sessions:
                            session.status = 'completed'
                            session.stop_time = _now_myt()  # session clock is MYT wall time, not UTC
                            logger.info(f"Cleared placeholder session (transaction_id={session.transaction_id}) for charger {self.id}")
                    except Exception as e:
                        logger.error(f"Error clearing placeholder sessions for charger {self.id}: {e}", exc_info=True)
                        self.db.rollback()
                except Exception as e:
                    logger.error(f"Error checking sessions for charger {self.id}: {e}", exc_info=True)
                    # Fallback: use simple status mapping when error occurs
                    charger.availability = status_map.get(status, 'unknown')

            # ── Per-connector status tracking ──────────────────────────────
            # connector >=1 = individual sockets. Track each socket separately
            # so a multi-connector charger (e.g. a DC unit with 2 guns) is
            # represented correctly, then derive charger.availability as the
            # best (most usable) socket — a free socket keeps the charger
            # usable even if another socket is faulted.
            try:
                conn_map = parse_connector_status(charger.connector_status)
                locked = bool(getattr(charger, "connectors_locked", False))

                # Phantom guns already returned above, so anything reaching
                # here is a socket the operator agrees exists.
                if connector_id and connector_id >= 1:
                    conn_map[str(connector_id)] = status_map.get(status, 'unknown')
                    charger.connector_status = json.dumps(conn_map)
                    # Let the charger declare its own gun count. Without this the
                    # column keeps its default of 1 and /charging/start rejects
                    # any connector_id > 1 — a 2-gun DC unit looks single-gun.
                    # Grow only: a socket that stops reporting for a while must
                    # not shrink the count and lock the operator out of it.
                    try:
                        highest = max(int(k) for k in conn_map if str(k).isdigit())
                        if locked:
                            pass  # operator has pinned the count
                        elif highest > (charger.number_of_connectors or 1):
                            charger.number_of_connectors = highest
                            logger.info(
                                f"[{self.id}] connector count raised to {highest} "
                                f"(reported connectors: {sorted(conn_map)})"
                            )
                    except ValueError:
                        pass
                    best = best_connector_availability(conn_map)
                    if best:
                        charger.availability = best
            except Exception as e:
                logger.error(f"Error updating per-connector status for {self.id}: {e}")

            charger.last_heartbeat = _utcnow()
            charger.status = 'online'  # Update status to online when we receive StatusNotification
            
            # Handle faults
            if error_code and error_code != 'NoError':
                fault_type_map = {
                    'OverCurrentFailure': 'overcurrent',
                    'GroundFailure': 'ground_fault',
                    'OtherError': 'cp_error'
                }
                fault_type = fault_type_map.get(error_code, 'cp_error')
                
                # Check if fault already exists and is not cleared
                existing_fault = self.db.query(Fault).filter(
                    Fault.charger_id == charger.id,
                    Fault.fault_type == fault_type,
                    Fault.cleared == False
                ).first()
                
                if not existing_fault:
                    fault = Fault(
                        charger_id=charger.id,
                        fault_type=fault_type,
                        message=f"Error code: {error_code}, Status: {status}",
                        timestamp=_utcnow()
                    )
                    self.db.add(fault)
            
            # Clear faults if status is not faulted
            if status != 'Faulted' and error_code == 'NoError':
                self.db.query(Fault).filter(
                    Fault.charger_id == charger.id,
                    Fault.cleared == False
                ).update({'cleared': True, 'cleared_at': _utcnow()})
            
            try:
                self.db.commit()
            except Exception as e:
                logger.error(f"Error committing StatusNotification for charger {self.id}: {e}", exc_info=True)
                self.db.rollback()
                # Don't fail the StatusNotification - just log the error
                # Return success response to prevent charger from disconnecting

            # Edge sync → push availability update to VPS
            if _sync:
                _sync.sync_charger(
                    self.id,
                    status="online",
                    availability=charger.availability,
                    last_heartbeat=utc_now_iso_z(),
                )

            # Tell roaming partners the bay changed. enqueue() returns at once,
            # so a slow partner cannot delay this handler.
            _ocpi_push("location", self.id)

            return call_result.StatusNotification()
        except Exception as e:
            logger.error(f"Unexpected error in StatusNotification handler for charger {self.id}: {e}", exc_info=True)
            # Always return success response to prevent InternalError and charger disconnection
            # The error is logged but we don't want to disconnect the charger
            try:
                self.db.rollback()
            except Exception:
                pass
            return call_result.StatusNotification()
    
    @on('StartTransaction')
    async def on_start_transaction(self, connector_id: int, id_tag: str, meter_start: int, timestamp: str, **kwargs):
        """Handle StartTransaction from charging station.
        
        NOTE: In OCPP 1.6, the Central System (server) generates and assigns the
        transaction_id — the charger does NOT provide one in StartTransaction.req.
        We use the session's auto-increment DB id as the transaction_id.
        """
        try:
            charger = self.db.query(Charger).filter(Charger.charge_point_id == self.id).first()
            if charger:
                start_dt = _charger_ts_to_myt(timestamp)
                
                # Check if a pending/active session already exists (created by RemoteStart).
                # Must be scoped to THIS connector: on a multi-gun charger an
                # unscoped lookup lets gun 2's StartTransaction adopt gun 1's
                # live session and overwrite its connector_id, collapsing both
                # guns onto one connector in the session and metering history.
                existing_session = self.db.query(ChargingSession).filter(
                    ChargingSession.charger_id == charger.id,
                    ChargingSession.connector_id == connector_id,
                    ChargingSession.status.in_(["pending", "active"])
                ).order_by(desc(ChargingSession.start_time)).first()
                if existing_session is None:
                    # Fall back to a session whose connector was never recorded
                    # (RemoteStart placeholders, and rows from before this fix).
                    existing_session = self.db.query(ChargingSession).filter(
                        ChargingSession.charger_id == charger.id,
                        ChargingSession.connector_id.is_(None),
                        ChargingSession.status.in_(["pending", "active"])
                    ).order_by(desc(ChargingSession.start_time)).first()
                
                if existing_session:
                    existing_session.status = "active"
                    existing_session.start_time = start_dt
                    existing_session.connector_id = connector_id
                    existing_session.meter_start = meter_start if meter_start is not None else existing_session.meter_start
                    if not existing_session.user_id or existing_session.user_id in ("LOCAL_CHARGING", "DASHBOARD_USER"):
                        existing_session.user_id = id_tag
                    # Assign transaction_id from DB id if not already a valid one
                    if not existing_session.transaction_id or existing_session.transaction_id <= 0:
                        self.db.flush()
                        existing_session.transaction_id = existing_session.id
                    transaction_id = existing_session.transaction_id
                else:
                    # New session — flush to get auto-increment id, use it as transaction_id
                    session = ChargingSession(
                        charger_id=charger.id,
                        transaction_id=0,  # placeholder; will be replaced with DB id below
                        connector_id=connector_id,
                        start_time=start_dt,
                        status="active",
                        user_id=id_tag,
                        meter_start=meter_start,
                    )
                    self.db.add(session)
                    self.db.flush()  # populate session.id
                    session.transaction_id = session.id
                    transaction_id = session.transaction_id
                
                charger.availability = "charging"
                charger.status = "online"
                self.db.commit()

                # Edge sync → push new session to VPS
                if _sync:
                    _sync.sync_session_start(
                        self.id,
                        transaction_id,
                        connector_id=connector_id,
                        start_time=start_dt.isoformat(),
                        meter_start=meter_start,
                        user_id=id_tag,
                    )

                logger.info(f"Charger {self.id} started charging — assigned transaction_id={transaction_id}")

                # `session` is bound only on some branches above, and reading
                # it unbound raised inside the handler, so the charger never
                # got a usable reply and retried StartTransaction forever.
                try:
                    _started = session
                except (NameError, UnboundLocalError):
                    _started = None
                if _started is not None and getattr(_started, "id", None):
                    _ocpi_push("session", _started.id)

                return call_result.StartTransaction(
                    transaction_id=transaction_id,
                    id_tag_info={'status': AuthorizationStatus.accepted}
                )
            
            return call_result.StartTransaction(
                transaction_id=0,
                id_tag_info={'status': AuthorizationStatus.invalid}
            )
        except Exception as e:
            logger.error(f"Error in StartTransaction handler for {self.id}: {e}", exc_info=True)
            try:
                self.db.rollback()
            except Exception:
                pass
            return call_result.StartTransaction(
                transaction_id=0,
                id_tag_info={'status': AuthorizationStatus.accepted}
            )
    
    @on('StopTransaction')
    async def on_stop_transaction(self, transaction_id: int, meter_stop: int, timestamp: str,
                                  id_tag: str = None, **kwargs):
        """Handle StopTransaction from charging station.
        Uses meter_stop (Wh) as authoritative final energy when available for billing accuracy.

        idTag is optional in StopTransaction.req — a charger only sends it when
        the stop was authorised at the unit, and omits it for a remote stop.
        Requiring it here raised a TypeError before any of this ran, so the
        charger got a CallError instead of a StopTransaction.conf and the
        session hung open until the 30-second fallback force-closed it.
        """
        logger.info(f"StopTransaction from {self.id}: transaction {transaction_id}, meter_stop={meter_stop}")
        try:
            session = self.db.query(ChargingSession).filter(
                ChargingSession.transaction_id == transaction_id
            ).first()
            
            if session:
                session.stop_time = _charger_ts_to_myt(timestamp)
                session.status = "completed"
                session.meter_stop = meter_stop
                session.stop_reason = kwargs.get("reason")
                session.stop_initiator = stop_initiator(
                    self.id, transaction_id, kwargs.get("reason"))

                # Use meter_stop for billing accuracy — OCPP spec: meter_stop is authoritative Wh at session end
                if meter_stop is not None:
                    if session.meter_start is not None:
                        session.energy_consumed = (meter_stop - session.meter_start) / 1000.0  # Wh → kWh
                    else:
                        session.energy_consumed = meter_stop / 1000.0  # Fallback: treat as session delta
                    logger.info(f"Session {transaction_id}: energy={session.energy_consumed:.3f} kWh (meter_stop={meter_stop} Wh)")
                # Else keep energy_consumed from MeterValues stream

                self.db.commit()

                # Edge sync → push completed session to VPS
                if _sync:
                    _sync.sync_session_stop(
                        transaction_id,
                        stop_time=session.stop_time.isoformat(),
                        meter_stop=meter_stop,
                        energy_consumed=session.energy_consumed,
                        stop_reason=kwargs.get("reason"),
                        stop_initiator=stop_initiator(
                            self.id, transaction_id, kwargs.get("reason")),
                    )

                # Update charger availability
                charger = self.db.query(Charger).filter(Charger.id == session.charger_id).first()
                if charger:
                    charger.availability = "available"
                    self.db.commit()

                # ── Idle-fee + refund settlement ──────────────────────────
                # If charger has idle_fee enabled and we have a hold_amount on
                # this session, compute energy cost + idle fee, then mark the
                # refund as pending. Actual TNG refund call happens in Phase 5.
                try:
                    # Idle minutes are a property of the charge, not of how it
                    # was paid for. This whole block used to be gated on
                    # hold_amount_rm, so idle time was only ever measured for
                    # prepaid kiosk sessions — a roaming session carried none,
                    # and the total_parking_time we publish over OCPI was always
                    # zero no matter how long the car sat there.
                    if charger and charger.idle_fee_enabled:
                        tariff = float(charger.tariff_per_kwh or 0.10)
                        kwh = float(session.energy_consumed or 0)
                        energy_cost = round(kwh * tariff, 2)

                        # A stop can arrive while the cable is still in — that
                        # is exactly what a remote stop from the app or from a
                        # roaming partner looks like. Start the idle clock here
                        # if the connector never reported Suspended/Finishing,
                        # otherwise the blocked bay accrues nothing at all.
                        if not session.idle_started_at:
                            session.idle_started_at = session.stop_time

                        # Accrues to the unplug, not to stop_time. Still open
                        # at this point for a remote stop, so this figure is
                        # provisional and the Available handler rewrites it.
                        idle_min, idle_fee = idle_billing.finalize_idle(session, charger)

                        # A refund only means something when money was held up
                        # front, which is the kiosk flow. Roaming sessions are
                        # settled by the partner from the CDR.
                        if session.hold_amount_rm:
                            hold = float(session.hold_amount_rm)
                            total = energy_cost + idle_fee
                            # Cap actual at hold (auto-stop should have prevented overrun)
                            if total > hold:
                                logger.warning(
                                    f"[idle-fee] session {transaction_id}: total {total} > hold {hold}, "
                                    f"capping refund at 0"
                                )
                                total = hold
                            refund = round(hold - total, 2)
                            session.refund_amount = Decimal(str(refund))
                            session.refund_status = "pending" if refund > 0 else "not_required"
                            logger.info(
                                f"[idle-fee] session {transaction_id} settled: "
                                f"energy={energy_cost} idle={idle_fee} ({idle_min}min) "
                                f"refund={refund} of hold={hold}"
                            )
                        else:
                            logger.info(
                                f"[idle-fee] session {transaction_id}: energy={energy_cost} "
                                f"idle={idle_fee} ({idle_min}min) — no hold, billed by the partner"
                            )
                        self.db.commit()
                except Exception as e:
                    logger.error(f"[idle-fee] settlement failed for session {transaction_id}: {e}", exc_info=True)

                # Quick-pay / terminal-kiosk post-charge invoice email.
                # Used to correlate via id_tag="PAY{txn.id}", but the kiosk now
                # uses the whitelisted "DASHBOARD_USER" tag (to satisfy chargers
                # like DC3001 that gate on LocalAuthList). Fall back to charger_id
                # + recency to find the originating payment.
                try:
                    txn = None
                    if id_tag and id_tag.startswith("PAY") and id_tag[3:].isdigit():
                        # Legacy path — still supported for any charger that
                        # accepts dynamic tags.
                        txn = self.db.query(PaymentTransaction).filter(
                            PaymentTransaction.id == int(id_tag[3:])
                        ).first()
                    if not txn and charger:
                        # Recency-based lookup: most recent paid charge_payment
                        # txn for this charger. session.start_time is MYT-naive
                        # but paid_at is UTC-naive — to avoid an 8-hour drift
                        # we just take the latest txn in the last 12 hours
                        # using UTC (paid_at's native reference) as the anchor.
                        cutoff = _utcnow() - timedelta(hours=12)
                        txn = (
                            self.db.query(PaymentTransaction)
                            .filter(
                                PaymentTransaction.charger_id == charger.charge_point_id,
                                PaymentTransaction.status == "success",
                                PaymentTransaction.purpose == "charge_payment",
                                PaymentTransaction.paid_at >= cutoff,
                            )
                            .order_by(PaymentTransaction.id.desc())
                            .first()
                        )
                    if True:
                        recipient = (txn.customer_email or txn.user_email) if txn else None
                        if txn and recipient and charger:
                            # Compute duration string
                            if session.start_time and session.stop_time:
                                delta = session.stop_time - session.start_time
                                total = int(delta.total_seconds())
                                hh, rem = divmod(total, 3600)
                                mm, ss = divmod(rem, 60)
                                dur_str = f"{hh:02d}:{mm:02d}:{ss:02d}"
                            else:
                                dur_str = "—"

                            # Local import so module load order doesn't matter
                            from email_service import send_charging_invoice
                            # Deposit/refund flow extras (terminal kiosk).
                            # Only set when this session went through the
                            # hold/refund flow; legacy quick-pay sessions
                            # leave these None → email shows 'Amount paid'.
                            hold_amt = float(session.hold_amount_rm) if session.hold_amount_rm else None
                            energy_cost = None
                            idle_min = int(session.idle_minutes or 0)
                            idle_fee = float(session.idle_fee_amount or 0)
                            refund_amt = float(session.refund_amount) if session.refund_amount is not None else None
                            if hold_amt is not None:
                                tariff = float(charger.tariff_per_kwh or 0.10) if charger else 0.10
                                energy_cost = round(float(session.energy_consumed or 0) * tariff, 2)
                            asyncio.create_task(send_charging_invoice(
                                to_email=recipient,
                                transaction_ref=txn.transaction_ref,
                                charger_id=charger.charge_point_id,
                                connector_id=int(session.connector_id or txn.connector_id or 1),
                                started_at_str=session.start_time.strftime("%Y-%m-%d %H:%M:%S") if session.start_time else "—",
                                stopped_at_str=session.stop_time.strftime("%Y-%m-%d %H:%M:%S") if session.stop_time else "—",
                                duration_str=dur_str,
                                energy_kwh=float(session.energy_consumed or 0),
                                amount_paid=float(txn.amount or 0),
                                stop_reason=kwargs.get("reason") or "Local",
                                hold_amount=hold_amt,
                                energy_cost=energy_cost,
                                idle_minutes=idle_min if idle_min > 0 else None,
                                idle_fee=idle_fee if idle_fee > 0 else None,
                                refund_amount=refund_amt,
                            ))
                            logger.info(
                                f"[invoice] queued post-charge email → {recipient} "
                                f"(txn {txn.transaction_ref}, {session.energy_consumed:.3f} kWh)"
                            )
                except Exception as e:
                    logger.error(f"[invoice] failed to send post-charge email: {e}", exc_info=True)

            # Same guard as the start path: `session` may never have been
            # bound, and an exception here would cost the charger its reply.
            try:
                _ended = session
            except (NameError, UnboundLocalError):
                _ended = None
            if _ended is not None and getattr(_ended, "id", None):
                # Only the session goes out here. The CDR is not billable
                # yet: the car may still be plugged in, and its parking time
                # is part of the record. It is pushed from the unplug handler
                # instead. A charger that never reports Available leaves the
                # CDR to be pulled once the hold window expires.
                _ocpi_push("session", _ended.id)

            return call_result.StopTransaction(
                id_tag_info={'status': AuthorizationStatus.accepted}
            )
        except Exception as e:
            logger.error(f"Error in StopTransaction handler for {self.id}: {e}", exc_info=True)
            try:
                self.db.rollback()
            except Exception:
                pass
            return call_result.StopTransaction(
                id_tag_info={'status': AuthorizationStatus.accepted}
            )
    
    @on('MeterValues')
    async def on_meter_values(self, connector_id: int, meter_value: list, transaction_id: int = None, **kwargs):
        """Handle MeterValues from charging station"""
        charger = self.db.query(Charger).filter(Charger.charge_point_id == self.id).first()
        if not charger:
            return call_result.MeterValues()
        
        for mv in meter_value:
            timestamp = _charger_ts_to_myt(mv.get('timestamp'))
            # python-ocpp converts camelCase → snake_case, so sampledValue → sampled_value
            sampled_value = mv.get('sampled_value', mv.get('sampledValue', []))
            
            voltage, current, power, total_kwh, soc = parse_sampled_values(sampled_value)

            meter_value_obj = MeterValue(
                charger_id=charger.id,
                connector_id=connector_id,
                transaction_id=transaction_id,
                timestamp=timestamp,
                voltage=voltage,
                current=current,
                power=power,
                total_kwh=total_kwh,
                soc=soc,
            )
            self.db.add(meter_value_obj)
            
            # Update session energy consumed
            if transaction_id:
                session = self.db.query(ChargingSession).filter(
                    ChargingSession.transaction_id == transaction_id
                ).first()
                # A session closed as "interrupted" that is still reporting is
                # not over. Some chargers (AION E7) send BootNotification after
                # a mere network reconnect, with the transaction still running,
                # and the boot handler then closes it as an orphan. On
                # 2026-10-07 that ended a guest's live session four minutes in
                # while the car went on charging: the partner app saw a
                # stop_time and showed the charge as finished. A reading for
                # this transaction, taken after the moment we closed it, is the
                # charger saying otherwise, so the session is reopened.
                # Readings queued before the reboot carry earlier timestamps
                # and leave a genuinely ended session closed.
                if (
                    session
                    and session.status == "interrupted"
                    and session.stop_time
                    and timestamp
                    and timestamp > session.stop_time
                ):
                    logger.warning(
                        f"Session {session.id} (tx={transaction_id}) on {self.id} was closed as "
                        f"interrupted at {session.stop_time} but reported again at {timestamp}; reopening"
                    )
                    session.status = "active"
                    session.stop_time = None
                    self.db.commit()
                if session and total_kwh:
                    # total_kwh is the charger's cumulative lifetime register,
                    # not this session's delivery. Storing it raw billed the
                    # customer for the meter's whole life: DC3001 session 296
                    # delivered 5.453 kWh and was recorded as 474.86 kWh.
                    #
                    # A charger also keeps sending MeterValues for a few minutes
                    # after StopTransaction, and those late readings landed here
                    # and overwrote the correct figure StopTransaction had just
                    # computed from meter_stop - meter_start. So only touch a
                    # session that is still running.
                    if session.status in ("active", "pending"):
                        if session.meter_start is not None:
                            session.energy_consumed = max(
                                0.0, total_kwh - session.meter_start / 1000.0
                            )
                        else:
                            # No opening reading yet — adopt this one so the
                            # delta is right from here on.
                            session.meter_start = int(total_kwh * 1000)
                            session.energy_consumed = 0.0
                        self.db.commit()

                    # Auto-stop on quota: quick-pay sessions have a kWh quota
                    # (= amount_paid / tariff). Once delivered ≥ quota, fire
                    # RemoteStopTransaction so the user never consumes more than
                    # what they paid for. Idempotent via session.auto_stopped.
                    try:
                        kwh_limit = session.energy_kwh_limit
                        if (
                            kwh_limit is not None
                            and not session.auto_stopped
                            and session.status == "active"
                        ):
                            # Energy delivered = current register reading − reading at start.
                            # meter_start is in Wh, total_kwh is in kWh.
                            start_kwh = (session.meter_start or 0) / 1000.0
                            delivered_kwh = max(0.0, total_kwh - start_kwh)
                            if delivered_kwh >= float(kwh_limit):
                                session.auto_stopped = True
                                session.stop_reason = "QuotaReached"
                                self.db.commit()
                                logger.info(
                                    f"[auto-stop] {self.id} txn={transaction_id} "
                                    f"delivered={delivered_kwh:.3f} kWh ≥ quota={kwh_limit} kWh "
                                    f"→ firing RemoteStopTransaction"
                                )
                                # This has to be scheduled, never awaited. A
                                # connection processes one message at a time, so
                                # awaiting the stop from inside a MeterValues
                                # handler blocks the very loop that would deliver
                                # the charger's reply: the call sat for its full
                                # 30-second timeout, the MeterValues response was
                                # never sent, and the socket dropped. The quota
                                # stop then never happened — on a paid session
                                # that means the customer keeps drawing past what
                                # they paid for.
                                async def _fire_quota_stop(txn_id=transaction_id):
                                    try:
                                        resp = await self.call(
                                            call.RemoteStopTransaction(transaction_id=txn_id)
                                        )
                                        logger.info(
                                            f"[auto-stop] {self.id} txn={txn_id}: charger answered "
                                            f"{getattr(resp, 'status', resp)}"
                                        )
                                    except Exception as stop_err:
                                        logger.error(
                                            f"[auto-stop] RemoteStop failed for {self.id} "
                                            f"txn={txn_id}: {stop_err}",
                                            exc_info=True,
                                        )

                                asyncio.create_task(_fire_quota_stop())
                    except Exception as quota_err:
                        logger.error(
                            f"[auto-stop] quota check failed for {self.id} "
                            f"txn={transaction_id}: {quota_err}",
                            exc_info=True,
                        )

        self.db.commit()

        # Edge sync → push latest meter sample to VPS (only last sample per MeterValues message)
        if _sync and meter_value:
            last_mv = meter_value[-1]
            sampled = last_mv.get('sampled_value', last_mv.get('sampledValue', []))
            _v = _c = _p = _e = None
            for sv in sampled:
                try:
                    val = float(sv.get('value', 0) or 0)
                except (ValueError, TypeError):
                    val = 0.0
                m = sv.get('measurand', '')
                u = (sv.get('unit') or '').strip().lower()
                if m == 'Voltage':                          _v = val
                elif m == 'Current.Import':                 _c = val
                elif m == 'Power.Active.Import':
                    # Normalise to kW (same logic as primary handler above).
                    _p = val / 1000.0 if (u == 'w' or (not u and val > 1000)) else val
                elif m == 'Energy.Active.Import.Register':
                    _e = val if u == 'kwh' else val / 1000.0
            _sync.sync_meter_value(
                self.id,
                transaction_id=transaction_id,
                timestamp=last_mv.get('timestamp', utc_now_iso_z()),
                voltage=_v, current=_c, power=_p, total_kwh=_e,
            )

        return call_result.MeterValues()

    @on('FirmwareStatusNotification')
    async def on_firmware_status_notification(self, status: str, **kwargs):
        """Handle FirmwareStatusNotification from charging station."""
        logger.info(f"FirmwareStatusNotification from {self.id}: status={status}")
        try:
            charger = self.db.query(Charger).filter(Charger.charge_point_id == self.id).first()
            fw_version = charger.firmware_version if charger else ""
            if status == "Installed":
                logger.info(f"Charger {self.id} firmware installed successfully")
            _add_firmware_event(self.id, status, fw_version)
        except Exception as e:
            logger.error(f"Error handling FirmwareStatusNotification for {self.id}: {e}")
        return call_result.FirmwareStatusNotification()

    @on('DiagnosticsStatusNotification')
    async def on_diagnostics_status_notification(self, status: str, **kwargs):
        """Handle DiagnosticsStatusNotification from charging station."""
        logger.info(f"DiagnosticsStatusNotification from {self.id}: status={status}")
        return call_result.DiagnosticsStatusNotification()
    
    @on('Heartbeat')
    async def on_heartbeat(self, **kwargs):
        """Handle Heartbeat from charging station"""
        # Zombie-socket defence: if this ChargePoint instance is no longer
        # the one tracked in active_charge_points (because a newer connection
        # superseded it via on_connect), it's an orphan that the firmware
        # never tore down. Close it from our side so the firmware stops
        # using it and the dashboard isn't fed stale heartbeats.
        tracked = active_charge_points.get(self.id)
        if tracked is not None and tracked is not self:
            logger.warning(f"[on_heartbeat] {self.id}: zombie ChargePoint received heartbeat — closing")
            try:
                ws = getattr(self, "_connection", None) or getattr(self, "websocket", None)
                if ws is not None:
                    await ws.close(code=1000, reason="orphan connection")
            except Exception:
                pass
            return call_result.Heartbeat(current_time=utc_now_iso_z())
        try:
            charger = self.db.query(Charger).filter(Charger.charge_point_id == self.id).first()
            if charger:
                charger.last_heartbeat = _utcnow()
                charger.status = "online"
                try:
                    self.db.commit()
                    logger.debug(f"Heartbeat received from {self.id}, status updated to online")
                    # Edge sync → lightweight heartbeat ping to VPS
                    if _sync:
                        _sync.sync_charger(self.id, status="online", last_heartbeat=utc_now_iso_z())
                except Exception as e:
                    logger.error(f"Error committing heartbeat for charger {self.id}: {e}", exc_info=True)
                    self.db.rollback()
            else:
                logger.warning(f"Heartbeat received from unknown charger {self.id}")
            
            return call_result.Heartbeat(current_time=utc_now_iso_z())
        except Exception as e:
            logger.error(f"Unexpected error in Heartbeat handler for charger {self.id}: {e}", exc_info=True)
            # Always return success response to prevent InternalError
            try:
                self.db.rollback()
            except Exception:
                pass
            return call_result.Heartbeat(current_time=utc_now_iso_z())

    @on('DataTransfer')
    async def on_data_transfer(self, vendor_id: str, message_id: str = None, data: str = None, **kwargs):
        """Handle incoming DataTransfer from charger (e.g. ChargingScheduleReport from GAC)."""
        import base64, json as _json
        logger.info(f"DataTransfer from {self.id}: vendor={vendor_id} messageId={message_id}")

        if message_id == "ChargingScheduleReport" and vendor_id == "GAC":
            # Charger reporting its current schedule — decode and log
            schedule = None
            if data:
                try:
                    # Try base64 decode first (GAC sends base64-encoded JSON)
                    decoded = base64.b64decode(data).decode()
                    schedule = _json.loads(decoded)
                except Exception:
                    try:
                        # Fallback: plain JSON string
                        schedule = _json.loads(data)
                    except Exception:
                        schedule = data

            day_names = {1:"Mon",2:"Tue",3:"Wed",4:"Thu",5:"Fri",6:"Sat",7:"Sun"}
            if isinstance(schedule, dict):
                days = [day_names.get(d, str(d)) for d in schedule.get("dateSchedule", [])]
                logger.info(
                    f"GAC ChargingScheduleReport from {self.id}: "
                    f"reservationId={schedule.get('reservationId')} "
                    f"recurrency={schedule.get('recurrency')} "
                    f"{schedule.get('startTime')}–{schedule.get('endTime')} "
                    f"days={days}"
                )
            else:
                logger.info(f"GAC ChargingScheduleReport raw from {self.id}: {data}")

            return call_result.DataTransfer(status="Accepted")

        # Generic handler for any other vendor DataTransfer
        logger.info(f"DataTransfer from {self.id} (unhandled): vendor={vendor_id} messageId={message_id}")
        return call_result.DataTransfer(status="Accepted")

    # ─── Outbound OCPP Commands (Server → Charger) ─────────────────────────
    async def remote_start_transaction(self, connector_id: int = 1, id_tag: str = "APP_USER"):
        """
        Send RemoteStartTransaction to charger via OCPP
        
        This will tell the charger to start charging on the specified connector
        """
        try:
            logger.info(f"Sending RemoteStartTransaction to {self.id}: connector_id={connector_id}, id_tag={id_tag}")
            # Before the call, not after: some chargers send Authorize for the
            # tag while this request is still in flight.
            _remember_remote_start(self.id, id_tag)
            request = call.RemoteStartTransaction(
                id_tag=id_tag,
                connector_id=connector_id
            )
            response = await self.call(request)
            logger.info(f"RemoteStartTransaction response for {self.id}: status={response.status if response else 'None'}")
            return response
        except Exception as e:
            logger.error(f"Error sending RemoteStartTransaction to {self.id}: {e}", exc_info=True)
            return None
    
    async def remote_stop_transaction(self, transaction_id: int):
        """Send RemoteStopTransaction to charger"""
        try:
            _remember_remote_stop(self.id, transaction_id)
            request = call.RemoteStopTransaction(
                transaction_id=transaction_id
            )
            response = await self.call(request)
            logger.info(f"RemoteStopTransaction response for {self.id}: {response}")
            return response
        except Exception as e:
            logger.error(f"Error sending RemoteStopTransaction to {self.id}: {e}")
            return None

    async def get_configuration(self, keys: Any = None) -> Any:
        """
        Send GetConfiguration to charger.

        - If keys is None → request full configuration (what the charger supports)
        - If keys is list[str] → request specific keys
        """
        try:
            logger.info(f"Sending GetConfiguration to {self.id}: keys={keys}")
            req = call.GetConfiguration()
            # ocpp library expects either no 'key' field (all keys) or a list
            if keys:
                # Normalise to list[str]
                if isinstance(keys, str):
                    keys = [keys]
                req = call.GetConfiguration(key=keys)
            resp = await self.call(req)
            logger.info(
                f"GetConfiguration response from {self.id}: "
                f"{len(getattr(resp, 'configuration_key', []) or [])} keys, "
                f"{len(getattr(resp, 'unknown_key', []) or [])} unknown"
            )
            return resp
        except Exception as e:
            logger.error(f"Error sending GetConfiguration to {self.id}: {e}", exc_info=True)
            return None

    async def change_configuration(self, key: str, value: str) -> Any:
        """
        Send ChangeConfiguration to charger.

        Returns the raw OCPP response (with .status field) or None on error.
        """
        try:
            logger.info(f"Sending ChangeConfiguration to {self.id}: {key}={value}")
            req = call.ChangeConfiguration(key=key, value=value)
            resp = await self.call(req)
            logger.info(
                f"ChangeConfiguration response from {self.id}: "
                f"status={getattr(resp, 'status', None)}"
            )
            return resp
        except Exception as e:
            logger.error(f"Error sending ChangeConfiguration to {self.id}: {e}", exc_info=True)
            return None

    # ==================== OCPP 1.6 OPERATIONS ====================

    async def change_availability(self, connector_id: int, type: str) -> Any:
        """
        Send ChangeAvailability to charger.
        type: 'Operative' or 'Inoperative'
        """
        try:
            logger.info(f"Sending ChangeAvailability to {self.id}: connector={connector_id}, type={type}")
            req = call.ChangeAvailability(connector_id=connector_id, type=type)
            resp = await self.call(req)
            logger.info(f"ChangeAvailability response from {self.id}: status={getattr(resp, 'status', None)}")
            return resp
        except Exception as e:
            logger.error(f"Error sending ChangeAvailability to {self.id}: {e}", exc_info=True)
            return None

    async def clear_cache(self) -> Any:
        """Send ClearCache to charger."""
        try:
            logger.info(f"Sending ClearCache to {self.id}")
            req = call.ClearCache()
            resp = await self.call(req)
            logger.info(f"ClearCache response from {self.id}: status={getattr(resp, 'status', None)}")
            return resp
        except Exception as e:
            logger.error(f"Error sending ClearCache to {self.id}: {e}", exc_info=True)
            return None

    async def reset(self, type: str) -> Any:
        """
        Send Reset to charger.
        type: 'Hard' or 'Soft'
        """
        try:
            logger.info(f"Sending Reset to {self.id}: type={type}")
            req = call.Reset(type=type)
            resp = await self.call(req)
            logger.info(f"Reset response from {self.id}: status={getattr(resp, 'status', None)}")
            return resp
        except Exception as e:
            logger.error(f"Error sending Reset to {self.id}: {e}", exc_info=True)
            return None

    async def unlock_connector(self, connector_id: int) -> Any:
        """Send UnlockConnector to charger."""
        try:
            logger.info(f"Sending UnlockConnector to {self.id}: connector={connector_id}")
            req = call.UnlockConnector(connector_id=connector_id)
            resp = await self.call(req)
            logger.info(f"UnlockConnector response from {self.id}: status={getattr(resp, 'status', None)}")
            return resp
        except Exception as e:
            logger.error(f"Error sending UnlockConnector to {self.id}: {e}", exc_info=True)
            return None

    async def get_diagnostics(self, location: str, retries: Optional[int] = None,
                               retry_interval: Optional[int] = None,
                               start_time: Optional[str] = None,
                               stop_time: Optional[str] = None) -> Any:
        """Send GetDiagnostics to charger."""
        try:
            logger.info(f"Sending GetDiagnostics to {self.id}: location={location}")
            kwargs = {"location": location}
            if retries is not None:
                kwargs["retries"] = retries
            if retry_interval is not None:
                kwargs["retry_interval"] = retry_interval
            if start_time:
                kwargs["start_time"] = start_time
            if stop_time:
                kwargs["stop_time"] = stop_time
            req = call.GetDiagnostics(**kwargs)
            resp = await self.call(req)
            logger.info(f"GetDiagnostics response from {self.id}: file_name={getattr(resp, 'file_name', None)}")
            return resp
        except Exception as e:
            logger.error(f"Error sending GetDiagnostics to {self.id}: {e}", exc_info=True)
            return None

    async def update_firmware(self, location: str, retrieve_date: str,
                               retries: Optional[int] = None,
                               retry_interval: Optional[int] = None) -> Any:
        """Send UpdateFirmware to charger (no response payload in OCPP 1.6)."""
        try:
            logger.info(f"Sending UpdateFirmware to {self.id}: location={location}, retrieve_date={retrieve_date}")
            kwargs = {"location": location, "retrieve_date": retrieve_date}
            if retries is not None:
                kwargs["retries"] = retries
            if retry_interval is not None:
                kwargs["retry_interval"] = retry_interval
            req = call.UpdateFirmware(**kwargs)
            resp = await self.call(req)
            logger.info(f"UpdateFirmware sent to {self.id}")
            return resp
        except Exception as e:
            logger.error(f"Error sending UpdateFirmware to {self.id}: {e}", exc_info=True)
            return None

    async def reserve_now(self, connector_id: int, expiry_date: str,
                           id_tag: str, reservation_id: int) -> Any:
        """Send ReserveNow to charger."""
        try:
            logger.info(f"Sending ReserveNow to {self.id}: connector={connector_id}, reservation={reservation_id}")
            req = call.ReserveNow(
                connector_id=connector_id,
                expiry_date=expiry_date,
                id_tag=id_tag,
                reservation_id=reservation_id
            )
            resp = await self.call(req)
            logger.info(f"ReserveNow response from {self.id}: status={getattr(resp, 'status', None)}")
            return resp
        except Exception as e:
            logger.error(f"Error sending ReserveNow to {self.id}: {e}", exc_info=True)
            return None

    async def cancel_reservation(self, reservation_id: int) -> Any:
        """Send CancelReservation to charger."""
        try:
            logger.info(f"Sending CancelReservation to {self.id}: reservation={reservation_id}")
            req = call.CancelReservation(reservation_id=reservation_id)
            resp = await self.call(req)
            logger.info(f"CancelReservation response from {self.id}: status={getattr(resp, 'status', None)}")
            return resp
        except Exception as e:
            logger.error(f"Error sending CancelReservation to {self.id}: {e}", exc_info=True)
            return None

    async def data_transfer(self, vendor_id: str, message_id: Optional[str] = None,
                             data: Optional[str] = None) -> Any:
        """Send DataTransfer to charger."""
        try:
            logger.info(f"Sending DataTransfer to {self.id}: vendor={vendor_id}")
            kwargs = {"vendor_id": vendor_id}
            if message_id:
                kwargs["message_id"] = message_id
            if data:
                kwargs["data"] = data
            req = call.DataTransfer(**kwargs)
            # Default OCPP client timeout is 30s; some GAC firmware is slow or only replies for certain messageIds.
            prev_timeout = self._response_timeout
            self._response_timeout = max(prev_timeout, 90)
            try:
                resp = await self.call(req)
            finally:
                self._response_timeout = prev_timeout
            logger.info(f"DataTransfer response from {self.id}: status={getattr(resp, 'status', None)}")
            return resp
        except asyncio.TimeoutError:
            logger.warning(
                "DataTransfer from %s: no CallResult within timeout (vendor=%s message_id=%s). "
                "Firmware may ignore this messageId or never reply.",
                self.id,
                vendor_id,
                message_id,
            )
            return SimpleNamespace(status="Timeout", data=None)
        except FormatViolationError as e:
            # GAC/AION may return DataTransfer.conf status "Invalid" (not in OCPP 1.6 enum).
            # The ocpp library then raises FormatViolationError when validating CallResult.
            err = f"{e!s} {e!r}"
            if "Invalid" in err and "DataTransfer" in err:
                logger.warning(
                    "DataTransfer from %s: firmware status 'Invalid' (non-OCPP enum). vendor=%s message_id=%s",
                    self.id,
                    vendor_id,
                    message_id,
                )
                return SimpleNamespace(status="Invalid", data=None)
            logger.error(f"Error sending DataTransfer to {self.id}: {e}", exc_info=True)
            return None
        except Exception as e:
            err = f"{e!s} {e!r}"
            if "Invalid" in err and ("DataTransfer" in err or "is not one of" in err):
                logger.warning(
                    "DataTransfer from %s: treated vendor 'Invalid' / schema mismatch. vendor=%s message_id=%s",
                    self.id,
                    vendor_id,
                    message_id,
                )
                return SimpleNamespace(status="Invalid", data=None)
            logger.error(f"Error sending DataTransfer to {self.id}: {e}", exc_info=True)
            return None

    async def get_local_list_version(self) -> Any:
        """Send GetLocalListVersion to charger."""
        try:
            logger.info(f"Sending GetLocalListVersion to {self.id}")
            req = call.GetLocalListVersion()
            resp = await self.call(req)
            logger.info(f"GetLocalListVersion response from {self.id}: version={getattr(resp, 'list_version', None)}")
            return resp
        except Exception as e:
            logger.error(f"Error sending GetLocalListVersion to {self.id}: {e}", exc_info=True)
            return None

    async def send_local_list(self, list_version: int, update_type: str,
                               local_authorization_list: Optional[List[Dict]] = None) -> Any:
        """
        Send SendLocalList to charger.
        update_type: 'Full' or 'Differential'
        """
        try:
            logger.info(f"Sending SendLocalList to {self.id}: version={list_version}, type={update_type}")
            kwargs = {"list_version": list_version, "update_type": update_type}
            if local_authorization_list:
                kwargs["local_authorization_list"] = local_authorization_list
            req = call.SendLocalList(**kwargs)
            resp = await self.call(req)
            logger.info(f"SendLocalList response from {self.id}: status={getattr(resp, 'status', None)}")
            return resp
        except Exception as e:
            logger.error(f"Error sending SendLocalList to {self.id}: {e}", exc_info=True)
            return None

    async def trigger_message(self, requested_message: str,
                               connector_id: Optional[int] = None) -> Any:
        """
        Send TriggerMessage to charger.
        requested_message: e.g. 'BootNotification', 'StatusNotification', 'Heartbeat',
                           'MeterValues', 'DiagnosticsStatusNotification', 'FirmwareStatusNotification'
        """
        try:
            logger.info(f"Sending TriggerMessage to {self.id}: message={requested_message}")
            kwargs = {"requested_message": requested_message}
            if connector_id is not None:
                kwargs["connector_id"] = connector_id
            req = call.TriggerMessage(**kwargs)
            resp = await self.call(req)
            logger.info(f"TriggerMessage response from {self.id}: status={getattr(resp, 'status', None)}")
            return resp
        except Exception as e:
            logger.error(f"Error sending TriggerMessage to {self.id}: {e}", exc_info=True)
            return None

    async def get_composite_schedule(self, connector_id: int, duration: int,
                                      charging_rate_unit: Optional[str] = None) -> Any:
        """Send GetCompositeSchedule to charger."""
        try:
            logger.info(f"Sending GetCompositeSchedule to {self.id}: connector={connector_id}, duration={duration}")
            kwargs = {"connector_id": connector_id, "duration": duration}
            if charging_rate_unit:
                kwargs["charging_rate_unit"] = charging_rate_unit
            req = call.GetCompositeSchedule(**kwargs)
            resp = await self.call(req)
            logger.info(f"GetCompositeSchedule response from {self.id}: status={getattr(resp, 'status', None)}")
            return resp
        except Exception as e:
            logger.error(f"Error sending GetCompositeSchedule to {self.id}: {e}", exc_info=True)
            return None

    async def clear_charging_profile(self, id: Optional[int] = None,
                                      connector_id: Optional[int] = None,
                                      charging_profile_purpose: Optional[str] = None,
                                      stack_level: Optional[int] = None) -> Any:
        """Send ClearChargingProfile to charger."""
        try:
            logger.info(f"Sending ClearChargingProfile to {self.id}")
            kwargs = {}
            if id is not None:
                kwargs["id"] = id
            if connector_id is not None:
                kwargs["connector_id"] = connector_id
            if charging_profile_purpose:
                kwargs["charging_profile_purpose"] = charging_profile_purpose
            if stack_level is not None:
                kwargs["stack_level"] = stack_level
            req = call.ClearChargingProfile(**kwargs)
            resp = await self.call(req)
            logger.info(f"ClearChargingProfile response from {self.id}: status={getattr(resp, 'status', None)}")
            return resp
        except Exception as e:
            logger.error(f"Error sending ClearChargingProfile to {self.id}: {e}", exc_info=True)
            return None

    async def set_charging_profile(self, connector_id: int, cs_charging_profiles: Dict) -> Any:
        """Send SetChargingProfile to charger."""
        try:
            logger.info(f"Sending SetChargingProfile to {self.id}: connector={connector_id}")
            req = call.SetChargingProfile(
                connector_id=connector_id,
                cs_charging_profiles=cs_charging_profiles
            )
            resp = await self.call(req)
            logger.info(f"SetChargingProfile response from {self.id}: status={getattr(resp, 'status', None)}")
            return resp
        except Exception as e:
            logger.error(f"Error sending SetChargingProfile to {self.id}: {e}", exc_info=True)
            return None


# ─── WebSocket Connection Handler ─────────────────────────────────────────
async def on_connect(websocket):
    """
    Handle new WebSocket connection from charger
    
    Charger connects to: ws://your-server:9000/{charge_point_id}
    Example: ws://localhost:9000/0748911403000154
    
    Note: websockets 12+ passes only (connection); path is in connection.request.path
    """
    try:
        # Extract charge point ID from path (websockets 12+: path in request.path)
        raw_path = getattr(getattr(websocket, "request", None), "path", None) or ""
        clean_path = raw_path.split("?", 1)[0]
        charge_point_id = clean_path.strip("/")
        if not charge_point_id:
            logger.warning("Connection attempt without charge point ID")
            await websocket.close(code=1008, reason="Missing charge_point_id")
            return
        if not _CP_ID_PATTERN.match(charge_point_id):
            logger.warning("Rejected OCPP connection with invalid charge_point_id format: %s", charge_point_id)
            await websocket.close(code=1008, reason="Invalid charge_point_id format")
            return

        # Optional OCPP auth hardening (recommended for production).
        # - OCPP_REQUIRE_AUTH=1 (default): token required.
        # - OCPP_SHARED_TOKEN=...      : one shared token for all chargers.
        # - OCPP_CHARGER_TOKENS=CP1:t1,CP2:t2 : per-charger token map.
        require_auth = os.getenv("OCPP_REQUIRE_AUTH", "1").strip().lower() not in ("0", "false", "no")
        shared_token = os.getenv("OCPP_SHARED_TOKEN", "").strip()
        charger_tokens = _parse_token_map(os.getenv("OCPP_CHARGER_TOKENS", ""))
        provided_token = _extract_ws_token(websocket, raw_path, charge_point_id)

        # Fallback: try full request target if path lacks query (some clients send it separately)
        if not provided_token and hasattr(websocket, "request"):
            req = websocket.request
            if hasattr(req, "request_target"):
                provided_token = _extract_ws_token(
                    websocket, getattr(req, "request_target", "") or "", charge_point_id
                )
            elif hasattr(req, "uri"):
                provided_token = _extract_ws_token(
                    websocket, getattr(req, "uri", "") or "", charge_point_id
                )

        # Observation pass. Enforcement is off across the fleet and cannot be
        # switched on blind: some chargers may not present credentials at all,
        # and turning it on for them would drop them the moment they reconnect.
        # So record what each charger actually offers, and whether it would
        # have been accepted, without acting on it. Once the log shows every
        # live charger authenticating, enforcement becomes a safe change.
        observed_method, observed_ok = None, None
        try:
            would_expect = charger_tokens.get(charge_point_id) or shared_token
            observed_method = _auth_method_used(websocket, raw_path)
            if provided_token:
                observed_ok = bool(
                    would_expect and secrets.compare_digest(provided_token, would_expect)
                )
                verdict = "would PASS" if observed_ok else "would FAIL (token does not match)"
            else:
                observed_ok = False
                verdict = "would FAIL (no credentials offered)"
            # WARNING, not INFO: INFO from this module does not reach the
            # container's stdout, and a diagnostic nobody can read is not a
            # diagnostic. Drop the level again once enforcement is decided.
            logger.warning(
                "[auth-observe] %s: method=%s %s | enforcement=%s",
                charge_point_id, observed_method, verdict,
                "on" if require_auth else "off",
            )
        except Exception as e:
            logger.debug(f"[auth-observe] could not classify {charge_point_id}: {e}")

        if require_auth:
            expected_token = charger_tokens.get(charge_point_id) or shared_token
            if not expected_token:
                logger.warning(
                    "Rejected charger %s: OCPP auth enabled but no token configured (set OCPP_SHARED_TOKEN or OCPP_CHARGER_TOKENS)",
                    charge_point_id,
                )
                await websocket.close(code=1008, reason="Charger token not configured")
                return
            if not provided_token or not secrets.compare_digest(provided_token, expected_token):
                # Debug: log request attributes to diagnose token extraction
                req = getattr(websocket, "request", None)
                req_info = ""
                if req:
                    req_info = " req.path=%r" % (getattr(req, "path", None),)
                logger.warning(
                    "Rejected charger %s: invalid or missing OCPP token (path=%r, token_received=%s)%s",
                    charge_point_id, raw_path[:100], "yes" if provided_token else "no", req_info,
                )
                await websocket.close(code=1008, reason="Invalid charger token")
                return
        
        logger.info(f"🔌 New OCPP connection from charge point: {charge_point_id}")
        
        # Update last_heartbeat immediately for existing chargers (before BootNotification)
        try:
            db = SessionLocal()
            charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
            if charger:
                charger.last_heartbeat = _utcnow()
                charger.status = "online"
                db.commit()
                logger.info(f"Updated last_heartbeat for {charge_point_id} on connect")
            db.close()
        except Exception as e:
            logger.warning(f"Could not update heartbeat on connect for {charge_point_id}: {e}")
        
        # Create charge point instance and start handling messages.
        # The charger picked its OCPP version during the WebSocket handshake;
        # route to the matching handler. A client that offers no subprotocol
        # never reaches here — the websockets library rejects it during the
        # handshake — so this only ever chooses between the two we advertise,
        # and anything other than 2.0.1 takes the 1.6 path the fleet uses.
        negotiated = getattr(websocket, "subprotocol", None)
        if negotiated == "ocpp2.0.1":
            from ocpp_server_v201 import ChargePoint201
            charge_point = ChargePoint201(charge_point_id, websocket)
            logger.info(f"[on_connect] {charge_point_id}: OCPP 2.0.1 session")
        else:
            charge_point = ChargePoint(charge_point_id, websocket)

        # Record raw frames for chargers a vendor is testing (ocpp_trace.py).
        # A no-op for every other charger, and never allowed to stop a
        # connection from being served.
        try:
            ocpp_trace.attach(charge_point)
        except Exception as e:
            logger.warning(f"[on_connect] could not attach trace for {charge_point_id}: {e}")

        # Record what this charger speaks, and how it authenticated, so the
        # dashboard can show both even once the charger drops off and the pool
        # no longer holds a handler.
        try:
            db = SessionLocal()
            row = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
            if row is not None:
                changed = False
                if row.ocpp_version != charge_point.ocpp_version:
                    row.ocpp_version = charge_point.ocpp_version
                    changed = True
                if observed_method is not None and row.auth_method != observed_method:
                    row.auth_method = observed_method
                    changed = True
                if observed_ok is not None and row.auth_ok != observed_ok:
                    row.auth_ok = observed_ok
                    changed = True
                if changed:
                    db.commit()
            db.close()
        except Exception as e:
            logger.warning(f"[on_connect] could not record handshake details for {charge_point_id}: {e}")

        # If a previous connection for this charger is still in the pool
        # (e.g. firmware opened a second WS without closing the first), tear
        # the old one down BEFORE registering the new one. Without this,
        # the zombie task keeps writing Heartbeats to DB while RemoteStart
        # uses the new ChargePoint that the charger may have abandoned —
        # so the dashboard sees "online" but commands fail.
        prev_cp = active_charge_points.pop(charge_point_id, None)
        prev_task = connection_tasks.pop(charge_point_id, None)
        if prev_cp is not None:
            logger.warning(f"[on_connect] {charge_point_id}: duplicate connection — terminating previous session")
            try:
                prev_ws = getattr(prev_cp, "_connection", None) or getattr(prev_cp, "websocket", None)
                if prev_ws is not None:
                    try:
                        await prev_ws.close(code=1000, reason="superseded by new connection")
                    except Exception:
                        pass
            except Exception as e:
                logger.warning(f"[on_connect] close prev ws raised for {charge_point_id}: {e}")
        if prev_task is not None and not prev_task.done():
            prev_task.cancel()  # don't await — let the old task die in background

        # Register charge point in global dictionary (for RemoteStartTransaction/RemoteStopTransaction)
        active_charge_points[charge_point_id] = charge_point
        # Track the task that owns this connection so we can cancel it on
        # admin force-reconnect (ws.close() alone leaves a zombie loop).
        connection_tasks[charge_point_id] = asyncio.current_task()
        logger.info(f"✅ Charge point {charge_point_id} registered. Total active connections: {len(active_charge_points)}")
        record_connectivity_event(
            charge_point_id, "connected",
            remote_ip=remote_ip_of(websocket),
            detail=f"OCPP {charge_point.ocpp_version}",
        )

        try:
            # Start handling OCPP messages from charger
            # Wrap in try-except to handle errors gracefully without closing connection
            await charge_point.start()
        except UnicodeDecodeError as e:
            logger.error(f"Unicode decode error from {charge_point_id}: {e}. Charger may be sending invalid data.")
            # Log but don't close connection - charger might recover
            # The connection will be closed by the websocket library, but we'll handle reconnection
        except websockets.exceptions.ConnectionClosed as e:
            logger.info(f"Connection closed for {charge_point_id}: {e.code} - {e.reason}")
            # Normal connection close, don't log as error
        except Exception as e:
            logger.error(f"Error in charge point {charge_point_id} message handling: {e}", exc_info=True)
            # Log error but let connection close naturally
        finally:
            # How it ended. websockets sets these once the closing handshake
            # is done or the link is found dead; 1006 means no close frame
            # ever arrived, which is what a lost signal looks like.
            record_connectivity_event(
                charge_point_id, "disconnected",
                close_code=getattr(websocket, "close_code", None),
                close_reason=getattr(websocket, "close_reason", None),
            )
            # Remove from active connections when disconnected
            active_charge_points.pop(charge_point_id, None)
            connection_tasks.pop(charge_point_id, None)
            _mismatch_strikes.pop(charge_point_id, None)
            logger.info(f"❌ Charge point {charge_point_id} disconnected. Remaining connections: {len(active_charge_points)}")
            
            # IMPORTANT:
            # Many chargers (especially embedded/low-cost firmwares) drop WS connections frequently and reconnect.
            # Marking the charger "offline" immediately causes the dashboard to flap OFFLINE/UNAVAILABLE even when
            # the charger is actively communicating (StatusNotification) moments before disconnecting.
            #
            # We therefore do NOT force status=offline here. Instead, we rely on:
            # - `last_heartbeat` (updated by Heartbeat/StatusNotification handlers)
            # - API-side "effective status" computation (based on heartbeat age)
            #
            # This makes the dashboard reflect reality better under flaky WS behavior.
            try:
                db = SessionLocal()
                charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
                if charger:
                    # NOTE: Reverted to leave status unchanged on disconnect.
                    # Marking offline here was correlated with firmware update
                    # failures (chargers download but never report Installed).
                    # During firmware reboot the websocket drops briefly — we
                    # don't want any DB commit that could race with the in-flight
                    # static file download for the firmware bin.
                    # Heartbeat-based offline detection (separate background job)
                    # handles truly-offline chargers.
                    logger.info(
                        f"Charger {charge_point_id} disconnected; leaving status/availability unchanged "
                        f"(status={charger.status}, availability={charger.availability}, last_heartbeat={charger.last_heartbeat})"
                    )
                db.close()
            except Exception as e:
                logger.error(f"Error updating charger status on disconnect: {e}", exc_info=True)
    except UnicodeDecodeError as e:
        logger.error(f"Unicode decode error in connection handler: {e}")
        try:
            await websocket.close()
        except Exception:
            pass
    except Exception as e:
        logger.error(f"Error handling connection: {e}", exc_info=True)
        try:
            await websocket.close()
        except Exception:
            pass


def get_active_charge_point(charge_point_id: str) -> ChargePoint:
    """Get active charge point connection"""
    return active_charge_points.get(charge_point_id)


async def force_close_charge_point(charge_point_id: str) -> dict:
    """Drop the server-side WebSocket AND cancel its message loop so the
    charger detects disconnect and reconnects fresh.

    Previously this only closed the WS, which on some firmwares left a
    zombie asyncio task running cp.start() — Heartbeats kept updating DB
    but the ChargePoint was removed from active_charge_points so
    RemoteStart still failed. We now also cancel the task to guarantee
    teardown.
    """
    cp = active_charge_points.get(charge_point_id)
    task = connection_tasks.get(charge_point_id)
    closed = False
    # 1) Close the WebSocket from our side (sends TCP FIN/RST to charger).
    if cp is not None:
        try:
            ws = getattr(cp, "_connection", None) or getattr(cp, "websocket", None)
            if ws is not None:
                try:
                    await ws.close(code=1000, reason="admin force reconnect")
                except Exception as e:
                    logger.warning(f"[force-reconnect] close ws raised for {charge_point_id}: {e}")
            closed = True
        except Exception as e:
            logger.error(f"[force-reconnect] {charge_point_id}: {e}", exc_info=True)
    # 2) Cancel the running message-loop task so it doesn't keep processing
    #    Heartbeats from a half-dead socket and confusing the dashboard.
    if task is not None and not task.done():
        task.cancel()
        try:
            await asyncio.wait_for(task, timeout=2.0)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
        except Exception as e:
            logger.warning(f"[force-reconnect] task await raised for {charge_point_id}: {e}")
    # 3) Belt-and-suspenders cleanup (the task's own finally block usually
    #    handles this, but if cancellation happened mid-await we make sure).
    active_charge_points.pop(charge_point_id, None)
    connection_tasks.pop(charge_point_id, None)
    _mismatch_strikes.pop(charge_point_id, None)
    # 4) Reset DB flag so the next reconnect is treated as fresh boot.
    try:
        db = SessionLocal()
        charger = db.query(Charger).filter(Charger.charge_point_id == charge_point_id).first()
        if charger:
            charger.status = "offline"
            db.commit()
        db.close()
    except Exception as e:
        logger.error(f"[force-reconnect] DB update failed for {charge_point_id}: {e}")
    logger.info(f"[force-reconnect] {charge_point_id}: closed={closed} task_cancelled={task is not None}")
    return {"closed_socket": closed, "task_cancelled": task is not None, "remaining_active": len(active_charge_points)}


async def ocpp_state_healer_loop(interval_seconds: int = 60):
    """Background task — every `interval_seconds`, compare DB heartbeat to
    in-memory WebSocket pool and fix mismatches:

      Case A: DB last_heartbeat fresh (<5 min) but charger NOT in
              active_charge_points → log warning, do NOTHING destructive
              (heartbeat is the source of truth — if it's updating, the
              socket IS alive somewhere; the pool just missed it).

      Case B: charger IS in active_charge_points but last_heartbeat
              > 10 min ago → socket is zombie, close it. The charger's
              retry loop will reconnect.

    This catches the 'DB online but RemoteStart says not connected'
    confusion the admin saw without anyone having to SSH in.
    """
    logger.info("OCPP state healer started (interval=%ds)", interval_seconds)
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            db = SessionLocal()
            now = _utcnow()
            fresh_cutoff = now - timedelta(minutes=5)
            stale_cutoff = now - timedelta(minutes=10)
            # Generous: a charger on a flaky link should not flip to offline
            # over a short outage. This is only about rows that are plainly
            # wrong, not about detecting a brief drop.
            offline_cutoff = now - timedelta(hours=1)

            rows = db.query(Charger).all()
            mismatch_count = 0
            cleaned = 0
            stale_marked = 0
            for c in rows:
                hb = c.last_heartbeat
                in_pool = c.charge_point_id in active_charge_points

                # Case B — zombie socket
                if in_pool and hb and hb < stale_cutoff:
                    logger.warning(
                        f"[ocpp-healer] {c.charge_point_id}: in pool but heartbeat "
                        f"{(now - hb).total_seconds():.0f}s old — closing zombie socket"
                    )
                    await force_close_charge_point(c.charge_point_id)
                    cleaned += 1
                    continue

                # Case C — the row still claims "online" long after the last
                # heartbeat. Nothing marks a charger offline unless it
                # disconnects while we are watching, so a unit that vanished
                # during a restart, or before this loop existed, keeps that
                # status forever. 460 of 479 chargers were sitting like this,
                # none of them heard from in over a week.
                if c.status == "online" and not in_pool and (hb is None or hb < offline_cutoff):
                    c.status = "offline"
                    stale_marked += 1
                    continue

                # Case A — mismatch (heartbeat fresh but no socket). Could be
                # a genuine race (charger reconnecting right now) — so we wait
                # AUTO_RECOVERY_THRESHOLD consecutive healer cycles before
                # intervening to avoid disturbing a healthy reconnect.
                if (not in_pool) and hb and hb >= fresh_cutoff:
                    mismatch_count += 1
                    strikes = _mismatch_strikes.get(c.charge_point_id, 0) + 1
                    _mismatch_strikes[c.charge_point_id] = strikes
                    AUTO_RECOVERY_THRESHOLD = 2  # ≈ 2 minutes at 60s interval
                    if strikes >= AUTO_RECOVERY_THRESHOLD:
                        logger.warning(
                            f"[ocpp-healer] {c.charge_point_id}: mismatch persisted "
                            f"{strikes} cycles — auto force-reconnect"
                        )
                        try:
                            await force_close_charge_point(c.charge_point_id)
                            cleaned += 1
                        except Exception as e:
                            logger.error(f"[ocpp-healer] auto-recovery failed for {c.charge_point_id}: {e}")
                        _mismatch_strikes.pop(c.charge_point_id, None)
                    else:
                        logger.warning(
                            f"[ocpp-healer] {c.charge_point_id}: DB online but WS missing "
                            f"(strike {strikes}/{AUTO_RECOVERY_THRESHOLD}) — watching"
                        )
                else:
                    # Consistent state — clear any pending strikes.
                    _mismatch_strikes.pop(c.charge_point_id, None)

            # Commit before closing. The session was already being closed here,
            # and a commit after that silently does nothing: the offline marks
            # were recomputed and thrown away on every cycle.
            if stale_marked:
                db.commit()
                logger.info(
                    f"[ocpp-healer] marked {stale_marked} charger(s) offline "
                    f"(no heartbeat for over an hour)"
                )
            db.close()

            if mismatch_count or cleaned:
                logger.info(
                    f"[ocpp-healer] cycle: {mismatch_count} mismatch(es), "
                    f"{cleaned} zombie(s) cleaned, {len(active_charge_points)} active"
                )
        except Exception as e:
            logger.error(f"[ocpp-healer] loop error: {e}", exc_info=True)


# A connector in one of these states is definitely not charging, so an open
# session sitting on it has nothing left to deliver.
_NOT_CHARGING_STATES = {"finishing", "available", "faulted", "unavailable", "unknown"}

# How long a session may sit on a non-charging connector having delivered
# nothing before we treat it as never started. A real stop sends Finishing and
# StopTransaction within seconds, so this is far longer than any genuine race.
_NEVER_STARTED_GRACE_MINUTES = 5


async def orphan_session_watchdog(interval_seconds: int = 120):
    """
    Background task closing sessions that will never be closed by the charger.

    Two distinct failures, so two rules:

      A. The charger vanished mid-session. It is offline, no meter value has
         arrived for thirty minutes, and the StopTransaction is never coming.

      B. The charger is online and healthy, but a session was opened on a
         connector that never began charging. DC3001 does this: a remote start
         is accepted, the transaction opens, the car does not engage, and the
         connector settles back to Finishing. No StopTransaction follows,
         because nothing ever started. The session stays active forever and
         blocks that gun, so the next start is refused as "not available".

    Rule B is the one a driver notices. It is deliberately conservative: the
    session must have delivered no energy at all, and the connector must be in
    a state that cannot be charging, for several minutes.
    """
    logger.info("Orphan session watchdog started (interval=%ds)", interval_seconds)
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            db = SessionLocal()
            cutoff = _utcnow() - timedelta(minutes=30)

            stuck_sessions = db.query(ChargingSession).filter(
                ChargingSession.status.in_(["active", "pending"]),
                ChargingSession.start_time <= cutoff
            ).all()

            closed = 0
            for s in stuck_sessions:
                charger = db.query(Charger).filter(Charger.id == s.charger_id).first()
                cp_id = charger.charge_point_id if charger else None

                # Rule A applies only to a charger that has gone away. One that
                # is still connected is handled by rule B below.
                if cp_id and cp_id in active_charge_points:
                    continue

                # Check last meter value timestamp
                last_meter = (
                    db.query(MeterValue)
                    .filter(MeterValue.transaction_id == s.transaction_id)
                    .order_by(desc(MeterValue.timestamp))
                    .first()
                )
                if last_meter and last_meter.timestamp > cutoff:
                    continue  # Still receiving meter updates, skip

                final_energy = (last_meter.total_kwh or 0.0) if last_meter else (s.energy_consumed or 0.0)
                s.status = "interrupted"
                s.stop_time = _now_myt()  # session clock is MYT wall time, not UTC
                s.energy_consumed = final_energy
                # Nothing is going to report this cable coming out: the charger
                # has stopped talking to us, which is why the watchdog is
                # closing the session at all. Leaving unplugged_at NULL would
                # hold the CDR for the full fallback window on a record that is
                # already final.
                s.unplugged_at = s.stop_time

                if charger:
                    charger.availability = "available"

                closed += 1
                logger.warning(
                    f"Watchdog closed orphan session {s.id} (charger={cp_id}, "
                    f"tx={s.transaction_id}, energy={final_energy:.3f} kWh)"
                )

            # ── Rule B: online charger, connector not charging, nothing delivered
            never_started_cutoff = _now_myt() - timedelta(minutes=_NEVER_STARTED_GRACE_MINUTES)
            candidates = db.query(ChargingSession).filter(
                ChargingSession.status.in_(["active", "pending"]),
                ChargingSession.start_time <= never_started_cutoff,
            ).all()

            for s in candidates:
                charger = db.query(Charger).filter(Charger.id == s.charger_id).first()
                if not charger or charger.charge_point_id not in active_charge_points:
                    continue  # rule A's territory
                if (s.energy_consumed or 0) > 0:
                    continue  # real charge in progress or already delivered

                gun = s.evse_id or s.connector_id or 1
                state = None
                try:
                    state = (json.loads(charger.connector_status or "{}") or {}).get(str(gun))
                except Exception:
                    state = None
                # Without a per-connector reading fall back to the charger-wide
                # value rather than guessing the gun is idle.
                state = (state or charger.availability or "").strip().lower()
                if state not in _NOT_CHARGING_STATES:
                    continue

                s.status = "interrupted"
                s.stop_reason = "NeverStarted"
                s.stop_time = _now_myt()
                # No energy was ever delivered, so there is no idling phase to
                # wait out and the record is complete as it stands.
                s.unplugged_at = s.stop_time
                closed += 1
                logger.warning(
                    f"Watchdog closed never-started session {s.id} "
                    f"(charger={charger.charge_point_id}, gun={gun}, connector={state}) "
                    f"— no energy delivered, freeing the connector"
                )

            if closed:
                db.commit()
                logger.info(f"Orphan watchdog: closed {closed} stuck session(s)")
            db.close()
        except Exception as e:
            logger.error(f"Orphan session watchdog error: {e}", exc_info=True)
            try:
                db.close()
            except Exception:
                pass


async def scheduled_charging_worker(interval_seconds: int = 60):
    """
    Background task — runs every minute.
    Checks all enabled ChargingSchedule rows. If the current time (Asia/Kuala_Lumpur)
    matches a schedule's start_time or stop_time AND today is in days_of_week,
    send RemoteStartTransaction / RemoteStopTransaction via OCPP.
    """
    # Malaysia timezone: UTC+8 (no DST)
    MYT = timezone(timedelta(hours=8))
    logger.info("Scheduled charging worker started (interval=%ds)", interval_seconds)

    while True:
        await asyncio.sleep(interval_seconds)
        try:
            now = datetime.now(MYT)
            current_hhmm = now.strftime("%H:%M")
            # Python weekday(): Monday=0..Sunday=6 — we use Sunday=0..Saturday=6 to match JS Date.getDay()
            current_dow = (now.weekday() + 1) % 7  # Mon=0->1, Sun=6->0

            db = SessionLocal()
            schedules = db.query(ChargingSchedule).filter(
                ChargingSchedule.enabled == True
            ).all()

            for sch in schedules:
                # Check if today is an active day
                days = (sch.days_of_week or "daily").strip().lower()
                if days != "daily":
                    active_days = [int(x) for x in days.split(",") if x.strip().isdigit()]
                    if current_dow not in active_days:
                        continue

                is_start = current_hhmm == sch.start_time
                is_stop  = current_hhmm == sch.stop_time

                if not (is_start or is_stop):
                    continue

                # Fetch live OCPP connection
                cp_conn = active_charge_points.get(sch.charge_point_id)
                if cp_conn is None:
                    logger.warning(
                        f"[Scheduler] Charger {sch.charge_point_id} offline — "
                        f"skip {'start' if is_start else 'stop'} trigger"
                    )
                    continue

                # Helper: dispatch an OCPP call onto the API event loop.
                # Prevents "Queue bound to a different event loop" — see API_LOOP docstring.
                async def _dispatch(coro):
                    if API_LOOP is not None and API_LOOP.is_running():
                        fut = asyncio.run_coroutine_threadsafe(coro, API_LOOP)
                        return await asyncio.wrap_future(fut)
                    # Fallback: run in current loop (works if API never touched this CP yet)
                    return await coro

                try:
                    if is_start:
                        # Debounce: don't re-trigger within same 2-min window
                        if sch.last_triggered_start and \
                                (_utcnow() - sch.last_triggered_start).total_seconds() < 120:
                            continue
                        logger.info(
                            f"[Scheduler] Triggering RemoteStart for {sch.charge_point_id} "
                            f"(schedule #{sch.id}, user={sch.user_id}, connector={sch.connector_id})"
                        )
                        await _dispatch(cp_conn.remote_start_transaction(
                            connector_id=sch.connector_id,
                            id_tag=sch.id_tag or "APP_USER",
                        ))
                        sch.last_triggered_start = _utcnow()
                        db.commit()

                    elif is_stop:
                        if sch.last_triggered_stop and \
                                (_utcnow() - sch.last_triggered_stop).total_seconds() < 120:
                            continue
                        # Find active session on this charger to get transaction_id
                        charger = db.query(Charger).filter(
                            Charger.charge_point_id == sch.charge_point_id
                        ).first()
                        if not charger:
                            continue
                        # Match any unfinished session (status may be "active",
                        # "interrupted" after a reconnect, etc). stop_time is the
                        # authoritative signal — NULL means session not yet closed.
                        active = db.query(ChargingSession).filter(
                            ChargingSession.charger_id == charger.id,
                            ChargingSession.stop_time.is_(None),
                        ).order_by(desc(ChargingSession.start_time)).first()
                        if not active:
                            logger.info(
                                f"[Scheduler] No active session on {sch.charge_point_id} — "
                                f"skip stop trigger"
                            )
                            continue
                        logger.info(
                            f"[Scheduler] Triggering RemoteStop for {sch.charge_point_id} "
                            f"(tx={active.transaction_id}, schedule #{sch.id})"
                        )
                        await _dispatch(cp_conn.remote_stop_transaction(
                            transaction_id=active.transaction_id
                        ))
                        sch.last_triggered_stop = _utcnow()
                        db.commit()
                except Exception as e:
                    logger.error(
                        f"[Scheduler] Error executing schedule #{sch.id}: {e}",
                        exc_info=True,
                    )

            db.close()
        except Exception as e:
            logger.error(f"Scheduled charging worker error: {e}", exc_info=True)
            try:
                db.close()
            except Exception:
                pass

