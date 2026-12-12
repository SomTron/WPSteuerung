# -*- coding: utf-8 -*-
"""Tests fuer das Gesamt-Analyse-Paket (Manager-Option 28).

Abgedeckt:
  * fenster_fuer: Zahl = letzte N Tage, JJJJ-MM = Kalendermonat, Default 30
  * baue_paket: Zeilen-Schnitt je Datenart aufs Fenster, Kopfzeilen bleiben,
    MANIFEST.json mit Ist-Zeitraum, Revs, SHA-256, aktueller Revision
  * Revisionen aus Log-Startzeile / Entscheidungslog "rev" / Zyklen-rev
  * Lernstand komplett (mtime im Fenster), fehlende Arten ehrlich im Manifest
  * kein Bestand -> FileNotFoundError (Manager meldet sauber statt leer)
"""
import json
import os
import zipfile
from datetime import date, datetime
from pathlib import Path

import pytest

import sys
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import gesamtpaket  # noqa: E402
from datenbestand import bestand  # noqa: E402


@pytest.fixture(autouse=True)
def _frischer_rev_cache():
    import code_revision
    code_revision.reset_cache()
    yield
    code_revision.reset_cache()


def _schreibe(pfad: Path, text: str) -> str:
    pfad.parent.mkdir(parents=True, exist_ok=True)
    pfad.write_text(text, encoding="utf-8")
    return str(pfad)


# --------------------------------------------------------------- Fenster

def test_fenster_zahl_letzte_n_tage():
    heute = date(2026, 12, 12)
    von, bis = gesamtpaket.fenster_fuer("7", heute=heute)
    assert von == datetime(2026, 12, 6, 0, 0)
    assert bis == datetime(2026, 12, 13, 0, 0)


def test_fenster_monat():
    von, bis = gesamtpaket.fenster_fuer("2026-11", heute=date(2026, 12, 12))
    assert von == datetime(2026, 11, 1)
    assert bis == datetime(2026, 12, 1)
    von, bis = gesamtpaket.fenster_fuer("2026-12", heute=date(2026, 12, 12))
    assert bis == datetime(2027, 1, 1)  # Dezember -> Jahreswechsel


def test_fenster_default_und_ungueltig():
    heute = date(2026, 12, 12)
    for angabe in ("", "quatsch", "0", "-5", "2026-13"):
        von, bis = gesamtpaket.fenster_fuer(angabe, heute=heute)
        assert von == datetime(2026, 11, 13) and bis == datetime(2026, 12, 13), angabe


def _fixture(tmp_path: Path) -> dict:
    """Gemischter Bestand: Log (2 Tage), CSV-Monatsarchiv, Entscheidungslog,
    Zyklen, Lernstand - mit Rev-Markern in Log/JSONL/Zyklen."""
    logdir = tmp_path / "log"
    log = _schreibe(logdir / "heizungssteuerung.log",
        "2026-11-20 08:00:00 +0100 INFO - Start WPSteuerung | GitHub-Rev: aaaaa11 [entwicklung] alt\n"
        "2026-11-20 08:01:00 +0100 INFO - alte Zeile\n"
        "2026-12-11 09:00:00 +0100 INFO - Start WPSteuerung | GitHub-Rev: bbbbb22 [entwicklung] neu\n"
        "2026-12-11 09:01:00 +0100 INFO - neue Zeile\n")
    _schreibe(logdir / "error.log",
        "2026-12-10 10:00:00 +0100 ERROR - ein Fehler\n"
        "2026-11-01 10:00:00 +0100 ERROR - alter Fehler\n")
    csvdir = tmp_path / "csv log"
    csv = _schreibe(csvdir / "heizungsdaten.csv",
        "Zeitstempel,T_Oben,T_Unten\n"
        "2026-11-15 10:00:00,40,38\n"
        "2026-12-11 10:00:00,41,39\n")
    _schreibe(csvdir / "heizungsdaten_2026-11.csv",
        "Zeitstempel,T_Oben,T_Unten\n"
        "2026-11-05 10:00:00,40,38\n")
    jl = _schreibe(tmp_path / "entscheidungs_log.jsonl",
        json.dumps({"ts": "2026-11-20T10:00:00+01:00", "rev": "aaaaa11"}) + "\n"
        + json.dumps({"ts": "2026-12-11T10:00:00+01:00", "rev": "bbbbb22"}) + "\n")
    _schreibe(tmp_path / "entscheidungs_log.jsonl.tageskpi.jsonl",
        json.dumps({"tag": "2026-11-20", "kwh": 1.0}) + "\n"
        + json.dumps({"tag": "2026-12-11", "kwh": 2.0}) + "\n")
    zyk = _schreibe(csvdir / "zyklen.csv",
        "start;ende;rev\n"
        "2026-11-20 10:00:00;2026-11-20 10:20:00;aaaaa11\n"
        "2026-12-11 10:00:00;2026-12-11 10:20:00;bbbbb22\n")
    lern = _schreibe(tmp_path / "learning_data.json", '{"x": 1}')
    stempel = datetime(2026, 12, 11, 12, 0).timestamp()
    os.utime(lern, (stempel, stempel))
    return {"log": log, "csv": csv, "jsonl": jl, "zyklen": zyk, "lern": lern,
            "basis": tmp_path}


def test_paket_schneidet_aufs_fenster_und_manifest_ist_ehrlich(tmp_path):
    q = _fixture(tmp_path)
    ergebnis = gesamtpaket.baue_paket(
        datetime(2026, 12, 1), datetime(2026, 12, 13),
        str(tmp_path / "out"), "gesamtanalyse", q)
    assert len(ergebnis["archive"]) == 1
    with zipfile.ZipFile(ergebnis["archive"][0]) as zf:
        namen = zf.namelist()
        assert "MANIFEST.json" in namen
        manifest = json.loads(zf.read("MANIFEST.json").decode("utf-8"))
        log_text = zf.read([n for n in namen if n.startswith("log/")][0]).decode("utf-8")
        csv_text = zf.read([n for n in namen if n.startswith("csv/") and n.endswith("heizungsdaten.csv")][0]).decode("utf-8")
        jl_text = zf.read([n for n in namen if n.startswith("entscheidung/") and n.endswith("entscheidungs_log.jsonl")][0]).decode("utf-8")
    # Nur Dezember im Schnitt; Novemberzeilen sind draussen.
    assert "neue Zeile" in log_text and "alte Zeile" not in log_text
    assert "2026-12-11" in csv_text and "2026-11-15" not in csv_text
    assert "bbbbb22" in jl_text and "aaaaa11" not in jl_text
    # Kopfzeile der CSV bleibt erhalten (Datei ohne Kopf waere unbrauchbar).
    assert csv_text.startswith("Zeitstempel")
    # Manifest: Ist-Zeitraum aus den INHALTEN, Revs je Datei, SHA-256 da.
    assert manifest["fenster"]["von"].startswith("2026-12-01")
    assert manifest["revision_aktuell"]
    log_art = manifest["arten"]["log"]
    assert log_art["vorhanden"] and len(log_art["dateien"]) == 1
    assert log_art["dateien"][0]["zeitraum"][0].startswith("2026-11-20")
    assert "bbbbb22" in log_art["dateien"][0]["revisionen"]
    assert log_art["dateien"][0]["sha256"]
    assert log_art["dateien"][0]["zeilen_im_fenster"] == 2
    jl_art = manifest["arten"]["jsonl"]
    assert len(jl_art["dateien"]) == 2  # aktiv + Tages-KPIs
    assert "bbbbb22" in jl_art["dateien"][-1]["revisionen"]
    zyk_art = manifest["arten"]["zyklen"]
    assert "bbbbb22" in zyk_art["dateien"][0]["revisionen"]


def test_learn_kommt_komplett_und_errorlog_wird_abgeleitet(tmp_path):
    q = _fixture(tmp_path)
    ergebnis = gesamtpaket.baue_paket(
        datetime(2026, 12, 1), datetime(2026, 12, 13),
        str(tmp_path / "out"), "gesamtanalyse", q)
    with zipfile.ZipFile(ergebnis["archive"][0]) as zf:
        namen = zf.namelist()
        assert any(n.startswith("lern/") for n in namen)
        fehler = [n for n in namen if n.startswith("fehler/")]
        assert fehler, "error.log wurde nicht aus dem Log-Pfad abgeleitet"
        fehler_text = zf.read(fehler[0]).decode("utf-8")
    assert "ein Fehler" in fehler_text and "alter Fehler" not in fehler_text
    lern_art = ergebnis["manifest"]["arten"]["lern"]
    assert lern_art["dateien"][0]["zeilen_im_fenster"] == 1


def test_paket_ohne_bestand_wirft(tmp_path):
    with pytest.raises(FileNotFoundError):
        gesamtpaket.baue_paket(
            datetime(2026, 12, 1), datetime(2026, 12, 13),
            str(tmp_path / "out"), "gesamtanalyse",
            {"log": str(tmp_path / "fehlt.log")})


def test_main_gibt_archive_auf_stdout_und_info_auf_stderr(tmp_path, capsys):
    q = _fixture(tmp_path)
    rc = gesamtpaket.main([
        "--von", "2026-12-01", "--bis", "2026-12-13",
        "--out-dir", str(tmp_path / "out"), "--label", "gesamtanalyse",
        "--pfad-log", q["log"], "--pfad-csv", q["csv"],
        "--pfad-jsonl", q["jsonl"], "--pfad-zyklen", q["zyklen"],
        "--pfad-lern", q["lern"]])
    assert rc == 0
    ausgabe = capsys.readouterr()
    assert ".zip" in ausgabe.out, ausgabe.out
    assert "Fenster 2026-12-01" in ausgabe.err, ausgabe.err


def test_bestand_errorlog_und_tageskpi(tmp_path):
    err = _schreibe(tmp_path / "error.log", "x\n")
    _schreibe(tmp_path / "error.log.2026-12-01", "y\n")
    assert len(bestand("errorlog", err)) == 2
    jl = _schreibe(tmp_path / "entscheidungs_log.jsonl", "{}\n")
    _schreibe(tmp_path / "entscheidungs_log.jsonl.tageskpi.jsonl", "{}\n")
    namen = [os.path.basename(p) for p in bestand("jsonl", jl)]
    assert "entscheidungs_log.jsonl.tageskpi.jsonl" in namen


def test_manager_enthaelt_option_28_und_funktion():
    manager = (Path(__file__).resolve().parents[2] / "Updater"
               / "wp-manager-menu.sh").read_text(encoding="utf-8-sig")
    assert "upload_gesamtpaket" in manager
    assert "Gesamt-Analyse-Paket" in manager
    assert "gesamtpaket.py" in manager
    assert "--angabe" in manager
    # v1.21 im Changelog-Kopf (die Banner-Version wird daraus abgeleitet).
    assert manager.splitlines()[0].startswith("#!/bin/sh")
    assert "v1.21" in manager[:3000]
