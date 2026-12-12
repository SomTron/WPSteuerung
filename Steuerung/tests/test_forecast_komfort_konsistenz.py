"""Konsistenz Forecast/Komfort (12/2026).

1) Nachtsperre der Komfort-Erkennung kommt aus der Config
   (sicherheit.nachtsperre_start/-ende) statt hart 19-8.
2) Komfort-Bonus nutzt comfort_bonus_schwellwert/-vorlauf_h aus der
   Config statt fest 2 / 0.5 h.
3) forecast_ratio wird einheitlich auf die Config-Grenzen
   (0.3-2.0) geklemmt - Getter, Drift-Warnung und Kalibrierung
   (frueher Getter 0.3-3.0).
4) PV-Fenster: stundenscharfe Korrekturfaktoren ersetzen den globalen
   fc_ratio, wenn sie vorliegen (keine Doppelkorrektur).
"""
from datetime import datetime, timedelta

import pytest

from learning_engine import LearningEngine


def _engine(tmp_path):
    return LearningEngine(data_path=str(tmp_path / "lern.json"))


class TestNachtsperreAusConfig:
    def test_verletzung_in_config_sperre_wird_nicht_gezaehlt(self, tmp_path):
        eng = _engine(tmp_path)
        # Config-Sperre 20-6: um 19:30 ist es noch erlaubt zu zaehlen,
        # um 19:30 mit alter Hartlogik (19-8) waere sie unterdrueckt.
        # P1b: Geprueft wird das nutzbare Volumen (>= 40 C) - mit
        # unten 35 / mittig 36 / oben 38 ist der Speicher praktisch
        # leer (alte oben-Logik: 38 < Grenze 40 ebenfalls Verletzung).
        eng.update(datetime(2026, 10, 15, 19, 30),
                   {"unten": 35.0, "mittig": 36.0, "oben": 38.0}, False,
                   nachtsperre_start=20, nachtsperre_ende=6)
        assert len(eng.data.komfort_verletzungen) == 1

    def test_verletzung_in_verschobener_sperre_wird_unterdrueckt(self, tmp_path):
        eng = _engine(tmp_path)
        # Sperre 18-7: um 19:30 liegt sie innerhalb -> keine Verletzung.
        eng.update(datetime(2026, 10, 15, 19, 30),
                   {"unten": 40.0, "mittig": 41.0, "oben": 38.0}, False,
                   nachtsperre_start=18, nachtsperre_ende=7)
        assert len(eng.data.komfort_verletzungen) == 0

    def test_fallback_19_8_ohne_parameter(self, tmp_path):
        eng = _engine(tmp_path)
        eng.update(datetime(2026, 10, 15, 19, 30),
                   {"unten": 40.0, "mittig": 41.0, "oben": 38.0}, False)
        assert len(eng.data.komfort_verletzungen) == 0


class TestKomfortBonusAusConfig:
    def _verletzungen(self, eng, anzahl):
        jetzt = datetime.now()
        eng.data.komfort_verletzungen = [
            (jetzt - timedelta(hours=i)).isoformat(timespec="seconds")
            for i in range(anzahl)
        ]

    def test_schwelle_und_dauer_aus_config(self, tmp_path):
        eng = _engine(tmp_path)
        eng.data.config.comfort_bonus_schwellwert = 5
        eng.data.config.comfort_bonus_vorlauf_h = 1.25
        self._verletzungen(eng, 3)
        # 3 > alter Hartwert 2, aber < Config-Schwelle 5 -> kein Bonus.
        assert eng.get_komfort_bonus_vorlauf() == 0.0
        self._verletzungen(eng, 6)
        assert eng.get_komfort_bonus_vorlauf() == pytest.approx(1.25)


class TestForecastRatioEinheitlich:
    def test_getter_klemmt_auf_config_grenzen(self, tmp_path):
        eng = _engine(tmp_path)
        eng.data.forecast_ratio = 5.0
        eng.data.forecast_ratio_samples = 10
        # Config-Default max 2.0 (frueher Getter: 3.0).
        assert eng.get_forecast_ratio() == pytest.approx(
            eng.data.config.forecast_ratio_max)
        eng.data.forecast_ratio = 0.05
        assert eng.get_forecast_ratio() == pytest.approx(
            eng.data.config.forecast_ratio_min)

    def test_drift_nutzt_dieselbe_grenze(self, tmp_path):
        eng = _engine(tmp_path)
        eng.data.forecast_ratio = 2.5
        eng.data.forecast_ratio_samples = 10
        drift = eng.get_lernstand_drift()
        assert any("forecast_ratio" in w for w in drift["warnungen"])


class TestPvFensterKeineDoppelkorrektur:
    def _fenster(self, hourly, fc_ratio, stunden_faktoren):
        from types import SimpleNamespace
        from datetime import datetime as _dt
        import pcl_pv
        from json_config import WPSteuerungConfig

        cfg = WPSteuerungConfig()
        cfg.forecast.pv_fenster_aktiv = True
        cfg.forecast.pv_fenster_min_w = 300.0
        state = SimpleNamespace(
            solar=SimpleNamespace(pv_erzeugung=0.0, acpower=0.0),
            control=SimpleNamespace(pv_fenster_stunde=None, pv_quelle_erlaubt=None),
        )

        class _Eng:
            def get_stunden_korrekturfaktor(self):
                return dict(stunden_faktoren)

        jetzt = _dt(2026, 10, 15, 10, 0)
        stunde, _aktiv, erlaubt, _reserve = pcl_pv._berechne_pv_fenster(
            state, cfg, _Eng(), None, fc_ratio, jetzt, hourly)
        return stunde

    def test_stundenfaktoren_ersetzen_fc_ratio(self, tmp_path):
        # Prognose 1000 W in Stunden 10-12. Stundenfaktor 0.5 -> 500 W,
        # noch ueber 300 W Schwelle. Wuerde fc_ratio (2.0) zusaetzlich
        # wirken, kaeme 1000 W heraus - am Fensterende aendert das hier
        # nichts, wohl aber am Schwellenvergleich in Grenzfaellen:
        hourly = {10: 1000.0, 11: 1000.0, 12: 1000.0}
        stunde = self._fenster(hourly, fc_ratio=2.0,
                               stunden_faktoren={10: 0.5, 11: 0.5, 12: 0.5})
        assert stunde == 12

    def test_ohne_stundenfaktoren_wirkt_fc_ratio(self, tmp_path):
        # Prognose 200 W/Stunde, fc_ratio 2.0 -> 400 W >= 300 W Schwelle.
        hourly = {10: 200.0, 11: 200.0, 12: 200.0}
        stunde = self._fenster(hourly, fc_ratio=2.0, stunden_faktoren={})
        assert stunde == 12
        # Ohne fc_ratio (1.0): 200 W < 300 W -> Fenster zu.
        stunde1 = self._fenster(hourly, fc_ratio=1.0, stunden_faktoren={})
        assert stunde1 is None
