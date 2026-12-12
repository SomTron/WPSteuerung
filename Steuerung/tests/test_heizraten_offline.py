# -*- coding: utf-8 -*-
"""Tests fuer Analyse/heizraten_offline.py (lokale Heizraten ohne Zapfung).

Abgedeckt: Zyklus-Erkennung aus der CSV, Zapf-Proxy schliesst Zyklen mit
Einbruch aus, Kurzzyklen fallen raus, Dedup identischer Dateien, Saison/
Rate-Berechnung.
"""
import os
import sys

sys.path.append(os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "..", "Analyse")))

import heizraten_offline as ho  # noqa: E402

KOPF = ("Zeitstempel,T_Oben,T_Unten,T_Mittig,T_Boiler,T_Verd,Kompressor,"
        "ACPower,FeedinPower,BatPower,SOC,PowerDC1,PowerDC2,ConsumeEnergy,"
        "Einschaltpunkt,Ausschaltpunkt,Solarueberschuss,Urlaubsmodus,"
        "PowerSource,Prognose_Morgen\n")


def _zeile(ts, unten, komp):
    return f"{ts},45.0,{unten},43.0,45.0,15.0,{komp},0,0,0,0,0,0,0,42,48,0,0,Netz,0\n"


def _csv(tmp_path, name, zeilen):
    p = tmp_path / name
    p.write_text(KOPF + "".join(zeilen), encoding="utf-8")
    return str(p)


def _zyklus_zeilen(start_h, unten_start, unten_ende, minuten=60, zapf=False):
    """Zyklus im 13-s-Takt als CSV-Zeilen (Start inkl., Ende exkl. EIN)."""
    from datetime import datetime, timedelta
    t0 = datetime(2026, 12, 1, start_h, 0, 0)
    zeilen = [_zeile(t0.strftime("%Y-%m-%d %H:%M:%S"), unten_start, 1)]
    schritte = max(1, minuten * 60 // 13)
    for i in range(1, schritte):
        unten = unten_start + (unten_ende - unten_start) * i / schritte
        if zapf and i == schritte // 2:
            unten -= 3.0  # Einbruch = Zapf-Proxy
        t = t0 + timedelta(seconds=13 * i)
        zeilen.append(_zeile(t.strftime("%Y-%m-%d %H:%M:%S"),
                             f"{unten:.2f}", 1))
    ende = t0 + timedelta(minutes=minuten)
    zeilen.append(_zeile(ende.strftime("%Y-%m-%d %H:%M:%S"), unten_ende, 0))
    return zeilen


def test_zaehlfaehiger_zyklus_wird_erkannt(tmp_path):
    pfad = _csv(tmp_path, "heizungsdaten.csv", _zyklus_zeilen(10, 36.0, 40.0))
    _dateien, alle, zaehlbar = ho.auswerten([pfad])
    assert len(alle) == 1 and len(zaehlbar) == 1
    assert zaehlbar[0]["rate"] == 4.0  # 4 K in 60 min
    assert zaehlbar[0]["saison"] == "winter"


def test_zapf_einbruch_schliesst_zyklus_aus(tmp_path):
    pfad = _csv(tmp_path, "heizungsdaten.csv",
                _zyklus_zeilen(10, 36.0, 40.0, zapf=True))
    _dateien, alle, zaehlbar = ho.auswerten([pfad])
    assert len(alle) == 1 and zaehlbar == []


def test_kurzzyklus_faellt_raus(tmp_path):
    pfad = _csv(tmp_path, "heizungsdaten.csv",
                _zyklus_zeilen(10, 36.0, 38.0, minuten=20))
    _dateien, _alle, zaehlbar = ho.auswerten([pfad])
    assert zaehlbar == []


def test_identische_dateien_werden_dedupliziert(tmp_path):
    zeilen = _zyklus_zeilen(10, 36.0, 40.0)
    a = _csv(tmp_path, "a.csv", zeilen)
    b = _csv(tmp_path, "b.csv", zeilen)
    dateien, alle, zaehlbar = ho.auswerten([a, b])
    assert len(dateien) == 1 and len(alle) == 1 and len(zaehlbar) == 1


def test_main_gibt_trend_aus(tmp_path, capsys):
    zeilen = []
    for h in range(14):
        zeilen.extend(_zyklus_zeilen(h, 36.0, 40.0))
    pfad = _csv(tmp_path, "heizungsdaten.csv", zeilen)
    assert ho.main(["x", pfad]) == 0
    out = capsys.readouterr().out
    assert "LOKALE HEIZRATEN" in out and "Zaehlfaehig" in out
