"""Gezielte Unit-Tests fuer handle_compressor_on (sicherheitskritischer Start).

Jeder Test baut einen minimalen State, in dem der "Start"-Pfad erreichbar ist
(keine Antizipation, kein Cutoff, keine Boiler-Max-Nähe), und prueft genau
einen Schutz-Zweig bzw. den erfolgreichen Start. `set_kompressor_status_func`
ist ein AsyncMock.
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


def _state(*, soll=True, kompressor=False, off_time=None, lockout=None,
           start_vorhersage=False, regel="Abweichung",
           t_oben=40.0, t_mittig=40.0, t_unten=40.0, boiler_max_fuehler="unten"):
    return SimpleNamespace(
        local_tz=TZ,
        clock=None,
        learning_engine=None,
        priority_config=SimpleNamespace(
            sicherheit=SimpleNamespace(
                start_vorhersage_aktiv=start_vorhersage,
                start_vorhersage_mindestlaufzeit_min=0.0,
                start_vorhersage_puffer_min=1.0,
                start_vorhersage_niedrig_confidence=0.4,
                start_vorhersage_hoch_confidence=0.7,
                start_vorhersage_niedrig_zusatzpuffer_min=2.0,
                start_vorhersage_ausnahme_regeln=None,
                boiler_max_ein_abstand_k=2.0,
                boiler_max_fuehler=boiler_max_fuehler,
                max_temp_c=48.0,
                ueberhitzung_c=58.0,
            ),
            zyklus=SimpleNamespace(mindestpausenzeit_minuten=15, pv_min_laufzeit_minuten=10),
            notfallschutz=SimpleNamespace(bis_uhr=0, mindestlaufzeit_min=20),
            legionellen=SimpleNamespace(legionellen_max_temp_c=65.0),
            pv_regeln=[],
        ),
        sensors=SimpleNamespace(t_oben=t_oben, t_mittig=t_mittig, t_unten=t_unten),
        stats=SimpleNamespace(last_compressor_off_time=off_time),
        control=SimpleNamespace(
            kompressor_ein=kompressor,
            _soll_einschalten=soll,
            requested_rule_name=regel,
            previous_modus=regel,
            source_current="PV",
            _pending_start_rule=None,
            _pending_start_source=None,
            restart_lockout_until=lockout,
            _rate_confidence=0.5,
            blocking_reason=None,
            schichtung_oben_max=None,
            schichtung_oben_start=None,
            _hardware_wechsel_historie=deque(),
            _rate_messungen=deque(),
            _rate_messung=None,
            zyklus_id=1,
            pv_fenster_ausserhalb=False,
            starts_ausserhalb_pv_fenster=0,
        ),
    )


async def _run(state, **kw):
    args = dict(
        regelfuehler=40.0, einschaltpunkt=38.0, ausschaltpunkt=48.0,
        min_laufzeit=timedelta(minutes=60), min_pause=timedelta(minutes=15),
        t_oben=40.0, t_mittig=40.0,
    )
    args.update(kw)
    mock = args.pop("set_func")
    return await pcl.handle_compressor_on(
        state, object(), set_kompressor_status_func=mock, **args
    ), mock


@pytest.mark.asyncio
async def test_erfolgreicher_start():
    state = _state()
    set_func = AsyncMock(return_value=True)
    ergebnis, mock = await _run(state, set_func=set_func)
    assert ergebnis is True
    mock.assert_awaited_once()
    assert state.control.blocking_reason is None
    assert state.control._pending_start_rule is None


@pytest.mark.asyncio
async def test_zieltemp_erreicht_blockiert():
    state = _state()
    set_func = AsyncMock(return_value=True)
    # regelfuehler == ausschaltpunkt -> stop_condition.
    ergebnis, mock = await _run(state, regelfuehler=48.0, ausschaltpunkt=48.0, set_func=set_func)
    assert ergebnis is False
    mock.assert_not_awaited()
    assert state.control.blocking_reason == "Zieltemp erreicht"


@pytest.mark.asyncio
async def test_mindestpause_blockiert():
    now = datetime.now(TZ)
    state = _state(off_time=now - timedelta(minutes=5))
    set_func = AsyncMock(return_value=True)
    ergebnis, mock = await _run(state, set_func=set_func)
    assert ergebnis is False
    mock.assert_not_awaited()
    assert "Min. Pause" in (state.control.blocking_reason or "")


@pytest.mark.asyncio
async def test_mindestpause_setzt_pv_ungenutzt_indikator():
    """Laufzeit-Indikator (15.12.2026): Einspeisung >= PV-Ueberschuss-Schwelle
    bei blockiertem Start (Mindestpause) wird als 'PV-Ueberschuss ungenutzt'
    gezaehlt."""
    now = datetime.now(TZ)
    state = _state(off_time=now - timedelta(minutes=5))
    state.solar = SimpleNamespace(feedinpower=1229.0)
    state.priority_config.pv_ueberschuss = SimpleNamespace(
        einspeisung_min_watt=500.0)
    set_func = AsyncMock(return_value=True)
    ergebnis, mock = await _run(state, set_func=set_func)
    assert ergebnis is False
    mock.assert_not_awaited()
    assert "Min. Pause" in (state.control.blocking_reason or "")
    assert getattr(state.control, "pv_ungenutzt_seit", None) is not None
    assert state.control.pv_ungenutzt_episoden == 1
    assert state.control.pv_ungenutzt_einspeisung_w == 1229.0


@pytest.mark.asyncio
async def test_mindestpause_ohne_einspeisung_kein_indikator():
    now = datetime.now(TZ)
    state = _state(off_time=now - timedelta(minutes=5))
    state.solar = SimpleNamespace(feedinpower=200.0)
    state.priority_config.pv_ueberschuss = SimpleNamespace(
        einspeisung_min_watt=500.0)
    ergebnis, mock = await _run(state, set_func=AsyncMock(return_value=True))
    assert ergebnis is False
    mock.assert_not_awaited()
    assert getattr(state.control, "pv_ungenutzt_seit", None) is None


@pytest.mark.asyncio
async def test_erfolgreicher_start_beendet_pv_ungenutzt_episode():
    """Mit dem Start wird die Episode beendet und die Dauer akkumuliert."""
    now = datetime.now(TZ)
    state = _state(off_time=now - timedelta(minutes=30))
    state.solar = SimpleNamespace(feedinpower=1229.0)
    state.priority_config.pv_ueberschuss = SimpleNamespace(
        einspeisung_min_watt=500.0)
    state.control.pv_ungenutzt_seit = now - timedelta(minutes=10)
    state.control.pv_ungenutzt_einspeisung_w = 1229.0
    state.control.pv_ungenutzt_minuten_gesamt = 0.0
    ergebnis, _ = await _run(state, set_func=AsyncMock(return_value=True))
    assert ergebnis is True
    assert state.control.pv_ungenutzt_seit is None
    assert state.control.pv_ungenutzt_einspeisung_w is None
    assert state.control.pv_ungenutzt_minuten_gesamt == pytest.approx(
        10.0, abs=0.5)


@pytest.mark.asyncio
async def test_neustartsperre_blockiert():
    now = datetime.now(TZ)
    state = _state(lockout=now + timedelta(minutes=5))
    set_func = AsyncMock(return_value=True)
    ergebnis, mock = await _run(state, set_func=set_func)
    assert ergebnis is False
    mock.assert_not_awaited()
    assert "Neustartsperre" in (state.control.blocking_reason or "")


@pytest.mark.asyncio
async def test_kein_startwunsch():
    state = _state(soll=False)
    set_func = AsyncMock(return_value=True)
    ergebnis, mock = await _run(state, set_func=set_func)
    assert ergebnis is False
    mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_antizipation_blockiert():
    # start_vorhersage aktiv, kleiner Hub (1 K) gegen 60 min Mindestlaufzeit.
    state = _state(start_vorhersage=True)
    set_func = AsyncMock(return_value=True)
    ergebnis, mock = await _run(
        state, regelfuehler=40.0, ausschaltpunkt=41.0, set_func=set_func
    )
    assert ergebnis is False
    mock.assert_not_awaited()
    assert "Start-Antizipation" in (state.control.blocking_reason or "")


@pytest.mark.asyncio
async def test_boiler_max_naehe_2zonen_blockiert():
    # Unten UND mittig nahe am Limit -> Start gesperrt.
    state = _state(t_unten=47.0, t_mittig=47.0, t_oben=40.0)
    set_func = AsyncMock(return_value=True)
    ergebnis, mock = await _run(state, set_func=set_func)
    assert ergebnis is False
    mock.assert_not_awaited()
    assert "Boiler-Max-Naehe" in (state.control.blocking_reason or "")


@pytest.mark.asyncio
async def test_boiler_max_naehe_2zonen_ausnahme_startet():
    # Unten nahe, mittig kalt -> 2-Zonen-Ausnahme: Start erlaubt.
    state = _state(t_unten=47.0, t_mittig=40.0, t_oben=40.0)
    set_func = AsyncMock(return_value=True)
    ergebnis, mock = await _run(state, set_func=set_func)
    assert ergebnis is True
    mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_boiler_max_naehe_max_modus_blockiert():
    # Im max-Modus zaehlt der heisseste Fuehler: unten nahe + max -> blockiert,
    # obwohl mittig kalt ist (keine 2-Zonen-Ausnahme).
    state = _state(t_unten=47.0, t_mittig=40.0, t_oben=40.0, boiler_max_fuehler="max")
    set_func = AsyncMock(return_value=True)
    ergebnis, mock = await _run(state, set_func=set_func)
    assert ergebnis is False
    mock.assert_not_awaited()
    assert "Boiler-Max-Naehe" in (state.control.blocking_reason or "")


@pytest.mark.asyncio
async def test_nacht_cutoff_setzt_den_sperrgrund(monkeypatch):
    """Befund 14.12.2026: Der Nachtabschaltungs-Zweig war toter Code - der
    Start wurde zwar verhindert, `blocking_reason` blieb aber veraltet/leer.
    Jetzt steht der Cutoff-Grund sichtbar in der Statuszeile."""
    state = _state()
    state.priority_config.notfallschutz.bis_uhr = 22
    # Netz-Start (volle Mindestlaufzeit 60 min): mit PV/Batterie-Quelle gilt
    # die kurze PV-Schutzzeit (10 min) - die passt noch vor den Cutoff.
    state.control.source_current = "Netz"
    now = datetime(2026, 11, 28, 21, 40, tzinfo=TZ)
    monkeypatch.setattr(pcl, "_now_for_state", lambda _s: now)
    set_func = AsyncMock(return_value=True)
    ergebnis, mock = await _run(state, set_func=set_func)
    assert ergebnis is False
    mock.assert_not_awaited()
    assert "Nachtabschaltung" in (state.control.blocking_reason or ""), (
        state.control.blocking_reason)


@pytest.mark.asyncio
async def test_fehlgeschlagener_hardware_start_setzt_grund():
    """Liefert set_kompressor_status False (GPIO/Sicherheitspruefung), muss
    der Grund sichtbar sein - vorher blieb blocking_reason unveraendert."""
    state = _state()
    set_func = AsyncMock(return_value=False)
    ergebnis, mock = await _run(state, set_func=set_func)
    assert ergebnis is False
    mock.assert_awaited_once()
    assert "Einschalten fehlgeschlagen" in (state.control.blocking_reason or ""), (
        state.control.blocking_reason)
    assert state.control._pending_start_rule is None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])