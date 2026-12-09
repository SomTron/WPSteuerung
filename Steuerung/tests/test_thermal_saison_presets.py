# -*- coding: utf-8 -*-
"""Regression: Saison-Presets (Sommer/Winter) bilden die Messdaten ab.

Quelle: Fits aus den Betriebsdaten (Analyse/sim/fit_saison.py):
  * Sommer: heizungsdaten_2026-08.csv (15.07.-31.08.2026)
  * Winter: heizungsdaten.csv (01.-09.12.2026)
Verfahren wie der Oktober-Fit: 15-min-Intervalle mit durchlaufendem
Kompressor und echtem Unten-Anstieg, Raten-Median je Schichtungs-Bin.

Diese Tests schlagen an, wenn jemand die Saison-Parameter oder die
Modellgleichungen aendert, ohne die Betriebsdaten erneut zu pruefen.
"""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SIM = os.path.join(ROOT, "Analyse", "sim")
if SIM not in sys.path:
    sys.path.insert(0, SIM)

from thermal import Speicher, SpeicherParameter  # noqa: E402

# Gemessene Heizraten (K/h) je Schichtungsabstand, Median der Intervalle.
# Korrigierter Sommer-Fit (Loader mit laengenabhaengigen Indizes:
# Juli-Zeilen haben 22 Felder, Kompressor an Index 7).
SOMMER = {
    "0-4":  {"start": (40.7, 41.2, 45.6), "rate": (5.26, 3.96, 0.63), "n": 415},
    "4-8":  {"start": (36.2, 42.5, 47.3), "rate": (15.07, -0.04, -0.12), "n": 50},
    "8-12": {"start": (34.2, 43.6, 47.0), "rate": (17.61, -1.12, -0.15), "n": 34},
    "12-16": {"start": (29.0, 42.9, 47.2), "rate": (20.03, -0.39, -0.15), "n": 24},
    ">16":  {"start": (29.5, 47.5, 48.7), "rate": (22.19, -0.78, -0.15), "n": 6},
}
WINTER = {
    "0-4":  {"start": (37.3, 37.7, 42.6), "rate": (4.12, 3.63, -0.04), "n": 155},
    "4-8":  {"start": (26.5, 31.8, 41.4), "rate": (13.01, 0.22, -0.19), "n": 6},
    "8-12": {"start": (21.7, 31.8, 42.5), "rate": (17.81, -0.75, -0.16), "n": 6},
}
TOLERANZ = 3.0  # K/h - die Raten streuen selbst stark (Zapfphasen)


def _rate(parameter, start, dt_min=15.0):
    s = Speicher(parameter, start_unten=start[0], start_mitte=start[1],
                 start_oben=start[2])
    s.schritt(dt_min * 60.0, kompressor_ein=True)
    t = s.temperaturen
    h = dt_min / 60.0
    return ((t["unten"] - start[0]) / h, (t["mitte"] - start[1]) / h,
            (t["oben"] - start[2]) / h)


def _pruefe(parameter, messung):
    for name, mess in messung.items():
        rate = _rate(parameter, mess["start"])
        for knoten, (ist, soll) in enumerate(zip(rate, mess["rate"], strict=True)):
            assert abs(ist - soll) <= TOLERANZ, (
                "Bin %s, Knoten %d: Modell %.2f K/h, gemessen %.2f K/h"
                % (name, knoten, ist, soll))


class TestSommerPreset:
    def test_heizraten_je_schichtungsabstand(self):
        _pruefe(SpeicherParameter.gemessen_sommer_2026(), SOMMER)


class TestWinterPreset:
    def test_heizraten_je_schichtungsabstand(self):
        _pruefe(SpeicherParameter.gemessen_winter_2026(), WINTER)


class TestMonatSchaltung:
    @pytest.mark.parametrize("monat", [6, 7, 8])
    def test_sommer_monate(self, monat):
        p = SpeicherParameter.fuer_monat(monat)
        erwartet = SpeicherParameter.gemessen_sommer_2026()
        assert p.heizleistung_w == pytest.approx(erwartet.heizleistung_w)
        assert p.umgebung_c == pytest.approx(erwartet.umgebung_c)

    @pytest.mark.parametrize("monat", [12, 1, 2])
    def test_winter_monate(self, monat):
        p = SpeicherParameter.fuer_monat(monat)
        erwartet = SpeicherParameter.gemessen_winter_2026()
        assert p.heizleistung_w == pytest.approx(erwartet.heizleistung_w)
        assert p.umgebung_c == pytest.approx(erwartet.umgebung_c)

    @pytest.mark.parametrize("monat", [3, 9, 10, 11])
    def test_uebergang_monate(self, monat):
        p = SpeicherParameter.fuer_monat(monat)
        erwartet = SpeicherParameter.gemessen_oktober_2026()
        assert p.heizleistung_w == pytest.approx(erwartet.heizleistung_w)
