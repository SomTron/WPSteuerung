"""FastAPI-Endpunkte der WPSteuerung.

Stellt Status, Historie, Konfiguration und Steuerbefehle bereit.
Alle schreibenden Endpunkte sind durch einen API-Key geschuetzt
und rate-limitiert.
"""
try:
    from constants import DEFAULT_BOILER_MAX_C, SOLAR_DATA_STALE_THRESHOLD_MIN
except ImportError:
    SOLAR_DATA_STALE_THRESHOLD_MIN = 15
    DEFAULT_BOILER_MAX_C = 48.0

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

from utils import HEIZUNGSDATEN_CSV, monatsarchive, parse_csv_zeitstempel, to_naive
import csv_tail
from constants import RAM_KRITISCH_VERFUEGBAR_KB
from clock import now_for
from status_snapshot import build_status_snapshot
from blocking_codes import INFO_BLOCKING_CODES, blocking_code as _blocking_code
from api_contract import API_CONTRACT_VERSION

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
        # Gewinner der aktuellen Regel-Bewertung (kann sich vom laufenden
        # Zyklus unterscheiden; leer = keine Regel mit klarer Entscheidung).
        "winner_rule": (getattr(control, 'winner_rule_name', None) or ""),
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

# API-Doku (Swagger /docs, Redoc, OpenAPI-Schema) ist im Produktivbetrieb
# AUS: Die Routen waren ohne API-Key erreichbar und verrieten die komplette
# API-Struktur (/docs und /redoc live mit HTTP 200 geprueft, /openapi.json
# zudem mit HTTP 500). Nur fuer lokale Diagnose explizit freischaltbar:
#   WPS_API_DOCS=1   (systemd-Environment; Werte 1/true/yes/on, beliebiges
#                    Gross/Klein). Default und alles andere = AUS.
API_DOCS_ENABLED = (os.environ.get("WPS_API_DOCS") or "").strip().lower() in {
    "1", "true", "yes", "on",
}

app = FastAPI(
    title="WPSteuerung API",
    description="API for Heat Pump Control Android App",
    version=API_CONTRACT_VERSION,
    docs_url="/docs" if API_DOCS_ENABLED else None,
    redoc_url="/redoc" if API_DOCS_ENABLED else None,
    openapi_url="/openapi.json" if API_DOCS_ENABLED else None,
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
    "/icon-192.png", "/icon-512.png", "/favicon.ico",
    # CSS/JS der WebApp (aus index.html ausgelagert). Gehoeren zur Huelle und
    # werden bei jeder Installation nachgeladen - ein 429 wuerde die
    # Installation/Anzeige beschädigen (siehe Service-Worker-Hinweis oben).
    "/app.css", "/app.js",
    # Source-Map zu Chart.js (kein 404 in den Devtools).
    "/vendor/chart.umd.js.map",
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
        # Kein "/static/" mehr: Der Mount ist entfernt (siehe unten) -
        # die Huelle laeuft ausschliesslich ueber die expliziten Routen.
        if path in _APP_SHELL_PATHS:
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
    "/metrics",
}


# --- Sicherheits-/Cache-Header fuer die App-Huelle (Punkte 4+5) ----------
# Strikte CSP nur fuer die Huelle (HTML/JS/CSS/Vendor/Manifest/Icons), NICHT
# fuer die API: /docs (Swagger) braucht Inline-Skripte und wuerde sonst
# brechen; JSON-Antworten brauchen keine CSP. Skripte ausschliesslich 'self'
# (keine Inline-Handler mehr - data-action-Delegation in app.js). Auch
# Inline-Styles sind entfernt (Utility-Klassen in app.css + hidden; die
# dynamischen Balkenhoehen setzt die WebApp per data-bh/data-bp + CSSOM) -
# daher KEIN style-src-attr 'unsafe-inline' mehr in der CSP. Stylesheet-
# Elemente bleiben 'self'+Fonts.
_WEBAPP_CSP = (
    "default-src 'self'; script-src 'self'; "
    "style-src 'self' https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; "
    "connect-src 'self' https://fonts.googleapis.com https://fonts.gstatic.com; "
    "worker-src 'self'; manifest-src 'self'; object-src 'none'; "
    "base-uri 'self'; frame-ancestors 'none'"
)
_SHELL_PATHS = {
    "/", "/index.html", "/app.js", "/app.css",
    "/service-worker.js", "/manifest.json",
    "/icon-192.png", "/icon-512.png", "/favicon.ico",
}
# Bewusst OHNE "/static/": Der fruehere StaticFiles-Mount ist entfernt
# (siehe unten) - alles unter /static ist jetzt 404, die Huelle laeuft
# ausschliesslich ueber die expliziten Routen in api_shell.py.
_SHELL_PREFIXE = ("/vendor/",)


def _ist_shell_pfad(pfad: str) -> bool:
    """True fuer alle Pfade der WebApp-Huelle (fuer CSP/Cache-Header)."""
    return pfad in _SHELL_PATHS or pfad.startswith(_SHELL_PREFIXE)


@app.middleware("http")
async def add_live_no_store_headers(request: Request, call_next):
    response = await call_next(request)
    pfad = request.url.path
    if pfad in _LIVE_NO_STORE_PATHS or pfad.startswith("/history/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    elif _ist_shell_pfad(pfad):
        # Huelle: nie blind aus dem HTTP-Cache ausliefern (sonst alte Fassung
        # nach einem Deploy), aber bedingte Anfrage erlaubt (ETag/Last-Modified
        # der FileResponse) - Wiederholungsladung kostet nur einen 304.
        response.headers["Cache-Control"] = "no-cache, max-age=0, must-revalidate"
        response.headers["Content-Security-Policy"] = _WEBAPP_CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        # HSTS nur, wenn die Anfrage tatsaechlich per HTTPS kam - direkt
        # (request.url.scheme) oder ueber den Proxy-Header X-Forwarded-Proto
        # (Nginx/Cloudflare/Tailscale terminieren TLS vor der API). Auf
        # lokalem HTTP wuerde HSTS den Browser sonst fuer ein Jahr auf
        # HTTPS zwingen und die lokale Erreichbarkeit brechen.
        proto = (request.headers.get("x-forwarded-proto") or "").strip().lower()
        if request.url.scheme == "https" or proto == "https":
            response.headers["Strict-Transport-Security"] = (
                "max-age=31536000; includeSubDomains"
            )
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

# App-Huelle (webapp/): KEIN StaticFiles-Mount mehr. Ein Mount auf das
# ganze Verzeichnis lieferte JEDES File unter /static aus - live geprueft:
# /static/package.json und /static/test/smoke.mjs waren ohne API-Key
# abrufbar. Die Huelle wird ausschliesslich ueber die expliziten Routen
# in api_shell.py ausgeliefert (/, /index.html, /app.js, /app.css,
# /service-worker.js, /manifest.json, Icons, /vendor/...).
_webapp_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "webapp")
_webapp_dir = os.path.normpath(_webapp_dir)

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
    """CSV-Zeitstempel robust parsen (Delegation an utils.parse_csv_zeitstempel).

    Konsolidierung 12/2026: die zentrale Implementierung lebt in
    ``utils.parse_csv_zeitstempel`` (Excel-Seriennummer ODER ISO-Text,
    naive lokale Zeit). Dieser Wrapper bleibt fuer die bestehenden
    Aufrufer/Tests in api.py erhalten.
    """
    return parse_csv_zeitstempel(raw)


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


# _status_daten (der /status-Builder) liegt in `api_status.py` (Router-Split).
# Re-Export, damit get_status/erwaerme_auswertungen ihn per bare name sehen.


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
    # BUGFIX 07.12.2026: shared_state ist der STATUS-SNAPSHOT
    # (build_status_snapshot) und traegt bewusst keine lebenden
    # Objekt-Referenzen - sein learning_engine-Attribut existiert nicht.
    # Der Endpunkt meldete deshalb im Betrieb dauerhaft
    # "keine Lernengine im State" (WebApp: "Zapfungs-Vorhaltung: nicht
    # verfuegbar"), obwohl die Engine laeuft. Die lebende Engine haengt
    # am Main-State; _control_state() waehlt Snapshot- oder Live-State
    # passend zur Verdrahtung.
    le = getattr(_control_state(), "learning_engine", None)
    if le is None:
        return {"verfuegbar": False, "grund": "keine Lernengine im State"}
    try:
        info = le.get_info()
        daten = getattr(le, "data", None)
        cfg = getattr(daten, "config", None)

        # Speichervolumen, Sollwert und Kaltwassertemperatur fuer die
        # Vorhaltungs-Rechnung (Konsistenz zur Regelung in pcl_pv).
        # BUGFIX 12.12.2026 (Log 13:02): Hier stand ein FRISCHER
        # WPSteuerungConfigManager je Aufruf. Dessen _last_mtime startet
        # auf None -> die Datei gilt immer als "geaendert" -> load_config()
        # loggte INFO "JSON-Config ... geladen". Die WebApp pollt diesen
        # Endpunkt alle ~5 s: im Betriebslog stand dieselbe Zeile zweimal
        # je Tick (zwei Manager) und verdrängte die echten Meldungen aus
        # den 14-Tage-Logfenster - plus nutzloses Datei-Lesen alle 5 s.
        # Die Live-Config liegt bereits im State (priority_config, vom
        # 60-s-Check in state.update_config aktuell gehalten) - sie ist
        # dieselbe Quelle wie die Regelung rechnet. Der Manager bleibt
        # nur Fallback fuer States ohne priority_config (Tests/Simulation).
        vol_l = float(getattr(cfg, "speicher_volumen_l", 0.0) or 0.0)
        soll_c = 42.0
        kalt_c = float(getattr(cfg, "kaltwasser_c", 10.0) or 10.0)
        fach_cfg = getattr(_control_state(), "priority_config", None)
        try:
            from priority_control import _speichervolumen_l
            if fach_cfg is None:
                from json_config import WPSteuerungConfigManager
                mgr = WPSteuerungConfigManager()
                mgr.load_config()
                fach_cfg = mgr.config
            soll_c = float(
                getattr(fach_cfg.abweichung, "solltemperatur_c", 42.0))
            # Das Volumen aus der Fachkonfiguration ist massgeblich.
            fach_vol = _speichervolumen_l(fach_cfg)
            if fach_vol:
                vol_l = fach_vol
            # Kaltwasser aus EINER Quelle (boiler_modell) wie in pcl_pv -
            # sonst zeigt die Diagnose bei geaenderter Config einen anderen
            # (falschen) Vorhaltungs-Wert als die Regelung rechnet.
            _bm = getattr(fach_cfg, "boiler_modell", None)
            _kw = getattr(_bm, "kaltwasser_c", None)
            if isinstance(_kw, (int, float)) and not isinstance(_kw, bool):
                kalt_c = float(_kw)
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
                # T_kalt aus der Config (boiler_modell), wie in pcl_pv.
                vorhaltung = menge * (soll_c - kalt_c) / (1.163 * vol_l)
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
            peak * (soll_c - kalt_c) / (1.163 * vol_l)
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
        grenze = DEFAULT_BOILER_MAX_C
        grenze_Quelle = "default"
        try:
            # Dieselbe Live-Config wie oben (kein zweiter Manager - der
            # war die zweite "JSON-Config geladen"-Zeile je Poll, s.o.).
            # fach_cfg ist oben gesetzt (Live-Config oder Fallback-Manager);
            # fehlt sie (Fallback oben ist gescheitert), gilt der Default.
            if fach_cfg is not None:
                grenze = float(
                    getattr(fach_cfg.sicherheit, "max_temp_c", DEFAULT_BOILER_MAX_C))
                grenze_Quelle = "config"
            else:
                raise RuntimeError("keine Fach-Config verfuegbar")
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
            "kaltwasser_c": kalt_c,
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
    serve_app_css,
    serve_app_js,
    serve_chart_js,
    serve_chart_map,
    serve_chart_zoom_js,
    serve_favicon,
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

# --- Status-Builder (Router-Split) ---
from api_status import _status_daten  # noqa: E402, F401

# --- Metrik-Endpunkt (Router-Split) ---
from api_metrics import metrics, router as _metrics_router  # noqa: E402, F401
app.routes.extend(_metrics_router.routes)
