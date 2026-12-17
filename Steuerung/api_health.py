"""Router fuer Health, Fehlerhistorie und Lernstand (Router-Split aus api.py).

Die Funktionen greifen zur Laufzeit ueber ``api.<name>`` auf gemeinsamen
Zustand zu (shared_state, ERROR_LOG_DATEI, _ERROR_CACHE, HEIZUNGSDATEN_CSV,
_check_api_key, _api_now). Grund: die Tests patchen diese Namen per
``monkeypatch.setattr(api, ...)`` - ein ``from api import ...`` wuerde den
gepatchten Wert nicht sehen.
"""
import logging
import os
import re
import threading as _threading
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Header, HTTPException

import api
from log_files import generationen, tail_bytes_ueber_alle

router = APIRouter()

# --- SD-Karten-Health -------------------------------------------------------
_SD_HEALTH_CACHE: dict = {"zeit": None, "status": None}
_SD_HEALTH_TTL_SEC = 300.0

_SD_PRUEFUNG_LAUEFT: bool = False
_SD_PRUEFUNG_LOCK = _threading.Lock()

def _sd_pruefung_im_hintergrund() -> None:
    """SD-Pruefung in einem Hintergrund-Thread (Single-Flight).

    Live-Befund 14.12.2026, 10:00-10:03: Alle vier WebApp-Abrufe
    (Analyse/Health/Errors/Status) timeouteten gleichzeitig. Der
    SD-Check laeuft mit dmesg (bis 2 s) + fsync-Schreibtest synchron
    im /health-Request - der erste Aufrufer nach TTL-Ablauf wartet
    die volle Pruefung ab, und haengt die SD-Karte, haengt der
    Request mit. Jetzt: Platzhalter sofort, Pruefung im Hintergrund;
    der Cache wird erst vom Hintergrund-Thread aktualisiert.
    """
    global _SD_PRUEFUNG_LAUEFT
    with _SD_PRUEFUNG_LOCK:
        if _SD_PRUEFUNG_LAUEFT:
            return
        _SD_PRUEFUNG_LAUEFT = True

    def _job() -> None:
        global _SD_PRUEFUNG_LAUEFT
        try:
            import sd_health
            status = sd_health.pruefe(
                os.path.dirname(api.HEIZUNGSDATEN_CSV) or ".",
                api.HEIZUNGSDATEN_CSV,
            )
        except Exception as exc:
            status = {"sd_ok": True, "hinweise": [], "unbekannt": True,
                      "fehler": f"{type(exc).__name__}: {exc}"}
        import time as _time
        _SD_HEALTH_CACHE["zeit"] = _time.time()
        _SD_HEALTH_CACHE["status"] = status
        with _SD_PRUEFUNG_LOCK:
            _SD_PRUEFUNG_LAUEFT = False

    try:
        _threading.Thread(target=_job, name="sd-health", daemon=True).start()
    except Exception:
        with _SD_PRUEFUNG_LOCK:
            _SD_PRUEFUNG_LAUEFT = False
        logging.debug("SD-Health-Hintergrundthread nicht startbar", exc_info=True)


def _sd_karten_status() -> dict:
    """Liefert den SD-Karten-Status (gecacht, nie synchron geprueft)."""
    import time

    jetzt = time.time()
    if _SD_HEALTH_CACHE["zeit"] is not None:
        if jetzt - _SD_HEALTH_CACHE["zeit"] < _SD_HEALTH_TTL_SEC:
            gecacht = _SD_HEALTH_CACHE.get("status")
            if isinstance(gecacht, dict):
                return dict(gecacht)
            # Stempel gesetzt, aber die Hintergrund-Pruefung laeuft noch:
            # frueher lief hier `dict(None)` in einen TypeError (Befund
            # 14.12.2026) - zwei /health-Aufrufe kurz hintereinander
            # genuegten. Jetzt faellt der Aufruf in den Platzhalter-Zweig.
    # Kalt/abgelaufen: Platzhalter sofort liefern und die Pruefung im
    # Hintergrund anstossen (stale-while-revalidate wie bei /status).
    _SD_HEALTH_CACHE["zeit"] = jetzt
    _sd_pruefung_im_hintergrund()
    status = _SD_HEALTH_CACHE.get("status")
    if not isinstance(status, dict):
        status = {"sd_ok": True, "hinweise": [], "unbekannt": True}
    return dict(status)


def _versions_kennung() -> str:
    """Kennung des laufenden Code-Stands (Git-Hash, '+' bei lokalen Aenderungen)."""
    try:
        import code_revision
        return code_revision.kennung()
    except (ImportError, AttributeError, OSError) as exc:
        logging.debug("Versions-Kennung nicht ermittelbar: %s", exc)
        return "unbekannt"


def _lcd_status() -> dict:
    """LCD-Zaehler fuer den Healthcheck (Befund 14.12.2026).

    Zaehlt I2C-Haenger/Fehler im Fenster, Pausen, Bus-Resets und
    Neuinitialisierungen aus main.py - damit ein sporadisch
    haengender Bus (Warnung alle paar Minuten) als Haeufigkeit
    sichtbar wird, nicht nur als Einzelwarnung im Log."""
    try:
        import main as _main
        return {
            "fehler_im_fenster": int(getattr(_main, "_lcd_fehler_zaehler", 0) or 0),
            "pause_kurz_bevorstehend": bool(
                getattr(_main, "_lcd_pause_bis_mono", None) is not None),
            "bus_resets": int(getattr(_main, "_lcd_bus_resets", 0) or 0),
            "reinits": int(getattr(_main, "_lcd_reinits", 0) or 0),
        }
    except Exception:
        return {"unbekannt": True}


def _hardware_status(state) -> dict:
    """Kurzstatus der Hardware fuer den Healthcheck."""
    status = {}
    control = getattr(state, "control", None)
    if control is not None:
        status["kompressor_ein"] = bool(getattr(control, "kompressor_ein", False))
    verifizierung = getattr(state, "kompressor_verification_error_count", None)
    if isinstance(verifizierung, int):
        status["verifizierungsfehler"] = verifizierung
    sensor_fehler = getattr(state, "last_sensor_error_time", None)
    if isinstance(sensor_fehler, datetime):
        status["sensor_fehler_seit"] = sensor_fehler.isoformat()
    druck_fehler = getattr(state, "last_pressure_error_time", None)
    if isinstance(druck_fehler, datetime):
        status["druck_fehler_seit"] = druck_fehler.isoformat()
    return status


def _pv_ungenutzt_status(state) -> dict:
    """Laufzeit-Indikator (15.12.2026): PV-Ueberschuss bleibt ungenutzt.

    Einspeisung >= PV-Ueberschuss-Schwelle, Kompressor AUS und Start
    blockiert durch die Mindestpause - der Strom geht ins Netz, statt zu
    heizen (Befund 15.12.2026: 13:36-13:50 bei 1229 W). `aktiv` + Dauer/
    Episoden machen das Muster in Monitoring und WebApp sichtbar.
    """
    control = getattr(state, "control", None)
    seit = getattr(control, "pv_ungenutzt_seit", None)
    aktiv = seit is not None
    dauer_min = 0.0
    if aktiv:
        try:
            jetzt = api._api_now(state)
            dauer_min = max(0.0, (jetzt - seit).total_seconds() / 60.0)
        except Exception:
            dauer_min = 0.0
    return {
        "aktiv": aktiv,
        "seit": seit.isoformat(timespec="seconds") if isinstance(seit, datetime) else None,
        "dauer_min": round(dauer_min, 1),
        "einspeisung_w": getattr(control, "pv_ungenutzt_einspeisung_w", None),
        "episoden": int(getattr(control, "pv_ungenutzt_episoden", 0) or 0),
        "minuten_gesamt": float(getattr(control, "pv_ungenutzt_minuten_gesamt", 0.0) or 0.0),
    }


@router.get("/debug/lernstand")
def debug_lernstand(
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
):
    """Lernstand der Engine - fuer die Beobachtung des Auto-Lernens.

    Kein Schreibzugriff, keine sensiblen Daten (nur Aggregate).
    """
    api._check_api_key(x_api_key)
    # BUGFIX 07.12.2026: shared_state ist der Status-SNAPSHOT ohne lebende
    # Engine-Referenz (nur learning_engine_summary). Der Live-State haengt
    # an control_state - _control_state() waehlt die passende State-Art. Ohne
    # diesen Fix meldete der Endpunkt im Betrieb immer "keine Lernengine
    # im State", obwohl /status Lerndaten aus dem Snapshot liefert.
    le = getattr(api._control_state(), "learning_engine", None)
    if le is None:
        return {"verfuegbar": False, "grund": "keine Lernengine im State"}
    try:
        info = le.get_info()
        daten = getattr(le, "data", None)
        return {
            "verfuegbar": True,
            "eintraege": {
                "surplus_by_hour": len(getattr(daten, "surplus_by_hour", {}) or {}),
                "tages_haushalt": len(getattr(daten, "tages_haushalt", []) or []),
                "forecast_hourly_deviations": len(
                    getattr(daten, "forecast_hourly_deviations", {}) or {}),
                "usage_events": len(getattr(daten, "usage_events", []) or []),
            },
            "kennzahlen": {
                "forecast_ratio": info.get("forecast_ratio"),
                "forecast_ratio_samples": info.get("forecast_ratio_samples"),
                "heat_rates": info.get("heat_rates"),
                "saison": info.get("saison"),
                "haushalt_tage_erfasst": info.get("haushalt_tage_erfasst"),
            },
            "stunden_korrekturfaktor": info.get("stunden_korrekturfaktor"),
            "haushalt_je_wochentag": info.get("haushalt_je_wochentag"),
            "surplus_profil": info.get("surplus_profil"),
        }
    except Exception as e:
        return {"verfuegbar": False, "grund": f"{type(e).__name__}: {e}"}


@router.get("/health")
def health_status():
    """Schneller, nicht-sensibler Healthcheck fuer Monitoring/Uptime."""
    if not api.shared_state:
        raise HTTPException(status_code=503, detail="System not initialized")
    state = api.shared_state
    try:
        now = api._api_now(state)
        heartbeat = getattr(state, "loop_heartbeat", None)
        age_s = None if not isinstance(heartbeat, datetime) else max(
            0.0, (now - heartbeat).total_seconds()
        )
    except (TypeError, ValueError):
        age_s = None
    raw_errors = getattr(getattr(state, "control", None), "consecutive_control_errors", 0)
    errors = int(raw_errors) if isinstance(raw_errors, (int, float)) else 0
    data_ok = getattr(state, "last_data_update_ok", None)
    snapshot_ok = getattr(state, "last_state_write_ok", None)
    control = getattr(state, "control", None)
    notaus_aktiv = getattr(control, "notaus_aktiv", False) is True
    healthy = (
        age_s is not None and age_s <= 30 and errors == 0
        and data_ok is not False and snapshot_ok is not False
        and not notaus_aktiv
    )
    return {
        "status": "ok" if healthy else "degraded",
        "loop_heartbeat_age_s": age_s,
        "last_control_success": getattr(state, "last_control_success", None),
        "last_sensor_success": getattr(state, "last_sensor_success", None),
        "last_status_snapshot_at": getattr(state, "last_status_snapshot_at", None),
        "consecutive_control_errors": errors,
        "data_update_ok": data_ok,
        "notaus_aktiv": notaus_aktiv,
        "notaus_grund": getattr(control, "notaus_grund", None),
        "notaus_ts": getattr(control, "notaus_ts", None),
        "last_state_write_ok": snapshot_ok,
        "last_state_write_error": getattr(state, "last_state_write_error", None),
        "sd_karte": _sd_karten_status(),
        "version": _versions_kennung(),
        "hardware": _hardware_status(state),
        "lcd": _lcd_status(),
        # Laufzeit-Indikator (15.12.2026): PV-Ueberschuss, der wegen einer
        # Start-Sperre (Mindestpause) eingespeist statt verheizt wird.
        "pv_ungenutzt": _pv_ungenutzt_status(state),
        # Antwortzeit-Diagnose (Backlog-Punkt 2): P95 der /status-Dauer, damit
        # "langsam" vor dem Timeout sichtbar wird.
        "status_antwortzeit": api._status_antwortzeit_kennzahl(),
    }
# --- Fehlerhistorie ----------------------------------------------------------
ERROR_LOG_DATEI = os.environ.get(
    "WPS_ERROR_LOG_FILE", "/var/log/wps/error.log"
)
ERROR_TAIL_BYTES = int(os.environ.get("WPS_ERROR_TAIL_BYTES", 512 * 1024))
ERROR_CACHE_TTL_SEC = 15
_ERROR_CACHE: dict = {"zeit": None, "eintraege": None}

# Format: "2026-09-25 14:03:22 +0200 ERROR - Nachricht"
_RE_FEHLERZEILE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\s*[+-]\d{4})?)\s+"
    r"(?P<level>DEBUG|INFO|WARNING|ERROR|CRITICAL)\s*-\s*(?P<msg>.*)$"
)
_STUFEN_RANG = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}


def _fehler_einstufung(level: str) -> str:
    """Faehrt Log-Level zu einer kompakten, fuer die UI brauchbaren Stufe."""
    if level == "CRITICAL":
        return "kritisch"
    if level == "ERROR":
        return "fehler"
    if level == "WARNING":
        return "warnung"
    return "info"


def _parse_fehlerzeilen(text: str) -> list:
    """Wandelt error.log-Zeilen in strukturierte Eintraege (neueste zuerst)."""
    eintraege = []
    for zeile in text.splitlines():
        treffer = _RE_FEHLERZEILE.match(zeile.strip())
        if not treffer:
            continue
        roh_ts = treffer.group("ts").replace("T", " ")
        ts = None
        for fmt in ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%d %H:%M:%S"):
            try:
                ts = datetime.strptime(roh_ts, fmt)
                break
            except ValueError:
                continue
        level = treffer.group("level")
        nachricht = treffer.group("msg").strip()
        if not nachricht:
            continue
        eintraege.append(
            {
                "timestamp": ts.isoformat() if ts else roh_ts,
                "level": level,
                "stufe": _fehler_einstufung(level),
                "message": nachricht[:500],
            }
        )
    eintraege.reverse()
    return eintraege


def _read_error_tail(
    max_bytes: int = ERROR_TAIL_BYTES, pfad: Optional[str] = None
) -> list:
    """Liest den Tail des Fehlerlogs robust - ueber alle Generationen hinweg."""
    if pfad is None:
        pfad = api.ERROR_LOG_DATEI
    try:
        dateien = generationen(pfad)
    except OSError:
        return []
    if not dateien:
        return []
    text = tail_bytes_ueber_alle(pfad, max_bytes)
    return _parse_fehlerzeilen(text)


_ERROR_REFRESH_LAUEFT: bool = False
_ERROR_REFRESH_LOCK = _threading.Lock()
_ERROR_REFRESH_GENERATION: int = 0
_ERROR_REFRESH_CACHE = None
_ERROR_REFRESH_PFAD = None


def _fehler_refresh_starten() -> None:
    """Liest den Fehlerlog-Tail im Hintergrund (Single-Flight).

    Wie der SD-Check (Befund 14.12.2026): Der 512-KB-Tail-Read darf
    den /errors-Request nicht aufhalten - die WebApp bricht sonst ab,
    obwohl ein gueltiger Cache-Stand vorhanden waere. Cache und Pfad werden
    beim Start festgehalten; alte Jobs duerfen spaeter keinen fremden Cache
    oder Logpfad ueberschreiben.
    """
    global _ERROR_REFRESH_LAUEFT, _ERROR_REFRESH_GENERATION
    global _ERROR_REFRESH_CACHE, _ERROR_REFRESH_PFAD
    with _ERROR_REFRESH_LOCK:
        cache = api._ERROR_CACHE
        pfad = api.ERROR_LOG_DATEI
        if (
            _ERROR_REFRESH_LAUEFT
            and _ERROR_REFRESH_CACHE is cache
            and _ERROR_REFRESH_PFAD == pfad
        ):
            return
        _ERROR_REFRESH_GENERATION += 1
        generation = _ERROR_REFRESH_GENERATION
        _ERROR_REFRESH_CACHE = cache
        _ERROR_REFRESH_PFAD = pfad
        _ERROR_REFRESH_LAUEFT = True

    def _job() -> None:
        global _ERROR_REFRESH_LAUEFT
        try:
            try:
                eintraege = _read_error_tail(pfad=pfad)
            except Exception as exc:  # Diagnose darf die API nie ausfallen lassen
                logging.warning("Fehlerlog nicht lesbar: %s", exc)
                eintraege = []
            with _ERROR_REFRESH_LOCK:
                if generation != _ERROR_REFRESH_GENERATION:
                    return
                if api._ERROR_CACHE is not cache or api.ERROR_LOG_DATEI != pfad:
                    return
                cache["eintraege"] = eintraege
                cache["zeit"] = datetime.now()
                cache["pfad"] = pfad
        finally:
            with _ERROR_REFRESH_LOCK:
                if generation == _ERROR_REFRESH_GENERATION:
                    _ERROR_REFRESH_LAUEFT = False

    try:
        _threading.Thread(target=_job, name="fehlerlog-tail", daemon=True).start()
    except Exception:
        with _ERROR_REFRESH_LOCK:
            if generation == _ERROR_REFRESH_GENERATION:
                _ERROR_REFRESH_LAUEFT = False
        logging.debug("Fehlerlog-Refresh nicht startbar", exc_info=True)


def fehler_historie(limit: int = 100, nur_ab_warnung: bool = True):
    """Strukturierte Fehlerhistorie fuer die WebApp (neueste zuerst).

    Stale-while-revalidate: Der Request liest nur den Cache und stoesst
    bei kaltem/abgelaufenem Stand den Refresh im Hintergrund an - er
    wartet nie auf den SD-Read."""
    jetzt = datetime.now()
    with _ERROR_REFRESH_LOCK:
        cache = api._ERROR_CACHE
        eintraege = cache.get("eintraege")
        geholt = cache.get("zeit")
        cache_pfad = cache.get("pfad")
    if (
        eintraege is None
        or geholt is None
        or (jetzt - geholt).total_seconds() > ERROR_CACHE_TTL_SEC
    ):
        _fehler_refresh_starten()
        eintraege = cache.get("eintraege") or []

    if nur_ab_warnung:
        eintraege = [e for e in eintraege if _STUFEN_RANG.get(e["level"], 0) >= 30]
    begrenzt = eintraege[: max(1, min(int(limit), 500))]
    zeiten = [e["timestamp"] for e in begrenzt]
    return {
        "eintraege": begrenzt,
        "anzahl": len(begrenzt),
        "gesamt_geprueft": len(eintraege),
        "quelle": os.path.basename(cache_pfad or api.ERROR_LOG_DATEI),
        "abgerufen": jetzt.isoformat(timespec="seconds"),
        "letzter_fehler": begrenzt[0] if begrenzt else None,
        "zeitraum_von": zeiten[-1] if zeiten else None,
        "zeitraum_bis": zeiten[0] if zeiten else None,
        "vollstaendig": False,
        "tail_bytes": ERROR_TAIL_BYTES,
    }


@router.get("/errors")
def errors_endpoint(
    limit: int = 100,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
):
    """Fehlerhistorie mit Zeitstempel. Nur Fehler ab Stufe WARNING."""
    api._check_api_key(x_api_key)
    limit = max(1, min(int(limit or 100), 500))
    return fehler_historie(limit=limit, nur_ab_warnung=True)