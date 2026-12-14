"""Gezielte Unit-Tests fuer den sicherheitskritischen Kern (Ergänzung).

Die bestehenden Tests decken die PV-/Netz-Mindestlaufzeit und die
Quellenklassifikation ab. Diese Datei ergaenzt die bislang nur indirekt
getesteten Pfade:

- `_effektive_mindestlaufzeit`: Notfallschutz (eigene kurze Schutzzeit) und
  Legionellen (sofort beenden nach Ziel) statt der vollen 60 min.
- `_effektive_ueberhitzung_schwelle`: Legionellen-Bypass (58 -> 65 C).
- `_pruefe_nachtabschaltung`: Start, der ueber den Cutoff hinauslaeuft, wird
  blockiert; davor erlaubt; Legionellen immer erlaubt.

Die Helfer liegen in `pcl_sicherheit.py` und sind in `priority_control_logic`
re-exportiert - die Tests rufen sie ueber ``pcl.<name>`` auf (wie der Rest).
"""
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import priority_control_logic as pcl  # noqa: E402


def _state(
    *,
    min_lauf=60,
    pv_min=10,
    notfall_min=20,
    bis_uhr=22,
    ueberhitzung=58.0,
    legionellen_max=65.0,
    legionellen_aktiv=False,
    nachlauf_min=0.0,
):
    """Minimal-State mit den von den Sicherheits-Helfern gelesenen Feldern."""
    return SimpleNamespace(
        priority_config=SimpleNamespace(
            zyklus=SimpleNamespace(
                mindestlaufzeit_minuten=min_lauf,
                pv_min_laufzeit_minuten=pv_min,
            ),
            notfallschutz=SimpleNamespace(
                mindestlaufzeit_min=notfall_min,
                bis_uhr=bis_uhr,
            ),
            sicherheit=SimpleNamespace(
                ueberhitzung_c=ueberhitzung,
                max_temp_c=48.0,
                boiler_max_hysterese_k=2.0,
                legionellen_nachlauf_min=nachlauf_min,
            ),
            legionellen=SimpleNamespace(legionellen_max_temp_c=legionellen_max),
        ),
        legionellen_aktiv=legionellen_aktiv,
        legionellen_temp_override=None,
        legionellen_end_time=None,
        control=SimpleNamespace(
            requested_rule_name=None,
            source_at_start=None,
            source_current=None,
            _lauf_start_source=None,
        ),
    )


# --- Mindestlaufzeit: Notfall & Legionellen --------------------------------

def test_notfallschutz_hat_eigene_kurze_mindestlaufzeit():
    """Ein Notfall-Lauf endet am Ausschaltpunkt - nicht erst nach 60 min."""
    state = _state(min_lauf=60, notfall_min=20)
    basis = timedelta(minutes=60)
    assert pcl._effektive_mindestlaufzeit(state, basis, "Notfallschutz") == timedelta(minutes=20)


def test_legionellen_beendet_sofort_nach_ziel():
    """Legionellen: Mindestlaufzeit 0 - nach Erreichen der Zieltemperatur AUS."""
    state = _state(min_lauf=60)
    basis = timedelta(minutes=60)
    assert pcl._effektive_mindestlaufzeit(state, basis, "Legionellen") == timedelta()


def test_notfall_ohne_konfigurationswert_faellt_auf_basis_zurueck():
    """Fehlt `mindestlaufzeit_min`, bleibt die uebergebene Basis erhalten."""
    state = _state(min_lauf=60, notfall_min=0)
    basis = timedelta(minutes=60)
    assert pcl._effektive_mindestlaufzeit(state, basis, "Notfallschutz") == basis


# --- Ueberhitzungsschwelle: Legionellen-Bypass -----------------------------

def test_ueberhitzung_ohne_legionellen_bleibt_basis():
    state = _state(ueberhitzung=58.0)
    assert pcl._effektive_ueberhitzung_schwelle(state) == 58.0


def test_ueberhitzung_waehrend_legionellenfahrt_angehoben():
    """Aktive Legionellenfahrt hebt den Schutz auf legionellen_max_temp_c (65)."""
    state = _state(ueberhitzung=58.0, legionellen_max=65.0, legionellen_aktiv=True)
    assert pcl._effektive_ueberhitzung_schwelle(state) == 65.0


# --- Nachtabschaltung (Cutoff) ---------------------------------------------

def test_start_vor_cutoff_erlaubt():
    """20:00 + 60 min = 21:00 < Cutoff 22:00 -> erlaubt."""
    state = _state(min_lauf=60, bis_uhr=22)
    now = datetime(2026, 11, 28, 20, 0, 0)
    erlaubt, grund = pcl._pruefe_nachtabschaltung(state, now, timedelta(minutes=60))
    assert erlaubt is True
    assert grund is None


def test_start_nach_cutoff_blockiert():
    """21:40 + 60 min = 22:40 > Cutoff 22:00 -> blockiert."""
    state = _state(min_lauf=60, bis_uhr=22)
    now = datetime(2026, 11, 28, 21, 40, 0)
    erlaubt, grund = pcl._pruefe_nachtabschaltung(state, now, timedelta(minutes=60))
    assert erlaubt is False
    assert grund and "Nachtabschaltung" in grund


def test_legionellen_start_immer_erlaubt_trotz_cutoff():
    """Legionellen laeuft bewusst ueber die Nacht - nie durch Cutoff blockieren."""
    state = _state(min_lauf=60, bis_uhr=22)
    now = datetime(2026, 11, 28, 21, 40, 0)
    erlaubt, grund = pcl._pruefe_nachtabschaltung(
        state, now, timedelta(minutes=60), regel_name="Legionellen"
    )
    assert erlaubt is True
    assert grund is None


def test_ohne_cutoff_immer_erlaubt():
    """Kein `bis_uhr` konfiguriert -> alte Logik, nie blockieren."""
    state = _state(min_lauf=60, bis_uhr=0)
    now = datetime(2026, 11, 28, 23, 50, 0)
    erlaubt, grund = pcl._pruefe_nachtabschaltung(state, now, timedelta(minutes=60))
    assert erlaubt is True
    assert grund is None


# --- Regelfuehler: explizites Feld vor Textsuche (14.12.2026) ---------------

def test_regelfuehler_explizites_feld_schlaegt_textsuche():
    """Ein Regeltext, der 'unten' beilaeufig nennt, darf den Fuehler nicht
    bestimmen - das explizite Feld `temperaturfuehler` gilt."""
    from rule_types import RegelErgebnis

    g = RegelErgebnis(
        name="CalcStart-Mittag", prioritaet=82, aktiv=True, einschalten=True,
        grund="Nach Zielzeit, aber unten 31.4C unter Soll 40C",
    )
    g.temperaturfuehler = "mitte"
    assert pcl._regelfuehler_fuer(g, 48.0, 47.7, 31.4) == 47.7


def test_regelfuehler_textsuche_bleibt_rueckfall():
    """Alt-/Fremd-Ergebnisse ohne Feld fallen auf die Textsuche zurueck."""
    from types import SimpleNamespace

    g = SimpleNamespace(
        name="Abweichung", grund="Soll 42C - mitte 40.0C = +2K",
        temperaturfuehler=None,
    )
    assert pcl._regelfuehler_fuer(g, 48.0, 40.0, 35.0) == 40.0


def test_regelfuehler_ohne_gewinner_ist_unten():
    assert pcl._regelfuehler_fuer(None, 48.0, 40.0, 35.0) == 35.0


if __name__ == "__main__":
    import pytest

    pytest.main([__file__, "-v"])