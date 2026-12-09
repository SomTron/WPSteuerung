"""Regression 09.12.2026: CalcStart-Mittag meldete fälschlich erreicht.

Live-Fall 09:28:17: Oben=54.8 C | Mittig=25.0 C | Unten=21.9 C.
CalcStart-Mittag (Soll 40 C an "mitte") meldete
"alle Etappenziele erreicht" - obwohl mittig erst 25 C hatte.

Ursache: Die Etappen-Simulation brach ab, sobald der SIMULIERTE
"oben"-Fühler die 48-C-Grenze erreichte. Das ist nicht das produktive
Boiler-Maximum: `sicherheit.boiler_max_fuehler` ist "unten" (der obere
Bereich wird erst vom Überhitzungsschutz bei 58 C begrenzt). Bei
geschichtetem Speicher (oben heiß, unten/mitte kalt) war die Etappe
also immer "unerreichbar" und wurde als "erreicht" fehlinterpretiert.

Fix: Die Simulation prüft denselben Referenzfühler wie die Produktion
(Default "unten", konfigurierbar inkl. "max"). Unerreichbare Etappen
melden jetzt "nicht erreichbar" statt "erreicht".
"""
from json_config import CalcEtappeConfig, CalculatedStartConfig
from priority_control import evaluate_calculated_start
import regel_helpers as rh


# Exakter Live-Zustand aus dem Log (09.12.2026, 09:29).
TEMPS = {"oben": 54.8, "mittig": 25.0, "unten": 21.9}
MITTAG = CalcEtappeConfig(name="Mittag", ziel_uhr=12.0, solltemperatur_c=40.0,
                          temperaturfuehler="mitte", puffer_h=0.5)


def _cfg():
    return CalculatedStartConfig(
        aktiv=True, solltemperatur_c=42.0, target_uhr=17, tmax_c=48.0,
        etappen=[MITTAG],
    )


def test_simulation_mit_unten_referenz_liefert_heizzeit():
    """Mit produktivem Referenzfühler "unten" hat die Mittag-Etappe Bedarf."""
    rh._ETAPPEN_CACHE.clear()
    erg = rh._etappen_heizzeit_h(TEMPS, MITTAG, boiler_max_c=48.0,
                                 boiler_max_fuehler="unten")
    assert erg is not None
    stunden, erreichbar = erg
    assert erreichbar is True, erg
    assert stunden > 0.0, erg


def test_simulation_mit_max_referenz_bleibt_unerreichbar():
    """Alte Semantik nur noch mit explizit "max" als Referenzfühler."""
    rh._ETAPPEN_CACHE.clear()
    erg = rh._etappen_heizzeit_h(TEMPS, MITTAG, boiler_max_c=48.0,
                                 boiler_max_fuehler="max")
    assert erg is not None
    _stunden, erreichbar = erg
    assert erreichbar is False, erg


def test_calcstart_mittag_meldet_nicht_erreicht():
    """Kein "alle Etappenziele erreicht" bei mittig 25 C (< 40 C Soll)."""
    rh._ETAPPEN_CACHE.clear()
    r = evaluate_calculated_start(
        _cfg(), TEMPS, 9, 30,
        boiler_max_fuehler="unten",
    )
    assert "alle Etappenziele erreicht" not in r.grund, r.grund


def test_calcstart_mittag_unerreichbar_meldung_bei_max():
    rh._ETAPPEN_CACHE.clear()
    r = evaluate_calculated_start(
        _cfg(), TEMPS, 9, 30,
        boiler_max_fuehler="max",
    )
    assert "nicht erreichbar" in r.grund, r.grund
    assert "alle Etappenziele erreicht" not in r.grund, r.grund
