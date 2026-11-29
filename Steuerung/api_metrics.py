"""Prometheus-Metrik-Endpunkt (Router-Split aus api.py).

`/metrics` liefert die wichtigsten KPIs im Prometheus-Textformat - ohne
Log-Parsing. Die Werte stammen aus dem bereits berechneten Status-Snapshot
(``api.shared_state``) und den Caches (KPIs, P95, SD-Health); der Endpunkt
rechnet selbst nichts und liest keine SD-Karte im Request.
"""
from fastapi import APIRouter, Response

import logging

import api

router = APIRouter()

# Prometheus-Textformat (0.0.4).
_MEDIA_TYPE = "text/plain; version=0.0.4; charset=utf-8"


def _num(value):
    """Wert als Prometheus-faehige Zahl (NaN bei None/nicht-endlich)."""
    if value is None:
        return "NaN"
    try:
        f = float(value)
    except (TypeError, ValueError):
        return "NaN"
    if f != f or f in (float("inf"), float("-inf")):
        return "NaN"
    return repr(f)


def _zeile(lines, name, value, hilfe, typ):
    lines.append(f"# HELP {name} {hilfe}")
    lines.append(f"# TYPE {name} {typ}")
    lines.append(f"{name} {_num(value)}")


@router.get("/metrics")
def metrics():
    """Prometheus-Metrien (KPIs aus Cache/Snapshot, kein Log-Parsing)."""
    lines = []
    st = api.shared_state

    # Health/Gesamtstatus (gecacht, billig).
    try:
        health = api.health_status()
        _zeile(lines, "wps_health_status",
               1 if health.get("status") == "ok" else 0,
               "1 = Steuerung ok, 0 = eingeschraenkt", "gauge")
        sd = health.get("sd_karte") or {}
        _zeile(lines, "wps_sd_karte_ok",
               1 if sd.get("sd_ok") is not False else 0,
            "1 = SD-Karte in Ordnung, 0 = Problem", "gauge")
    except Exception:
        logging.debug("Metriken: Health nicht ermittelbar", exc_info=True)

    if st is not None:
        control = getattr(st, "control", None)
        sensors = getattr(st, "sensors", None)
        solar = getattr(st, "solar", None)
        _zeile(lines, "wps_compressor_ein",
               1 if getattr(control, "kompressor_ein", False) else 0,
               "1 = Kompressor laeuft, 0 = AUS", "gauge")
        _zeile(lines, "wps_notaus_aktiv",
               1 if getattr(control, "notaus_aktiv", False) else 0,
               "1 = Not-Aus-Sperre aktiv", "gauge")
        _zeile(lines, "wps_temp_oben_c", getattr(sensors, "t_oben", None),
               "Obere Speichertemperatur in C", "gauge")
        _zeile(lines, "wps_temp_mittig_c", getattr(sensors, "t_mittig", None),
               "Mittlere Speichertemperatur in C", "gauge")
        _zeile(lines, "wps_temp_unten_c", getattr(sensors, "t_unten", None),
               "Untere Speichertemperatur in C", "gauge")
        _zeile(lines, "wps_soc_percent", getattr(solar, "soc", None),
               "Batterie-SOC in Prozent", "gauge")
        _zeile(lines, "wps_feedin_watt", getattr(solar, "feedinpower", None),
               "Netzeinspeisung in Watt", "gauge")
        _zeile(lines, "wps_pv_generation_w", getattr(solar, "pv_erzeugung", None),
               "PV-Erzeugung (DC) in Watt", "gauge")
        _zeile(lines, "wps_hausverbrauch_w", getattr(solar, "hausverbrauch", None),
               "Hausverbrauch in Watt", "gauge")

    # Antwortzeit-Diagnose (P95).
    try:
        az = api._status_antwortzeit_kennzahl()
        _zeile(lines, "wps_status_antwortzeit_p95_ms", az.get("p95_ms"),
               "P95 der /status-Antwortzeit in ms", "gauge")
        _zeile(lines, "wps_status_antwortzeit_messungen", az.get("messungen"),
               "Anzahl Messungen im Antwortzeit-Fenster", "gauge")
    except Exception:
        logging.debug("Metriken: Antwortzeit nicht ermittelbar", exc_info=True)

    # KPIs aus dem Cache (kein SD-Zugriff).
    try:
        kpi = api._ENTSCHEIDUNGEN_KPI_CACHE.get("kpi") or {}
        for key, value in kpi.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                _zeile(lines, f"wps_kpi_{key}", value,
                       f"Energiebilanz-KPI {key}", "gauge")
    except Exception:
        logging.debug("Metriken: KPIs nicht ermittelbar", exc_info=True)

    return Response(content="\n".join(lines) + "\n", media_type=_MEDIA_TYPE)