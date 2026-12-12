# -*- coding: utf-8 -*-
"""Heizraten-Trend / Verlauf / Verschlechterungs-Fruehwarnung (12/2026).

Die LearningEngine lernt die Heizrate als EWMA - sie FOLGT einer Drift und
verschleiert sie damit. Diese Tests nageln die Gegenmassnahme fest:

  1) Trend = letzte N vs. vorherige N zaehlfaehige Zyklen je Saison
     (nur zaehlfaehig: >=30 min, Anstieg, keine Zapfung waehrend des Laufs).
  2) Persistierte Basis = erste N zaehlfaehige je Saison (ueberlebt die
     50-Zyklen-Rotation) - Langzeit-Vergleich auch nach Monaten.
  3) Woechentliche Snapshots der gelernten Raten.
  4) Hysterese-Warnung: einmal je Episode ins Log (= Telegram), dauerhaft
     im Lern-Drift sichtbar, Erholung erst unter der Erholungsschwelle.
"""
import logging
from datetime import datetime, timedelta

import pytest

from learning_engine import LearningEngine


def _engine(tmp_path, **cfg):
    e = LearningEngine(data_path=str(tmp_path / "lern.json"))
    for k, v in cfg.items():
        setattr(e.data.config, k, v)
    return e


def _zyklus(eng, start, unten_vor, unten_nach, minuten=60):
    """Ein zaehlfaehiger Zyklus (60 min, Anstieg, Sensoren ok)."""
    eng.update(start, {"unten": unten_vor, "mittig": unten_vor + 2.0,
                       "oben": unten_vor + 4.0}, True)
    eng.update(start + timedelta(minutes=minuten),
               {"unten": unten_nach, "mittig": unten_nach + 2.0,
                "oben": unten_nach + 4.0}, False)


def _serie(eng, start, anzahl, hub_k=4.0, minuten=60, abstand_tage=0):
    """`anzahl` Zyklen mit gleicher Rate (hub_k je `minuten`)."""
    for i in range(anzahl):
        t = start + timedelta(days=abstand_tage * i)
        _zyklus(eng, t, 36.0, 36.0 + hub_k, minuten=minuten)
    return start + timedelta(days=abstand_tage * (anzahl - 1) + 1)


def _zaehlfaehig_eintragen(eng, raten, saison="winter", tag="2026-09-01"):
    """Zyklen direkt als zaehlfaehig markieren (Trend-Einheitstest)."""
    for i, r in enumerate(raten):
        eng.data.cycles.append({
            "end_time": f"{tag}T10:{i:02d}:00", "rate_unten_c_h": r,
            "season": saison, "zaehlfaehig": True})


class TestTrendRechnung:
    def test_trendLetzte10_vs_vorherige10(self, tmp_path):
        e = _engine(tmp_path)
        _zaehlfaehig_eintragen(e, [4.0] * 10 + [4.0] * 10)
        t = e._heizrate_trend_fuer("winter")
        assert t is not None
        assert t["mittel_aktuell"] == pytest.approx(4.0)
        assert t["mittel_vorher"] == pytest.approx(4.0)
        assert t["aenderung_prozent"] == pytest.approx(0.0)
        assert t["pfeil"] == "=" and t["referenz_art"] == "vorherige"

    def test_trend_verschlechterung_negativ(self, tmp_path):
        e = _engine(tmp_path)
        _zaehlfaehig_eintragen(e, [5.0] * 10 + [3.0] * 10)
        t = e._heizrate_trend_fuer("winter")
        assert t["aenderung_prozent"] == pytest.approx(-40.0)
        assert t["pfeil"] == "v"

    def test_trend_verbesserung_positiv(self, tmp_path):
        e = _engine(tmp_path)
        _zaehlfaehig_eintragen(e, [3.0] * 10 + [4.5] * 10)
        t = e._heizrate_trend_fuer("winter")
        assert t["aenderung_prozent"] == pytest.approx(50.0)
        assert t["pfeil"] == "^"

    def test_wenige_zyklen_kein_trend(self, tmp_path):
        e = _engine(tmp_path)
        _zaehlfaehig_eintragen(e, [4.0] * 4)
        assert e._heizrate_trend_fuer("winter") is None

    def test_nur_zaehlfaehige_zaehlen(self, tmp_path):
        e = _engine(tmp_path)
        _zaehlfaehig_eintragen(e, [4.0] * 20)  # 20 -> Trend existiert
        # Nicht-zaehlfaehige (Kurzlauf/Kunstwert) duerfen nicht einfaessen.
        for _ in range(10):
            e.data.cycles.append({
                "end_time": "2026-09-02T10:00:00", "rate_unten_c_h": 0.03,
                "season": "winter", "zaehlfaehig": False})
        t = e._heizrate_trend_fuer("winter")
        assert t is not None
        assert t["mittel_aktuell"] == pytest.approx(4.0)
        # 20 zaehlfaehige (10 davon nicht-zaehlfaehig ignoriert) -> n=10/10
        assert t["n_aktuell"] == 10 and t["n_vorher"] == 10

    def test_ohne_markierung_kein_trend(self, tmp_path):
        e = _engine(tmp_path)
        for _ in range(20):
            e.data.cycles.append({
                "end_time": "2026-09-01T10:00:00", "rate_unten_c_h": 4.0,
                "season": "winter"})  # Altbestand ohne Feld
        assert e._heizrate_trend_fuer("winter") is None

    def test_saisontrennung(self, tmp_path):
        e = _engine(tmp_path)
        _zaehlfaehig_eintragen(e, [4.0] * 20, saison="winter")
        assert e._heizrate_trend_fuer("sommer") is None
        assert e._heizrate_trend_fuer("winter") is not None


class TestBasisUndSnapshots:
    def test_basis_wird_aus_ersten_zehn_gesetzt(self, tmp_path):
        e = _engine(tmp_path)
        start = datetime(2026, 12, 1, 10, 0)
        _serie(e, start, 10, hub_k=4.0)  # 4,0 C/h
        assert e.data.heizraten_baseline["winter"]["mittel"] == pytest.approx(4.0)
        assert e.data.heizraten_baseline["winter"]["n"] == 10

    def test_basis_aendert_sich_nicht_mehr(self, tmp_path):
        e = _engine(tmp_path)
        start = datetime(2026, 12, 1, 10, 0)
        _serie(e, start, 10, hub_k=4.0)
        basis_vorher = dict(e.data.heizraten_baseline["winter"])
        _serie(e, start + timedelta(days=20), 5, hub_k=2.0)  # schlechtere Rate
        assert e.data.heizraten_baseline["winter"] == basis_vorher

    def test_snapshot_woechentlich(self, tmp_path):
        e = _engine(tmp_path)
        start = datetime(2026, 12, 1, 10, 0)
        _serie(e, start, 3, hub_k=4.0)
        assert len(e.data.heizraten_snapshots) == 1
        # Zweiter Zyklus am selben Tag: kein neuer Snapshot.
        _serie(e, start + timedelta(hours=3), 1, hub_k=4.0)
        assert len(e.data.heizraten_snapshots) == 1
        # Nach 8 Tagen: wieder faellig.
        _serie(e, start + timedelta(days=8), 1, hub_k=4.0)
        assert len(e.data.heizraten_snapshots) == 2
        assert "winter" in e.data.heizraten_snapshots[-1]["raten"]


class TestWarnungHysterese:
    def test_warnung_einmal_je_episode(self, tmp_path, caplog):
        e = _engine(tmp_path)
        start = datetime(2026, 12, 1, 10, 0)
        _serie(e, start, 10, hub_k=5.0)                    # Referenzzone 5 C/h
        with caplog.at_level(logging.WARNING):
            _serie(e, start + timedelta(days=30), 10, hub_k=3.0)  # -40 %
        warnungen = [r for r in caplog.records
                     if "VERSCHLECHTERT" in r.getMessage()]
        assert len(warnungen) == 1, [r.getMessage() for r in caplog.records]
        assert e.data.heizrate_warnstatus["winter"]["aktiv"] is True

    def test_warnung_bleibt_im_drift_sichtbar(self, tmp_path):
        e = _engine(tmp_path)
        start = datetime(2026, 12, 1, 10, 0)
        _serie(e, start, 10, hub_k=5.0)
        _serie(e, start + timedelta(days=30), 10, hub_k=3.0)
        drift = e.get_lernstand_drift()
        assert any("verschlechtert" in w.lower() for w in drift["warnungen"]), drift["warnungen"]
        trend = drift["details"]["heat_rates"]["winter"]["trend"]
        assert trend["warn_aktiv"] is True

    def test_erholung_schliesst_episode(self, tmp_path):
        e = _engine(tmp_path)
        start = datetime(2026, 12, 1, 10, 0)
        _serie(e, start, 10, hub_k=5.0)
        _serie(e, start + timedelta(days=30), 10, hub_k=3.0)   # Warnung an
        assert e.data.heizrate_warnstatus["winter"]["aktiv"] is True
        _serie(e, start + timedelta(days=60), 10, hub_k=4.6)   # -8 %: erholt
        assert e.data.heizrate_warnstatus["winter"]["aktiv"] is False

    def test_hysterese_kein_flackern(self, tmp_path, caplog):
        e = _engine(tmp_path)
        start = datetime(2026, 12, 1, 10, 0)
        _serie(e, start, 10, hub_k=5.0)
        _serie(e, start + timedelta(days=30), 10, hub_k=3.0)   # -40 %: an
        assert e.data.heizrate_warnstatus["winter"]["aktiv"] is True
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            # Letzte 10 = 4,1 vs. vorherige 10 = 3,0: +37 % gegen die
            # Vorperiode (deutlich ueber der Erholungsschwelle) -> die
            # Episode SCHLIESST, ohne dass eine neue Warnung feuert. Das
            # ist die Hysterese-Gegenprobe: kein Flackern an der Schwelle.
            _serie(e, start + timedelta(days=60), 10, hub_k=4.1)
        assert not any("VERSCHLECHTERT" in r.getMessage()
                       for r in caplog.records)
        assert e.data.heizrate_warnstatus["winter"]["aktiv"] is False

    def test_keine_warnung_bei_kleiner_aenderung(self, tmp_path, caplog):
        e = _engine(tmp_path)
        start = datetime(2026, 12, 1, 10, 0)
        _serie(e, start, 10, hub_k=5.0)
        with caplog.at_level(logging.WARNING):
            _serie(e, start + timedelta(days=30), 10, hub_k=4.5)  # -10 %
        assert not any("VERSCHLECHTERT" in r.getMessage()
                       for r in caplog.records)
        assert not e.data.heizrate_warnstatus.get("winter", {}).get("aktiv")


class TestSichtbarkeit:
    def test_status_snapshot_enthaelt_trend(self, tmp_path):
        from status_snapshot import _learning_summary
        e = _engine(tmp_path)
        start = datetime(2026, 12, 1, 10, 0)
        _serie(e, start, 10, hub_k=4.0)
        summary = _learning_summary(e)
        assert "heizraten_trend" in summary
        assert summary["heizraten_trend"]["je_saison"]["winter"]["mittel_aktuell"] == pytest.approx(4.0)

    def test_snapshot_whitelist_und_webapp_version(self):
        from pathlib import Path
        wurzel = Path(__file__).resolve().parents[2]
        snap = (wurzel / "Steuerung" / "status_snapshot.py").read_text(encoding="utf-8")
        assert '"heizraten_trend"' in snap
        app = (wurzel / "webapp" / "app.js").read_text(encoding="utf-8")
        assert "heizraten_trend" in app and "1.10.58" in app
        sw = (wurzel / "webapp" / "service-worker.js").read_text(encoding="utf-8")
        assert "wp-webapp-shell-v36" in sw
