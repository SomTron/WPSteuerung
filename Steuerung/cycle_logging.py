"""Persistente Historie abgeschlossener Kompressorzyklen.

Die Temperaturhistorie bleibt in ``heizungsdaten.csv`` (ein Sample pro
Main-Loop). Diese ergaenzende Datei schreibt genau einen Datensatz je
abgeschlossenem Kompressorlauf. Das Schema entspricht der ``zyklen.csv``
aus ``Analyse/log_analyse.py``, sodass bestehende Auswertungen und der
WP-Manager dieselben Spalten verwenden koennen.
"""
import csv
import logging
import math
import os
from datetime import datetime

from utils import rotiere_csv_monatlich

import code_revision


CYCLE_CSV = os.path.join("csv log", "zyklen.csv")
CYCLE_CSV_HEADER = [
    "start", "ende", "dauer_min", "quelle", "source_at_start", "start_regel", "end_grund", "reason_code",
    "start_unten", "start_mittig", "start_oben",
    "max_unten", "max_mittig", "max_oben",
    "ueberschreitung_k", "start_verd",
    # Code-Stand der Zeile (Nutzerwunsch 18.10.2026): Die Datei wird monatlich
    # rotiert und mischt daher mehrere Code-Staende. Am Ende angehaengt, damit
    # die Migration alter Header (siehe _migriere_cycle_header) verlustfrei
    # bleibt: Bestandszeilen bekommen dort "" in dieser Spalte.
    "rev",
]
OVERSHOOT_LIMIT_C = 48.5


def _zahl(value):
    """Nur endliche numerische Sensor-/Messwerte als CSV-Zahl akzeptieren."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        wert = float(value)
        return wert if math.isfinite(wert) else None
    return None


def _quelle(start_regel):
    """Kompatibel zur bisherigen Log-Auswertung Stromquelle ableiten.

    Alte Datensaetze ohne eindeutige Startregel duerfen nicht nachtraeglich
    als Netzbetrieb interpretiert werden.
    """
    if start_regel in ("AdaptivePV", "Einspeisung", "PV_mitte", "PV_unten"):
        return "pv"
    if start_regel == "Batterie":
        return "batterie"
    if start_regel in ("API force_on", "Legionellen", "Notfallschutz", "MindestTemp", "Abweichung", "CalcStart", "CalcStart-Mittag", "CalcStart-Abend", "Komfort", "Zeitfenster", "Wochenende"):
        return "netz"
    return "unbekannt"


#: Endgruende, die als `reason_code` in der Zyklus-CSV landen duerfen.
#: Muessen zu `Analyse/analysis_core.KNOWN_END_CODES` passen, sonst meldet die
#: Qualitaetsauswertung "unbekannte reason_codes".
END_CODES = {
    "boiler_max", "regel_aus", "keine_regel", "mindestlaufzeit", "mindestpause",
    "uebertemperatur", "sensorfehler", "druckfehler", "hardwarefehler",
    "kompressor_verifizierung", "verifizierung_fehler", "legionellen_timeout",
    "dienst_neustart", "api_manuell", "unknown", "unbekannt",
    "schichtung", "schichtungsdeckel", "overshoot_vorhersage",
    "komfortverletzung", "start_vorhersage", "verdampfer",
}


def _end_code_aus_text(text):
    """Freitext auf einen stabilen Endgruende-Code abbilden (None = unbekannt)."""
    if not text or text in {"unbekannt", "unknown", "?"}:
        return None
    if text in END_CODES:
        return text
    # Ueberhitzung: kommt als "ueberhitzungsschutz" (handle_compressor_off) oder
    # als "UEBERHITZUNG (58.0C >= 58.0C)" (check_safety_limits) an.
    if "ueberhitz" in text or "uebertemperatur" in text:
        return "uebertemperatur"
    if "boiler" in text or "max" in text:
        return "boiler_max"
    if "verifiz" in text:
        return "verifizierung_fehler"
    if "schichtung" in text:
        return "schichtung"
    if "overshoot" in text:
        return "overshoot_vorhersage"
    if "verdampfer" in text:
        return "verdampfer"
    if "sensor" in text:
        return "sensorfehler"
    if "druck" in text:
        return "druckfehler"
    if "pause" in text:
        return "mindestpause"
    if "laufzeit" in text:
        return "mindestlaufzeit"
    return None


def _end_code(end_grund, blocking_code=None):
    """Stabilen Abschlusscode aus dem Endgrund ableiten.

    BEFUND 31.10.2026 (Zyklus-CSV 01.-31.10.): 49 Laeufe trugen den Code
    `mindestlaufzeit`, obwohl sie mit `regel_aus` (32), `boiler_max` (7),
    `schichtung` (5), `overshoot_vorhersage` (4) bzw. `dienst_neustart` (1)
    endeten. Ursache: `blocking_code` wurde VOR dem Endgrund ausgewertet - der
    Blocking-Code beschreibt aber, warum ein START verweigert wurde, nicht
    warum der Lauf endete. Deshalb gilt jetzt der Endgrund; der Blocking-Code
    dient nur noch als Fallback, wenn kein Endgrund vorliegt.
    """
    code = _end_code_aus_text(str(end_grund or "").strip().lower())
    if code is not None:
        return code
    fallback = str(blocking_code or "").strip().lower()
    if fallback and fallback not in {"unbekannt", "unknown"}:
        return fallback
    return "unbekannt"


def _zeitpunkt(value):
    """Zeitstempel im bestehenden sekundengenauen CSV-Format schreiben."""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return value or ""


def _migriere_cycle_header(csv_path):
    """Migriert olderige Zyklen-CSVs verlustfrei auf das aktuelle Schema."""
    tmp_path = csv_path + ".tmp"
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f, delimiter=";")
        rows = list(reader)

    if not rows:
        return False
    old_header = [str(h).strip().lstrip("\ufeff") for h in rows[0]]
    if old_header == CYCLE_CSV_HEADER:
        return False
    if "start" not in old_header or "ende" not in old_header:
        logging.error(f"Zyklus-CSV hat unbekanntes Header: {old_header}")
        return False

    with open(tmp_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, delimiter=";")
        writer.writerow(CYCLE_CSV_HEADER)
        for row in rows[1:]:
            if not any(str(cell).strip() for cell in row):
                continue
            # strict=False: Alte CSV-Zeilen duerfen kuerzer/langer sein
            # (Migration) - fehlende Felder bleiben leer, Extras fallen weg.
            old = dict(zip(old_header, row, strict=False))
            values = [old.get(field, "") for field in CYCLE_CSV_HEADER]
            if not values[CYCLE_CSV_HEADER.index("reason_code")]:
                values[CYCLE_CSV_HEADER.index("reason_code")] = _end_code(old.get("end_grund"))
            writer.writerow(values)
    os.replace(tmp_path, csv_path)
    logging.warning(
        "Zyklus-CSV-Header migriert: %s -> %s (%s)",
        len(old_header), len(CYCLE_CSV_HEADER), csv_path,
    )
    return True


def ensure_cycle_csv(csv_path=CYCLE_CSV, jetzt=None):
    """Sichert Header und rotiert einen eventuell alten Monat."""
    if jetzt is None:
        jetzt = datetime.now()
    try:
        os.makedirs(os.path.dirname(csv_path) or ".", exist_ok=True)
        rotiere_csv_monatlich(csv_path, heute=jetzt, delimiter=";")
        if not os.path.exists(csv_path) or os.path.getsize(csv_path) == 0:
            with open(csv_path, "w", encoding="utf-8", newline="") as f:
                csv.writer(f, delimiter=";").writerow(CYCLE_CSV_HEADER)
        else:
            _migriere_cycle_header(csv_path)
        return True
    except Exception as exc:
        logging.error(f"Zyklus-CSV kann nicht vorbereitet werden ({csv_path}): {exc}")
        try:
            if os.path.exists(csv_path + ".tmp"):
                os.remove(csv_path + ".tmp")
        except OSError:
            pass
        return False


def begin_cycle(state, now, cycle_id):
    """Start-Snapshot fuer einen realen Kompressorlauf in memory ablegen."""
    sensors = getattr(state, "sensors", None)
    start_regel = getattr(getattr(state, "control", None), "active_rule_name", None)
    state._cycle_log = {
        "start_ts": now,
        "cycle_id": cycle_id,
        "start_regel": start_regel,
        "source_at_start": getattr(
            getattr(state, "control", None), "source_at_start", None
        ) or _quelle(start_regel),
        "start_unten": _zahl(getattr(sensors, "t_unten", None)),
        "start_mittig": _zahl(getattr(sensors, "t_mittig", None)),
        "start_oben": _zahl(getattr(sensors, "t_oben", None)),
        "start_verd": _zahl(getattr(sensors, "t_verd", None)),
        "max_unten": _zahl(getattr(sensors, "t_unten", None)),
        "max_mittig": _zahl(getattr(sensors, "t_mittig", None)),
        "max_oben": _zahl(getattr(sensors, "t_oben", None)),
    }


def update_cycle_maxima(state):
    """Aktuelle Sensoren als Maxima des laufenden Zyklus nachfuehren."""
    cycle = getattr(state, "_cycle_log", None)
    if not cycle or not getattr(getattr(state, "control", None), "kompressor_ein", False):
        return False
    sensors = getattr(state, "sensors", None)
    for sensor, key in (("t_unten", "max_unten"), ("t_mittig", "max_mittig"), ("t_oben", "max_oben")):
        wert = _zahl(getattr(sensors, sensor, None))
        if wert is not None and (cycle.get(key) is None or wert > cycle[key]):
            cycle[key] = wert
    return True


def finish_cycle(state, now, end_grund=None, csv_path=None):
    """Laufzeit abschliessen und genau eine Zeile dauerhaft anhaengen."""
    cycle = getattr(state, "_cycle_log", None)
    if not cycle:
        # BEFUND 18.10.2026: Hier verschwanden Zyklen still. Im Betriebslog
        # 14.09.-18.10.2026 standen 129 "Kompressor EIN" gegen 58 "Zyklus
        # gespeichert"; Ursache sind Neustarts mitten im Lauf (11 Zyklen endeten
        # mit reason=dienst_neustart): der Start-Snapshot liegt nur im RAM,
        # `begin_cycle` laeuft beim Neustart neu und der vorherige Lauf hat
        # keine Zeile. Statt stumm zu scheitern, wird das jetzt protokolliert -
        # sonst ist die Differenz im Nachhinein nicht erklaerbar.
        zyklus = getattr(getattr(state, "control", None), "zyklus_id", "?")
        if end_grund:
            logging.info(
                f"Zyklus-Zeile fehlt (cycle={zyklus}, reason={end_grund}): kein "
                f"Start-Snapshot (Neustart waehrend des Laufs?) - nur im "
                f"Entscheidungslog sichtbar"
            )
        return False
    state._cycle_log = None

    sensors = getattr(state, "sensors", None)
    for sensor, key in (("t_unten", "max_unten"), ("t_mittig", "max_mittig"), ("t_oben", "max_oben")):
        wert = _zahl(getattr(sensors, sensor, None))
        if wert is not None and (cycle.get(key) is None or wert > cycle[key]):
            cycle[key] = wert

    start_ts = cycle.get("start_ts")
    dauer_min = None
    if isinstance(start_ts, datetime):
        dauer_min = round(max((now - start_ts).total_seconds(), 0.0) / 60.0, 1)
    max_unten = cycle.get("max_unten")
    ueberschreitung = None
    if max_unten is not None:
        ueberschreitung = round(max(max_unten - OVERSHOOT_LIMIT_C, 0.0), 1)

    row = {
        "start": _zeitpunkt(start_ts),
        "ende": _zeitpunkt(now),
        "dauer_min": dauer_min,
        "quelle": str(
            cycle.get("source_at_start") or _quelle(cycle.get("start_regel"))
        ).lower(),
        "source_at_start": cycle.get("source_at_start") or "",
        "start_regel": cycle.get("start_regel") or "",
        "end_grund": (end_grund or getattr(getattr(state, "control", None), "blocking_reason", None) or "unbekannt"),
        "reason_code": _end_code(
            end_grund,
            getattr(getattr(state, "control", None), "blocking_code", None),
        ),
        "start_unten": cycle.get("start_unten"),
        "start_mittig": cycle.get("start_mittig"),
        "start_oben": cycle.get("start_oben"),
        "max_unten": max_unten,
        "max_mittig": cycle.get("max_mittig"),
        "max_oben": cycle.get("max_oben"),
        "ueberschreitung_k": ueberschreitung,
        "start_verd": cycle.get("start_verd"),
        "rev": code_revision.kennung(),
    }

    if csv_path is None:
        csv_path = CYCLE_CSV
    try:
        if not ensure_cycle_csv(csv_path, jetzt=now):
            return False
        with open(csv_path, "a", encoding="utf-8", newline="") as f:
            csv.DictWriter(f, fieldnames=CYCLE_CSV_HEADER, delimiter=";").writerow(row)
        logging.info(
            f"Zyklus gespeichert (cycle={cycle.get('cycle_id', '?')}, "
            f"Dauer={dauer_min} min, Ende={row['end_grund']})."
        )
        return True
    except Exception as exc:
        # Persistenz darf niemals den sicheren Hardware-Schaltvorgang brechen.
        logging.error(f"Zyklus konnte nicht gespeichert werden ({csv_path}): {exc}")
        return False
