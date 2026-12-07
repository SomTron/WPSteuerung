"""Sichtbarkeit gelosterter Wochentags-Gates der Legionellen-Regel.

BEFUND 07.12.2026 (Produktion): Die Prophylaxe startete an einem Montag.
Das ist nur ueber zwei BEWUSSTE Ausnahmen erlaubt:
  1. Nachversuch einer abgebrochenen Fahrt (legionellen_unvollstaendig),
  2. Hygiene-Frist (max_tage_ohne_lauf, Default 14 Tage) - ohne sie koennte
     in einer PV-armen Winterwoche die Prophylaxe still ausfallen.
Bisher las sich die Startmeldung "faellig: Starte mit PV auf 60C" exakt wie
ein normaler Freitag-Start - das Log verriet NICHT, welche Ausnahme das
Wochentags-Gate gelöst hatte. Der Grund steht jetzt in der Meldung.
"""
import os
import sys
from datetime import datetime

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from json_config import LegionellenConfig  # noqa: E402

# Montag, 10:21 - innerhalb des Startfensters (start_uhr=10, spaetest 16).
MONTAG = datetime(2026, 12, 7, 10, 21)
# Freitag, 10:21 - der normale, erlaubte Starttag.
FREITAG = datetime(2026, 6, 12, 10, 21)

TEMPS = {"oben": 50.0, "unten": 13.4, "mittig": 16.8, "verd": 13.3}


def _cfg():
    return LegionellenConfig(
        aktiv=True, prioritaet=90, target_temp_c=60.0,
        legionellen_max_temp_c=65.0, probezeit_minuten=10,
        bevorzugter_tag=4, letzter_tag=6,
        start_uhr=10.0, spaeteste_start_uhr=16,
        max_tage_ohne_lauf=14,
    )


def test_montag_ohne_ausnahme_blockt_weiterhin():
    """Grundregel bleibt: kein Start ausserhalb Fr-So (ohne Ausnahme)."""
    from priority_control import evaluate_legionellen
    erg = evaluate_legionellen(_cfg(), dict(TEMPS), MONTAG, pv_leistung=500.0)
    assert erg.einschalten is None
    assert "Nur Start an" in erg.grund


def test_hygiene_frist_loest_gate_auf_und_nennt_den_grund():
    """Letzter Lauf 20 Tage her (> Frist 14): Montag-Start ERLAUBT - und
    die Meldung nennt Frist, Tagesabstand und dass das Gate gelöst wurde."""
    from priority_control import evaluate_legionellen
    erg = evaluate_legionellen(
        _cfg(), dict(TEMPS), MONTAG,
        legionellen_last_done=datetime(2026, 11, 17),  # 20 Tage zurueck
        pv_leistung=500.0,
    )
    assert erg.einschalten is True
    assert "Hygiene-Notfall" in erg.grund
    assert "Frist von 14 Tagen" in erg.grund
    assert "20 Tagen" in erg.grund
    assert "bewusst geloest" in erg.grund


def test_nachversuch_startet_jeden_tag_und_nennt_den_grund():
    """Abgebrochene Fahrt (Flag persistiert): Nachversuch darf an Wochentagen
    weiterlaufen - die Meldung nennt den Nachversuch."""
    from priority_control import evaluate_legionellen
    erg = evaluate_legionellen(
        _cfg(), dict(TEMPS), MONTAG,
        legionellen_unvollstaendig=True,
        pv_leistung=500.0,
    )
    assert erg.einschalten is True
    assert "Nachversuch" in erg.grund
    assert "bewusst geloest" in erg.grund


def test_freitag_ohne_ausnahme_ohne_zusatz_meldung():
    """Normalpfad bleibt ruhig: am Freitag gibt es keinen Gate-Hinweis."""
    from priority_control import evaluate_legionellen
    erg = evaluate_legionellen(_cfg(), dict(TEMPS), FREITAG, pv_leistung=500.0)
    assert erg.einschalten is True
    assert "Starte mit PV" in erg.grund
    assert "bewusst geloest" not in erg.grund