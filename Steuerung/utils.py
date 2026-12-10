"""Hilfsfunktionen: Zeitkonvertierung, CSV-Header-Pruefung, Backup.

Stellt to_naive(), check_and_fix_csv_header() und weitere
Utility-Funktionen bereit.

Helfer-Varianten (Prio 3, 12/2026 - bewusst getrennt, NICHT blind
zusammenlegen; gepruefte Semantiken):

- ``parse_csv_zeitstempel`` (hier): CSV-Zeitstempel robust parsen
  (Excel-Seriennummer ODER ISO-Text ODER Zusatzformate, naive lokale Zeit).
  ``api._parse_zeitstempel`` und ``pv_profil._parse_zeitstempel`` delegieren
  bereits hierher (Obermenge) - das ist die einzige konsolidierte Quelle.
- ``_zahl`` existiert in drei Varianten mit unterschiedlicher Semantik:
  ``cycle_logging._zahl`` (nur endliche numerische Messwerte, sonst None;
  Strings werden abgelehnt), ``entscheidungs_log._zahl`` (formatiert als
  g-String fuer den Grundtext, sonst "-") und ``pcl_sicherheit._zahl``
  (Config-Wert als float, sonst 0.0). Eine Vereinheitlichung wuerde das
  CSV-/Log-/Regelverhalten aendern - nur mit eigenen Tests pro Konsument.
- ``_parse_ts``: ``learning_engine._parse_ts`` ist eine Klassenmethode
  (ISO-Text -> naive Zeit, gemischte Offsets), ``log_query._parse_ts``
  extrahiert den Zeitstempel aus einer ganzen Log-Zeile per Regex. Gleicher
  Name, verschiedene Eingaben - getrennt belassen.
- ``_now_for_state``: Wrapper in ``priority_control_logic`` und
  ``safety_logic``, die ``clock.now_for`` als Modulattribut aufloesen.
  Reiner Alias wuerde die Patch-Semantik der Tests brechen (dokumentiert
  in beiden Modulen) - Wrapper bleibt.
- ``check_log_throttle``: Zentrale Implementierung in ``logic_utils``;
  ``solar_stale_alarm.check_log_throttle`` leitet patchbar dorthin weiter.
  Keine Duplikation der Logik.
"""
from datetime import datetime, timedelta
import math
import pytz
import logging

import shutil
import os
from typing import Dict, List, Tuple, Optional


def to_naive(dt: datetime) -> datetime:
    """Zeitzonen-Info entfernen fuer sicheren Vergleich mit naive-datetimes.

    datetime.now() liefert naive-Objekte; aus ISO-Strings oder Fremdbibliotheken
    koennen offset-aware-Objekte kommen. Vergleich/Subtraktion gemischter Typen
    wirft TypeError. Dieses Helferlein normalisiert auf naive.
    """
    return dt.replace(tzinfo=None) if dt.tzinfo is not None else dt


# Erwarteter Header für heizungsdaten.csv (20 Spalten aus main.py)
EXPECTED_CSV_HEADER = [
    "Zeitstempel", "T_Oben", "T_Unten", "T_Mittig", "T_Boiler", "T_Verd", "Kompressor",
    "ACPower", "FeedinPower", "BatPower", "SOC", "PowerDC1", "PowerDC2", "ConsumeEnergy",
    "Einschaltpunkt", "Ausschaltpunkt", "Solarüberschuss", "Urlaubsmodus", "PowerSource",
    "Prognose_Morgen"
]

HEIZUNGSDATEN_CSV = os.path.join("csv log", "heizungsdaten.csv")

def check_and_fix_csv_header(file_path: str, expected_header: List[str] = None) -> bool:
    """
    Prüft, ob der Header der CSV-Datei korrekt ist, und stellt ihn ggf. wieder her.
    Gibt True zurück, wenn eine Korrektur vorgenommen wurde.
    """
    if expected_header is None:
        expected_header = EXPECTED_CSV_HEADER
    if file_path is None:
        file_path = HEIZUNGSDATEN_CSV
    try:
        if not os.path.exists(file_path):
            return False

        with open(file_path, "r", encoding="utf-8") as f:
            first_line = f.readline().strip()
            if not first_line:
                return False
            # Header vergleichen (als Liste)
            current_header = [h.strip() for h in first_line.split(",")]
            
            # Robustheits-Check: Wenn Spaltenanzahl stimmt und erste Spalte "Zeitstempel" ist, 
            # akzeptieren wir es vorerst, um unnötige Backups zu vermeiden.
            if len(current_header) == len(expected_header) and current_header[0] == expected_header[0]:
                return False

            if current_header == expected_header:
                return False  # Header ist exakt gleich

        # Header ist falsch: Backup anlegen und korrigieren
        backup_csv(file_path)
        
        # Memory-Safe: Stream processing with temp file
        temp_file = file_path + ".tmp"
        try:
            with open(file_path, "r", encoding="utf-8") as f_in, \
                 open(temp_file, "w", encoding="utf-8") as f_out:
                
                # Write correct header
                f_out.write(",".join(expected_header) + "\n")
                
                # Skip old header if present in first line
                first_line_content = f_in.readline() # We already read this above, but need to consume it or check again.
                # Actually, strictly speaking we just opened a fresh handle f_in.
                # So the first line read here IS the header (or whatever is first).
                
                # Check if the first line looks like the *old* header or just garbage data
                # If it's a data line (starts with timestamp), keep it. 
                # If it starts with "Zeitstempel", skip it.
                if first_line_content.strip() and not first_line_content.startswith(expected_header[0]):
                     f_out.write(first_line_content)
                
                # Stream the rest
                for line in f_in:
                    if not line.strip():
                        continue
                    # Safety: If another header line appears in middle (concatenated files?), skip it
                    if line.startswith(expected_header[0]):
                        continue
                    f_out.write(line)
            
            # Atomic replace
            shutil.move(temp_file, file_path)
            logging.info(f"CSV-Header in {file_path} wurde korrigiert (Streaming-Modus).")
            return True
            
        except Exception as e:
            logging.error(f"Fehler beim Streaming-Fix: {e}")
            if os.path.exists(temp_file):
                os.remove(temp_file)
            raise e
    except Exception as e:
        logging.error(f"Fehler beim Prüfen/Korrigieren des CSV-Headers: {e}")
        return False

def backup_csv(file_path: str = None, backup_dir: str = "backup") -> str:
    """
    Erstellt ein Backup der CSV-Datei im backup/-Verzeichnis mit Zeitstempel.
    Gibt den Pfad zur Backup-Datei zurück.
    """
    if file_path is None:
        file_path = HEIZUNGSDATEN_CSV
    try:
        if not os.path.exists(backup_dir):
            os.makedirs(backup_dir)
        base = os.path.basename(file_path)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = os.path.join(backup_dir, f"{base}_{timestamp}.bak")
        shutil.copy2(file_path, backup_path)
        logging.info(f"Backup von {file_path} erstellt: {backup_path}")
        return backup_path
    except Exception as e:
        logging.error(f"Fehler beim Backup von {file_path}: {e}")
        return ""

def safe_timedelta(now: datetime, timestamp: datetime, local_tz: pytz.BaseTzInfo, default: timedelta = timedelta()) -> timedelta:
    """
    Berechnet die Zeitdifferenz zwischen zwei Zeitstempeln mit Zeitzonensicherheit.

    Args:
        now: Erster Zeitstempel (meist aktueller Zeitpunkt).
        timestamp: Zweiter Zeitstempel (Vergleichszeitpunkt).
        local_tz: Lokale Zeitzone (z.B. pytz.timezone("Europe/Berlin")).
        default: Standardwert, falls die Berechnung fehlschlägt.

    Returns:
        timedelta: Die berechnete Zeitdifferenz oder der default-Wert bei Fehlern.
    """
    try:
        if now.tzinfo is None:
            now = local_tz.localize(now)
        if timestamp.tzinfo is None:
            timestamp = local_tz.localize(timestamp)
        return now - timestamp
    except Exception as e:
        logging.error(f"Fehler bei safe_timedelta: {e}")
        return default


def safe_float(value: object, default: float = 0.0, field_name: str = "unknown") -> float:
    """
    Safely convert value to float with comprehensive validation.
    
    Args:
        value: Value to convert (int, float, str, None)
        default: Fallback value if conversion fails
        field_name: Field name for logging
    
    Returns:
        float: Converted value or default
    """
    try:
        if value is None:
            logging.warning(f"API: {field_name} is None, using {default}")
            return default

        if isinstance(value, bool):
            logging.error(
                f"API: {field_name} unexpected type bool, using {default}"
            )
            return default

        if isinstance(value, (int, float)):
            number = float(value)
        elif isinstance(value, str):
            value = value.strip()
            if not value or value.lower() in ['n/a', 'null', 'none', 'error', '-']:
                logging.warning(f"API: {field_name}='{value}' invalid, using {default}")
                return default
            number = float(value)
        else:
            logging.error(
                f"API: {field_name} unexpected type {type(value).__name__}, using {default}"
            )
            return default

        if not math.isfinite(number):
            raise ValueError("value is not finite")
        return number
    except (ValueError, TypeError, OverflowError) as exc:
        logging.error(f"API: Cannot convert {field_name}='{value}': {exc}, using {default}")
        return default


# ── CSV-Monatsrotation ────────────────────────────────────────────────

def parse_csv_zeitstempel(raw: object) -> Optional[datetime]:
    """CSV-Zeitstempel robust parsen: ISO-Text ODER Excel-Seriennummer.

    Zentrale Implementierung (Konsolidierung 12/2026): frueher existierten
    zwei Varianten - ``api._parse_zeitstempel`` (Excel + ISO + 3 Formate)
    und ``pv_profil._parse_zeitstempel`` (nur ISO). Beide liefern naive
    lokale Zeit; die API-Variante ist die Obermenge, deshalb ist sie jetzt
    die eine Quelle. Die heizungsdaten.csv enthaelt historisch beide
    Varianten (Excel-Export), deshalb zuerst der numerische Versuch
    (Tage seit 1899-12-30).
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
        return to_naive(dt)
    except (ValueError, TypeError):
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _parse_zeitstempel_aus_csv_zeile(zeile: str, delimiter: str = ",") -> Optional[datetime]:
    """Erste Spalte einer Datenzeile als datetime parsen (oder None)."""
    try:
        erste = zeile.split(delimiter, 1)[0].strip().lstrip("\ufeff")
        return datetime.strptime(erste, "%Y-%m-%d %H:%M:%S")
    except (ValueError, IndexError, AttributeError):
        return None


def _letzter_csv_zeitstempel(csv_path: str, delimiter: str = ",") -> Optional[datetime]:
    """Letzten parsebaren Zeitstempel lesen (nur ~4KB vom Dateiende)."""
    groesse = os.path.getsize(csv_path)
    with open(csv_path, "rb") as f:
        f.seek(max(0, groesse - 4096))
        tail = f.read().decode("utf-8", errors="replace")
    zeilen = [z for z in tail.split("\n") if z.strip()]
    if groesse > 4096 and len(zeilen) > 1:
        zeilen = zeilen[1:]  # evtl. angeschnittene erste Zeile verwerfen
    for zeile in reversed(zeilen):
        ts = _parse_zeitstempel_aus_csv_zeile(zeile, delimiter)
        if ts:
            return ts
    return None


def rotiere_csv_monatlich(csv_path: Optional[str] = None, heute: Optional[datetime] = None, delimiter: str = ",") -> Optional[str]:
    """Archiviert heizungsdaten.csv nach Monatswechsel (Schutz gegen Endwachstum).

    Stammt der letzte Eintrag aus einem frueheren Monat als 'heute', wird die
    Datei zu heizungsdaten_YYYY-MM.csv umbenannt (os.replace = atomar). Die
    neue Datei legt der naechste Schreibvorgang in main.log_system_state
    automatisch inklusive Header an.

    Args:
        csv_path: Pfad zur CSV (Default: HEIZUNGSDATEN_CSV).
        heute: Referenzzeitpunkt, fuer Tests injizierbar (Default: jetzt).
        delimiter: Trennzeichen der ersten Datumsspalte (Default: Komma).

    Returns:
        Archiv-Pfad bei Rotation, sonst None.
    """
    if csv_path is None:
        csv_path = HEIZUNGSDATEN_CSV
    if heute is None:
        heute = datetime.now()
    try:
        if not os.path.exists(csv_path):
            return None
        letzter = _letzter_csv_zeitstempel(csv_path, delimiter)
        if letzter is None:
            return None
        if (letzter.year, letzter.month) == (heute.year, heute.month):
            return None

        verzeichnis = os.path.dirname(csv_path)
        basis = os.path.splitext(os.path.basename(csv_path))[0]
        archiv_pfad = os.path.join(verzeichnis, f"{basis}_{letzter.strftime('%Y-%m')}.csv")
        if os.path.exists(archiv_pfad):
            # Archiv existiert bereits -> eindeutigen Namen verwenden
            archiv_pfad = os.path.join(
                verzeichnis,
                f"{basis}_{letzter.strftime('%Y-%m')}_{datetime.now().strftime('%H%M%S')}.csv",
            )
        os.replace(csv_path, archiv_pfad)
        logging.info(f"CSV-Monatsrotation: {csv_path} -> {archiv_pfad}")
        # Alte Monatsarchive wegraeumen. Ohne das waechst der Bestand auf der
        # SD-Karte unbegrenzt: ~17 MB je Monat, ~200 MB je Jahr.
        # Wichtig: die Referenzzeit durchreichen. Sonst wuerde die
        # Aufraeumung immer gegen die echte Uhrzeit messen - bei einer
        # Rotation mit einem anderen Datum (Tests, Nachholen) wuerde sie
        # viel zu aggressiv loeschen.
        raeume_csv_archiv_auf(verzeichnis, basis, heute=heute)
        return archiv_pfad
    except Exception as e:
        logging.error(f"Fehler bei CSV-Monatsrotation ({csv_path}): {e}")
        return None


# Monatsarchive, die aelter als diese Anzahl Monate sind, werden geloescht.
# 24 Monate = zwei Jahre - das deckt die Saison- und Wettervergleiche ab, fuer
# die die Historie da ist (siehe Kommentar in entscheidungs_log.py).
CSV_ARCHIV_MAX_MONATE = int(os.environ.get("WPS_CSV_ARCHIV_MAX_MONATE", "24"))


def monatsarchive(verzeichnis: str, basis: str) -> Dict[str, List[str]]:
    """Monatsarchive als {YYYY-MM: [Pfade, aeltester -> neuester]}.

    BUGFIX (23.10.2026): Auf die Frage "ist das ein Monatsarchiv?" gab es
    drei verschiedene Antworten:

      * `rotiere_csv_monatlich` erzeugt "<basis>_YYYY-MM.csv" und bei einer
        Kollision "<basis>_YYYY-MM_HHMMSS.csv",
      * `raeume_csv_archiv_auf` akzeptierte nur Namen der Laenge 7,
      * die Auswertungen (`_berechne_hist_wh_qm`) parsten "%Y-%m".

    Folge: Eine doppelt rotierte Datei (Kollisionsname) war fuer JEDE
    Auswertung unsichtbar UND wurde nie aufgeraeumt - sie wuchs als Waise
    auf der SD-Karte, und der Vormonat fehlte still in den Auswertungen.

    Hier steht die Definition an EINER Stelle: "<basis>_YYYY-MM.csv" und
    "<basis>_YYYY-MM_HHMMSS.csv". Alles andere - etwa eine Altdatei
    "<basis>_alt.csv" - wird ignoriert. Gueltige Monate nur 01-12.
    """
    if not verzeichnis or not os.path.isdir(verzeichnis):
        return {}
    praefix = basis + "_"
    try:
        dateien = os.listdir(verzeichnis)
    except OSError:
        return {}
    gefunden: Dict[str, List[Tuple[str, str]]] = {}
    for datei in dateien:
        if not datei.startswith(praefix) or not datei.endswith(".csv"):
            continue
        rest = datei[len(praefix):-4]
        monat = rest[:7]
        if len(monat) != 7 or monat[4] != "-":
            continue
        try:
            datetime.strptime(monat, "%Y-%m")
        except ValueError:
            continue
        # Kollisionssuffix "_HHMMSS" (aus rotiere_csv_monatlich) oder leer.
        suffix = rest[7:]
        if suffix and not (suffix.startswith("_") and suffix[1:].isdigit()):
            continue
        gefunden.setdefault(monat, []).append((suffix, os.path.join(verzeichnis, datei)))
    # Innerhalb eines Monats chronologisch: "" < "_143000" -> die
    # Kollisionsdatei steht hinten und gilt damit als die neueste.
    return {
        monat: [pfad for _suffix, pfad in sorted(eintraege)]
        for monat, eintraege in gefunden.items()
    }


def raeume_csv_archiv_auf(
    verzeichnis: str, basis: str, max_monate: int = None, heute: datetime = None
) -> List[str]:
    """Loescht Monatsarchive, die aelter als `max_monate` Monate sind.

    Betroffen sind nur Dateien im Muster "<basis>_YYYY-MM.csv" - die aktive
    CSV und alles andere bleiben unangetastet. Es wird NICHTS geloescht,
    wenn max_monate <= 0 ist (ausschalten).

    Rueckgabe: Liste der geloeschten Pfade.
    """
    if max_monate is None:
        max_monate = CSV_ARCHIV_MAX_MONATE
    if max_monate is None or max_monate <= 0:
        return []
    if heute is None:
        heute = datetime.now()
    # BEFUND 01.11.2026: Das Zyklus-Logging reicht `now` aus dem Hauptloop
    # herein - und das ist ZEITZONEN-BEWUSST. `datetime.strptime(monat,
    # "%Y-%m")` liefert dagegen ein naives Datum; der Vergleich warf
    # "can't compare offset-naive and offset-aware datetimes". Folge: Beim
    # Monatswechsel (01.11.2026, 10:00:18) fiel das Aufraeumen mit einem
    # ERROR aus, alte Monatsarchive blieben liegen.
    if heute.tzinfo is not None:
        heute = heute.replace(tzinfo=None)
    if not verzeichnis or not os.path.isdir(verzeichnis):
        return []

    grenze = heute - timedelta(days=int(max_monate) * 31)
    geloescht: List[str] = []
    try:
        # BUGFIX (23.10.2026): Was ein Monatsarchiv ist, entscheidet jetzt
        # `monatsarchive()` - dieselbe Definition wie beim Rotieren und in
        # den Auswertungen. Vorher wurde hier nur die Laenge 7 akzeptiert;
        # eine Kollisionsdatei ("..._YYYY-MM_HHMMSS.csv") blieb damit fuer
        # immer auf der SD-Karte liegen.
        for monat, pfade in monatsarchive(verzeichnis, basis).items():
            try:
                zeitpunkt = datetime.strptime(monat, "%Y-%m")
            except ValueError:
                continue
            if zeitpunkt >= grenze:
                continue
            for pfad in pfade:
                try:
                    os.remove(pfad)
                    geloescht.append(pfad)
                    logging.info(f"Altes CSV-Archiv entfernt: {pfad}")
                except OSError as e:
                    logging.debug(f"CSV-Archiv nicht loeschbar: {pfad}: {e}")
    except Exception as e:
        logging.error(f"Fehler beim Aufraeumen der CSV-Archive: {e}")
    return geloescht


def relevante_csv_dateien(csv_path: str = None, jetzt: datetime = None) -> List[str]:
    """Aktuelle CSV + Archiv des Vormonats (falls vorhanden), chronologisch.

    Damit Charts auch kurz nach einem Monatswechsel die letzten Stunden des
    Vormonats anzeigen koennen, ohne je die komplette Historie zu laden.
    """
    if csv_path is None:
        csv_path = HEIZUNGSDATEN_CSV
    if jetzt is None:
        jetzt = datetime.now()
    dateien: List[str] = []
    vormonat = (jetzt.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    verzeichnis = os.path.dirname(csv_path)
    basis = os.path.splitext(os.path.basename(csv_path))[0]
    # BUGFIX (23.10.2026): ueber monatsarchive() - damit wird auch eine
    # Kollisionsdatei ("..._YYYY-MM_HHMMSS.csv") des Vormonats gefunden.
    # Vorher fehlte der Vormonat in den Charts, wenn er doppelt rotiert war.
    pfade = monatsarchive(verzeichnis, basis).get(vormonat) or []
    if pfade:
        dateien.append(pfade[-1])
    if os.path.exists(csv_path):
        dateien.append(csv_path)
    return dateien
