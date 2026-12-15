# -*- coding: utf-8 -*-
"""Tests fuer den Laufzeit-Indikator "PV-Ueberschuss ungenutzt" (15.12.2026).

Befund 15.12.2026: 13:36-13:50 stand "Einspeisung 1229 W" bei Kompressor AUS
und "Min. Pause (noch 13m 16s)" im Log - der Ueberschuss ging ins Netz statt
in den Speicher. Der Indikator meldet das einmal je Episode als WARNING, zeigt
die laufende Episode in der Statuszeile und liefert `/health` -> `pv_ungenutzt`.
"""
import logging
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import pytz

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import priority_control_logic as pcl  # noqa: E402
import api  # noqa: E402, F401  (laedt api_health - vermeidet Zirkularimport)
from api_health import _pv_ungenutzt_status  # noqa: E402

TZ = pytz.timezone("Europe/Berlin")


def _state(feedin=1229.0, schwelle=500.0):
    return SimpleNamespace(
        control=SimpleNamespace(kompressor_ein=False, blocking_reason=None),
        solar=SimpleNamespace(feedinpower=feedin),
        priority_config=SimpleNamespace(
            pv_ueberschuss=SimpleNamespace(einspeisung_min_watt=schwelle)
        ),
    )


@pytest.fixture
def zeit(monkeypatch):
    """Steuerbare Uhr fuer priority_control_logic._now_for_state."""
    box = {"jetzt": datetime(2026, 12, 15, 13, 36, 4)}
    monkeypatch.setattr(pcl, "now_for", lambda state: box["jetzt"])
    return box


def test_episode_start_setzt_felder_und_loggt_warnung(zeit, caplog):
    state = _state()
    with caplog.at_level(logging.WARNING):
        pcl._vermerke_pv_ungenutzt(state, timedelta(minutes=13, seconds=16))

    assert state.control.pv_ungenutzt_seit == datetime(2026, 12, 15, 13, 36, 4)
    assert state.control.pv_ungenutzt_episoden == 1
    assert state.control.pv_ungenutzt_einspeisung_w == 1229.0

    treffer = [r.getMessage() for r in caplog.records
               if "PV-Ueberschuss ungenutzt" in r.getMessage()]
    assert len(treffer) == 1, treffer
    assert "1229W" in treffer[0]
    assert "500W" in treffer[0]
    assert "13m 16s" in treffer[0]
    assert "Mindestpause" in treffer[0]


def test_folgetakt_in_derselben_episode_loggt_nicht_erneut(zeit, caplog):
    state = _state()
    pcl._vermerke_pv_ungenutzt(state, timedelta(minutes=10))
    zeit["jetzt"] += timedelta(minutes=2)
    state.solar.feedinpower = 1500.0
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        pcl._vermerke_pv_ungenutzt(state, timedelta(minutes=8))

    assert state.control.pv_ungenutzt_episoden == 1
    assert state.control.pv_ungenutzt_seit == datetime(2026, 12, 15, 13, 36, 4)
    assert state.control.pv_ungenutzt_einspeisung_w == 1500.0
    assert not any("PV-Ueberschuss ungenutzt" in r.getMessage()
                   for r in caplog.records)


def test_ende_der_episode_akkumuliert_minuten(zeit):
    state = _state()
    pcl._vermerke_pv_ungenutzt(state, timedelta(minutes=13, seconds=16))
    zeit["jetzt"] += timedelta(minutes=13, seconds=16)
    pcl._beende_pv_ungenutzt(state)

    assert state.control.pv_ungenutzt_seit is None
    assert state.control.pv_ungenutzt_einspeisung_w is None
    assert state.control.pv_ungenutzt_minuten_gesamt == pytest.approx(
        13.3, abs=0.05)


def test_einspeisung_unter_schwelle_startet_keine_episode(zeit, caplog):
    state = _state(feedin=200.0)
    with caplog.at_level(logging.WARNING):
        pcl._vermerke_pv_ungenutzt(state, timedelta(minutes=5))
    assert getattr(state.control, "pv_ungenutzt_seit", None) is None
    assert not any("PV-Ueberschuss ungenutzt" in r.getMessage()
                   for r in caplog.records)


def test_fallende_einspeisung_beendet_episode(zeit):
    state = _state()
    pcl._vermerke_pv_ungenutzt(state, timedelta(minutes=5))
    zeit["jetzt"] += timedelta(minutes=5)
    state.solar.feedinpower = 100.0
    pcl._vermerke_pv_ungenutzt(state, timedelta(minutes=10))
    assert state.control.pv_ungenutzt_seit is None
    assert state.control.pv_ungenutzt_minuten_gesamt == pytest.approx(
        5.0, abs=0.05)


def test_robust_gegen_state_ohne_konfiguration():
    state = SimpleNamespace(control=SimpleNamespace(),
                            solar=SimpleNamespace())
    pcl._vermerke_pv_ungenutzt(state, timedelta(minutes=5))
    assert getattr(state.control, "pv_ungenutzt_seit", None) is None
    pcl._beende_pv_ungenutzt(SimpleNamespace())  # darf nicht werfen


def test_health_status_aktiv_und_inaktiv():
    state = SimpleNamespace(
        last_status_snapshot_at=datetime(2026, 12, 15, 13, 50, 0),
        control=SimpleNamespace(
            pv_ungenutzt_seit=datetime(2026, 12, 15, 13, 36, 0),
            pv_ungenutzt_einspeisung_w=1229.0,
            pv_ungenutzt_episoden=1,
            pv_ungenutzt_minuten_gesamt=0.0,
        ),
    )
    status = _pv_ungenutzt_status(state)
    assert status["aktiv"] is True
    assert status["dauer_min"] == 14.0
    assert status["einspeisung_w"] == 1229.0
    assert status["episoden"] == 1
    assert status["seit"].startswith("2026-12-15T13:36:00")

    state.control.pv_ungenutzt_seit = None
    status2 = _pv_ungenutzt_status(state)
    assert status2["aktiv"] is False
    assert status2["dauer_min"] == 0.0
    assert status2["seit"] is None


def test_health_status_robust_gegen_alt_state():
    status = _pv_ungenutzt_status(SimpleNamespace(control=SimpleNamespace()))
    assert status["aktiv"] is False
    assert status["episoden"] == 0
    assert status["einspeisung_w"] is None


def test_health_endpunkt_enthaelt_pv_ungenutzt(monkeypatch):

    jetzt = datetime.now()
    state = SimpleNamespace(
        clock=SimpleNamespace(now=lambda: jetzt),
        loop_heartbeat=jetzt - timedelta(seconds=3),
        last_control_success=jetzt - timedelta(seconds=2),
        last_sensor_success=jetzt - timedelta(seconds=1),
        last_status_snapshot_at=jetzt,
        consecutive_control_errors=0,
        last_data_update_ok=True,
        last_state_write_ok=True,
        last_state_write_error=None,
        kompressor_verification_error_count=0,
        last_sensor_error_time=None,
        last_pressure_error_time=None,
        control=SimpleNamespace(
            notaus_aktiv=False, notaus_grund=None, notaus_ts=None,
            kompressor_ein=False,
            pv_ungenutzt_seit=jetzt - timedelta(minutes=5),
            pv_ungenutzt_einspeisung_w=1229.0,
            pv_ungenutzt_episoden=2,
            pv_ungenutzt_minuten_gesamt=13.3,
        ),
    )
    monkeypatch.setattr(api, "shared_state", state)
    antwort = api.health_status()
    pv = antwort["pv_ungenutzt"]
    assert pv["aktiv"] is True
    assert pv["einspeisung_w"] == 1229.0
    assert pv["episoden"] == 2
    assert pv["minuten_gesamt"] == 13.3
    assert pv["dauer_min"] == pytest.approx(5.0, abs=0.1)


@pytest.mark.asyncio
async def test_statuszeile_markiert_pv_ungenutzt(monkeypatch, caplog, tmp_path):
    import main

    jetzt = datetime.now(TZ)
    state = SimpleNamespace(
        local_tz=TZ,
        sensors=SimpleNamespace(t_oben=48.0, t_mittig=43.0, t_unten=46.0,
                                t_verd=12.0),
        control=SimpleNamespace(
            kompressor_ein=False,
            aktueller_einschaltpunkt=42.0, aktueller_ausschaltpunkt=48.0,
            blocking_reason="Min. Pause (noch 4m 10s)",
            active_rule_name=None, previous_modus="Keine Regel aktiv",
            pv_ungenutzt_seit=jetzt - timedelta(minutes=13, seconds=16),
            pv_ungenutzt_einspeisung_w=1229.0,
            pv_ungenutzt_episoden=1,
            pv_ungenutzt_minuten_gesamt=0.0,
        ),
        solar=SimpleNamespace(
            acpower=500.0, pv_erzeugung=1875.0, feedinpower=1229.0, soc=92.0,
            batpower=None, hausverbrauch=None,
            last_api_call=jetzt - timedelta(seconds=20)),
        stats=SimpleNamespace(current_runtime=timedelta()),
    )
    monkeypatch.setattr(main, "check_log_throttle", lambda *a, **k: True)
    monkeypatch.setattr(main, "hardware_manager",
                        SimpleNamespace(write_lcd=lambda *a, **k: None))
    monkeypatch.setattr(main, "HEIZUNGSDATEN_CSV", str(tmp_path / "heiz.csv"))
    monkeypatch.setattr(main, "build_heizungsdaten_zeile", lambda s: ["1", "2"])
    monkeypatch.setattr(main, "write_last_state_snapshot", lambda s: None)
    with caplog.at_level(logging.INFO):
        await main.log_system_state(state)
    status = [r.message for r in caplog.records
              if r.message.startswith("Status:")]
    assert status, "keine Statuszeile geloggt"
    assert "PV-Ueberschuss ungenutzt (13 min, 1229W)" in status[0], status[0]
    assert "Info: Min. Pause (noch 4m 10s)" in status[0], status[0]

    # Ohne laufende Episode bleibt der Marker weg.
    state.control.pv_ungenutzt_seit = None
    caplog.clear()
    with caplog.at_level(logging.INFO):
        await main.log_system_state(state)
    status2 = [r.message for r in caplog.records
               if r.message.startswith("Status:")]
    assert status2
    assert "PV-Ueberschuss ungenutzt" not in status2[0], status2[0]
