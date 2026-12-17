"""Tests: Setpoints ohne gewinnende Regel beruecksichtigen Modus und Solarziel."""
import os
import sys
from types import SimpleNamespace

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from json_config import WPSteuerungConfig  # noqa: E402
import priority_control_logic as pcl  # noqa: E402


def _schreibe(cfg, bade=False, urlaub=False, sommer=False, pv=False):
    state = SimpleNamespace(
        priority_config=cfg,
        bademodus_aktiv=bade,
        urlaubsmodus_aktiv=urlaub,
        sommer_modus_aktiv=sommer,
        solar_stale=False,
        solar=SimpleNamespace(
            energy_source="PV" if pv else "Netz",
            acpower=100 if pv else 0,
            feedinpower=100 if pv else 0,
        ),
        control=SimpleNamespace(
            kompressor_ein=True,
            active_rule_sensor=None,
            requested_rule_name=None,
            winner_rule_name=None,
            effective_rule_name=None,
            _lauf_start_regel=None,
            previous_modus="Normalmodus",
            source_at_start=None,
            active_rule_name=None,
            effective_source=None,
            source_current=None,
            aktueller_einschaltpunkt=None,
            aktueller_ausschaltpunkt=None,
            komfort_aktiv=False,
        ),
    )
    effektiv = pcl._baue_effektive_config(state)
    pcl._schreibe_setpoints(state, None, [], effektiv)
    return state, effektiv


def test_ohne_gewinner_nutzt_calcstart_soll():
    state, _ = _schreibe(WPSteuerungConfig())
    assert state.control.aktueller_einschaltpunkt == 48.0
    assert state.control.aktueller_ausschaltpunkt == 42.0


def test_ohne_gewinner_nutzt_bademodus_soll():
    state, effektiv = _schreibe(WPSteuerungConfig(), bade=True)
    assert effektiv.calculated_start.solltemperatur_c == 45.0
    assert state.control.aktueller_ausschaltpunkt == 45.0


def test_ohne_gewinner_nutzt_sommer_soll():
    state, effektiv = _schreibe(WPSteuerungConfig(), sommer=True)
    assert effektiv.calculated_start.solltemperatur_c == 39.0
    assert state.control.aktueller_ausschaltpunkt == 39.0


def test_ohne_gewinner_nutzt_solarziel_mit_pv():
    state, effektiv = _schreibe(WPSteuerungConfig(), sommer=True, pv=True)
    assert effektiv.adaptive_pv.tmax_c == 46.0
    assert state.control.aktueller_ausschaltpunkt == 46.0


def test_urlaub_und_bade_nutzen_normales_auslaufziel():
    state, effektiv = _schreibe(WPSteuerungConfig(), bade=True, urlaub=True)
    assert effektiv.calculated_start.solltemperatur_c == 45.0
    assert state.control.aktueller_ausschaltpunkt == 42.0
