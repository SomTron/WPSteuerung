# -*- coding: utf-8 -*-
"""Regression 15.10.2026: CalcStart-Notfall trotz warmem Speicher.

Log 15.10.2026, 18:37:
    CalcStart: ZU SPAET! Zeitablauf (0.0h bis 18:37 < 0.1h) -> EIN (Notfall)
    oben 48,4 C | mitte 48,0 C | unten 41,56 C

Zwei Drittel des Speichers standen auf Soll, unten fehlten 0,44 K. Der
Notfall-Zweig (`buffer_hours < 0`) startete blind - der Lauf waere sofort am
Boiler-Maximum gestorben. Neu: Bei oben UND mitte auf Soll und einem
Restdefizit unten unter `notfall_mindestdefizit_k` (Default 1,0 K) faellt kein
Notfall-Start mehr.
"""
import json
import os
import sys

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import priority_control as pc  # noqa: E402
from json_config import WPSteuerungConfig  # noqa: E402

_CFG = WPSteuerungConfig(
    **json.load(
        open(
            os.path.join(os.path.dirname(pc.__file__), "wp_steuerung_parameter.json"),
            encoding="utf-8",
        )
    )
)
CALC = _CFG.calculated_start
# P1b: Die Live-Abend-Etappe hat nutzbares_volumen_l=120. Diese
# Regressionen pruefen das FUEHLER-Ziel (Notfall-Mindestdefizit) -
# darum hier explizit ohne Volumen-Ziel (Feld auf None zurueckgesetzt).
for _et in CALC.etappen:
    object.__setattr__(_et, "nutzbares_volumen_l", None)

# Die Abend-Etappe traegt ihre eigene konfigurierte Zielzeit 18:00
# (Rueckfall, Nutzerentscheid 12.12.2026); eine verlaesslich gelernte
# Zapfzeit ueberschreibt sie - wirksam ist dann Zapfzeit minus 1 h
# Vorlauf (18:37 -> 17:37). Der Aufruf erfolgt 17:50: VOR der Zapfzeit,
# aber NACH der wirksamen Zielzeit - der Fallback-Zweig ("Nach
# Zielzeit" mit deutlichem Defizit) ist der gepruefte Pfad.
ZIEL = 18.62
AUFRUF_H, AUFRUF_M = 17, 50
QUELLE = {"feedin_watt": 0.0, "pv_acpower": 0.0, "battery_power": -810.0, "soc": 97.0}


def test_kein_notfall_bei_warmem_speicher():
    temps = {"unten": 41.56, "mittig": 48.0, "oben": 48.44}
    e = pc.evaluate_calculated_start(
        CALC, temps, 18, 10, learned_target_hour=18.0, **QUELLE,
        name_override="CalcStart-Abend", target_uhr_override=18,
        etappen_filter=["abend"],
    )
    # Nach der (konfigurierten) Zielzeit 18:00 und mit nur 0,44 K Defizit
    # darf kein Notfall-/Fallback-Start mehr kommen.
    assert e.einschalten is not True, e.grund
    assert "Nach Zielzeit" in e.grund, e.grund


def test_notfall_mittag_misst_mitte_nicht_unten():
    """Audit 13.12.2026: Der Notfall-Mindestdefizit-Guard (buffer<0) muss
    den ETAPPEN-Fuehler messen. Vorher: harter Vergleich gegen "unten" -
    ein kalter Unterbau (31,4 C) loeste den Notfall-Start der Mittag-
    Etappe aus, obwohl "mitte" (47,7 C) das Soll (40 C) laengst erreicht
    hatte. Jetzt gilt der Guard an _fb_temp (mitte)."""
    temps = {"unten": 31.4, "mittig": 47.7, "oben": 48.2}
    e = pc.evaluate_calculated_start(
        CALC, temps, 18, 19,
        name_override="CalcStart-Mittag", target_uhr_override=12,
        etappen_filter=["mittag"], feedin_watt=0.0, soc=15.0)
    assert e.einschalten is not True, e.grund


def test_notfall_bleibt_bei_echtem_defizit():
    """Deutlich kaltes Wasser unten -> Zapfgarantie bleibt wirksam."""
    temps = {"unten": 30.0, "mittig": 48.0, "oben": 48.0}
    e = pc.evaluate_calculated_start(
        CALC, temps, AUFRUF_H, AUFRUF_M, learned_target_hour=ZIEL, **QUELLE,
        name_override="CalcStart-Abend", target_uhr_override=18,
        etappen_filter=["abend"],
    )
    assert e.einschalten is True, e.grund
    # Mit dem 1-h-Vorlauf (18:37 -> 17:37) liegt 17:50 schon NACH der
    # wirksamen Zielzeit - der Start kommt aus dem begrenzten
    # Nach-Zielzeit-Fallback (grosses Defizit unten), nicht aus dem
    # "ZU SPAET"-Notfallzweig. Die Zapfgarantie bleibt wirksam.
    assert "begrenzter Fallback" in e.grund, e.grund
