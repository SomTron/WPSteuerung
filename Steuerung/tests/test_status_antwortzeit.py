"""Tests fuer die /status-Antwortzeit-Diagnose (P95, Backlog-Punkt 2).

Die Kennzahl soll "langsam" sichtbar machen, BEVOR die Warnschwelle reisst:
P95 statt nur Einzelwarnung. Ausserdem muss sie im /health-Diagnosebericht
auftauchen.
"""
import os
import sys
from datetime import datetime
from types import SimpleNamespace

import pytest
import pytz

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import api  # noqa: E402


@pytest.fixture(autouse=True)
def _leerer_puffer():
    api._STATUS_DAUER_BUFFER.clear()
    yield
    api._STATUS_DAUER_BUFFER.clear()


def test_kennzahl_ist_leer_zunaechst():
    k = api._status_antwortzeit_kennzahl()
    assert k["messungen"] == 0
    assert k["p95_ms"] is None
    assert k["max_ms"] is None
    assert k["letzte_ms"] is None
    # Schwellen werden immer mitgeliefert (Einordnung ohne Server-Kenntnis).
    assert k["warnschwelle_ms"] == api._SLOW_RESPONSE_SCHWELLE_MS
    assert k["timeout_ms"] == api.WEBAPP_STATUS_TIMEOUT_SEC * 1000.0


def test_p95_robust_gegen_einzelnen_ausreisser():
    # 19x 100 ms, 1x 5000 ms (z. B. Cache-Miss nach Deploy). P95 darf nicht
    # auf den Ausreisser springen - genau das ist der Unterschied zur
    # Einzelwarnung.
    for _ in range(19):
        api._erfasse_antwortzeit("/status", 100.0)
    api._erfasse_antwortzeit("/status", 5000.0)

    k = api._status_antwortzeit_kennzahl()
    assert k["messungen"] == 20
    assert k["p95_ms"] == 100.0
    assert k["max_ms"] == 5000.0
    assert k["min_ms"] == 100.0
    assert k["letzte_ms"] == 5000.0


def test_ringspeicher_ist_begrenzt():
    for i in range(api._STATUS_DAUER_MAX + 25):
        api._erfasse_antwortzeit("/status", float(i))
    k = api._status_antwortzeit_kennzahl()
    assert k["messungen"] == api._STATUS_DAUER_MAX
    assert k["fenster"] == api._STATUS_DAUER_MAX


def test_melde_langsame_antwort_erfasst_messwert(monkeypatch):
    # Unterhalb der Warnschwelle: keine Warnung, aber der Messwert landet im
    # Puffer (damit die P95-Kennzahl ihn sieht).
    monkeypatch.setattr(api, "_WAERMT_VOR", False)
    api._melde_langsame_antwort("/status", 250.0)
    k = api._status_antwortzeit_kennzahl()
    assert k["messungen"] == 1
    assert k["letzte_ms"] == 250.0


def test_waermen_erfasst_keinen_messwert(monkeypatch):
    # Beim Vorwaermen ist die Dauer gross und gewollt - sie darf die P95 nicht
    # verzerren.
    monkeypatch.setattr(api, "_WAERMT_VOR", True)
    api._melde_langsame_antwort("/status", 10_000.0)
    assert api._status_antwortzeit_kennzahl()["messungen"] == 0


def test_health_enthaelt_antwortzeit_kennzahl(monkeypatch):
    state = SimpleNamespace(
        local_tz=pytz.timezone("Europe/Berlin"),
        clock=None,
        loop_heartbeat=datetime.now(pytz.timezone("Europe/Berlin")),
        control=SimpleNamespace(consecutive_control_errors=0, notaus_aktiv=False),
        last_data_update_ok=True,
        last_state_write_ok=True,
        last_control_success=None,
        last_sensor_success=None,
        last_status_snapshot_at=None,
        last_state_write_error=None,
        kompressor_verification_error_count=0,
        sensors=SimpleNamespace(),
        solar=SimpleNamespace(),
        stats=SimpleNamespace(),
    )
    monkeypatch.setattr(api, "shared_state", state)
    monkeypatch.setattr(api, "HEIZUNGSDATEN_CSV", "fehlt.csv")
    api._erfasse_antwortzeit("/status", 250.0)

    result = api.health_status()
    assert "status_antwortzeit" in result
    assert result["status_antwortzeit"]["letzte_ms"] == 250.0
    assert result["status_antwortzeit"]["messungen"] == 1