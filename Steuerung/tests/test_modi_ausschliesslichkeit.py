"""Tests: Bademodus und Urlaubsmodus sind sich ausschließende Modi."""
import os
import sys
from types import SimpleNamespace

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from modi import erzwinge_modus_ausschliesslichkeit, setze_modus  # noqa: E402


def _state(bade=False, urlaub=False):
    return SimpleNamespace(
        bademodus_aktiv=bade,
        urlaubsmodus_aktiv=urlaub,
    )


def test_aktivieren_schaltet_jeweils_anderen_modus_aus():
    state = _state(urlaub=True)
    assert setze_modus(state, "bademodus", True) is True
    assert state.bademodus_aktiv is True
    assert state.urlaubsmodus_aktiv is False

    assert setze_modus(state, "urlaubsmodus", True) is True
    assert state.urlaubsmodus_aktiv is True
    assert state.bademodus_aktiv is False


def test_deaktivieren_bleibt_unabhaengig():
    state = _state(bade=True)
    assert setze_modus(state, "urlaubsmodus", False) is True
    assert state.bademodus_aktiv is True

    state = _state(urlaub=True)
    assert setze_modus(state, "bademodus", False) is True
    assert state.urlaubsmodus_aktiv is True


def test_ungueltiger_modus_aendert_nichts():
    state = _state(bade=True)
    assert setze_modus(state, "unbekannt", True) is False
    assert state.bademodus_aktiv is True
    assert state.urlaubsmodus_aktiv is False


def test_altstand_mit_beiden_modi_hat_urlaub_vorrang():
    state = _state(bade=True, urlaub=True)
    erzwinge_modus_ausschliesslichkeit(state)
    assert state.urlaubsmodus_aktiv is True
    assert state.bademodus_aktiv is False
