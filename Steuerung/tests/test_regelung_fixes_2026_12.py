# -*- coding: utf-8 -*-
"""Regressionstests zu den Regelungs-Fixes 12/2026.

1. CalcStart bleibt bei Solar-Stale aktiv (Komfortgarantie mit Netz-Fallback).
2. CalcStart braucht nur `unten`; fehlende optionale Fuehler deaktivieren
   nicht die gesamte Garantie.
3. Der Netz-Fallback ist je Etappe freigegeben (Mittag 10:00, Abend 16:00)
   statt pauschal ab 0:00.
"""
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from json_config import WPSteuerungConfig  # noqa: E402
from priority_control import bewerte_alle_regeln  # noqa: E402
from regel_calculated_start import evaluate_calculated_start  # noqa: E402


def _cfg() -> WPSteuerungConfig:
    pfad = os.path.join(
        os.path.dirname(__file__), "..", "wp_steuerung_parameter.json"
    )
    with open(pfad, encoding="utf-8") as datei:
        cfg = WPSteuerungConfig(**json.load(datei))
    # P1b: Die Live-Abend-Etappe hat nutzbares_volumen_l=120. Diese
    # Regressionen pruefen Netz-Fallback/Stale mit dem FUEHLER-Ziel -
    # darum hier explizit ohne Volumen-Ziel (Feld auf None).
    for _et in cfg.calculated_start.etappen:
        object.__setattr__(_et, "nutzbares_volumen_l", None)
    return cfg


def _ergebnis(truke, override_entfernen=False):
    """Abend-Regel um 16:30 ohne erneuerbare Quelle."""
    kwargs = {}
    if not override_entfernen:
        kwargs["netz_fallback_ab_uhr_override"] = 16
    return evaluate_calculated_start(
        _cfg().calculated_start,
        truke,
        16, 30,
        learned_heating_rate_unten=4.0,
        learned_heating_rate_gesamt=2.0,
        # Zapfzeit 18:00 - 1 h Vorlauf = wirksame Zielzeit 17:00 (Aufruf 16:30).
        learned_target_hour=18.0,
        feedin_watt=0.0,
        soc=10.0,
        pv_acpower=0.0,
        battery_power=0.0,
        name_override="CalcStart-Abend",
        target_uhr_override=17,
        etappen_filter=["abend"],
        now_month=12,
        **kwargs,
    )


def test_calcstart_bleibt_bei_solar_stale_aktiv():
    """Stale pausiert PV-Regeln - aber nicht die Komfortgarantie."""
    _gewinner, alle = bewerte_alle_regeln(
        config=_cfg(),
        temp_dict={"oben": 42.0, "mittig": 41.0, "unten": 40.0, "verd": None},
        pv_leistung=0.0,
        kompressor_ein=False,
        # 16:30 statt 17:30: Zapfzeit 18:00 - 1 h Vorlauf = Ziel 17:00.
        # Vor der wirksamen Zielzeit muss die Garantie noch feuern
        # (Spaetest-/Notfall-Zweig), danach greift nur noch der enge
        # Nach-Zielzeit-Fallback fuer grosse Defizite.
        now=datetime(2026, 12, 2, 16, 30),
        soc=10.0,
        pv_acpower=0.0,
        battery_power=0.0,
        learned_heating_rate_unten=4.0,
        learned_heating_rate_gesamt=2.0,
        learned_target_hour=18.0,
        fc_ratio=1.0,
        solar_stale=True,
    )
    cs = next(e for e in alle if e.name == "CalcStart-Abend")
    assert cs.aktiv is True, cs.grund
    assert cs.einschalten is True, cs.grund
    assert getattr(cs, "reason_code", None) == "start"
    # Die PV-Quelle wird verworfen ("Daten stale"), die Garantie startet aber.
    # Saisonale Presets (Dezember = Winter-Fit) aendern die Heizzeit und
    # damit, ob der Spaetest-Start- oder der ZU-SPAET-Zweig feuert - beide
    # muessen die Garantie mit "Quelle:" bzw. Notfall-Grund bedienen.
    assert "Quelle:" in cs.grund or "Notfall" in cs.grund, cs.grund


def test_calcstart_arbeitet_ohne_optionalen_fuehler():
    """Ein fehlendes `mittig`/`oben` darf die Abendgarantie nicht kippen."""
    for truke in (
        {"unten": 40.0, "mittig": None, "oben": 42.0},
        {"unten": 40.0, "mittig": None, "oben": None},
    ):
        erg = _ergebnis(truke)
        assert erg.aktiv is True, erg.grund
        assert erg.einschalten is True, erg.grund
        assert "Sensoren nicht verfuegbar" not in erg.grund


def test_nur_unten_fehlt_macht_regel_inaktiv():
    """Der Referenzfuehler bleibt zwingend - fail-safe ohne Phantommessung."""
    erg = _ergebnis({"unten": None, "mittig": 41.0, "oben": 42.0})
    assert erg.aktiv is False
    assert "unten" in erg.grund


def test_deployment_config_hat_etappenweise_netzfreigabe():
    cfg = _cfg()
    assert cfg.calculated_start.netz_fallback_ab_uhr == 12
    freigaben = {
        e.name: e.netz_fallback_ab_uhr for e in cfg.calculated_start.etappen
    }
    assert freigaben == {"Mittag": 10, "Abend": 16}


def test_netzfallback_override_bestimmt_startzeit():
    """Gleiche Situation: ab 10 Uhr EIN, ab 16 Uhr noch warte."""
    cfg = _cfg()

    def mittag(override):
        return evaluate_calculated_start(
            cfg.calculated_start,
            {"unten": 40.0, "mittig": 38.0, "oben": 45.0},
            11, 0,
            learned_heating_rate_unten=3.0,
            learned_heating_rate_gesamt=2.0,
            learned_target_hour=17.0,
            feedin_watt=0.0,
            soc=10.0,
            pv_acpower=0.0,
            battery_power=0.0,
            name_override="CalcStart-Mittag",
            target_uhr_override=12,
            etappen_filter=["mittag"],
            now_month=12,
            netz_fallback_ab_uhr_override=override,
        )

    assert mittag(10).einschalten is True
    assert mittag(16).einschalten is not True


def test_engine_reicht_etappen_freigabe_weiter():
    """Die Prioritaets-Engine muss den Etappenwert an CalcStart durchreichen."""
    gemeinsam = dict(
        config=_cfg(),
        temp_dict={"oben": 45.0, "mittig": 38.0, "unten": 40.0, "verd": None},
        pv_leistung=0.0,
        kompressor_ein=False,
        soc=10.0,
        pv_acpower=0.0,
        battery_power=0.0,
        learned_heating_rate_unten=3.0,
        learned_heating_rate_gesamt=2.0,
        learned_target_hour=17.0,
        fc_ratio=1.0,
    )
    _, frueh = bewerte_alle_regeln(now=datetime(2026, 12, 2, 9, 0), **gemeinsam)
    _, spaet = bewerte_alle_regeln(now=datetime(2026, 12, 2, 11, 0), **gemeinsam)
    cs_frueh = next(e for e in frueh if e.name == "CalcStart-Mittag")
    cs_spaet = next(e for e in spaet if e.name == "CalcStart-Mittag")
    assert cs_frueh.einschalten is not True, cs_frueh.grund
    assert cs_spaet.einschalten is True, cs_spaet.grund
