"""Tests fuer den Start-/Stopp-Watchdog (haengender Kompressor)."""
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest  # noqa: E402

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


# ── False-Positive-Regressionen (Befund 11.12.2026) ──────────────────────

def _state3(kompressor_ein, unten=40.0, mittig=None, oben=None, verd=None,
            ausschaltpunkt=None):
    control = SimpleNamespace(
        kompressor_ein=kompressor_ein,
        aktueller_ausschaltpunkt=ausschaltpunkt,
    )
    return SimpleNamespace(
        control=control,
        sensors=SimpleNamespace(
            t_unten=unten, t_mittig=mittig, t_oben=oben, t_verd=verd),
    )


def test_langsames_echtes_heizen_nahe_ziel_kein_false_positive():
    """Legionellen-Endphase: unten +0,7 K/20 min (< alte 1-K-Schwelle).

    Vor dem Fix loeste genau das "haengt" aus, obwohl unten/mittig
    weiter stiegen und der Lauf sein Ziel erreichte (08.12.2026).
    """
    now = datetime(2026, 12, 8, 15, 12, 0)
    state = _state3(True, unten=57.8, mittig=58.0, oben=59.0, verd=14.0,
                    ausschaltpunkt=60.0)
    wd.pruefe_start_stop(state, now=now)
    state.sensors.t_unten = 58.5
    state.sensors.t_mittig = 58.6
    state.sensors.t_oben = 59.3
    ergebnis = wd.pruefe_start_stop(state, now=now + timedelta(minutes=20))
    assert ergebnis["status"] == "ok"
    assert ergebnis["delta_unten_k"] == pytest.approx(0.7)
    assert ergebnis["rate_c_h"] is not None and ergebnis["rate_c_h"] >= 0.5


def test_fenster_trend_an_mittig_reicht_als_betriebsbeweis():
    """Unten saettigt, mittig steigt noch -> kein Haenger."""
    now = datetime(2026, 12, 7, 17, 0, 0)
    state = _state3(True, unten=43.0, mittig=43.5, oben=49.0, verd=11.0,
                    ausschaltpunkt=60.0)
    wd.pruefe_start_stop(state, now=now)
    state.sensors.t_unten = 43.2
    state.sensors.t_mittig = 44.1
    ergebnis = wd.pruefe_start_stop(state, now=now + timedelta(minutes=25))
    assert ergebnis["status"] == "ok"


def test_verdampfer_abfall_belegt_kaeltearbeit():
    """Unten flach, aber t_verd faellt deutlich -> kein Haenger."""
    now = datetime(2026, 12, 9, 18, 30, 0)
    state = _state3(True, unten=41.0, mittig=44.0, oben=49.0, verd=17.0,
                    ausschaltpunkt=42.0)
    wd.pruefe_start_stop(state, now=now)
    state.sensors.t_unten = 41.1
    state.sensors.t_verd = 12.0
    ergebnis = wd.pruefe_start_stop(state, now=now + timedelta(minutes=30))
    assert ergebnis["status"] == "ok"


def test_echtes_plateau_nahe_ausschaltpunkt_haengt():
    """Nahe am Ziel + alle Fuehler flach -> echter Haenger bleibt sichtbar."""
    now = datetime(2026, 12, 8, 15, 0, 0)
    state = _state3(True, unten=58.0, mittig=58.5, oben=59.0, verd=14.0,
                    ausschaltpunkt=60.0)
    wd.pruefe_start_stop(state, now=now)
    state.sensors.t_unten = 58.05
    state.sensors.t_mittig = 58.55
    state.sensors.t_oben = 59.05
    ergebnis = wd.pruefe_start_stop(state, now=now + timedelta(minutes=25))
    assert ergebnis["status"] == "haengt"


def test_vollstaendiger_stillstand_haengt():
    """Kein Trend, keine Rate, kein Verdampfer-Abfall -> haengt."""
    now = datetime(2026, 12, 7, 12, 0, 0)
    state = _state3(True, unten=30.0, mittig=32.0, oben=45.0, verd=15.0,
                    ausschaltpunkt=42.0)
    wd.pruefe_start_stop(state, now=now)
    state.sensors.t_unten = 30.05
    state.sensors.t_mittig = 32.05
    state.sensors.t_verd = 14.8
    ergebnis = wd.pruefe_start_stop(state, now=now + timedelta(minutes=30))
    assert ergebnis["status"] == "haengt"
    assert "Watchdog" in ergebnis["grund"]


if __name__ == "__main__":
    import pytest

    pytest.main([__file__, "-v"])