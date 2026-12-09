"""Fenster-Tagtyp + Kaltwasser/Volumen aus einer Quelle (12/2026).

1) Morgen-/Abendfenster filtern auf den Tagtyp (werk/we), wenn dafuer
   genug Samples vorliegen; sonst Fallback aufs Gesamtfenster.
2) Kaltwasser/Volumen werden aus boiler_modell (WP-Config) in die
   Lernengine synchronisiert und wirken auf die Zapfmengen-Schaetzung.
"""
from datetime import datetime, timedelta

import pytest

from learning_engine import LearningEngine


def _engine(tmp_path):
    return LearningEngine(data_path=str(tmp_path / "lern.json"))


def _events(eng, spec):
    """spec: [(wochentag_basis_datum, stunde, minute)] -> usage_events."""
    for (tag, h, m) in spec:
        eng.data.usage_events.append({
            "timestamp": tag.replace(hour=h, minute=m).strftime(
                "%Y-%m-%dT%H:%M:%S"),
            "plausibel": True,
        })


class TestMorgenfensterTagtyp:
    def test_werktag_und_wochenende_getrennt(self, tmp_path):
        eng = _engine(tmp_path)
        # Werktags (Mo-Fr, 19.-23.10.) 07:00, Sa/So (24./25.10.) 09:30.
        spec = []
        basis = datetime(2026, 10, 19)  # Montag
        for i in range(5):
            spec.append((basis + timedelta(days=i), 7, 0))
        for i in (5, 6, 12, 13):
            spec.append((basis + timedelta(days=i), 9, 30))
        _events(eng, spec)
        jetzt = basis + timedelta(days=14, hours=12)
        werk = eng.get_learned_morning_window(now=jetzt, wochentag=0)
        we = eng.get_learned_morning_window(now=jetzt, wochentag=5)
        assert werk is not None and we is not None
        # Werktagsfenster frueher als Wochenendfenster.
        assert werk[1] < we[1], (werk, we)

    def test_fallback_auf_gesamtfenster(self, tmp_path):
        eng = _engine(tmp_path)
        # Nur Werktags-Zapfungen; Wochenende ohne Samples -> Gesamtfenster.
        basis = datetime(2026, 10, 19)
        _events(eng, [(basis + timedelta(days=i), 7, 0) for i in range(5)])
        jetzt = basis + timedelta(days=9, hours=12)
        we = eng.get_learned_morning_window(now=jetzt, wochentag=5)
        assert we is not None


class TestAbendfensterTagtyp:
    def test_abend_getrennt(self, tmp_path):
        eng = _engine(tmp_path)
        basis = datetime(2026, 10, 19)  # Montag
        spec = [(basis + timedelta(days=i), 18, 0) for i in range(5)]
        spec += [(basis + timedelta(days=i), 20, 30) for i in (5, 6, 12, 13)]
        _events(eng, spec)
        jetzt = basis + timedelta(days=14, hours=12)
        werk = eng.get_learned_evening_window(now=jetzt, wochentag=0)
        we = eng.get_learned_evening_window(now=jetzt, wochentag=5)
        assert werk is not None and we is not None
        assert werk[1] < we[1], (werk, we)


class TestKaltwasserVolumenSync:
    def _zapfe(self, eng, start, oben_vor):
        eng.update(start, {"unten": 43.0, "mittig": 47.0, "oben": oben_vor},
                   False)
        eng.update(start + timedelta(minutes=1),
                   {"unten": 27.0, "mittig": 46.5, "oben": oben_vor - 1.0},
                   False)
        eng.update(start + timedelta(minutes=8),
                   {"unten": 27.0, "mittig": 46.5, "oben": oben_vor - 1.0},
                   False)

    def test_update_synchronisiert_und_schaetzt_mit_kaltwasser(self, tmp_path):
        eng = _engine(tmp_path)
        # Kaltwasser 15 C (statt Default 10) + Volumen 300 syncen,
        # dann Zapfung bei oben 42 C: Spreizung 42-15=27 K (statt 32 K)
        # -> groessere Menge als mit 10 C.
        eng.update(datetime(2026, 10, 15, 12, 0),
                   {"unten": 40.0, "mittig": 41.0, "oben": 42.0}, False,
                   kaltwasser_c=15.0, speicher_volumen_l=300.0)
        assert eng.data.config.kaltwasser_c == pytest.approx(15.0)
        assert eng.data.config.speicher_volumen_l == pytest.approx(300.0)
        self._zapfe(eng, datetime(2026, 10, 15, 18, 30), 42.0)
        menge = eng.data.usage_events[-1]["zapfmenge_l"]
        # 16 K * 300 * 1.163 * 0.5 / (1.163 * 27) = 88.9 l
        assert menge == pytest.approx(88.9, abs=2.0)
