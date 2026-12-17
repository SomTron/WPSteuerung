"""Tests: Bademodus steuert CalcStart, nicht die Abweichungs-Regel."""
import os
import sys
from types import SimpleNamespace

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from json_config import (  # noqa: E402
    AbweichungConfig,
    CalcEtappeConfig,
    WPSteuerungConfig,
)
from priority_control import evaluate_abweichung  # noqa: E402
import priority_control_logic as pcl  # noqa: E402
from pcl_setpoints import _begrenze_ohne_pv  # noqa: E402


def _abweichung_aus():
    return AbweichungConfig(
        aktiv=False,
        solltemperatur_c=42.0,
        temperaturfuehler="unten",
        einschalten_bei_abweichung_k=4.9,
        ausschalten_bei_abweichung_k=0.0,
        schichtung_min_oben_c=42.0,
        quelle_warten=True,
        netz_notfall_offset_k=12.0,
    )


def _temperaturen():
    return {"oben": 42.6, "mitte": 41.9, "mittig": 41.9, "unten": 22.7}


def _state(config, bademodus=True):
    return SimpleNamespace(
        priority_config=config,
        config=config,
        bademodus_aktiv=bademodus,
        urlaubsmodus_aktiv=False,
        sommer_modus_aktiv=False,
    )


def test_bademodus_aktiviert_deaktivierte_abweichungsregel_nicht():
    ergebnis = evaluate_abweichung(
        _abweichung_aus(),
        _temperaturen(),
        now_hour=18,
        nachtsperre_start=19,
        nachtsperre_ende=8,
        feedin_watt=-380.0,
        soc=15.0,
        bademodus_aktiv=True,
        pv_quelle_erlaubt=False,
    )
    assert ergebnis.aktiv is False
    assert ergebnis.einschalten is None
    assert "deaktiviert" in ergebnis.grund


def test_bademodus_verstaerkt_calcstart_ohne_abweichungs_soll():
    cfg = WPSteuerungConfig()
    cfg.calculated_start.etappen = [
        CalcEtappeConfig(name="Mittag", solltemperatur_c=40.0),
        CalcEtappeConfig(name="Abend", solltemperatur_c=42.0),
    ]
    original_soll = cfg.calculated_start.solltemperatur_c
    original_abweichung = cfg.abweichung.solltemperatur_c
    erhoehung = cfg.bademodus.solltemperatur_erhoehung_c

    effektiv = pcl._baue_effektive_config(_state(cfg))

    assert effektiv.abweichung.solltemperatur_c == original_abweichung
    assert effektiv.calculated_start.solltemperatur_c == original_soll + erhoehung
    assert [e.solltemperatur_c for e in effektiv.calculated_start.etappen] == [43.0, 45.0]
    assert effektiv.calculated_start.tmax_c == cfg.calculated_start.tmax_c
    # Die Original-Config bleibt unveraendert.
    assert cfg.calculated_start.solltemperatur_c == original_soll
    assert [e.solltemperatur_c for e in cfg.calculated_start.etappen] == [40.0, 42.0]


def test_bademodus_hebt_42c_deckel_fuer_gewinnerregel_an():
    cfg = WPSteuerungConfig()
    cfg.calculated_start.etappen = [
        CalcEtappeConfig(name="Abend", solltemperatur_c=42.0),
    ]
    effektiv = pcl._baue_effektive_config(_state(cfg))
    gewinner = SimpleNamespace(
        name="CalcStart-Abend",
        einschalten=True,
        regel_dict={"etappen": [{
            "name": "Abend",
            "solltemperatur_c": 45.0,
            "dringendste": True,
        }]},
    )
    state = SimpleNamespace(
        bademodus_aktiv=True,
        solar=SimpleNamespace(energy_source="Netz", acpower=0.0, feedinpower=0.0),
    )
    assert _begrenze_ohne_pv(gewinner, 48.0, state, effektiv) == 45.0

    state.bademodus_aktiv = False
    assert _begrenze_ohne_pv(gewinner, 48.0, state, effektiv) == 42.0


def test_bademodus_verwendet_eigene_etappe_fuer_deckel():
    cfg = WPSteuerungConfig()
    cfg.calculated_start.etappen = [
        CalcEtappeConfig(name="Mittag", solltemperatur_c=40.0),
        CalcEtappeConfig(name="Abend", solltemperatur_c=42.0),
    ]
    effektiv = pcl._baue_effektive_config(_state(cfg))
    gewinner = SimpleNamespace(
        name="CalcStart-Mittag",
        einschalten=True,
        regel_dict={"etappen": [
            {"name": "Mittag", "solltemperatur_c": 43.0},
            {"name": "Abend", "solltemperatur_c": 45.0},
        ]},
    )
    state = SimpleNamespace(
        bademodus_aktiv=True,
        solar=SimpleNamespace(energy_source="Netz", acpower=0.0, feedinpower=0.0),
    )
    assert _begrenze_ohne_pv(gewinner, 48.0, state, effektiv) == 43.0

