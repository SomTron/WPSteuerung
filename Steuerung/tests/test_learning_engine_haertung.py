"""Tests fuer die Haertung der Learning-Engine (Clamps + Drift-Warnung)."""
import os
import sys

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import learning_engine as le  # noqa: E402


def _engine(tmp_path):
    return le.LearningEngine(data_path=str(tmp_path / "learning.json"))


def test_forecast_ratio_oben_geclampt(tmp_path):
    e = _engine(tmp_path)
    e.data.forecast_ratio = 5.0
    e.data.forecast_ratio_samples = 3
    assert e.get_forecast_ratio() == le.FORECAST_RATIO_MAX


def test_forecast_ratio_unten_geclampt(tmp_path):
    e = _engine(tmp_path)
    e.data.forecast_ratio = 0.1
    e.data.forecast_ratio_samples = 3
    assert e.get_forecast_ratio() == le.FORECAST_RATIO_MIN


def test_forecast_ratio_neutral_ohne_samples(tmp_path):
    e = _engine(tmp_path)
    e.data.forecast_ratio = 5.0
    e.data.forecast_ratio_samples = 1
    assert e.get_forecast_ratio() == 1.0


def test_heizrate_untergrenze(tmp_path):
    """Eine gelernte Rate <= 0 wird auf HEATING_RATE_MIN_C_H gehoben."""
    e = _engine(tmp_path)
    e.data.config.heating_rate_min_samples = 3
    e.data.heat_rates = {"winter": {"avg": 0.0, "count": 10}}
    assert e.get_learned_heating_rate(1) == le.HEATING_RATE_MIN_C_H


def test_lernstand_drift_meldet_ausreisser(tmp_path):
    e = _engine(tmp_path)
    e.data.forecast_ratio = 9.9
    e.data.forecast_ratio_samples = 5
    e.data.config.heating_rate_min_samples = 3
    e.data.heat_rates = {"winter": {"avg": 0.0, "count": 10}}
    drift = e.get_lernstand_drift()
    assert drift["anzahl"] >= 2
    assert any("forecast_ratio" in w for w in drift["warnungen"])
    assert any("Heizrate" in w for w in drift["warnungen"])


def test_lernstand_drift_leer_bei_plausiblen_werten(tmp_path):
    e = _engine(tmp_path)
    e.data.forecast_ratio = 1.0
    e.data.forecast_ratio_samples = 5
    e.data.config.heating_rate_min_samples = 3
    e.data.heat_rates = {"winter": {"avg": 4.0, "count": 10}}
    assert e.get_lernstand_drift()["anzahl"] == 0


def test_get_info_enthaelt_lernstand_drift(tmp_path):
    e = _engine(tmp_path)
    assert "lernstand_drift" in e.get_info()


if __name__ == "__main__":
    import pytest

    pytest.main([__file__, "-v"])