"""Technik-Aufarbeitung (12/2026): generischer Loader + Morgen-Zielzeit.

1) _load restauriert ALLE LearningData-Felder generisch (keine
   Handliste mehr - ein vergessenes Feld ging frueher verloren).
   Roundtrip-Test ueber saemtliche Felder.
2) Fremdfelder im JSON werden ignoriert; fehlende Felder bekommen
   ihre Dataclass-Defaults.
3) Morgen-Zielzeit wird getrennt nach Werktag/Wochenende gelernt
   (analog zur Abend-Zielzeit); Getter mit optionalem Wochentag.
"""
import json
from dataclasses import asdict, fields
from datetime import datetime, timedelta

import pytest

from learning_engine import LearningEngine, LearningData


def _engine(tmp_path):
    return LearningEngine(data_path=str(tmp_path / "lern.json"))


class TestGenerischerLoader:
    def test_roundtrip_alle_felder(self, tmp_path):
        pfad = str(tmp_path / "lern.json")
        eng = LearningEngine(data_path=pfad)
        d = eng.data
        d.learned_zapfmenge_l = 111.0
        d.zapfmenge_samples = 9
        d.learned_zapfmenge_je_wochentag = {"4": 90.0}
        d.zapfmenge_samples_je_wochentag = {"4": 4}
        d.learned_zapfmenge_peak_l = 140.0
        d.learned_target_hour_werk = 18.0
        d.target_hour_samples_werk = 12
        d.learned_morning_target_hour_werk = 6.5
        d.morning_target_hour_samples_werk = 8
        d.forecast_ratio = 1.234
        d.forecast_ratio_samples = 42
        d.speicher_leistung_faktor = 1.15
        d.speicher_leistung_samples = 7
        d.tages_akk_pv_wh = 5432.0
        d.kalibriert_datum = "2026-12-07"
        eng._save(force=True)

        eng2 = LearningEngine(data_path=pfad)
        vorher = asdict(eng.data)
        nachher = asdict(eng2.data)
        # Spezialfelder mit eigener Logik werden unten ausgenommen.
        ausgenommen = {
            "heat_rates", "surplus_by_hour", "tages_haushalt",
            "start_korrektur", "config",
        }
        for f in fields(LearningData):
            if f.name in ausgenommen:
                continue
            assert nachher[f.name] == vorher[f.name], (
                f"Feld {f.name}: {vorher[f.name]!r} -> {nachher[f.name]!r}")

    def test_fremdfelder_werden_ignoriert(self, tmp_path):
        pfad = tmp_path / "lern.json"
        pfad.write_text(json.dumps({
            "cycles": [], "usage_events": [],
            "heat_rates": {"winter": {"avg": 4.0, "count": 9}},
            "learned_target_hour": 18.0, "target_hour_samples": 9,
            "version": 4,
            "voellig_fremdes_feld": {"x": 1},
        }), encoding="utf-8")
        eng = LearningEngine(data_path=str(pfad))
        assert eng.get_learned_heating_rate(1) == pytest.approx(4.0)
        assert not hasattr(eng.data, "voellig_fremdes_feld")

    def test_fehlende_felder_bekommen_defaults(self, tmp_path):
        pfad = tmp_path / "lern.json"
        pfad.write_text(json.dumps({
            "cycles": [], "usage_events": [],
            "heat_rates": {"winter": {"avg": 4.0, "count": 9}},
            "learned_target_hour": 18.0, "target_hour_samples": 9,
            "version": 4,
        }), encoding="utf-8")
        eng = LearningEngine(data_path=str(pfad))
        assert eng.data.forecast_ratio == 1.0
        assert eng.data.speicher_leistung_faktor == 1.0
        assert eng.data.morning_target_hour_samples_we == 0


class TestStundenAbweichungsMigration:
    """Prio 1 (12/2026): Vor dem Watt-Fix (a849c55) wurden die Eingaben
    (bereits Watt) nochmals mit der Arrayflaeche multipliziert - die
    Tages-Buckets bis inkl. 09.12.2026 sind um den Flaechenfaktor zu
    gross und klemmen alle Stunden-Korrekturfaktoren auf 0,2.
    Die Loader-Migration (v4 -> v5) verwirft sie einmalig; danach
    greift wieder der globale forecast_ratio (Fallback im PV-Fenster),
    bis >= 3 saubere Tage je Stunde gelernt sind."""

    def _schreibe(self, pfad, version, deviations):
        pfad.write_text(json.dumps({
            "cycles": [], "usage_events": [],
            "heat_rates": {},
            "learned_target_hour": 18.0, "target_hour_samples": 9,
            "version": version,
            "forecast_hourly_deviations": deviations,
        }), encoding="utf-8")

    def test_v4_altlast_wird_verworfen(self, tmp_path):
        from learning_engine import _STUNDEN_ABWEICHUNG_AB_TAG
        pfad = tmp_path / "lern.json"
        self._schreibe(pfad, 4, {
            "2026-10-22-12": {"forecast": 67.42, "actual": 17.49,
                               "deviation": -49.93, "n": 360},
            "2026-12-09-14": {"forecast": 16048.31, "actual": 1565.51,
                               "deviation": -14482.8, "n": 360},
            "2026-12-10-12": {"forecast": 300.0, "actual": 200.0,
                               "deviation": -100.0, "n": 360},
        })
        eng = LearningEngine(data_path=str(pfad))
        assert "2026-12-10-12" in eng.data.forecast_hourly_deviations
        assert "2026-10-22-12" not in eng.data.forecast_hourly_deviations
        assert "2026-12-09-14" not in eng.data.forecast_hourly_deviations
        # Version wird auf v5 angehoben (Dataclass-Default beim Speichern
        # und Loader schreiben 5) - naechster Start migriert nicht erneut.
        assert eng.data.version >= 5
        assert _STUNDEN_ABWEICHUNG_AB_TAG == "2026-12-10"

    def test_v5_wird_nicht_mehr_migriert(self, tmp_path):
        pfad = tmp_path / "lern.json"
        alt = {"2026-10-22-12": {"forecast": 67.42, "actual": 17.49,
                                  "deviation": -49.93, "n": 360}}
        self._schreibe(pfad, 5, alt)
        eng = LearningEngine(data_path=str(pfad))
        assert eng.data.forecast_hourly_deviations == alt

    def test_migration_ist_idempotent_und_persistiert(self, tmp_path):
        pfad = tmp_path / "lern.json"
        self._schreibe(pfad, 4, {
            "2026-12-09-13": {"forecast": 12103.39, "actual": 1064.97,
                               "deviation": -11038.42, "n": 251},
            "2026-12-10-13": {"forecast": 400.0, "actual": 300.0,
                               "deviation": -100.0, "n": 360},
        })
        eng = LearningEngine(data_path=str(pfad))
        eng._save(force=True)
        eng2 = LearningEngine(data_path=str(pfad))
        assert eng2.data.version >= 5
        assert list(eng2.data.forecast_hourly_deviations) == ["2026-12-10-13"]
        # Ohne saubere Stunden-Daten kein Stundenfaktor (PV-Fenster faellt
        # auf den globalen forecast_ratio zurueck - bewusste Reihenfolge).
        assert eng2.get_stunden_korrekturfaktor() == {}

    def test_ohne_version_oder_kaputt_wird_auch_migriert(self, tmp_path):
        pfad = tmp_path / "lern.json"
        pfad.write_text(json.dumps({
            "cycles": [], "usage_events": [],
            "learned_target_hour": 18.0, "target_hour_samples": 9,
            "forecast_hourly_deviations": {
                "2026-12-09-14": {"forecast": 16048.31, "actual": 1.0,
                                   "deviation": -16047.31, "n": 360},
                "kaputt": "kein dict",
            },
        }), encoding="utf-8")
        eng = LearningEngine(data_path=str(pfad))
        assert eng.data.forecast_hourly_deviations == {}


def _zapfe(eng, start):
    temps_vor = {"unten": 43.0, "mittig": 47.0, "oben": 47.5}
    temps_nach = {"unten": 27.0, "mittig": 46.5, "oben": 46.5}
    eng.update(start, temps_vor, False)
    eng.update(start + timedelta(minutes=1), temps_nach, False)
    eng.update(start + timedelta(minutes=8), temps_nach, False)


class TestMorgenZielzeitTagtyp:
    def test_morgen_getrennt_nach_tagtyp(self, tmp_path):
        eng = _engine(tmp_path)
        # Werktag 06:30 (Mo), Wochenende 08:00 (Sa).
        _zapfe(eng, datetime(2026, 10, 19, 6, 30))
        _zapfe(eng, datetime(2026, 10, 20, 6, 30))
        _zapfe(eng, datetime(2026, 10, 21, 6, 30))
        _zapfe(eng, datetime(2026, 10, 24, 8, 0))
        _zapfe(eng, datetime(2026, 10, 25, 8, 0))
        _zapfe(eng, datetime(2026, 10, 31, 8, 0))
        assert eng.data.morning_target_hour_samples_werk >= 3
        assert eng.data.morning_target_hour_samples_we >= 3
        assert eng.get_learned_morning_target_hour(0) < \
            eng.get_learned_morning_target_hour(5)
        # Ohne Wochentag bleibt der globale Wert wie bisher verfuegbar.
        assert eng.get_learned_morning_target_hour() > 0
