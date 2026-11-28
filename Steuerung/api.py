"""FastAPI-Endpunkte der WPSteuerung.

Stellt Status, Historie, Konfiguration und Steuerbefehle bereit.
Alle schreibenden Endpunkte sind durch einen API-Key geschuetzt
und rate-limitiert.
"""
try:
    from constants import SOLAR_DATA_STALE_THRESHOLD_MIN
except ImportError:
    SOLAR_DATA_STALE_THRESHOLD_MIN = 15

import hmac
import json
import logging
import math
import threading

try:
    import boiler_modell
    import pv_profil as _pv_profil_modul
except ImportError as _e:
    logging.warning(f"Neue Module nicht ladbar: {_e}")
    boiler_modell = None
    _pv_profil_modul = None

try:
    import entscheidungs_log
except ImportError:
    entscheidungs_log = None
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
import time
from typing import Optional, Dict, Any
import os
from collections import OrderedDict, deque
from datetime import datetime, timedelta
import re

# Rate-Limiting
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

from utils import HEIZUNGSDATEN_CSV, monatsarchive, to_naive
import csv_tail
from constants import RAM_KRITISCH_VERFUEGBAR_KB
from clock import now_for
from logic_utils import forecast_kwh_m2_to_wh_m2
from status_snapshot import build_status_snapshot
from blocking_codes import INFO_BLOCKING_CODES, blocking_code as _blocking_code
from api_contract import (
    API_CONTRACT_VERSION,
    with_contract_metadata,
    validate_status_shape,
)

try:
    from priority_control_logic import _is_nachtsperre_aktiv
except ImportError:
    _is_nachtsperre_aktiv = None

# Allowed commands and modes for validation
# Erlaubte Schreibbefehle. `notaus` / `notaus_aus` gehoeren dazu, seit der
# Not-Aus ueber WebApp und Telegram ausgeloest werden kann - ohne sie
# lehnte `ControlCommand` den Aufruf mit HTTP 422 ab und der Knopf in der
# WebApp waere wirkungslos gewesen (Telegram umgeht die API).
ALLOWED_COMMANDS = {
    "force_on", "force_off", "set_mode", "notaus", "notaus_aus",
}
ALLOWED_MODES = {"bademodus", "urlaubsmodus"}
ALLOWED_SECTIONS = {
    "Heizungssteuerung", "Healthcheck", "SolaxCloud", "Telegram",
    "Urlaubsmodus", "Solarueberschuss", "Logging", "Wetterprognose",
}

# WPS_API_KEY kann auf dem Pi als systemd-Environment gesetzt werden. Ohne
# Schluessel bleiben nur die nicht-sensiblen Status-/Historienrouten offen;
# Schreib- und Exportbefehle werden dann bewusst abgewiesen.
API_KEY = (os.environ.get("WPS_API_KEY") or "").strip()
_raw_origins = (os.environ.get("WPS_CORS_ORIGINS") or "").strip()
CORS_ORIGINS = [o.strip() for o in _raw_origins.split(",") if o.strip()]


def _parse_proxy_netze(roh: str):
    """Wandelt WPS_TRUST_PROXY in ip_network-Objekte (ungueltige Eintraege raus).

    Hintergrund: X-Forwarded-For ist ein frei setzbarer Request-Header. Der
    Rate-Limit-Schluessel stuetzte sich darauf (siehe RateLimitMiddleware),
    bevor ein API-Key vorlag. Wer ohne Key eine Leseroute traf und einen
    beliebigen X-Forwarded-For mitschickte, bekam pro Wert ein eigenes
    Rate-Limit-Bucket und konnte das Limit beliebig umgehen.

    Vertrauenswuerdig ist der Header nur, wenn er von einem vorgeschalteten
    Proxy stammt, der ihn selbst setzt (nginx, Cloudflare Tunnel, Tailscale
    Funnel). Die Netze dafuer stehen in WPS_TRUST_PROXY (kommaseparierte
    CIDRs, z. B. "127.0.0.1/32, 100.64.0.0/10").

    Default ist eine leere Liste - dann wird X-Forwarded-For nie verwendet und
    der Rate-Limit-Schluessel faellt auf die Remote-IP zurueck. Das ist die
    sichere Seite: ein zu strenges Limit ist harmlos, ein umgehbares keines.
    """
    import ipaddress

    netze = []
    for teil in roh.split(","):
        teil = teil.strip()
        if not teil:
            continue
        try:
            netze.append(ipaddress.ip_network(teil, strict=False))
        except ValueError:
            logging.warning("WPS_TRUST_PROXY: '%s' ist kein gueltiges Netz - ignoriert", teil)
    return netze


# Einmal beim Import parsen: die Middleware fragt das pro Request ab.
_TRUST_PROXY_NETZE = _parse_proxy_netze(os.environ.get("WPS_TRUST_PROXY") or "")


def _ist_vertrauenswuerdiger_proxy(request) -> bool:
    """True, wenn die Gegenstelle im konfigurierten Proxy-Netz liegt."""
    if not _TRUST_PROXY_NETZE:
        return False
    client = getattr(request, "client", None)
    ip = getattr(client, "host", None) if client is not None else None
    if not ip:
        return False
    import ipaddress

    try:
        adresse = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(adresse in netz for netz in _TRUST_PROXY_NETZE)


def _check_api_key(x_api_key: Optional[str] = Header(default=None, alias="X-API-Key")) -> None:
    """Prueft den optionalen Schluessel fuer schreibende/sensible Routen."""
    if not API_KEY:
        raise HTTPException(
            status_code=503,
            detail="Schreibzugriff ist deaktiviert: WPS_API_KEY nicht konfiguriert",
        )
    if not isinstance(x_api_key, str) or not x_api_key or not hmac.compare_digest(x_api_key, API_KEY):
        raise HTTPException(status_code=401, detail="Ungueltiger oder fehlender API-Key")


def _api_now(state):
    """Nutzt für API-Snapshots deren konsistente Erzeugungszeit."""
    for name in ("_is_status_snapshot_created_at", "last_status_snapshot_at"):
        value = getattr(state, name, None)
        if isinstance(value, datetime):
            return value
    return now_for(state)


def _redact_config(value, key: str = ""):
    """Exportiert Konfiguration ohne Telegram-/Solax-Geheimnisse."""
    if isinstance(value, dict):
        return {k: _redact_config(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_config(v, key) for v in value]
    if key.upper() in {"BOT_TOKEN", "TOKEN_ID", "SN", "CHAT_ID", "API_KEY"}:
        return "***" if value not in (None, "") else ""
    return value

def _wirksame_ueberschuss_schwelle(state) -> float:
    """Einschaltschwelle der PV-Ueberschuss-Regel, die JETZT gilt.

    Winter/Uebergang: ``einspeisung_min_watt`` (Auslegung 500 W).
    Sommer-Modus: ``einspeisung_min_watt_sommer`` (Auslegung 5000 W), sofern
    gesetzt (> 0) - im Sommer soll erst geheizt werden, wenn die Einspeisung
    ins Netzlimit (7500 W) laeuft.
    """
    ueb = getattr(getattr(state, "priority_config", None), "pv_ueberschuss", None)
    if ueb is None:
        return 0.0
    winter = float(getattr(ueb, "einspeisung_min_watt", 0.0) or 0.0)
    sommer = float(getattr(ueb, "einspeisung_min_watt_sommer", 0.0) or 0.0)
    if bool(getattr(state, "sommer_modus_aktiv", False)) and sommer > 0.0:
        return sommer
    return winter


def build_mode_payload(state, priority_info_override=None):
    """Baut das 'mode'-Objekt des /status Endpoints.

    Wichtig: Die Sommer-Modus-Felder liegen am State-Root (sommer_modus_aktiv,
    sommer_modus_zaehler) bzw. in der Priority-Config (Offset, benoetigte
    Tage) - NICHT unter state.control. (Vorher wurden sie dort gelesen,
    weshalb das Webinterface den Sommer-Modus immer als 'Inaktiv' anzeigte.)"""
    sommer_cfg = getattr(getattr(state, 'priority_config', None), 'sommer_modus', None)
    control = getattr(state, 'control', None)

    if priority_info_override is None:
        # Nachtsperre direkt aus der Priority-Config berechnen
        # (gleiche Logik wie im /status Endpoint)
        nachtsperre = False
        pc = getattr(state, 'priority_config', None)
        if pc is not None and _is_nachtsperre_aktiv is not None:
            try:
                nachtsperre = bool(_is_nachtsperre_aktiv(pc, _api_now(state)))
            except Exception as e:
                logging.warning(f"Konnte Nachtsperren-Status nicht ermitteln: {e}")
        priority_info_override = {"nachtsperre_aktiv": nachtsperre}
    info = priority_info_override
    # effective_rule_name/active_rule_name describe only a running hardware
    # cycle. A requested rule that is waiting for a source must not be shown
    # as if it already controls the compressor.
    running = bool(getattr(control, "kompressor_ein", False))
    effective_rule = getattr(control, "effective_rule_name", None) if running else None
    active_rule = getattr(control, "active_rule_name", None) if running else None
    source_at_start = getattr(control, "source_at_start", None) if running else None
    effective_source = getattr(control, "effective_source", None) if running else None
    source_at_start = source_at_start or "—"
    effective_source = effective_source or "—"
    return {
        "current": (getattr(control, 'previous_modus', None) or ""),
        "solar_active": bool(getattr(control, 'solar_ueberschuss_aktiv', False)),
        "holiday_active": bool(getattr(state, 'urlaubsmodus_aktiv', False)),
        "bath_active": bool(getattr(state, 'bademodus_aktiv', False)),
        "nightsperre_active": (bool(info.get("nachtsperre_aktiv", False))
                               if isinstance(info, dict) else False),
        "active_rule": effective_rule or active_rule or "",
        "effective_rule": effective_rule or "",
        "requested_rule": (getattr(control, 'requested_rule_name', None) or ""),
        "effective_source": effective_source or "Netz",
        "source_at_start": source_at_start or "Netz",
        "source_current": (getattr(control, 'source_current', None) or "Netz"),
        "active_rule_sensor": (getattr(control, 'active_rule_sensor', None) or ""),
        "blocking_reason": (getattr(control, 'blocking_reason', None) or ""),
        # Sperrfamilie und Einstufung, damit die WebApp einen Normalzustand
        # ("Boiler bereits heiss") nicht als Warnung darstellen muss.
        "blocking_code": _blocking_code(getattr(control, 'blocking_reason', None)),
        "blocking_kind": (
            "info"
            if _blocking_code(getattr(control, 'blocking_reason', None))
            in INFO_BLOCKING_CODES
            else "alarm"
        ),
        "soll_einschalten": bool(getattr(control, '_soll_einschalten', False)),
        # Not-Aus (siehe notaus.py): Die WebApp blendet bei gesperrtem Zustand
        # den normalen Einschaltknopf aus und zeigt nur das Aufheben an.
        "notaus_aktiv": bool(getattr(control, 'notaus_aktiv', False)),
        "notaus_grund": (getattr(control, 'notaus_grund', None) or ""),
        "notaus_ts": (getattr(control, 'notaus_ts', None) or ""),
        "sommer_modus_aktiv": bool(getattr(state, 'sommer_modus_aktiv', False)),
        "sommer_modus_offset_c": float(getattr(sommer_cfg, 'temperatur_offset_c', 0.0) or 0.0),
        "sommer_modus_tage_ueber": int(getattr(state, 'sommer_modus_zaehler', 0) or 0),
        "sommer_modus_benoetigte": int(getattr(sommer_cfg, 'benoetigte_tage', 3) or 3),
        # Wirksame Einschaltschwelle der PV-Ueberschuss-Regel (500 W Winter,
        # 5000 W im Sommer-Modus) - damit die WebApp zeigt, was gerade gilt.
        "pv_ueberschuss_schwelle_w": _wirksame_ueberschuss_schwelle(state),
    }


# Data Models
class ConfigUpdate(BaseModel):
    section: str = Field(..., min_length=1, max_length=50)
    key: str = Field(..., min_length=1, max_length=50)
    value: str = Field(..., min_length=0, max_length=500)

    @field_validator('section')
    @classmethod
    def section_must_be_valid(cls, v):
        """Prueft, dass der Section-Name nur erlaubte Werte enthaelt."""
        if v not in ALLOWED_SECTIONS:
            raise ValueError(f"Section '{v}' ist nicht erlaubt. Erlaubt: {', '.join(sorted(ALLOWED_SECTIONS))}")
        return v

    @field_validator('key')
    @classmethod
    def key_must_be_safe(cls, v):
        """Prueft, dass der Key-Name nur erlaubte Zeichen enthaelt (keine Injections)."""
        if not re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', v):
            raise ValueError(f"Key '{v}' enthaelt unerlaubte Zeichen. Nur Buchstaben, Zahlen und Unterstriche erlaubt.")
        return v

class ControlCommand(BaseModel):
    command: str = Field(..., min_length=1, max_length=50)
    params: Optional[Dict[str, Any]] = None

    @field_validator('command')
    @classmethod
    def command_must_be_allowed(cls, v):
        """Prueft, dass der Command-Name in der erlaubten Liste steht."""
        if v not in ALLOWED_COMMANDS:
            raise ValueError(f"Command '{v}' ist nicht erlaubt. Erlaubt: {', '.join(sorted(ALLOWED_COMMANDS))}")
        return v

    @model_validator(mode='after')
    def validate_mode_if_set_mode(self):
        """Prueft set_mode streng: Modus und Boolean sind Pflicht."""
        if self.command == "set_mode":
            if not self.params or self.params.get("mode") not in ALLOWED_MODES:
                raise ValueError(
                    "set_mode benoetigt mode=bademodus|urlaubsmodus"
                )
            if type(self.params.get("active")) is not bool:
                raise ValueError("active muss ein JSON-Boolean sein")
        return self

app = FastAPI(
    title="WPSteuerung API",
    description="API for Heat Pump Control Android App",
    version=API_CONTRACT_VERSION,
)

# Rate-Limiting mit Body-Buffering (Custom Middleware).
# Läuft VOR FastAPI's Body-Parser, puffert den Body, prüft Limit,
# und reicht Request mit intaktem Body an FastAPI weiter.


# App-Huelle (HTML-Seite, Service Worker, Manifest, Icons): Diese Dateien
# gehoeren NICHT ins Rate-Limit. Der Service Worker laedt sie bei jeder
# Installation nach - ein 429 auf einer dieser Anfragen liess die komplette
# Installation scheitern ("ServiceWorker script ... encountered an error
# during installation", 17.10.2026).
_APP_SHELL_PATHS = {
    "/", "/index.html", "/service-worker.js", "/manifest.json",
    "/icon-192.png", "/icon-512.png",
}
# Die Huelle wird praktisch nie limitiert. Sie bekommt einen eigenen
# Limit-Tier, damit sie sich das Kontingent nicht mit /status teilt.
_APP_SHELL_LIMIT = 10 ** 6


class RateLimitMiddleware(BaseHTTPMiddleware):
    """
    Rate-Limit-Middleware mit Body-Buffering.
    Läuft VOR FastAPI's Body-Parser, puffert den Body, prüft Limit,
    und reicht Request mit intaktem Body an FastAPI weiter.
    Eigener Prozess-Counter (Fixpunkt-Fenster), unabhaengig von slowapi.
    """
    def __init__(self, app, limiter: Limiter):
        super().__init__(app)
        self.limiter = limiter
        self._counters = {}

    async def dispatch(self, request: Request, call_next):
        # 1. Key bestimmen (nur Headers, kein Body!)
        key = self._get_key(request)

        # 2. Rate-Limit pruefen mit eigenem Counter (unabhaengig von slowapi-Storage-API)
        # Fixpunkt-Fenster: pro (key, minute) ein Zaehler im Prozess-Speicher.
        now = time.time()
        window = int(now // 60)
        # Counter pro Client + Limit-Tier: schreibende Endpoints
        # (/control etc., Limit 10) teilen sich nicht mit /status (Limit 100).
        limit = self._get_limit_for_path(request.url.path)
        limit_key = f"{key}:{limit}:{window}"

        current = self._counters.get(limit_key, 0) + 1
        self._counters[limit_key] = current

        # Alte Fenster aufraeumen (Memory-Leak-Schutz)
        if len(self._counters) > 4096:
            stale = [k for k in self._counters if int(k.rsplit(':', 1)[1]) < window]
            for k in stale:
                self._counters.pop(k, None)

        if current > limit:
            retry_after = 60 - (int(now) % 60)
            return JSONResponse(
                status_code=429,
                content={"detail": "Rate limit exceeded", "retry_after": retry_after},
                headers={"Retry-After": str(retry_after)},
            )
        

        # 3. Body puffern (Stream konsumieren, aber für FastAPI neu aufbereiten)
        body = await request.body()
        request._body = body

        async def buffered_receive():
            return {"type": "http.request", "body": body, "more_body": False}
        request._receive = buffered_receive

        return await call_next(request)

    def _get_key(self, request) -> str:
        # 1. API-Key (bester Identifier)
        api_key = request.headers.get("X-API-Key")
        if api_key:
            # Hash statt Klartext-Teilstring: leakt keinen Key-Anteil und ist
            # auch bei kurzen Keys kollisionsarm (slowapi nutzt den String nur
            # als Bucket-Identifier).
            import hashlib
            key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]
            return f"apikey:{key_hash}"
        # 2. X-Forwarded-For - aber NUR, wenn die Gegenstelle ein
        #    vertrauenswuerdiger Proxy ist (WPS_TRUST_PROXY). Der Header ist
        #    frei setzbar: ohne diese Pruefung haette sich ein Angreifer pro
        #    selbst gewaehltem X-Forwarded-For ein eigenes Rate-Limit-Bucket
        #    bauen koennen - das Limit waere wirkungslos gewesen.
        if _ist_vertrauenswuerdiger_proxy(request):
            forwarded = request.headers.get("X-Forwarded-For")
            if forwarded:
                # Die Kette kann mehrere Proxies enthalten; der erste Eintrag
                # ist der vom Proxy gesehene Client.
                return f"forwarded:{forwarded.split(',')[0].strip()}"
        # 3. Fallback: Remote-IP
        return get_remote_address(request)

    def _get_limit_for_path(self, path: str) -> int:
        """Bestimmt Limit basierend auf Pfad."""
        # Huelle/Service Worker VOR allem anderen: Diese Anfragen entscheiden,
        # ob die WebApp ueberhaupt startet. Ein 429 brach die Service-Worker-
        # Installation ab (17.10.2026).
        if path in _APP_SHELL_PATHS or path.startswith("/static/"):
            return _APP_SHELL_LIMIT
        # Lokale Fremd-Bibliotheken (Chart.js, Zoom-Plugin): gehoeren zur
        # App-Huelle. Ein 429 wuerde den Chart erneut killen - und die
        # WebApp waere genau deshalb unvollstaendig.
        if path.startswith("/vendor/"):
            return _APP_SHELL_LIMIT
        if path.startswith("/config/export"):
            return 30  # 30/min fuer Export (VOR /config pruefen!)
        if path.startswith("/control") or path.startswith("/command") or path.startswith("/config"):
            return 10  # 10/min fuer schreibende Endpoints
        return 100  # Default 100/min


limiter = Limiter(key_func=lambda r: "global", default_limits=["100/minute"])
app.state.limiter = limiter
app.add_middleware(RateLimitMiddleware, limiter=limiter)
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Antworten komprimieren. Die API liefert fast nur JSON mit Zahlen - das
# komprimiert um Faktor 10-35. Gemessen an der 7-Tage-History: 52 KB -> 1,5 KB.
# Das hilft vor allem, wenn die WebApp ueber den Cloudflare-Tunnel im
# Mobilfunk laeuft - jeder eingesparte Byte zaehlt dort.
# Der Browser dekomprimiert transparent ("Accept-Encoding: gzip").
# Unter 1 KB wird nichts komprimiert: da ist der Overhead groesser als der
# Gewinn (z. B. /health beim 5-Sekunden-Polling).
app.add_middleware(GZipMiddleware, minimum_size=1024)

# Live-Daten niemals durch Browser, FastAPI-Proxy oder Service Worker cachen.
_LIVE_NO_STORE_PATHS = {
    "/status", "/health", "/history", "/history/regeln",
    "/control", "/command", "/config", "/config/export", "/debug/csv", "/analysis/quality",
}


@app.middleware("http")
async def add_live_no_store_headers(request: Request, call_next):
    response = await call_next(request)
    if request.url.path in _LIVE_NO_STORE_PATHS or request.url.path.startswith("/history/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response

# CORS: Standardmaessig keine fremden Origins. Auf dem Pi koennen erlaubte
# Origins explizit als WPS_CORS_ORIGINS="https://domain,http://localhost:..." gesetzt werden.
if CORS_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ORIGINS,
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "X-API-Key"],
    )

# Static files: Serve webapp directory
_webapp_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "webapp")
_webapp_dir = os.path.normpath(_webapp_dir)
if os.path.isdir(_webapp_dir):
    app.mount("/static", StaticFiles(directory=_webapp_dir), name="static")

# Die Routen der App-Huelle (/, /index.html, /service-worker.js,
# /manifest.json, /icon-*.png) und der vendorten Bibliotheken (/vendor/...)
# liegen in `api_shell.py` (Router-Split). Sie werden am Ende dieser Datei
# eingebunden und hier re-exportiert (siehe unten).


# Global state references. /status liest nur aus dem Snapshot; Schreib-/Config-
# Routen behalten den echten Main-Loop-State fuer die Queue.
shared_state = None
control_state = None
control_funcs = None


def init_api(state, funcs):
    global shared_state, control_state, control_funcs
    control_state = state
    shared_state = build_status_snapshot(state)
    control_funcs = funcs


def update_status_snapshot(state) -> None:
    """API-Snapshot atomar durch eine konsistente Kopie ersetzen."""
    global shared_state
    shared_state = build_status_snapshot(state)


def _control_state():
    if getattr(shared_state, "_is_status_snapshot", False):
        return control_state
    return shared_state

# Die Routen /debug/lernstand, /health, /errors sowie die Helfer fuer
# SD-Karten-Status, Versions-/Hardware-Kennung und die Fehlerhistorie liegen
# in pi_health.py (Router-Split). Einbindung/Re-Export am Ende dieser Datei.

def _solar_stale_status() -> bool:
    """True, wenn Solax-Daten aelter als der Stale-Schwellwert sind."""
    if shared_state is None:
        return True
    try:
        last_api_call = getattr(shared_state.solar, 'last_api_call', None)
        if not isinstance(last_api_call, datetime):
            return True
        jetzt = now_for(shared_state)
        if jetzt.tzinfo is None and last_api_call.tzinfo is not None:
            jetzt = last_api_call.replace(tzinfo=None)
        return (jetzt - last_api_call).total_seconds() / 60.0 > SOLAR_DATA_STALE_THRESHOLD_MIN
    except Exception as exc:
        # Bei fehlerhaftem Zeitstempel lieber stale als eine potentiell
        # nicht existente Soladatenquelle als frisch ausgeben.
        logging.warning("Solar-Stale-Status nicht ermittelbar: %s", exc)
        return True


def _solar_age_s() -> Optional[int]:
    """Alter der Solax-Livedaten in Sekunden (None, wenn nicht ermittelbar).

    Macht die Datengranularitaet sichtbar: ``get_solax_data`` liefert bis zu
    5 min die gecachte Antwort (CACHE_TTL), obwohl der Refresh-Loop alle 60 s
    laeuft. Im Bestandslog lagen 38 % der Regelentscheidungen auf 3-5 min alten
    Daten. Der Stale-Schutz greift erst bei 15 min - das Alter selbst war
    bisher nur im Systemlog ("Alter=Xs") sichtbar, nicht in der WebApp.
    """
    if shared_state is None:
        return None
    try:
        last_api_call = getattr(shared_state.solar, "last_api_call", None)
        if not isinstance(last_api_call, datetime):
            return None
        jetzt = now_for(shared_state)
        if jetzt.tzinfo is None and last_api_call.tzinfo is not None:
            jetzt = last_api_call.replace(tzinfo=None)
        return max(0, int((jetzt - last_api_call).total_seconds()))
    except Exception as exc:
        logging.debug("Solax-Datenalter nicht ermittelbar: %s", exc)
        return None


# Cache fuer das historische 14-Tage-Mittel der Einspeisung (Wh/qm).
# Grund: /status wird vom Dashboard alle 5 s abgefragt; ein vollstaendiger
# pd.read_csv() ueber ALLE 20 Spalten pro Aufruf kostet auf dem Pi spuerbar
# RAM/CPU (Benchmark: 25.9 MB vs 7.5 MB Peak bei 126k Zeilen). Der 14-Tage-
# Mittelwert aendert sich langsam -> 30-Minuten-Cache wie in pv_profil.py.
# Zusaetzlich bewusst OHNE pandas: ein pandas-Import kostet dauerhaft ~70 MB
# RSS und hat am 15.09. mit zum OOM-Kill (status=9/KILL) auf dem Pi gefuehrt.
_HIST_WH_QM_CACHE: dict = {"zeit": None, "wert": None}
HIST_WH_QM_TTL_SEC: int = 1800


# --- Cache fuer die /history-Route ---------------------------------------
#
# Jeder Klick auf ein Zeitfenster (1h/6h/24h/7T) las bisher die CSV neu.
# Bei 17 MB und 100.000 Zeilen sind das ~0,4 s Rechenzeit und ~100 MB
# RAM-Spitze auf dem Pi (deque ueber die ganze Datei). Der Cache macht aus
# dem wiederholten Klick einen Zugriff.
#
# Zwei Bedingungen fuer den Cache-Key:
# - hours: je Zeitfenster ein eigener Eintrag.
# - (Groesse, mtime) der CSV: die Datei waechst alle 10 s (Main-Loop).
#   Ohne diese Invalidierung wuerde die Anzeige bis zu 30 s alt sein.
#
# Der Cache ist LRU-begrenzt (HISTORY_CACHE_MAX_EINTRAEGE), damit ein
# Dauer-Poller die RAM des Pi nicht unbegrenzt aufblaest. Die gespeicherten
# Antworten sind bereits downsampled (max. 5000 Punkte) - das sind wenige
# hundert KB pro Eintrag.
_HISTORY_CACHE: "OrderedDict[int, tuple]" = OrderedDict()
HISTORY_CACHE_TTL_SEC: int = 30
HISTORY_CACHE_MAX_EINTRAEGE: int = 4

# --- RAM-Schutz fuer die teuren /status-Zusatzauswertungen ----------------
#
# BUGFIX (23.10.2026): /status wird vom Dashboard alle 5 s abgefragt. Bei
# jedem Cache-Miss wurden dabei das 14-Tage-PV-Profil (~30 MB Spitze) und
# der historische Wh/m2-Mittelwert (~27 MB Spitze) berechnet. Auf dem Pi
# (416 MB total, nach dem Start ~200 MB frei) addiert sich das zu den
# gleichzeitigen /history-Lesevorgaengen - am 23.10.2026 hat der Kernel den
# Prozess mit "Out of memory" beendet.
#
# Die Zusatzauswertungen sind Anzeige-Komfort, keine Regelgroesse. Ist der
# freie Speicher knapp, werden sie uebersprungen (fail-open: die Karte in
# der WebApp bleibt fuer diesen Durchlauf leer). Die Grenze liegt bewusst
# unter dem, was im Betrieb normal frei ist (Befund 18.-23.10.2026:
# 60-200 MB), aber deutlich ueber dem, was eine 30-MB-Spitze braucht.
RAM_SCHUTZ_MIN_VERFUEGBAR_KB: int = RAM_KRITISCH_VERFUEGBAR_KB
#: Erst ab diesem Wert gilt der RAM wieder als ausreichend (Hysterese).
#: BUGFIX (23.10.2026): Ohne Hysterese flatterte der Schutz im Sekundentakt
#: um die 60-MB-Schwelle - Log und Telegram wurden mit "RAM knapp" /
#: "RAM wieder ausreichend" geflutet (Betriebslog 13:32).
RAM_SCHUTZ_ERHOLUNG_KB: int = 90 * 1024

#: Merkt, ob der RAM-Schutz gerade greift - fuer eine einzige Meldung je
#: Episode statt einer Log-Zeile alle 5 Sekunden.
_RAM_SCHUTZ_AKTIV: dict = {"aktiv": False}

# --- Beobachtbarkeit: langsame Antworten und Fehler der WebApp ------------
#
# BUGFIX (23.10.2026): Zwei Fehlerklassen waren im Steuerungs-Log UNSICHTBAR,
# weil sie ausserhalb des Servers passieren:
#
#   1. Eine langsame Route. `/status` brauchte 19,7 s, die WebApp bricht
#      nach STATUS_TIMEOUT_MS = 8000 ab - und zwar stumm (AbortError wird
#      bewusst nicht in die Konsole geschrieben). Im Log stand nichts.
#   2. Ein Fehler im Browser (JS/Render). Er bleibt beim Nutzer auf dem
#      Geraet; auf dem Handy ist keine Konsole erreichbar.
#
# Deshalb: langsame Antworten werden serverseitig gemeldet, und die WebApp
# meldet ihre Fehler an /debug/clientfehler. Beides gedrosselt - ein
# Dauerzustand soll nicht das Log und nicht Telegram fluten.
_SLOW_RESPONSE_SCHWELLE_MS: float = 3000.0
_MELDUNG_DROSSEL_SEC: float = 300.0
_letzte_meldung: dict = {}
#: Abbruchgrenze der WebApp (`STATUS_TIMEOUT_MS` in webapp/index.html).
#: Befund 24.10.2026: von 8 auf 12 s angehoben - die Meldung muss mitgehen,
#: sonst nennt das Log eine Grenze, die der Client gar nicht mehr hat.
WEBAPP_STATUS_TIMEOUT_SEC: float = 12.0

# --- Single-Flight fuer die teuren /status-Zusatzauswertungen -------------
#
# BUGFIX (23.10.2026): Nach jedem Neustart sind die 30-Minuten-Caches
# (PV-Profil, 14-Tage-Wh/m2) kalt. Die WebApp pollt alle 5 s - dadurch
# rechneten bis zu vier Anfragen dieselbe Auswertung GLEICHZEITIG.
# Gemessen im Betriebslog: "/status brauchte 10.7 s" direkt nach dem
# Deploy, die WebApp bricht nach 8 s ab. Jetzt rechnet nur EINE Anfrage;
# die anderen liefern in dieser Zeit ohne Profil (die Werte kommen mit dem
# naechsten Poll aus dem dann gefuellten Cache).
_auswertung_lock = threading.Lock()
#: True, waehrend die Caches im Hintergrund vorgewaermt werden. Dann ist
#: eine lange Dauer normal und darf keine Warnung erzeugen.
_WAERMT_VOR: bool = False


def _auswertung_starten() -> bool:
    """True, wenn dieser Aufrufer die Auswertung rechnen darf.

    Nicht blockierend: Laeuft bereits eine, gibt es False - der Aufrufer
    antwortet dann ohne die Zusatzwerte, statt parallel dasselbe zu rechnen.
    """
    return _auswertung_lock.acquire(blocking=False)


def _auswertung_beenden() -> None:
    """Gibt das Single-Flight-Lock frei (nur nach erfolgreichem Start)."""
    try:
        _auswertung_lock.release()
    except RuntimeError:
        logging.debug("Auswertungs-Lock war nicht belegt", exc_info=True)


def _darf_melden(schluessel: str, intervall: float = _MELDUNG_DROSSEL_SEC) -> bool:
    """True, wenn dieser Schluessel seit `intervall` Sekunden nicht gemeldet wurde."""
    jetzt = time.monotonic()
    vorher = _letzte_meldung.get(schluessel)
    if vorher is not None and jetzt - vorher < intervall:
        return False
    _letzte_meldung[schluessel] = jetzt
    return True


def _melde_langsame_antwort(route: str, dauer_ms: float) -> None:
    """Warnt einmalig, wenn eine Route die WebApp-Zeitgrenze reisst.

    Die WebApp bricht nach `WEBAPP_STATUS_TIMEOUT_SEC` ab
    (STATUS_TIMEOUT_MS in index.html) - eine Route, die laenger braucht,
    liefert dem Nutzer also NIE Daten. Ohne diese Meldung sieht das im Log
    wie ein gesunder Dienst aus.

    Zusaetzlich wird jede echte Antwortzeit im Ringspeicher erfasst
    (``_erfasse_antwortzeit``), damit die Diagnose eine P95-Kennzahl liefern
    kann - "langsam" wird so sichtbar, BEVOR die Warnschwelle reisst
    (Backlog-Punkt 2, OFFENE_BEFUNDE.md).
    """
    if _WAERMT_VOR:
        # Beim Vorwaermen ist eine lange Dauer gewollt - keine Warnung und
        # kein Messwert (der 10-s-Startwert wuerde die P95 verzerren).
        return
    _erfasse_antwortzeit(route, dauer_ms)
    if dauer_ms < _SLOW_RESPONSE_SCHWELLE_MS:
        return
    if not _darf_melden(f"langsam:{route}"):
        return
    logging.warning(
        "%s brauchte %.1f s (Warnschwelle %.0f s) - die WebApp bricht nach "
        "%.0f s ab und zeigt dann keine Werte",
        route, dauer_ms / 1000.0, _SLOW_RESPONSE_SCHWELLE_MS / 1000.0,
        WEBAPP_STATUS_TIMEOUT_SEC,
    )


# --- Antwortzeit-Diagnose (P95) --------------------------------------------
#
# Backlog-Punkt 2 (OFFENE_BEFUNDE.md): Die /status-Antwortzeit soll als eigene
# Kennzahl in die Diagnose, damit "langsam" vor dem Timeout sichtbar wird -
# nicht erst als Einzelwarnung, wenn die Schwelle schon gerissen ist.
#
# Der Ringspeicher haelt die letzten `_STATUS_DAUER_MAX` Messwerte (bei 5-s-Poll
# ~5 Minuten). P95 ist robust gegen einzelne Ausreisser (z. B. ein Cache-Miss
# direkt nach dem Deploy).
_STATUS_DAUER_MAX: int = 60
_STATUS_DAUER_BUFFER: "deque" = deque(maxlen=_STATUS_DAUER_MAX)
_status_dauer_lock = threading.Lock()


def _erfasse_antwortzeit(route: str, dauer_ms: float) -> None:
    """Speichert eine Antwortzeit-Messung im Ringspeicher (thread-safe)."""
    with _status_dauer_lock:
        _STATUS_DAUER_BUFFER.append((time.monotonic(), route, float(dauer_ms)))


def _percentile_95(werte) -> "Optional[float]":
    """P95 einer bereits sortierten Liste (Nearest-Rank, robust bei Ausreissern)."""
    if not werte:
        return None
    idx = int(round(0.95 * (len(werte) - 1)))
    idx = max(0, min(len(werte) - 1, idx))
    return werte[idx]


def _status_antwortzeit_kennzahl() -> dict:
    """Diagnose-Kennzahl der /status-Antwortzeit (P95, Max, letzte Messung)."""
    with _status_dauer_lock:
        werte = sorted(d for (_t, _r, d) in _STATUS_DAUER_BUFFER)
        letzte = _STATUS_DAUER_BUFFER[-1][2] if _STATUS_DAUER_BUFFER else None
        messungen = len(_STATUS_DAUER_BUFFER)
    return {
        "messungen": messungen,
        "fenster": _STATUS_DAUER_MAX,
        "p95_ms": (round(_percentile_95(werte), 1) if werte else None),
        "max_ms": (round(werte[-1], 1) if werte else None),
        "min_ms": (round(werte[0], 1) if werte else None),
        "letzte_ms": (round(letzte, 1) if letzte is not None else None),
        # Schwellen mitliefern, damit die WebApp/Diagnose "gruen/gelb/rot"
        # selbst einordnen kann, ohne die Server-Konstanten zu kennen.
        "warnschwelle_ms": _SLOW_RESPONSE_SCHWELLE_MS,
        "timeout_ms": WEBAPP_STATUS_TIMEOUT_SEC * 1000.0,
    }


def _ram_knapp(
    min_kb: int = RAM_SCHUTZ_MIN_VERFUEGBAR_KB,
    erholung_kb: int = RAM_SCHUTZ_ERHOLUNG_KB,
) -> bool:
    """True, wenn fuer eine CSV-Auswertung zu wenig freier RAM bleibt.

    Mit Hysterese: Ist der Schutz bereits aktiv, gilt der RAM erst ab
    `erholung_kb` wieder als ausreichend. Ohne diesen Abstand wechselte die
    Anzeige im Sekundentakt, sobald der freie Speicher um die Schwelle
    schwankte.

    Ohne ``/proc`` (Windows, Tests) wird bewusst False geliefert - der
    Schutz darf sich nicht auf Plattformen auswirken, die er nicht kennt.
    """
    try:
        import startup_diagnose
        verfuegbar = startup_diagnose.speicher_werte().get("verfuegbar_kb")
    except (ImportError, AttributeError, OSError) as exc:
        # Ohne /proc (Windows, Tests) oder bei Lesefehlern: Schutz aus.
        logging.debug("RAM-Schutz: Speicherwerte nicht ermittelbar: %s", exc)
        return False
    if not isinstance(verfuegbar, (int, float)):
        return False
    schwelle = erholung_kb if _RAM_SCHUTZ_AKTIV.get("aktiv") else min_kb
    return verfuegbar < schwelle


def _history_cache_key(csv_path: str, hours: int):
    """Cache-Key aus Zeitfenster und CSV-Stand (Groesse + mtime).

    Die CSV waechst alle 10 s. Mit Groesse/mtime im Key invalidiert der
    Cache automatisch, sobald neue Daten dazukommen - die Anzeige bleibt
    also aktuell und ist nicht bis zu 30 s alt.
    """
    try:
        stat = os.stat(csv_path)
        stand = (stat.st_size, int(stat.st_mtime))
    except OSError:
        stand = (0, 0)
    return (hours, stand)


def _history_cache_get(key):
    """Liefert den gecachten Wert oder None (TTL + LRU-Pflege)."""
    eintrag = _HISTORY_CACHE.get(key)
    if eintrag is None:
        return None
    zeit, wert = eintrag
    if (now_for(shared_state) - zeit).total_seconds() > HISTORY_CACHE_TTL_SEC:
        _HISTORY_CACHE.pop(key, None)
        return None
    # Als zuletzt benutzt markieren (LRU).
    _HISTORY_CACHE.move_to_end(key)
    return wert


def _history_cache_set(key, wert):
    """Speichert einen Wert im LRU-Cache und begrenzt die Groesse."""
    _HISTORY_CACHE[key] = (now_for(shared_state), wert)
    _HISTORY_CACHE.move_to_end(key)
    while len(_HISTORY_CACHE) > HISTORY_CACHE_MAX_EINTRAEGE:
        _HISTORY_CACHE.popitem(last=False)


def _history_cache_clear():
    """Leert den History-Cache (fuer Tests und nach einer CSV-Rotation)."""
    _HISTORY_CACHE.clear()


def _parse_zeitstempel(raw):
    """CSV-Zeitstempel robust parsen: ISO-Text ODER Excel-Seriennummer.

    Die heizungsdaten.csv enthaelt historisch beide Varianten (Excel-Export),
    deshalb zuerst der numerische Versuch (Tage seit 1899-12-30).
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return datetime(1899, 12, 30) + timedelta(days=float(text))
    except (ValueError, TypeError, OverflowError):
        pass
    try:
        dt = datetime.fromisoformat(text)
        # Zeitzonen-Info entfernen fuer konsistenten Vergleich mit
        # datetime.now() (naive) in der Cache-Logik (_historisches_wh_qm)
        return to_naive(dt)
    except (ValueError, TypeError):
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _to_float(val):
    """CSV-Wert still in einen endlichen float umwandeln (sonst None)."""
    if val is None:
        return None
    try:
        number = float(str(val).strip())
    except (ValueError, TypeError, OverflowError):
        return None
    return number if math.isfinite(number) else None


#: Spalten der /history-Antwort in genau der Reihenfolge, in der die Route
#: sie liest (Index 0 = Zeitstempel, 5 = Kompressor).
HISTORY_SPALTEN = (
    "Zeitstempel", "T_Oben", "T_Mittig", "T_Unten", "T_Verd",
    "Kompressor", "Einschaltpunkt", "Ausschaltpunkt",
)

#: Feinste Sampling-Stufe aus ``_history_sampling_seconds``. Beim Einlesen
#: wird darauf vorverdichtet, damit die Zeilen nicht alle im RAM landen.
HISTORY_MIN_SAMPLING_SEC = 60


def _read_csv_tail(csv_path: str, max_rows: int = 25000, spalten=None):
    """Liest einen CSV-Tail als Liste von Tupeln (nur benoetigte Spalten).

    BUGFIX (23.10.2026): Die Funktion las die KOMPLETTE Datei Zeile fuer
    Zeile ein (`deque(reader, maxlen=N)` ueber den ganzen Leser) und hielt
    die letzten N Zeilen zusaetzlich als Liste mit allen Spalten. Bei
    `/history?hours=168` (max_rows=100.000) waren das gemessen 113 MB
    Spitze - auf dem Pi der Weg in den OOM-Kill (23.10.2026,
    anon-rss:178 MB bei 416 MB Gesamt-RAM).

    Jetzt wird der Tail ueber ``csv_tail`` gelesen: erst der Byte-Offset
    der letzten N Zeilen (Rueckwaertslesen in Bloecken), dann wird
    gestreamt und sofort auf die angeforderten Spalten projiziert. Die
    vorderen Dateiteile werden nie gelesen.

    Rueckgabe: (rows, quality) - Liste von Tupeln in der Reihenfolge der
    angeforderten Spalten (fehlende Spalte -> None) und die Qualitaet
    (invalid_rows, null_bytes, header, rows).

    Hinweis: Fuer die grossen Zeitfenster wird diese Funktion nicht mehr
    benutzt - /history verdichtet beim Lesen (``_sammle_history``) und das
    historische PV-Mittel summiert direkt (``csv_tail.streame_tail``).
    Sie bleibt als Listen-Variante fuer kleine Auswertungen und als
    Referenz in den Tests erhalten (dort wird der Speichergewinn gegen
    genau diese Materialisierung gemessen).
    """
    if spalten is None:
        spalten = HISTORY_SPALTEN
    rows = []
    quality = csv_tail.streame_tail(csv_path, max_rows, spalten, rows.append)
    return rows, quality


def _sammle_history(csv_path: str, cutoff: datetime, max_rows: int):
    """Liest den CSV-Tail und verdichtet ihn beim Lesen auf Minutenwerte.

    BUGFIX (23.10.2026): Vorher wurden erst ALLE Tailzeilen materialisiert
    (bei 7 Tagen 100.000 Tupel = 113 MB Spitze) und erst danach
    heruntergerechnet. Jetzt wird waehrend des Lesens nur die erste Zeile
    je Minute behalten - hoechstens 60 * 24 * 7 = 10.080 Zeilen.

    Das Ergebnis ist identisch zur spaeteren Auswahl in
    ``_downsample_history``: deren Buckets (60/300/600/900/1800 s) sind
    ganzzahlige Vielfache einer Minute, und "erste Zeile je Bucket" bleibt
    beim Vorschichten erhalten.

    Rueckgabe: (zeilen, quality, anzahl_im_zeitraum, letzte_verfuegbar)
      zeilen              - [(ts, tupel)] chronologisch, 1 Zeile je Minute
      quality             - Qualitaet aus ``csv_tail.streame_tail``
      anzahl_im_zeitraum  - echte Zeilenzahl im Zeitraum (fuer quality)
      letzte_verfuegbar   - neuester Zeitstempel der Datei (auch ausserhalb
                            des Zeitraums) - daraus erkennt die Route eine
                            veraltete CSV ("stale_end_s")
    """
    zwischen = []
    zaehler = {"in_range": 0}
    letzter_bucket = None
    letzte_verfuegbar = None
    letzte_in_range = None

    def _verarbeite(row):
        nonlocal letzter_bucket, letzte_verfuegbar, letzte_in_range
        ts = _parse_zeitstempel(row[0])
        if ts is None:
            return
        if letzte_verfuegbar is None or ts > letzte_verfuegbar:
            letzte_verfuegbar = ts
        if ts < cutoff:
            return
        zaehler["in_range"] += 1
        letzte_in_range = (ts, row)
        bucket = int(ts.timestamp() // HISTORY_MIN_SAMPLING_SEC)
        if bucket != letzter_bucket:
            zwischen.append((ts, row))
            letzter_bucket = bucket

    quality = csv_tail.streame_tail(csv_path, max_rows, HISTORY_SPALTEN, _verarbeite)

    if letzte_in_range is not None and (
        not zwischen or zwischen[-1][0] != letzte_in_range[0]
    ):
        # Die Auswahl der Route haengt die JUENGSTE Zeile immer an (siehe
        # _downsample_history). Ohne sie hier waere der letzte Punkt der
        # Minutenanfang statt des echten letzten Messwerts.
        zwischen.append(letzte_in_range)

    return zwischen, quality, zaehler["in_range"], letzte_verfuegbar


def _history_sampling_seconds(hours: int) -> int:
    """Zielintervall der History-Antwort abhängig vom angeforderten Zeitraum."""
    if hours <= 2:
        return 60
    if hours <= 6:
        return 300
    if hours <= 24:
        return 600
    if hours <= 72:
        return 900
    return 1800


def _downsample_history(rows, cutoff: datetime, max_points: int = 5000):
    """Filtert History zeitbasiert und reduziert sie auf wenige Minutenwerte.

    Die Rohdaten bleiben CSV-basiert; nur die JSON-Antwort wird reduziert.
    ``partial`` zeigt an, wenn der gelesene Tail den angeforderten Zeitraum
    nicht vollständig abdeckt.

    ``rows`` sind Tupel (siehe ``_read_csv_tail``) - der Zeitstempel steht
    an Index 0. Dicts (alte Aufrufkonvention) werden ebenfalls akzeptiert.
    """
    parsed = []
    last_available = None
    for row in rows:
        # Die Zeilen kommen als Tupel (siehe _read_csv_tail): Index 0 ist
        # der Zeitstempel. Dicts werden ebenfalls akzeptiert.
        if isinstance(row, dict):
            ts = _parse_zeitstempel(row.get("Zeitstempel"))
        else:
            ts = _parse_zeitstempel(row[0])
        if ts is None:
            continue
        last_available = ts if last_available is None else max(last_available, ts)
        if ts >= cutoff:
            parsed.append((ts, row))
    parsed.sort(key=lambda item: item[0])
    if not parsed:
        return [], {
            "partial": True,
            "returned_hours": 0.0,
            "sampling_seconds": 0,
            "raw_rows_in_range": 0,
            "selected_rows": 0,
            "coverage_start": None,
            "coverage_end": last_available.strftime("%Y-%m-%d %H:%M:%S") if last_available else None,
        }

    sampling = _history_sampling_seconds(max(1, int((parsed[-1][0] - cutoff).total_seconds() / 3600) + 1))
    selected = []
    last_bucket = None
    for ts, row in parsed:
        bucket = int(ts.timestamp() // sampling)
        if bucket != last_bucket:
            selected.append((ts, row))
            last_bucket = bucket
    if selected[-1][0] != parsed[-1][0]:
        selected.append(parsed[-1])
    if len(selected) > max_points:
        step = (len(selected) + max_points - 1) // max_points
        selected = selected[::step]
        if selected[-1][0] != parsed[-1][0]:
            selected.append(parsed[-1])

    raw_start = parsed[0][0]
    raw_end = parsed[-1][0]
    partial = raw_start > cutoff + timedelta(seconds=sampling * 2)
    return [row for _ts, row in selected], {
        "partial": partial,
        "returned_hours": round(max(0.0, (raw_end - cutoff).total_seconds() / 3600), 2),
        "sampling_seconds": sampling,
        "raw_rows_in_range": len(parsed),
        "selected_rows": len(selected),
        "coverage_start": raw_start.strftime("%Y-%m-%d %H:%M:%S"),
        "coverage_end": raw_end.strftime("%Y-%m-%d %H:%M:%S"),
    }


def _berechne_hist_wh_qm(csv_path: str, tage: int = 14, jetzt: datetime = None):
    """Mittlere taegliche Einspeisung in Wh, zeitbasiert integriert.

    FeedinPower ist eine Momentanleistung in Watt. Daher wird jeder Wert mit
    dem tatsaechlichen Abstand zum naechsten Sample multipliziert. Grosse Luecken
    (Service-/SD-Karten-Ausfall) werden nicht als PV-Erzeugung gewertet. Die
    Funktion liest aktuelle Datei und relevante Monatsarchive ohne pandas.
    """
    if jetzt is None:
        jetzt = now_for(shared_state) if shared_state is not None else datetime.now()
    # CSV-Zeitstempel werden bewusst als lokale naive Zeit verarbeitet. Damit
    # Monatsgrenzen und Cache-Zeit garantiert denselben Vergleichstyp.
    jetzt = to_naive(jetzt)
    grenze = jetzt - timedelta(days=max(1, int(tage)))
    if not os.path.exists(csv_path):
        return None

    from pathlib import Path

    basis = Path(csv_path)
    dateien = []
    # Monatsarchive im Format heizungsdaten_YYYY-MM.csv einbeziehen.
    #
    # BUGFIX (23.10.2026): Die Erkennung ueber `glob` + `strptime("%Y-%m")`
    # uebersah Kollisionsdateien ("heizungsdaten_2026-07_143000.csv", die
    # `rotiere_csv_monatlich` bei einer Doppelrotation erzeugt) und
    # verwarf sie still - der Vormonat fehlte dann im Mittelwert. Jetzt
    # gilt dieselbe Definition wie beim Rotieren und Aufraeumen
    # (utils.monatsarchive); je Monat wird die neueste Datei gelesen.
    for monat, pfade in monatsarchive(str(basis.parent), basis.stem).items():
        try:
            monat_dt = datetime.strptime(monat, "%Y-%m")
        except ValueError:
            continue
        monats_ende = (monat_dt.replace(day=28) + timedelta(days=4)).replace(day=1)
        if monats_ende > grenze and monat_dt <= jetzt and pfade:
            dateien.append(Path(pfade[-1]))
    # Archive chronologisch zuerst, aktuelle Datei zuletzt. Die Reihenfolge
    # ist wichtig: die Monatsgrenze wird nur uebernommen, wenn der
    # tatsaechliche Abstand zwischen den Dateien plausibel ist.
    dateien.sort(key=lambda p: p.name)
    if basis not in dateien:
        dateien.append(basis)

    tages_energie: dict = {}
    # 15 Minuten ist dasmaximum fuer einen regulaeren Takt; echte 10/14-Sekunden
    # -Samples werden dadurch korrekt integriert, grosse Ausfallluecken nicht.
    max_gap_sec = 900.0
    previous = None
    letzte_delta_sec = None

    def _integriere(row):
        """Ein Sample in die Tagesbilanz einrechnen (Streaming, ohne Liste).

        BUGFIX (23.10.2026): Vorher wurde der Tail erst als Liste von
        25.000 Tupeln materialisiert (27 MB Spitze, siehe csv_tail). Die
        Rechnung ist 1:1 dieselbe - sie laeuft jetzt waehrend des Lesens.
        """
        nonlocal previous, letzte_delta_sec
        ts = _parse_zeitstempel(row[0])
        feedin = _to_float(row[1])
        if ts is None or feedin is None:
            previous = None
            letzte_delta_sec = None
            return
        if previous is not None:
            previous_ts, previous_feedin = previous
            delta_sec = (ts - previous_ts).total_seconds()
            tag = previous_ts.date()
            if previous_ts.date() != ts.date():
                # Letztes Sample des Vortages noch mit dem
                # plausiblen letzten Intervall abschliessen.
                if 0 < delta_sec <= max_gap_sec:
                    wh = max(0.0, previous_feedin) * delta_sec / 3600.0
                    tages_energie[tag] = tages_energie.get(tag, 0.0) + wh
                elif delta_sec > max_gap_sec and letzte_delta_sec is not None:
                    wh = max(0.0, previous_feedin) * letzte_delta_sec / 3600.0
                    tages_energie[tag] = tages_energie.get(tag, 0.0) + wh
                letzte_delta_sec = None
            elif 0 < delta_sec <= max_gap_sec:
                letzte_delta_sec = delta_sec
                # Nur tatsaechliche Einspeisung; negative Werte
                # sind Netzbezug und keine PV-Erzeugung.
                wh = max(0.0, previous_feedin) * delta_sec / 3600.0
                tages_energie[tag] = tages_energie.get(tag, 0.0) + wh
            elif delta_sec > max_gap_sec:
                letzte_delta_sec = None
        previous = (ts, feedin)

    for datei in dateien:
        try:
            csv_tail.streame_tail(
                str(datei), 25000,
                spalten=("Zeitstempel", "FeedinPower"),
                verarbeite=_integriere,
            )
        except OSError as exc:
            logging.debug("PV-Historie: %s nicht lesbar (%s)", datei, exc)
            # Wie bisher: eine unlesbare Datei bekommt keine
            # Intervallschaetzung am Ende.
            continue

        # Zwischen zwei Monatsdateien wird der letzte Wert nicht kuenstlich
        # verlaengert. Nur der allerletzte Wert der gesamten Zeitreihe bekommt
        # eine Intervallschatzung.
        if datei == dateien[-1] and previous is not None and letzte_delta_sec is not None and 0 < letzte_delta_sec <= max_gap_sec:
            wh = max(0.0, previous[1]) * letzte_delta_sec / 3600.0
            tag = previous[0].date()
            tages_energie[tag] = tages_energie.get(tag, 0.0) + wh

    tages_werte = [wh for tag, wh in tages_energie.items() if tag >= grenze.date()]
    if not tages_werte:
        return None
    return sum(tages_werte) / len(tages_werte)


def _historisches_wh_qm_gecacht(csv_path: str, max_alter_sek: Optional[float] = None):
    """Nur den Cache lesen (KEIN Rechnen) - None, wenn kalt oder zu alt.

    BUGFIX (23.10.2026): Die Berechnung dauerte im Betrieb (23-MB-CSV auf
    der SD-Karte) mehrere Sekunden. Im Request-Pfad blockierte das die
    gesamte /status-Antwort - gemessen 8,4 s, die WebApp bricht nach 8 s ab
    und zeigt dann gar nichts, obwohl Temperaturen und Kompressor-Status in
    Millisekunden bereitstehen.
    """
    jetzt = to_naive(now_for(shared_state) if shared_state is not None else datetime.now())
    zeit = _HIST_WH_QM_CACHE["zeit"]
    if isinstance(zeit, datetime) and zeit.tzinfo is not None:
        zeit = to_naive(zeit)
    grenze = HIST_WH_QM_TTL_SEC if max_alter_sek is None else max_alter_sek
    if not isinstance(zeit, datetime):
        return None
    if (jetzt - zeit).total_seconds() >= grenze:
        return None
    return _HIST_WH_QM_CACHE["wert"]


def _starte_auswertung_im_hintergrund() -> None:
    """Stoesst das Vorwaermen an, ohne den laufenden Request zu blockieren.

    Mehrfachaufrufe sind harmlos: `erwaerme_auswertungen` nimmt das
    Single-Flight-Lock und kehrt sofort zurueck, wenn schon eine laeuft.
    """
    try:
        threading.Thread(
            target=erwaerme_auswertungen, name="pv-auswertung", daemon=True
        ).start()
    except Exception:
        logging.debug("Hintergrund-Auswertung nicht startbar", exc_info=True)


def _historisches_wh_qm(csv_path: str):
    """Gecachter 14-Tage-Mittelwert (hoechstens 1x pro HIST_WH_QM_TTL_SEC)."""
    jetzt = to_naive(now_for(shared_state) if shared_state is not None else datetime.now())
    zeit = _HIST_WH_QM_CACHE["zeit"]
    if isinstance(zeit, datetime) and zeit.tzinfo is not None:
        zeit = to_naive(zeit)
    if zeit is not None and (jetzt - zeit).total_seconds() < HIST_WH_QM_TTL_SEC:
        return _HIST_WH_QM_CACHE["wert"]

    wert = None
    try:
        wert = _berechne_hist_wh_qm(csv_path)
    except Exception as e:
        logging.debug(f"Historisches PV-Mittel nicht berechenbar: {e}")
        wert = None

    _HIST_WH_QM_CACHE["zeit"] = jetzt
    _HIST_WH_QM_CACHE["wert"] = wert
    return wert


_ENTSCHEIDUNGEN_KPI_CACHE: dict = {
    # None = noch nie berechnet. time.monotonic() als Uhr, damit ein
    # NTP-Zeitsprung den Cache nicht dauerhaft "frisch" macht.
    "zeit": None,
    "entscheidungen": [],
    "kpi": {},
}
#: Die Entscheidungs-Historie und die KPIs aendern sich mit dem Regelzyklus,
#: nicht mit dem 5-s-Poll der WebApp. 30 s halten die SD-Karte ruhig; ein
#: 10-s-Cache haette bei 5-s-Poll noch jeden zweiten Request rechnen lassen
#: (2-4 s auf dem Pi = genau die Timeout-Ursache).
_ENTSCHEIDUNGEN_KPI_TTL_SEC = 30.0
#: Single-Flight fuer den Hintergrund-Refresh (nur ein Thread gleichzeitig).
_entscheidungen_refresh_laeuft: bool = False
_entscheidungen_refresh_lock = threading.Lock()


def _berechne_entscheidungen_und_kpis(pc, state) -> tuple:
    """Liest Entscheidungs-Historie + KPIs und fuellt den Cache.

    Das ist der teure Pfad (SD-Karte: 2-4 s auf dem Pi). Er laeuft nur beim
    Vorwaermen (`erwaerme_auswertungen`) oder in einem Hintergrund-Thread -
    niemals direkt im /status-Request.
    """
    entscheidungen_info: list = []
    kpi_info: dict = {}
    try:
        if entscheidungs_log is not None:
            entscheidungen_info = [
                {
                    "ts": e.get("ts"), "gewinner": e.get("gewinner") or "",
                    "grund": e.get("grund") or "",
                    "reason_code": e.get("reason_code") or (e.get("diagnostics") or {}).get("reason_code"),
                    "soll_einschalten": bool(e.get("soll_einschalten")),
                    "laeuft": bool(e.get("kompressor_laeuft")),
                    "regel_empfehlung": e.get("regel_empfehlung"),
                    "handlung_override": e.get("handlung_override"),
                }
                for e in entscheidungs_log.historie(stunden=12, limit=30)
            ]
            wp_leistung_watt = float(getattr(pc, "wp", None) is not None and pc.wp.leistung_watt or 600.0)
            strompreis = float(
                getattr(getattr(state, 'priority_config', None), 'kpi', None)
                and getattr(state.priority_config.kpi, 'strompreis_eur_kwh', 0.35)
                or 0.35
            )
            kpi_info = entscheidungs_log.kpis(wp_leistung_watt, strompreis)
    except Exception as e:
        logging.warning(f"Entscheidungen/KPIs nicht verfuegbar: {e}")

    _ENTSCHEIDUNGEN_KPI_CACHE["zeit"] = time.monotonic()
    _ENTSCHEIDUNGEN_KPI_CACHE["entscheidungen"] = entscheidungen_info
    _ENTSCHEIDUNGEN_KPI_CACHE["kpi"] = kpi_info
    return entscheidungen_info, kpi_info


def _starte_entscheidungen_refresh(pc, state) -> None:
    """Rechnet Historie/KPIs im Hintergrund neu (Single-Flight).

    Mehrfachaufrufe sind harmlos: laeuft schon ein Refresh, kehrt diese
    Funktion sofort zurueck. Der Request wartet nie auf den Thread.
    """
    global _entscheidungen_refresh_laeuft
    with _entscheidungen_refresh_lock:
        if _entscheidungen_refresh_laeuft:
            return
        _entscheidungen_refresh_laeuft = True

    def _job() -> None:
        global _entscheidungen_refresh_laeuft
        try:
            _berechne_entscheidungen_und_kpis(pc, state)
        except Exception:
            logging.debug(
                "Hintergrund-Refresh Entscheidungen/KPIs fehlgeschlagen",
                exc_info=True,
            )
        finally:
            with _entscheidungen_refresh_lock:
                _entscheidungen_refresh_laeuft = False

    try:
        threading.Thread(
            target=_job, name="entscheidungen-kpi", daemon=True
        ).start()
    except Exception:
        with _entscheidungen_refresh_lock:
            _entscheidungen_refresh_laeuft = False
        logging.debug("Entscheidungen/KPI-Refresh nicht startbar", exc_info=True)


def _hole_entscheidungen_und_kpis(
    pc, state, *, rechne_auswertung: bool = False
) -> tuple:
    """Gecachte Entscheidungs-Historie und KPIs fuer /status.

    BUGFIX (24.10.2026): Auf dem Raspberry Pi kostete das Einlesen und
    Parsen der Entscheidungs-Historie (entscheidungs_log.jsonl) bei jedem
    5-Sekunden-Poll 2-4 Sekunden. Wenn zeitgleich Sensor- oder Netzarbeiten
    liefen, ueberschritt /status die 3-Sekunden-Warnschwelle oder riss das
    WebApp-Timeout. Der Cache liefert die Werte in < 1 ms aus dem Speicher.

    Stale-while-revalidate: Der Request (`rechne_auswertung=False`) liest
    AUSSCHLIESSLICH den Cache. Ist er abgelaufen, wird die Neuberechnung im
    Hintergrund angestossen und der letzte gueltige Stand zurueckgegeben -
    genau wie bei den uebrigen teuren /status-Werten. Nur der Vorwaerme-Pfad
    (`rechne_auswertung=True`) rechnet synchron.
    """
    jetzt = time.monotonic()
    zeit = _ENTSCHEIDUNGEN_KPI_CACHE["zeit"]
    if (
        isinstance(zeit, (int, float))
        and not isinstance(zeit, bool)
        and (jetzt - zeit) < _ENTSCHEIDUNGEN_KPI_TTL_SEC
    ):
        return (
            _ENTSCHEIDUNGEN_KPI_CACHE["entscheidungen"],
            _ENTSCHEIDUNGEN_KPI_CACHE["kpi"],
        )

    if rechne_auswertung:
        return _berechne_entscheidungen_und_kpis(pc, state)

    _starte_entscheidungen_refresh(pc, state)
    return (
        _ENTSCHEIDUNGEN_KPI_CACHE["entscheidungen"],
        _ENTSCHEIDUNGEN_KPI_CACHE["kpi"],
    )


@app.get("/status")
def get_status():
    """Statusantwort fuer die WebApp - rechnet NIE die CSV-Auswertungen.

    BUGFIX (23.10.2026): Die teuren Zusatzwerte (PV-Profil, 14-Tage-Wh/m2)
    werden nur noch aus dem Cache gelesen. Ist er kalt, antwortet die Route
    sofort ohne diese Karten und stoesst die Berechnung im Hintergrund an -
    vorher blockierte sie die GESAMTE Antwort (gemessen 8,4 s, die WebApp
    bricht nach 8 s ab und zeigt dann gar nichts, obwohl Temperaturen und
    Kompressor-Status laengst bereitstehen).
    """
    return _status_daten(rechne_auswertung=False)


def _status_daten(rechne_auswertung: bool = False):
    _status_start = time.perf_counter()
    if not shared_state:
        raise HTTPException(status_code=503, detail="System not initialized")

    pc = shared_state.priority_config
    priority_info = {}
    if pc:
        nightsperre = False
        if _is_nachtsperre_aktiv:
            nightsperre = _is_nachtsperre_aktiv(pc, _api_now(shared_state))
        priority_info = {
            "beschreibung": pc.beschreibung,
            "wp_leistung": pc.wp.leistung_watt,
            "zyklus_interval": pc.zyklus.interval_minuten,
            "zyklus_min_laufzeit": pc.zyklus.mindestlaufzeit_minuten,
            "zyklus_min_pause": pc.zyklus.mindestpausenzeit_minuten,
            "zyklus_pv_min_laufzeit": pc.zyklus.pv_min_laufzeit_minuten,
            "nachtsperre_aktiv": nightsperre,
            "nachtsperre_start": pc.sicherheit.nachtsperre_start,
            "nachtsperre_ende": pc.sicherheit.nachtsperre_ende,
            "sicherheit_max": pc.sicherheit.max_temp_c,
            "sicherheit_ueberhitzung": pc.sicherheit.ueberhitzung_c,
            # BEFUND 05.11.2026: `sicherheit.notfall_c` wird von KEINER Regel
            # gelesen - der Notfallschutz (Prio 110) entscheidet ueber
            # `notfallschutz.einschalten_bei_c`. Hier stand der tote Wert,
            # sodass die Statusanzeige eine Schwelle zeigte, die nichts
            # steuert (beide waren zufaellig 36). Ausgeliefert wird jetzt die
            # wirksame Schwelle.
            "sicherheit_notfall": pc.notfallschutz.einschalten_bei_c,
            "regeln": [],
        }
        # PV-Regeln
        for pv in pc.pv_regeln:
            priority_info["regeln"].append({
                "name": pv.name, "typ": "pv", "prio": pv.prioritaet,
                "schwellwert": pv.pv_schwelle_watt,
                "sensor": pv.temperaturfuehler,
                "ein": pv.einschalten_bei_c,
                "aus": pv.ausschalten_bei_c,
            })
        # Notfallschutz (Prio 110, ausgekoppelter Schutzleiter)
        priority_info["regeln"].append({
            "name": "Notfallschutz", "typ": "notfallschutz", "prio": pc.notfallschutz.prioritaet,
            "ein": pc.notfallschutz.einschalten_bei_c,
            "aus": pc.notfallschutz.ausschalten_bei_c,
        })
        # Komfort (ohne Notfall - der steckt jetzt im Notfallschutz)
        priority_info["regeln"].append({
            "name": "Komfort", "typ": "komfort", "prio": pc.komfort.prioritaet,
            "min_pvid": pc.komfort.min_pv_fuer_komfort_watt,
            "ein": pc.komfort.komfort_einschalten_bei_c,
            "aus": pc.komfort.ausschalten_bei_c,
        })
        # Zeitfenster
        priority_info["regeln"].append({
            "name": "Zeitfenster", "typ": "zeitfenster", "prio": pc.zeitfenster.prioritaet,
            "start": pc.zeitfenster.start_uhr,
            "ende": pc.zeitfenster.ende_uhr,
            "ein": pc.zeitfenster.max_temp_fuer_einschalten_c,
            "aus": pc.zeitfenster.max_temp_fuer_einschalten_c,
            "min_pv": pc.zeitfenster.min_pv_watt,
        })
                # Abweichung
        priority_info["regeln"].append({
            "name": "Abweichung", "typ": "abweichung", "prio": pc.abweichung.prioritaet,
            "soll": pc.abweichung.solltemperatur_c,
            "sensor": pc.abweichung.temperaturfuehler,
            "ein": pc.abweichung.einschalten_bei_abweichung_k,
            "aus": pc.abweichung.ausschalten_bei_abweichung_k,
        })
        # Wochenende
        priority_info["regeln"].append({
            "name": "Wochenende", "typ": "wochenende", "prio": pc.wochenende.prioritaet,
            "aktiv": pc.wochenende.aktiv,
            "fruehestens_uhr": pc.wochenende.fruehestens_uhr,
        })
        # MindestTemp-Garantien
        for _mt in pc.mindest_temp.eintraege:
            priority_info["regeln"].append({
                "name": f"MinTemp-{_mt.name}", "typ": "mindesttemp",
                "prio": pc.mindest_temp.prioritaet,
                "sensor": _mt.temperaturfuehler,
                "min_c": _mt.min_temp_c,
                "start": _mt.start_uhr,
                "ende": _mt.ende_uhr,
                "nachtsperre_ueberschreiben": _mt.nachtsperre_ueberschreiben,
            })
        # Batterie-Regel
        priority_info["regeln"].append({
            "name": "Batterie", "typ": "batterie", "prio": pc.batterie.prioritaet,
            "aktiv": pc.batterie.aktiv,
            "min_soc": pc.batterie.min_soc_prozent,
            "max_netzbezug_w": pc.batterie.max_netzbezug_watt,
        })
        # Einspeise-Begrenzung (PV-Shaping am Netzlimit)
        priority_info["regeln"].append({
            "name": "Einspeisung", "typ": "einspeisung", "prio": pc.einspeisung.prioritaet,
            "grenze_w": pc.einspeisung.einspeisegrenze_watt,
            "weiterlauf_w": pc.einspeisung.weiterlauf_ab_watt,
            "aus_c": pc.einspeisung.ausschalten_bei_c,
        })
        # Forecast-Regel (Prognose)
        priority_info["regeln"].append({
            "name": "Forecast", "typ": "forecast", "prio": pc.forecast.prioritaet,
            "aktiv": pc.forecast.aktiv,
            "vorheiz_c": pc.forecast.t_vorheiz_ab_c,
            "max_c": pc.forecast.tmax_c,
            "schlecht_wmq": pc.forecast.fc_schwelle_niedrig_wh,
            "gut_wmq": pc.forecast.fc_schwelle_hoch_wh,
        })
        # AdaptivePV-Regel
        priority_info["regeln"].append({
            "name": "AdaptivePV", "typ": "adaptivepv", "prio": pc.adaptive_pv.prioritaet,
            "aktiv": pc.adaptive_pv.aktiv,
            "basis_w": pc.adaptive_pv.base_threshold_watt,
            "sensor": pc.adaptive_pv.temperaturfuehler,
            "max_c": pc.adaptive_pv.tmax_c,
        })
        # PV-Ueberschuss-Regel (Eigenverbrauch ab einstellbarer Einspeisung,
        # Nutzerwunsch 10.11.2026). Misst die Einspeisung, nicht die Erzeugung.
        # Winter- und Sommer-Schwelle werden beide geliefert: im Sommer-Modus
        # gilt die hoehere Schwelle (erst heizen, wenn die Einspeisung ins
        # Netzlimit laeuft).
        priority_info["regeln"].append({
            "name": "PV_Ueberschuss", "typ": "ueberschuss",
            "prio": pc.pv_ueberschuss.prioritaet,
            "aktiv": pc.pv_ueberschuss.aktiv,
            "schwelle_w": pc.pv_ueberschuss.einspeisung_min_watt,
            "schwelle_w_sommer": getattr(
                pc.pv_ueberschuss, "einspeisung_min_watt_sommer", 0.0
            ),
            "weiterlauf_w": pc.pv_ueberschuss.weiterlauf_ab_watt,
            "sensor": pc.pv_ueberschuss.temperaturfuehler,
            "ein": pc.pv_ueberschuss.einschalten_bei_c,
            "aus": pc.pv_ueberschuss.ausschalten_bei_c,
            "max_c": pc.pv_ueberschuss.oben_max_start_c,
            # Nutzerwunsch 10.11.2026: Batterieladung zaehlt als Ueberschuss -
            # dann nur bis zum Minimum-Soll unten (batterie_aus_c).
            "batterie_w": getattr(
                pc.pv_ueberschuss, "batterie_ladung_min_w", 0.0
            ),
            "batterie_aus_c": getattr(
                pc.pv_ueberschuss, "batterie_ausschalten_bei_c", 0.0
            ),
        })
        # CalcStart-Regel (Mittag und Abend)
        for _cs_name, _cs_uhr in (
            ("CalcStart-Mittag", pc.calculated_start.target_mittag_uhr),
            ("CalcStart-Abend", pc.calculated_start.target_uhr),
        ):
            priority_info["regeln"].append({
                "name": _cs_name, "typ": "calcstart", "prio": pc.calculated_start.prioritaet,
                "aktiv": pc.calculated_start.aktiv,
                "soll_c": pc.calculated_start.solltemperatur_c,
                "ziel_uhr": _cs_uhr,
                "max_c": pc.calculated_start.tmax_c,
            })

    # Regel-Ergebnisse (Entscheidungen) aus State
    regel_ergebnisse = []
    if shared_state.control.alle_ergebnisse:
        for e in shared_state.control.alle_ergebnisse:
            regel_ergebnisse.append({
                "name": e.name,
                "prio": e.prioritaet,
                "aktiv": e.aktiv,
                "einschalten": e.einschalten,  # True/False/None
                "grund": e.grund,
                "reason_code": getattr(e, "reason_code", None),
                "regel_dict": getattr(e, "regel_dict", None),
            })

    # Entscheidungs-Historie + KPIs (gecacht fuer schnelle Antwortzeiten auf dem Pi).
    # Nur der Vorwaerme-/Hintergrundpfad rechnet, der Request liest den Cache.
    entscheidungen_info, kpi_info = _hole_entscheidungen_und_kpis(
        pc, shared_state, rechne_auswertung=rechne_auswertung
    )

    # Boiler-Fuellstand + Taktschutz + Komfort (Punkte A/B/D)
    boiler_info: dict = {}
    try:
        if boiler_modell is not None:
            cfg_bm = getattr(shared_state.priority_config, "boiler_modell", None)
            liter, anteil = boiler_modell.schaetze_warmwasser(
                {"unten": shared_state.sensors.t_unten,
                 "mittig": shared_state.sensors.t_mittig,
                 "oben": shared_state.sensors.t_oben},
                volumen_l=getattr(cfg_bm, "volumen_l", 150.0),
                nutztemp_c=getattr(cfg_bm, "nutztemp_c", 40.0),
                kaltwasser_c=getattr(cfg_bm, "kaltwasser_c", 10.0),
            )
            boiler_info = {"liter_warm": liter, "anteil_prozent": anteil,
                           "volumen_l": getattr(cfg_bm, "volumen_l", 150.0)}
    except Exception as e:
        logging.debug(f"Boiler-Modell nicht verfuegbar: {e}")

    taktschutz_info: dict = {}
    try:
        cfg_ts = getattr(shared_state.priority_config, "taktschutz", None)
        hardware_hist = getattr(shared_state.control, "_hardware_wechsel_historie", None)
        regel_hist = getattr(shared_state.control, "_wechsel_historie", None)
        taktschutz_info = {
            "wechsel_pro_stunde": len(hardware_hist) if hardware_hist else 0,
            "hardware_schaltvorgaenge_pro_stunde": len(hardware_hist) if hardware_hist else 0,
            "regelwechsel_pro_stunde": len(regel_hist) if regel_hist else 0,
            "max_wechsel": getattr(cfg_ts, "max_wechsel_pro_stunde", 8),
            "aktiv_cfg": getattr(cfg_ts, "aktiv", True),
        }
    except Exception as e:
        logging.debug(f"Taktschutz-Status nicht verfuegbar: {e}")

    komfort_info: dict = {}
    try:

        le = getattr(shared_state, "learning_engine_summary", None)
        if le is not None:
            komfort_info = {
                "verletzungen_7d": le.get("komfort_verletzungen_7d", 0),
                "verletzungen_1d": le.get("komfort_verletzungen_1d", 0),
                "grenz_c": 40.0,
                "bonus_vorlauf_h": 0.0,
            }
    except Exception as e:
        logging.debug(f"Komfort-Info nicht verfuegbar: {e}")

    learning_info: dict = {}
    try:
        le = getattr(shared_state, "learning_engine_summary", None)
        if le is not None:
            learning_info = dict(le) if isinstance(le, dict) else {}
    except Exception as e:
        # Ein Fehler im Lernmodul darf nie den kompletten /status in einen
        # HTTP 500 zwingen (sonst zeigt die WebApp dauerhaft nur "500").
        logging.warning(f"Learning-Engine-Info nicht verfuegbar: {e}")
        learning_info = {}

    # Einmal ermitteln und in 'energy' + 'status_indikatoren' wiederverwenden
    solar_stale = _solar_stale_status()
    # Datenalter der Solax-Livedaten (B4b): macht die ~5-min-Cache-Granularitaet
    # sichtbar, ohne den Abruftakt zu aendern (Rate-Limit).
    solar_age_s = _solar_age_s()

    pv_profil_info: dict = {}
    forecast_info: dict = {}
    # RAM-Schutz (BUGFIX 23.10.2026): bei knappem Speicher werden die
    # 14-Tage-Auswertungen uebersprungen - /status darf die Steuerung nicht
    # in den OOM-Kill ziehen. Die Regelung nutzt diese Werte nicht.
    _auswertung_erlaubt = _pv_profil_modul is not None and not _ram_knapp()
    # Kein Single-Flight-Lock mehr im Request: gerechnet wird nur noch im
    # Hintergrund (erwaerme_auswertungen). Der Request liest ausschliesslich
    # den Cache - auch waehrend eine Berechnung laeuft, denn dann steht dort
    # noch der letzte gueltige Wert.
    if _pv_profil_modul is not None:
        # Nur beim Wechsel melden - /status wird alle 5 s abgefragt.
        if not _auswertung_erlaubt and not _RAM_SCHUTZ_AKTIV["aktiv"]:
            _RAM_SCHUTZ_AKTIV["aktiv"] = True
            logging.warning(
                "RAM knapp (< %d MB frei) - PV-Profil und PV-Historie in "
                "/status werden bis zur Erholung uebersprungen",
                RAM_SCHUTZ_MIN_VERFUEGBAR_KB // 1024,
            )
        elif _auswertung_erlaubt and _RAM_SCHUTZ_AKTIV["aktiv"]:
            _RAM_SCHUTZ_AKTIV["aktiv"] = False
            logging.info("RAM wieder ausreichend - /status rechnet PV-Werte wieder")
    try:
        if _auswertung_erlaubt:
            # Forecast-Scaling berechnen (heute vs historisch)
            forecast_today = getattr(shared_state.solar, 'forecast_today', None)
            historische_einspeisung_wh = None
            if _pv_profil_modul is not None and hasattr(_pv_profil_modul, 'berechne_forecast_scaling'):
                # Historischer Wert: 14-Tage-Durchschnitt der CSV. Die Funktion
                # integriert FeedinPower zeitbasiert und liefert Wh (Gesamtanlage).
                if rechne_auswertung:
                    historische_einspeisung_wh = _historisches_wh_qm(HEIZUNGSDATEN_CSV)
                else:
                    historische_einspeisung_wh = _historisches_wh_qm_gecacht(
                        HEIZUNGSDATEN_CSV
                    )
                    if historische_einspeisung_wh is None:
                        # Kalt: Antwort nicht aufhalten, im Hintergrund rechnen.
                        _starte_auswertung_im_hintergrund()

            # Forecast und historische Einspeisung auf dieselbe flächenbezogene
            # Energie beziehen. FeedinPower wird dafür durch die PV-Fläche geteilt.
            forecast_today_wh_m2 = forecast_kwh_m2_to_wh_m2(forecast_today)
            try:
                pv_area = float(
                    getattr(getattr(shared_state.priority_config, "wp", None), "pv_array_size_qm", 10.0)
                )
            except (TypeError, ValueError, OverflowError):
                pv_area = 10.0
            if pv_area <= 0:
                pv_area = 10.0
            historical_wh_m2 = (
                historische_einspeisung_wh / pv_area
                if historische_einspeisung_wh is not None else None
            )
            scaling = None
            if (
                historical_wh_m2 is not None
                and historical_wh_m2 > 0
                and forecast_today_wh_m2 is not None
                and forecast_today_wh_m2 > 0
            ):
                scaling = round(forecast_today_wh_m2 / historical_wh_m2, 3)
                forecast_info["scaling"] = scaling
                forecast_info["historical_feed_in_wh"] = round(historische_einspeisung_wh, 0)
                forecast_info["forecast_irradiation_wh_m2"] = round(forecast_today_wh_m2, 0)
                forecast_info["forecast_vs_historical"] = f"{round((scaling - 1) * 100, 1)}%"

            if rechne_auswertung:
                profil_total = _pv_profil_modul.berechne_profil(
                    forecast_scaling=scaling
                )
            else:
                profil_total = _pv_profil_modul.hole_gecachtes_profil(
                    forecast_scaling=scaling
                )
                if profil_total is None:
                    # Kalt: sofort ohne Profil antworten, im Hintergrund
                    # rechnen. Beim naechsten Poll (5 s) ist es da.
                    _starte_auswertung_im_hintergrund()
                    profil_total = {}
            profil = {hour: round(value / pv_area, 1) for hour, value in profil_total.items()}
            peak = _pv_profil_modul.get_peak_leistung(profil)

            # Forecast ist W/m²; das gelernte Profil ist ebenfalls W/m².
            forecast_hourly = getattr(shared_state.solar, 'forecast_hourly_wm2', None)
            if forecast_hourly and isinstance(forecast_hourly, dict):
                try:
                    forecast_hourly = {k: round(float(v), 1) for k, v in forecast_hourly.items()}
                except (TypeError, ValueError, OverflowError):
                    forecast_hourly = None
            else:
                forecast_hourly = None
            
            pv_profil_info = {
                "stunden": {str(k): v for k, v in sorted(profil.items())},
                "peak_watt": peak,
                "peak_wm2": peak,
                "forecast_stunden": forecast_hourly,
                "forecast_available": forecast_hourly is not None,
            }
    except Exception as e:
        logging.debug(f"PV-Profil/Forecast nicht verfuegbar: {e}")

    status_now = _api_now(shared_state)
    status_age_s = None
    snapshot_at = getattr(shared_state, "_is_status_snapshot_created_at", None)
    if isinstance(snapshot_at, datetime):
        try:
            status_age_s = max(0, int((now_for(shared_state) - snapshot_at).total_seconds()))
        except (TypeError, ValueError, OverflowError):
            status_age_s = None

    response = with_contract_metadata({
        "temperatures": {
            "oben": shared_state.sensors.t_oben,
            "mittig": shared_state.sensors.t_mittig,
            "unten": shared_state.sensors.t_unten,
            "verdampfer": shared_state.sensors.t_verd,
            "boiler": shared_state.sensors.t_boiler
        },
        "compressor": {
            "status": "EIN" if shared_state.control.kompressor_ein else "AUS",
            "runtime_current": str(shared_state.stats.current_runtime).split('.')[0] if shared_state.control.kompressor_ein else "0:00:00",
            "runtime_today": str(shared_state.stats.total_runtime_today).split('.')[0]
        },
        "setpoints": {
            "einschaltpunkt": shared_state.control.aktueller_einschaltpunkt,
            "ausschaltpunkt": shared_state.control.aktueller_ausschaltpunkt,
            "sicherheits_temp": shared_state.sicherheits_temp,
            "verdampfertemperatur": shared_state.verdampfertemperatur
        },
        "mode": build_mode_payload(shared_state),
        "energy": {
            "battery_power": shared_state.solar.batpower,
            "battery_discharge_watt": getattr(shared_state.solar, "battery_discharge_watt", None),
            "battery_charge_watt": getattr(shared_state.solar, "battery_charge_watt", None),
            "energy_source": getattr(shared_state.solar, "energy_source", None),
            "energy_source_detail": getattr(shared_state, "energy_source_detail", None),
            "soc": shared_state.solar.soc,
            "feed_in": shared_state.solar.feedinpower,
            "ac_power": getattr(shared_state.solar, 'acpower', None),
            # Die tatsaechliche PV-Erzeugung (powerdc1 + powerdc2). Nicht zu
            # verwechseln mit `ac_power`: das ist der Wechselstromausgang des
            # Wechselrichter, also Haus plus Netz. Nachts betraegt er rund
            # 250 W, waehrend die Gleichstromseite 0 meldet.
            "pv_generation_w": getattr(shared_state.solar, 'pv_erzeugung', None),
            "hausverbrauch_w": getattr(shared_state.solar, 'hausverbrauch', None),
            "pv_ueberschuss_w": getattr(shared_state.solar, 'pv_ueberschuss', None),
            "forecast_today": getattr(shared_state.solar, 'forecast_today', None),
            "forecast_tomorrow": getattr(shared_state.solar, 'forecast_tomorrow', None),
            "solar_stale": solar_stale,
            # Alter der Livedaten in Sekunden (B4b). Zeigt die ~5-min-Cache-
            # Granularitaet, auch wenn `solar_stale` noch False ist.
            "solar_age_s": solar_age_s,
            "forecast_day2": getattr(shared_state.solar, 'forecast_day2', None),
            # Tagesprognose der kommenden Tage: {ISO-Datum: Wh/m2}.
            # BUGFIX (21.10.2026): Die Legionellenwahl (bester der drei
            # Tage Fr/Sa/So) basiert darauf. Das Feld macht die Auswahl in
            # der WebApp nachvollziehbar - der Plan selbst nennt die
            # Kandidaten bereits in `legionellen_planned_reason`.
            "forecast_tage_wh_m2": getattr(
                shared_state.solar, 'forecast_tage_wh_m2', None),
            "forecast_stale": bool(getattr(shared_state, "forecast_stale", False)),
            "forecast_age_s": getattr(shared_state, "forecast_age_s", None),
            "sunrise": getattr(shared_state.solar, 'sunrise_today', ''),
            "sunset": getattr(shared_state.solar, 'sunset_today', ''),
        },
        "forecast": forecast_info,
        "learning": learning_info,
                "system": {
            "exclusion_reason": shared_state.control.ausschluss_grund or "",
            "last_update": status_now.isoformat(timespec="seconds"),
            "last_update_age_s": status_age_s,
            "loop_heartbeat": getattr(shared_state, "loop_heartbeat", None),
            "consecutive_control_errors": getattr(shared_state.control, "consecutive_control_errors", 0),
        },
        "priority": priority_info,
        "regel_ergebnisse": regel_ergebnisse,
        # Entscheidungs-Historie (letzte 30) + Energiebilanz-KPIs
        "entscheidungen": entscheidungen_info,
        "kpi": kpi_info,
        "boiler": boiler_info,
        "taktschutz": taktschutz_info,
        "komfort": komfort_info,
        "legionellen": {
            "aktiv": getattr(shared_state, 'legionellen_aktiv', False),
            "planned_day": getattr(shared_state, 'legionellen_planned_day', None),
            "planned_time": getattr(shared_state, 'legionellen_planned_time', None),
            "planned_reason": getattr(shared_state, 'legionellen_planned_reason', None),
            "last_done": str(getattr(shared_state, 'legionellen_last_done', '')) if getattr(shared_state, 'legionellen_last_done', None) else None,
            "target_temp_c": getattr(getattr(shared_state, 'priority_config', None), 'legionellen', None).target_temp_c if getattr(getattr(shared_state, 'priority_config', None), 'legionellen', None) else None,
            "max_duration_hours": getattr(getattr(shared_state, 'priority_config', None), 'legionellen', None).max_duration_hours if getattr(getattr(shared_state, 'priority_config', None), 'legionellen', None) else None,
        },
        "pv_profil": pv_profil_info,
        "status_indikatoren": {
            "solar_stale": solar_stale,
            "solar_age_s": solar_age_s,
            # V7: Anzahl Schichtungs-Warmstarts ohne PV/Batterie-Quelle.
            # Im Bestandslog 0 - der Zaehler macht einen Rueckfall sichtbar,
            # ohne das Verhalten zu aendern.
            "schichtung_netz_warmstarts": int(
                getattr(shared_state.control, "schichtung_netz_warmstarts", 0) or 0
            ),
            # Neu: macht die FOLGE des Stale-Zustands sichtbar. Ohne diese
            # Information wirkt "Solar-Daten veraltet" wie eine Nebensache -
            # tatsaechlich pausieren dann alle Quellenregeln und die
            # verbleibende Heizung laeuft ueber das Netz.
            "solar_stale_alarme": int(getattr(shared_state, "solar_stale_meldungen", 0) or 0),
            "solar_stale_hinweis": (
                "PV-/Batterie-/Einspeisungsregeln pausiert - "
                "verbleibende Heizung laeuft aus dem Netz"
                if solar_stale else ""
            ),
            "forecast_stale": bool(getattr(shared_state, "forecast_stale", False)),
            "forecast_age_s": getattr(shared_state, "forecast_age_s", None),
            "verdampfer_shutdowns_stunde": getattr(shared_state.control, 'verdampfer_shutdowns', []),
        },
        "learning_engine": learning_info,
        "debug_info": {
            "solar_power": getattr(shared_state.solar, 'acpower', None),
            "feedin_power": getattr(shared_state.solar, 'feedinpower', None),
            "battery_soc": getattr(shared_state.solar, 'soc', None),
            "kompressor_on": getattr(shared_state.control, 'kompressor_ein', False),
            "active_rule": getattr(shared_state.control, 'active_rule_name', None),
        },
    })
    validate_status_shape(response)
    # BUGFIX (23.10.2026): Dauer messen und ins Log melden. Die WebApp
    # bricht nach WEBAPP_STATUS_TIMEOUT_SEC ab - eine langsamere Route
    # liefert NIE Werte, im Log sah der Dienst bis dahin gesund aus.
    _melde_langsame_antwort("/status", (time.perf_counter() - _status_start) * 1000.0)
    return response


class ClientFehler(BaseModel):
    """Fehlermeldung aus der WebApp (Browser/Handy).

    Bewusst klein und ohne Personenbezug: Meldung, Typ, Seite, Version.
    Die Laengen sind begrenzt, damit ein fehlerhafter Client das Log nicht
    fluten oder den Dienst belasten kann.
    """

    meldung: str = Field(default="", max_length=500)
    typ: str = Field(default="", max_length=80)
    seite: str = Field(default="", max_length=120)
    version: str = Field(default="", max_length=20)


@app.post("/debug/clientfehler")
def client_fehler(
    fehler: ClientFehler,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
):
    """Nimmt einen Fehler aus der WebApp an und schreibt ihn ins Log.

    BUGFIX (23.10.2026): Ein JS-/Render-Fehler blieb bisher auf dem Geraet
    des Nutzers - im Steuerungs-Log stand nichts, und auf dem Handy gibt es
    keine Konsole. Genau deshalb war am 23.10.2026 stundenlang unklar, warum
    die Oberflaeche leer blieb, obwohl /status korrekte Werte lieferte.

    Der Endpunkt ist bewusst wehrlos einfach: nie 500, gedrosselt je Meldung
    (5 Minuten) und ohne Auswirkung auf die Regelung. Er erfordert einen
    API-Key, um Spam und DoS zu verhindern.
    """
    _check_api_key(x_api_key)
    # Payload-Groessenbegrenzung: max. 1 KB fuer Typ + Meldung + Seite
    if len(fehler.meldung or "") > 1000 or len(fehler.typ or "") > 100 or len(fehler.seite or "") > 100:
        raise HTTPException(status_code=413, detail="Payload zu gross")
    try:
        text = f"{fehler.typ or 'Fehler'}: {fehler.meldung or 'ohne Meldung'}"[:400]
        seite = fehler.seite or "unbekannt"
        version = fehler.version or "?"
        if not _darf_melden("client:" + text[:120]):
            return {"ok": True, "geloggt": False, "grund": "gedrosselt"}
        # `kein_telegram`: Die Meldung gehoert ins Log, ist aber kein
        # Betriebsalarm. Ohne diese Markierung wuerde der TelegramHandler
        # (haengt ab WARNING am Root) bei einem Handy im Funkloch im
        # 5-Minuten-Takt Nachrichten schicken.
        logging.warning(
            "WebApp-Fehler (Seite %s, Version %s): %s",
            seite, version, text,
            extra={"kein_telegram": True},
        )
        return {"ok": True, "geloggt": True}
    except Exception:
        # Eine Meldung darf niemals einen Fehler erzeugen.
        return {"ok": False}


def erwaerme_auswertungen() -> None:
    """Fuellt die /status-Caches einmal im Hintergrund (nach dem Start).

    BUGFIX (23.10.2026): Nach jedem Neustart sind PV-Profil und Wh/m2-Mittel
    kalt; die WebApp pollt aber alle 5 s. Gemessen im Betriebslog:
    "/status brauchte 10.7 s" direkt nach dem Deploy - die WebApp bricht
    nach 8 s ab. Hier laeuft die komplette Statusauswertung EINMAL im
    Hintergrund (ueber den Thread-Pool), damit der erste echte Poll den
    Cache vorfindet.

    Aufzurufen aus dem Startpfad (main.setup_application), nicht aus einer
    Route: ein Request darf nie auf das Vorwaermen warten.
    """
    global _WAERMT_VOR
    if shared_state is None:
        return
    if not _auswertung_starten():
        return  # eine Anfrage rechnet bereits - dann ist der Cache gleich warm
    _WAERMT_VOR = True
    try:
        # WICHTIG: mit rechne_auswertung=True - die Route selbst liest nur
        # noch den Cache und wuerde hier nichts fuellen.
        _status_daten(rechne_auswertung=True)
    except Exception as e:
        logging.debug(f"Vorwaermen der Statusauswertung fehlgeschlagen: {e}")
    finally:
        _WAERMT_VOR = False
        _auswertung_beenden()


@app.get("/history/regeln")
def get_history_regeln(
    hours: int = Query(default=24, ge=1, le=336),
    limit: int = Query(default=200, ge=1, le=1000),
):
    """Zeitverlauf der gewinnenden Regel, chronologisch fuer das Chart-Overlay."""
    try:
        eintraege = entscheidungs_log.historie(stunden=hours, limit=limit)
    except Exception as e:
        # `from e` haelt die Ursache in der Kette: ohne das zeigt das
        # Traceback nur den HTTPException und die eigentliche Lesestörung
        # (z. B. JSON-Fehler, Platte voll) verschwindet.
        raise HTTPException(status_code=500, detail=f"Regel-Historie nicht lesbar: {e}") from e

    def _sort_key(e):
        try:
            return _parse_zeitstempel(e.get("ts")) or datetime.min
        except (TypeError, ValueError):
            return datetime.min

    # Die Historie-API liefert normalerweise neueste zuerst. Das Frontend
    # benoettigt fuer denstep-/Overlay-Abgleich dagegen aelteste zuerst.
    eintraege = sorted(eintraege, key=_sort_key)
    return {
        "data": [
            {"timestamp": e.get("ts"), "regel": e.get("gewinner") or "Keine",
             "reason_code": e.get("reason_code"),
             # Override-Hinweis (A2): Regel-Empfehlung vs. tatsaechliche
             # Handlung. So kann die WebApp im Chart-Tooltip erklaeren, warum
             # eine Zeile "-> AUS" bei laufender WP auftaucht.
             "regel_empfehlung": e.get("regel_empfehlung"),
             "handlung_override": e.get("handlung_override"),
             "laeuft": bool(e.get("kompressor_laeuft"))}
            for e in eintraege
        ],
        "count": len(eintraege),
    }


# Die Routen /config, /control, /config/export, /command liegen in
# `api_control.py` (Router-Split). Einbindung/Re-Export am Ende dieser Datei.

def _csv_spaltentypen(kopf, daten):
    """Einfache Typ-Heuristik fuer /debug/csv (ersetzt die pandas-dtype-Ausgabe)."""
    typen = {}
    for i, name in enumerate(kopf):
        werte = [z[i] for z in daten if i < len(z) and str(z[i]).strip() != ""]
        if not werte:
            typen[name] = "leer"
        elif all(_to_float(w) is not None for w in werte):
            typen[name] = "float"
        else:
            typen[name] = "text"
    return typen


@app.get("/debug/zapfvorhaltung")
def debug_zapfvorhaltung(
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
):
    """Beobachtung der Zapfungs-Vorhaltung (BUGFIX 22.10.2026).

    Die Vorhaltung ist die Massnahme, damit "unten" nach der Zapfung
    warm bleibt. Sie ist nur wirksam, wenn zwei Dinge stimmen:
      1) Die Zapfungsmenge ist gelernt (sonst gibt es keine Vorhaltung).
      2) Die berechnete Vorhaltung ist gross genug, um den Verlust
         auszugleichen.

    Dieser Endpunkt zeigt beides - inklusive der Frage "wuerde die
    Vorhaltung den Speicher noch ueberhitzen?" (die Obergrenze ist
    48 C, die Vorhaltung hebt den Sollwert an).

    Kein Schreibzugriff, keine sensiblen Daten (nur Aggregate).
    """
    _check_api_key(x_api_key)
    le = getattr(shared_state, "learning_engine", None)
    if le is None:
        return {"verfuegbar": False, "grund": "keine Lernengine im State"}
    try:
        info = le.get_info()
        daten = getattr(le, "data", None)
        cfg = getattr(daten, "config", None)

        # Speichervolumen und Sollwert fuer die Vorhaltungs-Rechnung.
        vol_l = float(getattr(cfg, "speicher_volumen_l", 0.0) or 0.0)
        soll_c = 42.0
        try:
            from priority_control import _speichervolumen_l
            from json_config import WPSteuerungConfigManager
            mgr = WPSteuerungConfigManager()
            mgr.load_config()
            soll_c = float(
                getattr(mgr.config.abweichung, "solltemperatur_c", 42.0))
            # Das Volumen aus der Fachkonfiguration ist massgeblich.
            fach_vol = _speichervolumen_l(mgr.config)
            if fach_vol:
                vol_l = fach_vol
        except Exception:
            # Gleicher Grundsatz wie bei der Boiler-Obergrenze: der Default ist
            # ein geratener Wert, kein Messwert - das muss im Log stehen.
            logging.warning(
                "Zapfvorhaltung: Solltemperatur/Volumen konnten nicht aus der "
                "Config gelesen werden - arbeite mit Defaults "
                "(42.0 C, Volumen aus der Lernengine)",
                exc_info=True,
            )

        namen = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
        je_tag = {}
        for wd in range(7):
            menge = float(info.get("zapfmenge_je_wochentag", {}).get(str(wd), 0.0) or 0.0)
            n = int(info.get("zapfmenge_samples_je_wochentag", {}).get(str(wd), 0) or 0)
            if menge > 0 and vol_l > 0:
                # Waermebilanz: dT = Q * (T_speicher - T_kalt) / (1,163 * V)
                vorhaltung = menge * (soll_c - 10.0) / (1.163 * vol_l)
            else:
                vorhaltung = 0.0
            je_tag[namen[wd]] = {
                "menge_l": round(menge, 1),
                "samples": n,
                "vorhaltung_k": round(vorhaltung, 2),
                "soll_mit_vorhaltung_c": round(soll_c + vorhaltung, 1),
                "genutzt": bool(menge > 0),
            }

        peak = float(info.get("zapfmenge_peak_l", 0.0) or 0.0)
        peak_vorhaltung = (
            peak * (soll_c - 10.0) / (1.163 * vol_l)
            if peak > 0 and vol_l > 0 else 0.0
        )
        # Sicherheitspruefung: der Sollwert darf die Boiler-Obergrenze
        # (48 C) nicht ueberschreiten.
        #
        # BUGFIX: Der Fallback war ein nacktes `except Exception: pass`. Die
        # Antwort sah dann aus wie eine echte Messung, obwohl der Wert aus dem
        # Default (48.0) stammte - bei abweichender Config also ein falscher
        # Grenzwert ohne jede Spur im Log. Jetzt wird der Grund protokolliert
        # und der Fallback in der Antwort gekennzeichnet.
        grenze = 48.0
        grenze_Quelle = "default"
        try:
            from json_config import WPSteuerungConfigManager
            mgr = WPSteuerungConfigManager()
            mgr.load_config()
            grenze = float(
                getattr(mgr.config.sicherheit, "max_temp_c", 48.0))
            grenze_Quelle = "config"
        except Exception:
            logging.warning(
                "Zapfvorhaltung: Boiler-Obergrenze konnte nicht aus der Config "
                "gelesen werden - falle auf Default 48.0 C zurueck",
                exc_info=True,
            )

        wirksam = peak_vorhaltung > 0.0
        return {
            "verfuegbar": True,
            "sollwert_c": soll_c,
            "speicher_volumen_l": vol_l,
            "boiler_max_c": grenze,
            "boiler_max_Quelle": grenze_Quelle,
            "zapfmenge_global_l": info.get("zapfmenge_global_l"),
            "zapfmenge_peak_l": info.get("zapfmenge_peak_l"),
            "zapfmenge_samples": info.get("zapfmenge_samples"),
            "vorhaltung_peak_k": round(peak_vorhaltung, 2),
            "soll_mit_vorhaltung_c": round(soll_c + peak_vorhaltung, 1),
            "je_wochentag": je_tag,
            "hinweis": (
                "Noch keine Zapfung gelernt - die Vorhaltung ist 0. "
                "Nach 2-3 Zapfungen je Wochentag (etwa 1-2 Wochen) "
                "greift sie."
                if not wirksam else
                (
                    f"Vorhaltung aktiv: +{peak_vorhaltung:.1f}K. "
                    f"Der Sollwert steigt damit auf {soll_c + peak_vorhaltung:.1f}C."
                    + (" ACHTUNG: Das liegt ueber der Boiler-Obergrenze!"
                       if soll_c + peak_vorhaltung > grenze else "")
                )
            ),
        }
    except Exception as e:
        return {"verfuegbar": False, "grund": f"{type(e).__name__}: {e}"}


@app.get("/debug/csv")
def debug_csv(
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
):
    """Geschützte CSV-Qualitätsdiagnose ohne absolute Pfade oder Rohfehler."""
    _check_api_key(x_api_key)
    import os as _os
    from collections import deque
    import csv

    csv_path = HEIZUNGSDATEN_CSV
    # Diagnose gibt bewusst nur den Dateinamen zurück. Ein relativer Pfad
    # könnte bei einem abweichenden Arbeitsverzeichnis ebenfalls interne
    # Verzeichnisnamen preisgeben.
    display_path = os.path.basename(csv_path)
    result = {
        "csv_path": display_path,
        "csv_exists": _os.path.exists(csv_path),
    }
    if result["csv_exists"]:
        result["size_bytes"] = _os.path.getsize(csv_path)
        try:
            anzahl = 0
            _tail = deque(maxlen=1000)
            _erste_datenzeile = ""
            with open(csv_path, "r", encoding="utf-8") as _f:
                _header = _f.readline()
                for _zeile in _f:
                    if anzahl == 0:
                        _erste_datenzeile = _zeile
                    _tail.append(_zeile)
                    anzahl += 1

            reader = csv.reader([_header] + list(_tail))
            kopf = next(reader, [])
            daten = list(reader)
            result["rows"] = anzahl
            result["columns"] = kopf
            _erste_feld = _erste_datenzeile.split(",")[0].strip()
            result["first_timestamp"] = _erste_feld or None
            _letzte = daten[-1] if daten else []
            if "Zeitstempel" in kopf and _letzte:
                result["last_timestamp"] = _letzte[kopf.index("Zeitstempel")].strip() or None
            else:
                result["last_timestamp"] = None
            result["column_types"] = _csv_spaltentypen(kopf, daten)
        except Exception:
            logging.exception("CSV-Debugdiagnose fehlgeschlagen")
            result["read_error"] = "CSV konnte nicht gelesen werden"
    return result

@app.get("/analysis/quality")
def get_analysis_quality():
    """Read-only, redigierter Qualitätsbericht der automatischen Analyse."""
    report_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "logs", "analyse_auto", "quality_report.json",
    )
    # Der Analyse-Timer schreibt bewusst in logs/analyse_auto. In Tests oder
    # bei abweichendem CWD darf der Pfad über die Umgebung gesetzt werden.
    report_path = os.environ.get("WPS_ANALYSIS_QUALITY_FILE", report_path)
    if not os.path.isfile(report_path):
        raise HTTPException(status_code=404, detail="Analyse-Qualitätsbericht noch nicht vorhanden")
    try:
        with open(report_path, "r", encoding="utf-8") as handle:
            report = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        logging.warning("Analyse-Qualitätsbericht nicht lesbar: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Analyse-Qualitätsbericht nicht verfügbar") from exc
    if not isinstance(report, dict):
        raise HTTPException(status_code=503, detail="Analyse-Qualitätsbericht ungültig")
    return report


@app.get("/history")
def get_history(hours: int = Query(default=24, ge=1, le=168)):
    """Get historical data from CSV. Hours must be between 1 and 168 (7 days)."""
    csv_path = HEIZUNGSDATEN_CSV
    if not os.path.exists(csv_path):
        raise HTTPException(status_code=404, detail="No historical data available")

    # Cache: ein erneuter Klick auf dasselbe Zeitfenster (oder ein Poller)
    # soll die CSV nicht erneut lesen. Der Key enthaelt Groesse/mtime der
    # CSV, neue Daten invalidieren den Eintrag also automatisch.
    cache_key = _history_cache_key(csv_path, hours)
    gecacht = _history_cache_get(cache_key)
    if gecacht is not None:
        return gecacht

    try:
        # Fuer 7 Tage reicht der Tail nicht bei 14-Sekunden-Samples.
        # großzügiger Tail plus zeitbasiertes Downsampling hält RAM und Antwort klein.
        max_rows = max(25000, int(hours * 3600 / 5) + 5000)
        cutoff = to_naive(now_for(shared_state)) - timedelta(hours=hours)
        # BUGFIX (23.10.2026): erst beim Lesen auf Minutenwerte verdichten
        # (hoechstens 10.080 Zeilen) statt 100.000 Tailzeilen zu halten.
        zwischen, quality, anzahl_im_zeitraum, letzte_verfuegbar = _sammle_history(
            csv_path, cutoff, min(max_rows, 100000)
        )
        rows, coverage = _downsample_history(
            [row for _ts, row in zwischen], cutoff, max_points=5000
        )
        # Die Vorverdichtung darf die gemeldete Rohzeilenzahl nicht kleiner
        # machen - die WebApp zeigt sie als Abdeckungs-Hinweis.
        coverage["raw_rows_in_range"] = anzahl_im_zeitraum
        # Liegt gar keine Zeile im Zeitraum, nennt die Qualitaet wie bisher den
        # letzten Stand der DATEI (Grundlage fuer "stale_end_s").
        if coverage.get("coverage_end") is None and letzte_verfuegbar is not None:
            coverage["coverage_end"] = letzte_verfuegbar.strftime("%Y-%m-%d %H:%M:%S")
        quality.update(coverage)
        quality["requested_hours"] = hours
        now = to_naive(now_for(shared_state))
        coverage_end = _parse_zeitstempel(quality.get("coverage_end"))
        if coverage_end is not None and now - coverage_end > timedelta(seconds=quality.get("sampling_seconds", 60) * 2):
            quality["partial"] = True
            quality["stale_end_s"] = round((now - coverage_end).total_seconds(), 1)

        # Convert to JSON-friendly format
        data = []
        for row in rows:
            ts = _parse_zeitstempel(row[0])
            if ts is None or ts < cutoff:
                continue
            data.append({
                "timestamp": ts.strftime("%Y-%m-%d %H:%M:%S"),
                "t_oben": _to_float(row[1]),
                "t_mittig": _to_float(row[2]),
                "t_unten": _to_float(row[3]),
                "t_verd": _to_float(row[4]),
                "kompressor": row[5] or "",
                "einschaltpunkt": _to_float(row[6]),
                "ausschaltpunkt": _to_float(row[7]),
            })

        antwort = {
            "data": data,
            "count": len(data),
            "quality": quality,
        }
        _history_cache_set(cache_key, antwort)
        return antwort
    except Exception as e:
        logging.error(f"Error reading history: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error reading history: {str(e)}") from e
# --- Router einbinden (Router-Split) ---------------------------------------
# Die Routen der App-Huelle (/, /index.html, /service-worker.js, /manifest.json,
# /icon-*.png) und der vendorten Bibliotheken (/vendor/...) liegen in
# `api_shell.py`. Sie werden hier eingebunden; die Handler werden re-exportiert,
# damit `api.serve_*` (Tests, api_server.py) unveraendert funktioniert.
# api_shell greift zur Laufzeit ueber `api.<name>` auf den gemeinsamen Zustand
# zu - deshalb steht der Import bewusst hier am Ende (nach `app`, `_webapp_dir`).
from api_shell import (  # noqa: E402, F401
    router as _shell_router,
    serve_chart_js,
    serve_chart_zoom_js,
    serve_icon_192,
    serve_icon_512,
    serve_index,
    serve_index_html,
    serve_manifest,
    serve_service_worker,
)

# Hinweis: FastAPI 0.140 verpackt include_router-Routen in ein
# `_IncludedRouter`-Objekt (ohne `.path`), statt sie flach in `app.routes` zu
# legen. Die Tests (und die Routen-Inspektion) erwarten flache Eintraege - daher
# werden die Routen des Shell-Routers direkt an app.routes angehaengt. Das
# entspricht dem include_router-Verhaeltnis aelterer FastAPI-Versionen.
app.routes.extend(_shell_router.routes)





# --- Health-Router einbinden (Router-Split) ---
from api_health import (  # noqa: E402, F401
    router as _health_router,
    debug_lernstand,
    health_status,
    errors_endpoint,
    fehler_historie,
    _parse_fehlerzeilen,
    _fehler_einstufung,
    _read_error_tail,
    _sd_karten_status,
    _versions_kennung,
    _hardware_status,
    ERROR_LOG_DATEI,
    ERROR_TAIL_BYTES,
    _ERROR_CACHE,
)
app.routes.extend(_health_router.routes)

# --- Control-Router einbinden (Router-Split) ---
from api_control import (  # noqa: E402, F401
    router as _control_router,
    update_config,
    control_system,
    export_config,
    handle_command,
)
app.routes.extend(_control_router.routes)
