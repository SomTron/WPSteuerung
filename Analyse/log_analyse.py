# -*- coding: utf-8 -*-
"""Verbesserte Log-Analyse fuer heizungssteuerung_upload_*.txt.

Setzt die Empfehlungen aus der Log-Review um:
  1. Strukturiertes Parsen aller Regel-Bewertungen inkl. Kontext-Anreicherung
     (PV, SOC, Einspeisung, Forecast, Temperatur-Snapshot).
  2. Stabile Event-Codes statt Freitext (Zyklus, Overshoot, BOILERMAX, ...).
  3. Zyklus-Analyse: Dauer, Quelle (pv/batterie/netz), Endgrund, Kurzzyklen.
  4. Tages-KPIs inkl. Korrelation "morgendlicher Netzbezug vs. Tagesprognose".
  5. Warnungen/Fehler gruppiert + Log-Volumen-Analyse + Encoding-Check.

Nur Standardbibliothek -> laeuft ohne pip-Installation (kein pandas/noch nicht noetig).
"""
import csv
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from statistics import median

# Die Log-Dateien rotieren tagesbasiert (heizungssteuerung.log.2026-10-19,
# .2026-10-20, ...). Fuer die Analyse muss der GESAMTE Bestand gelesen
# werden, sonst sieht der Auto-Analyse-Lauf auf dem Pi nur noch den
# laufenden Tag. Die gemeinsame Logik liegt in Steuerung/log_files.py -
# derselbe, die auch die WebApp und der Manager benutzen.
_STEUERUNG_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "Steuerung"
)
if _STEUERUNG_DIR not in sys.path:
    sys.path.insert(0, _STEUERUNG_DIR)
from log_files import generationen  # noqa: E402

try:
    from analysis_core import (
        build_cycle_quality,
        build_quality_report,
        classify_end_reason,
        classify_source,
        parse_timestamp,
        read_cycles,
        read_jsonl,
    )
except ImportError:
    from Analyse.analysis_core import (
        build_cycle_quality,
        build_quality_report,
        classify_end_reason,
        classify_source,
        parse_timestamp,
        read_cycles,
        read_jsonl,
    )

# --------------------------------------------------------------------------- #
# Konfiguration
# --------------------------------------------------------------------------- #
LOG_PFAD = r"C:\Python\WPSteuerung\WPSteuerung\logs\heizungssteuerung_upload_6.9.2026-14.9.txt"
AUSGABE_DIR = r"C:\Python\WPSteuerung\WPSteuerung\logs\analyse_2026-09-08_14.09"

OVERSHOOT_SCHWELLE_C = 48.5      # unten >= x im Zyklus gilt als gefaehrlicher Zustand
KURZZYKLUS_MIN = 20.0            # < x Minuten = Kurzzyklus
NETZKAUF_GRENZE_W = -50.0        # feedin < x => Haus kauft Netzstrom
PV_VERPASST_AB_W = 500.0         # Einspeisung >= x waehrend Standby = "verschenkte PV"
MORGEN_FENSTER = (6, 12)         # Uhrzeiten fuer "Morgen-Netzbezug"-Analyse
# Zustandsdauer im Entscheidungslog: der Beitrag einer Zeile wird gedeckelt,
# damit eine Log-Luecke (Dienst-Ausfall) nicht als Zustandsdauer durchschlaegt.
DT_CAP_LAEUFT_S = 120.0          # laufende WP: Herzschlag 75 s (< 120 s)
DT_CAP_STILLSTAND_S = 900.0      # Stillstand: Herzschlag 900 s (blockierte Starts)

# Menschlich lesbare Labels fuer Abschaltgruende (Report-Abschnitt Zyklen).
# Die Roh-Codes bleiben in zyklen.csv fuer Filter; der Bericht zeigt beides.
END_GRUND_LABELS = {
    "boiler_max": "Boiler-Obergrenze erreicht",
    "regel_aus": "Regel hat ausgeschaltet",
    "keine_regel": "Keine Regel aktiv",
    "mindestlaufzeit": "Mindestlaufzeit",
    "mindestpause": "Mindestpause",
    "uebertemperatur": "Ueberhitzung",
    "sensorfehler": "Sensorfehler",
    "druckfehler": "Druckschalter",
    "hardwarefehler": "Hardwarefehler",
    "kompressor_verifizierung": "Kompressor-Verifizierung",
    "verifizierung_fehler": "Verifizierungsfehler",
    "legionellen_timeout": "Legionellen-Fahrt abgebrochen",
    "dienst_neustart": "Dienst-Neustart",
    "api_manuell": "Manuell (API)",
    "boiler_bereits_warm": "Boiler bereits warm",
    "regelungsfehler": "Regelungsfehler",
    "nachtsperre": "Nachtsperre",
    "warte_quelle": "Warten auf Stromquelle",
    "verdampfer": "Verdampfer",
    "daten_stale": "Daten veraltet",
    "sonstige_sperre": "Sonstige Sperre",
    "schichtung": "Schichtung",
    "schichtungsdeckel": "Schichtungsdeckel",
    "overshoot_vorhersage": "Overshoot-Vorhersage",
    "komfortverletzung": "Komfortverletzung",
    "start_vorhersage": "Start-Antizipation",
    "unbekannt": "Unbekannt",
}


def _end_grund_label(code) -> str:
    """Menschliches Label fuer einen Abschaltgrund; Legacy-Freitext bleibt."""
    code = str(code or "")
    if code in END_GRUND_LABELS:
        return END_GRUND_LABELS[code]
    if code.startswith("regel:"):
        return f"Regel '{code[6:]}' hat ausgeschaltet"
    if code.startswith("wechsel:"):
        return f"Regelwechsel zu '{code[8:]}'"
    return code

# --------------------------------------------------------------------------- #
# Normalisierung des Logs (bekannte MojiBake-Folgen aus cp1252-Fehltranskodierung)
# --------------------------------------------------------------------------- #
_MOJIBAKE = [
    ("Ã‚Â°C", "°C"), ("Ã‚Â²", "²"), ("Â°C", "°C"),
    ("Ã¤", "ä"), ("Ã¶", "ö"), ("Ã¼", "ü"),
    ("Ã„", "Ä"), ("Ã–", "Ö"), ("Ãœ", "Ü"), ("ÃŸ", "ß"),
    ("âš ï¸", "⚠"), ("Ã¢Å Â Ã¯Â¸Â", "⚠"), ("ðŸ¦", "🦠"),
    ("Ã©", "é"),
]


def norm(line: str) -> str:
    for alt, fix in _MOJIBAKE:
        if alt in line:
            line = line.replace(alt, fix)
    return line


# --------------------------------------------------------------------------- #
# Regulaere Ausdruecke
# --------------------------------------------------------------------------- #
RE_LINE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) ([+-]\d{4}) (\w+) - (.*)$"
)
RE_RULE = re.compile(
    r"^\s*\[\s*(\d+)\]\s+(---|EIN|AUS)\s+([A-Za-zÄÖÜäöü0-9_-]+)"
    r"( \[INAKTIV\])?:\s?(.*)$"
)
RE_SENSOR = re.compile(
    r"Sensoren: Oben=([\d.]+)°?C \| Mittig=([\d.]+)°?C \| "
    r"Unten=([\d.]+)°?C \| Verd=([\d.]+)°?C"
)
RE_STATUS = re.compile(r"Status: (EIN|AUS)\s*(?:\|(.*))?$")
RE_COMP_EIN = re.compile(r"Kompressor EIN")
RE_COMP_EIN_VERIF = re.compile(r"t_verd=([\d.]+), t_unten=([\d.]+)")
RE_COMP_AUS = re.compile(r"Kompressor AUS(?: \(cycle=[^)]*\))?.*?Laufzeit: (\d+):(\d+):([\d.]+)")
RE_REASON_CODE = re.compile(r"(?:reason_code|end_grund_code|reason|code)=([A-Za-z0-9_:-]+)")
RE_WECHSEL = re.compile(r"Wechsel zu Regel: (.+?)(?: \((EIN|AUS)\))?$")
RE_LEARN = re.compile(r"Learning: Heizzyklus - (\d+)min, unten ([\d.]+)->([\d.]+)C = ([\d.]+)C/h")
RE_FORECAST = re.compile(r"Today=([\d.]+) kWh/m²?.*?Tomorrow=([\d.]+) kWh/m²?")
RE_BOILERMAX = re.compile(r"BOILERMAX AUS(?: \(cycle=[^)]*\))? - (\w+) ([\d.]+)C")
RE_BOILERMAX_NAEHE = re.compile(r"Boiler-Max-Naehe")
RE_ZU_FRUEH = re.compile(r"ZU FRUEH geheizt")
RE_TAKTSCHUTZ = re.compile(r"Taktschutz aktiv")
RE_VERIF = re.compile(r"Kompressor-Verifizierung fehlgeschlagen")
RE_ABBRUCH_LEGIO = re.compile(r"Legionellenprophylaxe ABGEBROCHEN")
RE_REGEL_AUS = re.compile(r"Regel '([^']+)' sagt AUS")
RE_SENSO_FEHLER = re.compile(r"Zu wenige Zeilen|Sensor-Error|Sensorfehler", re.I)

# ---------------------------------------------------------------- helpers -->
def parse_ts(ts_str: str) -> datetime:
    value = parse_timestamp(ts_str)
    if value is None:
        raise ValueError(f"Ungültiger Zeitstempel: {ts_str}")
    return value


def _zahl(werte):
    werte = [float(w) for w in werte if w is not None]
    return max(werte) if werte else None


def _code_klassifiziere(warnung: str) -> str:
    """Stabile Kategorien-Codes fuer Warnings/Errors statt Freitext."""
    if "BOILERMAX AUS" in warnung:
        return "WARN_BOILERMAX"
    if "Boiler-Max-Naehe" in warnung:
        return "WARN_BOILERMAX_NAEHE"
    if "Solar-Daten veraltet" in warnung:
        return "WARN_SOLAR_STALE"
    if "ZU FRUEH" in warnung:
        return "WARN_ZU_FRUEH"
    if "Taktschutz" in warnung:
        return "WARN_TAKTSCHUTZ"
    if "CalcStart-Hinweis" in warnung:
        return "WARN_CALCSTART_NACHSPERRE"
    if "Alle Versuche fehlgeschlagen" in warnung:
        return "ERR_NETZWERK_ALLE_VERSUCHE"
    if "Fehler bei der API-Anfrage" in warnung:
        return "ERR_SOLAX_API"
    if "Maximale Wiederholungen erreicht" in warnung:
        return "ERR_FALLBACK_DATEN"
    if "Hintergrund-Task" in warnung:
        return "ERR_HINTERGRUND_TASK"
    if "Fehler im Loop-Durchlauf" in warnung:
        return "ERR_LOOP_DURCHLAUF"
    if "Fehler beim Abrufen von Telegram-Updates" in warnung:
        return "ERR_TELEGRAM_UPDATES"
    if "Unhandled" in warnung or "Unbehandelt" in warnung:
        return "ERR_UNHANDLED"
    if "Unexpected error in get_solar_forecast" in warnung:
        return "ERR_FORECAST"
    if "Netzwerkfehler beim Senden" in warnung:
        return "ERR_TELEGRAM_SENDEN"
    if "Healthcheck-Ping Fehler" in warnung:
        return "ERR_HEALTHCHECK"
    if "LCD Schreibfehler" in warnung:
        return "WARN_LCD"
    if "Temperatur ueber Normalbereich" in warnung:
        return "WARN_TEMP_NORMALBEREICH"
    if RE_SENSO_FEHLER.search(warnung):
        return "ERR_SENSOR"
    if "Neustartsperre" in warnung:
        return "WARN_NEUSTARTSPERRE"
    if "Druckschalter" in warnung or "pressure" in warnung.lower():
        return "WARN_DRUCKSCHALTER"
    return "SONSTIGES"
# ------------------------------------------------------------- Parser ---- #
def _cycle_csv_as_parsed(cycle_path):
    """Konvertiert die bevorzugte zyklen.csv in das interne Analyseformat."""
    rows, quality = read_cycles(cycle_path)
    parsed_cycles = []
    for row in rows:
        start = parse_timestamp(row.get("start"))
        end = parse_timestamp(row.get("ende"))
        if start is None:
            continue
        source, source_quality = classify_source(row)
        reason, reason_quality = classify_end_reason(row)
        parsed_cycles.append({
            "start_ts": start, "end_ts": end,
            "dauer_min": float(row["dauer_min"]) if row.get("dauer_min") else None,
            "start_regel": row.get("start_regel") or "",
            "source_at_start": row.get("source_at_start") or source,
            "source_quality": source_quality,
            "end_grund": reason,
            "reason_code": row.get("reason_code") or (reason if reason_quality == "direct" else ""),
            "end_grund_raw": row.get("end_grund") or "",
            "end_grund_quality": reason_quality,
            "quelle": source, "start_t_unten": float(row["start_unten"]) if row.get("start_unten") else None,
            "start_t_mittig": float(row["start_mittig"]) if row.get("start_mittig") else None,
            "start_t_oben": float(row["start_oben"]) if row.get("start_oben") else None,
            "max_unten": float(row["max_unten"]) if row.get("max_unten") else None,
            "max_mittig": float(row["max_mittig"]) if row.get("max_mittig") else None,
            "max_oben": float(row["max_oben"]) if row.get("max_oben") else None,
            "ueberschreitung_k": float(row["ueberschreitung_k"]) if row.get("ueberschreitung_k") else None,
            "start_t_verd": float(row["start_verd"]) if row.get("start_verd") else None,
        })
    quality = build_cycle_quality(parsed_cycles, quality)
    return parsed_cycles, quality


def log_generationen(pfad):
    """Alle Log-Dateien dieses Bestands, aelteste zuerst.

    Enthaelt die aktive Datei und alle rotierten Generationen
    (heizungssteuerung.log.2026-10-19, ...). Faellt auf die aktive Datei
    zurueck, wenn keine Generationen erkannt werden (z. B. eine
    hochgeladene Einzeldatei aus logs/).
    """
    if not pfad:
        return []
    dateien = generationen(pfad)
    if dateien:
        return dateien
    return [pfad] if os.path.exists(pfad) else []


def log_zeilen(pfad):
    """Liefert die Zeilen ALLER Generationen in chronologischer Reihenfolge.

    Der Parser-Zustand (Regel-Block, offener Kompressorzyklus) laeuft so
    ueber die Dateigrenzen hinweg weiter - ein Zyklus, der um Mitternacht
    beginnt, wird nicht zerrissen.
    """
    for datei in log_generationen(pfad):
        with open(datei, "r", encoding="utf-8", errors="replace") as f:
            for roh in f:
                yield roh


def parse_log(pfad):
    """Parst das Log und liefert strukturierte Daten fuer die Analyse."""
    pv_kontext, soc_kontext, feedin_kontext = [None], [None], [None]
    snapshots, zyklen, ereignisse = [], [], []
    sonstiges_beispiele = []
    forecast_pro_tag = {}
    gelernter_zyklus = []
    git_version = None
    stats = Counter()
    block = None
    last_sensoren = {}
    last_sensors_ts = None
    offener_zyklus = None
    letzte_zeilen = []

    def _finalisiere_block():
        nonlocal block
        if block is None:
            return
        grund_txt = " || ".join(r["grund"] for r in block["regeln"])
        block["pv_w"] = _zahl(re.findall(r"PV ([\d.]+)W", grund_txt))
        block["soc"] = _zahl(re.findall(r"SOC ([\d.]+)%", grund_txt))
        block["feedin_w"] = _zahl(re.findall(r"Einspeisung ([\d.]+)W", grund_txt))
        m_fc = re.search(r"Morgen ([\d.]+) Wh/qm", grund_txt)
        block["forecast_morgen_whqm"] = float(m_fc.group(1)) if m_fc else None
        m_soll = re.search(r"Soll ([\d.]+)C", grund_txt)
        block["soll_c"] = float(m_soll.group(1)) if m_soll else None
        for feld, ctx in (("pv_w", pv_kontext), ("soc", soc_kontext),
                          ("feedin_w", feedin_kontext)):
            if block.get(feld) is not None:
                ctx[0] = block[feld]
            else:
                block[feld] = ctx[0]
        snapshots.append(block)
        block = None

    # Ueber alle Generationen hinweg lesen (aelteste zuerst) - der
    # Parser-Zustand laeuft dabei ueber die Dateigrenzen weiter.
    for roh in log_zeilen(pfad):
        stats["zeilen_gesamt"] += 1
        line = norm(roh.rstrip("\n"))

        # Regel-Detailzeilen (ohne Zeitstempel) direkt dem Block zuordnen
        if block is not None:
            rm = RE_RULE.match(line)
            if rm:
                block["regeln"].append({
                    "prio": int(rm.group(1)),
                    "verdict": rm.group(2),
                    "name": rm.group(3),
                    "aktiv": rm.group(4) is None,
                    "grund": rm.group(5),
                })
                continue

        m = RE_LINE.match(line)
        if not m:
            continue
        ts = parse_ts(f"{m.group(1)} {m.group(2)}")
        level = m.group(3)
        msg = m.group(4)
        stats["zeilen_erkannt"] += 1
        stats["level_" + level] += 1

        # Versionsmarker: Startzeile nennt die GitHub-Revision des Standes
        if git_version is None and "GitHub-Rev:" in msg:
            m_gv = re.search(r"GitHub-Rev:\s*(.*)", msg)
            if m_gv:
                git_version = m_gv.group(1).strip()

        if msg.startswith("Regel-Bewertung"):
            _finalisiere_block()
            block = {
                "ts": ts, "level": level, "regeln": [],
                "sensoren": dict(last_sensoren), "sensoren_ts": last_sensors_ts,
                "status_ein": None, "regel": None, "modus": None, "blocking": None,
                "pv_w": None, "soc": None, "feedin_w": None,
                "forecast_morgen_whqm": None, "soll_c": None,
            }
            continue

        s = RE_SENSOR.search(msg)
        if s:
            last_sensoren = {
                "oben": float(s.group(1)), "mittig": float(s.group(2)),
                "unten": float(s.group(3)), "verd": float(s.group(4)),
            }
            last_sensors_ts = ts
            if block is not None:
                block["sensoren"] = dict(last_sensoren)
                block["sensoren_ts"] = ts
            continue

        st = RE_STATUS.search(msg)
        if st:
            ein = st.group(1) == "EIN"
            regel = modus = blocking = None
            for part in (st.group(2) or "").split("|"):
                part = part.strip()
                if part.startswith("EP=") or part.startswith("AP="):
                    continue
                if part.startswith("Blocking:"):
                    blocking = part[len("Blocking:"):].strip()
                elif part.startswith("Regel:"):
                    regel = part[len("Regel:"):].strip()
                elif part.startswith("Modus:"):
                    modus = part[len("Modus:"):].strip()
            if block is not None:
                block["status_ein"] = ein
                block["regel"] = regel
                block["modus"] = modus
                block["blocking"] = blocking
            continue

        # ---- Kompressor-Zyklen ----
        if RE_COMP_EIN.match(msg):
            if offener_zyklus is None:
                mvf = RE_COMP_EIN_VERIF.search(msg)
                offener_zyklus = {
                    "start_ts": ts, "start_regel": None, "source_at_start": None,
                    "start_t_verd": None,
                    "start_t_unten": None, "start_t_mittig": None, "start_t_oben": None,
                    "end_ts": None, "dauer_min": None,
                    "end_grund": None, "end_regel": None,
                    "end_sensoren": None, "max_unten": None, "max_mittig": None,
                    "max_oben": None, "quelle": None,
                }
                if mvf:
                    offener_zyklus["start_t_verd"] = float(mvf.group(1))
                    offener_zyklus["start_t_unten"] = float(mvf.group(2))
                else:
                    # Fallback: aeltere Log-Stellen ohne t_verd/t_unten -> Sensor-Snapshot
                    offener_zyklus["start_t_verd"] = last_sensoren.get("verd")
                    offener_zyklus["start_t_unten"] = last_sensoren.get("unten")
                # Die 'Kompressor EIN'-Zeile kennt nur Verd/Unten. Mittig/Oben
                # zum Zyklusstart aus dem letzten Sensoren-Snapshot uebernehmen.
                offener_zyklus["start_t_mittig"] = last_sensoren.get("mittig")
                offener_zyklus["start_t_oben"] = last_sensoren.get("oben")
                for zts, zregel in reversed(ereignisse):
                    if zts <= ts and zregel[0] in ("CYCLE_START_WE", "WECHSEL"):
                        offener_zyklus["start_regel"] = zregel[1]
                        break
                source, source_quality = classify_source({
                    "start_regel": offener_zyklus.get("start_regel"),
                    "feedin_w": feedin_kontext[0],
                })
                offener_zyklus["source_at_start"] = source
                offener_zyklus["source_quality"] = source_quality
            continue

        if "Kompressor AUS" in msg and "Laufzeit:" in msg:
            mm = RE_COMP_AUS.search(msg)
            if offener_zyklus is not None and mm is not None:
                offener_zyklus["end_ts"] = ts
                d = int(mm.group(1)) * 60 + int(mm.group(2)) + int(float(mm.group(3))) / 60.0
                offener_zyklus["dauer_min"] = round(d, 1)
                offener_zyklus["end_sensoren"] = dict(last_sensoren)
                code_match = RE_REASON_CODE.search(msg)
                if code_match:
                    end_grund = code_match.group(1).lower()
                    end_quality = "direct"
                else:
                    end_grund = None
                    end_quality = "legacy_text"
                if end_grund is None and "BOILERMAX AUS" in msg:
                    end_grund = "boiler_max"
                ra = RE_REGEL_AUS.search(msg)
                if end_grund is None and ra:
                    end_grund = "regel_aus"
                if end_grund is None and "Keine Regel aktiv" in msg:
                    end_grund = "keine_regel"
                if end_grund is None:
                    for hts, hmsg in reversed(letzte_zeilen):
                        if hts >= ts - timedelta(seconds=120) and hts <= ts:
                            if "BOILERMAX AUS" in hmsg:
                                end_grund = "boiler_max"
                            elif "Legionellenprophylaxe ABGEBROCHEN" in hmsg:
                                end_grund = "legionellen_timeout"
                            elif "Kompressor-Verifizierung fehlgeschlagen" in hmsg:
                                end_grund = "verifizierung_fehler"
                            elif RE_REGEL_AUS.search(hmsg):
                                end_grund = "regel_aus"
                            if end_grund:
                                break
                if end_grund is None:
                    for zts, (code, name, _, _) in reversed(ereignisse):
                        if zts >= ts - timedelta(seconds=120) and zts <= ts \
                                and code in ("CYCLE_END_WE", "WECHSEL"):
                            end_grund = "keine_regel" if name == "Keine Regel aktiv" \
                                else "wechsel:" + name
                            break
                offener_zyklus["end_grund"] = end_grund or "unbekannt"
                offener_zyklus["reason_code"] = end_grund if end_quality == "direct" else ""
                offener_zyklus["end_grund_quality"] = (
                    "missing" if not end_grund or end_grund == "unbekannt" else end_quality
                )
                zyklen.append(offener_zyklus)
                offener_zyklus = None
            continue

        w = RE_WECHSEL.search(msg)
        if w:
            code = ("CYCLE_START_WE" if w.group(2) == "EIN"
                    else "CYCLE_END_WE" if w.group(2) == "AUS" else "WECHSEL")
            ereignisse.append((ts, (code, w.group(1), None, None)))
            continue

        lm = RE_LEARN.search(msg)
        if lm:
            gelernter_zyklus.append({
                "ts": ts, "dauer_min": int(lm.group(1)),
                "unten_start": float(lm.group(2)), "unten_end": float(lm.group(3)),
                "rate": float(lm.group(4)),
            })
            continue

        fm = RE_FORECAST.search(msg)
        if fm:
            tag = ts.strftime("%Y-%m-%d")
            if tag not in forecast_pro_tag:  # erste Prognose des Tages behalten
                forecast_pro_tag[tag] = {
                    "today": float(fm.group(1)), "tomorrow": float(fm.group(2)), "ts": ts,
                }
            ereignisse.append((ts, ("FORECAST", tag,
                                    f"{fm.group(1)}/{fm.group(2)}", None)))
            continue

        if level in ("WARNING", "ERROR", "CRITICAL"):
            code = _code_klassifiziere(msg)
            ereignisse.append((ts, (code, level, msg[:300], None)))
            stats[code] += 1
            # BEFUND-Nachvollziehbarkeit: Der Sample-Bucket "SONSTIGES" ist
            # sonst eine tote Zaehlung - hier bleiben Beispielzeilen, damit
            # der Benutzer sie den Rohdaten zuordnen kann.
            if code == "SONSTIGES" and len(sonstiges_beispiele) < 20:
                sonstiges_beispiele.append((ts, level, msg[:160]))
            if code == "WARN_BOILERMAX":
                # BOILERMAX-Warnung kommt unmittelbar NACH der AUS-Zeile:
                # letzten beendeten Zyklus nachtraeglich als boiler_max markieren
                for z in reversed(zyklen):
                    if z.get("end_ts") and abs((z["end_ts"] - ts).total_seconds()) <= 60 \
                            and z["end_grund"] in (None, "unbekannt"):
                        z["end_grund"] = "boiler_max"
                        break
            if level in ("WARNING", "ERROR"):
                letzte_zeilen.append((ts, msg))
                if len(letzte_zeilen) > 40:
                    letzte_zeilen.pop(0)
            continue

        if level in ("INFO", "WARNING"):
            letzte_zeilen.append((ts, msg))
            if len(letzte_zeilen) > 40:
                letzte_zeilen.pop(0)

    _finalisiere_block()
    stats["zyklen"] = len(zyklen)
    stats["snapshots"] = len(snapshots)
    stats["regelzeilen"] = sum(len(b["regeln"]) for b in snapshots)

    # Zyklus-Anreicherung: Quelle, max_* (unten/mittig/oben), T-Ueberschreitung
    for z in zyklen:
        source, source_quality = classify_source({
            "source_at_start": z.get("source_at_start"),
            "start_regel": z.get("start_regel"),
            "feedin_w": z.get("feedin_w"),
        })
        z["quelle"] = source
        z["source_quality"] = source_quality
        fenster_ende = z["end_ts"] + timedelta(minutes=8) if z["end_ts"] else None
        for snap in snapshots:
            if z["start_ts"] <= snap["ts"] <= (fenster_ende or snap["ts"]):
                for sensor_feld in ("unten", "mittig", "oben"):
                    w = (snap.get("sensoren") or {}).get(sensor_feld)
                    max_feld = "max_" + sensor_feld
                    if w is not None and (z[max_feld] is None or w > z[max_feld]):
                        z[max_feld] = w
        if z["end_sensoren"]:
            for sensor_feld in ("unten", "mittig", "oben"):
                w = z["end_sensoren"].get(sensor_feld)
                max_feld = "max_" + sensor_feld
                if w is not None and (z[max_feld] is None or w > z[max_feld]):
                    z[max_feld] = w
        if z["start_t_unten"] is not None and z["max_unten"] is not None:
            z["ueberschreitung_k"] = round(max(z["max_unten"] - OVERSHOOT_SCHWELLE_C, 0.0), 1)
        else:
            z["ueberschreitung_k"] = None

    return {
        "snapshots": snapshots,
        "zyklen": zyklen,
        "ereignisse": ereignisse,
        "forecast_pro_tag": forecast_pro_tag,
        "gelernter_zyklus": gelernter_zyklus,
        "sonstiges_beispiele": sonstiges_beispiele,
        "stats": stats,
        "git_version": git_version,
        "quality": {
            "unknown_end_grund": sum(
                z.get("end_grund_quality") == "missing" for z in zyklen
            ),
            "end_grund_quality": dict(Counter(
                z.get("end_grund_quality", "unknown") for z in zyklen
            )),
            "source_quality": dict(Counter(
                z.get("source_quality", "unknown") for z in zyklen
            )),
        },
    }


def _blockiert_nachlauf_je_tag(rows):
    """Tages-Minuten fuer blockierte Starts und Nachlauf aus dem Entscheidungslog.

    Zwei Bremsposten, die sich direkt aus dem Log ablesen lassen und im
    Bestandslog 24.08.-11.10.2026 deutlich sichtbar waren:

    - **blockiert**: Regel will EIN (``soll_einschalten=True``), der Kompressor
      laeuft aber nicht (``kompressor_laeuft=False``) - Start durch Mindestpause,
      Start-Antizipation oder Boiler-Naehe gesperrt. 530 solcher Phasen,
      laengste 732 min (12,2 h).
    - **nachlauf**: Kompressor laeuft (``True``), ``soll_einschalten=False``
      (z. B. PV-Einbruch vor Ablauf der Mindestlaufzeit). 248 Phasen, laengste
      772 min (12,9 h).

    Ein Zustand gilt bis zur naechsten Zeile; die Beitragsdauer ist je Zeile
    gedeckelt (siehe DT_CAP_*), damit eine Log-Luecke nicht durchschlaegt.
    Rueckgabe: ``{tag: {"blockiert_min": float, "nachlauf_min": float}}``.
    """
    eintraege = []
    for r in rows or []:
        ts = parse_timestamp(r.get("ts"))
        if ts is None:
            continue
        eintraege.append((
            ts, bool(r.get("soll_einschalten")), bool(r.get("kompressor_laeuft")),
        ))
    eintraege.sort(key=lambda x: x[0])

    je_tag = defaultdict(lambda: {"blockiert_min": 0.0, "nachlauf_min": 0.0})
    for i in range(len(eintraege) - 1):
        ts, soll, laeuft = eintraege[i]
        dt = (eintraege[i + 1][0] - ts).total_seconds()
        if dt <= 0:
            continue
        tag = ts.strftime("%Y-%m-%d")
        if soll and not laeuft:
            je_tag[tag]["blockiert_min"] += min(dt, DT_CAP_STILLSTAND_S) / 60.0
        elif laeuft and not soll:
            je_tag[tag]["nachlauf_min"] += min(dt, DT_CAP_LAEUFT_S) / 60.0
    return je_tag


def _schatten_ereignisse(snapshots):
    """(ts, Gewinner, [verdeckte EIN-Regeln]) je Regel-Bewertungs-Block.

    Befund-Luecke: Eine AUS-Regel mit hoechster Prioritaet verdeckt jede
    rangniedrigere EIN-Regel ("Schatten-Ereignis"). Das analysierte bisher
    nur log_analyse_text.py - das Hauptprotokoll kennt den Befund nicht.
    """
    ergebnisse = []
    for s in snapshots:
        mit_meinung = [r for r in s["regeln"] if r["verdict"] in ("EIN", "AUS")]
        if not mit_meinung:
            continue
        gewinner = max(mit_meinung, key=lambda r: r["prio"])
        if gewinner["verdict"] != "AUS":
            continue
        verdeckt = [r["name"] for r in s["regeln"]
                    if r["verdict"] == "EIN" and r["prio"] < gewinner["prio"]]
        if verdeckt:
            ergebnisse.append((s["ts"], gewinner["name"], sorted(verdeckt)))
    return ergebnisse


def _fehler_phasen(ereignisse, gap_min: float = 10.0, zeige: int = 5):
    """Gruppiert ERR_/WARN_-Ereignisse zu Phasen (Luecke > gap_min = neu).

    Beantwortet den Befund "WANN sind die Fehler aufgetreten?" - eine reine
    Gesamtzaehlung sagt nichts ueber zusammenhaengendestoerungen.
    """
    fehler = sorted(
        (e for e in ereignisse if str(e[1][0]).startswith(("ERR_", "WARN_"))),
        key=lambda e: e[0],
    )
    phasen: list[dict] = []
    aktiv = None
    for e in fehler:
        if aktiv is not None and (e[0] - aktiv["bis"]).total_seconds() > gap_min * 60:
            phasen.append(aktiv)
            aktiv = None
        if aktiv is None:
            aktiv = {"von": e[0], "bis": e[0], "n": 0, "codes": Counter()}
        aktiv["bis"] = e[0]
        aktiv["n"] += 1
        aktiv["codes"][e[1][0]] += 1
    if aktiv is not None:
        phasen.append(aktiv)
    phasen.sort(key=lambda p: -p["n"])
    return phasen[:zeige]


def _blockiert_phasen(decision_rows, cap_s: float | None = None):
    """Laengste Phasen "Regel will EIN, Kompressor laeuft nicht" (Top 3).

    Dauer ist wie bei _blockiert_nachlauf_je_tag pro Zeile gedeckelt
    (Log-Luecke darf nicht als Zustandsdauer durchschlagen).
    """
    cap_s = DT_CAP_STILLSTAND_S if cap_s is None else cap_s
    eintraege = []
    for r in decision_rows or []:
        ts = parse_timestamp(r.get("ts"))
        if ts is None:
            continue
        eintraege.append((ts, bool(r.get("soll_einschalten")),
                          bool(r.get("kompressor_laeuft")), r))
    eintraege.sort(key=lambda x: x[0])
    phasen = []
    start = None
    dauer_s = 0.0
    letzter_grund = ""
    prev_ts = None
    for ts, soll, laeuft, r in eintraege:
        if soll and not laeuft:
            if start is None:
                start, dauer_s = ts, 0.0
            elif prev_ts is not None:
                dauer_s += min((ts - prev_ts).total_seconds(), cap_s)
            letzter_grund = str(
                r.get("grund") or r.get("blocking_code") or r.get("reason_code") or ""
            )[:90]
        elif start is not None:
            # Der Zustand hielt bis zum Ausstieg (diese Zeile) an - auch
            # dieses Intervall zaehlen, sonst fehlt das letzte Stueck.
            if prev_ts is not None:
                dauer_s += min((ts - prev_ts).total_seconds(), cap_s)
            phasen.append({"von": start, "bis": ts,
                           "min": round(dauer_s / 60.0, 1), "grund": letzter_grund})
            start = None
        prev_ts = ts
    if start is not None:
        phasen.append({"von": start, "bis": prev_ts,
                       "min": round(dauer_s / 60.0, 1), "grund": letzter_grund})
    phasen.sort(key=lambda p: -p["min"])
    return phasen[:3]


def _log_zeitraum(snapshots, zyklen):
    """(erste, letzte) Zeitmarke des geparsten Logs; (None, None) wenn leer."""
    zeitstempel = [s["ts"] for s in snapshots] + [z["start_ts"] for z in zyklen]
    if not zeitstempel:
        return None, None
    return min(zeitstempel), max(zeitstempel)


def _netzbezug_beim_start(z, decision_rows, fenster_s: float = 900.0):
    """Vorzeichenbehaftete Einspeisung aus dem Entscheidungslog kurz vor dem
    Zyklusstart; negative Werte = Haus bezieht Netzstrom.

    Befund-Luecke: morgen_netzbezug.csv hatte die Spalte netzbezug_w hart
    leer. Der Textlog parst nur positive Einspeisung ("Einspeisung [\\d.]+W"),
    deshalb kommt der Wert hier aus dem strukturierten Entscheidungslog.
    Rueckgabe: float oder None (keine Daten im Fenster).
    """
    von = z["start_ts"] - timedelta(seconds=fenster_s)
    bester_ts, bester_wert = None, None
    for r in decision_rows or []:
        ts = parse_timestamp(r.get("ts"))
        if ts is None or ts > z["start_ts"] or ts < von:
            continue
        wert = r.get("feedin_w")
        if isinstance(wert, (int, float)) and not isinstance(wert, bool):
            if bester_ts is None or ts >= bester_ts:
                bester_ts, bester_wert = ts, float(wert)
    return bester_wert


# ------------------------------------------------------- Auswertungen ---- #
def analysiere(parsed):
    snapshots, zyklen, ereignisse = parsed["snapshots"], parsed["zyklen"], parsed["ereignisse"]
    forecast_pro_tag = parsed["forecast_pro_tag"]
    out = {}

    # --- Tages-KPIs ---
    tage = defaultdict(lambda: {
        "starts": 0, "laufzeit_min": 0.0, "netz_min": 0.0, "pv_bat_min": 0.0,
        "unbekannt_min": 0.0, "kurzzylen": 0, "boiler_max": 0, "overshoot": 0,
    })
    for z in zyklen:
        tag = z["start_ts"].strftime("%Y-%m-%d")
        t = tage[tag]
        t["starts"] += 1
        t["laufzeit_min"] += z["dauer_min"] or 0.0
        # BEFUND-FIX: unbekannte Quellen zaehlen weder als Netz noch als
        # PV/Bat - vorher inflationsierte der else-Zweig die kritische
        # Netz-KPI mit Zyklen ohne belastbare Quellenklasse.
        if z["quelle"] in ("pv", "batterie"):
            t["pv_bat_min"] += z["dauer_min"] or 0.0
        elif z["quelle"] == "netz":
            t["netz_min"] += z["dauer_min"] or 0.0
        else:
            t["unbekannt_min"] += z["dauer_min"] or 0.0
        if (z["dauer_min"] or 0) < KURZZYKLUS_MIN:
            t["kurzzylen"] += 1
        # Overshoot wird IDENTISCH zu Abschnitt "Overshoot/BOILERMAX"
        # gezaehlt (max_unten >= Schwelle), nicht nur wenn ueberschreitung_k
        # berechenbar ist - sonst widersprechen sich zwei Abschnittszahlen.
        if (z.get("max_unten") or 0.0) >= OVERSHOOT_SCHWELLE_C:
            t["overshoot"] += 1
    # BoilerMax direkt aus den Warnereignissen je Tag zaehlen
    for e in ereignisse:
        if e[1][0] == "WARN_BOILERMAX":
            tag = e[0].strftime("%Y-%m-%d")
            tage[tag]["boiler_max"] += 1
    for tag, t in tage.items():
        fc = forecast_pro_tag.get(tag, {})
        t["forecast_today"] = fc.get("today")
        t["forecast_tomorrow"] = fc.get("tomorrow")
    # --- Blockierte Starts / Nachlauf je Tag (aus dem Entscheidungslog) ---
    # Diese beiden Bremsposten lassen sich nur aus dem strukturierten
    # Entscheidungslog ableiten (soll vs. laeuft), nicht aus dem Textlog.
    #
    # BEFUND-FIX (Smoke-Test, Log 31.10.): Das Entscheidungslog ist eine
    # LAUFENDE Datei und kann Monate neben dem analysierten Log liegen.
    # Ohne Zeitraumfilter vermischen die Tages-KPIs blockierte Minuten
    # fremder Tage - der Kernbefund "blockierte Starts" wurde sonst aus
    # Daten eines ANDEREN Zeitraums gefaehrt (im Test: Dezember-Daten
    # unter dem 31.10.-Log, 545 min/Tag als Rot-Befund).
    von_zeitraum, bis_zeitraum = _log_zeitraum(snapshots, zyklen)
    decision_rows = parsed.get("decision_rows") or []
    if von_zeitraum is not None and bis_zeitraum is not None:
        von_tag = von_zeitraum.strftime("%Y-%m-%d")
        bis_tag = bis_zeitraum.strftime("%Y-%m-%d")
        decision_rows = [
            r for r in decision_rows
            if (ts := parse_timestamp(r.get("ts"))) is not None
            and von_tag <= ts.strftime("%Y-%m-%d") <= bis_tag
        ]
    je_tag_entscheidung = _blockiert_nachlauf_je_tag(decision_rows)
    for tag, werte in je_tag_entscheidung.items():
        tage[tag]["blockiert_min"] = round(werte["blockiert_min"], 1)
        tage[tag]["nachlauf_min"] = round(werte["nachlauf_min"], 1)
    for t in tage.values():
        t.setdefault("blockiert_min", 0.0)
        t.setdefault("nachlauf_min", 0.0)
    out["blockiert_nachlauf"] = je_tag_entscheidung
    out["tage"] = tage

    # --- Morgen-Netzbezug je Tag (Quelle) ---
    morgen = []
    for z in zyklen:
        if MORGEN_FENSTER[0] <= z["start_ts"].hour < MORGEN_FENSTER[1]:
            morgen.append(z)
    out["morgen_zyklen"] = morgen

    # --- verpasste PV nach BOILERMAX (Kuehlphase) ---
    boiler_max_ts = [e[0] for e in ereignisse if e[1][0] == "WARN_BOILERMAX"]
    verpasst = []
    for bts in boiler_max_ts:
        gap_end = None
        for z in zyklen:
            if z["start_ts"] > bts:
                gap_end = z["start_ts"]
                break
        if gap_end is None or (gap_end - bts) > timedelta(hours=12):
            gap_end = bts + timedelta(hours=12)  # Analyse auf 12 h begrenzen
        pv_min = 0.0
        pv_wh = 0.0
        for i, s in enumerate(snapshots):
            if s["ts"] < bts or s["ts"] > gap_end or s["status_ein"]:
                continue
            feedin = s.get("feedin_w")
            if (feedin or 0) >= PV_VERPASST_AB_W:
                nxt = (snapshots[i + 1]["ts"] if i + 1 < len(snapshots) and
                       snapshots[i + 1]["ts"] <= gap_end else gap_end)
                dt = min((nxt - s["ts"]).total_seconds(), 330.0)
                pv_min += max(dt, 0) / 60.0
                # Einspeisung >= 500 W waehrend der Kuehlphase waere
                # nutzbar gewesen -> Wh als obere Schwelle.
                pv_wh += (feedin or 0.0) * max(dt, 0) / 3600.0 / 1000.0
        verpasst.append({
            "von": bts, "bis": gap_end,
            "dauer_min": round((gap_end - bts).total_seconds() / 60.0, 1),
            "pv_min_geschaeetzt": round(pv_min, 1),
            "pv_wh_geschaeetzt": round(pv_wh, 2),
        })
    out["verpasst_pv"] = verpasst

    # --- Kurzzyklen-Liste ---
    out["kurzzyklen"] = [z for z in zyklen if (z["dauer_min"] or 0) < KURZZYKLUS_MIN]

    # --- Ueberschreitungen (max_unten >= Schwelle) ---
    out["overshoot_zyklen"] = [z for z in zyklen
                               if z.get("max_unten") and z["max_unten"] >= OVERSHOOT_SCHWELLE_C]

    # --- ZU_FRUEH-Events mit Kontext ---
    zu_frueh = []
    for e in ereignisse:
        if e[1][0] == "WARN_ZU_FRUEH":
            zu_frueh.append({"ts": e[0], "msg": e[1][2]})
    out["zu_frueh"] = zu_frueh

    # --- Regeln: EIN-Verteilungen (aus allen Snapshot-Bloecken) ---
    regel_ein = Counter()
    regel_aus = Counter()
    for s in snapshots:
        for r in s["regeln"]:
            if r["verdict"] == "EIN":
                regel_ein[r["name"]] += 1
            elif r["verdict"] == "AUS":
                regel_aus[r["name"]] += 1
    out["regel_ein"] = regel_ein
    out["regel_aus"] = regel_aus

    # --- Level-/Volumen-Statistik ---
    level = Counter()
    for s in snapshots:
        level[s["level"]] += 1
    for e in ereignisse:
        level[e[1][1]] += 1
    out["level"] = level
    out["stat_ereignis_codes"] = Counter(e[1][0] for e in ereignisse)

    # --- Stale-Daten-Phasen (Empfehlung 3.5): Zeitraeume, in denen auf
    # veralteten Solax-Daten entschieden wurde (WARN "Solar-Daten veraltet",
    # wird waehrend der Stillstand-Phase alle 5 min getaktet). ---
    stale_events = [e for e in ereignisse if e[1][0] == "WARN_SOLAR_STALE"]
    stale_pro_tag = Counter(e[0].strftime("%Y-%m-%d") for e in stale_events)
    out["stale_pro_tag"] = stale_pro_tag
    out["stale_gesamt"] = len(stale_events)

    # --- Schatten-Ereignisse: AUS-Gewinner verdeckt rangniedrigere EIN-Regeln ---
    schatten = _schatten_ereignisse(snapshots)
    out["schatten"] = schatten
    out["schatten_top"] = Counter(
        (gew, tuple(verdeckt)) for _ts, gew, verdeckt in schatten
    )

    # --- Fehlerphasen (zusammenhaengende ERR_/WARN_-Lauf) ---
    out["fehler_phasen"] = _fehler_phasen(ereignisse)

    # --- Laengste blockierte Phasen (aus dem Entscheidungslog, Zeitraumfix) ---
    out["blockiert_phasen"] = _blockiert_phasen(decision_rows)

    # --- FEHLER- vs. BETRIEBSEREIGNISSE trennen ---
    # Abschnitt "Warnungen/Fehler" zaehlte bisher CYCLE_* und FORECAST mit -
    # normale Betriebsereignisse sahen aus wie Stoerungen.
    out["stat_fehler_codes"] = Counter(
        e[1][0] for e in ereignisse if str(e[1][0]).startswith(("ERR_", "WARN_"))
    )
    out["stat_betrieb_codes"] = Counter(
        e[1][0] for e in ereignisse if not str(e[1][0]).startswith(("ERR_", "WARN_"))
    )
    return out


def als_dict_ohne_ts(obj):
    """CSV-freundliche Aufbereitung eines Zyklus (datetime -> str)."""
    if isinstance(obj, dict):
        return {k: als_dict_ohne_ts(v) for k, v in obj.items() if k not in ("sensoren",)}
    if isinstance(obj, datetime):
        return obj.isoformat()
    return obj


# ------------------------------------------------------- Ausgabe/CSV ---- #
def _schreibe_csv(pfad, zeilen, felder):
    with open(pfad, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=felder, delimiter=";")
        w.writeheader()
        for z in zeilen:
            w.writerow({k: z.get(k) for k in felder})


def export_csve(parsed, out, outdir):
    os.makedirs(outdir, exist_ok=True)

    # 1) Zyklus-Tabelle (Temperaturen unten/mittig/oben jeweils Start + Max)
    felder = ["start", "ende", "dauer_min", "quelle", "source_at_start", "start_regel", "end_grund",
              "reason_code", "end_grund_quality", "start_unten", "start_mittig", "start_oben",
              "max_unten", "max_mittig", "max_oben", "ueberschreitung_k", "start_verd"]
    zyklen = []
    for z in parsed["zyklen"]:
        zyklen.append({
            "start": z["start_ts"].strftime("%Y-%m-%d %H:%M:%S"),
            "ende": (z["end_ts"].strftime("%Y-%m-%d %H:%M:%S") if z["end_ts"] else ""),
            "dauer_min": z["dauer_min"], "quelle": z["quelle"],
            "source_at_start": z.get("source_at_start", ""),
            "start_regel": z["start_regel"], "end_grund": z["end_grund"],
            "reason_code": z.get("reason_code", ""),
            "end_grund_quality": z.get("end_grund_quality", "unknown"),
            "start_unten": z["start_t_unten"], "start_mittig": z["start_t_mittig"],
            "start_oben": z["start_t_oben"],
            "max_unten": z["max_unten"], "max_mittig": z["max_mittig"],
            "max_oben": z["max_oben"],
            "ueberschreitung_k": z["ueberschreitung_k"], "start_verd": z["start_t_verd"],
        })
    _schreibe_csv(os.path.join(outdir, "zyklen.csv"), zyklen, felder)

    # 2) Entscheidungs-Snapshots (Kontext-Anreicherung)
    felder = ["ts", "status_ein", "regel", "modus", "blocking", "pv_w", "soc",
              "feedin_w", "forecast_morgen_whqm", "soll_c", "unten", "oben", "mittig"]
    snaps = []
    for s in parsed["snapshots"]:
        sens = s.get("sensoren") or {}
        snaps.append({
            "ts": s["ts"].strftime("%Y-%m-%d %H:%M:%S"),
            "status_ein": "EIN" if s["status_ein"] else "AUS",
            "regel": s["regel"], "modus": s["modus"], "blocking": (s["blocking"] or "")[:60],
            "pv_w": s["pv_w"], "soc": s["soc"], "feedin_w": s["feedin_w"],
            "forecast_morgen_whqm": s["forecast_morgen_whqm"], "soll_c": s["soll_c"],
            "unten": sens.get("unten"), "oben": sens.get("oben"), "mittig": sens.get("mittig"),
        })
    _schreibe_csv(os.path.join(outdir, "entscheidungen_kontext.csv"), snaps, felder)

    # 3) Tages-KPIs
    felder = ["tag", "starts", "laufzeit_min", "netz_min", "pv_bat_min",
              "unbekannt_min", "kurzzylen", "boiler_max", "overshoot",
              "blockiert_min", "nachlauf_min", "forecast_today",
              "forecast_tomorrow"]
    tage_sort = sorted(out["tage"].items())
    _schreibe_csv(os.path.join(outdir, "tagesuebersicht.csv"),
                  [{"tag": k, **v} for k, v in tage_sort], felder)

    # 4) Morgen-Netzbezug vs. Prognose
    felder = ["tag", "start", "regel", "quelle", "netzbezug_w", "forecast_today"]
    decision_rows = parsed.get("decision_rows") or []
    morgen = []
    for z in out["morgen_zyklen"]:
        tag = z["start_ts"].strftime("%Y-%m-%d")
        # BEFUND-FIX: netzbezug_w war hart leer. Der Wert kommt aus dem
        # Entscheidungslog (vorzeichenbehaftet); negativ = Netzbezug.
        feedin = _netzbezug_beim_start(z, decision_rows)
        netzbezug = round(max(0.0, -(feedin or 0.0)), 1) if feedin is not None else ""
        morgen.append({
            "tag": tag, "start": z["start_ts"].strftime("%H:%M"),
            "regel": z["start_regel"], "quelle": z["quelle"],
            "netzbezug_w": netzbezug,
            "forecast_today": (parsed["forecast_pro_tag"].get(tag) or {}).get("today"),
        })
    _schreibe_csv(os.path.join(outdir, "morgen_netzbezug.csv"), morgen, felder)

    # 5) Ereignisse (stabile Codes)
    felder = ["ts", "code", "level", "detail"]
    ev = [{
        "ts": e[0].strftime("%Y-%m-%d %H:%M:%S"),
        "code": e[1][0], "level": e[1][1], "detail": (e[1][2] or "")[:150],
    } for e in parsed["ereignisse"]]
    _schreibe_csv(os.path.join(outdir, "ereignisse.csv"), ev, felder)
    return os.listdir(outdir)


# ------------------------------------------------------------- Report ---- #
_GRUEN = "🟢"
_GELB = "🟡"
_ROT = "🔴"


def _kernbefunde(parsed, out):
    """Automatische Befunde fuer die Uebersichts-Sektion (Abschnitt 1).

    Jeder Befund nennt Zahl, Schwelle hinter der Ampelstufe und die
    Fundstelle (CSV + Filter), mit der sich die Zahl in den Rohdaten
    nachpruefen laesst. Rueckgabe: Liste von (Ampel, Befund, Zahl, Fundstelle).
    """
    b = []
    zyklen = parsed["zyklen"]
    n_zyk = len(zyklen)
    quality = parsed.get("quality") or {}

    # 1) Datenqualitaet: nicht erklaerbare Abschaltgruende
    unknown = quality.get("unknown_end_grund", 0)
    if n_zyk:
        anteil = 100.0 * unknown / n_zyk
        ampel = _ROT if anteil >= 20.0 else (_GELB if unknown else _GRUEN)
        b.append((ampel, "Abschaltgrund unbekannt (Datenqualitaet)",
                  f"{unknown} von {n_zyk} Zyklen ({anteil:.0f} %)",
                  "zyklen.csv: `end_grund_quality == 'missing'`; rot >= 20 %"))

    # 2) Kurzzyklen (Kompressor-Belastung)
    kz = out.get("kurzzyklen") or []
    if n_zyk:
        anteil = 100.0 * len(kz) / n_zyk
        ampel = _ROT if anteil >= 30.0 else (_GELB if anteil >= 15.0 else _GRUEN)
        b.append((ampel, "Kurzzyklen (Kompressor-Belastung)",
                  f"{len(kz)} von {n_zyk} ({anteil:.0f} %)",
                  f"zyklen.csv: `dauer_min < {KURZZYKLUS_MIN:.0f}`; rot >= 30 %, gelb >= 15 %"))

    # 3) Overshoot-Zyklen
    osz = out.get("overshoot_zyklen") or []
    if n_zyk:
        anteil = 100.0 * len(osz) / n_zyk
        ampel = _ROT if anteil >= 10.0 or len(osz) >= 10 else (_GELB if osz else _GRUEN)
        b.append((ampel, "Overshoot-Zyklen (unten ueber Schwelle)",
                  f"{len(osz)} von {n_zyk} Zyklen",
                  f"zyklen.csv: `max_unten >= {OVERSHOOT_SCHWELLE_C} °C`; rot >= 10 %"))

    # 4) Fehler/Warnungen (nur ERR_/WARN_-Codes, keine Betriebsereignisse)
    fehler = sum((out.get("stat_fehler_codes") or Counter()).values())
    ampel = _ROT if fehler >= 50 else (_GELB if fehler else _GRUEN)
    b.append((ampel, "Fehler-/Warn-Ereignisse (ERR_/WARN_-Codes)",
              f"{fehler} Ereignisse",
              "ereignisse.csv: `code` beginnt mit ERR_/WARN_; rot >= 50"))

    # 5) Blockierte Starts (Tagesmaximum aus dem Entscheidungslog)
    max_blockiert = max(
        ((t.get("blockiert_min") or 0.0) for t in (out.get("tage") or {}).values()),
        default=0.0,
    )
    ampel = _ROT if max_blockiert >= 360 else (_GELB if max_blockiert >= 120 else _GRUEN)
    b.append((ampel, "Blockierte Starts (Regel will EIN, laengster Tag)",
              f"{max_blockiert:.0f} min/Tag",
              "tagesuebersicht.csv: `blockiert_min`; rot >= 360, gelb >= 120 min/Tag"))

    # 6) Entscheidungen auf veralteten PV-Daten
    stale = out.get("stale_gesamt", 0)
    if stale:
        b.append((_GELB, "Entscheidungen auf veralteten PV-Daten",
                  f"{stale} Warnungen",
                  "ereignisse.csv: `code == 'WARN_SOLAR_STALE'`"))

    # 7) Schatten-Ereignisse (hoeherpriorige AUS-Regel verdeckt EIN-Regeln)
    schatten = out.get("schatten") or []
    bloecke = parsed["stats"].get("snapshots", 0)
    if bloecke and schatten:
        anteil = 100.0 * len(schatten) / bloecke
        ampel = _GELB if anteil >= 5.0 else _GRUEN
        b.append((ampel, "Schatten-Ereignisse (AUS verdeckt EIN-Regel)",
                  f"{len(schatten)} von {bloecke} Bewertungen ({anteil:.1f} %)",
                  "entscheidungen_kontext.csv; gelb >= 5 %"))
    return b


def erzeuge_bericht(parsed, out, outdir, stats_roh):
    l = []
    ap = l.append

    # -- Metadaten: Zeitraum, Erstellung, Versionen (Nachvollziehbarkeit) --
    zeitstempel = [s["ts"] for s in parsed["snapshots"]]
    zeitstempel += [z["start_ts"] for z in parsed["zyklen"]]
    zeitstempel += [z["end_ts"] for z in parsed["zyklen"] if z.get("end_ts")]
    von_zeit = min(zeitstempel) if zeitstempel else None
    bis_zeit = max(zeitstempel) if zeitstempel else None
    report = parsed.get("quality_report") or {}
    try:
        ausgabe = os.path.relpath(outdir)
    except (ValueError, OSError):  # unterschiedliche Laufwerke unter Windows
        ausgabe = outdir
    dateien = log_generationen(LOG_PFAD)

    ap("# Analyse-Protokoll: WPSteuerung\n")
    ap("## 0. Metadaten\n")
    if von_zeit and bis_zeit:
        ap(f"- **Datenzeitraum:** {von_zeit:%Y-%m-%d %H:%M} bis {bis_zeit:%Y-%m-%d %H:%M}")
    else:
        ap("- **Datenzeitraum:** keine auswertbaren Zeitstempel")
    ap(f"- **Erstellt:** {datetime.now():%Y-%m-%d %H:%M:%S}")
    ap(f"- **Quelle:** `{os.path.basename(LOG_PFAD)}` "
       f"({len(dateien)} Datei(en): aktive + Rotationen)")
    if parsed.get("git_version"):
        ap(f"- **Steuerungs-Code-Version (aus Log):** `{parsed['git_version']}`")
    if report.get("git_revision"):
        ap(f"- **Analyse-Code-Version:** `{report['git_revision']}`")
    status = str(report.get("status", "n/a"))
    status_label = {
        "ok": "OK",
        "degraded": "ACHTUNG - eingeschraenkt (Luecken s. Abschnitt 2)",
    }.get(status, status)
    ap(f"- **Datenqualitaet (quality_report.json):** {status_label}")
    if report.get("summary"):
        zs = report["summary"]
        ap(f"  - Zyklen: {zs.get('cycles', 0)}, Entscheidungen: {zs.get('decisions', 0)}, "
           f"ungueltige Zeilen: {zs.get('invalid_rows', 0)}, "
           f"unbekannte Codes: {zs.get('unknown_reason_codes', 0)}, "
           f"fehlende Decision-Codes: {zs.get('missing_decision_reason_codes', 0)}")
    ap(f"- **Ausgabe:** `{ausgabe}` (diese Datei, 5 CSVs, quality_report.json)\n")

    # -- Kernbefunde: schnell erkennbar, mit Fundstelle --
    ap("## 1. Kernbefunde (Zusammenfassung)\n")
    ap("Jeder Befund nennt Ampel, Zahl **und** die Fundstelle, mit der sich die "
       "Zahl in den CSV-Rohdaten nachpruefen laesst. Schwellen in Klammern.\n")
    if not parsed["zyklen"]:
        ap("- Keine Kompressor-Zyklen im analysierten Zeitraum gefunden.")
    ap("| Ampel | Befund | Zahl | Fundstelle (Schwelle) |")
    ap("|---|---|---|---|")
    for ampel, text, zahl, fundstelle in _kernbefunde(parsed, out):
        ap(f"| {ampel} | {text} | {zahl} | {fundstelle} |")

    ap("\n## 2. Log-Volumen & Verarbeitung\n")
    ap("> Fundstelle: alle Log-Generationen (Rohdatei); Zaehlungen aus dem Parser.\n")
    gesamt = stats_roh.get("zeilen_gesamt", 0)
    regelzeilen = parsed["stats"].get("regelzeilen", 0)
    anteil_regel = 100.0 * regelzeilen / gesamt if gesamt else 0.0
    ap(f"- Zeilen gesamt (Rohdatei): **{gesamt}**  ")
    ap(f"- Davon Regel-Detailzeilen (15-Zeilen-Bloecke): **{regelzeilen}** = "
       f"**{anteil_regel:.1f} %** (Redundanz by Design)  ")
    ap(f"- Regel-Bewertungs-Bloecke: **{parsed['stats'].get('snapshots')}**  ")
    ap(f"- Level: INFO {stats_roh.get('level_INFO', 0)} / "
       f"DEBUG {stats_roh.get('level_DEBUG', 0)} / "
       f"WARNING {stats_roh.get('level_WARNING', 0)} / "
       f"ERROR {stats_roh.get('level_ERROR', 0)} / "
       f"CRITICAL {stats_roh.get('level_CRITICAL', 0)}")
    quality = parsed.get("quality", {})
    ap(f"- Abschlussgrund-Qualitaet: `{quality.get('end_grund_quality', {})}`  ")
    ap(f"- Quellen-Qualitaet: `{quality.get('source_quality', {})}`")
    if report.get("scenarios"):
        ap(f"- Szenarien (quality_report): `{report['scenarios']}`")
    n_sonstiges = parsed["stats"].get("SONSTIGES", 0)
    if n_sonstiges:
        ap(f"- Nicht klassifizierte Warnungen/Fehler (`SONSTIGES`): **{n_sonstiges}** "
           "- Beispiele (Rohzeilen):")
        for ts, level, msg in (parsed.get("sonstiges_beispiele") or [])[:4]:
            ap(f"    - {ts:%d.%m %H:%M} {level}: {msg}")

    ap("\n## 3. Tages-KPIs\n")
    ap("> Fundstelle: `tagesuebersicht.csv` (eine Zeile je Tag). Quellenklassen "
       "aus `source_at_start`/`source_quality` (zyklen.csv); unbekannte Quellen "
       "bleiben in 'davon unbekannt' und verfaelschen keine andere KPI.\n")
    ap("| Tag | Starts | Laufzeit (min) | davon Netz | davon PV/Bat | davon unbek. | "
       "Kurzzyklen (<20m) | BoilerMax | Overshoot | Blockiert (min) | "
       "Nachlauf (min) | Prognose heute | Prognose morgen |")
    ap("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for tag, t in sorted(out["tage"].items()):
        fc = t.get("forecast_today")
        fc_s = (f"{fc:.2f}" if fc is not None else "–")
        ftc = t.get("forecast_tomorrow")
        ftc_s = (f"{ftc:.2f}" if ftc is not None else "–")
        ap(f"| {tag} | {t['starts']} | {t['laufzeit_min']:.0f} | {t['netz_min']:.0f} | "
           f"{t['pv_bat_min']:.0f} | {t.get('unbekannt_min', 0.0):.0f} | "
           f"{t['kurzzylen']} | {t['boiler_max']} | "
           f"{t['overshoot']} | {t.get('blockiert_min', 0.0):.0f} | "
           f"{t.get('nachlauf_min', 0.0):.0f} | {fc_s} | {ftc_s} |")

    ap("\n## 4. Zyklen-Analyse\n")
    ap("> Fundstelle: `zyklen.csv` (eine Zeile je Zyklus); Filter wie unten "
       "genannt. Endgruende: Code (Filter) + menschliches Label.\n")
    zyklen = parsed["zyklen"]
    ap(f"- Zyklen gesamt: **{len(zyklen)}**")
    dauren = [z["dauer_min"] or 0 for z in zyklen]
    if dauren:
        ap(f"- Gesamtlaufzeit: **{sum(dauren):.0f} min** "
           f"(= {sum(dauren) / 60:.1f} h)")
        # statistics.median: bei gerader Anzahl gilt der fruehere Index
        # len//2 nur als oberer der beiden Mittelwerte - hier korrekt.
        ap(f"- Median: **{median(dauren):.1f} min**, "
           f"min {min(dauren):.0f}, max {max(dauren):.0f}")
    q = Counter(z.get("quelle") for z in zyklen)
    ap("- Quelle: " + ", ".join(
        f"{k}: {v}" for k, v in sorted(q.items(), key=lambda kv: -kv[1])))
    g = Counter(z.get("end_grund") for z in zyklen)
    ap("- Abschaltgruende (Code - Label: Anzahl):")
    for grund, n in sorted(g.items(), key=lambda kv: -kv[1]):
        ap(f"    - `{grund}` - {_end_grund_label(grund)}: **{n}**")
    kz = out["kurzzyklen"]
    ap(f"- **Kurzzyklen (< {KURZZYKLUS_MIN:.0f} min): {len(kz)}** "
       f"({100.0 * len(kz) / max(len(zyklen), 1):.0f} % aller Zyklen)")
    if kz:
        # Drill-down: Dauer-Verteilung, Start-Regel und Abschaltgrund der
        # Kurzzyklen - der Zaehlung allein fehlt sonst der Befund "warum".
        bucket = Counter()
        for z in kz:
            d = z["dauer_min"] or 0
            bucket["< 5 min" if d < 5 else ("5-10 min" if d < 10 else "10-20 min")] += 1
        ap("  - Dauer-Verteilung: " + ", ".join(
            f"{k}: {bucket[k]}" for k in ("< 5 min", "5-10 min", "10-20 min") if bucket[k]))
        ap("  - Nach Start-Regel: " + ", ".join(
            f"{name or '?'}: {n}" for name, n in
            Counter(z["start_regel"] or "" for z in kz).most_common()))
        ap("  - Nach Abschaltgrund: " + ", ".join(
            f"{_end_grund_label(grund)}: {n}" for grund, n in
            Counter(z.get("end_grund") for z in kz).most_common()))
        ap(f"  - Die ersten 12 (vollstaendig: zyklen.csv, Filter "
           f"`dauer_min < {KURZZYKLUS_MIN:.0f}`):")
        for z in kz[:12]:
            ap(f"    - {z['start_ts'].strftime('%d.%m %H:%M')} | {z['dauer_min']:.0f} min | "
               f"Regel {z['start_regel']} | Ende: {_end_grund_label(z['end_grund'])} "
               f"(`{z['end_grund']}`)")

    ap("\n## 5. Overshoot / BOILERMAX (Kritischste Stelle)\n")
    ap(f"> Fundstelle: `zyklen.csv` (`max_unten`). Formel: Ueberschreitung = "
       f"max(unten) - {OVERSHOOT_SCHWELLE_C} °C. Die Steuerung schaltet bei "
       f"48,0 °C ab; {OVERSHOOT_SCHWELLE_C} °C ist die Gefahrenschwelle dieser "
       f"Analyse - gleiche Zaehlung wie die Spalte 'Overshoot' in Abschnitt 3.\n")
    osz = out["overshoot_zyklen"]
    ap(f"- Zyklen mit `unten max >= {OVERSHOOT_SCHWELLE_C}°C`: **{len(osz)}**")
    for z in sorted(osz, key=lambda x: x.get("ueberschreitung_k") or 0, reverse=True):
        ueb = z.get("ueberschreitung_k")
        ap(f"    - {z['start_ts'].strftime('%d.%m %H:%M')} | Dauer {z['dauer_min']} min | "
           f"max unten {z['max_unten']}°C"
           + (f" (Ueberschreitung {ueb}K)" if ueb else "")
           + f" | Regel {z['start_regel']} -> {_end_grund_label(z['end_grund'])}")
    vp = out["verpasst_pv"]
    if vp:
        ap(f"- **Geschaetzte verschenkte PV-Nutzung nach BOILERMAX** "
           f"(Einspeisung >= {PV_VERPASST_AB_W:.0f} W in der Kuehlphase, "
           f"dann Stillstand):")
        for v in vp:
            ap(f"    - {v['von'].strftime('%d.%m %H:%M')}–{v['bis'].strftime('%H:%M')}: "
               f"Kuehlphase {v['dauer_min']} min, davon nutzbar "
               f"**{v['pv_min_geschaeetzt']} min** ~ "
               f"**{v.get('pv_wh_geschaeetzt', 0)} Wh** (obere Schwelle)")

    ap("\n## 6. Morgendlicher Netzbezug vs. Prognose\n")
    ap(f"> Fundstelle: `morgen_netzbezug.csv` (Zyklen mit Start zwischen "
       f"{MORGEN_FENSTER[0]} und {MORGEN_FENSTER[1]} Uhr). 'Netzbezug (W)' kommt "
       f"aus dem Entscheidungslog (negative Einspeisung = Haus bezieht Netz); "
       f"leer = keine Decision-Daten im 15-Min-Fenster vor dem Start.\n")
    ap("| Tag | Start | Start-Regel | Quelle | Netzbezug (W) | Prognose heute (kWh/m²) |")
    ap("|---|---|---|---|---|---|")
    decision_rows = parsed.get("decision_rows") or []
    for z in out["morgen_zyklen"]:
        tag = z["start_ts"].strftime("%Y-%m-%d")
        fc = (parsed["forecast_pro_tag"].get(tag) or {}).get("today")
        fc_s = (f"{fc:.2f}" if fc is not None else "–")
        feedin = _netzbezug_beim_start(z, decision_rows)
        nb_s = f"{max(0.0, -(feedin or 0.0)):.0f}" if feedin is not None else "–"
        ap(f"| {tag} | {z['start_ts'].strftime('%H:%M')} | {z['start_regel']} | "
           f"{z['quelle']} | {nb_s} | {fc_s} |")

    ap("\n## 7. ZU-FRUEH-Ereignisse (Lernsignal)\n")
    ap("> Fundstelle: `ereignisse.csv`, Code `WARN_ZU_FRUEH`.\n")
    for z in out["zu_frueh"]:
        ap(f"- {z['ts'].strftime('%d.%m %H:%M:%S')}: {z['msg'][:130]}")
    if not out["zu_frueh"]:
        ap("- Keine.")

    ap("\n## 8. Warnungen und Fehler (stabile Codes)\n")
    ap("> Fundstelle: `ereignisse.csv`, Spalte `code`. Hier zaehlen NUR "
       "ERR_/WARN_-Codes - Betriebsereignisse (CYCLE_*, FORECAST, WECHSEL) "
       "sind keine Stoerungen und stehen separat darunter.\n")
    codes = sorted(out.get("stat_fehler_codes", Counter()).items(),
                   key=lambda x: -x[1])
    if codes:
        ap("| Code | Anzahl |")
        ap("|---|---|")
        for c, n in codes:
            ap(f"| {c} | {n} |")
    else:
        ap("- Keine Warn-/Fehler-Ereignisse im Zeitraum.")
    betrieb = sorted(out.get("stat_betrieb_codes", Counter()).items(),
                     key=lambda x: -x[1])
    if betrieb:
        ap("\nBetriebsereignisse (keine Fehler): "
           + ", ".join(f"{c}: {n}" for c, n in betrieb))

    if out.get("fehler_phasen"):
        ap("\n### 8a. Groesste Fehler-/Warn-Phasen (Luecke > 10 min = neue Phase)\n")
        for p in out["fehler_phasen"]:
            top = ", ".join(f"{c}×{n}" for c, n in p["codes"].most_common(3))
            ap(f"- {p['von']:%d.%m %H:%M}–{p['bis']:%H:%M}: {p['n']} Ereignisse ({top})")

    ap("\n### 8b. Stale-Daten-Phasen (Entscheidungen auf veralteten PV-Daten)\n")
    gesamt_stale = out.get("stale_gesamt", 0)
    ap(f"- Warnungen 'Solar-Daten veraltet' (waehrend Ausfall alle 5 min): "
       f"**{gesamt_stale}**")
    if out.get("stale_pro_tag"):
        ap("| Tag | Stale-Warnungen |")
        ap("|---|---|")
        for tag, n in sorted(out["stale_pro_tag"].items()):
            ap(f"| {tag} | {n} |")
    else:
        ap("- Keine Stale-Phasen im analysierten Zeitraum.")

    schatten = out.get("schatten") or []
    if schatten:
        ap(f"\n### 8c. Schatten-Ereignisse: AUS-Gewinner verdeckt EIN-Regeln "
           f"({len(schatten)} von {parsed['stats'].get('snapshots', 0)} Bewertungen)\n")
        ap("> Fundstelle: Rohlog 'Regel-Bewertung'-Bloecke; hoechste Prioritaet "
           "mit EIN/AUS gewinnt - eine AUS-Regel verdeckt darunterstehende EIN-Regeln.\n")
        for (gew, verdeckt), n in out["schatten_top"].most_common(8):
            ap(f"- {n}×  **{gew}** (AUS) verdeckt: {', '.join(verdeckt)}")

    ap("\n## 9. Regel-Einschalt-Haeufigkeit (alle Bewertungen)\n")
    ap("> Fundstelle: `entscheidungen_kontext.csv` (je Bewertungs-Block alle "
       "Regeln mit verdict).\n")
    ap("| Regel | EIN | AUS |")
    ap("|---|---|---|")
    for name in sorted(set(out["regel_ein"]) | set(out["regel_aus"]),
                       key=lambda n: -out["regel_ein"][n]):
        ap(f"| {name} | {out['regel_ein'][name]} | {out['regel_aus'][name]} |")

    ap("\n## 10. Laengste blockierte Phasen (Regel will EIN, Kompressor laeuft nicht)\n")
    ap(f"> Fundstelle: Entscheidungslog (entscheidungs_log.jsonl), Felder "
       f"`soll_einschalten`/`kompressor_laeuft`. Dauer pro Zeile gedeckelt auf "
       f"{DT_CAP_STILLSTAND_S:.0f} s (Herzschlag-Intervall), damit eine Log-Luecke "
       f"nicht als Zustandsdauer durchschlaegt.\n")
    for p in out.get("blockiert_phasen") or []:
        ap(f"- {p['von']:%d.%m %H:%M}–{p['bis']:%H:%M}: **{p['min']} min**"
           + (f" - letzter Grund: {p['grund']}" if p.get("grund") else ""))
    if not out.get("blockiert_phasen"):
        ap("- Keine blockierten Phasen gefunden (oder kein Entscheidungslog).")

    ap("\n## 11. Schwellen und Formeln (Auditierbarkeit)\n")
    ap("| Groesse | Wert | Bedeutung |")
    ap("|---|---|---|")
    ap(f"| KURZZYKLUS_MIN | {KURZZYKLUS_MIN:.0f} min | Zyklus darunter = Kurzzyklus |")
    ap(f"| OVERSHOOT_SCHWELLE_C | {OVERSHOOT_SCHWELLE_C} °C | "
       f"max(unten) >= Schwelle = Overshoot-Zyklus |")
    ap("| Steuer-Abschaltgrenze | 48,0 °C | unten >= Grenze -> Regel AUS (Steuerung) |")
    ap(f"| PV_VERPASST_AB_W | {PV_VERPASST_AB_W:.0f} W | Einspeisung in Kuehlphase "
       f"= verschenkte PV-Nutzung |")
    ap(f"| MORGEN_FENSTER | {MORGEN_FENSTER[0]}-{MORGEN_FENSTER[1]} Uhr | "
       f"Fenster fuer Morgen-Netzbezug |")
    ap(f"| DT_CAP_LAEUFT_S | {DT_CAP_LAEUFT_S:.0f} s | Nachlauf-Dauer-Cap je Zeile |")
    ap(f"| DT_CAP_STILLSTAND_S | {DT_CAP_STILLSTAND_S:.0f} s | "
       f"Blockiert-Dauer-Cap je Zeile |")
    ap(f"| NETZKAUF_GRENZE_W | {NETZKAUF_GRENZE_W} W | Quellen-Klassifizierung "
       f"(feedin darunter = Netz, siehe analysis_core.py) |")

    md = "\n".join(l) + "\n"
    with open(os.path.join(outdir, "analyse_bericht.md"), "w", encoding="utf-8") as f:
        f.write(md)
    return md


def _parse_args(argv=None):
    """CLI-Argumente (optional).

    Defaults sind die obigen Konstanten (Arbeitsplatz Windows). Auf dem Pi
    laesst sich damit direkt das echte Log auswerten, z. B.:
        python3 Analyse/log_analyse.py \\
            --log /var/log/wps/heizungssteuerung.log --out logs/analyse_pi
    """
    import argparse

    parser = argparse.ArgumentParser(description="Analyse der WPSteuerung-Logs")
    parser.add_argument("--log", default=LOG_PFAD,
                        help="Pfad zur heizungssteuerung*.log (Default: siehe Kopf)")
    parser.add_argument("--out", default=AUSGABE_DIR,
                        help="Ausgabe-Verzeichnis fuer Bericht + CSVs")
    parser.add_argument("--cycles", default=None,
                        help="Optionale zyklen.csv als primaere Zyklusquelle")
    parser.add_argument("--decisions", default=None,
                        help="Optionale entscheidungs_log.jsonl")
    return parser.parse_args(argv)


def _decision_log_candidate(log_path: str, explicit: str | None = None) -> str | None:
    """Findet den strukturierten Decision-Log neben dem Log bzw. im Projekt."""
    if explicit:
        return explicit if os.path.exists(explicit) else None
    sibling = os.path.join(os.path.dirname(os.path.abspath(log_path)), "entscheidungs_log.jsonl")
    if os.path.exists(sibling):
        return sibling
    project = os.path.join(os.getcwd(), "Steuerung", "entscheidungs_log.jsonl")
    return project if os.path.exists(project) else None


def _write_quality_report(report, outdir):
    """Schreibt den Qualitätsbericht atomar und ohne absolute Pfade."""
    os.makedirs(outdir, exist_ok=True)
    target = os.path.join(outdir, "quality_report.json")
    temp = target + ".tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, target)



def main(argv=None):
    global LOG_PFAD, AUSGABE_DIR

    # Der Bericht enthaelt Umlaute, Grad-Zeichen und Ampel-Symbole. Auf der
    # Windows-Konsole (cp1252) sonst UnicodeEncodeError; errors="replace"
    # garantiert, dass die Analyse nie am Printing scheitert.
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass

    args = _parse_args(argv)
    LOG_PFAD = args.log
    AUSGABE_DIR = args.out

    print(f"Parse {LOG_PFAD} ...")
    # Es wird der GESAMTE Bestand gelesen (aktive Datei + Generationen).
    # Die Existenzpruefung darf sich deshalb nicht auf die aktive Datei
    # besraenken: fehlt sie (heute noch kein Eintrag), liegen die Daten
    # von gestern trotzdem in den Generationen.
    dateien = log_generationen(LOG_PFAD)
    if not dateien:
        print(f"FEHLER: Logdatei nicht gefunden: {LOG_PFAD}")
        print("Hinweis: --log <pfad> angeben (z. B. /var/log/wps/heizungssteuerung.log)")
        return 1
    if len(dateien) > 1:
        print(f"  {len(dateien)} Log-Dateien (aktive + Generationen)")

    parsed = parse_log(LOG_PFAD)
    cycle_path = args.cycles
    if cycle_path is None:
        # Die Zyklen-CSV liegt NICHT neben dem Log (/var/log/wps/), sondern
        # im "csv log"-Ordner der Steuerung - der Sibling-Pfad fand dort
        # nichts und die Analyse fiel auf die Zyklen aus dem Textlog zurueck
        # (Anzeige "6 Zyklen" statt aller 36, 14.12.2026). Kandidaten:
        # Sibling neben dem Log, dann die bekannten Ablageorte.
        kandidaten = [
            os.path.join(os.path.dirname(os.path.abspath(LOG_PFAD)), "zyklen.csv"),
            os.path.join(os.getcwd(), "csv log", "zyklen.csv"),
            os.path.join(os.getcwd(), "Steuerung", "csv log", "zyklen.csv"),
            os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                "Steuerung", "csv log", "zyklen.csv",
            ),
        ]
        cycle_path = next((k for k in kandidaten if os.path.exists(k)), None)
    cycle_rows = parsed["zyklen"]
    cycle_quality = build_cycle_quality(cycle_rows, {"present": bool(cycle_rows), "schema": "parsed_log", "rows": len(cycle_rows)})
    if cycle_path and os.path.exists(cycle_path):
        cycle_rows, cycle_quality = _cycle_csv_as_parsed(cycle_path)
        parsed["zyklen"] = cycle_rows
        parsed["cycle_quality"] = cycle_quality
        parsed["quality"].update({
            "unknown_end_grund": cycle_quality.get("unknown_end_grund", 0),
            "end_grund_quality": cycle_quality.get("end_grund_quality", {}),
            "source_quality": cycle_quality.get("source_quality", {}),
        })

    decision_path = _decision_log_candidate(LOG_PFAD, args.decisions)
    decision_rows, decision_quality = read_jsonl(decision_path) if decision_path else (
        [], {"present": False, "rows": 0, "invalid_rows": 0}
    )
    quality_report = build_quality_report(
        cycle_rows, cycle_quality, decision_rows, decision_quality,
        generated_at=datetime.now(),
    )
    parsed["quality_report"] = quality_report
    parsed["decision_quality"] = decision_quality
    # Fuer die Tages-KPIs "blockierte Starts"/"Nachlauf" (analysiere()).
    parsed["decision_rows"] = decision_rows

    out = analysiere(parsed)
    os.makedirs(AUSGABE_DIR, exist_ok=True)
    export_csve(parsed, out, AUSGABE_DIR)
    _write_quality_report(quality_report, AUSGABE_DIR)
    bericht = erzeuge_bericht(parsed, out, AUSGABE_DIR, parsed["stats"])
    print(bericht)
    print(f"\n-> Fertig: {AUSGABE_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())