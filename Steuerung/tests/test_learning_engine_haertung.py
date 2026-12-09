"""Tests fuer die Haertung der Learning-Engine (Clamps + Drift-Warnung)."""
import json
import os
import sys
import time

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import learning_engine as le  # noqa: E402


def _engine(tmp_path):
    return le.LearningEngine(data_path=str(tmp_path / "learning.json"))


def test_forecast_ratio_oben_geclampt(tmp_path):
    e = _engine(tmp_path)
    e.data.forecast_ratio = 5.0
    e.data.forecast_ratio_samples = 3
    # Konsistenz: Getter klemmt auf die Config-Grenze (2.0), nicht mehr
    # auf die alte Modulkonstante 3.0.
    assert e.get_forecast_ratio() == e.data.config.forecast_ratio_max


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


def test_unbekannter_config_key_verwirft_lernstand_nicht(tmp_path):
    """Ein Fremd-Key in der Config darf nicht den ganzen Lernstand loeschen.

    Vorher liess ``LearningConfig(**config_raw)`` bei einem unbekannten
    Schluessel einen TypeError fallen, der im Lade- except landete und alle
    gelernten Werte auf Defaults zuruecksetzte.
    """
    pfad = tmp_path / "learning.json"
    pfad.write_text(
        json.dumps(
            {
                "heat_rates": {"winter": {"avg": 5.5, "count": 10}},
                "config": {"heating_rate_ewma_alpha": 0.2, "unbekannter_key": 42},
                "version": 4,
            }
        ),
        encoding="utf-8",
    )
    e = le.LearningEngine(data_path=str(pfad))
    # Gelernte Rate bleibt erhalten (5.5), nicht auf Default 3.0 zurueckgesetzt.
    assert e.get_learned_heating_rate(1) == 5.5
    # Der unbekannte Config-Key wurde ignoriert, der bekannte uebernommen.
    assert e.data.config.heating_rate_ewma_alpha == 0.2


def test_malformed_heat_rates_stuerzen_nicht(tmp_path):
    """Fehlende/falsche Felder in heat_rates duerfen den Zyklus nicht kippen."""
    pfad = tmp_path / "learning.json"
    pfad.write_text(
        json.dumps(
            {
                "heat_rates": {"winter": {"avg": 5.0}, "summer": "kaputt"},
                "version": 4,
            }
        ),
        encoding="utf-8",
    )
    e = le.LearningEngine(data_path=str(pfad))
    # winter ohne count -> count 0 -> Default 3.0 (kein KeyError).
    assert e.get_learned_heating_rate(1) == 3.0
    # summer ist kein dict -> verworfen, Default 3.0.
    assert e.get_learned_heating_rate(7) == 3.0


def test_save_koalesziert_innerhalb_einer_sekunde(tmp_path):
    """Nicht erzwungenes _save() direkt nach einem Save wird uebersprungen."""
    e = _engine(tmp_path)
    assert not os.path.exists(e.data_path)
    # _letzte_speicherung auf "gerade eben" -> nicht erzwungener Save wird
    # koalesziert (kein Write).
    e._letzte_speicherung = time.monotonic()
    e._save()
    assert not os.path.exists(e.data_path)
    # force=True schreibt garantiert (Zyklus-Abschluss).
    e._save(force=True)
    assert os.path.exists(e.data_path)


if __name__ == "__main__":
    import pytest

    pytest.main([__file__, "-v"])