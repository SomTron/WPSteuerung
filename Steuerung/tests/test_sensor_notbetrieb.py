# -*- coding: utf-8 -*-
"""Sensor-Notbetrieb: EIN defekter Boiler-Fuehler haelt die Heizung am
Laufen (nur Notfallschutz); ZWEI legen sie still. Siehe notbetrieb.py.

Verdrahtungsebene (analog test_safety_verdrahtung): getestet wird der
Einstieg `check_safety_limits` bzw. `determine_mode_and_setpoints` /
`run_logic_step`, nicht nur die Einzelhelfer.
"""
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import priority_control_logic as pcl  # noqa: E402
import notbetrieb  # noqa: E402


def _state(t_oben=45.0, t_unten=35.0, t_mittig=40.0, t_verd=15.0,
           kompressor_ein=False, ueberhitzung_c=58.0):
    return SimpleNamespace(
        local_tz=None,
        bot_token="test-token",
        chat_id="12345",
        priority_config=SimpleNamespace(
            sicherheit=SimpleNamespace(
                ueberhitzung_c=ueberhitzung_c, max_temp_c=48.0,
            ),
            legionellen=SimpleNamespace(legionellen_max_temp_c=65.0),
        ),
        legionellen_aktiv=False,
        legionellen_temp_override=None,
        config=SimpleNamespace(
            Heizungssteuerung=SimpleNamespace(
                VERDAMPFERTEMPERATUR=6.0,
                VERDAMPFER_RESTART_TEMP=9.0,
                SICHERHEITS_TEMP=58.0,
            ),
            Telegram=SimpleNamespace(CHAT_ID="12345", BOT_TOKEN="test-token"),
        ),
        sensors=SimpleNamespace(
            t_oben=t_oben, t_unten=t_unten, t_mittig=t_mittig,
            t_verd=t_verd, t_boiler=t_oben,
        ),
        control=SimpleNamespace(
            kompressor_ein=kompressor_ein, blocking_reason=None,
            active_rule_name=None, ausschluss_grund=None,
            manual_force_on_pending=False, notfall_aktiv=False,
            sensor_notbetrieb=False, sensor_notbetrieb_fuehler=None,
        ),
        verdampfer_blocked=False,
        verdampfer_shutdowns=[],
        last_sensor_error_time=None,
        _last_sensor_error_log=None,
    )


async def _pruefe(state, t_oben, t_unten, t_mittig, t_verd, session=None):
    setter = AsyncMock(return_value=True)
    erg = await pcl.check_safety_limits(
        session, state, t_oben, t_unten, t_mittig, t_verd, setter,
    )
    return erg, setter


# ── 1) Genau ein defekter Fuehler -> Notbetrieb ──────────────────────────

@pytest.mark.asyncio
async def test_ein_defekter_fuehler_oben_startet_notbetrieb():
    state = _state(kompressor_ein=False)
    with patch("notbetrieb.send_telegram_message", new_callable=AsyncMock) as tg:
        tg.return_value = True
        erg, setter = await _pruefe(state, None, 35.0, 40.0, 15.0)

    assert erg is True, state.control.blocking_reason
    assert state.control.sensor_notbetrieb is True
    assert state.control.sensor_notbetrieb_fuehler == "oben"
    setter.assert_not_awaited()
    tg.assert_awaited_once()
    text = tg.await_args.args[2]
    assert "Notbetrieb" in text and "oben" in text, text


@pytest.mark.asyncio
async def test_ein_defekter_fuehler_unten_und_mittig():
    state = _state()
    erg, _ = await _pruefe(state, 45.0, float("nan"), 40.0, 15.0)
    assert erg is True and state.control.sensor_notbetrieb_fuehler == "unten"

    state2 = _state()
    erg2, _ = await _pruefe(state2, 45.0, 35.0, -127.0, 15.0)
    assert erg2 is True and state2.control.sensor_notbetrieb_fuehler == "mittig"


@pytest.mark.asyncio
async def test_notbetrieb_schaltet_laufenden_kompressor_nicht_ab():
    state = _state(kompressor_ein=True)
    erg, setter = await _pruefe(state, None, 33.0, 35.0, 15.0)
    assert erg is True
    setter.assert_not_awaited()


# ── 2) Zwei defekte Fuehler -> Totalaus wie bisher ───────────────────────

@pytest.mark.asyncio
async def test_zwei_defekte_fuehler_blockieren_weiterhin():
    state = _state(kompressor_ein=True)
    erg, setter = await _pruefe(state, None, None, 40.0, 15.0)
    assert erg is False
    assert state.control.sensor_notbetrieb is False
    setter.assert_awaited_once()
    assert setter.await_args.args[1] is False


@pytest.mark.asyncio
async def test_alle_drei_defekt_blockieren_weiterhin():
    state = _state(kompressor_ein=True)
    erg, setter = await _pruefe(state, None, None, None, 15.0)
    assert erg is False
    assert state.control.sensor_notbetrieb is False
    setter.assert_awaited_once()


# ── 3) Verdampfer bleibt hart (auch im Notbetrieb) ───────────────────────

@pytest.mark.asyncio
async def test_verdampfer_schutz_greift_auch_im_notbetrieb():
    state = _state(t_verd=2.0, kompressor_ein=True)
    erg, setter = await _pruefe(state, None, 35.0, 40.0, 2.0)
    assert erg is False
    assert "Verdampfer" in state.control.blocking_reason
    setter.assert_awaited_once()


# ── 4) Reduzierte Ueberhitzungs-Schwelle im Notbetrieb ───────────────────

@pytest.mark.asyncio
async def test_notbetrieb_senkt_ueberhitzungs_schwelle_ab():
    """52 C am gesunden Fuehler: normale Schwelle 58 C wuerde erlauben,
    Notbetrieb-Kappung (50 C) schaltet ab."""
    state = _state(t_unten=52.0, kompressor_ein=True)
    erg, setter = await _pruefe(state, None, 52.0, 40.0, 15.0)
    assert erg is False
    assert "UEBERHITZUNG" in state.control.blocking_reason
    setter.assert_awaited_once()
    assert setter.await_args.kwargs.get("end_grund") == "uebertemperatur"


@pytest.mark.asyncio
async def test_notbetrieb_schwelle_49c_noch_erlaubt():
    state = _state(t_unten=49.0, kompressor_ein=False)
    erg, _setter = await _pruefe(state, None, 49.0, 40.0, 15.0)
    assert erg is True, state.control.blocking_reason


# ── 5) Alarmverlauf: Eintritt, Drossel, Entwarnung ───────────────────────

@pytest.mark.asyncio
async def test_notbetrieb_meldet_eintritt_und_entwarnung():
    state = _state()
    with patch("notbetrieb.send_telegram_message", new_callable=AsyncMock) as tg:
        tg.return_value = True
        await _pruefe(state, None, 35.0, 40.0, 15.0)
        assert tg.await_count == 1
        assert "Notbetrieb" in tg.await_args.args[2]

        await _pruefe(state, None, 35.0, 40.0, 15.0)  # weiter defekt
        assert tg.await_count == 1  # Drossel: keine Flut

        erg, _ = await _pruefe(state, 45.0, 35.0, 40.0, 15.0)  # zurueck
        assert erg is True
        assert state.control.sensor_notbetrieb is False
        assert state.control.sensor_notbetrieb_fuehler is None
        assert tg.await_count == 2
        assert "Entwarnung" in tg.await_args.args[2]


@pytest.mark.asyncio
async def test_notbetrieb_ohne_telegram_konfig_kein_fehler():
    state = _state()
    state.bot_token = ""
    state.chat_id = ""
    erg, _setter = await _pruefe(state, None, 35.0, 40.0, 15.0)
    assert erg is True
    assert state.control.sensor_notbetrieb is True



# ── 6) Regelwirkung: nur Notfallschutz, kein falsches Lernen ─────────────

@pytest.mark.asyncio
async def test_notbetrieb_nur_notfallschutz_heizt_und_lernt_nicht():
    """Im Notbetrieb: Gewinner = Notfallschutz, LearningEngine.update
    wird nicht mit unvollstaendigen Daten gefuettert."""
    state = _state(t_unten=30.0)
    state.control.sensor_notbetrieb = True
    state.control.sensor_notbetrieb_fuehler = "oben"
    state.sensors.t_oben = None
    # Echte Config (determine_mode_and_setpoints liest viele Teilconfigs).
    from json_config import WPSteuerungConfig
    cfg = WPSteuerungConfig()
    cfg.notfallschutz.einschalten_bei_c = 36.0
    cfg.notfallschutz.ausschalten_bei_c = 38.0
    cfg.notfallschutz.aktiv = True
    state.priority_config = cfg
    state.priority_config.sicherheit.nachtsperre_start = 19
    state.priority_config.sicherheit.nachtsperre_ende = 8
    state.solar = SimpleNamespace(feedinpower=0.0, acpower=0.0,
                                  pv_erzeugung=None, soc=None, batpower=None,
                                  last_api_call=None, forecast_today=None,
                                  forecast_tomorrow=None, forecast_day2=None,
                                  forecast_hourly_wm2=None,
                                  forecast_tage_wh_m2=None,
                                  energy_source="Netz")
    state.bademodus_aktiv = False
    state.urlaubsmodus_aktiv = False
    state.sommer_modus_aktiv = False
    state.legionellen_last_done = None
    state.legionellen_started_at = None
    state.legionellen_unvollstaendig = False
    state.legionellen_target_reached_at = None
    state.legionellen_planned_date = None
    state.legionellen_planned_tag = None
    state.last_forecast_update = None
    state.forecast_stale = False
    state.forecast_age_s = None
    state.stats = SimpleNamespace(last_compressor_on_time=None)

    def _boom(**kw):
        raise AssertionError("learning_engine.update im Notbetrieb gerufen")

    learning = SimpleNamespace(update=_boom)
    # Debounce-Vorzustand: Gewinnerwechsel frisch bestaetigen (sonst frisst
    # die Mindesthaltezeit den ersten Durchlauf - Bestandslogik, kein
    # Notbetrieb-Thema). Zweiter Durchlauf ist der ehrliche Zustand.
    state.control.previous_modus = "Notfallschutz"
    state.control._gewinner_bestaetigt_seit = None
    erg = await pcl.determine_mode_and_setpoints(
        state, 30.0, 32.0, learning_engine=learning,
    )
    assert erg["gewinner_ergebnis"] is not None
    assert erg["gewinner_ergebnis"].name == "Notfallschutz", erg["gewinner_ergebnis"]
    assert erg["gewinner_ergebnis"].einschalten is True
    assert erg["soll_einschalten"] is True, erg


# ── 7) Manual-Force im Notbetrieb ────────────────────────────────────────

@pytest.mark.asyncio
async def test_manual_force_im_notbetrieb_blockiert():
    """API-force_on darf im Notbetrieb NICHT heizen - nur Notfallschutz."""
    import main as _main

    state = _state()
    state.control.sensor_notbetrieb = True
    state.control.sensor_notbetrieb_fuehler = "oben"
    state.control.manual_force_on_pending = True
    state.sensors.t_oben = None
    state.sensors.t_unten = 35.0
    state.sensors.t_mittig = 40.0
    state.sensors.t_verd = 15.0
    state.sensors.t_boiler = None

    setter = AsyncMock(return_value=True)
    with patch.object(_main, "set_kompressor_status", setter), \
         patch.object(_main.pcl, "check_safety_limits", new_callable=AsyncMock) as safety, \
         patch.object(_main.pcl, "check_pressure_and_config", new_callable=AsyncMock) as pressure, \
         patch.object(_main.pcl, "determine_mode_and_setpoints", new_callable=AsyncMock) as determine:
        pressure.return_value = True
        safety.return_value = True
        determine.return_value = {
            "soll_einschalten": False, "gewinner_ergebnis": None,
            "regelfuehler": 35.0, "modus": "Notfallschutz",
            "alle_ergebnisse": [],
        }
        await _main.run_logic_step(None, state, learning_engine=None, befehle=[])

    ein_aufrufe = [c for c in setter.await_args_list if c.args and c.args[1] is True]
    assert not ein_aufrufe, f"Manual-Force lief im Notbetrieb: {setter.await_args_list}"
    assert state.control.manual_force_on_pending is False


# ── 8) Getter: defensiv gegen Mocks/Alt-States ───────────────────────────


# ── 9) Live-Config: Notfallschutz darf nicht blind werden ────────────────

def test_live_config_notfallschutz_fuehler_auto():
    """Guard: In der produktiven JSON muss der Notfallschutz-Fuehler
    "auto" sein. Mit fixem "oben" waere er bei defektem oberen Fuehler
    blind - und der Sensor-Notbetrieb (der nur den Notfallschutz heizen
    laesst) wuerde ins Leere laufen: nichts heizt mehr."""
    import json as _json
    pfad = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "wp_steuerung_parameter.json",
    )
    with open(pfad, encoding="utf-8") as f:
        daten = _json.load(f)
    assert daten["notfallschutz"]["temperaturfuehler"] == "auto", (
        "Notfallschutz-Fuehler in Live-Config muss 'auto' sein "
        "(oben->mittig->unten), sonst ist er bei defektem 'oben' blind"
    )


@pytest.mark.asyncio
async def test_notbetrieb_notfallschutz_feuert_ueber_mittig():
    """oben defekt + Notbetrieb: der Notfallschutz (auto) faellt auf
    mittig zurueck und startet bei Kaelte - sonst waere der Notbetrieb
    wirkungslos."""
    state = _state(t_unten=30.0)
    state.control.sensor_notbetrieb = True
    state.control.sensor_notbetrieb_fuehler = "oben"
    state.sensors.t_oben = None
    from json_config import WPSteuerungConfig
    cfg = WPSteuerungConfig()
    assert cfg.notfallschutz.temperaturfuehler == "auto"
    cfg.notfallschutz.einschalten_bei_c = 36.0
    cfg.notfallschutz.ausschalten_bei_c = 38.0
    cfg.notfallschutz.aktiv = True
    state.priority_config = cfg
    state.priority_config.sicherheit.nachtsperre_start = 19
    state.priority_config.sicherheit.nachtsperre_ende = 8
    state.solar = SimpleNamespace(feedinpower=0.0, acpower=0.0,
                                  pv_erzeugung=None, soc=None, batpower=None,
                                  last_api_call=None, forecast_today=None,
                                  forecast_tomorrow=None, forecast_day2=None,
                                  forecast_hourly_wm2=None,
                                  forecast_tage_wh_m2=None,
                                  energy_source="Netz")
    state.bademodus_aktiv = False
    state.urlaubsmodus_aktiv = False
    state.sommer_modus_aktiv = False
    state.legionellen_last_done = None
    state.legionellen_started_at = None
    state.legionellen_unvollstaendig = False
    state.legionellen_target_reached_at = None
    state.legionellen_planned_date = None
    state.legionellen_planned_tag = None
    state.last_forecast_update = None
    state.forecast_stale = False
    state.forecast_age_s = None
    state.stats = SimpleNamespace(last_compressor_on_time=None)
    state.control.previous_modus = "Notfallschutz"
    state.control._gewinner_bestaetigt_seit = None

    erg = await pcl.determine_mode_and_setpoints(
        state, 30.0, 32.0, learning_engine=None,
    )
    assert erg["gewinner_ergebnis"] is not None
    assert erg["gewinner_ergebnis"].name == "Notfallschutz"
    assert erg["gewinner_ergebnis"].einschalten is True
    assert "mittig" in erg["gewinner_ergebnis"].grund, erg["gewinner_ergebnis"].grund


def test_getter_mock_sicher():
    from unittest.mock import MagicMock

    mock = MagicMock()
    assert isinstance(notbetrieb.sensor_notbetrieb_aktiv(mock), bool)
    assert notbetrieb.sensor_notbetrieb_fuehler(mock) in (None, "oben", "unten", "mittig")

