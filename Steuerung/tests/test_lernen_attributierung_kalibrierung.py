# -*- coding: utf-8 -*-
"""Bausteine A+B + Verbrauchsbewusstsein der LearningEngine.

A: Quellen-Attribution je Heizzyklus (pv/batterie/gemischt/netz) +
   "Zu-frueh"-Erkennung (Nicht-PV-Zyklus, danach binnen 45 min volle Sonne).
B: Forecast-Kalibrierung (taeglicher Netzeinschuss / Prognose als EWMA).
C: Stundensurplus-Profil -> CalcStart beginnt vor gelernten Mittagstiefs.
"""
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace


sys.stdout.reconfigure(encoding="utf-8")

import pytest  # noqa: E402

from json_config import WPSteuerungConfig  # noqa: E402
from learning_engine import LearningEngine  # noqa: E402
from priority_control import (  # noqa: E402
    bewerte_alle_regeln,
    evaluate_adaptive_pv,
    evaluate_calculated_start,
)


class TestTagesHaushaltsbilanz:
    """BUGFIX (21.10.2026): Die Tagesbilanz fuer die Legionellenwahl.

    `surplus_by_hour` taugt NICHT als Haushaltsprofil - es ist nachweislich
    nur der aktuellste Wert der jeweiligen Stunde (kein Tagesprofil, keine
    Wochentag-/Saisontrennung, EWMA im 10-Sekunden-Takt).

    Deshalb wurde die Tagesbilanz neu erhoben: erzeugte Energie minus
    Einspeisung je TAG, getrennt nach Wochentag ausgewertet.
    """

    def _lern_mit_tagen(self, tmp_path, tage_verbrauch):
        """Baut eine Engine mit vorgegebenen Tagesverbraeuchen."""
        eng = LearningEngine(data_path=str(tmp_path / "lern.json"))
        eng.data.config.pv_array_size_qm = 10.0
        for eintrag in tage_verbrauch:
            eng.data.tages_haushalt.append(dict(eintrag))
        return eng

    def test_tagesbilanz_wird_beim_tageswechsel_erfasst(self, tmp_path):
        """Der Vortag wird beim Tageswechsel bilanziert."""
        eng = LearningEngine(data_path=str(tmp_path / "lern.json"))
        eng.data.config.pv_array_size_qm = 10.0
        tag = datetime(2026, 10, 19, 8, 0)
        # BUGFIX (21.10.2026): Die Tagesbilanz nutzt den ECHTEN
        # Hausverbrauch aus der Wechselrichterbilanz
        # (acpower - feedin - batPower), nicht mehr die Differenz
        # "Erzeugung - Einspeisung". Letztere erfasste nur den
        # Sonnentag - die naechtlichen ~4400 Wh fehlten komplett
        # (gemessen: 5200 statt 9600 Wh/Tag).
        # Der Hausverbrauch liegt hier bei 2000 W ueber 12 Stunden
        # = 24000 Wh.
        for h in range(8, 20):
            for k in range(6):
                t = tag + timedelta(hours=h - 8, minutes=k * 10)
                eng.update(
                    now=t, temp_dict={"unten": 40.0}, compressor_is_on=False,
                    feedin_watt=3000.0 / 72, pv_acpower_watt=0.0,
                    pv_erzeugung_watt=5000.0 / 72, soc=50.0,
                    forecast_today_wh_qm=2500.0, forecast_hourly_wh=None,
                    pv_array_size_qm=10.0,
                    hausverbrauch_watt=2000.0,
                )
        # Der Folgetag triggert die Bilanzierung des Vortags.
        eng.update(
            now=datetime(2026, 10, 20, 8, 0), temp_dict={"unten": 40.0},
            compressor_is_on=False, feedin_watt=0.0, pv_acpower_watt=0.0,
            pv_erzeugung_watt=0.0, soc=50.0, forecast_today_wh_qm=2500.0,
            forecast_hourly_wh=None, pv_array_size_qm=10.0,
        )
        assert eng.data.tages_haushalt, "Keine Tagesbilanz erfasst!"
        eintrag = eng.data.tages_haushalt[0]
        assert eintrag["ts"] == "2026-10-19"
        # Der Verbrauch ist die Differenz aus erzeugter und eingespeister
        # Energie. Die Bilanz misst die Zeit zwischen den Samples
        # (dt_secs) - der Absolutwert haengt daher vom Sample-Takt ab.
        #
        # BUGFIX (21.10.2026): Die Bilanz misst jetzt den ECHTEN
        # Hausverbrauch (2000 W ueber 12 h), nicht mehr
        # "Erzeugung - Einspeisung". Letzteres erfasste nur den
        # Sonnentag - die naechtlichen Stunden fehlten komplett.
        assert eintrag["verbrauch_wh"] > 0
        # 2000 W ueber 71 Intervalle a 600 s
        erwartet = 2000.0 * 71 * 600 / 3600
        assert eintrag["verbrauch_wh"] == pytest.approx(erwartet, rel=0.05)
        # Die Saison wird mit erfasst (Oktober -> Herbst)
        assert eintrag["saison"] == "herbst"

    def test_profil_trennt_wochentage(self, tmp_path):
        """Der Median je Wochentag - ein Ausreisser-Tag verschiebt den
        Plan nicht."""
        eng = self._lern_mit_tagen(tmp_path, [
            {"ts": "2026-10-05", "verbrauch_wh": 1000.0},   # Montag
            {"ts": "2026-10-12", "verbrauch_wh": 1000.0},   # Montag
            {"ts": "2026-10-19", "verbrauch_wh": 1000.0},   # Montag
            {"ts": "2026-10-06", "verbrauch_wh": 3000.0},   # Dienstag
            {"ts": "2026-10-13", "verbrauch_wh": 3000.0},   # Dienstag
            {"ts": "2026-10-20", "verbrauch_wh": 3000.0},   # Dienstag
        ])
        profil = eng.get_haushaltsprofil_je_tag()
        assert profil["0"] == pytest.approx(1000.0)   # Montag
        assert profil["1"] == pytest.approx(3000.0)   # Dienstag

    def test_ausreisser_verschiebt_den_plan_nicht(self, tmp_path):
        """Ein einzelner Party-Tag darf den Median nicht kippen."""
        eng = self._lern_mit_tagen(tmp_path, [
            {"ts": "2026-10-05", "verbrauch_wh": 1000.0},   # Montag
            {"ts": "2026-10-12", "verbrauch_wh": 1000.0},   # Montag
            {"ts": "2026-10-19", "verbrauch_wh": 1000.0},   # Montag
            {"ts": "2026-10-26", "verbrauch_wh": 9000.0},   # Montag (Party)
        ])
        profil = eng.get_haushaltsprofil_je_tag()
        assert profil["0"] == pytest.approx(1000.0), (
            "Der Ausreisser hat den Median verschoben!"
        )

    def test_zu_wenig_daten_kein_profil(self, tmp_path):
        """Ein einzelner Tag je Wochentag reicht nicht."""
        eng = self._lern_mit_tagen(tmp_path, [
            {"ts": "2026-10-05", "verbrauch_wh": 1000.0},
        ])
        assert eng.get_haushaltsprofil_je_tag() == {}
        assert eng.get_haushaltsverbrauch_fuer_wochentag(0) is None

    def test_bekannter_wochentag_liefert_wert(self, tmp_path):
        eng = self._lern_mit_tagen(tmp_path, [
            {"ts": "2026-10-05", "verbrauch_wh": 1000.0},
            {"ts": "2026-10-12", "verbrauch_wh": 1100.0},
        ])
        # Montag
        wert = eng.get_haushaltsverbrauch_fuer_wochentag(0)
        assert wert == pytest.approx(1050.0)
        # Sonntag: keine Daten
        assert eng.get_haushaltsverbrauch_fuer_wochentag(6) is None


class TestStundenprognoseWirdGenutzt:
    """BUGFIX (21.10.2026): Die Stundensprognose war ein toter Parameter.

    `LearningEngine.update()` nahm `forecast_hourly_wh` entgegen und las
    es NIE. Ebenso blieb `data.forecast_hourly_deviations` leer - das
    Feld existierte, wurde aber nie befuellt. Und
    `get_surplus_profile_with_forecast` wurde vom Aufrufer in
    priority_control_logic aufgerufen, war aber gar nicht implementiert -
    `getattr` lieferte `None`, das Surplus-Profil (Mittagstief-Erkennung
    fuer den CalcStart) war damit IMMER leer.

    Diese Tests sichern beide Luecken.
    """

    def test_abweichungen_werden_erfasst(self, engine):
        """Die stuendliche Prognose-Abweichung wird gefuellt."""
        engine.data.config.pv_array_size_qm = 10.0
        t0 = datetime(2026, 10, 21, 12, 0)
        t1 = datetime(2026, 10, 21, 12, 30)
        for t in (t0, t1):
            engine.update(
                now=t, temp_dict={"unten": 40.0}, compressor_is_on=False,
                feedin_watt=300.0, pv_acpower_watt=0.0,
                pv_erzeugung_watt=500.0, soc=50.0,
                forecast_today_wh_qm=2500.0,
                # Produktiv-Verdrahtung: forecast_hourly_wh ist bereits
                # WATT (priority_control_logic rechnet W/m2 x Flaeche).
                # 100 W/m2 x 10 m2 = 1000 W Prognose.
                forecast_hourly_wh={12: 1000.0},
                pv_array_size_qm=10.0,
            )
        devs = engine.get_forecast_hourly_deviations()
        assert devs, "forecast_hourly_deviations bleibt leer!"
        eintrag = list(devs.values())[0]
        # Prognose 1000 W x 0,5 h = 500 Wh erwartet,
        # tatsaechlich 500 W x 0,5 h = 250 Wh.
        assert eintrag["forecast"] == pytest.approx(500.0, rel=0.05)
        assert eintrag["actual"] == pytest.approx(250.0, rel=0.05)
        assert eintrag["deviation"] < 0, "Prognose war zu hoch"
        assert eintrag["n"] >= 1

    def test_ohne_stundenprognose_keine_abweichung(self, engine):
        """Ohne Stundensprognose wird nichts erfasst (kein Unsinn)."""
        engine.data.config.pv_array_size_qm = 10.0
        t0 = datetime(2026, 10, 21, 12, 0)
        for t in (t0, datetime(2026, 10, 21, 12, 30)):
            engine.update(
                now=t, temp_dict={"unten": 40.0}, compressor_is_on=False,
                feedin_watt=300.0, pv_acpower_watt=0.0,
                pv_erzeugung_watt=500.0, soc=50.0,
                forecast_today_wh_qm=2500.0,
                forecast_hourly_wh=None,
                pv_array_size_qm=10.0,
            )
        assert engine.get_forecast_hourly_deviations() == {}

    def test_surplus_profil_mit_forecast_existiert(self, engine):
        """`get_surplus_profile_with_forecast` MUSS existieren.

        Der Aufrufer in priority_control_logic fragt sie per `getattr` ab -
        fehlt sie, ist `surplus_profil` stillschweigend None und die
        Mittagstief-Erkennung laeuft nie.
        """
        assert hasattr(engine, "get_surplus_profile_with_forecast"), (
            "Die Methode fehlt - der Aufrufer bekommt None und das "
            "Surplus-Profil bleibt ungenutzt!"
        )

    def test_surplus_profil_wird_belegt(self, engine):
        """Ein ausreichend belegtes Profil wird zurueckgegeben."""
        engine.data.config.pv_array_size_qm = 10.0
        tag = datetime(2026, 10, 15, 8, 0)
        for d in range(6):
            for h in range(8, 16):
                for k in range(6):
                    t = tag + timedelta(days=d, hours=h - 8, minutes=k * 10)
                    engine.update(
                        now=t, temp_dict={"unten": 40.0},
                        compressor_is_on=False,
                        feedin_watt=300.0 + (h - 8) * 40,
                        pv_acpower_watt=0.0, pv_erzeugung_watt=500.0, soc=50.0,
                        forecast_today_wh_qm=2500.0,
                        forecast_hourly_wh={h: 100.0},
                        pv_array_size_qm=10.0,
                        hausverbrauch_watt=300.0 + (h - 8) * 40,
                        hausverbrauch_stunden_profil=True,
                    )
        profil = engine.get_surplus_profile_with_forecast(
            forecast_today_wh_qm=2500.0,
            forecast_hourly_wh={h: 100.0 for h in range(8, 16)},
        )
        assert profil, "Surplus-Profil bleibt leer!"
        assert len(profil) >= 4
        assert all(isinstance(v, float) for v in profil.values())


@pytest.fixture
def engine(tmp_path):
    """Isolierte Engine (keine echte learning_data.json anfassen!)."""
    return LearningEngine(data_path=str(tmp_path / "lern.json"))


def _schritt(e, now, kompressor, feedin=None, soc=None, pv_array_size_qm=None,
             acpower=None, hausverbrauch=None, stundenprofil=False):
    # `acpower` ist die PV-ERZEUGUNG und der Zaehler der Forecast-
    # Kalibrierung. Ohne sie wird nicht kalibriert - genau wie in der
    # Produktion, wo `update()` sie von priority_control_logic bekommt.
    #
    # BUGFIX (21.10.2026): Das Stundenprofil misst jetzt den
    # HAUSVERBRAUCH, nicht die Einspeisung. `stundenprofil=True`
    # aktiviert das (Produktion setzt es ebenfalls).
    e.update(
        now,
        {"oben": 45.0, "mittig": 43.0, "unten": 40.0},
        kompressor, feedin_watt=feedin, soc=soc,
        pv_acpower_watt=acpower,
        pv_array_size_qm=pv_array_size_qm,
        hausverbrauch_watt=hausverbrauch,
        hausverbrauch_stunden_profil=stundenprofil,
    )


def _zyklus(e, start, dauer_min=60, feedin=0.0, soc=None, schritt_min=5):
    """Simuliert einen Heizzyklus (Start->Ende) mit konstanter Quelle."""
    n = int(dauer_min / schritt_min)
    for i in range(n + 1):
        _schritt(e, start + timedelta(minutes=schritt_min * i),
                 True, feedin=feedin, soc=soc)
    _schritt(e, start + timedelta(minutes=dauer_min + schritt_min),
             False, feedin=feedin, soc=soc)


class TestQuellenAttribution:
    def test_pv_zyklus_wird_attribuiert(self, engine):
        _zyklus(engine, datetime(2026, 8, 26, 11, 0), feedin=900.0, soc=50.0)
        z = engine.data.cycles[-1]
        assert z["quelle"] == "pv"
        assert z["avg_feedin_watt"] == 900.0
        assert z["avg_soc"] == 50.0
        assert engine.data.runtime_by_quelle_sec["pv"] > 3000

    def test_batterie_zyklus(self, engine):
        _zyklus(engine, datetime(2026, 8, 26, 21, 0), feedin=-20.0, soc=93.0)
        assert engine.data.cycles[-1]["quelle"] == "batterie"

    def test_netz_zyklus(self, engine):
        _zyklus(engine, datetime(2026, 8, 26, 21, 0), feedin=-300.0, soc=40.0)
        assert engine.data.cycles[-1]["quelle"] == "netz"

    def test_gemischter_zyklus(self, engine):
        # Teils Sonne, teils Netzkauf, Batterie nicht voll -> gemischt
        t0 = datetime(2026, 8, 26, 16, 0)
        for i in range(7):
            _schritt(engine, t0 + timedelta(minutes=5 * i), True,
                     feedin=-80.0, soc=70.0)
        for i in range(5):
            _schritt(engine, t0 + timedelta(minutes=35 + 5 * i), True,
                     feedin=450.0, soc=70.0)
        _schritt(engine, t0 + timedelta(minutes=65), False,
                 feedin=450.0, soc=70.0)
        assert engine.data.cycles[-1]["quelle"] == "gemischt"


class TestZuFruehErkennung:
    def test_netz_zyklus_mit_pv_nachlauf_zaehlt_als_zu_frueh(self, engine):
        _zyklus(engine, datetime(2026, 8, 26, 14, 0), dauer_min=55,
                feedin=-300.0, soc=40.0)  # Ende ~15:00
        # 10 min spaeter noch dunkel...
        _schritt(engine, datetime(2026, 8, 26, 15, 10), False, feedin=100.0)
        # ...dann kommt die Sonne durch
        _schritt(engine, datetime(2026, 8, 26, 15, 50), False, feedin=1200.0)
        stat = engine.get_quellen_statistik()
        assert stat["zu_frueh_events_gesamt"] == 1
        assert stat["zu_frueh_14d"] == 1

    def test_kein_false_positive_ohne_pv_nachlauf(self, engine):
        _zyklus(engine, datetime(2026, 8, 26, 14, 0), dauer_min=55,
                feedin=-300.0, soc=40.0)
        _schritt(engine, datetime(2026, 8, 26, 15, 50), False, feedin=100.0)
        assert engine.get_quellen_statistik()["zu_frueh_events_gesamt"] == 0


class TestForecastKalibrierung:
    def _tag(self, e, datum, erzeugt_wh, stunden=10):
        """Integriert erzeugt_wh ueber den Vormittag (stuendliche Schritte,
        damit der Anti-Zeitprung-Cap von 1h im update() nicht greift).

        `acpower` ist die PV-ERZEUGUNG und damit der Zaehler der
        Kalibrierung. Frueher stand hier die Einspeisung - das ergab
        fachlich ``1 - Hausanteil an der PV`` statt eines Prognosefehlers.
        """
        watt = erzeugt_wh / float(stunden)
        t0 = datetime(datum.year, datum.month, datum.day, 8, 0)
        for h in range(stunden + 1):
            _schritt(e, t0 + timedelta(hours=h), False, acpower=watt)

    def test_zaehler_ist_die_erzeugung_nicht_der_export(self, engine):
        """Kernfall: Hausverbrauch darf den Kalibrierfaktor nicht druecken.

        Erzeugt werden 50000 Wh, davon gehen 30000 Wh ins Haus und die
        Batterie bleibt voll - exportiert wird also 0 W. Mit dem Export als
        Zaehler ergaebe sich Faktor 0,0 und die Prognose wuerde dauerhaft
        als Totalausfall gewertet. Beobachtet waren x0,62.
        """
        self._tag(engine, datetime(2026, 8, 24), 50000.0)
        _kalibriere_am_abend(engine, datetime(2026, 8, 24), 5000.0)
        assert engine.data.forecast_ratio_samples == 1
        assert engine.data.forecast_ratio == pytest.approx(1.0), (
            "Export als Zaehler wuerde den Hausverbrauch einrechnen"
        )

    def test_ratio_lernt_ab_drei_tagen(self, engine):
        # Faktor = Erzeugung (Wh) / (Prognose Wh/m2 x Arrayflaeche m2).
        # Bei 10 m2 und 5000 Wh/m2 sind das 50000 Wh erwartet.
        self._tag(engine, datetime(2026, 8, 24), 20000.0)   # ratio 0.40
        _kalibriere_am_abend(engine, datetime(2026, 8, 24), 5000.0)
        assert engine.get_forecast_ratio() == 1.0           # n<3 -> neutral
        self._tag(engine, datetime(2026, 8, 25), 6000.0)    # ratio 0.12
        _kalibriere_am_abend(engine, datetime(2026, 8, 25), 5000.0)
        self._tag(engine, datetime(2026, 8, 26), 45000.0)   # ratio 0.90
        _kalibriere_am_abend(engine, datetime(2026, 8, 26), 5000.0)
        assert engine.data.forecast_ratio_samples == 3
        # Gemessen: 0.400 -> 0.370 -> 0.529 (EWMA alpha=0.3)
        assert abs(engine.get_forecast_ratio() - 0.529) < 0.01

    def test_prognose_in_wh_pro_m2_wird_nicht_erneut_umgerechnet(self, engine):
        """Die Integrationsgrenze liefert bereits Wh/m2.

        Ein frueherer Doppel-Normalisierungsschritt las 5000 Wh/m2 als
        "5.0 Wh/m2" undwarf die Prognose immer als unbrauchbar - die
        Kalibrierung lief nie an (Symptom: "samples 0/3" in der WebApp).
        """
        self._tag(engine, datetime(2026, 8, 24), 50000.0)
        _kalibriere_am_abend(engine, datetime(2026, 8, 24), 5000.0)
        assert engine.data.forecast_ratio_samples == 1
        # 50000 Wh Einspeisung bei 5000 Wh/m2 x 10 m2 = Faktor 1.0
        assert engine.data.forecast_ratio == pytest.approx(1.0)

    def test_arrayflaeche_statt_doppelter_normalisierung(self, engine):
        """Regression: Ohne Arrayflaeche klemmte der Faktor am Maximum.

        Realistischer Septembertag: 5000 Wh/m2 Prognose, 10 m2 Array, ca.
        20000 Wh Eigenverbrauch -> Faktor 0.4. Ohne die Flaeche ergaebe sich
        20000/5000 = 4.0 und damit dauerhaft der Maximalwert 2.0 - die
        Kalibrierung waere wirkungslos und wuerde systematisch zu
        pessimistischen Prognosen fuehren.
        """
        self._tag(engine, datetime(2026, 8, 24), 20000.0)
        _kalibriere_am_abend(engine, datetime(2026, 8, 24), 5000.0)
        assert engine.data.forecast_ratio_samples == 1
        assert engine.data.forecast_ratio == pytest.approx(0.4, abs=0.01)

    def test_flaeche_kommt_aus_der_wp_config(self, engine):
        """Die Flaeche wird aus `wp.pv_array_size_qm` uebernommen.

        Sonst wuerde die Kalibrierung dauerhaft mit dem Default (10 m2)
        rechnen, waehrend die Stundensprognose im selben Zyklus die echte
        Anlagengrösse verwendet - zwei Werte fuer dieselbe Groesse.
        """
        _schritt(engine, datetime(2026, 8, 24, 8, 0), False, feedin=100.0,
                 pv_array_size_qm=25.0)
        assert engine.data.config.pv_array_size_qm == 25.0
        # 25 m2 x 2000 Wh/m2 = 50000 Wh; 20000 Wh Einspeisung -> Faktor 0.4
        self._tag(engine, datetime(2026, 8, 24), 20000.0)
        _kalibriere_am_abend(engine, datetime(2026, 8, 24), 2000.0)
        assert engine.data.forecast_ratio == pytest.approx(0.4, abs=0.01)

    def test_ungueltige_flaeche_ueberschreibt_den_default_nicht(self, engine):
        """0, None oder NaN duerfen die Konfiguration nicht zerstoeren."""
        for wert in (0.0, None, float("nan")):
            _schritt(engine, datetime(2026, 8, 24, 8, 0), False, feedin=50.0,
                     pv_array_size_qm=wert)
            assert engine.data.config.pv_array_size_qm == 10.0

    def test_ohne_flaeche_wird_klar_verworfen(self, engine):
        """Bei Flaeche 0 gibt es kein Ertragspotential -> kein Sample,
        statt durch eine Division durch 0 zu stuerzen."""
        engine.data.config.pv_array_size_qm = 0.0
        self._tag(engine, datetime(2026, 8, 24), 20000.0)
        _kalibriere_am_abend(engine, datetime(2026, 8, 24), 5000.0)
        assert engine.data.forecast_ratio_samples == 0

    def test_clamps_und_leere_tage(self, engine):
        self._tag(engine, datetime(2026, 8, 24), 40.0)      # unter Mindest-Daten
        _kalibriere_am_abend(engine, datetime(2026, 8, 24), 5000.0)
        assert engine.data.forecast_ratio_samples == 0      # uebersprungen
        # 300000 Wh bei 5000 Wh/m2 x 10 m2 = 6.0 -> am Max geklemmt
        self._tag(engine, datetime(2026, 8, 25), 300000.0)
        _kalibriere_am_abend(engine, datetime(2026, 8, 25), 5000.0)
        assert engine.data.forecast_ratio == 2.0
        # Keine Prognose -> kein Sample
        self._tag(engine, datetime(2026, 8, 26), 8000.0)
        _kalibriere_am_abend(engine, datetime(2026, 8, 26), None)
        assert engine.data.forecast_ratio_samples == 1

    def test_nur_einmal_pro_tag(self, engine):
        self._tag(engine, datetime(2026, 8, 24), 20000.0)
        _kalibriere_am_abend(engine, datetime(2026, 8, 24), 5000.0)
        _kalibriere_am_abend(engine, datetime(2026, 8, 24), 9999.0)  # zweiter Versuch
        assert engine.data.forecast_ratio_samples == 1


def _kalibriere_am_abend(e, tag_datum, forecast):
    """Abendlicher update()-Aufruf MIT Prognose - loest die Kalibrierung."""
    e.update(
        tag_datum.replace(hour=20, minute=1),
        {"oben": 45.0, "mittig": 43.0, "unten": 40.0},
        False, feedin_watt=200.0, forecast_today_wh_qm=forecast,
    )


class TestSurplusProfil:
    def test_profil_lernt_mittagstief(self, engine):
        # BUGFIX (21.10.2026): Das Profil misst den HAUSVERBRAUCH.
        # Ein "Tief" ist jetzt eine Stunde mit HOHEM Verbrauch
        # (Kochen), nicht mit niedriger Einspeisung.
        stunde_watt = {8: 200.0, 9: 250.0, 10: 300.0, 11: 350.0,
                       12: 900.0, 13: 800.0, 14: 400.0}
        for tag in range(7):
            for h, w in stunde_watt.items():
                _schritt(engine, datetime(2026, 8, 20 + tag, h, 30),
                         False, hausverbrauch=w, stundenprofil=True)
        profil = engine.get_surplus_profile()
        assert profil is not None
        assert profil[12] > 250.0          # Kochtief gelernt
        assert profil[8] < 250.0           # Morgenruhe intakt

    def test_get_info_liefert_profil_fuer_ui(self, engine):
        info = engine.get_info()
        assert info["surplus_profil"] is None      # noch unbrauchbar
        assert info["forecast_ratio"] == 1.0
        assert info["quellen"]["zu_frueh_14d"] == 0
        # Nach dem Lernen steht das Profil {stunde: watt} im Payload.
        # Nr. 6: Dafuer braucht es >=3 Tage (frueher: ein Tag/50 s genuegte).
        for tag_offset in range(3):
            _tag = datetime(2026, 8, 26) + timedelta(days=tag_offset)
            for i in range(6):
                _schritt(engine, _tag.replace(hour=12, minute=i), False,
                         hausverbrauch=120.0, stundenprofil=True)
            for i in range(6):
                _schritt(engine, _tag.replace(hour=13, minute=i), False,
                         hausverbrauch=600.0, stundenprofil=True)
            for i in range(6):
                _schritt(engine, _tag.replace(hour=14, minute=i), False,
                         hausverbrauch=500.0, stundenprofil=True)
            for i in range(6):
                _schritt(engine, _tag.replace(hour=15, minute=i), False,
                         hausverbrauch=450.0, stundenprofil=True)
        info = engine.get_info()
        assert set(info["surplus_profil"].keys()) == {"12", "13", "14", "15"}
        assert info["surplus_profil"]["12"] == pytest.approx(120.0, abs=1.0)

    def test_profil_bleibt_none_bei_zu_wenig_stunden(self, engine):
        for i in range(8):
            _schritt(engine, datetime(2026, 8, 26, 12, i), False, feedin=100.0)
        assert engine.get_surplus_profile() is None


# ─────────────── Wirkung auf CalcStart / AdaptivePV ───────────────

def _calc_cfg(**over):
    cfg = SimpleNamespace(
        aktiv=True, prioritaet=82, solltemperatur_c=44.0, target_uhr=17,
        heizrate_unten_c_h=3.0, heizrate_gesamt_c_h=2.0, tmax_c=48.0,
        pv_einspeisung_min_watt=50.0, soc_min_prozent=90.0,
        max_netzbezug_watt=-50.0, spaetstart_puffer_h=0.5,
    )
    for k, v in over.items():
        setattr(cfg, k, v)
    return cfg


TEMPS = {"oben": 45.0, "mittig": 43.0, "unten": 41.0}   # braucht 1.0 h


class TestCalcstartMittagstief:
    def test_ohne_profil_wartet_noch_um_1445(self):
        erg = evaluate_calculated_start(_calc_cfg(), TEMPS, 14, 45)
        assert erg.einschalten is None

    def test_mittagstief_verfrueht_den_spaetest_start(self):
        """Verbrauchsspitze um 15 Uhr -> Stunde zaehlt nur 75% -> frueher EIN.

        BUGFIX (21.10.2026): Das Profil misst jetzt den HAUSVERBRAUCH.
        Ein Tief ist eine Stunde mit HOHEM Verbrauch (> 250 W) - z.B.
        Kochen. Vorher galt umgekehrt eine Stunde mit NIEDRIGER
        Einspeisung als Tief.
        """
        erg = evaluate_calculated_start(
            _calc_cfg(netz_fallback_erlaubt=True), TEMPS, 14, 45,
            surplus_profile={"15": 900.0},
        )
        assert erg.einschalten is True
        assert "SPAETEST" in erg.grund
        assert "Mittagsstromtief 15-16" in erg.grund

    def test_kalibrierung_faerbt_die_kategorie(self):
        # Mit PV-Quelle laeuft die Regel in den "warte auf PV"-Zweig, der
        # das pv_label (inkl. Kalibrierungs-Zusatz) enthaelt.
        erg = evaluate_calculated_start(
            _calc_cfg(), TEMPS, 14, 0,
            feedin_watt=100.0,
            forecast_wh_qm=1300.0, fc_ratio=0.38,   # 1300*0.38=494 -> bewoelkt
        )
        assert erg.einschalten is None
        assert "bewoelkt" in erg.grund
        assert "x0.38" in erg.grund


def _adaptive_cfg(**over):
    cfg = SimpleNamespace(
        aktiv=True, prioritaet=55, temperaturfuehler="unten",
        base_threshold_watt=300.0, fc_schwelle_gut_wh=4000.0,
        fc_schwelle_schlecht_wh=1000.0, tmax_c=48.0,
        t_aggressiv_kalt_c=30.0, t_normal_kalt_c=35.0,
        einschalten_bis_c=45.0,
        # Die PV-Klemmen. Vor der Ergaenzung fehlten sie in diesem
        # SimpleNamespace - und `getattr(..., 0.0)` lieferte damit 0, also
        # "keine Klammer". Die Produktivkonfiguration dagegen hat
        # min_start_watt=300. Der Test muss den Produktivfall abbilden,
        # sonst prueft er eine Konfiguration, die es nicht gibt.
        min_start_watt=300.0, max_start_watt=1500.0,
        max_kombinationsfaktor=0.5,
    )
    for k, v in over.items():
        setattr(cfg, k, v)
    return cfg


class TestAdaptiveKalibrierung:
    def test_schlechte_kalibrierung_senkt_schwelle(self):
        # 2500 Wh/qm mal fc_ratio 0.4 = 1000 <= fc_schwelle_schlecht_wh
        # -> Prognosefaktor x0.5. Mit unten 41.0 C (> t_normal_kalt 38) ist
        # der Temperaturfaktor 1.0, also senkt allein die Prognose:
        # 300 x 0.5 = 150 W, danach begrenzt min_start_watt auf 300 W.
        #
        # WICHTIG: Die Senkung ist seit der Kalibrierungs-Korrektur durch
        # `max_kombinationsfaktor` (0.5) gedeckelt. Bei stapelnden Faktoren
        # ergaebe 300 x 0.5 x 0.5 = 75 W; `min_start_watt` wuerde das
        # auffangen, aber die Aussage "die schlechte Kalibrierung senkt die
        # Schwelle" waere dann nicht mehr von der reinen Prognose zu trennen.
        cfg = _adaptive_cfg()
        # unten 41.0 C liegt ueber t_normal_kalt (35), also greift nur die
        # Prognose: 300 x 0.5 = 150 W, von min_start_watt auf 300 W
        # angehoben. Ohne die Klammer waere die Startgrenze 150 W und der
        # Start kaeme zu rund drei Vierteln aus dem Netz - genau der
        # Befund, den min_start_watt urspruenglich behoben hat.
        erg = evaluate_adaptive_pv(
            cfg, TEMPS, 320.0, 2500.0, False, 12,
            fc_ratio=0.4,
        )
        assert erg.einschalten is True, erg.grund
        assert "Mindestwert 300W" in erg.grund
        assert "Prognose x0.5" in erg.grund

        # Gegenprobe: unterhalb der geklemmten Grenze startet die Regel nicht
        erg2 = evaluate_adaptive_pv(
            cfg, TEMPS, 200.0, 2500.0, False, 12,
            fc_ratio=0.4,
        )
        assert erg2.einschalten is None, erg2.grund

    def test_neutral_ohne_ratio(self):
        erg = evaluate_adaptive_pv(
            _adaptive_cfg(), TEMPS, 200.0, 2500.0, False, 12,
        )
        assert erg.grund.endswith("< 300W")


class TestVerdrahtungBewerteAlleRegeln:
    def test_fc_ratio_und_profil_erreichen_calcstart(self):
        _gewinner, alle = bewerte_alle_regeln(
            config=WPSteuerungConfig(),
            temp_dict=dict(TEMPS),
            pv_leistung=100.0,   # PV-Quelle -> "warte auf PV"-Zweig mit Label
            kompressor_ein=False,
            now=datetime(2026, 8, 26, 14, 0),
            forecast_wh_qm=None,
            forecast_today_wh_qm=1300.0,
            fc_ratio=0.4,
            # BUGFIX (21.10.2026): Das Profil misst den HAUSVERBRAUCH;
            # ein Tief ist eine Stunde mit HOHEM Verbrauch (> 250 W).
            surplus_profile={"15": 900.0},
        )
        cs = [e for e in alle if e.name == "CalcStart-Abend"][0]
        assert "x0.40" in cs.grund
        assert "Mittagsstromtief" in cs.grund
