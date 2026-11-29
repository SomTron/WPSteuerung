"""Tests fuer den Prometheus-Metrik-Endpunkt (/metrics)."""
import os
import sys
from types import SimpleNamespace

import pytz

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import api  # noqa: E402
import api_health  # noqa: E402


def _state():
    return SimpleNamespace(
        local_tz=pytz.timezone("Europe/Berlin"),
        clock=None,
        loop_heartbeat=None,
        last_data_update_ok=True,
        last_state_write_ok=True,
        last_control_success=None,
        last_sensor_success=None,
        last_status_snapshot_at=None,
        last_state_write_error=None,
        kompressor_verification_error_count=0,
        sensors=SimpleNamespace(t_oben=42.0, t_mittig=41.0, t_unten=40.0,
                                t_verd=-2.0, t_boiler=41.0),
        solar=SimpleNamespace(soc=50.0, feedinpower=100.0, pv_erzeugung=200.0,
                              hausverbrauch=300.0, batpower=0.0),
        control=SimpleNamespace(kompressor_ein=True, notaus_aktiv=False,
                                consecutive_control_errors=0),
    )


def test_metrics_format_und_felder(monkeypatch, tmp_path):
    monkeypatch.setattr(api, "shared_state", _state())
    monkeypatch.setattr(api, "HEIZUNGSDATEN_CSV", str(tmp_path / "fehlt.csv"))
    # SD-Pruefung (Schreibtest) im Test ueberspringen - hermetisch + schnell.
    monkeypatch.setattr(api_health, "_sd_karten_status", lambda: {"sd_ok": True})
    monkeypatch.setattr(api, "_ENTSCHEIDUNGEN_KPI_CACHE",
                        {"zeit": None, "entscheidungen": [], "kpi": {"strom_kwh": 1.5}})
    api._STATUS_DAUER_BUFFER.clear()

    resp = api.metrics()
    text = resp.body.decode("utf-8")

    assert "wps_compressor_ein 1" in text
    assert "wps_notaus_aktiv 0" in text
    assert "wps_temp_oben_c 42.0" in text
    assert "wps_soc_percent 50.0" in text
    assert "wps_feedin_watt 100.0" in text
    assert "wps_kpi_strom_kwh 1.5" in text
    # Prometheus-Format: jede nicht-Kommentar-Zeile hat genau 2 Tokens.
    for line in text.splitlines():
        if line and not line.startswith("#"):
            assert len(line.split()) == 2, line


def test_metrics_ohne_state_antwortet(monkeypatch):
    """Ohne State muss /metrics trotzdem antworten (Health-Status entfaellt)."""
    monkeypatch.setattr(api, "shared_state", None)
    resp = api.metrics()
    assert resp.status_code == 200
    assert isinstance(resp.body.decode("utf-8"), str)