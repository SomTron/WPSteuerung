"""LCD-Haertung: ein haengender I2C-Write darf die Hauptschleife nie stoppen.

Befund 07.12.2026: 121 min ohne Log-/CSV-Zeile nach der ersten Statuszeile
ohne Neustart-Marker. Der synchrone write_lcd()-Aufruf in
log_system_state() war die einzige Stelle mit exakt diesem Bild.
"""
import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

import main


def _state():
    return SimpleNamespace(
        sensors=SimpleNamespace(t_oben=50.0, t_mittig=40.0, t_unten=30.0, t_verd=12.0),
        control=SimpleNamespace(
            kompressor_ein=False,
            aktueller_einschaltpunkt=42.0,
            aktueller_ausschaltpunkt=48.0,
            blocking_reason=None,
            active_rule_name="Einspeisung",
            previous_modus="Einspeisung",
        ),
        solar=SimpleNamespace(
            acpower=0.0, pv_erzeugung=0.0, feedinpower=0.0, soc=50.0,
            last_api_call=None,
        ),
        clock=None,
        local_tz=None,
    )


@pytest.fixture(autouse=True)
def _lcd_zustand_zuruecksetzen(monkeypatch):
    monkeypatch.setattr(main, "_lcd_fehler_zaehler", 0)
    monkeypatch.setattr(main, "_lcd_pause_bis_mono", None)
    monkeypatch.setattr(main, "LCD_WRITE_TIMEOUT_SEC", 0.3)
    monkeypatch.setattr(main, "LCD_FEHLER_BIS_PAUSE", 3)
    monkeypatch.setattr(main, "LCD_PAUSE_NACH_FEHLERN_SEC", 300)
    yield
    # Haengende Test-Threads loesen; Lock freigeben, damit Folge-Tests sauber sind.
    if main._lcd_schreib_lock.locked():
        main._lcd_schreib_lock.release()


def _log_umgebung(monkeypatch, tmp_path, write_lcd):
    monkeypatch.setattr(main, "check_log_throttle", lambda *a, **k: True)
    monkeypatch.setattr(main, "hardware_manager", SimpleNamespace(write_lcd=write_lcd))
    monkeypatch.setattr(main, "HEIZUNGSDATEN_CSV", str(tmp_path / "heiz.csv"))
    monkeypatch.setattr(main, "build_heizungsdaten_zeile", lambda s: ["1", "2"])
    monkeypatch.setattr(main, "write_last_state_snapshot", lambda s: None)


@pytest.mark.asyncio
async def test_haengender_lcd_blockiert_csv_nicht(monkeypatch, tmp_path):
    """Regression 07.12.: write_lcd haengt ewig -> Timeout, CSV laeuft trotzdem."""
    freigabe = threading.Event()

    def haengend(*_args):
        freigabe.wait(timeout=30)
        return True

    _log_umgebung(monkeypatch, tmp_path, haengend)
    start = time.monotonic()
    try:
        await main.log_system_state(_state())
    finally:
        freigabe.set()
    assert time.monotonic() - start < 5.0
    csv_text = (tmp_path / "heiz.csv").read_text(encoding="utf-8")
    assert "1,2" in csv_text


@pytest.mark.asyncio
async def test_lcd_fehler_ruft_csv_trotz_exception(monkeypatch, tmp_path):
    """Exception im LCD-Write wird geschluckt; CSV-Schreiben laeuft weiter."""
    def kaputt(*_args):
        raise OSError("I2C kaputt")

    _log_umgebung(monkeypatch, tmp_path, kaputt)
    await main.log_system_state(_state())
    assert "1,2" in (tmp_path / "heiz.csv").read_text(encoding="utf-8")
    assert main._lcd_fehler_zaehler == 1


@pytest.mark.asyncio
async def test_lcd_pause_nach_drei_fehlern(monkeypatch, tmp_path):
    """Nach LCD_FEHLER_BIS_PAUSE Fehlern wird das Display pausiert (kein Aufruf)."""
    aufrufe = []

    def immer_falsch(*args):
        aufrufe.append(args)
        return False

    _log_umgebung(monkeypatch, tmp_path, immer_falsch)
    for _ in range(3):
        await main.log_system_state(_state())
    assert len(aufrufe) == 3
    assert main._lcd_pause_bis_mono is not None
    # Naechster Durchlauf: Pause aktiv -> kein weiterer Write-Versuch.
    await main.log_system_state(_state())
    assert len(aufrufe) == 3


@pytest.mark.asyncio
async def test_lcd_erfolg_setzt_fehlerzaehler_zurueck(monkeypatch, tmp_path):
    """Erfolgreicher Write (True/None) loescht die Fehlerhistorie."""
    def ok(*_args):
        return True

    _log_umgebung(monkeypatch, tmp_path, ok)
    monkeypatch.setattr(main, "_lcd_fehler_zaehler", 2)
    await main.log_system_state(_state())
    assert main._lcd_fehler_zaehler == 0
    assert main._lcd_pause_bis_mono is None


@pytest.mark.asyncio
async def test_kein_paralleler_lcd_write_bei_gehaltenem_lock(monkeypatch):
    """Haelt ein frueherer (haengender) Write den Lock, wird uebersprungen."""
    monkeypatch.setattr(main, "hardware_manager",
                        SimpleNamespace(write_lcd=lambda *a: True))
    main._lcd_schreib_lock.acquire()
    try:
        await asyncio.wait_for(
            main._schreibe_lcd_sicher(_state(), ["a", "b", "c", "d"]),
            timeout=2.0,
        )
    finally:
        main._lcd_schreib_lock.release()
