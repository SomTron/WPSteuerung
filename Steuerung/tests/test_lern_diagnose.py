"""Erweiterte Lern-Diagnose (12/2026): get_lernstand_drift.

1) Alter gelernter Werte (letzte Zapfung/Zyklus/Tagesbilanz,
   Stundenprofil-Tage, Start-Korrektur) inkl. Warnung >30 Tage.
2) Heizraten-Plausibilitaet unten + mitte (Obergrenze/Samples).
3) Speichermodell-Faktor: Saettigung an der Klemmgrenze wird gemeldet.
4) Residuen: Mittel der letzten Zyklen vs. gelernt >30 % -> Warnung.
Die Rueckgabe bleibt kompatibel: warnungen/anzahl plus details.
"""
from datetime import datetime, timedelta

import pytest

from learning_engine import LearningEngine, _get_season


def _engine(tmp_path):
    return LearningEngine(data_path=str(tmp_path / "lern.json"))


def _alt(iso, tage):
    return (datetime.fromisoformat(iso) - timedelta(days=tage)).isoformat(
        timespec="seconds")


class TestAlter:
    def test_alte_zapfung_warnt(self, tmp_path):
        eng = _engine(tmp_path)
        alt_ts = (datetime.now() - timedelta(days=45)).strftime(
            "%Y-%m-%dT%H:%M:%S")
        eng.data.usage_events = [
            {"timestamp": alt_ts, "plausibel": True}]
        drift = eng.get_lernstand_drift()
        assert drift["details"]["alter_letzte_zapfung_tage"] >= 40
        assert any("Zapfung" in w for w in drift["warnungen"])

    def test_frischer_zyklus_warnt_nicht(self, tmp_path):
        eng = _engine(tmp_path)
        eng.data.cycles = [
            {"end_time": datetime.now().isoformat(timespec="seconds"),
             "rate_unten_c_h": 4.0, "season": _get_season(datetime.now().month)}]
        eng.data.heat_rates[_get_season(datetime.now().month)] = {
            "avg": 4.0, "count": 10}
        drift = eng.get_lernstand_drift()
        assert drift["details"]["alter_letzter_zyklus_tage"] < 1
        assert not any("Heizzyklus" in w for w in drift["warnungen"])


class TestRatenPlausibilitaet:
    def test_rate_ueber_obergrenze_warnt(self, tmp_path):
        eng = _engine(tmp_path)
        eng.data.heat_rates = {"winter": {"avg": 14.0, "count": 10}}
        drift = eng.get_lernstand_drift()
        assert any("Obergrenze" in w for w in drift["warnungen"])
        assert drift["details"]["heat_rates"]["winter"]["avg"] == 14.0

    def test_mitte_ausserhalb_warnt(self, tmp_path):
        eng = _engine(tmp_path)
        eng.data.heat_rates = {
            "winter": {"avg": 4.0, "count": 10,
                       "avg_mitte": 0.0, "count_mitte": 10}}
        drift = eng.get_lernstand_drift()
        assert any("mitte" in w.lower() for w in drift["warnungen"])


class TestFaktorUndResiduen:
    def test_faktor_an_klemmgrenze_warnt(self, tmp_path):
        eng = _engine(tmp_path)
        eng.data.speicher_leistung_faktor = 1.8
        eng.data.speicher_leistung_samples = 10
        drift = eng.get_lernstand_drift()
        assert any("Speichermodell-Faktor" in w for w in drift["warnungen"])
        assert drift["details"]["speicher_leistung_faktor"] == pytest.approx(1.8)

    def test_residuen_starke_abweichung_warnt(self, tmp_path):
        eng = _engine(tmp_path)
        saison = _get_season(datetime.now().month)
        eng.data.heat_rates = {saison: {"avg": 3.0, "count": 10}}
        eng.data.cycles = [
            {"end_time": datetime.now().isoformat(timespec="seconds"),
             "rate_unten_c_h": 6.0, "season": saison}
            for _ in range(5)
        ]
        drift = eng.get_lernstand_drift()
        assert drift["details"]["zyklus_rate_mittel_letzte10"] == pytest.approx(6.0)
        assert any("Letzte Zyklen" in w for w in drift["warnungen"])

    def test_residuen_klein_warnt_nicht(self, tmp_path):
        eng = _engine(tmp_path)
        saison = _get_season(datetime.now().month)
        eng.data.heat_rates = {saison: {"avg": 4.0, "count": 10}}
        eng.data.cycles = [
            {"end_time": datetime.now().isoformat(timespec="seconds"),
             "rate_unten_c_h": 4.2, "season": saison}
            for _ in range(3)
        ]
        drift = eng.get_lernstand_drift()
        assert not any("Letzte Zyklen" in w for w in drift["warnungen"])

    def test_residuen_nur_zaehlfaehige_zyklen(self, tmp_path):
        """Prio 2: Kurzlaeufe/Kunstwerte (0,03 / 16,53 C/h) duerfen die
        Residuen nicht verfaelschen. Nur zaehlfaehige Zyklen zaehlen;
        gibt es welche, wird der Pool nicht mehr mit Rohzyklen gemischt."""
        eng = _engine(tmp_path)
        saison = _get_season(datetime.now().month)
        eng.data.heat_rates = {saison: {"avg": 4.0, "count": 10}}
        jetzt = datetime.now().isoformat(timespec="seconds")
        eng.data.cycles = [
            # zählfähig, nah an der gelernten Rate
            {"end_time": jetzt, "rate_unten_c_h": 4.2, "season": saison,
             "zaehlfaehig": True},
            {"end_time": jetzt, "rate_unten_c_h": 4.1, "season": saison,
             "zaehlfaehig": True},
            # nicht zählfähig (Kurzlauf/Kunstwert) - muss ignoriert werden
            {"end_time": jetzt, "rate_unten_c_h": 0.03, "season": saison,
             "zaehlfaehig": False},
            {"end_time": jetzt, "rate_unten_c_h": 16.53, "season": saison,
             "zaehlfaehig": False},
            # Altbestand ohne Feld -> ebenfalls nicht zaehlfaehig
            {"end_time": jetzt, "rate_unten_c_h": 9.59, "season": saison},
        ]
        drift = eng.get_lernstand_drift()
        assert drift["details"]["zyklus_zaehlfaehig_anzahl"] == 2
        assert drift["details"]["zyklus_raten_letzte10"] == [4.2, 4.1]
        assert drift["details"]["zyklus_rate_mittel_letzte10"] == pytest.approx(4.15)
        assert not any("Letzte Zyklen" in w for w in drift["warnungen"])

    def test_residuen_fallback_ohne_markierung(self, tmp_path):
        """Ohne ein einziges markiertes Feld (Frischinstallation/Altbestand)
        bleibt das alte Verhalten: alle Zyklen als Pool."""
        eng = _engine(tmp_path)
        saison = _get_season(datetime.now().month)
        eng.data.heat_rates = {saison: {"avg": 3.0, "count": 10}}
        jetzt = datetime.now().isoformat(timespec="seconds")
        eng.data.cycles = [
            {"end_time": jetzt, "rate_unten_c_h": 6.0, "season": saison}
            for _ in range(3)
        ]
        drift = eng.get_lernstand_drift()
        assert drift["details"]["zyklus_zaehlfaehig_anzahl"] == 0
        assert drift["details"]["zyklus_rate_mittel_letzte10"] == pytest.approx(6.0)
        assert any("Letzte Zyklen" in w for w in drift["warnungen"])


class TestKompatibilitaetUndApi:
    def test_warnungen_anzahl_bleiben(self, tmp_path):
        eng = _engine(tmp_path)
        drift = eng.get_lernstand_drift()
        assert set(drift) >= {"warnungen", "anzahl", "details"}
        assert drift["anzahl"] == len(drift["warnungen"])

    def test_im_status_snapshot(self, tmp_path):
        from status_snapshot import _learning_summary
        eng = _engine(tmp_path)
        summary = _learning_summary(eng)
        assert "lernstand_drift" in summary
        assert "details" in summary["lernstand_drift"]
