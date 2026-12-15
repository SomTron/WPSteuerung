# -*- coding: utf-8 -*-
"""Regel-uebergreifende Szenarien: laufender Zyklus + Zustandswechsel.

Befund 15.12.2026 (Log 13:22-13:50): AdaptivePV startete einen Zyklus
(Ziel 48 C); danach absorbierte die Batterie den PV-Strom, AdaptivePV meldete
nicht mehr EIN, PV_Ueberschuss uebernahm den laufenden Zyklus und wuergte ihn
bei 42 C ab (Batterie-Grenze statt Ziel der Startregel). Ergebnis: 13,5-min-
Zyklus, 15 min Mindestpause, 1229 W Einspeisung.

Die Einzel-Tests der Regeln sahen diese Kombination nicht (Batterie-Zweig mit
kompressor=False, Fremdlauf-Zweig mit battery=None). Diese Tests fahren die
Szenarien durch die volle Regel-Engine (`bewerte_alle_regeln`) mit der
Deployment-Konfiguration: laufender Zyklus + Startregel X + Zustandswechsel
(Quelle/Temperatur) -> die Grenze bleibt das Ziel der Startregel.
"""
import json
import os
import sys
from datetime import datetime

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from json_config import WPSteuerungConfig  # noqa: E402
from priority_control import bewerte_alle_regeln  # noqa: E402

_PARAM = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "wp_steuerung_parameter.json",
)


def _cfg():
    with open(_PARAM, encoding="utf-8") as f:
        return WPSteuerungConfig(**json.load(f))


def _engine(cfg, temps, feedin, battery, soc, kompressor, start_regel, now):
    """Ein Takt der vollen Regel-Engine mit dem Deployment-Umfeld.

    `legionellen_last_done` liegt auf dem Vortag (keine Faelligkeit),
    Tagesprognose 1464 Wh/qm wie im Log vom 15.12.2026.
    """
    gewinner, _ = bewerte_alle_regeln(
        config=cfg,
        temp_dict=temps,
        pv_leistung=feedin,
        kompressor_ein=kompressor,
        now=now,
        battery_power=battery,
        soc=soc,
        pv_acpower=4767.0,
        lauf_start_regel=start_regel,
        legionellen_last_done=datetime(2026, 12, 14, 6, 0),
        forecast_today_wh_qm=1464.0,
        forecast_wh_qm=1464.0,
    )
    return gewinner


# --- Szenario A: der 15.12.-Ablauf ----------------------------------------- #

def test_szenario_15_12_lauf_bleibt_bis_48():
    """AdaptivePV-Start -> Batterie zieht PV -> PV_Ueberschuss uebernimmt:
    kein AUS bei 42 C, regulaeres Ende erst bei 48 C."""
    cfg = _cfg()

    # 13:26 - laufender Zyklus (Startregel AdaptivePV), Batterie laedt 3889 W,
    # Einspeisung 0 W.
    g = _engine(cfg, {"unten": 38.4, "mittig": 43.4, "oben": 43.8},
                0.0, 3889.0, 92.0, True, "AdaptivePV",
                datetime(2026, 12, 15, 13, 26))
    assert g is not None and g.name == "PV_Ueberschuss", g
    assert g.einschalten is True, g.grund
    assert "bis 48.0C" in g.grund, g.grund

    # 13:35 - unten 42.0 C (der Befund: hier kam faelschlich AUS).
    g42 = _engine(cfg, {"unten": 42.0, "mittig": 43.5, "oben": 43.9},
                  216.0, 3038.0, 96.0, True, "AdaptivePV",
                  datetime(2026, 12, 15, 13, 35))
    assert g42 is not None and g42.einschalten is True, g42.grund if g42 else None
    assert "bis 48.0C" in g42.grund, g42.grund

    # 13:50 - 48.0 C: jetzt endet der Lauf regulaer (AUS).
    g48 = _engine(cfg, {"unten": 48.0, "mittig": 48.5, "oben": 48.9},
                  216.0, 3038.0, 96.0, True, "AdaptivePV",
                  datetime(2026, 12, 15, 13, 50))
    assert g48 is not None and g48.einschalten is False, g48.grund if g48 else None



# --- Szenario B: Startregel Einspeisung, Einspeisung bricht ein ----------- #

def test_szenario_einspeisung_start_wird_nicht_vorzeitig_beendet():
    """Startregel Einspeisung (Ziel 48 C): faellt die Einspeisung, uebernehmen
    AdaptivePV/PV_Ueberschuss - keiner der Takte liefert vor 48 C ein AUS."""
    cfg = _cfg()
    lauf = {"unten": 42.5, "mittig": 43.5, "oben": 43.9}

    # 13:40 - Start: 7600 W >= Netzlimit 7500 W -> Einspeisung EIN.
    g0 = _engine(cfg, {"unten": 36.9, "mittig": 43.4, "oben": 43.8},
                 7600.0, 0.0, 92.0, False, None,
                 datetime(2026, 12, 15, 13, 40))
    assert g0 is not None and g0.name == "Einspeisung", g0
    assert g0.einschalten is True, g0.grund

    # 13:50 - Weiterlauf: 6600 W >= 6500 W (Abschlag) -> EIN bis 48 C.
    g1 = _engine(cfg, lauf, 6600.0, 0.0, 92.0, True, "Einspeisung",
                 datetime(2026, 12, 15, 13, 50))
    assert g1 is not None and g1.einschalten is True, g1.grund if g1 else None
    assert "bis 48.0C" in g1.grund, g1.grund

    # 13:55 - Einspeisung faellt auf 600 W: Einspeisung ist raus, AdaptivePV
    # will weiterheizen -> EIN, kein AUS.
    g2 = _engine(cfg, lauf, 600.0, 0.0, 92.0, True, "Einspeisung",
                 datetime(2026, 12, 15, 13, 55))
    assert g2 is not None and g2.einschalten is True, g2.grund if g2 else None

    # 14:00 - 200 W, Batterie laedt 800 W: PV_Ueberschuss uebernimmt den
    # FREMDEN Lauf (Startregel Einspeisung) -> Grenze bleibt 48 C.
    g3 = _engine(cfg, lauf, 200.0, 800.0, 92.0, True, "Einspeisung",
                 datetime(2026, 12, 15, 14, 0))
    assert g3 is not None and g3.einschalten is True, g3.grund if g3 else None
    assert "bis 48.0C" in g3.grund, g3.grund

    # 14:10 - 48 C erreicht -> AUS.
    g4 = _engine(cfg, {"unten": 48.0, "mittig": 48.5, "oben": 48.9},
                 200.0, 800.0, 92.0, True, "Einspeisung",
                 datetime(2026, 12, 15, 14, 10))
    assert g4 is not None and g4.einschalten is False, g4.grund if g4 else None


# --- Szenario C: fremder Lauf vs. eigener Batterie-Lauf ------------------- #

_FREMDSTART = [
    "AdaptivePV",
    "Einspeisung",
    "Abweichung",
    "Batterie",
    "CalcStart-Mittag",
    "CalcStart-Abend",
    "PV_mitte",
    "PV_unten",
    None,
]


@pytest.mark.parametrize("start_regel", _FREMDSTART)
def test_fremder_lauf_behaelt_grenze_48(start_regel):
    """Batterieladung 800 W bei unten 42.5 C: ein FREMDER laufender Zyklus
    wird nicht auf die Batterie-Grenze 42 C heruntergezogen - PV_Ueberschuss
    fuehrt ihn bis 48 C weiter."""
    g = _engine(_cfg(), {"unten": 42.5, "mittig": 43.5, "oben": 43.9},
                0.0, 800.0, 92.0, True, start_regel,
                datetime(2026, 12, 15, 13, 30))
    assert g is not None and g.name == "PV_Ueberschuss", g
    assert g.einschalten is True, g.grund
    assert "bis 48.0C" in g.grund, g.grund


def test_eigener_batterie_lauf_endet_weiter_bei_42():
    """Nur der EIGENE PV_Ueberschuss-Batterie-Start behaelt die 42-C-Grenze."""
    g = _engine(_cfg(), {"unten": 42.5, "mittig": 43.5, "oben": 43.9},
                0.0, 800.0, 92.0, True, "PV_Ueberschuss",
                datetime(2026, 12, 15, 13, 30))
    assert g is not None and g.name == "PV_Ueberschuss", g
    assert g.einschalten is False, g.grund
    assert "42.0C" in g.grund, g.grund


def test_szenario_abweichung_und_batterie_aktiv_ueberstimmen_kein_pv_ein():
    """Auch mit aktivierter Abweichungs- und Batterie-Regel bleibt der
    PV-Zyklus EIN: die hoeher priorisierten PV-Regeln gewinnen, die
    AUS-Meldungen der Komfort-/Batterie-Grenze (42 C) kommen nicht durch."""
    cfg = _cfg()
    cfg.abweichung = cfg.abweichung.model_copy(update={"aktiv": True})
    cfg.batterie = cfg.batterie.model_copy(update={"aktiv": True})
    g = _engine(cfg, {"unten": 42.5, "mittig": 43.5, "oben": 43.9},
                0.0, 800.0, 92.0, True, "AdaptivePV",
                datetime(2026, 12, 15, 13, 30))
    assert g is not None and g.name == "PV_Ueberschuss", g
    assert g.einschalten is True, g.grund
    assert "bis 48.0C" in g.grund, g.grund

