# -*- coding: utf-8 -*-
"""Gemeinsame, schema-bewusste Hilfen fuer die WP-Steuerungsanalyse."""
from __future__ import annotations

import csv
import json
import math
import os
import subprocess
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

LOCAL_TZ = ZoneInfo("Europe/Berlin")
_EXCEL_EPOCH = datetime(1899, 12, 30)


def _lade_steuerung_konstanten() -> dict[str, float]:
    """Laedt die Schwellen aus Steuerung/constants.py ohne harte Abhaengigkeit.

    Die Analyse-Werkzeuge sind bewusst standalone aufrufbar (kein sys.path-
    Eingriff, keine Import-Kette durch die ganze Steuerung). Fuer die
    Stromquellen-Schwelle wird die Datei deshalb direkt per Pfad geladen -
    sonst stand die Magic Number "-50" hier DUPLIZIERT und driftete bei jeder
    Aenderung der Schwelle gegen die KPI-Anzeige der Steuerung.
    """
    fallback = {"NETZKAUF_GRENZE_W": -50.0}
    kandidaten = [
        Path(__file__).resolve().parents[1] / "Steuerung" / "constants.py",
        Path(__file__).resolve().parent / "constants.py",
    ]
    for pfad in kandidaten:
        if not pfad.is_file():
            continue
        try:
            import importlib.util

            spec = importlib.util.spec_from_file_location("_wp_steuerung_constants", pfad)
            if spec is None or spec.loader is None:
                continue
            modul = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(modul)
            return {k: getattr(modul, k) for k in fallback if hasattr(modul, k)}
        except Exception:  # pragma: no cover - Analyse darf nie daran scheitern
            continue
    return fallback


_KONSTANTEN = _lade_steuerung_konstanten()
NETZKAUF_GRENZE_W: float = _KONSTANTEN["NETZKAUF_GRENZE_W"]
CURRENT_CYCLE_FIELDS = (
    "start", "ende", "dauer_min", "quelle", "source_at_start", "start_regel", "end_grund",
    "reason_code", "start_unten", "start_mittig", "start_oben", "max_unten", "max_mittig", "max_oben",
    "ueberschreitung_k", "start_verd",
)
LEGACY_CYCLE_FIELDS = (
    "start", "ende", "dauer_min", "quelle", "start_regel", "end_grund", "start_unten",
    "max_unten", "ueberschreitung_k", "start_verd",
)
PRE_REASON_CYCLE_FIELDS = tuple(
    field for field in CURRENT_CYCLE_FIELDS if field != "reason_code"
)
KNOWN_END_CODES = {
    "boiler_max", "regel_aus", "keine_regel", "mindestlaufzeit", "mindestpause",
    "uebertemperatur", "sensorfehler", "druckfehler", "hardwarefehler",
    "kompressor_verifizierung", "verifizierung_fehler", "legionellen_timeout",
    "dienst_neustart", "api_manuell", "boiler_bereits_warm",
    "regelungsfehler", "nachtsperre", "warte_quelle", "verdampfer",
    "daten_stale", "sonstige_sperre",
    "schichtung", "schichtungsdeckel", "overshoot_vorhersage",
    "komfortverletzung", "start_vorhersage",
    "unknown", "unbekannt",
}

#: reason_codes, die der ENTSCHEIDUNGSLOG fuer die HANDLUNG schreibt.
#:
#: BEFUND 31.10.2026: `build_quality_report` prueft die Codes der
#: Entscheidungen gegen `KNOWN_END_CODES` (Zyklus-Endgruende). "start" und
#: "stop" stehen dort nicht - im Bericht galten deshalb 1170 von 1502 Zeilen
#: als "nicht zugeordnete reason_codes" und die Analyse war dauerhaft
#: "degraded". Die Handlungscodes werden hier getrennt gefuehrt.
KNOWN_DECISION_CODES = {
    # Handlung des Zyklus
    "start", "stop",
    # Warten auf Quelle / Datenlage (set_reason_code in priority_control.py)
    "waiting_source", "warte_quelle", "pv_unterbrechung", "data_stale",
    "planned_future", "planned_day_missed", "nachtsperre",
    # Blocking-Codes, die als reason_code im Log landen koennen
    "mindestlaufzeit", "mindestpause", "boiler_bereits_warm",
}

#: Erste Log-Version, die `reason_code` schreibt. Zeilen davor sind
#: Altbestand; ein fehlender Code ist dort kein Datenfehler der Steuerung.
SCHEMA_MIT_REASON_CODE = 2

#: Gewinner-Name des Leerlaufs (`entscheidungs_log.IDLE_GEWINNER`).
#:
#: BEFUND 31.10.2026: 257 von 1631 Entscheidungen galten als "ohne
#: reason_code". Es sind ausschliesslich Idle-Zeilen ("keine Regel fordert
#: Heizbetrieb") - dort gibt es keine Gewinner-Regel und folglich auch keinen
#: Handlungscode. Das ist Normalzustand, kein Datenfehler.
IDLE_GEWINNER = "idle"


def get_git_revision() -> str:
    """Ermittelt die Code-Revision robust für den Qualitätsbericht.

    Eine explizite Umgebungsvariable hat Vorrang. Ohne sie wird die Revision
    ohne Shell über ``git rev-parse`` aus dem Repository ermittelt. Fehlende
    Git-Installation, kein Repository oder ein Timeout liefern ``unknown``.
    """
    configured = str(os.environ.get("WPS_GIT_REVISION", "")).strip()
    if configured:
        return configured[:40]
    try:
        repository = Path(__file__).resolve().parent.parent
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(repository),
            capture_output=True,
            text=True,
            check=False,
            timeout=2,
        )
        revision = str(result.stdout or "").strip().splitlines()[0].strip()
        if result.returncode == 0 and revision:
            return revision[:40]
    except (OSError, subprocess.SubprocessError, IndexError):
        pass
    return "unknown"


def parse_timestamp(value: Any) -> datetime | None:
    """Parst ISO/Log/Excel-Zeitstempel und normalisiert auf lokale naive Zeit.

    UTC/Offset-Zeiten werden nach Europe/Berlin umgerechnet; naive Werte
    werden als bereits lokale Betriebszeit interpretiert. Excel-Serienwerte
    werden nur bei plausiblen Tageswerten erkannt.
    """
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(LOCAL_TZ).replace(tzinfo=None)
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if 20000 <= number <= 80000:
            return (_EXCEL_EPOCH + timedelta(days=number)).replace(tzinfo=None)
        return None
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S %z")
        return parsed.astimezone(LOCAL_TZ).replace(tzinfo=None)
    except (TypeError, ValueError, OverflowError):
        pass
    try:
        parsed = datetime.fromisoformat(text.replace(" ", "T"))
        if parsed.tzinfo is not None:
            return parsed.astimezone(LOCAL_TZ).replace(tzinfo=None)
        return parsed
    except (TypeError, ValueError, OverflowError):
        pass
    try:
        number = float(text.replace(",", "."))
        if 20000 <= number <= 80000:
            return (_EXCEL_EPOCH + timedelta(days=number)).replace(tzinfo=None)
    except (TypeError, ValueError, OverflowError):
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M:%S"):
        try:
            return datetime.strptime(text[:19], fmt)
        except ValueError:
            continue
    return None


def finite_number(value: Any) -> float | None:
    try:
        number = float(str(value).replace(",", ".").strip())
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def classify_source(row: dict[str, Any]) -> tuple[str, str]:
    """(source, quality): direkte Startquelle vor Feed-in-Heuristik."""
    diagnostics = row.get("diagnostics")
    candidates = [
        row.get("source_at_start"),
        diagnostics.get("source_at_start") if isinstance(diagnostics, dict) else None,
        row.get("source_current"),
        diagnostics.get("source_current") if isinstance(diagnostics, dict) else None,
        row.get("effective_source"),
        diagnostics.get("effective_source") if isinstance(diagnostics, dict) else None,
    ]
    for value in candidates:
        value = str(value or "").strip().lower()
        if value in {"pv", "solar", "batterie", "battery", "netz", "grid", "unknown", "unbekannt"}:
            return ("unbekannt" if value in {"unknown", "unbekannt"} else value, "direct")
    for key in ("quelle", "PowerSource", "power_source"):
        value = str(row.get(key) or "").strip().lower()
        if value:
            aliases = {"solar": "pv", "battery": "batterie", "grid": "netz"}
            return aliases.get(value, value), "recorded"
    start_rule = str(row.get("start_regel") or "").strip().lower()
    if start_rule:
        if start_rule in {"adaptivepv", "einspeisung", "pv_mitte", "pv_unten"}:
            return "pv", "inferred_rule"
        if start_rule == "batterie":
            return "batterie", "inferred_rule"
        if start_rule in {"abweichung", "calcstart", "komfort", "notfallschutz", "legionellen", "wochenende", "mindesttemp"}:
            return "netz", "inferred_rule"
    # Achtung: kein `or`-Fallback - 0.0 ist ein realer Messwert (PV liefert
    # nichts), wird von `or` aber als falsy behandelt und faelschlich als
    # "fehlend" verworfen. Deshalb erst auf None/"" pruefen.
    roh_feedin = row.get("feedin_w")
    if roh_feedin is None or roh_feedin == "":
        roh_feedin = row.get("feedin_watt")
    feedin = finite_number(roh_feedin)
    if feedin is not None:
        # Schwelle kommt aus Steuerung/constants.py (siehe _lade_steuerung_konstanten)
        return ("pv" if feedin >= NETZKAUF_GRENZE_W else "netz"), "inferred_feedin"
    return "unbekannt", "missing"


def classify_end_reason(row: dict[str, Any]) -> tuple[str, str]:
    """(end_grund, quality); legacy-text wird nur als Fallback klassifiziert.

    BEFUND 31.10.2026: Stand im `reason_code` nur "unbekannt", wurde ein
    vorhandener `end_grund`-Text ignoriert - im Bericht erschienen 34 Zyklen
    als Endgrund "unbekannt", obwohl die CSV den echten Grund enthielt.
    Jetzt gilt: ein aussagekraeftiger Text gewinnt gegen ein leeres
    "unbekannt"; erst wenn beides fehlt, ist der Endgrund wirklich unbekannt.
    """
    raw = str(row.get("reason_code") or row.get("end_grund_code") or "").strip().lower()
    text = str(row.get("end_grund") or "").strip().lower()
    if raw and raw not in {"unbekannt", "unknown"}:
        return raw, ("direct" if raw in KNOWN_END_CODES else "direct_unmapped")
    if not text or text in {"unbekannt", "unknown", "?"}:
        return "unbekannt", "missing"
    if text in KNOWN_END_CODES:
        return text, "direct"
    if text.startswith("regel:"):
        return "regel_aus", "legacy_text"
    return text, "legacy_text"

def _ist_idle_zeile(row: dict[str, Any]) -> bool:
    """True fuer Leerlauf-Zeilen ('keine Regel fordert Heizbetrieb').

    Sie haben bewusst keinen `reason_code` - es gibt keine Gewinner-Regel.
    """
    gewinner = str(row.get("gewinner") or "").strip().lower()
    return gewinner == IDLE_GEWINNER


def _ohne_reason_code_schema(row: dict[str, Any]) -> bool:
    """True, wenn die Zeile aus einer Log-Version VOR `reason_code` stammt.

    Nur dann ist ein fehlender Code Altbestand und kein Datenfehler. Fehlt die
    Schema-Angabe ganz (sehr alte Dateien), bleibt es konservativ bei
    "missing" - lieber ein Hinweis zu viel als eine stille Luecke.
    """
    schema = row.get("schema")
    if isinstance(schema, bool) or not isinstance(schema, (int, float)):
        try:
            schema = int(str(schema))
        except (TypeError, ValueError):
            return False
    return float(schema) < SCHEMA_MIT_REASON_CODE


def read_cycles(path: str | Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Liest eine oder mehrere Zyklus-CSVs und kennzeichnet ihr Schema."""
    requested = Path(path)
    if not requested.exists():
        return [], {"present": False, "schema": "missing", "rows": 0, "invalid_rows": 0}
    files = [requested]
    if requested.is_dir():
        files = [p for p in iter_chronological_files(requested) if p.stem.startswith("zyklen")]
    elif requested.suffix.lower() == ".csv":
        files = iter_chronological_files(requested)
    all_rows = []
    schemas = []
    all_fields = []
    for file_path in files:
        try:
            with file_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as handle:
                reader = csv.DictReader(handle, delimiter=";")
                fields = tuple(reader.fieldnames or ())
                rows = list(reader)
        except OSError:
            continue
        if fields == CURRENT_CYCLE_FIELDS:
            schema = "current_v2"
        elif fields == PRE_REASON_CYCLE_FIELDS:
            schema = "current_v1_legacy_reason"
        elif fields == LEGACY_CYCLE_FIELDS:
            schema = "legacy_v1"
        elif {"start", "ende"}.issubset(fields):
            schema = "legacy_unknown"
        else:
            schema = "invalid"
        schemas.append(schema)
        all_fields = list(fields)
        for row in rows:
            row["_source_file"] = file_path.name
        all_rows.extend(rows)
    schema = schemas[0] if len(set(schemas)) == 1 else ("mixed" if schemas else "invalid")
    quality = {
        "present": bool(all_rows or files), "schema": schema,
        "fields": all_fields, "rows": len(all_rows), "files": [p.name for p in files],
        "invalid_rows": sum(1 for row in all_rows if parse_timestamp(row.get("start")) is None),
        "invalid_timestamps": sum(
            1 for row in all_rows
            if parse_timestamp(row.get("start")) is None or parse_timestamp(row.get("ende")) is None
        ),
        "missing_source_at_start": sum(1 for row in all_rows if not row.get("source_at_start")),
        "unknown_end_grund": 0,
        "unknown_reason_codes": 0,
    }
    _add_timestamp_quality(quality, all_rows, ("start",))
    for row in all_rows:
        reason, reason_quality = classify_end_reason(row)
        row["_end_grund_normalisiert"] = reason
        row["_end_grund_quality"] = reason_quality
        if reason_quality == "missing":
            quality["unknown_end_grund"] += 1
        if reason_quality == "direct_unmapped":
            quality["unknown_reason_codes"] += 1
        source, source_quality = classify_source(row)
        row["_source_normalisiert"] = source
        row["_source_quality"] = source_quality
    return all_rows, quality

def _add_timestamp_quality(quality: dict[str, Any], rows: list[dict[str, Any]], fields: tuple[str, ...]) -> None:
    """Ergänzt Zeitqualität für Reihenfolge, Duplikate und Rückwärtszeiten."""
    parsed_rows = []
    for row in rows:
        values = [parse_timestamp(row.get(field)) for field in fields]
        if all(value is not None for value in values):
            parsed_rows.append(values[0])
    backwards = duplicates = 0
    previous = None
    for current in parsed_rows:
        if previous is not None:
            if current < previous:
                backwards += 1
            elif current == previous:
                duplicates += 1
        previous = current
    quality.update({
        "valid_timestamps": len(parsed_rows),
        "duplicate_timestamps": duplicates,
        "backwards_timestamps": backwards,
    })


def heating_intervals(times: list[datetime], short_gap_s: float = 120, gap_s: float = 900) -> dict[str, Any]:
    """Klassifiziert Zeitabstaende, ohne grosse Lücken als Messintervall zu zählen."""
    deltas = []
    for previous, current in zip(times, times[1:]):
        seconds = (current - previous).total_seconds()
        if seconds >= 0:
            deltas.append(seconds)
    if not deltas:
        return {"count": 0, "median_s": 0, "gaps_120_900": 0, "gaps_gt_900": 0, "max_s": 0}
    ordered = sorted(deltas)
    return {
        "count": len(deltas), "median_s": ordered[len(ordered) // 2],
        "gaps_120_900": sum(short_gap_s < x < gap_s for x in deltas),
        "gaps_gt_900": sum(x >= gap_s for x in deltas), "max_s": max(deltas),
    }


def energy_wh(samples: list[tuple[datetime, Any]], max_interval_s: float = 120.0) -> float:
    """Zeitbasiert integriert; Lücken werden nicht als Leistung gewertet."""
    total = 0.0
    for (previous, value), (current, _next_value) in zip(samples, samples[1:]):
        seconds = (current - previous).total_seconds()
        if 0 < seconds <= max_interval_s:
            watts = finite_number(value)
            if watts is not None:
                total += watts * seconds / 3600.0
    return total


def build_cycle_quality(cycles: list[dict[str, Any]], quality: dict[str, Any]) -> dict[str, Any]:
    durations = [finite_number(row.get("dauer_min")) for row in cycles]
    durations = [value for value in durations if value is not None]
    result = dict(quality)
    result.update({
        "duration_count": len(durations),
        "duration_under_5_min": sum(value < 5 for value in durations),
        "duration_under_10_min": sum(value < 10 for value in durations),
        "duration_under_20_min": sum(value < 20 for value in durations),
        "end_grund_quality": dict(Counter(
            row.get("_end_grund_quality", row.get("end_grund_quality", "unknown"))
            for row in cycles
        )),
        "source_quality": dict(Counter(
            row.get("_source_quality", row.get("source_quality", "missing"))
            for row in cycles
        )),
        "unknown_reason_codes": sum(
            row.get("_end_grund_quality") == "direct_unmapped" for row in cycles
        ),
    })
    return result


def _monats_suffix(stem: str) -> tuple[str, str] | None:
    """Monats-Suffix einer Archivdatei parsen: "2026-11" (+ optional
    "_HHMMSS" Kollisions-Suffix wie in utils.monatsarchive).

    Hinweis (Korrektur 14.12.2026): Die alte Pruefung per
    rsplit('_', 1)[-1] war fuer "zyklen_2026-11" korrekt ("2026-11") -
    die Archiv-Erkennung war in Ordnung. Diese Funktion macht den
    Kandidaten zusaetzlich robust gegen Kollisions-Suffixe
    ("zyklen_2026-11_143000.csv") und den Ordner-Modus, in dem die
    aktive Datei ohne Monats-Suffix selbst als Basis mitzaehlt."""
    if len(stem) < 7:
        return None
    monat = stem[-7:]
    if monat[4] != "-":
        return None
    try:
        datetime.strptime(monat, "%Y-%m")
    except ValueError:
        return None
    praefix = stem[:-7]
    # Optionaler Kollisions-Suffix "_HHMMSS" vor dem Monat bzw. danach:
    # Basis "..._2026-11_143000" -> Monat ist nicht mehr die letzten 7.
    # Darum zusaetzlich den Block vor einem "_<Ziffern>"-Suffix pruefen.
    if len(praefix) >= 1 and praefix[-1] == "_":
        praefix = praefix[:-1]
    return (monat, praefix)


def iter_chronological_files(path: str | Path) -> list[Path]:
    """Liefert eine CSV und relevante Monatsarchive in zeitlicher Reihenfolge."""
    basis = Path(path)
    files = []
    if basis.is_dir():
        candidates = list(basis.glob("*.csv"))
    else:
        candidates = [basis]
        if basis.parent.exists():
            candidates.extend(basis.parent.glob(f"{basis.stem}_*.csv"))
    for candidate in sorted(set(candidates)):
        if not candidate.is_file():
            continue
        if candidate == basis:
            files.append(candidate)
            continue
        geparst = _monats_suffix(candidate.stem)
        if geparst is None:
            # Im Ordner-Modus ist die aktive Datei (z. B. "zyklen.csv"
            # ohne Monats-Suffix) die Basis - sie gehoert dazu.
            if basis.is_dir() and candidate.stem == "zyklen":
                files.append(candidate)
            continue
        monat, praefix = geparst
        # Nur Archive zur Basis ("zyklen_2026-11" gehoert zu "zyklen").
        # Im Ordner-Modus ist basis das Verzeichnis - dann zaehlt der
        # Dateiname selbst. Der Praefix muss zum Dateistamm passen oder
        # (Ordner-Modus) ueberhaupt nur Dateien mit Monats-Suffix gelten.
        if basis.is_dir():
            if not praefix:
                continue
        elif praefix and not candidate.stem.startswith(basis.stem):
            continue
        files.append(candidate)

    def _schluessel(item: Path) -> tuple[int, str]:
        if item == basis:
            return (1, "")
        geparst = _monats_suffix(item.stem)
        return (0, geparst[0] if geparst else item.stem)

    return sorted(set(files), key=_schluessel)


def read_jsonl(path: str | Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Liest JSONL robust und zählt syntaktisch sowie zeitlich ungültige Einträge."""
    path = Path(path)
    if not path.exists():
        return [], {"present": False, "rows": 0, "invalid_rows": 0}
    rows = []
    invalid = 0
    invalid_times = 0
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                invalid += 1
                continue
            if not isinstance(row, dict):
                invalid += 1
                continue
            if parse_timestamp(row.get("ts")) is None:
                invalid_times += 1
            rows.append(row)
    quality = {
        "present": True, "rows": len(rows), "invalid_rows": invalid,
        "invalid_timestamps": invalid_times,
    }
    _add_timestamp_quality(quality, rows, ("ts",))
    return rows, quality


def build_quality_report(
    cycle_rows: list[dict[str, Any]],
    cycle_quality: dict[str, Any],
    decision_rows: Iterable[dict[str, Any]],
    decision_quality: dict[str, Any],
    *,
    generated_at: datetime | None = None,
) -> dict[str, Any]:
    """Baut einen stabilen, JSON-serialisierbaren Qualitätsvertrag."""
    scenarios = Counter()
    end_codes = Counter()
    sources = Counter()
    for cycle in cycle_rows:
        source = str(cycle.get("_source_normalisiert") or cycle.get("source_at_start") or "unbekannt")
        sources[source] += 1
        reason = str(cycle.get("_end_grund_normalisiert") or "unbekannt")
        end_codes[reason] += 1
        rule = str(cycle.get("start_regel") or "unbekannt").strip()
        if source == "pv":
            scenarios["pv"] += 1
        elif source == "batterie":
            scenarios["batterie"] += 1
        elif source == "netz":
            scenarios["netz"] += 1
        if "legionellen" in rule.lower():
            scenarios["legionellen"] += 1
        if reason in {"boiler_max", "uebertemperatur"}:
            scenarios["boiler_schutz"] += 1
        if reason in {"sensorfehler", "druckfehler", "hardwarefehler", "verifizierung_fehler"}:
            scenarios["sensor_druck_hardware"] += 1
        if reason == "dienst_neustart":
            scenarios["dienst_neustart"] += 1
    decision_list = list(decision_rows)
    decision_source_quality = Counter()
    decision_reason_quality = Counter()
    decision_unknown_codes = 0
    decision_missing_codes = 0
    decision_legacy_missing = 0
    decision_idle = 0
    for decision in decision_list:
        diagnostics = decision.get("diagnostics") if isinstance(decision.get("diagnostics"), dict) else {}
        reason = str(
            decision.get("reason_code")
            or diagnostics.get("reason_code")
            or decision.get("blocking_code")
            or diagnostics.get("blocking_code")
            or "unbekannt"
        ).strip().lower()
        if reason in {"unbekannt", "unknown"}:
            # BEFUND 31.10.2026: Leerlauf-Zeilen ("keine Regel fordert
            # Heizbetrieb") haben bewusst keinen Code; Zeilen aus der Zeit
            # VOR `reason_code` (Schema < 2) sind Altbestand. Nur der Rest
            # ist eine echte Luecke - sonst waere "degraded" dauerhaft.
            if _ist_idle_zeile(decision):
                decision_idle += 1
                decision_reason_quality["idle"] += 1
            elif _ohne_reason_code_schema(decision):
                decision_legacy_missing += 1
                decision_reason_quality["legacy"] += 1
            else:
                decision_missing_codes += 1
                decision_reason_quality["missing"] += 1
        elif reason in KNOWN_DECISION_CODES or reason in KNOWN_END_CODES:
            decision_reason_quality["direct"] += 1
        else:
            decision_reason_quality["direct_unmapped"] += 1
            decision_unknown_codes += 1
        source, source_quality = classify_source(decision)
        end_codes[f"decision:{reason}"] += 1
        sources[f"decision:{source}"] += 1
        decision_source_quality[source_quality] += 1
    decision_quality = dict(decision_quality)
    decision_quality["missing_reason_codes"] = decision_missing_codes
    decision_quality["legacy_missing_reason_codes"] = decision_legacy_missing
    decision_quality["idle_without_reason_code"] = decision_idle
    decision_quality["unknown_reason_codes"] = decision_unknown_codes
    decision_quality["reason_quality"] = dict(decision_reason_quality)
    decision_quality["source_quality"] = dict(decision_source_quality)
    now = generated_at or datetime.now(LOCAL_TZ)
    unknown_codes = (
        cycle_quality.get("unknown_reason_codes", 0)
        + decision_quality.get("unknown_reason_codes", 0)
    )
    time_issues = sum(
        quality.get(key, 0)
        for quality in (cycle_quality, decision_quality)
        for key in ("duplicate_timestamps", "backwards_timestamps")
    )
    invalid_total = (
        cycle_quality.get("invalid_rows", 0)
        + cycle_quality.get("invalid_timestamps", 0)
        + decision_quality.get("invalid_rows", 0)
        + decision_quality.get("invalid_timestamps", 0)
    )
    status = "degraded" if (
        invalid_total or unknown_codes or time_issues
        or cycle_quality.get("missing_source_at_start", 0)
        or decision_missing_codes
    ) else "ok"
    return {
        "schema_version": 1,
        "generated_at": now.isoformat(timespec="seconds"),
        "git_revision": get_git_revision(),
        "status": status,
        "sources": dict(sources),
        "end_reasons": dict(end_codes),
        "scenarios": dict(scenarios),
        "cycle_quality": dict(cycle_quality),
        "decision_quality": dict(decision_quality),
        "summary": {
            "cycles": len(cycle_rows),
            "decisions": len(decision_list),
            "invalid_rows": invalid_total,
            "unknown_reason_codes": unknown_codes,
            "unknown_decision_reason_codes": decision_unknown_codes,
            "missing_source_at_start": cycle_quality.get("missing_source_at_start", 0),
            "missing_decision_reason_codes": decision_missing_codes,
            "legacy_missing_decision_reason_codes": decision_legacy_missing,
            "idle_decisions_without_reason_code": decision_idle,
        },
    }
