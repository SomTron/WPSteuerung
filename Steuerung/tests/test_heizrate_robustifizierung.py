"""Robustifizierung des Heizraten-Lernens (12/2026).

1) Erster Sample nur gedaempft (50 % Default + 50 % Messung).
2) Sprungbegrenzung: Zielwert je Zyklus auf +/-20 % des bisherigen
   Werts geklemmt, bevor die EWMA mittelt (unten + mitte).
3) Fehlende Sensorwerte werden nicht als 0.0 C interpretiert; der
   Zyklus zaehlt dann nicht zur Rate.
4) Plausible Zapfung WAEHREND eines Heizzyklus schliesst ihn vom
   Raten- und Modelllernen aus.
5) Fruehling/Herbst getrennt gelernt; Altbestand "transition" bleibt
   als Fallback erhalten.
"""
from datetime import datetime, timedelta

import pytest

from learning_engine import LearningEngine, _get_season


def _engine(tmp_path):
    return LearningEngine(data_path=str(tmp_path / "lern.json"))


def _zyklus(eng, start, unten_vor, mitte_vor, unten_nach, mitte_nach,
            minuten=60, oben_vor=42.0, oben_nach=43.0):
    eng.update(start, {"unten": unten_vor, "mittig": mitte_vor,
                       "oben": oben_vor}, True)
    eng.update(start + timedelta(minutes=minuten),
               {"unten": unten_nach, "mittig": mitte_nach,
                "oben": oben_nach}, False)


class TestErstsprungUndSprungbegrenzung:
    def test_erster_sample_ist_gedaempft(self, tmp_path):
        eng = _engine(tmp_path)
        # Messung 6.0 K/h unten; gedaempft: 0.5*3.0 + 0.5*6.0 = 4.5.
        _zyklus(eng, datetime(2026, 12, 15, 10, 0), 36.0, 38.0, 42.0, 41.0)
        hr = eng.data.heat_rates["winter"]
        assert hr["count"] == 1
        assert hr["avg"] == pytest.approx(4.5, abs=0.01)

    def test_sprung_je_zyklus_begrenzt(self, tmp_path):
        eng = _engine(tmp_path)
        eng.data.heat_rates["winter"] = {"avg": 3.0, "count": 5}
        # Messung 12 K/h (Ausreisser) -> Ziel auf 3.6 geklemmt,
        # EWMA alpha .1: 3.0*.9 + 3.6*.1 = 3.06 (statt 3.9 ohne Begrenzung).
        _zyklus(eng, datetime(2026, 12, 15, 10, 0), 30.0, 38.0, 42.0, 41.0)
        hr = eng.data.heat_rates["winter"]
        assert hr["avg"] == pytest.approx(3.06, abs=0.02), hr
        assert hr["avg"] < 3.5


class TestSensorUndZapfTor:
    def test_fehlender_sensor_zaehlt_nicht(self, tmp_path):
        eng = _engine(tmp_path)
        start = datetime(2026, 12, 15, 10, 0)
        eng.update(start, {"unten": None, "mittig": 38.0, "oben": 42.0}, True)
        eng.update(start + timedelta(minutes=60),
                   {"unten": 42.0, "mittig": 41.0, "oben": 43.0}, False)
        hr = eng.data.heat_rates.get("winter", {})
        assert hr.get("count", 0) == 0

    def test_zapfung_waehrend_zaehlt_nicht(self, tmp_path):
        eng = _engine(tmp_path)
        start = datetime(2026, 12, 15, 10, 0)
        # Plausible Zapfung mitten im Zyklusfenster eintragen.
        eng.data.usage_events.append({
            "timestamp": (start + timedelta(minutes=30)).isoformat(),
            "plausibel": True,
        })
        _zyklus(eng, start, 36.0, 38.0, 42.0, 41.0)
        hr = eng.data.heat_rates.get("winter", {})
        assert hr.get("count", 0) == 0


class TestSaisontrennung:
    def test_fruehling_und_herbst_getrennt(self):
        assert _get_season(4) == "fruehling"
        assert _get_season(10) == "herbst"
        assert _get_season(1) == "winter"
        assert _get_season(7) == "summer"

    def test_transition_fallback_im_getter(self, tmp_path):
        eng = _engine(tmp_path)
        # Altbestand transition, keine eigenen herbst-Samples.
        eng.data.heat_rates["transition"] = {"avg": 4.4, "count": 10}
        assert eng.get_learned_heating_rate(10, "unten") == pytest.approx(4.4)

    def test_neuer_bucket_gewinnt_vor_altbestand(self, tmp_path):
        eng = _engine(tmp_path)
        eng.data.heat_rates["transition"] = {"avg": 4.4, "count": 10}
        eng.data.heat_rates["herbst"] = {"avg": 5.0, "count": 10}
        assert eng.get_learned_heating_rate(10, "unten") == pytest.approx(5.0)
