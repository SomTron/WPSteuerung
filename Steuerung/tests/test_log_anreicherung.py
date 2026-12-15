# -*- coding: utf-8 -*-
"""Tests fuer die umgesetzten Log-Empfehlungen (Teil 1/2).

Abgedeckt: Kompakt-Log, Zyklus-ID/Reason-Kodierung, BOILERMAX-Kontext, Kontext
in der Status-Zeile, Sensor-Degradation.
"""
import logging
import sys
import os
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytz
import pytest

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import priority_control_logic as pcl  # noqa: E402
from priority_control import RegelErgebnis  # noqa: E402

TZ = pytz.timezone("Europe/Berlin")


# ---------------- 1) Kompakt-Log ---------------- #
class TestKompaktLog:
    def _state(self):
        return SimpleNamespace(local_tz=TZ)

    def test_verdikt_aenderung_loggt(self):
        state = self._state()
        erg = [RegelErgebnis(name="Einspeisung", prioritaet=85,
                             aktiv=True, einschalten=True, grund="")]
        assert pcl._soll_priority_loggen(state, erg) is True

    def test_gleiches_verdikt_loggt_nicht_erneut_innerhalb_60min(self):
        state = self._state()
        erg = [RegelErgebnis(name="Einspeisung", prioritaet=85,
                             aktiv=True, einschalten=True, grund="")]
        assert pcl._soll_priority_loggen(state, erg) is True
        assert pcl._soll_priority_loggen(state, erg) is False

    def test_verdikt_wechsel_in_aus_loggt_wieder(self):
        state = self._state()
        ein = [RegelErgebnis(name="Einspeisung", prioritaet=85,
                             aktiv=True, einschalten=True, grund="")]
        aus = [RegelErgebnis(name="Einspeisung", prioritaet=85,
                             aktiv=True, einschalten=False, grund="")]
        assert pcl._soll_priority_loggen(state, ein) is True
        assert pcl._soll_priority_loggen(state, ein) is False
        assert pcl._soll_priority_loggen(state, aus) is True

    def test_nach_60min_snapshot_auch_ohne_aenderung(self):
        state = self._state()
        state._last_priority_log = datetime.now(TZ) - timedelta(minutes=70)
        erg = [RegelErgebnis(name="Einspeisung", prioritaet=85,
                             aktiv=True, einschalten=True, grund="")]
        assert pcl._soll_priority_loggen(state, erg) is True


# ---------------- 2) Zyklus-ID / Reason-Kodierung ---------------- #
def baue_off_state(lauf_minuten=30):
    return SimpleNamespace(
        local_tz=TZ,
        priority_config=SimpleNamespace(
            sicherheit=SimpleNamespace(ueberhitzung_c=58.0)),
        control=SimpleNamespace(
            kompressor_ein=True, blocking_reason=None,
            _soll_einschalten=False, zyklus_id=42),
        stats=SimpleNamespace(
            last_compressor_on_time=datetime.now(TZ) - timedelta(minutes=lauf_minuten)),
    )


@pytest.mark.asyncio
async def test_abschaltmeldung_enthaelt_zyklus_id_und_reason(caplog):
    state = baue_off_state()
    with caplog.at_level(logging.INFO):
        result = await pcl.handle_compressor_off(
            state=state, session=None, regelfuehler=26.5, ausschaltpunkt=48.0,
            min_laufzeit=timedelta(minutes=15), t_oben=40.0,
            set_kompressor_status_func=AsyncMock(return_value=True),
        )
    assert result is True
    meldungen = [r.message for r in caplog.records]
    assert any("Keine Regel aktiv: Kompressor AUS (cycle=42)" in m for m in meldungen)
    assert any("reason=regel_aus" in m for m in meldungen)


def test_zyklus_id_robust():
    assert pcl._zyklus_id(baue_off_state()) == "42"
    assert pcl._zyklus_id(SimpleNamespace(control=SimpleNamespace())) == "?"


# ---------------- 3) BOILERMAX-Kontext ---------------- #
def test_boiler_max_kontext_format():
    state = SimpleNamespace(
        control=SimpleNamespace(_lauf_start_regel="Einspeisung",
                                active_rule_name=None),
        solar=SimpleNamespace(feedinpower=7563.0, soc=90.0),
        learning_engine=SimpleNamespace(
            data=SimpleNamespace(cycles=[{"rate_unten_c_h": 19.59}])),
    )
    txt = pcl._boiler_max_kontext(state)
    assert "Regel=Einspeisung" in txt
    assert "PV=7563W" in txt
    assert "SOC=90%" in txt
    # Die Lern-Engine verbucht erst nach dem Abschalten; zyklen[-1] ist beim
# Melden also der VORHERIGE Lauf. Das Etikett sagt das seit dem 02.10.2026
# auch so - vorher las es sich, als sei es der gerade beendete Lauf.
    assert "Rate(vorheriger Lauf)=19.6C/h" in txt


def test_boiler_max_kontext_robust_gegen_mocks():
    txt = pcl._boiler_max_kontext(SimpleNamespace(control=SimpleNamespace()))
    assert "Regel=unbekannt" in txt
    assert "PV=n/a" in txt
    assert "SOC=n/a" in txt


# ---------------- 4) Status-Zeile mit Kontext ---------------- #
@pytest.mark.asyncio
async def test_statuszeile_enthaelt_pv_einspeis_soc_alter(monkeypatch, caplog,
                                                           tmp_path):
    import main

    state = SimpleNamespace(
        local_tz=TZ,
        sensors=SimpleNamespace(t_oben=48.0, t_mittig=43.0, t_unten=46.0,
                                t_verd=12.0),
        control=SimpleNamespace(
            kompressor_ein=False,
            aktueller_einschaltpunkt=42.0, aktueller_ausschaltpunkt=48.0,
            blocking_reason=None, active_rule_name="Einspeisung",
            previous_modus="Einspeisung"),
        solar=SimpleNamespace(
            acpower=5000.0, pv_erzeugung=5000.0, feedinpower=4000.0, soc=80.0,
            last_api_call=datetime.now(TZ) - timedelta(seconds=30)),
    )
    monkeypatch.setattr(main, "check_log_throttle", lambda *a, **k: True)
    monkeypatch.setattr(main, "hardware_manager",
                        SimpleNamespace(write_lcd=lambda *a, **k: None))
    monkeypatch.setattr(main, "HEIZUNGSDATEN_CSV", str(tmp_path / "heiz.csv"))
    monkeypatch.setattr(main, "build_heizungsdaten_zeile", lambda s: ["1", "2"])
    monkeypatch.setattr(main, "write_last_state_snapshot", lambda s: None)

    with caplog.at_level(logging.INFO):
        await main.log_system_state(state)

    meldungen = [r.message for r in caplog.records if r.message.startswith("Status:")]
    assert meldungen
    zeile = meldungen[0]
    assert "PV=5000W" in zeile
    assert "Einspeis=4000W" in zeile
    assert "SOC=80%" in zeile
    assert "Alter=30s" in zeile
    assert "Regel: Einspeisung" in zeile


@pytest.mark.asyncio
async def test_statuszeile_markiert_stale_daten(monkeypatch, caplog, tmp_path):
    """Empfehlung 3.5: Bei veralteten Solax-Daten (> 30 min) erscheint 'STALE'."""
    import main

    state = SimpleNamespace(
        local_tz=TZ,
        sensors=SimpleNamespace(t_oben=48.0, t_mittig=43.0, t_unten=46.0,
                                t_verd=12.0),
        control=SimpleNamespace(
            kompressor_ein=False,
            aktueller_einschaltpunkt=42.0, aktueller_ausschaltpunkt=48.0,
            blocking_reason=None, active_rule_name=None,
            previous_modus="Keine Regel aktiv"),
        solar=SimpleNamespace(
            acpower=None, feedinpower=None, soc=None,
            last_api_call=datetime.now(TZ) - timedelta(minutes=45)),
    )
    monkeypatch.setattr(main, "check_log_throttle", lambda *a, **k: True)
    monkeypatch.setattr(main, "hardware_manager",
                        SimpleNamespace(write_lcd=lambda *a, **k: None))
    monkeypatch.setattr(main, "HEIZUNGSDATEN_CSV", str(tmp_path / "heiz.csv"))
    monkeypatch.setattr(main, "build_heizungsdaten_zeile", lambda s: ["1", "2"])
    monkeypatch.setattr(main, "write_last_state_snapshot", lambda s: None)

    with caplog.at_level(logging.INFO):
        await main.log_system_state(state)

    meldungen = [r.message for r in caplog.records if r.message.startswith("Status:")]
    assert meldungen
    assert "STALE" in meldungen[0]
    assert "Alter=2700s" in meldungen[0]


@pytest.mark.asyncio
async def test_statuszeile_warnt_vor_alternden_daten(monkeypatch, caplog, tmp_path):
    """Befund 18.10.2026: "Alter=427s" (7 min) trug keinen Hinweis, obwohl die
    Regelung mit alten Werten entschied. Ab 5 min steht " | Daten altern" -
    die Regeln pausieren weiterhin erst bei der 15-min-Grenze ("STALE")."""
    import main
    from constants import SOLAR_DATA_ALTER_WARNUNG_MIN

    assert 0 < SOLAR_DATA_ALTER_WARNUNG_MIN < 15

    state = SimpleNamespace(
        local_tz=TZ,
        sensors=SimpleNamespace(t_oben=48.0, t_mittig=43.0, t_unten=46.0,
                                t_verd=12.0),
        control=SimpleNamespace(
            kompressor_ein=False,
            aktueller_einschaltpunkt=42.0, aktueller_ausschaltpunkt=48.0,
            blocking_reason=None, active_rule_name=None,
            previous_modus="Keine Regel aktiv"),
        solar=SimpleNamespace(
            acpower=None, feedinpower=None, soc=None,
            last_api_call=datetime.now(TZ) - timedelta(
                minutes=SOLAR_DATA_ALTER_WARNUNG_MIN + 2)),
    )
    monkeypatch.setattr(main, "check_log_throttle", lambda *a, **k: True)
    monkeypatch.setattr(main, "hardware_manager",
                        SimpleNamespace(write_lcd=lambda *a, **k: None))
    monkeypatch.setattr(main, "HEIZUNGSDATEN_CSV", str(tmp_path / "heiz.csv"))
    monkeypatch.setattr(main, "build_heizungsdaten_zeile", lambda s: ["1", "2"])
    monkeypatch.setattr(main, "write_last_state_snapshot", lambda s: None)

    with caplog.at_level(logging.INFO):
        await main.log_system_state(state)

    meldungen = [r.message for r in caplog.records if r.message.startswith("Status:")]
    assert meldungen
    assert "Daten altern" in meldungen[0]
    assert "STALE" not in meldungen[0], (
        "Pausengrenze (15 min) darf hier noch nicht greifen"
    )


# ---------------- 6) Versionsmarker (GitHub-Rev) ---------------- #
def test_git_revision_liefert_string():
    """Start-Up-Log nimmt die aktuelle GitHub-Revision (Robust-Fallback)."""
    import main
    rev = main._git_revision()
    assert isinstance(rev, str) and len(rev) > 0
    # Lokales Repo hat einen kurzen Hash -> Format 'a1b2c3d [branch] Betreff'
    if rev != "unbekannt":
        import re as _re
        assert _re.match(r"^[0-9a-f]{7,}", rev)


# ---------------- 5) Sensor-Degradation ---------------- #
def test_sensor_degradation_warnt_auf_logarithmischen_schwellen(caplog):
    from sensors import SensorManager

    sm = SensorManager()
    with caplog.at_level(logging.WARNING):
        for _ in range(5):
            sm._track_sensor_error("28-abc")
    warns = [r.message for r in caplog.records if "Sensor-Degradation" in r.message]
    # Warn-Schwellen bei 1, 2, 4 (Zweierpotenzen)
    assert len(warns) == 3
    assert "28-abc" in warns[0]


# ------- 7) Batterie-Richtung, Hausverbrauch, Quelle, Laufzeit (15.12.2026) ---
async def _hole_status_und_sensorzeilen(state, monkeypatch, caplog, tmp_path):
    import main

    caplog.clear()
    monkeypatch.setattr(main, "check_log_throttle", lambda *a, **k: True)
    monkeypatch.setattr(main, "hardware_manager",
                        SimpleNamespace(write_lcd=lambda *a, **k: None))
    monkeypatch.setattr(main, "HEIZUNGSDATEN_CSV", str(tmp_path / "heiz.csv"))
    monkeypatch.setattr(main, "build_heizungsdaten_zeile", lambda s: ["1", "2"])
    monkeypatch.setattr(main, "write_last_state_snapshot", lambda s: None)
    with caplog.at_level(logging.INFO):
        await main.log_system_state(state)
    status = [r.message for r in caplog.records if r.message.startswith("Status:")]
    sensoren = [r.message for r in caplog.records if r.message.startswith("Sensoren:")]
    return (status[0] if status else ""), (sensoren[0] if sensoren else "")


def _state_fuer_energiezeile(batpower=None, hausverbrauch=None, quelle=None,
                             kompressor_ein=False, laufzeit=None):
    return SimpleNamespace(
        local_tz=TZ,
        sensors=SimpleNamespace(t_oben=48.0, t_mittig=43.0, t_unten=46.0,
                                t_verd=12.0),
        control=SimpleNamespace(
            kompressor_ein=kompressor_ein,
            aktueller_einschaltpunkt=42.0, aktueller_ausschaltpunkt=48.0,
            blocking_reason=None, active_rule_name="Einspeisung",
            previous_modus="Einspeisung",
            source_current=quelle),
        solar=SimpleNamespace(
            acpower=500.0, pv_erzeugung=1875.0, feedinpower=0.0, soc=16.0,
            batpower=batpower, hausverbrauch=hausverbrauch,
            last_api_call=datetime.now(TZ) - timedelta(seconds=20)),
        stats=SimpleNamespace(current_runtime=laufzeit or timedelta()),
    )


@pytest.mark.asyncio
async def test_statuszeile_zeigt_batterie_laedt(monkeypatch, caplog, tmp_path):
    """Nutzerwunsch 15.12.2026: Batterie-Richtung, Hausverbrauch und Quelle
    stehen in der Status-Zeile - die Energiebilanz ist damit lesbar."""
    state = _state_fuer_energiezeile(batpower=312.0, hausverbrauch=640.0,
                                     quelle="PV")
    zeile, _ = await _hole_status_und_sensorzeilen(state, monkeypatch, caplog,
                                                   tmp_path)
    assert "Batt=+312W laedt" in zeile, zeile
    assert "Haus=640W" in zeile, zeile
    assert "Quelle=PV" in zeile, zeile


@pytest.mark.asyncio
async def test_statuszeile_zeigt_batterie_entlaedt(monkeypatch, caplog, tmp_path):
    state = _state_fuer_energiezeile(batpower=-450.0, hausverbrauch=640.0,
                                     quelle="Batterie")
    zeile, _ = await _hole_status_und_sensorzeilen(state, monkeypatch, caplog,
                                                   tmp_path)
    assert "Batt=-450W entlaedt" in zeile, zeile
    assert "Quelle=Batterie" in zeile, zeile


@pytest.mark.asyncio
async def test_statuszeile_batterie_idle_und_unbekannt(monkeypatch, caplog, tmp_path):
    zeile, _ = await _hole_status_und_sensorzeilen(
        _state_fuer_energiezeile(batpower=0.0), monkeypatch, caplog, tmp_path)
    assert "Batt=0W" in zeile, zeile
    zeile, _ = await _hole_status_und_sensorzeilen(
        _state_fuer_energiezeile(batpower=None), monkeypatch, caplog, tmp_path)
    assert "Batt=n/a" in zeile, zeile


@pytest.mark.asyncio
async def test_statuszeile_laufzeit_nur_bei_ein(monkeypatch, caplog, tmp_path):
    """Die Laufzeit des laufenden Zyklus macht Mindestlaufzeit/Taktschutz
    im Log nachvollziehbar - und fehlt bewusst, wenn der Kompressor aus ist."""
    state = _state_fuer_energiezeile(
        kompressor_ein=True, laufzeit=timedelta(minutes=42, seconds=30))
    zeile, _ = await _hole_status_und_sensorzeilen(state, monkeypatch, caplog,
                                                   tmp_path)
    assert "Laufzeit=42min" in zeile, zeile
    state_aus = _state_fuer_energiezeile(
        kompressor_ein=False, laufzeit=timedelta(minutes=42))
    zeile_aus, _ = await _hole_status_und_sensorzeilen(state_aus, monkeypatch,
                                                       caplog, tmp_path)
    assert "Laufzeit" not in zeile_aus, zeile_aus


@pytest.mark.asyncio
async def test_sensorzeile_n_a_statt_null(monkeypatch, caplog, tmp_path):
    """Review 14.12.2026: Ein fehlender Fuehler stand als '0.0°C' im Log und
    las sich wie eine echte Messung bei 0 Grad."""
    state = _state_fuer_energiezeile()
    state.sensors = SimpleNamespace(t_oben=None, t_mittig=43.0, t_unten=None,
                                    t_verd=12.0)
    _, sen = await _hole_status_und_sensorzeilen(state, monkeypatch, caplog,
                                                 tmp_path)
    assert "Oben=n/a" in sen, sen
    assert "Unten=n/a" in sen, sen
    assert "0.0°C" not in sen, sen
    assert "Mittig=43.0°C" in sen, sen


@pytest.mark.asyncio
async def test_statuszeile_zeigt_pv_fenster_ende(monkeypatch, caplog, tmp_path):
    """Nutzerwunsch 15.12.2026: Innerhalb des Fensters zeigt die Statuszeile,
    bis wann PV als Quelle zaehlt (Ende der letzten Prognose-Stunde)."""
    state = _state_fuer_energiezeile(quelle="PV")
    state.control.pv_fenster_stunde = 14.0
    state.control.pv_fenster_aktiv = True
    state.control.pv_fenster_ausserhalb = False
    zeile, _ = await _hole_status_und_sensorzeilen(state, monkeypatch, caplog,
                                                   tmp_path)
    assert "PV-Fenster bis 15:00" in zeile, zeile
    assert "kein PV-Fenster" not in zeile, zeile

    # Ausserhalb bleibt der bisherige Hinweis - und kein "bis".
    state.control.pv_fenster_ausserhalb = True
    zeile, _ = await _hole_status_und_sensorzeilen(state, monkeypatch, caplog,
                                                   tmp_path)
    assert "kein PV-Fenster" in zeile, zeile
    assert "PV-Fenster bis" not in zeile, zeile

    # Master-Schalter aus -> gar kein Fenster-Hinweis.
    state.control.pv_fenster_ausserhalb = False
    state.control.pv_fenster_aktiv = False
    zeile, _ = await _hole_status_und_sensorzeilen(state, monkeypatch, caplog,
                                                   tmp_path)
    assert "PV-Fenster" not in zeile, zeile


@pytest.mark.asyncio
async def test_statuszeile_modus_nur_bei_abweichung(monkeypatch, caplog, tmp_path):
    """Review 15.12.2026: 'Modus' war doppelt, wenn er der aktiven Regel
    entsprach (Regel: Einspeisung | Modus: Einspeisung)."""
    state = _state_fuer_energiezeile()
    zeile, _ = await _hole_status_und_sensorzeilen(state, monkeypatch, caplog,
                                                   tmp_path)
    assert "Regel: Einspeisung" in zeile, zeile
    assert "Modus:" not in zeile, zeile

    state.control.previous_modus = "Abweichung"
    zeile, _ = await _hole_status_und_sensorzeilen(state, monkeypatch, caplog,
                                                   tmp_path)
    assert "Modus: Abweichung" in zeile, zeile


@pytest.mark.asyncio
async def test_lcd_zeigt_strich_fuer_fehlende_werte(monkeypatch, caplog, tmp_path):
    """Review 15.12.2026: Fehlende Messwerte erschienen auf dem LCD als
    '0.0' und sahen wie eine echte Messung bei 0 Grad aus."""
    import main

    zeilen = []

    def merke(*args, **kwargs):
        zeilen.append(args)
        return True

    state = _state_fuer_energiezeile(batpower=0.0)
    state.sensors = SimpleNamespace(t_oben=None, t_mittig=43.0, t_unten=None,
                                    t_verd=None)
    state.solar.feedinpower = None
    state.solar.soc = None
    caplog.clear()
    monkeypatch.setattr(main, "check_log_throttle", lambda *a, **k: True)
    monkeypatch.setattr(main, "hardware_manager", SimpleNamespace(write_lcd=merke))
    monkeypatch.setattr(main, "HEIZUNGSDATEN_CSV", str(tmp_path / "heiz.csv"))
    monkeypatch.setattr(main, "build_heizungsdaten_zeile", lambda s: ["1", "2"])
    monkeypatch.setattr(main, "write_last_state_snapshot", lambda s: None)
    monkeypatch.setattr(main, "_lcd_fehler_zaehler", 0)
    monkeypatch.setattr(main, "_lcd_pause_bis_mono", None)
    monkeypatch.setattr(main, "_lcd_letzter_write_mono", None)
    monkeypatch.setattr(main, "LCD_MIN_WRITE_SEC", 0.0)
    with caplog.at_level(logging.INFO):
        await main.log_system_state(state)
    assert zeilen, "kein LCD-Write erfolgt"
    lcd = "\n".join(str(z) for z in zeilen[0])
    assert "E:-- U:--" in lcd, lcd
    assert "M:43.0 V:--" in lcd, lcd
    assert "PV:--W" in lcd, lcd
    assert "--% " in lcd, lcd
    assert "0.0" not in lcd, lcd