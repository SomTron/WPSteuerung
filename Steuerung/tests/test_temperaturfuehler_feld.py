# -*- coding: utf-8 -*-
"""Regel-Ergebnisse tragen ihren Regelfuehler explizit (Befund 14.12.2026).

Frueher wurde der Regelfuehler in `determine_mode_and_setpoints` per
Textsuche aus `grund`/`name` geraten ("unten" zuerst). Jetzt setzt jede
Regel `RegelErgebnis.temperaturfuehler`; diese Tests nageln das Feld an
den Regeln fest, die es vorher nur indirekt (per Text) trugen.
"""
import os
import sys
from types import SimpleNamespace

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from regel_abweichung import evaluate_abweichung  # noqa: E402
from regel_komfort import evaluate_komfort  # noqa: E402
from regel_notfallschutz import evaluate_notfallschutz  # noqa: E402


def test_abweichung_setzt_ihren_fuehler():
    abw = SimpleNamespace(
        prioritaet=47, aktiv=True, temperaturfuehler="mitte",
        solltemperatur_c=42.0, einschalten_bei_abweichung_k=3.0,
        ausschalten_bei_abweichung_k=0.5, schichtung_min_oben_c=0.0,
    )
    erg = evaluate_abweichung(
        abw, {"unten": 30.0, "mittig": 40.0, "oben": 45.0}, 12, 19, 8,
    )
    assert erg.temperaturfuehler == "mitte"


def test_komfort_misst_unten():
    komfort = SimpleNamespace(
        prioritaet=60, aktiv=True, ausschalten_bei_c=48.0,
        min_pv_fuer_komfort_watt=500.0, komfort_einschalten_bei_c=42.0,
    )
    erg = evaluate_komfort(
        komfort, {"unten": 40.0, "mittig": 42.0, "oben": 45.0},
        pv_leistung=1000.0, nachtsperre_start=19, nachtsperre_ende=8,
        now_hour=12,
    )
    assert erg.temperaturfuehler == "unten"


def test_notfallschutz_setzt_erkannten_fuehler():
    nf = SimpleNamespace(
        prioritaet=110, aktiv=True, einschalten_bei_c=36.0,
        ausschalten_bei_c=38.0, temperaturfuehler="auto",
    )
    erg = evaluate_notfallschutz(
        nf, {"oben": 30.0, "mittig": 35.0, "unten": 34.0},
    )
    assert erg.temperaturfuehler == "oben"


def test_notfallschutz_alle_nimmt_kaeltesten_fuehler():
    nf = SimpleNamespace(
        prioritaet=110, aktiv=True, einschalten_bei_c=36.0,
        ausschalten_bei_c=38.0, temperaturfuehler="alle",
    )
    erg = evaluate_notfallschutz(
        nf, {"oben": 45.0, "mittig": 35.0, "unten": 34.0},
    )
    assert erg.temperaturfuehler == "unten"
