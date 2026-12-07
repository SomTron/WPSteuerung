"""Struktur-Tests fuer das Analyse-Protokoll (analyse_bericht.md).

Anlass (Review 12/2026): Das Protokoll war eine Ansammlung von Roh-Dicts -
keine Zusammenfassung, unbekannte Quellen inflationsierten die Netz-KPI,
der Abschnitt "Warnungen/Fehler" zaehlte Betriebsereignisse als Fehler mit,
netzbezug_w war hart leer und der Median war bei gerader Anzahl falsch.
Die Tests stecken die Korrekturen und die Struktur fest:
Kernbefunde mit Fundstelle, getrennte Fehler/Betriebsereignisse,
Drill-down, Nachvollziehbarkeit (Metadaten + Schwellen).
"""
import csv
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "Analyse"))

import log_analyse  # noqa: E402

_TS = datetime(2026, 10, 1, 8, 0, 0)


def test_end_grund_label_liefert_menschlichen_text():
    assert log_analyse._end_grund_label("boiler_max") == "Boiler-Obergrenze erreicht"
    assert "Einspeisung" in log_analyse._end_grund_label("regel:Einspeisung")
    assert "Batterie" in log_analyse._end_grund_label("wechsel:Batterie")
    # Unbekannte Codes bleiben erhalten (Filterbarkeit in der CSV)
    assert log_analyse._end_grund_label("irgendwas_neu") == "irgendwas_neu"


def test_schatten_ereignisse_hoechste_prio_gewinnt():
    snapshots = [{
        "ts": _TS,
        "regeln": [
            {"prio": 100, "verdict": "AUS", "name": "Notfallschutz", "grund": ""},
            {"prio": 40, "verdict": "EIN", "name": "AdaptivePV", "grund": ""},
            {"prio": 20, "verdict": "EIN", "name": "Abweichung", "grund": ""},
        ],
    }, {
        "ts": _TS,
        "regeln": [
            {"prio": 50, "verdict": "EIN", "name": "Einspeisung", "grund": ""},
        ],
    }]
    ergebnisse = log_analyse._schatten_ereignisse(snapshots)
    assert len(ergebnisse) == 1
    _ts, gewinner, verdeckt = ergebnisse[0]
    assert gewinner == "Notfallschutz"
    assert verdeckt == ["Abweichung", "AdaptivePV"]


def test_fehler_phasen_trennt_bei_luecke():
    ereignisse = [
        (datetime(2026, 10, 1, 10, 0), ("ERR_SOLAX_API", "ERROR", "x", None)),
        (datetime(2026, 10, 1, 10, 5), ("ERR_SOLAX_API", "ERROR", "x", None)),
        (datetime(2026, 10, 1, 12, 0), ("WARN_TAKTSCHUTZ", "WARNING", "x", None)),
        # Betriebsereignisse duerfen keine Fehlerphasen bilden:
        (datetime(2026, 10, 1, 13, 0), ("CYCLE_START_WE", "INFO", "x", None)),
    ]
    phasen = log_analyse._fehler_phasen(ereignisse, gap_min=10.0)
    assert len(phasen) == 2
    # Sortiert nach Groesse: die 2-events-Phase steht vorn
    assert phasen[0]["n"] == 2
    assert phasen[0]["von"].hour == 10


def test_blockiert_phasen_misst_bis_ausstieg_inklusive():
    rows = [
        {"ts": "2026-10-01T07:50:00", "soll_einschalten": True,
         "kompressor_laeuft": False, "grund": "MINDESTPAUSE"},
        {"ts": "2026-10-01T07:56:00", "soll_einschalten": True,
         "kompressor_laeuft": False, "grund": "MINDESTPAUSE"},
        {"ts": "2026-10-01T07:57:30", "soll_einschalten": True,
         "kompressor_laeuft": True, "grund": "gestartet"},
    ]
    phasen = log_analyse._blockiert_phasen(rows)
    assert len(phasen) == 1
    assert phasen[0]["min"] == 7.5          # 6 min + 1,5 min bis Ausstieg
    assert phasen[0]["grund"] == "MINDESTPAUSE"


def test_netzbezug_beim_start_aus_entscheidungslog():
    z = {"start_ts": datetime(2026, 10, 1, 8, 0, 0)}
    rows = [
        {"ts": "2026-10-01T07:40:00", "feedin_w": -500.0},   # ausserhalb Fenster
        {"ts": "2026-10-01T07:50:00", "feedin_w": -120.0},   # im Fenster
        {"ts": "2026-10-01T07:58:00", "feedin_w": -100.0},   # am naechsten
    ]
    assert log_analyse._netzbezug_beim_start(z, rows) == -100.0
    assert log_analyse._netzbezug_beim_start(z, []) is None


def test_unbekannte_quelle_inflationsiert_netz_kpi_nicht():
    """BEFUND-FIX: quelle='unbekannt' zaehlt in unbekannt_min, nicht netz_min."""
    parsed = {
        "snapshots": [],
        "zyklen": [{
            "start_ts": datetime(2026, 10, 1, 9, 0), "end_ts": None,
            "dauer_min": 30.0, "quelle": "unbekannt", "start_regel": None,
            "end_grund": None, "max_unten": None, "ueberschreitung_k": None,
        }],
        "ereignisse": [], "forecast_pro_tag": {}, "decision_rows": [],
    }
    out = log_analyse.analysiere(parsed)
    t = out["tage"]["2026-10-01"]
    assert t["unbekannt_min"] == 30.0
    assert t["netz_min"] == 0.0
    assert t["pv_bat_min"] == 0.0
_MINI_LOG = """\
2026-10-01 07:55:00 +0200 INFO - Sensoren: Oben=50.0°C | Mittig=48.0°C | Unten=44.0°C | Verd=40.0°C
2026-10-01 07:56:00 +0200 INFO - Status: AUS | PV=0W | Einspeisung 0W | SOC=60% | Blocking: MINDESTPAUSE
2026-10-01 07:57:00 +0200 INFO - Regel-Bewertung (2 Regeln):
  [100] AUS Notfallschutz: Ueberhitzung
  [ 40] EIN AdaptivePV: PV 5000W
2026-10-01 07:57:30 +0200 INFO - Kompressor EIN (t_verd=40.0, t_unten=44.0)
2026-10-01 07:58:00 +0200 INFO - Sensoren: Oben=50.0°C | Mittig=48.0°C | Unten=49.0°C | Verd=40.0°C
2026-10-01 08:08:00 +0200 INFO - Kompressor AUS (cycle=1) Grund reason_code=boiler_max Laufzeit: 00:10:30.0
2026-10-01 08:59:00 +0200 INFO - Sensoren: Oben=50.0°C | Mittig=48.0°C | Unten=44.0°C | Verd=40.0°C
2026-10-01 09:00:00 +0200 INFO - Kompressor EIN (t_verd=40.0, t_unten=44.0)
2026-10-01 09:01:30 +0200 INFO - Kompressor AUS (cycle=2) reason_code=mindestlaufzeit Laufzeit: 00:01:30.0
"""


def _mini_parsed(tmp_path):
    log = tmp_path / "heizungssteuerung.log"
    log.write_text(_MINI_LOG, encoding="utf-8")
    parsed = log_analyse.parse_log(str(log))
    parsed["decision_rows"] = [
        {"ts": "2026-10-01T07:50:00", "soll_einschalten": True,
         "kompressor_laeuft": False, "feedin_w": -120.0, "grund": "MINDESTPAUSE"},
        {"ts": "2026-10-01T07:56:00", "soll_einschalten": True,
         "kompressor_laeuft": False, "feedin_w": -100.0, "grund": "MINDESTPAUSE"},
        {"ts": "2026-10-01T07:57:30", "soll_einschalten": True,
         "kompressor_laeuft": True, "feedin_w": -100.0},
    ]
    return parsed


def test_bericht_end_to_end_struktur_und_korrekturen(tmp_path):
    parsed = _mini_parsed(tmp_path)
    out = log_analyse.analysiere(parsed)

    # Overshoot: Zyklus 1 erreicht max_unten 49 >= 48.5 - Tages-KPI und
    # Overshoot-Liste muessen DIESELBE Zahl liefern (Konsistenz-Fix).
    assert len(out["overshoot_zyklen"]) == 1
    assert sum(t["overshoot"] for t in out["tage"].values()) == 1

    # Schatten-Ereignis aus dem Mini-Log (Notfallschutz AUS verdeckt AdaptivePV).
    assert len(out["schatten"]) == 1

    # Netzbezug: BEIDE Zyklen liegen im Morgen-Fenster (6-12 Uhr). Der
    # Entscheidungslog liefert zum Start -100 W -> Netzbezug 100 W (Spalte
    # war vorher hart leer).
    assert len(out["morgen_zyklen"]) == 2
    feedin = log_analyse._netzbezug_beim_start(
        out["morgen_zyklen"][0], parsed["decision_rows"])
    assert feedin == -100.0

    md = log_analyse.erzeuge_bericht(parsed, out, str(tmp_path), parsed["stats"])

    # Struktur: Metadaten, Kernbefunde mit Fundstelle, Schwellen-Abschnitt.
    assert "## 0. Metadaten" in md
    assert "Datenzeitraum" in md
    assert "## 1. Kernbefunde" in md
    assert "Fundstelle" in md
    assert "## 11. Schwellen und Formeln" in md

    # Median-Fix: Dauer 10,5 und 1,5 min -> Median 6,0 (frueher: 10,5).
    assert "Median: **6.0 min**" in md

    # Fehler-Abschnitt zaehlt nur ERR_/WARN_: CYCLE-* darf nicht in der
    # Fehler-Tabelle stehen.
    fehler_tabelle = md.split("## 8. Warnungen und Fehler")[1] \
                      .split("Betriebsereignisse")[0]
    assert "CYCLE_" not in fehler_tabelle

    # Kurzzyklen-Drill-down (Befund "warum") muss im Bericht stehen.
    assert "Nach Start-Regel" in md


def test_decision_log_ausserhalb_des_log_zeitraums_wird_ignoriert(tmp_path):
    """BEFUND-FIX: Entscheidungslog ist eine laufende Datei und kann Monate
    neben dem analysierten Log liegen. Fremdzeiten duerfen die Tages-KPIs
    und Kernbefunde nicht mischen (Smoke-Befund: 545 min/Tag aus Dezember
    unter einem 31.10.-Log)."""
    parsed = _mini_parsed(tmp_path)
    parsed["decision_rows"] = [
        {"ts": "2026-12-01T10:00:00", "soll_einschalten": True,
         "kompressor_laeuft": False, "feedin_w": -100.0},
        {"ts": "2026-12-01T12:00:00", "soll_einschalten": True,
         "kompressor_laeuft": False, "feedin_w": -100.0},
    ]
    out = log_analyse.analysiere(parsed)
    assert "2026-12-01" not in out["tage"]
    assert out["blockiert_phasen"] == []
    assert all(t.get("blockiert_min", 0) == 0 for t in out["tage"].values())


def test_export_csv_fuellt_netzbezug_und_unbekannt_spalten(tmp_path):
    parsed = _mini_parsed(tmp_path)
    out = log_analyse.analysiere(parsed)
    log_analyse.export_csve(parsed, out, str(tmp_path))

    with open(tmp_path / "morgen_netzbezug.csv", encoding="utf-8-sig", newline="") as f:
        zeilen = list(csv.DictReader(f, delimiter=";"))
    assert zeilen and zeilen[0]["netzbezug_w"] == "100.0"

    with open(tmp_path / "tagesuebersicht.csv", encoding="utf-8-sig", newline="") as f:
        tages = list(csv.DictReader(f, delimiter=";"))
    assert "unbekannt_min" in tages[0]