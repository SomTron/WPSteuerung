"""Start-Korrektur durch Ziel-Verfehlung / "zu frueh" (adaptiv, EWMA).

Nutzerwunsch: CalcStart soll bei Ziel-Verfehlung früher starten und bei
"zu oft zu frueh" wieder später - kontinuierlich selbstlernend (EWMA), aber
konservativ und geklemmt, damit die Regel nie "ueberschießt". Der
Temperaturfehler am Zyklus-Ende wird über die gelernte Heizrate in Minuten
umgerechnet und als EWMA geglättet. Alle DREI Fühler gehen ein (der kälteste
entscheidet), damit ein stratifizierter Speicher nicht fälschlich als
Verfehlung zählt. Ungewöhnliche Zapfungen kurz vor dem Lauf werden nicht
gewertet (Schutzfenster). Getrennt nach Werktag (Mo-Fr) und Wochenende
(Sa-So). Nur CalcStart-Läufe zählen.

Gedeckelt durch ``start_korrektur_max_min`` - die Regel soll nie
"ueberschiessen".
"""
from datetime import datetime, timedelta

import pytest

from learning_engine import LearningEngine
from json_config import CalculatedStartConfig, CalcEtappeConfig
from priority_control import evaluate_calculated_start

# 12.10.2026 = Montag (siehe test_zapfmenge_vorhaltung). Daraus:
# 15.10. = Donnerstag (Werktag), 17.10. = Samstag (Wochenende).
_WERKTAG = datetime(2026, 10, 15, 18, 0)     # Do, weekday()==3
_WOCHENENDE = datetime(2026, 10, 17, 18, 0)  # Sa, weekday()==5


def _engine(tmp_path):
    return LearningEngine(data_path=str(tmp_path / "lern.json"))


def _lauf(eng, start, end_temps, soll=42.0, dauer_min=60):
    """Ein abgeschlossener Heizzyklus (Kompressor EIN -> AUS).

    ``end_temps`` = (unten, mittig, oben) am Zyklus-ENDE. Der Sollwert wird
    nur beim AUS-Sample gebraucht (dort finalisiert die Engine den Zyklus).
    """
    tup = {"unten": end_temps[0], "mittig": end_temps[1], "oben": end_temps[2]}
    eng.update(start, tup, True, calcstart_soll_c=soll,
               lauf_start_regel="CalcStart-Abend")
    eng.update(start + timedelta(minutes=dauer_min), tup, False,
               calcstart_soll_c=soll)


def _zapfe(eng, start, unten_vor, unten_nach, mitte_vor=47.0, mitte_nach=46.5):
    """Ein steiler Abfall + Ruhe-Sample: erzeugt genau EIN plausibles Ereignis."""
    eng.update(start, {"unten": unten_vor, "mittig": mitte_vor, "oben": 47.5}, False)
    eng.update(start + timedelta(minutes=1),
               {"unten": unten_nach, "mittig": mitte_nach, "oben": 46.5}, False)
    eng.update(start + timedelta(minutes=8),
               {"unten": unten_nach, "mittig": mitte_nach, "oben": 46.5}, False)


def _nacheinander(base, n, wochenende):
    """``n`` aufeinanderfolgende Tage ab ``base``, gefiltert nach Tagtyp.

    ``wochenende=False`` -> nur Mo-Fr, ``wochenende=True`` -> nur Sa/So.
    Verhindert, dass ``+timedelta(days=i)`` versehentlich ins Wochenende
    ueberlaeuft (2026-10-15 ist Do, +2 = Sa).
    """
    tage = []
    d = base
    while len(tage) < n:
        ist_we = d.weekday() >= 5
        if ist_we == wochenende:
            tage.append(d)
        d += timedelta(days=1)
    return tage


class TestZielVerfehlung:
    """Ziel-Verfehlung zieht die Korrektur adaptiv nach FRUEHER (positiv, EWMA)."""

    def test_erste_verfehlung_ewma(self, tmp_path):
        eng = _engine(tmp_path)
        # 1 Fehlstart: Defizit 6 K / Rate 3 K/h = 120 min -> auf 20 min geklemmt.
        # EWMA: 0*0,8 + 20*0,2 = 4,0 min.
        _lauf(eng, _WERKTAG, (35.0, 37.0, 40.0))
        assert eng.get_start_korrektur_min(3) == pytest.approx(4.0)

    def test_mehrere_verfehlungen_frueher(self, tmp_path):
        eng = _engine(tmp_path)
        for tag in _nacheinander(_WERKTAG, 5, wochenende=False):
            _lauf(eng, tag, (35.0, 37.0, 40.0))
        # 5 Schritte EWMA konvergieren gegen 20 min: ~13,45 min.
        assert eng.get_start_korrektur_min(3) == pytest.approx(13.45, abs=0.2)
        assert eng.get_start_korrektur_min(3) > 0.0

    def test_tagtyp_getrennt(self, tmp_path):
        eng = _engine(tmp_path)
        for tag in _nacheinander(_WERKTAG, 5, wochenende=False):
            _lauf(eng, tag, (35.0, 37.0, 40.0))
        assert eng.get_start_korrektur_min(3) > 0.0
        assert eng.get_start_korrektur_min(5) == pytest.approx(0.0)

    def test_wochenende_hat_eigenen_wert(self, tmp_path):
        eng = _engine(tmp_path)
        for tag in _nacheinander(_WOCHENENDE, 5, wochenende=True):
            _lauf(eng, tag, (35.0, 37.0, 40.0))
        assert eng.get_start_korrektur_min(5) > 0.0
        assert eng.get_start_korrektur_min(0) == pytest.approx(0.0)


class TestAlleDreiFuehler:
    """Der KAELTESTE der drei Fuehler entscheidet - nicht nur unten."""

    def test_mitte_ist_der_kaelteste_und_zaehlt(self, tmp_path):
        eng = _engine(tmp_path)
        # unten warm, aber mitte kalt -> min() = mitte -> Defizit 3 K.
        for tag in _nacheinander(_WERKTAG, 5, wochenende=False):
            _lauf(eng, tag, (43.0, 38.0, 44.0))
        assert eng.get_start_korrektur_min(3) > 0.0

    def test_alle_im_zielbereich_neutral(self, tmp_path):
        eng = _engine(tmp_path)
        for tag in _nacheinander(_WERKTAG, 5, wochenende=False):
            _lauf(eng, tag, (41.5, 42.0, 47.0))
        assert eng.get_start_korrektur_min(3) == pytest.approx(0.0)


class TestZuFrueh:
    """Zu viele "zu frueh"-Laeufe ziehen die Korrektur nach SPAETER (negativ)."""

    def test_mehrere_zu_frueh_spaeter(self, tmp_path):
        eng = _engine(tmp_path)
        # Kaelster Fuehler >= Soll + Overshoot (46) -> zu frueh, beob = -20 min.
        for tag in _nacheinander(_WERKTAG, 5, wochenende=False):
            _lauf(eng, tag, (47.0, 47.5, 48.0))
        assert eng.get_start_korrektur_min(3) == pytest.approx(-13.45, abs=0.2)
        assert eng.get_start_korrektur_min(3) < 0.0

    def test_verfehlung_zieht_wieder_zurueck(self, tmp_path):
        eng = _engine(tmp_path)
        tage = _nacheinander(_WERKTAG, 6, wochenende=False)
        for i in range(3):  # erst zu frueh -> negativ
            _lauf(eng, tage[i], (47.0, 47.5, 48.0))
        assert eng.get_start_korrektur_min(3) < 0.0
        for i in range(3, 6):  # dann Fehlstarts -> schwingt zurueck
            _lauf(eng, tage[i], (35.0, 37.0, 40.0))
        assert eng.get_start_korrektur_min(3) > 0.0

    def test_im_zielbereich_laeuft_zu_null(self, tmp_path):
        eng = _engine(tmp_path)
        tage = _nacheinander(_WERKTAG, 10, wochenende=False)
        for i in range(5):  # erst positiv
            _lauf(eng, tage[i], (35.0, 37.0, 40.0))
        vorher = eng.get_start_korrektur_min(3)
        assert vorher > 0.0
        for i in range(5, 10):  # dann im Zielbereich -> Zerfall Richtung 0
            _lauf(eng, tage[i], (41.5, 42.0, 47.0))
        nachher = eng.get_start_korrektur_min(3)
        assert nachher < vorher, f"Korrektur zerfaellt nicht: {vorher} -> {nachher}"


class TestZapfSchutz:
    """Ungewoehnliche Zapfung kurz vor dem Lauf verhindert die Wertung."""

    def test_zapfung_vor_dem_lauf_verhindert(self, tmp_path):
        eng = _engine(tmp_path)
        # Plausible Zapfung 30 min vor dem (Fehl-)Lauf.
        _zapfe(eng, _WERKTAG - timedelta(minutes=30), 43.0, 27.0)
        _lauf(eng, _WERKTAG, (35.0, 37.0, 40.0))
        # Ohne Schutz waere die Korrektur 4,0 min - mit Schutz bleibt sie 0.
        assert eng.get_start_korrektur_min(3) == pytest.approx(0.0)


class TestKlammerUndAktiv:
    """Deckel verhindert Ueberschiessen; inaktiv bleibt neutral."""

    def test_klammer_bei_vielen_verfehlungen(self, tmp_path):
        eng = _engine(tmp_path)
        for tag in _nacheinander(_WERKTAG, 30, wochenende=False):
            _lauf(eng, tag, (35.0, 37.0, 40.0))
        wert = eng.get_start_korrektur_min(3)
        assert 0.0 < wert <= 45.0, f"Korrektur ausserhalb des Bands: {wert}"
        # EWMA konvergiert gegen den Beobachtungswert 20 min.
        assert wert == pytest.approx(20.0, abs=0.5)

    def test_inaktiv_immer_neutral(self, tmp_path):
        eng = _engine(tmp_path)
        eng.data.config.start_korrektur_aktiv = False
        for tag in _nacheinander(_WERKTAG, 6, wochenende=False):
            _lauf(eng, tag, (35.0, 37.0, 40.0))
        assert eng.get_start_korrektur_min(3) == pytest.approx(0.0)


class TestZyklusstartFlag:
    def test_sondermodus_am_start_pausiert_korrektur(self, tmp_path):
        eng = _engine(tmp_path)
        start = _WERKTAG
        tup = {"unten": 35.0, "mittig": 37.0, "oben": 40.0}
        eng.update(
            start, tup, True, calcstart_soll_c=42.0,
            lauf_start_regel="CalcStart-Abend", start_korrektur_aktiv=False,
        )
        eng.update(
            start + timedelta(minutes=60), tup, False,
            calcstart_soll_c=42.0, start_korrektur_aktiv=True,
        )
        assert eng.get_start_korrektur_min(3) == pytest.approx(0.0)

    def test_flagwechsel_waehrend_zyklus_wird_uebersprungen(self, tmp_path):
        eng = _engine(tmp_path)
        start = _WERKTAG
        tup = {"unten": 35.0, "mittig": 37.0, "oben": 40.0}
        eng.update(
            start, tup, True, calcstart_soll_c=42.0,
            lauf_start_regel="CalcStart-Abend", start_korrektur_aktiv=True,
        )
        eng.update(
            start + timedelta(minutes=60), tup, False,
            calcstart_soll_c=42.0, start_korrektur_aktiv=False,
        )
        assert eng.get_start_korrektur_min(3) == pytest.approx(0.0)


class TestZykluskontextwechsel:
    def test_moduswechsel_waehrend_zyklus_wird_uebersprungen(self, tmp_path):
        eng = _engine(tmp_path)
        start = _WERKTAG
        tup = {"unten": 35.0, "mittig": 37.0, "oben": 40.0}
        eng.update(
            start, tup, True, calcstart_soll_c=42.0,
            lauf_start_regel="CalcStart-Abend", start_korrektur_aktiv=True,
        )
        eng.update(
            start + timedelta(minutes=60), tup, False,
            calcstart_soll_c=45.0, start_korrektur_aktiv=False,
        )
        assert eng.get_start_korrektur_min(3) == pytest.approx(0.0)

    def test_zielwechsel_waehrend_zyklus_wird_uebersprungen(self, tmp_path):
        eng = _engine(tmp_path)
        start = _WERKTAG
        tup = {"unten": 35.0, "mittig": 37.0, "oben": 40.0}
        eng.update(
            start, tup, True, calcstart_soll_c=42.0,
            lauf_start_regel="CalcStart-Abend", start_korrektur_aktiv=True,
        )
        eng.update(
            start + timedelta(minutes=60), tup, False,
            calcstart_soll_c=45.0, start_korrektur_aktiv=True,
        )
        assert eng.get_start_korrektur_min(3) == pytest.approx(0.0)


class TestPersistenz:
    """Der gelernte Wert ueberlebt einen Neustart (JSON)."""

    def test_nach_neustart_geladen(self, tmp_path):
        pfad = str(tmp_path / "lern.json")
        eng = LearningEngine(data_path=pfad)
        for tag in _nacheinander(_WERKTAG, 5, wochenende=False):
            _lauf(eng, tag, (35.0, 37.0, 40.0))
        vorher = eng.get_start_korrektur_min(3)
        neu = LearningEngine(data_path=pfad)
        assert neu.get_start_korrektur_min(3) == pytest.approx(vorher)


class TestNurCalcStart:
    """Nur CalcStart-Laeufe zaehlen - andere Regeln bleiben unberuehrt."""

    def test_legionellenlauf_zielt_nicht(self, tmp_path):
        eng = _engine(tmp_path)
        for tag in _nacheinander(_WERKTAG, 5, wochenende=False):
            tup = {"unten": 35.0, "mittig": 37.0, "oben": 40.0}
            eng.update(tag, tup, True, calcstart_soll_c=42.0,
                       lauf_start_regel="Legionellen")
            eng.update(tag + timedelta(minutes=60), tup, False,
                       calcstart_soll_c=42.0)
        assert eng.get_start_korrektur_min(3) == pytest.approx(0.0)


class TestCalcStartVerdrahtung:
    """Die Korrektur verschiebt den geplanten Start in die richtige Richtung."""

    def _start(self, korrektur_min):
        cfg = CalculatedStartConfig()
        r = evaluate_calculated_start(
            calc_cfg=cfg,
            temp_dict={"unten": 30.0, "mittig": 35.0, "oben": 40.0},
            now_hour=10, now_minute=0,
            nachtsperre_start=19, nachtsperre_ende=8,
            forecast_wh_qm=2000.0,
            learned_heating_rate_unten=3.0,
            learned_heating_rate_gesamt=2.0,
            learned_target_hour=17.0,
            feedin_watt=0.0, soc=50.0, fc_ratio=1.0,
            surplus_profile=None,
            pv_acpower=0.0, battery_power=0.0, solar_stale=False,
            start_korrektur_min=korrektur_min,
        )
        return r.regel_dict or {}

    def test_positiv_legt_start_frueher(self):
        d0 = self._start(0.0)
        dplus = self._start(20.0)
        assert dplus["hours_needed"] > d0["hours_needed"], (
            f"Vorlauf muss den Bedarf erhoehen: {d0} -> {dplus}")
        assert dplus["planned_start_hour"] < d0["planned_start_hour"], (
            f"Start nicht frueher: {d0['planned_start_hour']} -> "
            f"{dplus['planned_start_hour']}")

    def test_negativ_legt_start_spaeter(self):
        d0 = self._start(0.0)
        dminus = self._start(-15.0)
        assert dminus["planned_start_hour"] > d0["planned_start_hour"], (
            f"Start nicht spaeter: {d0['planned_start_hour']} -> "
            f"{dminus['planned_start_hour']}")

    def test_korrektur_ist_in_regel_dict_sichtbar(self):
        d = self._start(20.0)
        assert d.get("start_korrektur_min") == pytest.approx(20.0)


class TestEtappenKorrekturEinrechnung:
    """Nr. 8: Die Start-Korrektur steckt im Etappenplan (Anzeige =
    Entscheidung) und wird nicht doppelt addiert."""

    def _start_mit_etappen(self, korrektur_min):
        from json_config import CalcEtappeConfig
        cfg = CalculatedStartConfig(
            aktiv=True, solltemperatur_c=42.0, target_uhr=17, tmax_c=48.0,
            etappen=[CalcEtappeConfig(
                name="Abend", ziel_uhr=18.0, solltemperatur_c=42.0,
                temperaturfuehler="unten", puffer_h=0.5)],
        )
        return evaluate_calculated_start(
            calc_cfg=cfg,
            temp_dict={"unten": 30.0, "mittig": 35.0, "oben": 40.0},
            now_hour=10, now_minute=0,
            nachtsperre_start=19, nachtsperre_ende=8,
            forecast_wh_qm=2000.0,
            learned_heating_rate_unten=3.0,
            learned_heating_rate_gesamt=2.0,
            learned_target_hour=17.0,
            feedin_watt=0.0, soc=50.0, fc_ratio=1.0,
            surplus_profile=None,
            pv_acpower=0.0, battery_power=0.0, solar_stale=False,
            start_korrektur_min=korrektur_min,
        )

    def test_puffer_enthaelt_die_korrektur(self):
        r0 = self._start_mit_etappen(0.0)
        r45 = self._start_mit_etappen(45.0)
        e0 = r0.regel_dict["etappen"][0]
        e45 = r45.regel_dict["etappen"][0]
        # +45 min Korrektur = 0,75 h weniger Puffer, gleicher Heizbedarf.
        assert abs((e0["puffer_h"] - e45["puffer_h"]) - 0.75) < 0.01, (
            e0, e45)
        assert e45["hours_needed"] == pytest.approx(e0["hours_needed"])
        assert e45["start_korrektur_min"] == pytest.approx(45.0)

    def test_startzeiten_wandern_mit_der_korrektur(self):
        r0 = self._start_mit_etappen(0.0)
        r45 = self._start_mit_etappen(45.0)
        e0 = r0.regel_dict["etappen"][0]
        e45 = r45.regel_dict["etappen"][0]
        assert abs((e0["start_uhr"] - e45["start_uhr"]) - 0.75) < 0.01, (
            e0, e45)
        assert abs((e0["spaetester_start_uhr"]
                    - e45["spaetester_start_uhr"]) - 0.75) < 0.01, (e0, e45)

    def test_keine_doppelzaehlung_im_bedarf(self):
        """regel_dict.hours_needed = Etappen-Bedarf + Korrektur (einmal)."""
        r0 = self._start_mit_etappen(0.0)
        r45 = self._start_mit_etappen(45.0)
        bedarf = r45.regel_dict["hours_needed"] - r0.regel_dict["hours_needed"]
        assert abs(bedarf - 0.75) < 0.01, (
            f"Bedarf waechst um {bedarf} h statt 0.75 h (Doppelzaehlung?)")

    def test_negativer_puffer_entspricht_zu_spaet(self):
        """Anzeige = Entscheidung: knapper Puffer => ZU SPAET."""
        from json_config import CalcEtappeConfig
        cfg = CalculatedStartConfig(
            aktiv=True, solltemperatur_c=42.0, target_uhr=17, tmax_c=48.0,
            etappen=[CalcEtappeConfig(
                name="Abend", ziel_uhr=12.0, solltemperatur_c=42.0,
                temperaturfuehler="unten", puffer_h=0.5)],
        )
        r_ohne = evaluate_calculated_start(
            calc_cfg=cfg,
            temp_dict={"unten": 30.0, "mittig": 35.0, "oben": 40.0},
            now_hour=10, now_minute=0,
            nachtsperre_start=19, nachtsperre_ende=8,
            forecast_wh_qm=2000.0,
            learned_heating_rate_unten=3.0,
            learned_heating_rate_gesamt=2.0,
            learned_target_hour=None,
            name_override="CalcStart-Abend", target_uhr_override=12,
            etappen_filter=["abend"],
            feedin_watt=0.0, soc=50.0, fc_ratio=1.0,
            surplus_profile=None,
            pv_acpower=0.0, battery_power=0.0, solar_stale=False,
            start_korrektur_min=0.0,
        )
        r = evaluate_calculated_start(
            calc_cfg=cfg,
            temp_dict={"unten": 30.0, "mittig": 35.0, "oben": 40.0},
            now_hour=10, now_minute=0,
            nachtsperre_start=19, nachtsperre_ende=8,
            forecast_wh_qm=2000.0,
            learned_heating_rate_unten=3.0,
            learned_heating_rate_gesamt=2.0,
            learned_target_hour=None,
            name_override="CalcStart-Abend", target_uhr_override=12,
            etappen_filter=["abend"],
            feedin_watt=0.0, soc=50.0, fc_ratio=1.0,
            surplus_profile=None,
            pv_acpower=0.0, battery_power=0.0, solar_stale=False,
            start_korrektur_min=45.0,
        )
        etappe = r.regel_dict["etappen"][0]
        etappe_ohne = r_ohne.regel_dict["etappen"][0]
        # Anzeige und Entscheidung dieselbe Rechnung: Ohne Korrektur
        # laege der Puffer noch bei -0.25 h... mit +45 min Korrektur
        # waere er -1.0 h - in beiden Faellen ist die Zeit abgelaufen,
        # aber die ANZEIGE (puffer_h) zeigt jetzt denselben Wert wie
        # die Entscheidung beruecksichtigt, statt 0.75 h zu optimistisch.
        assert etappe_ohne["puffer_h"] == pytest.approx(-0.25, abs=0.01), etappe_ohne
        assert etappe["puffer_h"] == pytest.approx(-1.0, abs=0.01), etappe
        assert abs((etappe_ohne["puffer_h"] - etappe["puffer_h"]) - 0.75) < 0.01
        assert "ZU SPAET" in r.grund, r.grund


class TestKorrekturAlterung:
    """Nr. 8: Reset auch lesend + Age-Decay im Getter."""

    def test_reset_lesend_nach_saisonwechsel(self, tmp_path):
        eng = _engine(tmp_path)
        eng.data.start_korrektur = {
            "werk": {"Mittag": 20.0, "Abend": 20.0},
            "we": {"Mittag": 10.0, "Abend": 10.0},
        }
        eng.data.start_korrektur_last = "2026-09-15T18:00:00"
        eng.data.start_korrektur_season = "transition"
        # Mit explizitem now (Dezember) loest der Getter den Saison-Reset aus.
        from datetime import datetime as _dt
        wert = eng.get_start_korrektur_min(0, "Abend", now=_dt(2026, 12, 7, 10, 0))
        assert wert == pytest.approx(0.0)
        assert eng.data.start_korrektur["werk"]["Abend"] == 0.0

    def test_age_decay_zerfaellt(self, tmp_path):
        eng = _engine(tmp_path)
        eng.data.start_korrektur = {
            "werk": {"Mittag": 0.0, "Abend": 40.0},
            "we": {"Mittag": 0.0, "Abend": 0.0},
        }
        # Letzter Zyklus + Saison passend zum Messzeitpunkt (kein Reset),
        # Alter 30 Tage -> Halbwertszeit: 40 -> 20.
        eng.data.start_korrektur_last = "2026-11-07T18:00:00"
        eng.data.start_korrektur_season = "winter"
        from datetime import datetime as _dt
        wert = eng.get_start_korrektur_min(
            0, "Abend", now=_dt(2026, 12, 7, 18, 0))
        assert wert == pytest.approx(20.0, abs=1.0), wert


class TestSchemaMigration:
    """Schema-Migration der Start-Korrektur (Lücke 2) - jetzt Etappen-Form."""

    def test_alte_zaehler_form_wird_verworfen(self):
        from learning_engine import _sanitisiere_start_korrektur
        alt = {"werk": {"verfehlt": 3, "zu_frueh": 1},
               "we": {"verfehlt": 0, "zu_frueh": 2}}
        assert _sanitisiere_start_korrektur(alt) == {
            "werk": {"Mittag": 0.0, "Abend": 0.0},
            "we": {"Mittag": 0.0, "Abend": 0.0}}

    def test_alte_float_form_auf_beide_etappen(self):
        from learning_engine import _sanitisiere_start_korrektur
        # Alte Float-Form -> auf beide Etappen verteilen.
        alt = {"werk": 12.5, "we": -3.0}
        assert _sanitisiere_start_korrektur(alt) == {
            "werk": {"Mittag": 12.5, "Abend": 12.5},
            "we": {"Mittag": -3.0, "Abend": -3.0}}

    def test_neue_etappen_form_bleibt(self):
        from learning_engine import _sanitisiere_start_korrektur
        neu = {"werk": {"Mittag": 5.0, "Abend": 9.0},
               "we": {"Mittag": 1.0, "Abend": 2.0}}
        assert _sanitisiere_start_korrektur(neu) == neu

    def test_malformed_und_kein_dict(self):
        from learning_engine import _sanitisiere_start_korrektur
        leer = {"werk": {"Mittag": 0.0, "Abend": 0.0},
                "we": {"Mittag": 0.0, "Abend": 0.0}}
        assert _sanitisiere_start_korrektur({"werk": "abc"}) == leer
        assert _sanitisiere_start_korrektur(None) == leer
        assert _sanitisiere_start_korrektur([1, 2, 3]) == leer

    def test_klemmung_auf_120(self):
        from learning_engine import _sanitisiere_start_korrektur
        assert _sanitisiere_start_korrektur({"werk": 999.0, "we": -999.0}) == {
            "werk": {"Mittag": 120.0, "Abend": 120.0},
            "we": {"Mittag": -120.0, "Abend": -120.0}}

    def test_laden_einer_alten_datei(self, tmp_path):
        """Eine persistierte Datei mit alter Form lädt als 0.0 (kein Absturz)."""
        import json
        pfad = tmp_path / "lern.json"
        pfad.write_text(json.dumps({
            "cycles": [], "usage_events": [],
            "heat_rates": {"winter": {"avg": 3.0, "count": 0}},
            "learned_target_hour": 17.0, "target_hour_samples": 0,
            "start_korrektur": {"werk": {"verfehlt": 5, "zu_frueh": 0},
                                "we": {"verfehlt": 0, "zu_frueh": 0}},
        }), encoding="utf-8")
        eng = LearningEngine(data_path=str(pfad))
        assert eng.get_start_korrektur_min(0, "Mittag") == pytest.approx(0.0)
        assert eng.get_start_korrektur_min(0, "Abend") == pytest.approx(0.0)


class TestRandfaelle:
    """Randfaelle der EWMA-Logik (Lücke 4)."""

    def test_rate_ungueltig_keine_aenderung(self, tmp_path, monkeypatch):
        eng = _engine(tmp_path)
        # Rate 0 (z. B. Faelschung) -> kein Vorschlag, keine Aenderung.
        monkeypatch.setattr(
            eng, "get_learned_heating_rate", lambda *a, **k: 0.0)
        _lauf(eng, _WERKTAG, (35.0, 37.0, 40.0))
        assert eng.get_start_korrektur_min(3) == pytest.approx(0.0)

    def test_none_sensor_keine_wertung(self, tmp_path):
        eng = _engine(tmp_path)
        # Ein Fuehler fehlt am Zyklus-Ende -> keine Aussage moeglich.
        tup = {"unten": 35.0, "mittig": None, "oben": 40.0}
        eng.update(_WERKTAG, tup, True, calcstart_soll_c=42.0,
                   lauf_start_regel="CalcStart-Abend")
        eng.update(_WERKTAG + timedelta(minutes=60), tup, False,
                   calcstart_soll_c=42.0)
        assert eng.get_start_korrektur_min(3) == pytest.approx(0.0)

    def test_zapfschutz_grenze_genau_90_min(self, tmp_path):
        eng = _engine(tmp_path)
        # Ereignis liegt 1 min nach dem Basis-Sample: Basis -91 -> Ereignis -90
        # = genau die Fenster-Grenze -> innerhalb -> Schutz.
        _zapfe(eng, _WERKTAG - timedelta(minutes=91), 43.0, 27.0)
        _lauf(eng, _WERKTAG, (35.0, 37.0, 40.0))
        assert eng.get_start_korrektur_min(3) == pytest.approx(0.0)

    def test_zapfschutz_91_min_ausserhalb(self, tmp_path):
        eng = _engine(tmp_path)
        # Basis -92 -> Ereignis -91 min, ausserhalb des 90-min-Fensters ->
        # Wertung erfolgt (4,0 min).
        _zapfe(eng, _WERKTAG - timedelta(minutes=92), 43.0, 27.0)
        _lauf(eng, _WERKTAG, (35.0, 37.0, 40.0))
        assert eng.get_start_korrektur_min(3) == pytest.approx(4.0)

    def test_sehr_grosses_defizit_geklemmt(self, tmp_path):
        eng = _engine(tmp_path)
        # Extrem kalt (5/10/15) -> Riesen-Defizit, aber auf max_step (20) geklemmt.
        _lauf(eng, _WERKTAG, (5.0, 10.0, 15.0))
        # Wie ein moderater Fehlstart: 1 Schritt = 4,0 min (nicht 720 min).
        assert eng.get_start_korrektur_min(3) == pytest.approx(4.0)

    def test_alpha_eins_springt_sofort(self, tmp_path):
        eng = _engine(tmp_path)
        eng.data.config.start_korrektur_ewma_alpha = 1.0
        _lauf(eng, _WERKTAG, (35.0, 37.0, 40.0))
        # alpha=1 -> EWMA uebernimmt die Beobachtung sofort (20 min).
        assert eng.get_start_korrektur_min(3) == pytest.approx(20.0)

    def test_max_step_veraendert_den_sprung(self, tmp_path):
        eng = _engine(tmp_path)
        eng.data.config.start_korrektur_ewma_alpha = 1.0
        eng.data.config.start_korrektur_max_step_min = 10.0
        _lauf(eng, _WERKTAG, (35.0, 37.0, 40.0))
        # alpha=1, max_step=10 -> Beobachtung auf 10 min begrenzt.
        assert eng.get_start_korrektur_min(3) == pytest.approx(10.0)


class TestIntegrationDetermine:
    """Lücke 1: voller Pfad pcl_pv -> update -> bewerte_alle_regeln -> CalcStart."""

    @pytest.mark.asyncio
    async def test_verfehlung_ueber_den_echten_pfad(self, tmp_path):
        import pytz
        from unittest.mock import patch
        from types import SimpleNamespace
        import priority_control_logic as pcl
        from json_config import WPSteuerungConfig

        eng = _engine(tmp_path)
        cfg = WPSteuerungConfig()
        # Montag 12.10.2026, 10:00 (vor Zielzeit 17:00, damit CalcStart rechnet).
        jetzt = [pytz.timezone("Europe/Berlin").localize(
            datetime(2026, 10, 12, 10, 0))]

        def _state():
            return SimpleNamespace(
                local_tz=pytz.timezone("Europe/Berlin"),
                sensors=SimpleNamespace(
                    t_oben=40.0, t_mittig=37.0, t_unten=35.0,
                    t_verd=15.0, t_boiler=40.0),
                solar=SimpleNamespace(
                    feedinpower=0.0, forecast_tomorrow=None,
                    forecast_today=None, forecast_hourly_wm2=None,
                    acpower=None, pv_erzeugung=None, soc=None,
                    hausverbrauch=None),
                control=SimpleNamespace(
                    kompressor_ein=False, alle_ergebnisse=[],
                    schichtung_oben_start=None, schichtung_oben_max=None,
                    _lauf_start_regel=None),
                priority_config=cfg,
                bademodus_aktiv=False, urlaubsmodus_aktiv=False,
                legionellen_planned_date=None, legionellen_planned_tag=None,
                legionellen_last_done=None, legionellen_started_at=None,
                legionellen_aktiv=False,
            )

        state = _state()
        with patch("priority_control_logic._now_for_state",
                   side_effect=lambda s: jetzt[0]):
            # 5 Fehlstarts: je EIN- (Zyklus-Start) und AUS-Sample (Finalisierung).
            for _ in range(5):
                state.control.kompressor_ein = True
                state.control._lauf_start_regel = "CalcStart-Abend"
                await pcl.determine_mode_and_setpoints(
                    state, 35.0, 40.0, learning_engine=eng)
                jetzt[0] = jetzt[0] + timedelta(minutes=60)
                state.control.kompressor_ein = False
                await pcl.determine_mode_and_setpoints(
                    state, 35.0, 40.0, learning_engine=eng)
                jetzt[0] = jetzt[0] + timedelta(days=1)

            # Ein weiterer Lauf liest die gelernte Korrektur aus und reicht sie
            # an die CalcStart-Regel weiter. Datum auf Montag zuruecksetzen, damit
            # der Werktags-Wert ("werk") gelesen wird und nicht das Wochenende.
            jetzt[0] = pytz.timezone("Europe/Berlin").localize(
                datetime(2026, 10, 12, 10, 0))
            ergebnis = await pcl.determine_mode_and_setpoints(
                state, 35.0, 40.0, learning_engine=eng)

        # Engine-seitig > 0 (Montag = Werktag).
        assert eng.get_start_korrektur_min(0) > 0.0
        # Und die CalcStart-Regel hat die Korrektur im Regel-Dict.
        calc = next(
            (e for e in ergebnis["alle_ergebnisse"]
             if e.name == "CalcStart-Abend"), None)
        assert calc is not None, "CalcStart-Abend fehlt im Ergebnis"
        assert (calc.regel_dict or {}).get("start_korrektur_min", 0.0) > 0.0, (
            f"Korrektur erreicht CalcStart nicht: {calc.regel_dict}")


class TestMehrereZyklenProTag:
    """Mehrere CalcStart-Zyklen am SELBEN Tag zaehlen einzeln (EWMA pro Zyklus)."""

    @staticmethod
    def _montag(stunde):
        # 12.10.2026 = Montag (Werktag).
        return datetime(2026, 10, 12, stunde, 0)

    def test_drei_zyklen_ein_tag(self, tmp_path):
        eng = _engine(tmp_path)
        # Drei Fehlstarts am selben Montag (06/10/14 Uhr) -> drei EWMA-Schritte.
        _lauf(eng, self._montag(6), (35.0, 37.0, 40.0))
        assert eng.get_start_korrektur_min(0) == pytest.approx(4.0)   # 1. Zyklus
        _lauf(eng, self._montag(10), (35.0, 37.0, 40.0))
        assert eng.get_start_korrektur_min(0) == pytest.approx(7.2)   # 2. Zyklus
        _lauf(eng, self._montag(14), (35.0, 37.0, 40.0))
        assert eng.get_start_korrektur_min(0) == pytest.approx(9.76, abs=0.05)  # 3

    def test_mehrere_zyklen_und_tage_gleich(self, tmp_path):
        """3 Zyklen/Tag an 2 Tagen = 6 EWMA-Schritte (identisch zu 6 Einzelfaellen)."""
        eng = _engine(tmp_path)
        # 2 Tage (Mo + Di) je 3 Zyklen.
        for tag_base in (self._montag(0), datetime(2026, 10, 13, 0, 0)):
            for stunde in (6, 10, 14):
                _lauf(eng, tag_base.replace(hour=stunde), (35.0, 37.0, 40.0))
        # 6 Schritte EWMA: 20*(1-0,8^6) = 14,757 min.
        assert eng.get_start_korrektur_min(0) == pytest.approx(14.76, abs=0.1)

    def test_mehrere_zu_frueh_zyklen_ein_tag(self, tmp_path):
        eng = _engine(tmp_path)
        # Drei "zu frueh"-Zyklen am selben Tag -> negativ, jeder Schritt zaehlt.
        _lauf(eng, self._montag(6), (47.0, 47.5, 48.0))
        assert eng.get_start_korrektur_min(0) == pytest.approx(-4.0)
        _lauf(eng, self._montag(10), (47.0, 47.5, 48.0))
        _lauf(eng, self._montag(14), (47.0, 47.5, 48.0))
        assert eng.get_start_korrektur_min(0) == pytest.approx(-9.76, abs=0.05)

    def test_wechsel_zu_frueh_und_verfehlt_ein_tag(self, tmp_path):
        """Ein Tag kann beide Richtungen mischen - der letzte Zyklus gibt den Ausschlag."""
        eng = _engine(tmp_path)
        _lauf(eng, self._montag(6), (47.0, 47.5, 48.0))   # zu frueh -> -4,0
        _lauf(eng, self._montag(10), (35.0, 37.0, 40.0))  # Verfehlung -> -3,2+4
        # -4,0*0,8 + 20*0,2 = -3,2 + 4,0 = 0,8 min.
        assert eng.get_start_korrektur_min(0) == pytest.approx(0.8)


class TestVorhaltungBug:
    """#1: Der Soll-Vergleich nutzt Soll INKL. Vorhaltung (kein Fehlalarm)."""

    def test_erreichtes_vorhaltungsziel_ist_kein_zu_frueh(self, tmp_path):
        eng = _engine(tmp_path)
        # Effektives Soll 46 (42 + 4 Vorhaltung). Lauf endet bei 47 -> im Band.
        _lauf(eng, _WERKTAG, (47.0, 47.5, 48.0), soll=46.0)
        assert eng.get_start_korrektur_min(0, "Abend") == pytest.approx(0.0)

    def test_ohne_vorhaltung_waere_es_zu_frueh(self, tmp_path):
        eng = _engine(tmp_path)
        # Gegenprobe: Soll 42, Lauf endet bei 47 -> "zu frueh" (negativ).
        _lauf(eng, _WERKTAG, (47.0, 47.5, 48.0), soll=42.0)
        assert eng.get_start_korrektur_min(0, "Abend") < 0.0


class TestReset:
    """#2: Reset nach Inaktivitaet / Saisonwechsel."""

    def test_reset_nach_inaktivitaet(self, tmp_path):
        eng = _engine(tmp_path)
        eng.data.config.start_korrektur_reset_tage = 30
        # 5 Fehlstarts im Oktober -> Wert ~13,45.
        for tag in _nacheinander(_WERKTAG, 5, wochenende=False):
            _lauf(eng, tag, (35.0, 37.0, 40.0))
        assert eng.get_start_korrektur_min(0, "Abend") > 10.0
        # Ein Lauf 40 Tage spaeter -> Reset, dann nur der neue Schritt (4,0).
        _lauf(eng, _WERKTAG + timedelta(days=40), (35.0, 37.0, 40.0))
        assert eng.get_start_korrektur_min(0, "Abend") == pytest.approx(4.0)

    def test_reset_bei_saisonwechsel(self, tmp_path):
        eng = _engine(tmp_path)
        # 5 Fehlstarts im Oktober (Uebergang).
        for tag in _nacheinander(_WERKTAG, 5, wochenende=False):
            _lauf(eng, tag, (35.0, 37.0, 40.0))
        assert eng.get_start_korrektur_min(0, "Abend") > 10.0
        # Ein Lauf im Dezember (Winter) -> Saisonwechsel -> Reset -> 4,0.
        dez = datetime(2026, 12, 15, 18, 0)  # Dienstag
        _lauf(eng, dez, (35.0, 37.0, 40.0))
        assert eng.get_start_korrektur_min(1, "Abend") == pytest.approx(4.0)


class TestEtappen:
    """#3: Mittag und Abend lernen getrennt."""

    @staticmethod
    def _lauf_mittag(eng, start, end_temps, soll=42.0):
        tup = {"unten": end_temps[0], "mittig": end_temps[1], "oben": end_temps[2]}
        eng.update(start, tup, True, calcstart_soll_c=soll,
                   lauf_start_regel="CalcStart-Mittag")
        eng.update(start + timedelta(minutes=60), tup, False, calcstart_soll_c=soll)

    def test_abend_lernt_nur_abend(self, tmp_path):
        eng = _engine(tmp_path)
        _lauf(eng, _WERKTAG, (35.0, 37.0, 40.0))  # CalcStart-Abend
        assert eng.get_start_korrektur_min(0, "Abend") > 0.0
        assert eng.get_start_korrektur_min(0, "Mittag") == pytest.approx(0.0)

    def test_mittag_lernt_nur_mittag(self, tmp_path):
        eng = _engine(tmp_path)
        self._lauf_mittag(eng, _WERKTAG, (35.0, 37.0, 40.0))
        assert eng.get_start_korrektur_min(0, "Mittag") > 0.0
        assert eng.get_start_korrektur_min(0, "Abend") == pytest.approx(0.0)


class TestEtappenNutzvolumen:
    """Review 14.12.2026: Konfigurierte Etappen enden am NUTZVOLUMEN
    (Abend 120 l ab 40 C), nicht an "alle drei Fuehler >= Soll". Der alte
    Vergleich min(alle drei) >= Soll wertete jeden planmaessig beendeten Lauf
    als Ziel-Verfehlung (unten ist am Etappenende regulaer kuehler als 41 C)
    und trieb die Korrektur bis an den +45-min-Anschlag ("+43min" im Log)."""

    _ZIEL = {"nutzvolumen_l": 120.0, "fuehler": "unten",
             "volumen_l": 300.0, "nutztemp_c": 40.0}

    @staticmethod
    def _lauf(eng, start, end_temps, soll, regel, ziel):
        tup = {"unten": end_temps[0], "mittig": end_temps[1], "oben": end_temps[2]}
        eng.update(start, {"unten": 30.0, "mittig": 30.0, "oben": 40.0}, True,
                   calcstart_soll_c=soll, lauf_start_regel=regel,
                   calcstart_ziel=ziel)
        eng.update(start + timedelta(minutes=90), tup, False,
                   calcstart_soll_c=soll, calcstart_ziel=ziel)

    def test_gedecktes_nutzvolumen_ist_planmaessig(self, tmp_path):
        eng = _engine(tmp_path)
        # Ziel gedeckt (120 l ab 40 C), unten 37,5 C < Soll 42 C.
        for tag in _nacheinander(_WERKTAG, 5, wochenende=False):
            self._lauf(eng, tag, (37.5, 38.0, 48.0), 42.0, "CalcStart-Abend",
                       self._ZIEL)
        assert eng.get_start_korrektur_min(3, "Abend") == pytest.approx(0.0)

    def test_verfehltes_nutzvolumen_zaehlt_noch(self, tmp_path):
        eng = _engine(tmp_path)
        # Nur ~30 l (unten 30 / mittig 32 / oben 36): Volumen verfehlt.
        for tag in _nacheinander(_WERKTAG, 3, wochenende=False):
            self._lauf(eng, tag, (30.0, 32.0, 36.0), 42.0, "CalcStart-Abend",
                       self._ZIEL)
        assert eng.get_start_korrektur_min(3, "Abend") > 0.0

    def test_ohne_etappenziel_gilt_die_alte_messung(self, tmp_path):
        """Alte Aufrufer (ohne calcstart_ziel) verhalten sich unveraendert."""
        eng = _engine(tmp_path)
        for tag in _nacheinander(_WERKTAG, 3, wochenende=False):
            self._lauf(eng, tag, (37.5, 38.0, 48.0), 42.0, "CalcStart-Abend",
                       None)
        assert eng.get_start_korrektur_min(3, "Abend") > 0.0


class TestConfigValidatoren:
    """#4: LearningConfig__post_init__ klemmt Fehlkonfiguration."""

    def test_alpha_ueber_1_wird_geklemmt(self):
        from learning_engine import LearningConfig
        assert LearningConfig(start_korrektur_ewma_alpha=5.0).start_korrektur_ewma_alpha == 1.0
        assert LearningConfig(start_korrektur_ewma_alpha=-2.0).start_korrektur_ewma_alpha == 0.0

    def test_max_step_ueber_max_min_wird_geklemmt(self):
        from learning_engine import LearningConfig
        c = LearningConfig(start_korrektur_max_min=30.0,
                           start_korrektur_max_step_min=999.0)
        assert c.start_korrektur_max_step_min == 30.0

    def test_negative_werte_werden_genullt(self):
        from learning_engine import LearningConfig
        c = LearningConfig(start_korrektur_toleranz_k=-5.0,
                           start_korrektur_overshoot_k=-1.0,
                           start_korrektur_reset_tage=-10)
        assert c.start_korrektur_toleranz_k == 0.0
        assert c.start_korrektur_overshoot_k == 0.0
        assert c.start_korrektur_reset_tage == 0


class TestNachZielzeit:
    """#5: Auch nach der Zielzeit gibt es ein Regel-Dict."""

    def test_nach_zielzeit_hat_regel_dict(self):
        cfg = CalculatedStartConfig()
        r = evaluate_calculated_start(
            calc_cfg=cfg,
            temp_dict={"unten": 40.0, "mittig": 40.0, "oben": 46.0},
            now_hour=18, now_minute=0,
            learned_target_hour=17.0,
            feedin_watt=4000.0, pv_acpower=5000.0, forecast_wh_qm=2000.0,
            start_korrektur_min=12.0,
        )
        assert r.regel_dict is not None, "Nach Zielzeit liefert kein Regel-Dict"
        assert r.regel_dict.get("nach_zielzeit") is True
        assert r.regel_dict.get("start_korrektur_min") == pytest.approx(12.0)


class TestMittagNetzFallback:
    """CalcStart-Mittag (Fühler mitte) darf wie Abend aus dem Netz heizen."""

    @staticmethod
    def _cfg(netz=True):
        return CalculatedStartConfig(
            aktiv=True, prioritaet=82, solltemperatur_c=42.0, target_uhr=17,
            tmax_c=48.0, netz_fallback_erlaubt=netz, netz_fallback_ab_uhr=0,
            etappen=[CalcEtappeConfig(name="Mittag", ziel_uhr=12.0,
                                      solltemperatur_c=40.0,
                                      temperaturfuehler="mitte", puffer_h=0.5)],
        )

    @staticmethod
    def _ruf(netz, feedin, soc, pv_acpower):
        return evaluate_calculated_start(
            CalculatedStartConfig(
                aktiv=True, prioritaet=82, solltemperatur_c=42.0, target_uhr=18,
                tmax_c=48.0, netz_fallback_erlaubt=netz, netz_fallback_ab_uhr=0,
                etappen=[CalcEtappeConfig(name="Mittag", ziel_uhr=12.0,
                                          solltemperatur_c=40.0,
                                          temperaturfuehler="mitte", puffer_h=0.5)],
            ),
            {"unten": 40.0, "mittig": 38.0, "oben": 45.0},
            11, 0,  # 11:00 -> Restpuffer 0,5 h <= 0,5 h -> SPAETEST-START
            learned_heating_rate_unten=3.0, learned_heating_rate_gesamt=2.0,
            learned_target_hour=18.0,
            name_override="CalcStart-Mittag", target_uhr_override=12,
            etappen_filter=["mittag"],
            feedin_watt=feedin, soc=soc, pv_acpower=pv_acpower,
            battery_power=0.0, fc_ratio=1.0, surplus_profile=None,
        )

    def test_mittag_ohne_pv_heizt_aus_netz(self):
        erg = self._ruf(netz=True, feedin=0.0, soc=10.0, pv_acpower=0.0)
        assert erg.einschalten is True, erg.grund
        assert "SPAETEST-START" in erg.grund, erg.grund

    def test_mittag_ohne_netzfallback_wartet(self):
        # Gegenprobe: ohne Netz-Fallback wird auf PV/Batterie gewartet.
        erg = self._ruf(netz=False, feedin=0.0, soc=10.0, pv_acpower=0.0)
        assert erg.einschalten is not True, erg.grund

    def test_mittag_mit_pv_heizt_aus_pv(self):
        erg = self._ruf(netz=True, feedin=4000.0, soc=95.0, pv_acpower=5000.0)
        assert erg.einschalten is True, erg.grund
        assert "PV" in erg.grund, erg.grund


class TestCalcStartAntizipationAusnahme:
    """Manifest-Optimum: CalcStart (Abendkomfort) ist von der Start-Antizipation ausgenommen."""

    def test_deployment_config_nimmt_calcstart_aus(self):
        import json
        import os
        pfad = os.path.join(os.path.dirname(__file__), "..", "wp_steuerung_parameter.json")
        with open(pfad, encoding="utf-8") as f:
            daten = json.load(f)
        ausnahme = daten["sicherheit"].get("start_vorhersage_ausnahme_regeln", [])
        assert "CalcStart-Abend" in ausnahme, (
            "CalcStart-Abend (Abend-Garantie) muss von der Start-Antizipation ausgenommen sein")
        assert "CalcStart-Mittag" in ausnahme, (
            "CalcStart-Mittag muss von der Start-Antizipation ausgenommen sein")


if __name__ == "__main__":
    import pytest
    pytest.main([__file__, "-v"])