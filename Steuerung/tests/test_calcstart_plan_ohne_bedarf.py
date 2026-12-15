# -*- coding: utf-8 -*-
"""CalcStart: Ziel-/Plan-Info auch OHNE Heizbedarf (Nutzerbefund 15.12.2026).

Befund: Ist der Boiler schon warm genug ("alle Etappenziele erreicht") oder
das Etappenziel nicht erreichbar, lieferte die Regel bisher KEIN regel_dict -
die WebApp zeigte weder Zielzeit noch einen Hinweis, fuer wann CalcStart-Abend
geplant ist. Jetzt traegt das Dict target_hour, den Etappenplan (hours_needed
0) und die Kennzeichnung `kein_heizbedarf` / `unerreichbar`.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import regel_helpers as rh  # noqa: E402
from json_config import CalcEtappeConfig, CalculatedStartConfig  # noqa: E402
from priority_control import evaluate_calculated_start  # noqa: E402

WARM = {"unten": 45.0, "mittig": 46.0, "oben": 48.0}
ABEND = CalcEtappeConfig(name="Abend", ziel_uhr=17.0, solltemperatur_c=42.0,
                         temperaturfuehler="unten", puffer_h=0.5)
MITTAG = CalcEtappeConfig(name="Mittag", ziel_uhr=12.0, solltemperatur_c=40.0,
                          temperaturfuehler="mitte", puffer_h=0.5)
# Live-Zustand 09.12.2026 (Boiler oben heiss, unten kalt, Boiler-Max "max").
TEMPS_BOILER_MAX = {"oben": 54.8, "mittig": 25.0, "unten": 21.9}


def _config(etappen=None, soll=42.0, ziel=17):
    return CalculatedStartConfig(
        aktiv=True, prioritaet=82, solltemperatur_c=soll, target_uhr=ziel,
        heizrate_unten_c_h=3.0, heizrate_gesamt_c_h=2.0, tmax_c=48.0,
        netz_solltemperatur_c=0.0, etappen=etappen or [],
    )


def _ruf(cfg, temps, stunde, minute=0, **kw):
    return evaluate_calculated_start(
        cfg, temps, stunde, minute,
        learned_heating_rate_unten=3.0, learned_heating_rate_gesamt=2.0, **kw,
    )


@pytest.fixture(autouse=True)
def _cache_leeren():
    rh._ETAPPEN_CACHE.clear()
    yield
    rh._ETAPPEN_CACHE.clear()


def test_alle_ziele_erreicht_liefert_zielzeit_und_etappenplan():
    """Boiler warm genug: regel_dict mit Zielzeit + Etappenplan (0 h)."""
    erg = _ruf(_config([ABEND]), WARM, 10)
    assert erg.einschalten is not True
    assert "erreicht" in erg.grund
    d = erg.regel_dict
    assert d is not None, "regel_dict fehlt -> WebApp hat keinen Hinweis"
    assert d["kein_heizbedarf"] is True
    assert d["unerreichbar"] is False
    assert d["planned_start_hour"] is None
    assert d["spaetester_start_hour"] is None
    assert d["target_hour"] == 17.0
    assert d["hours_needed"] == 0.0
    plan = d["etappen"]
    assert plan and plan[0]["hours_needed"] == 0.0
    assert plan[0]["erreichbar"] is True
    assert plan[0]["ziel_uhr"] == 17.0


def test_gelernte_zapfzeit_und_vorlauf_stehen_auch_ohne_bedarf_drin():
    """Die WebApp kennzeichnet die Zielzeit als "(gelernt)" - dafuer braucht
    sie learned_zapf_hour/ziel_vorlauf_h auch im Fall "kein Heizbedarf"."""
    erg = _ruf(_config([ABEND]), WARM, 10, learned_target_hour=18.5,
               name_override="CalcStart-Abend", target_uhr_override=17,
               etappen_filter=["abend"])
    d = erg.regel_dict
    assert d["learned_zapf_hour"] == 18.5
    assert d["ziel_vorlauf_h"] == 1.0
    assert d["target_hour"] == pytest.approx(17.5)


def test_unerreichbares_ziel_liefert_plan_mit_kennzeichnung():
    """Boiler-Max erreicht (Fuehler "max") -> Hinweis "nicht erreichbar"
    und kein Start - Plan-Daten fuer die WebApp trotzdem vorhanden."""
    erg = _ruf(_config([MITTAG]), TEMPS_BOILER_MAX, 9, 30,
               boiler_max_fuehler="max")
    assert erg.einschalten is not True
    assert "nicht erreichbar" in erg.grund
    d = erg.regel_dict
    assert d is not None
    assert d["unerreichbar"] is True
    assert d["kein_heizbedarf"] is True
    assert d["planned_start_hour"] is None
    assert d["target_hour"] == 12.0
    plan = d["etappen"]
    assert plan and plan[0]["erreichbar"] is False


def test_ziel_erreicht_ohne_etappen_liefert_minimalen_plan():
    """Config ohne Etappen: auch der Zweig "Soll bereits erreicht" liefert
    Zielzeit + Kennzeichnung (WebApp-Hinweis statt leerer Karte)."""
    erg = _ruf(_config(), WARM, 10)
    assert erg.einschalten is not True
    assert "bereits erreicht" in erg.grund
    d = erg.regel_dict
    assert d is not None
    assert d["kein_heizbedarf"] is True
    assert d["unerreichbar"] is False
    assert d["target_hour"] == 17.0
    assert d["hours_needed"] == 0.0
    assert d["planned_start_hour"] is None
    assert "etappen" not in d


def test_mit_heizbedarf_bleibt_der_plan_unveraendert():
    """Regression: Bei echtem Heizbedarf bleibt planned_start_hour eine
    Uhrzeit und es wird kein "kein_heizbedarf" gesetzt."""
    erg = _ruf(_config([ABEND]), {"unten": 36.0, "mittig": 39.0, "oben": 45.0},
               14, 0)
    d = erg.regel_dict
    assert d is not None
    assert not d.get("kein_heizbedarf")
    assert d["hours_needed"] > 0.0
    assert d["planned_start_hour"] is not None
    assert d["etappen"][0]["hours_needed"] > 0.0
