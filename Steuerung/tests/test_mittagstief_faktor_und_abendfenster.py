"""Mittagstief-Faktor aus Config + Abendfenster tagtyp-verdrahtet (12/2026).

1) mittagstief_faktor (Default 0.75) ersetzt die hartcodierten 0.75 in
   regel_helpers (Etappen) und regel_calculated_start (Fallback).
2) _hole_gelernte_werte uebergibt den Zieltages-Wochentag ans
   Abendfenster (mit TypeError-Fallback fuer alte Fakes).
"""
from datetime import datetime

import pytest

from json_config import CalcEtappeConfig, CalculatedStartConfig
import regel_helpers as rh
from priority_control import evaluate_calculated_start


def _cfg(faktor=0.75, mit_etappen=True):
    etappen = [CalcEtappeConfig(name="Mittag", ziel_uhr=12.0,
                                solltemperatur_c=40.0,
                                temperaturfuehler="mitte", puffer_h=0.5)] \
        if mit_etappen else []
    return CalculatedStartConfig(
        aktiv=True, solltemperatur_c=42.0, target_uhr=17, tmax_c=48.0,
        mittagstief_faktor=faktor, etappen=etappen,
    )


TEMPS = {"unten": 16.9, "mittig": 32.1, "oben": 41.5}
KOCH_PROFIL = {str(h): (2000.0 if 9 <= h <= 11 else 500.0) for h in range(6, 23)}


class TestMittagstiefFaktor:
    def test_faktor_wirkt_im_etappenplan(self):
        def dip(f):
            rh._ETAPPEN_CACHE.clear()
            r = evaluate_calculated_start(
                _cfg(f), TEMPS, 8, 0, surplus_profile=KOCH_PROFIL)
            return r.regel_dict["etappen"][0]["dip_aufschlag_h"]
        # 3 Tiefstunden: 3*0.75=2.25 (Default), 3*0.25=0.75, 3*1.0=3.0.
        assert dip(0.75) == pytest.approx(2.25, abs=0.01)
        assert dip(0.25) == pytest.approx(0.75, abs=0.01)
        assert dip(1.0) == pytest.approx(3.0, abs=0.01)

    def test_faktor_wirkt_im_fallback_ohne_etappen(self):
        def bedarf(f):
            r = evaluate_calculated_start(
                _cfg(f, mit_etappen=False), TEMPS, 8, 0,
                surplus_profile=KOCH_PROFIL)
            return r.regel_dict["hours_needed"]
        assert bedarf(1.0) > bedarf(0.25)

    def test_validierung(self):
        with pytest.raises(ValueError):
            CalculatedStartConfig(mittagstief_faktor=1.5)
        with pytest.raises(ValueError):
            CalculatedStartConfig(mittagstief_faktor=-0.1)


class TestAbendfensterVerdrahtung:
    def test_wochentag_wird_uebergeben(self, tmp_path, monkeypatch):
        from types import SimpleNamespace
        import pcl_pv
        from learning_engine import LearningEngine
        from json_config import WPSteuerungConfig

        aufrufe = []

        class _Eng(LearningEngine):
            def get_learned_evening_window(self, vorlauf_h=1.5,
                                           nachlauf_h=0.75, now=None,
                                           tage=14, min_samples=4,
                                           wochentag=None):
                aufrufe.append(wochentag)
                return (17.0, 20.0)

        eng = _Eng(data_path=str(tmp_path / "l.json"))
        cfg = WPSteuerungConfig()
        jetzt = datetime(2026, 10, 19, 10, 0)  # Montag
        state = SimpleNamespace(
            control=SimpleNamespace(kompressor_ein=False,
                                    _lauf_start_regel=None),
            solar=SimpleNamespace(acpower=None, pv_erzeugung=None,
                                  soc=None, hausverbrauch=None),
        )
        pcl_pv._hole_gelernte_werte(
            state, eng, {"unten": 30.0, "mittig": 35.0, "oben": 40.0},
            cfg, 0.0, None, None, 10.0, jetzt, None)
        assert aufrufe == [0], aufrufe  # Montag = 0
