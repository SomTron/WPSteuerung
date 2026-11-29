"""Gezielte Unit-Tests fuer handle_compressor_off (sicherheitskritische Abschaltung).

Analog zu test_handle_compressor_on: minimaler State mit laufendem Kompressor,
`set_kompressor_status_func` als AsyncMock, je Test genau ein Abschalt-Zweig.
"""
import os
import sys
from collections import deque
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytz

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import priority_control_logic as pcl  # noqa: E402

TZ = pytz.timezone("Europe/Berlin")


def _state(*, soll=True, t_oben=40.0, t_unten=40.0, schichtung_max=None,
           on_time=None, regel="Abweichung", overshoot_vorhersage=False):
    return SimpleNamespace(
        local_tz=TZ,
        clock=None,
        learning_engine=None,
        priority_config=SimpleNamespace(
            sicherheit=SimpleNamespace(
                ueberhitzung_c=58.0,
                max_temp_c=48.0,
                boiler_max_fuehler="unten",
                boiler_max_ein_abstand_k=2.0,
                overshoot_vorhersage_aktiv=overshoot_vorhersage,
            ),
            zyklus=SimpleNamespace(mindestpausenzeit_minuten=15, mindestlaufzeit_minuten=60,
                                   pv_min_laufzeit_minuten=10),
            notfallschutz=SimpleNamespace(bis_uhr=0, mindestlaufzeit_min=20),
            legionellen=SimpleNamespace(legionellen_max_temp_c=65.0),
            pv_regeln=[],
        ),
        sensors=SimpleNamespace(t_oben=t_oben, t_mittig=t_oben, t_unten=t_unten),
        stats=SimpleNamespace(last_compressor_on_time=on_time, last_compressor_off_time=None),
        control=SimpleNamespace(
            kompressor_ein=True,
            _soll_einschalten=soll,
            _lauf_start_regel=regel,
            requested_rule_name=regel,
            previous_modus=regel,
            schichtung_oben_max=schichtung_max,
            schichtung_oben_start=None,
            boiler_max_blockiert=None,
            restart_lockout_until=None,
            _rate_confidence=0.5,
            blocking_reason=None,
            zyklus_id=1,
            _hardware_wechsel_historie=deque(),
        ),
    )


async def _run(state, **kw):
    args = dict(
        regelfuehler=40.0, ausschaltpunkt=48.0,
        min_laufzeit=timedelta(minutes=60), t_oben=state.sensors.t_oben,
    )
    args.update(kw)
    set_func = args.pop("set_func")
    return await pcl.handle_compressor_off(
        state, object(), set_kompressor_status_func=set_func, **args
    ), set_func


def _vor_60_min():
    return datetime.now(TZ) - timedelta(minutes=61)


@pytest.mark.asyncio
async def test_nicht_laufend_kein_abschalten():
    state = _state()
    state.control.kompressor_ein = False
    set_func = AsyncMock(return_value=True)
    ergebnis, mock = await _run(state, set_func=set_func)
    assert ergebnis is False
    mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_ueberhitzung_schaltet_ab():
    state = _state(t_oben=60.0)  # >= ueberhitzung 58
    set_func = AsyncMock(return_value=True)
    ergebnis, mock = await _run(state, set_func=set_func)
    assert ergebnis is True
    mock.assert_awaited_once()
    assert "Ueberhitzungsschutz" in (state.control.blocking_reason or "")


@pytest.mark.asyncio
async def test_boiler_maximum_schaltet_ab():
    state = _state(t_unten=48.0)  # unten >= limit 48
    set_func = AsyncMock(return_value=True)
    ergebnis, mock = await _run(state, set_func=set_func)
    assert ergebnis is True
    assert state.control.boiler_max_blockiert is not None  # Freigabe <= wiederein


@pytest.mark.asyncio
async def test_schichtungs_obergrenze_schaltet_ab():
    state = _state(t_oben=46.0, schichtung_max=45.0)
    set_func = AsyncMock(return_value=True)
    ergebnis, mock = await _run(state, set_func=set_func)
    assert ergebnis is True
    assert state.control.schichtung_oben_max is None  # Deckel freigegeben


@pytest.mark.asyncio
async def test_regel_aus_nach_mindestlaufzeit():
    # should_on=False, Laufzeit ueber Mindestlaufzeit -> AUS.
    state = _state(soll=False, on_time=_vor_60_min())
    set_func = AsyncMock(return_value=True)
    ergebnis, mock = await _run(state, regelfuehler=40.0, ausschaltpunkt=48.0, set_func=set_func)
    assert ergebnis is True
    mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_regel_aus_vor_mindestlaufzeit_blockiert():
    # should_on=False, Laufzeit unter Mindestlaufzeit -> kein AUS.
    state = _state(soll=False, on_time=datetime.now(TZ) - timedelta(minutes=5))
    set_func = AsyncMock(return_value=True)
    ergebnis, mock = await _run(state, regelfuehler=40.0, ausschaltpunkt=48.0, set_func=set_func)
    assert ergebnis is False
    mock.assert_not_awaited()
    assert "Mindestlaufzeit" in (state.control.blocking_reason or "")


@pytest.mark.asyncio
async def test_regel_basiert_aus_nach_mindestlaufzeit():
    # should_on=True, regelfuehler >= ausschaltpunkt, Laufzeit ok -> AUS.
    state = _state(soll=True, on_time=_vor_60_min())
    set_func = AsyncMock(return_value=True)
    ergebnis, mock = await _run(state, regelfuehler=48.0, ausschaltpunkt=48.0, set_func=set_func)
    assert ergebnis is True
    mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_kein_abschaltgrund():
    # should_on=True, regelfuehler < ausschaltpunkt, kein Schutz -> kein AUS.
    state = _state(soll=True, on_time=_vor_60_min())
    set_func = AsyncMock(return_value=True)
    ergebnis, mock = await _run(state, regelfuehler=40.0, ausschaltpunkt=48.0, set_func=set_func)
    assert ergebnis is False
    mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_overshoot_vorhersage_schaltet_ab():
    # Rate 12 C/h, Restlaufzeit 30 min, t_max 42 -> Prognose 48 >= Limit-Reserve.
    state = _state(
        t_unten=42.0, on_time=datetime.now(TZ) - timedelta(minutes=30),
        overshoot_vorhersage=True,
    )
    set_func = AsyncMock(return_value=True)
    ergebnis, mock = await _run(state, regelfuehler=48.0, ausschaltpunkt=48.0, set_func=set_func)
    assert ergebnis is True
    mock.assert_awaited_once()
    assert "Overshoot" in (state.control.blocking_reason or "")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])