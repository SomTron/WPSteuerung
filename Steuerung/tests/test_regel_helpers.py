"""Tests fuer die zentralen Helfer in regel_helpers.py (Clock, Duplikate)."""
import os
import sys
from datetime import datetime

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import regel_helpers as rh  # noqa: E402


def test_parse_sensor_nutzt_injizierbare_zeit():
    """Die Warn-Drossel speichert den injizierten Zeitpunkt (nicht Realzeit)."""
    rh._sensor_warn_memo.clear()
    fester = datetime(2026, 1, 15, 12, 0)
    assert rh._parse_sensor({"unten": 200.0}, "unten", now=fester) is None
    assert rh._sensor_warn_memo.get("unten") == fester


def test_zeitfenster_ist_alias_von_nachtsperre():
    """_is_zeitfenster_active liefert fuer alle Stunden dasselbe wie _is_nachtsperre."""
    for h in range(24):
        assert rh._is_zeitfenster_active(h, 19, 8) == rh._is_nachtsperre(h, 19, 8)
        assert rh._is_zeitfenster_active(h, 8, 19) == rh._is_nachtsperre(h, 8, 19)


def test_energiequelle_ok_ist_bool_von_mit_grund():
    """_energiequelle_ok ist genau der boolesche Teil von _energiequelle_mit_grund."""
    args = dict(
        feedin_watt=100.0, soc=80.0, pv_min_watt=50.0,
        soc_min_prozent=90.0, max_netzkauf_watt=-50.0,
    )
    assert rh._energiequelle_ok(**args) == rh._energiequelle_mit_grund(**args)[0]


if __name__ == "__main__":
    import pytest

    pytest.main([__file__, "-v"])