"""Tests fuer den Start-/Stopp-Watchdog (haengender Kompressor)."""
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import start_stop_watchdog as wd  # noqa: E402


def _state(kompressor_ein, t_unten=40.0, **control_extra):
    control = SimpleNamespace(kompressor_ein=kompressor_ein, **control_extra)
    return SimpleNamespace(control=control, sensors=SimpleNamespace(t_unten=t_unten))


def test_aus_setzt_zustand_zurueck():
    state = _state(False)
    state.control._watchdog_ein_seit = datetime(2026, 11, 28, 10, 0, 0)
    ergebnis = wd.pruefe_start_stop(state, now=datetime(2026, 11, 28, 10, 5, 0))
    assert ergebnis["status"] == "ok"
    assert state.control._watchdog_ein_seit is None


def test_ein_mit_temp_aenderung_ok():
    state = _state(True, t_unten=40.0)
    now = datetime(2026, 11, 28, 10, 0, 0)
    # Erster Aufruf: Startzeit + erste Temp merken.
    assert wd.pruefe_start_stop(state, now=now)["status"] == "ok"
    # 5 min spaeter, Temp unveraendert -> noch ok (unter Schwelle).
    assert wd.pruefe_start_stop(state, now=now + timedelta(minutes=5))["status"] == "ok"


def test_ein_ohne_temp_aenderung_lange_haengt():
    state = _state(True, t_unten=40.0)
    now = datetime(2026, 11, 28, 10, 0, 0)
    wd.pruefe_start_stop(state, now=now)  # Start + Temp merken
    # 25 min spaeter, Temp immer noch 40.0 -> haengt.
    ergebnis = wd.pruefe_start_stop(state, now=now + timedelta(minutes=25))
    assert ergebnis["status"] == "haengt"
    assert ergebnis["grund"] and "Watchdog" in ergebnis["grund"]


def test_temp_aenderung_zuruecksetzen_verhindert_haengt():
    state = _state(True, t_unten=40.0)
    now = datetime(2026, 11, 28, 10, 0, 0)
    wd.pruefe_start_stop(state, now=now)
    # 25 min spaeter, aber Temp ist gestiegen (>= 1 K) -> Timer reset, ok.
    state.sensors.t_unten = 42.0
    ergebnis = wd.pruefe_start_stop(state, now=now + timedelta(minutes=25))
    assert ergebnis["status"] == "ok"


def test_defensiv_bei_fehlendem_control():
    # Ohne control-Attribut: nie werfen, immer ok.
    state = SimpleNamespace()
    assert wd.pruefe_start_stop(state)["status"] == "ok"


if __name__ == "__main__":
    import pytest

    pytest.main([__file__, "-v"])