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
    monkeypatch.setattr(main, "_lcd_fehler_fenster_start_mono", None)
    monkeypatch.setattr(main, "_lcd_pause_bis_mono", None)
    monkeypatch.setattr(main, "_lcd_warnung_zuletzt_mono", None)
    monkeypatch.setattr(main, "_lcd_letzter_write_mono", None)
    monkeypatch.setattr(main, "_lcd_pause_reset_noetig", False)
    monkeypatch.setattr(main, "_lcd_bus_resets", 0)
    monkeypatch.setattr(main, "_lcd_reinits", 0)
    monkeypatch.setattr(main, "LCD_WRITE_TIMEOUT_SEC", 0.3)
    monkeypatch.setattr(main, "LCD_FEHLER_BIS_PAUSE", 3)
    monkeypatch.setattr(main, "LCD_PAUSE_NACH_FEHLERN_SEC", 300)
    monkeypatch.setattr(main, "LCD_FEHLER_FENSTER_SEC", 600)
    monkeypatch.setattr(main, "LCD_WARNUNG_DROSSEL_SEC", 300)
    monkeypatch.setattr(main, "LCD_MIN_WRITE_SEC", 0.0)
    monkeypatch.setattr(main, "LCD_BUS_RESET_SEC", 3600)
    for task in list(main._lcd_watch_tasks):
        task.cancel()
    main._lcd_watch_tasks.clear()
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
    """Erfolgreicher Write (True/None) loescht die Fehlerhistorie NICHT mehr.

    Regression 13.12.2026: Sporadische I2C-Haenger (15:16/15:23) fallen
    einzeln aus, dazwischen schreibt das Display normal. Der alte Code
    nullte den Zaehler bei jedem Erfolg - die Pause griff nie und jede
    Haenger-Warnung kam ungedrosselt. Jetzt: Fehlerzaehler im Fenster,
    Erfolg laesst ihn stehen (nur das Fenster-Fenster laeuft ab)."""
    def ok(*_args):
        return True

    _log_umgebung(monkeypatch, tmp_path, ok)
    monkeypatch.setattr(main, "_lcd_fehler_zaehler", 2)
    monkeypatch.setattr(main, "_lcd_fehler_fenster_start_mono", 0.0)
    await main.log_system_state(_state())
    # Erfolg darf die Historie nicht loeschen (Fenster laeuft noch).
    assert main._lcd_fehler_zaehler == 2
    assert main._lcd_pause_bis_mono is None


@pytest.mark.asyncio
async def test_lcd_sporadische_fehler_pausieren_trotz_erfolge(monkeypatch, tmp_path):
    """Haenger, Erfolg, Haenger, Erfolg, Haenger -> Pause (Fix 13.12.)."""
    zustand = {"n": 0}

    def flaky(*_args):
        zustand["n"] += 1
        # Pattern: fail, ok, fail, ok, fail -> 3 Fehler im Fenster.
        return zustand["n"] % 2 == 0

    _log_umgebung(monkeypatch, tmp_path, flaky)
    for _ in range(5):
        await main.log_system_state(_state())
    assert main._lcd_pause_bis_mono is not None


@pytest.mark.asyncio
async def test_lcd_timeout_warnung_wird_gedrosselt(monkeypatch, tmp_path, caplog):
    """Zwei Haenger hintereinander -> nur eine Timeout-Warnung im Log."""
    import logging as _logging

    freigabe = threading.Event()

    def haengend(*_args):
        freigabe.wait(timeout=30)
        return True

    _log_umgebung(monkeypatch, tmp_path, haengend)
    monkeypatch.setattr(main, "LCD_WRITE_TIMEOUT_SEC", 0.05)
    try:
        with caplog.at_level(_logging.WARNING):
            await main.log_system_state(_state())
            await main.log_system_state(_state())
    finally:
        freigabe.set()
    treffer = [r for r in caplog.records
               if "LCD-Write nach" in r.getMessage()]
    assert len(treffer) == 1, [r.getMessage() for r in caplog.records]


@pytest.mark.asyncio
async def test_vollrefresh_nutzt_laengere_deadline(monkeypatch, caplog):
    """Ein langsamer, aber erfolgreicher Full-Refresh loest kein Timeout aus."""
    import logging as _logging

    def slow_write(*_args):
        time.sleep(0.1)
        return True

    manager = SimpleNamespace(
        write_lcd=slow_write,
        _lcd_vollrefresh_noetig=True,
    )
    monkeypatch.setattr(main, "hardware_manager", manager)
    monkeypatch.setattr(main, "LCD_WRITE_TIMEOUT_SEC", 0.05)
    monkeypatch.setattr(main, "LCD_FULL_REFRESH_TIMEOUT_SEC", 0.2)
    with caplog.at_level(_logging.WARNING):
        await main._schreibe_lcd_sicher(_state(), ["a", "b", "c", "d"])
        await asyncio.gather(*list(main._lcd_watch_tasks))
    assert not [r for r in caplog.records if "LCD-Write nach" in r.getMessage()]


@pytest.mark.asyncio
async def test_vollrefresh_blockiert_hauptschleife_nicht(monkeypatch):
    freigabe = threading.Event()

    def slow_write(*_args):
        freigabe.wait(timeout=2)
        return True

    manager = SimpleNamespace(
        write_lcd=slow_write,
        _lcd_vollrefresh_noetig=True,
    )
    monkeypatch.setattr(main, "hardware_manager", manager)
    monkeypatch.setattr(main, "LCD_FULL_REFRESH_TIMEOUT_SEC", 0.5)
    try:
        await asyncio.wait_for(
            main._schreibe_lcd_sicher(_state(), ["a", "b", "c", "d"]),
            timeout=0.1,
        )
        assert not freigabe.is_set()
    finally:
        freigabe.set()
    await asyncio.gather(*list(main._lcd_watch_tasks))


@pytest.mark.asyncio
async def test_lcd_bus_erholung_nach_pause(monkeypatch, tmp_path):
    """Nach einer Pause wird das LCD neu initialisiert, bevor wieder
    geschrieben wird. KEIN GPIO-Bus-Bit-Banging mehr (Review 15.12.2026:
    RPi.GPIO.setup() schaltet die Pin-Funktion auf GPIO und nimmt dem
    Kernel-I2C die Pins - der Bus waere bis zum Neustart tot)."""
    reihenfolge = []

    def reinit():
        reihenfolge.append("reinit")
        return True

    def schreiben(*_args):
        reihenfolge.append("write")
        return True

    manager = SimpleNamespace(write_lcd=schreiben, reinitialisiere_lcd=reinit)
    monkeypatch.setattr(main, "hardware_manager", manager)
    monkeypatch.setattr(main, "_lcd_pause_reset_noetig", True)
    monkeypatch.setattr(main, "_lcd_reinits", 0)
    await main._schreibe_lcd_sicher(_state(), ["a", "b", "c", "d"])
    assert reihenfolge[:2] == ["reinit", "write"]
    assert main._lcd_reinits == 1
    assert main._lcd_pause_reset_noetig is False


@pytest.mark.asyncio
async def test_lcd_timeout_warnung_nennt_fortschritt(monkeypatch, caplog):
    """Die Timeout-Warnung nennt den haengenden Schritt (Zeile/Zeichen) -
    Diagnose statt 'I2C haengt?' (Review 15.12.2026)."""
    import logging as _logging

    freigabe = threading.Event()

    def haengend(*_args):
        freigabe.wait(timeout=30)
        return True

    manager = SimpleNamespace(
        write_lcd=haengend, _lcd_fortschritt="Zeile 2, Zeichen 4-7",
        _lcd_letzter_fehler="")
    monkeypatch.setattr(main, "hardware_manager", manager)
    monkeypatch.setattr(main, "LCD_WRITE_TIMEOUT_SEC", 0.05)
    try:
        with caplog.at_level(_logging.WARNING):
            await main._schreibe_lcd_sicher(_state(), ["a", "b", "c", "d"])
    finally:
        freigabe.set()
    treffer = [r.getMessage() for r in caplog.records
               if "LCD-Write nach" in r.getMessage()]
    assert treffer, [r.getMessage() for r in caplog.records]
    assert "Zeile 2, Zeichen 4-7" in treffer[0], treffer[0]


@pytest.mark.asyncio
async def test_lcd_min_write_abstand_ueberspringt_zu_fruehen_write(monkeypatch, tmp_path):
    """Zu fruehe Writes werden uebersprungen (Mindest-Schreibabstand):
    unveraenderte Anzeige bleibt stehen, kein I2C-Verkehr."""
    aufrufe = []

    def schreiben(*_args):
        aufrufe.append(1)
        return True

    _log_umgebung(monkeypatch, tmp_path, schreiben)
    monkeypatch.setattr(main, "LCD_MIN_WRITE_SEC", 60.0)
    await main.log_system_state(_state())
    await main.log_system_state(_state())
    assert len(aufrufe) == 1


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
