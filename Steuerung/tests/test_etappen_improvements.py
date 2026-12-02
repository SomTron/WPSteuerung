# -*- coding: utf-8 -*-
"""Verbesserungen 1-4 der Etappen-/Vorwaertssimulation (regel_helpers).

#1 Nicht erreichbare Etappe (Boiler-Max) wird NICHT "dringendste" -> kein
   nutzloser Fruehstart.
#2 Die Vorwaertssimulation wird gecacht (10-s-Takt -> oft unveraendert).
#3 _mittagstief_stunden zaehlt die aktuelle Stunde, wenn current_time exakt
   auf der Stunde liegt.
#4 start_uhr / spaetester_start_uhr werden auf [0, 24] geklemmt.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from json_config import CalcEtappeConfig, CalculatedStartConfig  # noqa: E402
import regel_helpers as rh  # noqa: E402


def _cfg(etappen):
    return CalculatedStartConfig(aktiv=True, solltemperatur_c=42.0,
                                 target_uhr=17, tmax_c=48.0, etappen=etappen)


# Kalt unten, warme Mitte, oben bereits am Boiler-Max (48 C).
_TEMPS = {"unten": 30.0, "mittig": 38.0, "oben": 48.0}


class TestErreichbareEtappe:
    """#1: Nur erreichbare Etappen konkurieren um 'dringendste'."""

    @staticmethod
    def _patch(mapping, monkeypatch):
        """Ersetzt die Simulation durch feste (stunden, erreichbar)-Werte je Name."""
        def fake(temp_dict, etappe, parameter=None, max_h=8.0,
                 schritt_min=15, boiler_max_c=48.0):
            return mapping[etappe.name]
        monkeypatch.setattr(rh, "_etappen_heizzeit_h", fake)

    def test_unerreichbare_ist_nicht_dringendste(self, monkeypatch):
        # A erreichbar (2 h), B unerreichbar (0,25 h bis Boiler-Max) mit FRUEHER
        # Zielzeit -> B haette den kleineren Restpuffer. Ohne #1 wuerde B als
        # dringendste gewaehlt (nutzloser Fruehstart).
        self._patch({"A": (2.0, True), "B": (0.25, False)}, monkeypatch)
        a = CalcEtappeConfig(name="A", ziel_uhr=18.0, solltemperatur_c=40.0,
                             temperaturfuehler="mitte", puffer_h=0.5)
        b = CalcEtappeConfig(name="B", ziel_uhr=9.5, solltemperatur_c=55.0,
                             temperaturfuehler="mitte", puffer_h=0.5)
        ziel, soll, hours, plan = rh._etappen_plan(
            _cfg([b, a]), _TEMPS, current_time=9.0, ziel_uhr_default=17.0,
            boiler_max_c=48.0)
        plan_by = {e["name"]: e for e in plan}
        assert plan_by["B"]["erreichbar"] is False
        assert plan_by["A"]["erreichbar"] is True
        assert plan_by["B"].get("dringendste") is not True
        assert plan_by["A"].get("dringendste") is True
        assert ziel == plan_by["A"]["ziel_uhr"]
        assert hours == plan_by["A"]["hours_needed"]

    def test_nur_unerreichbare_kein_start(self, monkeypatch):
        """Sind ALLE Etappen unerreichbar, wird kein Start erzwungen."""
        self._patch({"B": (0.25, False)}, monkeypatch)
        b = CalcEtappeConfig(name="B", ziel_uhr=9.5, solltemperatur_c=55.0,
                             temperaturfuehler="mitte", puffer_h=0.5)
        ziel, soll, hours, plan = rh._etappen_plan(
            _cfg([b]), _TEMPS, current_time=9.0, ziel_uhr_default=17.0,
            boiler_max_c=48.0)
        assert hours == 0.0, "unerreichbare Etappe darf keinen Start erzwingen"
        assert plan[0]["erreichbar"] is False


class TestSimulationCache:
    """#2: Ergebnis der Vorwaertssimulation wird gecacht."""

    def test_zweiter_aufruf_aus_cache(self):
        rh._ETAPPEN_CACHE.clear()
        a = CalcEtappeConfig(name="A", ziel_uhr=18.0, solltemperatur_c=40.0,
                             temperaturfuehler="unten", puffer_h=0.5)
        r1 = rh._etappen_heizzeit_h(_TEMPS, a)
        r2 = rh._etappen_heizzeit_h(_TEMPS, a)
        assert r1 is r2, "zweiter Aufruf muss das gecachte Objekt liefern"
        assert len(rh._ETAPPEN_CACHE) == 1

    def test_andere_temperaturen_neuer_key(self):
        rh._ETAPPEN_CACHE.clear()
        a = CalcEtappeConfig(name="A", ziel_uhr=18.0, solltemperatur_c=40.0,
                             temperaturfuehler="unten", puffer_h=0.5)
        r1 = rh._etappen_heizzeit_h(_TEMPS, a)
        andere = {"unten": 20.0, "mittig": 38.0, "oben": 48.0}
        r2 = rh._etappen_heizzeit_h(andere, a)
        assert r1 is not r2, "andere Temperaturen -> neue Simulation"
        assert len(rh._ETAPPEN_CACHE) == 2


class TestAktuelleStunde:
    """#3: current_time exakt auf der Stunde -> aktuelle Stunde zaehlt."""

    def test_aktuelle_stunde_zaehlt(self):
        # 08:00, nur Stunde 8 ist ein Tief (2000 W), Rest 500 W.
        profil = {str(h): (2000.0 if h == 8 else 500.0) for h in range(6, 23)}
        anzahl, label = rh._mittagstief_stunden(
            8.0, 12.0, profil, schwelle_w=800.0, relativ_faktor=0.0)
        assert anzahl == 1.0, "Stunde 8 (aktuell, voll vor uns) muss zaehlen"
        assert label == "8-9 Uhr"

    def test_teilstunde_ueberspringt_aktuelle(self):
        # 08:30 -> Stunde 8 ist teil-verstrichen, wird uebersprungen.
        profil = {str(h): (2000.0 if h == 8 else 500.0) for h in range(6, 23)}
        anzahl, _ = rh._mittagstief_stunden(
            8.5, 12.0, profil, schwelle_w=800.0, relativ_faktor=0.0)
        assert anzahl == 0.0, "teil-verstrichene Stunde 8 darf nicht zaehlen"


class TestStartzeitKlammer:
    """#4: start_uhr / spaetester_start_uhr bleiben in [0, 24]."""

    def test_startzeiten_nicht_negativ(self, monkeypatch):
        # Heizzeit 8 h, Ziel 08:00 (current 07:00) -> start 0, spaetester -0,5.
        monkeypatch.setattr(
            rh, "_etappen_heizzeit_h",
            lambda temp_dict, etappe, parameter=None, max_h=8.0,
            schritt_min=15, boiler_max_c=48.0: (8.0, True))
        e = CalcEtappeConfig(name="E", ziel_uhr=8.0, solltemperatur_c=46.0,
                             temperaturfuehler="unten", puffer_h=0.5)
        _, _, _, plan = rh._etappen_plan(
            _cfg([e]), _TEMPS, current_time=7.0, ziel_uhr_default=17.0,
            boiler_max_c=48.0)
        eintrag = plan[0]
        assert 0.0 <= eintrag["start_uhr"] <= 24.0
        assert 0.0 <= eintrag["spaetester_start_uhr"] <= 24.0
        assert eintrag["start_uhr"] == 0.0
        assert eintrag["spaetester_start_uhr"] == 0.0


if __name__ == "__main__":
    import pytest
    pytest.main([__file__, "-v"])