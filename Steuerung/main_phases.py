"""Main-Loop-Phasen (aus main.py ausgelagert).

Jede Phase ist bewusst klein und isoliert: ein Fehler in einer optionalen
Phase (Daten, periodisch, API-Health, Logging) darf die sicherheitskritische
Regelphase nie blockieren. Die Phasen greifen fuer die eigentliche Arbeit zur
Laufzeit auf ``main.<name>`` zu (update_system_data, run_logic_step,
set_kompressor_status, ...), damit die ``patch.object(main, ...)``-Tests
wirksam bleiben.
"""
import logging

import main
import start_stop_watchdog


async def _run_data_phase(session, state) -> bool:
    """Sensor-/Solar-Update isoliert ausfuehren; niemals Control ueberspringen."""
    try:
        await main.update_system_data(session, state, refresh_solar=False)
        state.last_data_update_ok = True
        state.last_sensor_success = main._state_now(state)
        return True
    except Exception:
        logging.exception("Fehler in der Daten-Update-Phase")
        main._markiere_sensor_update_fehler(state)
        return False


async def _run_periodic_phase(session, state, last_vpn_check):
    """VPN/Forecast und weitere optionale Aufgaben duerfen Control nicht blockieren."""
    try:
        return await main.check_periodic_tasks(session, state, last_vpn_check)
    except Exception:
        logging.exception("Fehler in der periodischen Aufgabenphase")
        return last_vpn_check


async def _run_api_health_phase(session, state) -> None:
    """API-Health ist Diagnose und niemals Teil des sicherheitskritischen Pfads."""
    try:
        now_local = main._state_now(state)
        letzte_warnung = getattr(state, "_last_api_health_warning", None)
        faellig = (
            letzte_warnung is None
            or (now_local - letzte_warnung).total_seconds() >= 600
        )
    except Exception:
        faellig = True
    if not faellig:
        return
    try:
        await main.check_api_health(session, state)
    except Exception:
        logging.exception("Fehler im API-Health-Check")
    try:
        state._last_api_health_warning = main._state_now(state)
    except Exception:
        logging.debug("API-Health-Zeitstempel konnte nicht gespeichert werden", exc_info=True)


async def _run_control_phase(session, state, data_update_ok: bool, befehle=None) -> None:
    """Regelung ausfuehren und bei unerwarteten Regelfehlern fail-safe ausschalten."""
    if not data_update_ok:
        state.control.blocking_reason = "Sensor-Update fehlgeschlagen"
        if getattr(state.control, "kompressor_ein", False):
            try:
                await main.set_kompressor_status(
                    state, False, force=True, end_grund="sensor_update_fehler"
                )
            except Exception:
                logging.exception("Fail-safe-Ausschalten nach Sensor-Update-Fehler fehlgeschlagen")
        return
    try:
        await main.run_logic_step(session, state, learning_engine=state.learning_engine,
                            befehle=befehle)
        state.control.consecutive_control_errors = 0
        state.last_control_success = main._state_now(state)
    except Exception:
        state.control.consecutive_control_errors = (
            getattr(state.control, "consecutive_control_errors", 0) + 1
        )
        state.control.manual_force_on_pending = False
        state.control.blocking_reason = "Regelungsfehler"
        logging.exception(
            "Fehler in der sicherheitskritischen Regelphase (%d aufeinanderfolgende Fehler)",
            state.control.consecutive_control_errors,
        )
        if getattr(state.control, "kompressor_ein", False):
            try:
                await main.set_kompressor_status(
                    state, False, force=True, end_grund="regelungsfehler"
                )
            except Exception:
                logging.exception("Fail-safe-Ausschalten nach Regelungsfehler fehlgeschlagen")

    # Start-/Stopp-Watchdog: erkennt einen "haengenden" Kompressor (EIN, aber
    # keine Temperaturänderung ueber WPS_WATCHDOG_MIN_MIN). Rein lesend und
    # defensiv - er greift nie in die Regelung ein und wirft nie.
    try:
        start_stop_watchdog.pruefe_start_stop(state)
    except Exception:
        logging.debug("Start/Stopp-Watchdog fehlgeschlagen", exc_info=True)


async def _run_logging_phase(state) -> None:
    """Diagnose-/CSV-Logging isoliert; ein Fehler darf die Regelung nie stoppen."""
    try:
        await main.log_system_state(state)
    except Exception:
        logging.exception("Fehler in der Logging-/CSV-Phase")


async def _run_status_snapshot_phase(state) -> None:
    """API liest nur aus einem konsistenten Snapshot des aktuellen Loops."""
    try:
        state.last_status_snapshot_at = main._state_now(state)
        main.update_status_snapshot(state)
    except Exception:
        logging.exception("Status-Snapshot konnte nicht aktualisiert werden")