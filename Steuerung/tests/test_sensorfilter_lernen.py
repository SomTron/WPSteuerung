"""Sensorfilter vor Lernentscheidungen (12/2026).

1) SensorManager: Median-of-3 unterdrueckt einzelne Glitches.
2) LearningEngine.update(): unplausible Werte (-20..100 C ausserhalb)
   werden als None behandelt und loesen keine Zapf-/Komfort-/Raten-
   Entscheidungen aus.
"""
from datetime import datetime, timedelta

import pytest

from learning_engine import LearningEngine
from sensors import SensorManager


def _engine(tmp_path):
    return LearningEngine(data_path=str(tmp_path / "lern.json"))


class TestSensorManagerMedian:
    def test_einzelner_glitch_wird_unterdrueckt(self):
        sm = SensorManager(base_dir="/nonexistent")
        sid = sm.sensor_ids["unten"]
        assert sm._mediane(sid, 40.0) == pytest.approx(40.0)
        assert sm._mediane(sid, 40.2) == pytest.approx(40.2)
        # Glitch 85 C: Median (40.0, 40.2, 85) = 40.2 -> unterdrueckt.
        assert sm._mediane(sid, 85.0) == pytest.approx(40.2)

    def test_echter_sprung_kommt_nach_drei_samples(self):
        sm = SensorManager(base_dir="/nonexistent")
        sid = sm.sensor_ids["unten"]
        sm._mediane(sid, 40.0)
        sm._mediane(sid, 40.0)
        # Zapfung: unten faellt auf 25 - erst der dritte neue Wert
        # (Mehrheit im Fenster) schlaegt im Median durch.
        assert sm._mediane(sid, 25.0) == pytest.approx(40.0)
        assert sm._mediane(sid, 25.0) == pytest.approx(25.0)


class TestLernenginePlausibilitaet:
    def test_glitch_oben_loest_keine_komfort_verletzung_aus(self, tmp_path):
        eng = _engine(tmp_path)
        # 300 C ist unplausibel -> None -> keine Komfort-Verletzung,
        # kein Crash.
        eng.update(datetime(2026, 10, 15, 10, 0),
                   {"unten": 40.0, "mittig": 41.0, "oben": 300.0}, False)
        assert len(eng.data.komfort_verletzungen) == 0
        assert eng.data.usage_events == []

    def test_minus127_wird_verworfen(self, tmp_path):
        eng = _engine(tmp_path)
        eng.update(datetime(2026, 10, 15, 10, 0),
                   {"unten": -127.0, "mittig": 41.0, "oben": 42.0}, False)
        eng.update(datetime(2026, 10, 15, 10, 1),
                   {"unten": 40.0, "mittig": 41.0, "oben": 42.0}, False)
        eng.update(datetime(2026, 10, 15, 10, 8),
                   {"unten": 40.0, "mittig": 41.0, "oben": 42.0}, False)
        assert eng.data.usage_events == []

    def test_glitch_am_zyklusende_zaehlt_nicht_zur_rate(self, tmp_path):
        eng = _engine(tmp_path)
        start = datetime(2026, 12, 15, 10, 0)
        eng.update(start, {"unten": 36.0, "mittig": 38.0, "oben": 42.0}, True)
        # Endwert Glitch (300 C) -> sensor_ok False -> keine Rate.
        eng.update(start + timedelta(minutes=60),
                   {"unten": 300.0, "mittig": 41.0, "oben": 43.0}, False)
        hr = eng.data.heat_rates.get("winter", {})
        assert hr.get("count", 0) == 0
