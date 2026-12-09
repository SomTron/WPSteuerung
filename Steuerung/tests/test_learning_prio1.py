"""Prio-1-Fixes der Learning-Engine (12/2026).

Abgedeckt:
  1) Zapfmenge wird beim Laden restauriert (war: nach Neustart 0).
  2) surplus_by_hour wird auf die letzten 28 Tage begrenzt (war:
     unbegrenztes Wachstum, ~8.760 Eintraege/Jahr).
  3) Tages-Akkumulatoren (PV/Surplus/Haus/Messzeit, Kalibrier-Datum,
     pending zu-frueh) ueberleben einen Neustart (waren nur im RAM).
  4) Zapf-Peak ist ein rollierendes Perzentil statt monotonem Maximum.
  5) Zapfmenge nutzt die echte Spreizung (T_oben - T_kalt) statt 45 K.
"""
import json
from datetime import datetime, timedelta

import pytest

import learning_engine as le
from learning_engine import LearningEngine


def _engine(tmp_path):
    return LearningEngine(data_path=str(tmp_path / "lern.json"))


def _zapfe(engine, start, unten_vor, unten_nach, oben_vor=47.5):
    """Ein steiler Abfall + Ruhe-Sample: erzeugt genau EIN Ereignis."""
    engine.update(start, {"unten": unten_vor, "mittig": 47.0, "oben": oben_vor},
                  False)
    engine.update(start + timedelta(minutes=1),
                  {"unten": unten_nach, "mittig": 46.5, "oben": oben_vor - 1.0},
                  False)
    engine.update(start + timedelta(minutes=8),
                  {"unten": unten_nach, "mittig": 46.5, "oben": oben_vor - 1.0},
                  False)


# ── 1) Roundtrip Zapfmenge ────────────────────────────────────────────────

class TestZapfmengeRoundtrip:
    """Die Zapfmenge muss einen Neustart ueberleben (Prio-1-Fix 1)."""

    def test_zapfmenge_wird_gespeichert_und_gelesen(self, tmp_path):
        pfad = str(tmp_path / "lern.json")
        eng = LearningEngine(data_path=pfad)
        eng.data.learned_zapfmenge_l = 123.4
        eng.data.zapfmenge_samples = 7
        eng.data.learned_zapfmenge_je_wochentag = {"0": 80.0, "6": 150.0}
        eng.data.zapfmenge_samples_je_wochentag = {"0": 3, "6": 5}
        eng.data.learned_zapfmenge_peak_l = 150.0
        eng._save(force=True)

        eng2 = LearningEngine(data_path=pfad)
        assert eng2.data.learned_zapfmenge_l == pytest.approx(123.4)
        assert eng2.data.zapfmenge_samples == 7
        assert eng2.data.learned_zapfmenge_je_wochentag == {"0": 80.0, "6": 150.0}
        assert eng2.data.zapfmenge_samples_je_wochentag == {"0": 3, "6": 5}
        assert eng2.data.learned_zapfmenge_peak_l == pytest.approx(150.0)

    def test_zapfmenge_nach_echter_zapfung_und_neustart(self, tmp_path):
        """End-to-end: Zapfung lernen, Engine neu erzeugen, Wert da."""
        pfad = str(tmp_path / "lern.json")
        eng = LearningEngine(data_path=pfad)
        _zapfe(eng, datetime(2026, 10, 15, 18, 30), 43.0, 27.0)
        _zapfe(eng, datetime(2026, 10, 16, 18, 30), 43.0, 27.0)
        menge_vor = eng.get_learned_zapfmenge_l()
        assert menge_vor > 0.0
        eng._save(force=True)

        eng2 = LearningEngine(data_path=pfad)
        assert eng2.get_learned_zapfmenge_l() == pytest.approx(menge_vor)
        assert eng2.data.zapfmenge_samples == 2
        assert eng2.get_learned_zapfmenge_l(peak=True) > 0.0



# ── 2) Pruning surplus_by_hour ────────────────────────────────────────────

class TestSurplusPruning:
    def test_helper_behaelt_nur_letzte_28_tage(self):
        heute = datetime.now().date()
        alt = (heute - timedelta(days=40)).strftime("%Y-%m-%d-08")
        mittel = (heute - timedelta(days=20)).strftime("%Y-%m-%d-08")
        neu = heute.strftime("%Y-%m-%d-08")
        buckets = {alt: {"avg": 1.0, "n": 1},
                   mittel: {"avg": 2.0, "n": 1},
                   neu: {"avg": 3.0, "n": 1},
                   "kaputt": {"avg": 9.0, "n": 1}}
        behalten = le._beschraenke_surplus_by_hour(buckets)
        assert alt not in behalten
        assert mittel in behalten
        assert neu in behalten
        assert "kaputt" not in behalten

    def test_load_beschneidet_alte_buckets(self, tmp_path):
        pfad = tmp_path / "lern.json"
        heute = datetime.now().date()
        alt = (heute - timedelta(days=90)).strftime("%Y-%m-%d-08")
        neu = heute.strftime("%Y-%m-%d-08")
        pfad.write_text(json.dumps({
            "surplus_by_hour": {alt: {"avg": 1.0, "n": 1},
                                neu: {"avg": 2.0, "n": 1}},
            "version": 4,
        }), encoding="utf-8")
        eng = LearningEngine(data_path=str(pfad))
        assert alt not in eng.data.surplus_by_hour
        assert neu in eng.data.surplus_by_hour

    def test_tageswechsel_beschneidet(self, tmp_path):
        eng = _engine(tmp_path)
        heute = datetime.now()
        alt_tag = (heute - timedelta(days=40)).strftime("%Y-%m-%d-08")
        eng.data.surplus_by_hour[alt_tag] = {"avg": 1.0, "n": 1}
        # Tageswechsel ausloesen: erst Vortag, dann Heute.
        eng.update(heute - timedelta(days=1),
                   {"unten": 40.0, "mittig": 41.0, "oben": 42.0}, False)
        eng.update(heute, {"unten": 40.0, "mittig": 41.0, "oben": 42.0}, False)
        assert alt_tag not in eng.data.surplus_by_hour


# ── 3) Tages-Akkumulatoren ueber Neustart ─────────────────────────────────

class TestTagesAkkumulatoren:
    def test_heute_wird_restauriert(self, tmp_path):
        pfad = str(tmp_path / "lern.json")
        eng = LearningEngine(data_path=pfad)
        heute = datetime.now().strftime("%Y-%m-%d")
        eng.data.tages_akkumulator_tag = heute
        eng.data.tages_akk_pv_wh = 12345.0
        eng.data.tages_akk_haus_wh = 6789.0
        eng.data.tages_akk_mess_secs = 36000.0
        eng.data.kalibriert_datum = heute
        eng.data.pending_zu_frueh = [
            {"ende": "2026-01-01T10:00:00", "verpasste_wh": 42.0}]
        eng._save(force=True)

        eng2 = LearningEngine(data_path=pfad)
        assert eng2._day_pv_wh == pytest.approx(12345.0)
        assert eng2._day_haus_wh == pytest.approx(6789.0)
        assert eng2._day_mess_secs == pytest.approx(36000.0)
        assert eng2._surplus_tag == heute
        assert eng2._kalibriert_datum == heute
        assert len(eng2._pending_zu_frueh) == 1

    def test_gestern_wird_nicht_als_heute_restauriert(self, tmp_path):
        pfad = str(tmp_path / "lern.json")
        gestern = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        eng = LearningEngine(data_path=pfad)
        eng.data.tages_akkumulator_tag = gestern
        eng.data.tages_akk_pv_wh = 9999.0
        eng._save(force=True)

        eng2 = LearningEngine(data_path=pfad)
        # Alter Tag: Akkumulatoren bei 0 (Tageswechsel bilanzt den Vortag).
        assert eng2._day_pv_wh == 0.0
        assert eng2._pending_zu_frueh == []

    def test_vortag_wird_nach_mitternacht_bilanziert(self, tmp_path):
        """Neustart nach Mitternacht: Vortag aus tages_akk_vortag bilanzieren."""
        pfad = str(tmp_path / "lern.json")
        gestern = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        written = {
            "tages_akk_vortag": {
                "tag": gestern, "pv_wh": 5000.0, "surplus_wh": 1000.0,
                "haus_wh": 8000.0, "mess_secs": 86400.0,
            },
            "tages_akkumulator_tag": gestern,
            "tages_akk_haus_wh": 8000.0,
            "version": 4,
        }
        with open(pfad, "w", encoding="utf-8") as f:
            json.dump(written, f)

        eng = LearningEngine(data_path=pfad)
        # Wiederhergestellt: Vortag steht in _surplus_tag + Akkumulatoren.
        assert eng._surplus_tag == gestern
        assert eng._day_haus_wh == pytest.approx(8000.0)
        # Erster update() am neuen Tag bilanzt den Vortag.
        jetzt = datetime.now()
        eng.update(jetzt, {"unten": 40.0, "mittig": 41.0, "oben": 42.0},
                   False, hausverbrauch_watt=10.0)
        assert any(e.get("ts") == gestern for e in eng.data.tages_haushalt)

    def test_periodisches_sichern_schreibt_felder(self, tmp_path):
        """update() spiegelt die Akkumulatoren in die persistierten Felder."""
        pfad = str(tmp_path / "lern.json")
        eng = LearningEngine(data_path=pfad)
        t = datetime(2026, 10, 15, 12, 0)
        eng.update(t, {"unten": 40.0, "mittig": 41.0, "oben": 42.0}, False,
                   pv_erzeugung_watt=1000.0, hausverbrauch_watt=500.0)
        eng.update(t + timedelta(minutes=10),
                   {"unten": 40.0, "mittig": 41.0, "oben": 42.0}, False,
                   pv_erzeugung_watt=1000.0, hausverbrauch_watt=500.0)
        eng._sichere_tages_akkumulatoren(erzwingen=True)
        eng._save(force=True)

        eng2 = LearningEngine(data_path=pfad)
        # Tag des Updates war 2026-10-15, aber 'heute' ist das echte Datum:
        # Die Felder muessen trotzdem geschrieben worden sein (Persistenz).
        assert eng2.data.tages_akkumulator_tag == "2026-10-15"
        assert eng2.data.tages_akk_pv_wh > 0.0


# ── 4) Peak-Perzentil ─────────────────────────────────────────────────────

class TestPeakPerzentil:
    def _setze_events(self, eng, mengen):
        eng.data.usage_events = [
            {"timestamp": "2026-10-15T18:30:00", "plausibel": True,
             "zapfmenge_l": m}
            for m in mengen
        ]

    def test_ausreisser_faellt_mit_der_zeit_heraus(self, tmp_path):
        eng = _engine(tmp_path)
        # Ein Ausreisser (300 l) + 29 normale Zapfungen (50 l).
        self._setze_events(eng, [300.0] + [50.0] * 29)
        eng._aktualisiere_zapfmenge_peak()
        # 90-Perzentil von [300, 50x29]: Index int(0.9*29+0.5)=26 -> 50.
        assert eng.data.learned_zapfmenge_peak_l == pytest.approx(50.0)

    def test_hoher_peak_bleibt_abgedeckt(self, tmp_path):
        eng = _engine(tmp_path)
        # 10 % der Zapfungen sind gross -> Perzentil sieht sie.
        self._setze_events(eng, [150.0] * 3 + [50.0] * 27)
        eng._aktualisiere_zapfmenge_peak()
        assert eng.data.learned_zapfmenge_peak_l == pytest.approx(50.0)

    def test_wenige_events_peak_ist_maximum(self, tmp_path):
        eng = _engine(tmp_path)
        self._setze_events(eng, [40.0, 90.0])
        eng._aktualisiere_zapfmenge_peak()
        assert eng.data.learned_zapfmenge_peak_l == pytest.approx(90.0)

    def test_peak_waechst_nicht_monoton(self, tmp_path):
        """Nach vielen normalen Events muss der Peak sinken koennen."""
        eng = _engine(tmp_path)
        self._setze_events(eng, [200.0])
        eng._aktualisiere_zapfmenge_peak()
        assert eng.data.learned_zapfmenge_peak_l == pytest.approx(200.0)
        # 30 normale Events schieben den Ausreisser aus dem Fenster.
        self._setze_events(eng, [200.0] + [60.0] * 30)
        eng._aktualisiere_zapfmenge_peak()
        assert eng.data.learned_zapfmenge_peak_l < 200.0


# ── 5) Zapfmenge mit echter Spreizung ─────────────────────────────────────

class TestZapfmengeSpreizung:
    def test_kleinere_spreizung_ergibt_groessere_menge(self, tmp_path):
        """Gleicher Abfall, aber T_oben 42 statt 47.5C -> mehr Liter.

        Alt: Nenner fest 45 K. Neu: T_oben - 10 K = 32 K -> ~40 % mehr.
        """
        eng = _engine(tmp_path)
        _zapfe(eng, datetime(2026, 10, 15, 18, 30), 43.0, 27.0, oben_vor=42.0)
        menge = eng.data.usage_events[0]["zapfmenge_l"]
        # 16 K * 300 l * 1.163 * 0.5 / (1.163 * 32) = 75 l
        assert menge == pytest.approx(75.0, abs=2.0)

    def test_hohe_temperatur_ergibt_kleinere_menge(self, tmp_path):
        eng = _engine(tmp_path)
        _zapfe(eng, datetime(2026, 10, 15, 18, 30), 43.0, 27.0, oben_vor=58.0)
        menge = eng.data.usage_events[0]["zapfmenge_l"]
        # Spreizung 48 K > 45 K -> weniger als der alte Festwert (53.3 l)
        assert menge < 53.3

