"""P1 (Befund 11.12.2026): Vorstart-Guard Verdampfer + Abbuch-Zaehler.

Dezember: 11x verdampfer_zu_kalt im Lauf (u. a. 124-min-CalcStart).
Der harte Schutz (6 C) bleibt - neu ist nur, dass unterhalb der
Restart-Temperatur (9 C) gar nicht erst gestartet wird.
"""
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import priority_control_logic as pcl  # noqa: E402
import safety_logic  # noqa: E402


def _state(t_verd=12.0, kompressor_ein=False, notbetrieb=False):
    cfg = SimpleNamespace(
        Heizungssteuerung=SimpleNamespace(
            VERDAMPFERTEMPERATUR=6.0, VERDAMPFER_RESTART_TEMP=9.0,
            AUSSCHALTPUNKT=48.0, EINSCHALTPUNKT=42.0,
        ),
        Telegram=SimpleNamespace(BOT_TOKEN="x", CHAT_ID="y"),
        sicherheit=SimpleNamespace(
            nachtsperre_start=19, nachtsperre_ende=8, max_temp_c=48.0,
            ueberhitzung_c=58.0, boiler_max_fuehler="unten",
            boiler_max_hysterese_k=2.0, boiler_max_ein_abstand_k=3.0,
            start_vorhersage_aktiv=False,
        ),
        notfallschutz=SimpleNamespace(bis_uhr=22, mindestlaufzeit_min=10),
        zyklus=SimpleNamespace(
            mindestlaufzeit_minuten=60, mindestpausenzeit_minuten=15,
            pv_min_laufzeit_minuten=10,
        ),
        taktschutz=SimpleNamespace(aktiv=False),
    )
    control = SimpleNamespace(
        kompressor_ein=kompressor_ein,
        _soll_einschalten=True,
        requested_rule_name="CalcStart-Abend",
        previous_modus=None,
        blocking_reason=None,
        ausschluss_grund=None,
        _pending_start_rule=None,
        _pending_start_source=None,
        restart_lockout_until=None,
        notfall_aktiv=False,
        schichtung_oben_start=None,
        schichtung_oben_max=None,
        pv_fenster_ausserhalb=False,
        starts_ausserhalb_pv_fenster=0,
    )
    state = SimpleNamespace(
        config=cfg,
        priority_config=cfg,
        local_tz=None,
        clock=None,
        sensors=SimpleNamespace(
            t_unten=30.0, t_mittig=35.0, t_oben=40.0, t_verd=t_verd),
        control=control,
        stats=SimpleNamespace(
            last_compressor_off_time=None, last_compressor_on_time=None),
        verdampfer_blocked=False,
        verdampfer_shutdowns=[],
        verdampfer_abbrueche_laufzeit=0,
        verdampfer_vorstart_blockaden=0,
        sensor_notbetrieb=notbetrieb,
    )
    return state


async def _starte(state):
    """handle_compressor_on mit minimalem Aufruf; gibt Hardware-OK zurueck."""
    ok = AsyncMock(return_value=True)
    ergebnis = await pcl.handle_compressor_on(
        state, None, 30.0, 42.0, 48.0,
        timedelta(minutes=60), timedelta(minutes=15),
        40.0, 35.0, ok, regel_name="CalcStart-Abend",
    )
    return ergebnis, ok


@pytest.mark.asyncio
async def test_vorstart_blockiert_unter_restart():
    """t_verd 7 C (< Restart 9 C): kein Start, Zaehler +1, Grund sichtbar."""
    state = _state(t_verd=7.0)
    ergebnis, ok = await _starte(state)
    assert ergebnis is False
    ok.assert_not_awaited()
    assert state.verdampfer_vorstart_blockaden == 1
    assert "Verdampfer zu kalt fuer Start" in (state.control.blocking_reason or "")


@pytest.mark.asyncio
async def test_vorstart_erlaubt_ueber_restart():
    """t_verd 12 C: Start laeuft normal durch."""
    state = _state(t_verd=12.0)
    ergebnis, ok = await _starte(state)
    assert ergebnis is True
    ok.assert_awaited()


@pytest.mark.asyncio
async def test_vorstart_ausnahme_sensor_notbetrieb():
    """Im Sensor-Notbetrieb startet der Notfallschutz trotz kaltem Verdampfer.

    Der harte Schutz (6 C) im Lauf bleibt unveraendert scharf.
    """
    state = _state(t_verd=7.0, notbetrieb=True)
    # sensor_notbetrieb_aktiv liest control.sensor_notbetrieb + Fuehlerlage:
    state.control.sensor_notbetrieb = True
    state.sensors.t_oben = None
    ergebnis, ok = await _starte(state)
    assert ergebnis is True
    ok.assert_awaited()
    assert state.verdampfer_vorstart_blockaden == 0


@pytest.mark.asyncio
async def test_laufzeit_abbruch_zaehler():
    """Echter Laufzeit-Abbruch (<6 C, Kompressor EIN) zaehlt als KPI."""
    state = _state(t_verd=5.0, kompressor_ein=True)
    ok = AsyncMock(return_value=True)
    erg = await safety_logic.check_verdampfer_schutz(state, 5.0, ok)
    assert erg is False
    ok.assert_awaited()
    assert state.verdampfer_abbrueche_laufzeit == 1
    assert len(state.verdampfer_shutdowns) == 1
