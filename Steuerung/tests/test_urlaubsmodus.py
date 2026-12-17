"""Tests: Urlaubsmodus als eigener Steuermodus ohne Abweichungs-Soll."""
import os
import sys
from datetime import datetime

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from json_config import WPSteuerungConfig  # noqa: E402
from priority_control import bewerte_alle_regeln  # noqa: E402
from regel_urlaubsmodus import evaluate_urlaubsmodus  # noqa: E402


def test_urlaubsmodus_inaktiv():
    ergebnis = evaluate_urlaubsmodus(
        aktiv=False, kompressor_ein=False, prioritaet=109
    )
    assert ergebnis.aktiv is False
    assert ergebnis.einschalten is None


def test_urlaubsmodus_blockiert_neuen_start():
    ergebnis = evaluate_urlaubsmodus(
        aktiv=True, kompressor_ein=False, prioritaet=109
    )
    assert ergebnis.aktiv is True
    assert ergebnis.einschalten is False
    assert ergebnis.prioritaet == 109


def test_urlaubsmodus_ohne_aktion_bei_laufendem_zyklus():
    ergebnis = evaluate_urlaubsmodus(
        aktiv=True, kompressor_ein=True, prioritaet=109
    )
    assert ergebnis.einschalten is None


def _config():
    cfg = WPSteuerungConfig()
    cfg.calculated_start.etappen = []
    cfg.calculated_start.target_uhr = 17
    cfg.calculated_start.target_mittag_uhr = 12
    cfg.calculated_start.netz_fallback_erlaubt = True
    cfg.calculated_start.netz_fallback_ab_uhr = 12
    cfg.abweichung.aktiv = False
    cfg.notfallschutz.aktiv = False
    cfg.legionellen.aktiv = False
    cfg.einspeisung.aktiv = False
    cfg.pv_ueberschuss.aktiv = False
    cfg.adaptive_pv.aktiv = False
    cfg.forecast.aktiv = False
    cfg.komfort.aktiv = False
    cfg.zeitfenster.aktiv = False
    cfg.batterie.aktiv = False
    cfg.mindest_temp.aktiv = False
    cfg.pv_regeln = []
    return cfg


def _bewerte(cfg, urlaub, kompressor=False):
    return bewerte_alle_regeln(
        config=cfg,
        temp_dict={"oben": 40.0, "mittig": 35.0, "unten": 30.0, "verd": 10.0},
        pv_leistung=0.0,
        kompressor_ein=kompressor,
        now=datetime(2026, 12, 17, 18, 0),
        pv_acpower=0.0,
        battery_power=0.0,
        urlaubsmodus_aktiv=urlaub,
        lauf_start_regel="CalcStart-Mittag" if kompressor else None,
    )


def test_ohne_urlaub_gewinnt_calcstart():
    gewinner, _ = _bewerte(_config(), urlaub=False)
    assert gewinner is not None
    assert gewinner.name.startswith("CalcStart")
    assert gewinner.einschalten is True


def test_urlaub_gewinnt_statt_neuen_heizstarts():
    gewinner, alle = _bewerte(_config(), urlaub=True)
    assert gewinner is not None
    assert gewinner.name == "Urlaubsmodus"
    assert gewinner.einschalten is False
    urlaub = next(e for e in alle if e.name == "Urlaubsmodus")
    assert urlaub.prioritaet == 109


def test_urlaub_beendet_laufenden_zyklus_nicht_gewaltsam():
    gewinner, alle = _bewerte(_config(), urlaub=True, kompressor=True)
    assert gewinner is not None
    assert gewinner.name.startswith("CalcStart")
    assert gewinner.einschalten is True
    urlaub = next(e for e in alle if e.name == "Urlaubsmodus")
    assert urlaub.einschalten is None


def test_urlaub_ueberstimmt_auch_hohe_calcstart_prioritaet():
    cfg = _config()
    cfg.calculated_start.prioritaet = 109
    gewinner, _ = _bewerte(cfg, urlaub=True)
    assert gewinner is not None
    assert gewinner.name == "Urlaubsmodus"


def test_urlaubsmodus_prioritaet_folgt_notfallschutz():
    cfg = _config()
    cfg.notfallschutz.prioritaet = 105
    _, alle = _bewerte(cfg, urlaub=True)
    urlaub = next(e for e in alle if e.name == "Urlaubsmodus")
    assert urlaub.prioritaet == 104
