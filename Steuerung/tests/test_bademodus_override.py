"""Bademodus muss die Abweichungs-Regel auch bei aktiv=false wirken lassen.

Befund 17.12.2026: Im Deployment steht `abweichung.aktiv=false`. Der
Bademodus hebt nur `abweichung.solltemperatur_c` um +3 K an - die Regel
blieb deaktiviert und der Schalter hatte keine Wirkung auf die Regelung
(Log: "Bademodus aktiv: Solltemperatur +3.0C auf 45.0C", Status
"Modus: Keine Regel aktiv"). Der Bademodus ist eine ausdrueckliche
Nutzer-Anforderung und muss die Regel deshalb aktivieren.
"""
import os
import sys

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from json_config import AbweichungConfig  # noqa: E402
from priority_control import evaluate_abweichung  # noqa: E402


def _abweichung_aus():
    """Deployment-Konfiguration: Abweichung aus, Soll 42 (+3 im Bademodus = 45)."""
    return AbweichungConfig(
        aktiv=False,
        solltemperatur_c=45.0,
        temperaturfuehler="unten",
        einschalten_bei_abweichung_k=4.9,
        ausschalten_bei_abweichung_k=0.0,
        schichtung_min_oben_c=42.0,
        quelle_warten=True,
        netz_notfall_offset_k=12.0,
    )


def _temperaturen():
    return {"oben": 42.6, "mitte": 41.9, "mittig": 41.9, "unten": 22.7}


def test_bademodus_aktiviert_deaktivierte_abweichungsregel():
    ergebnis = evaluate_abweichung(
        _abweichung_aus(),
        _temperaturen(),
        now_hour=18,
        nachtsperre_start=19,
        nachtsperre_ende=8,
        feedin_watt=-380.0,
        soc=15.0,
        bademodus_aktiv=True,
        pv_quelle_erlaubt=False,
    )
    assert ergebnis.aktiv is True, "Bademodus muss die Regel freischalten"
    assert ergebnis.einschalten is True, ergebnis.grund
    assert "45" in ergebnis.grund


def test_ohne_bademodus_bleibt_deaktivierte_abweichungsregel_aus():
    ergebnis = evaluate_abweichung(
        _abweichung_aus(),
        _temperaturen(),
        now_hour=18,
        nachtsperre_start=19,
        nachtsperre_ende=8,
        feedin_watt=-380.0,
        soc=15.0,
        bademodus_aktiv=False,
        pv_quelle_erlaubt=False,
    )
    assert ergebnis.aktiv is False
    assert ergebnis.einschalten is None
    assert "deaktiviert" in ergebnis.grund


def test_bademodus_hebt_42c_deckel_fuer_gewinnerregel_an():
    """Auch wenn eine hoeher priorisierte Regel gewinnt (z.B. CalcStart-Abend,
    Prio 82), darf die 42-C-Kappe den Bademodus nicht neutralisieren: der
    Ausschaltpunkt des Gewinners wird auf das erhoehte Soll (45 C) angehoben.
    """
    from types import SimpleNamespace

    from json_config import WPSteuerungConfig
    from pcl_setpoints import _begrenze_ohne_pv

    cfg = WPSteuerungConfig()
    cfg.abweichung.solltemperatur_c = 45.0
    gewinner = SimpleNamespace(name="CalcStart-Abend", einschalten=True)
    state = SimpleNamespace(
        bademodus_aktiv=True,
        solar=SimpleNamespace(energy_source="Netz", acpower=0.0, feedinpower=0.0),
    )
    assert _begrenze_ohne_pv(gewinner, 48.0, state, cfg) == 45.0

    state.bademodus_aktiv = False
    assert _begrenze_ohne_pv(gewinner, 48.0, state, cfg) == 42.0

