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
                 schritt_min=15, boiler_max_c=48.0, monat=None):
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
            schritt_min=15, boiler_max_c=48.0, monat=None: (8.0, True))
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


class TestModellSingleton:
    """#4: Das kalibrierte Standardmodell wird nur EINMAL gebaut."""

    def test_singleton_identitaet(self):
        assert rh._default_parameter() is rh._default_parameter()

    def test_kein_neubau_pro_aufruf(self):
        rh._GEMESSENE_PARAMETER = None
        a = rh._default_parameter()
        b = rh._default_parameter()
        assert a is b


class TestSaisonHook:
    """#2: Saisonale Modellwahl (Struktur) + Monat im Cache-Key."""

    def test_fuer_monat_liefert_kalibriertes_modell(self):
        from thermal_modell import SpeicherParameter
        for monat in (1, 6, 12):
            p = SpeicherParameter.fuer_monat(monat)
            assert p.volumen_l == 300.0
            assert p.heizleistung_w > 0.0

    def test_monat_ist_teil_des_cache_keys(self):
        rh._ETAPPEN_CACHE.clear()
        e = CalcEtappeConfig(name="M", ziel_uhr=18.0, solltemperatur_c=40.0,
                             temperaturfuehler="unten", puffer_h=0.5)
        rh._etappen_heizzeit_h(_TEMPS, e, monat=1)
        rh._etappen_heizzeit_h(_TEMPS, e, monat=12)
        # Unterschiedlicher Monat -> unterschiedlicher Key -> zwei Eintraege.
        assert len(rh._ETAPPEN_CACHE) == 2


class TestKnotenGrenze:
    """#5: Der Netto-Austausch eines Knotens bleibt je Schritt begrenzt."""

    def test_mitte_net_austausch_begrenzt(self):
        from thermal_modell import Speicher, SpeicherParameter
        # Extreme Konvektion, keine Waermequelle, damit nur der Austausch wirkt.
        p = SpeicherParameter(
            heizleistung_w=0.0, leistung_pro_k=0.0,
            konvektion_an_w_k=1.0e6, konvektion_oben_an_w_k=1.0e6,
            verlust_w_k=0.0, umgebung_c=20.0, waerme_verteilt=False,
            einspeisung_anteil_unten=1.0,
        )
        s = Speicher(parameter=p, start_unten=10.0, start_mitte=40.0,
                     start_oben=70.0)
        mitte_alt = s.mitte.temperatur
        s.schritt(dt_s=3600.0, kompressor_ein=True)
        # Ohne #5 wuerde der mitte-Knoten in einem Schritt ausbluten; mit #5
        # ist |Delta T| auf 0,4 K (0,4 * Kapazitaet / Kapazitaet) begrenzt.
        assert abs(s.mitte.temperatur - mitte_alt) <= 0.4 + 1e-6


class TestEtappenspezifischesSoll:
    """#6: Die Ziel-Verfehlung misst gegen das ETAPPEN-Soll."""

    @staticmethod
    def _fake_engine():
        from types import SimpleNamespace
        class _Fake:
            def __init__(self):
                self.kwargs = None
                self.zapfmenge = 0.0
                self.data = SimpleNamespace(
                    config=SimpleNamespace(speicher_volumen_l=300.0))
            def update(self, **kw):
                self.kwargs = kw
            def get_learned_heating_rate(self, *a, **k):
                return 3.0
            def get_learned_target_hour(self):
                return 17.0
            def get_learned_zapfmenge_je_wochentag(self, wd):
                return self.zapfmenge
            def get_learned_evening_window(self, *a, **k):
                return None
            def get_forecast_ratio(self):
                return 1.0
            def get_surplus_profile_with_forecast(self, *a, **k):
                return None
            def get_recent_usage_events(self, *a, **k):
                return []
            def get_start_korrektur_min(self, *a, **k):
                return 0.0
        return _Fake()

    def _hole(self, monkeypatch, lauf_regel, etappen, feld="calcstart_soll_c",
              zapfmenge=0.0, bade=False, urlaub=False, sommer=False):
        from types import SimpleNamespace
        from datetime import datetime
        from json_config import WPSteuerungConfig
        import priority_control_logic as pcl
        import pcl_pv
        monkeypatch.setattr(pcl, "_now_for_state",
                            lambda s: datetime(2026, 10, 15, 10, 0))
        eng = self._fake_engine()
        eng.zapfmenge = zapfmenge
        cfg = WPSteuerungConfig()
        cfg.calculated_start.etappen = etappen
        state = SimpleNamespace(
            priority_config=cfg,
            config=cfg,
            bademodus_aktiv=bade,
            urlaubsmodus_aktiv=urlaub,
            sommer_modus_aktiv=sommer,
            control=SimpleNamespace(kompressor_ein=False,
                                    _lauf_start_regel=lauf_regel),
            solar=SimpleNamespace(acpower=None, pv_erzeugung=None, soc=None,
                                  hausverbrauch=None),
        )
        if bade or urlaub or sommer:
            cfg = pcl._baue_effektive_config(state)
        ergebnis = pcl_pv._hole_gelernte_werte(
            state, eng, {"unten": 30.0, "mittig": 35.0, "oben": 40.0},
            cfg, 0.0, None, None, 10.0, datetime(2026, 10, 15, 10, 0), None)
        if feld == "zapf_vorhaltung_k":
            return ergebnis[5]
        return eng.kwargs.get(feld)

    def test_etappensoll_wird_verwendet(self, monkeypatch):
        et = [CalcEtappeConfig(name="Mittag", ziel_uhr=13.0,
                               solltemperatur_c=40.0, temperaturfuehler="mitte")]
        # Lauf gehoert zur Etappe "Mittag" -> Soll 40 statt Basis 42.
        assert self._hole(monkeypatch, "CalcStart-Mittag", et) == 40.0

    def test_basis_soll_ohne_etappenzuordnung(self, monkeypatch):
        et = [CalcEtappeConfig(name="Mittag", ziel_uhr=13.0,
                               solltemperatur_c=40.0, temperaturfuehler="mitte")]
        # Andere Regel -> kein Etappensoll -> Basis (42).
        assert self._hole(monkeypatch, "CalcStart-Abend", et) == 42.0

    def test_zapf_vorhaltung_nutzt_etappensoll(self, monkeypatch):
        et = [CalcEtappeConfig(name="Mittag", ziel_uhr=13.0,
                               solltemperatur_c=40.0, temperaturfuehler="mitte")]
        wert = self._hole(
            monkeypatch, "CalcStart-Mittag", et,
            feld="zapf_vorhaltung_k", zapfmenge=100.0,
        )
        assert wert == pytest.approx(100.0 * (40.0 - 10.0) / (1.163 * 300.0))

    def test_bademodus_nutzt_erhoehtes_ziel(self, monkeypatch):
        et = [CalcEtappeConfig(name="Abend", ziel_uhr=18.0,
                               solltemperatur_c=42.0, temperaturfuehler="unten")]
        wert = self._hole(
            monkeypatch, "CalcStart-Abend", et,
            feld="zapf_vorhaltung_k", zapfmenge=100.0, bade=True,
        )
        assert wert == pytest.approx(100.0 * (45.0 - 10.0) / (1.163 * 300.0))

    @pytest.mark.parametrize("modus", ["bade", "urlaub", "sommer"])
    def test_sondermodi_pausieren_start_korrektur(self, monkeypatch, modus):
        assert self._hole(
            monkeypatch, "CalcStart-Abend", [],
            feld="start_korrektur_aktiv", **{modus: True},
        ) is False
        assert self._hole(
            monkeypatch, "CalcStart-Abend", [], feld="start_korrektur_aktiv",
        ) is True

    def test_etappen_ziel_erreicht_die_lernengine(self, monkeypatch):
        """Review 14.12.2026: Die Lernengine misst die Start-Korrektur am
        Nutzvolumen-Ziel der Etappe (nicht an "alle drei Fuehler >= Soll").
        Dafuer muss das Ziel mit Volumen/Nutztemperatur durchgereicht werden."""
        et = [CalcEtappeConfig(name="Mittag", ziel_uhr=13.0,
                               solltemperatur_c=40.0, temperaturfuehler="mitte",
                               nutzbares_volumen_l=150.0)]
        ziel = self._hole(monkeypatch, "CalcStart-Mittag", et, feld="calcstart_ziel")
        assert ziel is not None, "calcstart_ziel fehlt beim update()-Aufruf"
        assert ziel["nutzvolumen_l"] == 150.0
        assert ziel["fuehler"] == "mitte"
        assert ziel["volumen_l"] == 300.0
        assert ziel["nutztemp_c"] == 40.0
        # Ohne Etappenzuordnung bleibt das Ziel aus (altes Verhalten).
        assert self._hole(monkeypatch, "Abweichung", et, feld="calcstart_ziel") is None


if __name__ == "__main__":
    import pytest
    pytest.main([__file__, "-v"])