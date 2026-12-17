"""Hauptmodul der WPSteuerung.

Enthaelt den Main-Loop, die Regelungs-Orchestrierung und die
Initialisierung aller Subsysteme.
"""
# Startfehler-Meldung ZUERST: scheitert spaeter ein Import (Befund 30.11.2026),
# steht der Traceback sonst nur im Journal - das Programmlog und Telegram
# existieren dann noch nicht. Nur Standardbibliothek; darf nie selbst stoeren.
try:
    import startfehler_meldung
    startfehler_meldung.installiere_excepthook()
except Exception:  # noqa: BLE001
    startfehler_meldung = None

import asyncio
from collections import deque

import logging
import threading
import signal
from queue import Empty, Full, Queue
import uvicorn
import aiofiles
# aiofiles.os ist KEIN Unterpaket: ohne diesen Import waere `aiofiles.os`
# erst beim Aufruf ein AttributeError (ASYNC240-Fix).
import aiofiles.os
import os
import sys
from datetime import datetime, timedelta, date

# BEFUND 30.11.2026: Start per `python main.py` (systemd) laeuft unter dem
# Modulnamen `__main__`. main_state_io/main_phases/main_diagnose machen aber
# `import main` - Python lud main.py dann ein ZWEITES Mal als `main`, das
# wiederum `from main_state_io import ...` auf ein halb initialisiertes
# Modul machte: ImportError noch VOR dem Logging-Setup (nur im Journal,
# Restart-Schleife, nichts im Programmlog). Selbst ohne Fehler haetten zwei
# Modulkopien getrennte Globals (state, hardware_manager) gehabt.
# Der Alias sorgt dafuer, dass `import main` das laufende Modul liefert.
if __name__ == "__main__":
    sys.modules.setdefault("main", sys.modules["__main__"])

# Modules
from config_manager import ConfigManager
import notaus
from state import State
from sensors import SensorManager
import hardware as hardware_mod
from hardware import HardwareManager
from hardware_mock import MockHardwareManager
from hardware_actuator import CompressorActuator
from atomic_io import atomic_write_text  # noqa: F401  (von main_state_io ueber main.atomic_write_text genutzt; Tests patchen ihn hier)
from clock import Clock, now_for
from logging_config import setup_logging
from solax import get_solax_data
import control_logic
from solar_stale_alarm import (
    _melde_solar_ausfall,
    _solar_ausfall_zurueck_melden,
)
# Re-Export: die Tests importieren die Lifecycle-Funktionen aus main.
from legionellen_lifecycle import (  # noqa: F401  (Re-Export fuer Aufrufer/Tests)
    _aktualisiere_legionellen_lifecycle,
    _beende_legionellenlauf_if_needed,
    _complete_legionellen_lifecycle,
    _legionellen_bedarf_wh,
)
import priority_control_logic as pcl
import code_revision  # noqa: F401  (von main_diagnose ueber main.code_revision genutzt)
from runtime_validation import (
    RuntimeContractError,
    validate_runtime_contract,
    validate_startup_dependencies,
)
import startup_diagnose
from telegram_handler import TelegramContext, telegram_task
from telegram_ui import send_welcome_message, escape_markdown
from telegram_api import start_healthcheck_task, create_robust_aiohttp_session
from vpn_manager import check_vpn_status
from api import app, erwaerme_auswertungen, init_api, update_status_snapshot  # noqa: F401  (update_status_snapshot von main_phases ueber main. genutzt)
from blocking_codes import (  # noqa: F401  (Re-Export fuer Aufrufer/Tests)
    INFO_BLOCKING_CODES,
    INFO_BLOCKING_MELDUNGEN as _INFO_MELDUNGEN,
    INFO_BLOCKING_FALLBACK as _INFO_FALLBACK,
    blocking_code as _blocking_code,
    normalisiere_sperrtext as _normalisiere_sperrtext,
)
import alert_throttle  # noqa: F401  (von main_diagnose ueber main.alert_throttle genutzt)
from utils import safe_timedelta, HEIZUNGSDATEN_CSV, EXPECTED_CSV_HEADER, check_and_fix_csv_header, rotiere_csv_monatlich
from learning_engine import LearningEngine
from weather_forecast import get_solar_forecast
from cycle_logging import CYCLE_CSV, begin_cycle, ensure_cycle_csv, finish_cycle, update_cycle_maxima
from legionellen_plan import clear_plan, load_plan, save_plan
from legionellen_zustand import load_abschluss
from energy_source import (
    batterie_entladung_watt,
    batterie_ladung_watt,
    classify_energy_source,
    hausverbrauch_watt,
    pv_erzeugung_watt,
    pv_ueberschuss_watt,
)
from logic_utils import (
    check_log_throttle,
    evaluate_sommer_modus,
    normalize_forecast_wh_qm,
    SOMMER_AKTIVIERT, SOMMER_DEAKTIVIERT_PROGNOSE, SOMMER_DEAKTIVIERT_DATEN,
)
from constants import (
    VPN_CHECK_INTERVAL_SEC,
    FORECAST_UPDATE_INTERVAL_HOURS,
    FORECAST_RETRY_INTERVAL_MIN,
    MAIN_LOOP_INTERVAL_SEC,
    COMPRESSOR_VERIFICATION_ERROR_THRESHOLD,
    SOLAR_DATA_ALTER_WARNUNG_MIN,
    SOLAR_DATA_STALE_THRESHOLD_MIN,
    SOLAR_REFRESH_DEADLINE_SEC,
    SOLAR_REFRESH_INTERVAL_SEC,
    API_FEHLER_SCHWELLE,
    API_FEHLER_SCHWELLE_DEFAULT,
    MEMORY_LOG_INTERVAL_SEC,  # noqa: F401  (von main_diagnose ueber main. genutzt)
    RAM_KRITISCH_VERFUEGBAR_KB,  # noqa: F401  (von main_diagnose ueber main. genutzt)
    AUSWERTUNG_CACHE_REFRESH_SEC,
    LCD_WRITE_TIMEOUT_SEC,  # noqa: F401  (per monkeypatch in Tests steuerbar)
    LCD_FULL_REFRESH_TIMEOUT_SEC,  # noqa: F401
    LCD_PAUSE_NACH_FEHLERN_SEC,  # noqa: F401
    LCD_FEHLER_BIS_PAUSE,  # noqa: F401
    LCD_FEHLER_FENSTER_SEC,  # noqa: F401  (per monkeypatch in Tests steuerbar)
    LCD_WARNUNG_DROSSEL_SEC,  # noqa: F401
    LCD_MIN_WRITE_SEC,  # noqa: F401  (per monkeypatch in Tests steuerbar)
    LCD_BUS_RESET_SEC,  # noqa: F401 (per monkeypatch in Tests steuerbar)
)

# Global objects
config_manager = ConfigManager()
state = None
sensor_manager = None
hardware_manager = None
compressor_actuator = None
stop_event = threading.Event()

# Referenzen auf Hintergrund-Tasks halten (ohne Referenz können sie vom
# Garbage Collector eingesammelt werden, während sie noch laufen!)
background_tasks = []
control_command_queue: Queue = Queue(maxsize=16)


def _state_now(state):
    return now_for(state)


def _state_monotonic(state):
    clock = getattr(state, "clock", None)
    if isinstance(clock, Clock):
        return clock.monotonic()
    import time
    return time.monotonic()


def enqueue_control_command(command: str, params=None) -> None:
    """Thread-sichere Übergabe manueller API-Befehle an den Main-Loop."""
    try:
        control_command_queue.put_nowait((command, params or {}))
    except Full as exc:
        raise RuntimeError("Steuerbefehl-Queue ist voll") from exc


def _pop_control_commands():
    commands = []
    while True:
        try:
            commands.append(control_command_queue.get_nowait())
        except Empty:
            break
    return commands

def _melde_startfehler(phase, exc_info=None):
    """Meldet einen Start-/Absturzfehler ueber Healthcheck-/fail und Telegram.

    Unabhaengig vom Logging (das kann zu diesem Zeitpunkt fehlen) und je
    Fehler gedrosselt (siehe startfehler_meldung). Wirft nie.
    """
    try:
        if startfehler_meldung is None:
            return
        info = exc_info or sys.exc_info()
        if info and info[0] is not None:
            startfehler_meldung.melde_startfehler(*info, phase=phase)
    except Exception:  # noqa: BLE001
        logging.debug("Startfehler-Meldung fehlgeschlagen", exc_info=True)


def _log_task_exception(task):
    """Loggt unerwartete Fehler aus Hintergrund-Tasks (verhindert stillen Absturz)."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc:
        logging.error(
            f"Hintergrund-Task '{task.get_name()}' wurde mit Fehler beendet: {exc}",
            exc_info=exc,
        )

def handle_exit(signum, frame):
    # Wichtig: Hier bewusst KEIN sys.exit()!
    # SystemExit würde den finally-Block in main_loop überspringen
    # (GPIO-Cleanup und session.close() würden nie laufen).
    # Wir setzen nur das Stop-Event; der Loop beendet sich kontrolliert selbst.
    logging.info(f"Signal {signum} empfangen. Beende Programm...")
    stop_event.set()

async def notaus_ausloesen(state, grund="manuell", session=None):
    """Not-Aus: Kompressor aus, Steuerung aus, bis von Hand zurueckgesetzt.

    Reihenfolge ist bewusst gewaehlt:
      1. State-Flag SOFORT setzen, damit die Kontrollphase in diesem
         Durchlauf nichts mehr einschalten kann,
      2. Kompressor abschalten und das Ergebnis pruefen,
      3. Sperre auf die Platte schreiben,
      4. Telegram informieren,
      5. ``stop_event`` setzen -> der Main-Loop endet kontrolliert und der
         ``finally``-Block schaltet den GPIO ein zweites Mal aus.

    Schritt 1 vor 2 verhindert, dass zwischen Abschaltung und Sperre ein
    weiterer Regel-Durchlauf den Kompressor wieder einschaltet.
    """
    state.control.notaus_aktiv = True
    state.control.notaus_grund = str(grund)
    state.control.notaus_ts = notaus._jetzt()
    state.control.blocking_reason = f"NOT-AUS aktiv ({grund})"
    state.control._soll_einschalten = False
    state.control._soll_einschalten_bestaetigt = False
    state.control.manual_force_on_pending = False
    # Ein wartender Legionellen-Lifecycle darf nach einem Not-Aus nicht
    # weiterlaufen und den naechsten Zyklus einplanen.
    state.control.legionellen_started_at = None
    state.control.legionellen_completion_pending = False
    if getattr(state, "legionellen_aktiv", False):
        state.legionellen_aktiv = False
        state.legionellen_temp_override = None

    logging.critical(f"NOT-AUS ausgeloest ({grund}): schalte Kompressor aus")

    aus_ok = True
    try:
        aus_ok = await set_kompressor_status(
            state, False, force=True, end_grund="notaus"
        )
    except Exception:
        logging.exception("Not-Aus: Ausschalten threw eine Ausnahme")
        aus_ok = False
    if not aus_ok:
        # Kein stilles Scheitern: der Benutzer MUSS wissen, dass der
        # Kompressor moeglicherweise noch laeuft.
        logging.critical(
            "NOT-AUS: Kompressor-Ausschalten FEHLGESCHLAGEN - "
            "bitte Hardware und Relais manuell pruefen"
        )
        state.control.blocking_reason = (
            f"NOT-AUS aktiv, Ausschalten FEHLGESCHLAGEN ({grund})"
        )
    else:
        logging.critical(
            f"NOT-AUS: Kompressor aus (war_ein={state.control.kompressor_ein})"
        )

    # Sperre erst nach der Hardware-Abschaltung, damit sie nicht als
    # Argument dafuer taugt; die Hardware-Abschaltung ist nicht verhandelbar.
    if not notaus.notaus_setzen(grund):
        logging.critical(
            "NOT-AUS: Sperre nicht persistiert - nach einem Neustart heizt "
            "die Anlage wieder. Bitte 'notaus.lock' pruefen."
        )

    if session is not None and getattr(state, "bot_token", None):
        try:
            await control_logic.send_telegram_message(
                session,
                state.config.Telegram.CHAT_ID,
                "🛑 *NOT-AUS aktiv*\n"
                f"Grund: {grund}\n"
                f"Zeit: {state.control.notaus_ts}\n\n"
                f"Kompressor: {'aus' if aus_ok else 'AUSSCHALTEN FEHLGESCHLAGEN'}\n"
                "Die Steuerung heizt nicht mehr – auch Legionelle und\n"
                "Notfallschutz sind angehalten.\n\n"
                "*Wichtig:* Der Dienst beendet sich gleich, Telegram und\n"
                "WebApp sind dann offline. Diese Nachricht ist die letzte.\n"
                "Zum Wiederannehmen:\n"
                "  systemctl restart wpsteuerung\n"
                "  danach `notaus aus`",
                state.config.Telegram.BOT_TOKEN,
            )
        except Exception:
            logging.exception("Not-Aus: Telegram-Bestaetigung fehlgeschlagen")

    stop_event.set()
    return aus_ok


def _notaus_zustand_laden(state) -> bool:
    """Spiegelt eine vorhandene Sperrdatei in den State. True = gesperrt."""
    daten = notaus.notaus_daten()
    if daten is None:
        return False
    state.control.notaus_aktiv = True
    state.control.notaus_grund = daten.get("grund")
    state.control.notaus_ts = daten.get("ts")
    logging.critical(
        f"NOT-AUS gesetzt - die Steuerung bleibt gesperrt. "
        f"Grund: {state.control.notaus_grund}, Zeit: {state.control.notaus_ts}. "
        "Aufheben mit 'notaus aus' oder durch Loeschen von notaus.lock."
    )
    return True



def _record_hardware_change(state, now, status):
    """Zeichnet nur echte Hardware-Übergänge für den Taktschutz auf."""
    try:
        hist = getattr(state.control, "_hardware_wechsel_historie", None)
        if not isinstance(hist, deque):
            hist = deque(maxlen=32)
            state.control._hardware_wechsel_historie = hist
        cutoff = now - timedelta(hours=1)
        while hist and isinstance(hist[0][0], datetime) and hist[0][0] < cutoff:
            hist.popleft()
        hist.append((now, bool(status)))
    except Exception:
        logging.debug("Hardware-Wechselhistorie nicht aktualisierbar", exc_info=True)


async def _set_hardware_state(state, status: bool) -> bool:
    """Schreibt den Kompressor ausschließlich über den zentralen Aktuator."""
    global compressor_actuator
    if compressor_actuator is None or compressor_actuator.hardware is not hardware_manager:
        # Kompatibler Fallback für isolierte Tests vor setup_application().
        if hardware_manager is None:
            return False
        compressor_actuator = CompressorActuator(
            hardware_manager, getattr(state, "gpio_lock", None)
        )
    return await compressor_actuator.set_state(status)


async def set_kompressor_status(state, status, force=False, t_boiler_oben=None, end_grund=None):
    """
    Schaltet den Kompressor und aktualisiert den State sowie Statistiken.
    """
    now = _state_now(state)
    was_ein = state.control.kompressor_ein

    if status:
        # Bereits laufender Zyklus darf durch ein redundantes force_on weder
        # Laufzeit noch Start-Snapshot/Historieneintrag ueberschreiben.
        if was_ein:
            if force:
                if not await _set_hardware_state(state, True):
                    return False
            return True

        if not await _set_hardware_state(state, True):
            state.control.blocking_reason = "Kompressor-Einschalten fehlgeschlagen"
            return False
        state.control.kompressor_ein = True
        pending_rule = getattr(state.control, "_pending_start_rule", None)
        manual_rule = getattr(state.control, "_lauf_start_regel", None) == "API force_on"
        if manual_rule:
            state.control.source_at_start = "Manuell"
        else:
            state.control.source_at_start = (
                getattr(state.control, "source_at_start", None)
                or getattr(state.control, "_pending_start_source", None)
                or getattr(getattr(state, "solar", None), "energy_source", None)
                or pcl._aktuelle_quellenbezeichnung(state)
            )
        state.control.source_current = state.control.source_at_start
        if hasattr(state.control, "_legionellen_verify_checks"):
            state.control._legionellen_verify_checks.clear()
        if manual_rule or pending_rule:
            state.control._lauf_start_regel = (
                "API force_on" if manual_rule else pending_rule
            )
            state.control.effective_rule_name = state.control._lauf_start_regel
            state.control.active_rule_name = state.control._lauf_start_regel
        else:
            # BEFUND 04.10.2026: Ohne `pending_rule` blieb `active_rule_name`
            # auf dem WERT DES VORHERIGEN LAUFS stehen - der Zyklus-Log
            # (begin_cycle, eine Zeile weiter) liest genau dieses Feld fuer
            # `start_regel`. Im Zyklus-CSV stand dadurch die Regel des
            # vorherigen Laufs, waehrend die Regelbewertung eine andere
            # gefordert hatte. Da `_pending_start_rule` seit dem Fix in
            # `handle_compressor_on` zuverlaessig geleert wird, ist der
            # leere Fall der Regelfall und nicht die Ausnahme.
            #
            # Rueckfall: `requested_rule_name` ist die Forderung der
            # aktuellen Bewertung, danach der zuletzt bestaetigte Modus.
            start_regel = (
                getattr(state.control, "requested_rule_name", None)
                or getattr(state.control, "previous_modus", None)
            )
            state.control._lauf_start_regel = start_regel
            state.control.effective_rule_name = start_regel
            state.control.active_rule_name = start_regel
        _record_hardware_change(state, now, True)
        
        # Statistiken aktualisieren + Zyklus-ID je Kompressor-Lauf inkrementieren
        state.stats.last_compressor_on_time = now
        state.control.zyklus_id = getattr(state.control, 'zyklus_id', 0) + 1
        begin_cycle(state, now, state.control.zyklus_id)
        
        # Startwerte für Verifizierung speichern
        state.kompressor_verification_start_time = now
        state.kompressor_verification_start_t_verd = state.sensors.t_verd
        state.kompressor_verification_start_t_unten = state.sensors.t_unten
        state.kompressor_verification_last_check = None
        logging.info(f"Kompressor EIN (cycle={getattr(state.control, 'zyklus_id', '?')}) - Verifizierung gestartet (t_verd={state.sensors.t_verd}, t_unten={state.sensors.t_unten})")
        
        return True
    # Ausschalten
    if not was_ein:
        # Idempotenter manueller Off-Befehl: keine neue Pause, keine
        # Statistikänderung und kein künstliches Verlängern der Sperre.
        if force:
            return await _set_hardware_state(state, False)
        return True

    if not await _set_hardware_state(state, False):
        state.control.blocking_reason = "Kompressor-Ausschalten fehlgeschlagen"
        return False
    state.control.kompressor_ein = False
    _beende_legionellenlauf_if_needed(state, now, end_grund)
    state.control.effective_rule_name = None
    state.control.active_rule_name = None
    state.control.effective_source = None
    state.control._lauf_start_regel = None
    state.control.source_at_start = None
    # Zyklus beendet: Der Notfallschutz-Zustand gehoert zwingend zum Lauf.
    # Ohne Reset wuerde die naechste Hysterese-Auswertung einen bereits
    # beendeten Notfall-Lauf noch als "aktiv" fuehren und dann mit
    # Prio 110 den ERSTEN Lauf einer anderen Regel abwuergen.
    state.control.notfall_aktiv = False
    _record_hardware_change(state, now, False)
    
    # Statistiken nur bei einem echten Übergang EIN -> AUS aktualisieren.
    state.stats.last_compressor_off_time = now
    if was_ein and state.stats.last_compressor_on_time:
        elapsed = safe_timedelta(now, state.stats.last_compressor_on_time, state.local_tz)
        state.stats.total_runtime_today += elapsed
        state.stats.last_completed_cycle = now
        zyklus = getattr(state.control, 'zyklus_id', '?')
        finish_cycle(state, now, end_grund=end_grund)
        abschaltgrund = end_grund or getattr(state.control, "blocking_reason", None) or "unbekannt"
        logging.info(
            f"Kompressor AUS (cycle={zyklus}). Laufzeit: {elapsed} "
            f"reason={abschaltgrund}"
        )
    else:
        zyklus = getattr(state.control, 'zyklus_id', '?')
        logging.info(f"Kompressor AUS (cycle={zyklus})")
        
    return True

async def handle_pressure_check(session, state):
    """Liest den Druckschalter ueber den HardwareManager.

    Reine Lese-Funktion: Die Erkennung von Zustandsaenderungen inkl. Logging
    und Setzen von ausschluss_grund passiert in pcl.check_pressure_and_config --
    dort wird auch state.control.last_pressure_state gepflegt."""
    return hardware_manager.read_pressure_sensor()

def run_api():
    """Startet den FastAPI-Server."""
    try:
        # Host/Port aus Config
        host = state.config.Heizungssteuerung.API_HOST
        port = state.config.Heizungssteuerung.API_PORT
        uvicorn.run(app, host=host, port=port, log_level="warning")
    except Exception as e:
        logging.error(f"Fehler beim Starten der API: {e}")

async def setup_application():
    """Initialisiert Konfiguration, Hardware, Sensoren und API."""
    global state, sensor_manager, hardware_manager, compressor_actuator
    
    # 0. Sicherheitsvertrag und Import-Smoke-Test vor jedem Hardwarezugriff.
    validate_startup_dependencies()
    # 1. Config laden
    config_manager.load_config()
    
    # 2. State init
    state = State(config_manager)

    # 3. Logging setup - bewusst VOR der Zustands-Wiederherstellung.
    # BEFUND 07.12.2026: setup_logging lief bisher NACH load_plan/load_abschluss.
    # Deren INFO-Meldungen (z. B. "Legionellen-Abschluss wiederhergestellt:
    # <datum> (KW <n>)") gingen damit nach JEDEM Neustart verloren - das Log
    # bestaetigte nie, dass das Wochen-Gate wieder aktiv ist. Auch der
    # Runtime-Contract-critical (unten) war bisher nur im Journal sichtbar,
    # nicht im Logfile.
    setup_logging(enable_full_log=True, telegram_config=state.config.Telegram)
    logging.info("Starten der Wärmepumpensteuerung (Refactored)...")

    try:
        validate_runtime_contract(state)
    except RuntimeContractError:
        logging.critical("Runtime-Vertrag ungültig - Starte nicht mit Hardware", exc_info=True)
        raise
    load_plan(state)
    # BEFUND 31.10.2026: Der letzte erfolgreiche Abschluss der Prophylaxe
    # (`legionellen_last_done`) war reiner RAM-Zustand. Nach einem Neustart
    # startete die Fahrt in derselben Kalenderwoche erneut ("Legionellen-
    # prophylaxe faellig"). Der Abschluss wird deshalb beim Start geladen.
    load_abschluss(state)
    # Nach einem sauberen Service-Restart die letzte AUS-Zeit aus dem
    # Snapshot uebernehmen. Sonst waere die JSON-Mindestpause nach einem
    # Neustart nicht mehr geschuetzt und ein Kompressor koennte erneut
    # direkt nach dem vorherigen Lauf starten.
    restore_persisted_compressor_pause(state)
    learning_engine = LearningEngine()
    state.learning_engine = learning_engine

    # 3b. Startup-Diagnose: Wurde der VORIGE Lauf unsauber beendet (z. B.
    # OOM-Kill)? Muss VOR markiere_lauf_start() passieren, sonst ist die
    # Information ueberschrieben. Meldung erfolgt im main_loop (Session/TG).
    state.letzter_lauf = startup_diagnose.pruefe_lauf_start_grund()
    startup_diagnose.markiere_lauf_start()

    # 4. Hardware & Sensors init
    #
    # BUGFIX (22.10.2026): Der Import von RPi.GPIO diente hier nur der
    # Pi-Erkennung, wurde aber nie benutzt (die ruff-Verstoss-
    # Unterdrueckung daneben war reine Irritation). Das war
    # missverstaendlich und verleicht zum Glauben, es werde GPIO benutzt.
    #
    # Die Erkennung ist jetzt explizit: `hardware.py` importiert das
    # Modul bereits in einem try/except und setzt GPIO auf None, wenn
    # es fehlt. Diese Belegung ist die Quelle der Wahrheit - ein
    # zweiter Import an dieser Stelle war doppelt.
    if getattr(hardware_mod, "GPIO", None) is not None:
        hardware_manager = HardwareManager()
        logging.info("Using real hardware (Raspberry Pi detected)")
    else:
        hardware_manager = MockHardwareManager()
        logging.info("Using mock hardware (non-Raspberry Pi platform)")
    
    hardware_manager.init_gpio()
    compressor_actuator = CompressorActuator(
        hardware_manager, getattr(state, "gpio_lock", None)
    )
    if not await _set_hardware_state(state, False):
        raise RuntimeError("Kompressor-GPIO konnte nicht fail-safe auf AUS gesetzt werden")
    logging.info("Kompressor-Hardware fail-safe initialisiert: AUS")
    # Not-Aus-Sperre pruefen. Das Fail-safe oben hat das GPIO bereits auf AUS
    # gesetzt; mit gesperrtem Zustand darf zusaetzlich keine Regel einschalten.
    # Telegram und WebApp bleiben erreichbar, damit die Sperre aufgehoben
    # werden kann - ein unsichtbarer Zustand waere sonst nicht mehr loeschbar.
    _notaus_zustand_laden(state)
    await hardware_manager.init_lcd()
    
    sensor_manager = SensorManager()
    
    # 5. API init
    control_funcs = {
        "set_kompressor": set_kompressor_status,
        "enqueue_control": enqueue_control_command,
    }
    init_api(state, control_funcs)
    
    # Start API Thread
    api_thread = threading.Thread(target=run_api, daemon=True)
    api_thread.start()
    
    # 6. Session & Tasks
    session = create_robust_aiohttp_session(state.config)
    state.session = session
    
    
    # 7. CSV: Monatsrotation pruefen (holt ggf. den Rueckstand nach Ausfall),
    # dann Header-Check
    try:
        archiv = rotiere_csv_monatlich(HEIZUNGSDATEN_CSV)
        if archiv:
            logging.info(f"CSV-Monatsrotation beim Start: {archiv}")
    except Exception as e:
        logging.error(f"CSV-Rotation beim Start fehlgeschlagen: {e}")

    # 7b. CSV Header Check (einmalig beim Start)
    try:
        csv_file = HEIZUNGSDATEN_CSV
        log_dir = os.path.dirname(csv_file)
        # Pfadpruefungen ueber aiofiles.os: sie sind zwar billig, laufen aber
        # im Event-Loop - und genau der soll bei einem einzigen `os.path.exists`
        # auf einer gemounteten SD/Karte nicht anhaengen koennen (ASYNC240).
        if log_dir and not await aiofiles.os.path.exists(log_dir):
            await aiofiles.os.makedirs(log_dir)

        if not await aiofiles.os.path.exists(csv_file):
            # Neue Datei beim Start direkt anlegen
            async with aiofiles.open(csv_file, mode="w", encoding="utf-8") as f:
                await f.write(",".join(EXPECTED_CSV_HEADER) + "\n")
            logging.info(f"Created new CSV file: {csv_file}")
        elif check_and_fix_csv_header(csv_file):
            logging.warning("CSV Header was redundant/fixed at startup.")
        else:
            logging.info("CSV Header check passed.")
    except Exception as e:
        logging.error(f"Startup CSV check failed: {e}")

    # 7c. Abgeschlossene Kompressorzyklen persistent vorbereiten/rotieren.
    ensure_cycle_csv(CYCLE_CSV, jetzt=_state_now(state))

    # 8. Start Telegram Task
    # Context buendelt Session, Chat, Token, Config und State; die Session
    # wird von telegram_task selbst gesetzt (create_robust_aiohttp_session).
    tg_context = TelegramContext(
        session=None,
        chat_id=state.chat_id,
        bot_token=state.bot_token,
        config=state.config,
        state=state,
        get_solax_data_func=get_solax_data,
    )
    tg_task = asyncio.create_task(telegram_task(
        ctx=tg_context,
        read_temperature_func=sensor_manager.read_temperature,
        sensor_ids=sensor_manager.sensor_ids,
        kompressor_status_func=lambda: state.control.kompressor_ein,
        current_runtime_func=lambda: state.stats.current_runtime,
        total_runtime_func=lambda: state.stats.total_runtime_today + state.stats.current_runtime,
    ))

    # Start Healthcheck Task
    hc_task = asyncio.create_task(start_healthcheck_task(session, state))

    # Solar-Live-Daten laufen außerhalb des sicherheitskritischen 10-s-Loops.
    solar_task = asyncio.create_task(solar_refresh_loop(session, state))

    # Referenzen halten und Crash-Fruehwarnung aktivieren
    for task in (tg_task, hc_task, solar_task):
        task.add_done_callback(_log_task_exception)
        background_tasks.append(task)

    # Die teuren /status-Auswertungen (PV-Profil, 14-Tage-Wh/m2) im
    # Hintergrund warm halten. BUGFIX (23.10.2026): Nach jedem Neustart waren
    # die 30-Minuten-Caches kalt, und die WebApp-Polls (alle 5 s) rechneten
    # dieselbe Auswertung mehrfach gleichzeitig - im Betriebslog gemessen:
    # "/status brauchte 10.7 s", die WebApp bricht nach 8 s ab und zeigt
    # dann keine Werte. Der Loop laeuft als Task, damit der Start nicht
    # darauf wartet.
    warm_task = asyncio.create_task(auswertung_cache_loop())
    warm_task.add_done_callback(_log_task_exception)
    background_tasks.append(warm_task)

    return session

def handle_day_transition(state, now):
    """Führt Aktionen beim Tageswechsel durch."""
    current_date = now.date()
    if state.stats.last_day is None:
        state.stats.last_day = current_date
    elif state.stats.last_day != current_date:
        logging.info(f"Tageswechsel erkannt ({state.stats.last_day} -> {current_date}). Setze Statistiken zurück.")

        # Endstand des alten Tages sichern (inkl. Anteil nach Mitternacht),
        # BEVOR der Tageszaehler zurueckgesetzt wird.
        alter_tag_gesamt = state.stats.total_runtime_today

        # Falls der Kompressor über Mitternacht läuft: Restzeit des alten Tages dazurechnen
        if state.control.kompressor_ein and state.stats.last_compressor_on_time:
            # Ende des alten Tages (23:59:59.999...)
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
            elapsed_old_day = safe_timedelta(midnight, state.stats.last_compressor_on_time, state.local_tz)
            if elapsed_old_day.total_seconds() > 0:
                alter_tag_gesamt += elapsed_old_day
                logging.info(f"Laufzeitanteil alter Tag: {elapsed_old_day}")

            # Startzeit für neuen Tag auf Mitternacht setzen
            state.stats.last_compressor_on_time = midnight

        # Vortags-Wert fuer Statistik/Anzeige erhalten (statt verwerfen),
        # Tageszaehler fuer den neuen Tag nullen.
        state.stats.total_runtime_yesterday = alter_tag_gesamt
        state.stats.total_runtime_today = timedelta()

        # CSV-Monatsrotation pruefen (billig, einmal pro Tag)
        try:
            archiv = rotiere_csv_monatlich(heute=now)
            if archiv:
                logging.info(f"CSV-Monatsrotation am Tageswechsel: {archiv}")
        except Exception as e:
            logging.error(f"CSV-Rotation am Tageswechsel fehlgeschlagen: {e}")
        state.stats.last_completed_cycle = None
        state.stats.last_day = current_date

async def auswertung_cache_loop() -> None:
    """Haelt die /status-Caches warm (sofort beim Start, dann alle 25 min).

    BUGFIX (23.10.2026): Die Caches (PV-Profil, 14-Tage-Wh/m2) haben 30
    Minuten TTL. Wurde erst beim Ablauf gerechnet, zahlte der zufaellig
    naechste Request die ~3 s - gemessen: 4,4 s statt 1,3 s, und nach einem
    Neustart mit mehreren parallelen Polls bis 10,7 s (die WebApp bricht
    nach 8 s ab). Mit einem Refresh kurz VOR dem Ablauf gibt es keinen
    kalten Request mehr.

    Der erste Durchlauf passiert sofort - das ist das Vorwaermen nach dem
    Start. Fehler werden geloggt, aber nie weitergegeben: eine kalte
    Anzeige ist harmlos, ein sterbender Hintergrund-Task nicht.
    """
    while True:
        try:
            await asyncio.wait_for(
                asyncio.to_thread(erwaerme_auswertungen), timeout=120
            )
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            logging.warning(
                "Vorwaermen der /status-Auswertungen nach 120 s abgebrochen "
                "(Netz/SD-Karte?)"
            )
        except Exception:
            logging.exception("Vorwaermen der /status-Auswertungen fehlgeschlagen")
        await asyncio.sleep(AUSWERTUNG_CACHE_REFRESH_SEC)


async def solar_refresh_loop(session, state) -> None:
    """Hintergrund-Refresh für Solax; harte Deadline, nie im 10-s-Regelloop."""
    while True:
        try:
            await asyncio.wait_for(
                get_solax_data(session, state),
                timeout=SOLAR_REFRESH_DEADLINE_SEC,
            )
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            # Erwarteter Betriebsfall: DNS/Netz weg (Befund Betriebslog
            # 02.10.2026). Der Detailtraceback bringt hier nichts - er zeigt
            # nur, dass die Deadline gegriffen hat. Die PV-Daten altern
            # und werden ueber `solar_stale` behandelt.
            logging.warning(
                "Solax-Refresh nach %ds nicht fertig (Netz/DNS?) - "
                "Daten altern, PV-Regeln pausieren bei Stale",
                SOLAR_REFRESH_DEADLINE_SEC,
            )
            track_api_error(state, "solax", "timeout")
        except Exception:
            logging.exception("Solax-Hintergrund-Refresh fehlgeschlagen")
            track_api_error(state, "solax", "exception")
        await asyncio.sleep(SOLAR_REFRESH_INTERVAL_SEC)


async def update_system_data(session, state, refresh_solar: bool = True):
    """Liest Sensoren und PV-Daten."""
    # 1. Sensoren lesen
    temps = await sensor_manager.get_all_temperatures()
    state.sensors.t_oben = temps.get("oben")
    state.sensors.t_mittig = temps.get("mittig")
    state.sensors.t_unten = temps.get("unten")
    state.sensors.t_verd = temps.get("verd")
    # t_boiler ist der obere Boiler-Fühler; die WebApp bezeichnet ihn nicht
    # als Durchschnitt (siehe API-/Frontend-Vertrag).
    state.sensors.t_boiler = temps.get("oben")
    
    # 2. PV-Daten aktualisieren. Im Produktivbetrieb übernimmt der
    # Hintergrund-Task; der Parameter bleibt fuer direkte Tests/Diagnose.
    if refresh_solar:
        try:
            await asyncio.wait_for(
                get_solax_data(session, state),
                timeout=SOLAR_REFRESH_DEADLINE_SEC,
            )
        except asyncio.TimeoutError:
            logging.exception("Solax-API-Timeout trotz Retry")
        except Exception:
            logging.exception("Unerwarteter Fehler beim Solax-API-Abruf")

    # Stale-Schutz ZUERST prüfen. Ein fehlender oder ungültiger Zeitstempel
    # darf niemals dazu führen, dass last_api_data wieder als frisch übernommen wird.
    alter_min = None
    last_api_call = getattr(state.solar, "last_api_call", None)
    if isinstance(last_api_call, datetime):
        try:
            alter_min = safe_timedelta(
                _state_now(state), last_api_call, state.local_tz
            ).total_seconds() / 60
        except (TypeError, ValueError):
            alter_min = None
    else:
        alter_min = None

    frisch = alter_min is not None and 0 <= alter_min <= SOLAR_DATA_STALE_THRESHOLD_MIN
    state.solar_stale = not frisch
    if not frisch:
        if check_log_throttle(state, "_log_solar_stale", interval_minutes=5):
            if alter_min is not None and alter_min > SOLAR_DATA_STALE_THRESHOLD_MIN:
                logging.warning(
                    f"Solar-Daten veraltet ({alter_min:.0f} min > "
                    f"{SOLAR_DATA_STALE_THRESHOLD_MIN} min) - PV-Werte auf 0 gesetzt"
                )
            else:
                logging.warning("Solar-Datenzeitstempel fehlt/ungültig - PV-Werte auf 0 gesetzt")
        # Der Verlust der Solardaten ist keine Kleinigkeit: Einspeisung,
        # CalcStart, AdaptivePV, Batterie, Zeitfenster und Forecast werden
        # pausiert (priority_control.bewerte_alle_regeln). Es bleiben nur
        # Abweichung, MinTemp, Notfallschutz und Legionellen - und die
        # heizen ohne Quellenpruefung, also aus dem Netz. Bisher stand dazu
        # NUR eine Logzeile im Journal; der Betreiber bekam keinen Hinweis
        # und konnte stundenlang im Netzbetrieb heizen, ohne es zu merken.
        await _melde_solar_ausfall(session, state, alter_min)
        state.solar.acpower = 0.0
        state.solar.feedinpower = 0.0
        state.solar.batpower = 0.0
        state.solar.soc = 0.0
        state.solar.battery_discharge_watt = 0.0
        state.solar.battery_charge_watt = 0.0
    elif state.solar.last_api_data:
        state.solar.acpower = state.solar.last_api_data.get("acpower", 0)
        state.solar.feedinpower = state.solar.last_api_data.get("feedinpower", 0)
        state.solar.batpower = state.solar.last_api_data.get("batPower", 0)
        state.solar.soc = state.solar.last_api_data.get("soc", 0)
        state.solar.battery_discharge_watt = batterie_entladung_watt(state.solar.batpower) or 0.0
        state.solar.battery_charge_watt = batterie_ladung_watt(state.solar.batpower) or 0.0
        # consumeenergy ist KEINE Leistung, sondern ein fortlaufender
        # Zaehlerstand (Median im Betriebslog ~1400, Wechselabstand ~232 min).
        # Aus ihm laesst sich keine Momentan-Hauslast bilden, deshalb
        # fliesst er NICHT in die Quellenpruefung der Regelung. Der Wert wird
        # hier nur vollstaendig im State gehalten (Diagnose/CSV); die
        # Aussage "laeuft die WP gerade auf Solar?" beantwortet
        # `kein_netzkauf` in classify_energy_source.
        state.solar.consumeenergy = state.solar.last_api_data.get("consumeenergy")
        # Aus der Wechselrichterbilanz abgeleitet (siehe energy_source.py):
        #   Hausverbrauch = acpower - feedinpower
        # Die Batterie gehoert NICHT hinein: sie steht zwischen DC- und
        # AC-Seite und aendert am AC-Ausgang nichts. Bis September stand
        # hier ein "- batPower" - das Ergebnis war dann nachts negativ
        # und wurde auf 0 begrenzt (im Betriebslog des 03.10. durchgehend
        # haus=0).
        # Der API-Zaehler `consumeenergy` ist KEINE Leistung, sondern ein
        # Fortlaufzaehler (Wechselabstand ~232 min im Betriebslog) und taugt
        # nicht fuer die Regelung. Die Ableitung dagegen schon.
        state.solar.hausverbrauch = hausverbrauch_watt(
            state.solar.acpower,
            state.solar.feedinpower,
            state.solar.batpower,
        )
        # Die echte PV-Erzeugung kommt von der Gleichstromseite. `acpower`
        # ist der Wechselstromausgang (Haus + Netz) und taugt nicht als
        # Ersatz: nachts betraegt er 224-250 W, obwohl die DC-Seite 0
        # meldet. Betroffen waren Anzeige, Entscheidungslog und die
        # Forecast-Kalibrierung.
        state.solar.pv_erzeugung = pv_erzeugung_watt(
            state.solar.last_api_data.get("powerdc1"),
            state.solar.last_api_data.get("powerdc2"),
            state.solar.acpower,
            state.solar.batpower,
        )
        state.solar.pv_ueberschuss = pv_ueberschuss_watt(
            state.solar.acpower,
            state.solar.feedinpower,
            state.solar.batpower,
        )
        # Entwarnung, falls zuvor ein Solar-Ausfall gemeldet wurde. Steht
        # bewusst hier: dieser Zweig laeuft genau dann, wenn wieder frische
        # Daten vorliegen.
        await _solar_ausfall_zurueck_melden(session, state)
    else:
        state.solar.acpower = 0.0
        state.solar.feedinpower = 0.0
        state.solar.batpower = 0.0
        state.solar.soc = 0.0
        state.solar.battery_discharge_watt = 0.0
        state.solar.battery_charge_watt = 0.0

    cfg = getattr(getattr(state, "priority_config", None), "batterie", None)
    source_status = classify_energy_source(
        pv_acpower=state.solar.acpower,
        feedin_watt=state.solar.feedinpower,
        # Rohwert, nicht das bereits normalisierte battery_discharge_watt -
        # sonst wuerde die Entladung ein zweites Mal normalisiert.
        batpower_raw=state.solar.batpower,
        soc=state.solar.soc,
        solar_stale=not frisch,
        pv_min_watt=float(getattr(cfg, "pv_einspeisung_min_watt", 50.0)),
        battery_min_watt=float(getattr(cfg, "min_batterieleistung_watt", 50.0)),
        soc_min_prozent=float(getattr(cfg, "min_soc_prozent", 90.0)),
        max_netzkauf_watt=float(getattr(cfg, "max_netzbezug_watt", -50.0)),
        # Die Quellenpruefung richtet sich nach der ERZEUGUNG (DC-Seite), nicht
        # nach dem Wechselstromausgang: nachts liefert die Batterie den
        # AC-Ausgang (~250 W), waehrend die DC-Seite 0 W meldet. Ohne diesen
        # Wert fiel `classify_energy_source` auf `acpower` zurueck und meldete
        # die Anlage nachts faelschlich als "PV" (Befund 14.10.2026, 21:44).
        pv_erzeugung_watt=getattr(state.solar, "pv_erzeugung", None),
        # BUGFIX (21.10.2026): Dieselbe Fensterlage wie in der Regelung. Ohne
        # das zeigte die Statuszeile "PV", waehrend die Regelung wegen
        # geschlossenem PV-Fenster auf die Batterie wartete - Anzeige und
        # Entscheidung widersprachen sich. Der Wert stammt aus dem
        # vorherigen Loop-Durchlauf (Data-Phase laeuft vor der Regel-Phase),
        # die Verzoegerung ist ein Takt (10 s).
        pv_erlaubt=not bool(
            getattr(getattr(state, "control", None), "pv_fenster_ausserhalb", False)
        ),
    )
    state.solar.energy_source = source_status.quelle.value
    state.energy_source_detail = source_status.begruendung


def track_api_error(state, api_name: str, error_type: str):
    """Zeichnet einen API-Fehler im State auf fuer das Health-Monitoring.

    Bewusst defensiv: ein Fehleraufzeichner darf den Aufrufer nie
    scheitern lassen. Fehlt `api_errors` - Test-States, aeltere
    Snapshots - wird die Sammlung hier angelegt, statt eine Ausnahme in
    den Solax-Refresh oder die Prognose zu schieben.
    """
    now = _state_now(state)
    sammler = getattr(state, "api_errors", None)
    if sammler is None:
        sammler = {}
        state.api_errors = sammler
    if api_name not in sammler:
        sammler[api_name] = {"errors": [], "last_alert": None}
    sammler[api_name]["errors"].append((now, error_type))
    # Nur die letzten 100 Fehler behalten (Speicherschutz)
    if len(sammler[api_name]["errors"]) > 100:
        sammler[api_name]["errors"] = sammler[api_name]["errors"][-100:]


async def check_api_health(session, state):
    """
    Ueberprueft die API-Fehlerdichte der letzten 30 Minuten.

    Abhaengig von API_FEHLER_SCHWELLE, weil der Abruftakt sehr
    unterschiedlich ist: Solax fragt jede Minute ab, open-meteo
    hoechstens alle 15 Minuten. Eine gemeinsame Zahl wuerde bei
    open-meteo nie erreicht.

    Der Alarm ist fuer FLACKERNDE Verbindungen gedacht, nicht fuer den
    kompletten Ausfall: Solax faellt bei einem Ausfall bereits nach
    15 Minuten ueber _melde_solar_ausfall auf (Stale-Schwelle), und
    die Solax-Dichteschwelle liegt mit 25 Fehlern bewusst dahinter.

    Pro API maximal eine Warnung je 60 Minuten.
    """
    from datetime import timedelta
    now = _state_now(state)
    threshold_30min = now - timedelta(minutes=30)

    for api_name, data in getattr(state, "api_errors", {}).items():
        schwelle = API_FEHLER_SCHWELLE.get(
            api_name, API_FEHLER_SCHWELLE_DEFAULT
        )
        # Fehler der letzten 30 Minuten zaehlen
        recent = [e for e in data["errors"] if e[0] > threshold_30min]
        if len(recent) < schwelle:
            continue  # Unter der Schwelle -> kein Alarm

        # Pruefen ob bereits eine Warnung in den letzten 60 Min gesendet wurde
        last_alert = data.get("last_alert")
        if last_alert and (now - last_alert).total_seconds() < 3600:
            continue

        # Fehlertypen analysieren
        error_counts = {}
        for _, err_type in recent:
            error_counts[err_type] = error_counts.get(err_type, 0) + 1

        fehler_details = ", ".join(f"{t}: {c}x" for t, c in sorted(error_counts.items(), key=lambda x: -x[1]))
        warnung = (
            f"⚠️ API-Warnung: {api_name}\n"
            f"{len(recent)} Fehler in 30 Minuten\n"
            f"Details: {fehler_details}"
        )
        logging.warning(warnung)

        # Telegram-Alarm senden (falls konfiguriert)
        if state.bot_token and state.chat_id:
            try:
                from telegram_api import send_telegram_message
                await send_telegram_message(session, state.chat_id, warnung, state.bot_token)
                logging.info(f"API-Health-Warnung via Telegram gesendet: {api_name}")
            except Exception as e:
                logging.error(f"API-Health-Warnung konnte nicht via Telegram gesendet werden: {e}")

        data["last_alert"] = now
def _as_local_datetime(value, local_tz, default=None):
    """Normalisiert einen Zeitstempel fail-safe auf die lokale Zeitzone."""
    if not isinstance(value, datetime):
        return default
    if value.tzinfo is not None:
        return value
    try:
        return local_tz.localize(value)
    except AttributeError:
        return value.replace(tzinfo=local_tz)


def _bewerte_sommer_modus(state, now_local, rad_today, rad_tomorrow, rad_day2):
    """Sommer-Modus: max. eine Bewertung pro Kalendertag (aus check_periodic_tasks)."""
    # --- Sommer-Modus: max. EINE Bewertung pro Kalendertag ---
    # Aktivierung erst nach 'benoetigte_tage' AUFENANDERFOLGENDEN Kalendertagen
    # mit durchgehend guter Prognose (heute+morgen+uebermorgen >= Schwelle).
    # Idee: Kommt sicher PV-Ueberschuss, ist Vorheizen/Buffern unnoetig ->
    # die Solltemperatur wird dann um temperatur_offset_c gesenkt (s. pcl).
    sommer_cfg = state.priority_config.sommer_modus
    rad_today_wh = normalize_forecast_wh_qm(rad_today)
    rad_tomorrow_wh = normalize_forecast_wh_qm(rad_tomorrow)
    rad_day2_wh = normalize_forecast_wh_qm(rad_day2)
    if sommer_cfg.aktiv:
        neuer_zaehler, ist_aktiv, bewertungstag, ereignis = evaluate_sommer_modus(
            benoetigte_tage=sommer_cfg.benoetigte_tage,
            mindest_prognose_wh=sommer_cfg.mindest_prognose_wh,
            rad_today=rad_today_wh,
            rad_tomorrow=rad_tomorrow_wh,
            rad_day2=rad_day2_wh,
            heute=now_local.date(),
            aktueller_zaehler=getattr(state, 'sommer_modus_zaehler', 0),
            ist_aktiv=getattr(state, 'sommer_modus_aktiv', False),
            letzter_bewertungstag=getattr(state, 'sommer_letzter_bewertungstag', None),
        )
        state.sommer_modus_zaehler = neuer_zaehler
        state.sommer_modus_aktiv = ist_aktiv
        state.sommer_letzter_bewertungstag = bewertungstag

        if ereignis == SOMMER_AKTIVIERT:
            # Die wirksame PV-Ueberschuss-Schwelle mitloggen: im Sommer
            # wird nicht mehr ab 500 W geheizt, sondern erst kurz vor
            # dem Netzlimit (Auslegung 5000 W).
            _ueb = getattr(state.priority_config, "pv_ueberschuss", None)
            _winter_w = float(
                getattr(_ueb, "einspeisung_min_watt", 0.0) or 0.0
            )
            _sommer_w = float(
                getattr(_ueb, "einspeisung_min_watt_sommer", 0.0) or 0.0
            )
            _wirksam_w = _sommer_w if _sommer_w > 0.0 else _winter_w
            logging.info(
                f"Sommer-Modus AKTIV nach {neuer_zaehler} guten Prognosetag(en): "
                f"Solltemperatur wird um {abs(sommer_cfg.temperatur_offset_c):.1f}C gesenkt "
                f"(Offset {sommer_cfg.temperatur_offset_c:+.1f}C, "
                f"Schwelle >={sommer_cfg.mindest_prognose_wh:.0f} Wh/qm), "
                f"PV-Ueberschuss erst ab {_wirksam_w:.0f} W statt {_winter_w:.0f} W"
            )
        elif ereignis == SOMMER_DEAKTIVIERT_PROGNOSE:
            _ueb = getattr(state.priority_config, "pv_ueberschuss", None)
            _winter_w = float(
                getattr(_ueb, "einspeisung_min_watt", 0.0) or 0.0
            )
            logging.info(
                "Sommer-Modus INAKTIV: PV-Prognose nicht mehr durchgehend gut"
                + (
                    f" - PV-Ueberschuss wieder ab {_winter_w:.0f} W"
                    if _winter_w > 0.0 else ""
                )
            )
        elif ereignis == SOMMER_DEAKTIVIERT_DATEN:
            logging.info("Sommer-Modus INAKTIV: Keine vollstaendigen Prognosedaten verfuegbar")



def _plane_legionellen(state, now_local, forecast_tage, rad_today_wh, rad_tomorrow_wh, rad_day2_wh):
    """Legionellenprophylaxe-Planung (aus check_periodic_tasks)."""
    # --- Legionellenprophylaxe Planung (nach Prognose-Update) ---
    legionellen_cfg = state.priority_config.legionellen
    if legionellen_cfg.aktiv:
        aktuelle_kw = now_local.isocalendar()[1]
        letzte_kw = None
        if state.legionellen_last_done is not None:
            letzte_kw = state.legionellen_last_done.isocalendar()[1]

        # Nur planen, wenn nicht bereits in dieser KW erledigt.
        # Hinweis: Der Plan wird an dieser Stelle nicht verworfen -
        # bei unvollstaendiger Prognose passiert das weiter oben in
        # pcl._set_stale_forecast, noch BEVOR dieser Block erreicht
        # wird. Die Pruefung hier ist damit unerreichbar und bleibt
        # nur als Absicherung gegen eine kuenftige Umstellung des
        # else-Zweigs stehen.
        if any(prognose is None for prognose in (rad_today_wh, rad_tomorrow_wh, rad_day2_wh)):
            clear_plan(state, "Unvollständige Tagesprognose", persist=True)
        elif letzte_kw != aktuelle_kw or state.legionellen_last_done is None:
            # BUGFIX (Befund 21.10.2026, Nutzerwunsch): Der beste
            # der drei Tage Freitag/Samstag/Sonntag wird nach der
            # Tagesprognose gewaehlt.
            #
            # Vorher wurden nur die 3 prognostizierten Tage
            # (heute/morgen/uebermorgen) betrachtet und ueber
            # Wochentags-Nummern gemappt. Von Montag bis Mittwoch
            # lagen die drei Tage damit ausserhalb des Wochenendes -
            # es gab KEINE Auswahlbasis, und die Prognose fuer
            # Freitag/Samstag/Sonntag war erst ab Donnerstag bekannt.
            #
            # Jetzt wird das Datum der Kalendertage bestimmt und
            # die Prognose aus `forecast_tage_wh_m2` (7 Tage) geholt.
            #
            # WICHTIG: Der Bezug bleibt "diese Woche" - ein Tag in
            # der naechsten Woche wird NICHT geplant, weil die
            # Startfrist dann schon verstrichen waere.
            kandidaten = []
            for tage_voraus in range(0, 8):
                datum = now_local.date() + timedelta(days=tage_voraus)
                # Nur Tage der aktuellen Kalenderwoche berücksichtigen
                if datum.isocalendar()[:2] != now_local.isocalendar()[:2]:
                    continue
                wochentag = datum.weekday()
                if wochentag < legionellen_cfg.bevorzugter_tag:
                    continue
                if wochentag > legionellen_cfg.letzter_tag:
                    continue
                # Heute nur, solange das Startfenster noch offen ist.
                if tage_voraus == 0 and now_local.hour > int(
                    legionellen_cfg.spaeteste_start_uhr
                ):
                    continue
                prognose = forecast_tage.get(datum.isoformat())
                if prognose is None:
                    continue
                kandidaten.append((datum, wochentag, float(prognose)))

            if not kandidaten:
                clear_plan(
                    state,
                    f"Kein weiterer Legionellen-Tag in dieser Woche "
                    f"(Prognose fehlt oder unter {legionellen_cfg.mindest_prognose_wh_qm:.0f} Wh/m²)",
                    persist=True,
                )
            else:
                # Mindestprognose: nur Tage, die ueberhaupt einen
                # belastbaren PV-Tag ergeben, kommen in die Wahl.
                # Der bevorzugte Tag hat eine hoehere Anforderung
                # (`erforderliche_wh_qm`).
                tages_prognose = {
                    tag: prognose
                    for (_datum, tag, prognose) in kandidaten
                    if prognose >= legionellen_cfg.mindest_prognose_wh_qm
                    and (
                        tag != legionellen_cfg.bevorzugter_tag
                        or prognose >= legionellen_cfg.erforderliche_wh_qm
                    )
                }
                if not tages_prognose:
                    clear_plan(
                        state,
                        f"Kein belastbarer PV-Tag (mindestens {legionellen_cfg.mindest_prognose_wh_qm:.0f} Wh/m²)",
                        persist=True,
                    )
                else:
                    # BUGFIX (21.10.2026, Nutzerwunsch 2): Der
                    # beste Tag wird nicht mehr nach ROHER Prognose
                    # gewaehlt, sondern nach dem VERFUEGBAREN
                    # UEBERSCHUSS:
                    #
                    #   Ueberschuss = Prognose - Hausverbrauch
                    #
                    # Der Hausverbrauch kommt aus der gelernten
                    # Tagesbilanz (echte Tagessummen, getrennt je
                    # Wochentag). Ohne diese Korrektur wuerde ein
                    # Samstag mit 3000 Wh/m2 gewaehlt, obwohl der
                    # Haushalt an diesem Tag 2500 Wh zieht - der
                    # Lauf kaeme dann nicht fertig.
                    #
                    # Zusaetzlich: Der BEVORZUGTE Tag (Freitag)
                    # wird bevorzugt, SOFERN er die Anforderung
                    # ebenfalls erfuellt. Das beantwortet die Frage
                    # "wenn der Forecast gut genug ist, um den
                    # Lauf auch am Freitag fertig zu bekommen".
                    #
                    # Ohne Haushaltsdaten (Lernengine noch kalt)
                    # faellt die Korrektur weg - dann zaehlt die
                    # rohe Prognose, wie bisher.
                    flaeche_qm = 0.0
                    try:
                        flaeche_qm = float(getattr(
                            getattr(state.priority_config, "wp", None),
                            "pv_array_size_qm", 0.0) or 0.0)
                    except (TypeError, ValueError):
                        flaeche_qm = 0.0
                    if flaeche_qm <= 0:
                        flaeche_qm = 10.0
                    # Der Kalibrierfaktor der Lernengine: die
                    # Prognose wird damit auf die Realitaet des
                    # Standorts geeicht (sonst waere die Prognose
                    # systematisch zu optimistisch).
                    fc = 1.0
                    lern_engine = getattr(state, "learning_engine", None)
                    if lern_engine is not None:
                        _ratio = getattr(lern_engine, "get_forecast_ratio", None)
                        if callable(_ratio):
                            try:
                                fc = float(_ratio()) or 1.0
                            except (TypeError, ValueError):
                                fc = 1.0

                    def _ueberschuss_wh(tag, prognose_wh_m2, datum=None):
                        """Nutzbare Energie fuer die Prophylaxe an einem Tag.
                    
                        BUGFIX (21.10.2026): Das Datum des geplanten Tages wird
                        mitgegeben. Der Hausverbrauch haengt auch von der Jahreszeit
                        ab; ohne das Datum nutzte die Lernengine einen Sommerwert
                        fuer einen Wintertag (gemessen: 9600 statt 36000 Wh/Tag).
                        """
                        erzeugung_wh = prognose_wh_m2 * flaeche_qm * fc
                        verbrauch_wh = None
                        if lern_engine is not None:
                            _getter = getattr(
                                lern_engine,
                                "get_haushaltsverbrauch_fuer_wochentag",
                                None,
                            )
                            if callable(_getter):
                                try:
                                    verbrauch_wh = _getter(tag, datum)
                                except TypeError:
                                    # Aeltere Lernengine ohne Datumsparameter
                                    try:
                                        verbrauch_wh = _getter(tag)
                                    except (TypeError, ValueError):
                                        verbrauch_wh = None
                                except ValueError:
                                    verbrauch_wh = None
                        if verbrauch_wh is None:
                            # Keine Haushaltsdaten: die rohe
                            # Prognose zaehlt (besser als nichts).
                            return erzeugung_wh, None
                        return erzeugung_wh - float(verbrauch_wh), float(verbrauch_wh)

                    kandidaten_ueberschuss = {}
                    for (_datum, tag, prognose) in kandidaten:
                        if tag not in tages_prognose:
                            continue
                        ueberschuss, verbrauch = _ueberschuss_wh(tag, prognose, _datum)
                        kandidaten_ueberschuss[tag] = (ueberschuss, verbrauch)
                    # BUGFIX (22.10.2026): Die VERWORFENEN Kandidaten
                    # mitsammeln - mit dem Grund des Ausschlusses.
                    #
                    # Vorher nannte die Anzeige nur die Tage, die in der
                    # Wahl standen. Faellt der bevorzugte Tag (Freitag)
                    # raus, war er fuer den Betreiber nicht mehr
                    # sichtbar - es war nicht unterscheidbar, ob er nie
                    # im Fenster war, zu wenig Prognose hatte, an der
                    # hoeheren Schwelle des bevorzugten Tages gescheitert
                    # ist oder sein Ueberschuss nicht fuer den Lauf
                    # gereicht hat.
                    verworfene_kandidaten = {}
                    for (_datum, tag, prognose) in kandidaten:
                        if tag in tages_prognose:
                            continue
                        if prognose < legionellen_cfg.mindest_prognose_wh_qm:
                            grund = (
                                "unter Mindestprognose "
                                f"{legionellen_cfg.mindest_prognose_wh_qm:.0f}"
                            )
                        else:
                            grund = (
                                "unter Anforderung des bevorzugten Tages "
                                f"{legionellen_cfg.erforderliche_wh_qm:.0f}"
                            )
                        verworfene_kandidaten[tag] = (prognose, grund)

                    # Auswahl nach ERREICHBARKE, nicht nach
                    # Maximalitaet.
                    #
                    # Die Nutzerfrage war: "wie koennte der Freitag
                    # als bevorzugter Tag genutzt werden, wenn der
                    # Forecast gut genug ist, um den Lauf auch am
                    # Freitag fertig zu bekommen?"
                    #
                    # Das ist die Frage, OB DER LAUF AM TAG
                    # UEBERHAUPT GELINGT - nicht die Frage, welcher
                    # Tag den groessten Ertrag hat. Deshalb wird
                    # der BEDARF berechnet und mit dem
                    # Tagesueberschuss verglichen:
                    #
                    #   Bedarf = Energie fuer das Aufheizen auf die
                    #            Zieltemperatur + Probezeit-Halteenergie
                    #
                    # Der bevorzugte Tag gewinnt, SOLANGE sein
                    # Ueberschuss den Bedarf deckt. Erst wenn er
                    # NICHT reicht, wird der Tag mit dem groessten
                    # Ueberschuss gewaehlt.
                    #
                    # Ohne Haushaltsbilanz (Lernengine noch kalt)
                    # ist der Bedarf nicht berechenbar - dann
                    # entscheidet die Rohprognose.
                    bevorzugt = legionellen_cfg.bevorzugter_tag
                    bester_tag = None
                    bedarf_wh = _legionellen_bedarf_wh(
                        legionellen_cfg, state, flaeche_qm)
                    if kandidaten_ueberschuss:
                        # WICHTIG: `max(dict, key=...)` liefert den
                        # SCHLUESSEL des gewaehlten Eintrags. Bei
                        # Gleichstand wird der ERSTE Schluessel
                        # genommen (nicht der letzte) - deshalb
                        # wird der Wert hier explizit geholt.
                        bester_ueberschuss = max(
                            kandidaten_ueberschuss,
                            key=lambda tag: (
                                kandidaten_ueberschuss[tag][0],
                                tag == bevorzugt,
                            ),
                        )
                        bester_ueberschuss_wh = (
                            kandidaten_ueberschuss[bester_ueberschuss][0]
                        )
                        if bevorzugt in kandidaten_ueberschuss:
                            eigener = kandidaten_ueberschuss[bevorzugt][0]
                            if bedarf_wh is None:
                                # Bedarf unbekannt: die Rohprognose
                                # entscheidet, der bevorzugte Tag
                                # hat bei Gleichstand Vorrang.
                                tol = float(
                                    getattr(legionellen_cfg,
                                            "tagwechsel_ab_diff_wh_qm", 0.0)
                                    or 0.0
                                ) * flaeche_qm * fc
                                if eigener >= bester_ueberschuss_wh - tol:
                                    bester_tag = bevorzugt
                            elif eigener >= bedarf_wh:
                                # Der bevorzugte Tag REICHT - er wird
                                # gewaehlt, auch wenn ein anderer Tag
                                # mehr Ertrag verspricht.
                                bester_tag = bevorzugt
                        if bester_tag is None:
                            bester_tag = bester_ueberschuss
                    if bester_tag is None:
                        bester_tag = max(
                            tages_prognose,
                            key=lambda tag: (
                                tages_prognose[tag],
                                tag == bevorzugt,
                            ),
                        )
                    # BUGFIX (22.10.2026): Auch die Kandidaten
                    # nennen, die an ihrem UEBERSCHUSS gescheitert
                    # sind. Sie bestehen die Prognose-Schwellen,
                    # tragen aber den Lauf nicht - ohne diese
                    # Angabe sah der Betreiber den bevorzugten
                    # Tag einfach nicht in der Anzeige.
                    if bedarf_wh is not None:
                        for _tag, (_ueb, _verbrauch) in (
                                kandidaten_ueberschuss.items()):
                            if _tag == bester_tag:
                                continue
                            if _ueb < bedarf_wh:
                                verworfene_kandidaten[_tag] = (
                                    tages_prognose.get(_tag, 0.0),
                                    f"Ueberschuss {_ueb:.0f}Wh "
                                    f"< Bedarf {bedarf_wh:.0f}Wh",
                                )
                    from priority_control import _wochentag_name
                    bester_datum = next(
                        datum for (datum, tag, _p) in kandidaten
                        if tag == bester_tag
                    )
                    state.legionellen_planned_day = _wochentag_name(bester_tag)
                    state.legionellen_planned_tag = bester_tag
                    state.legionellen_planned_time = f"{legionellen_cfg.start_uhr:02d}:00"
                    state.legionellen_planned_date = bester_datum
                    state.legionellen_planned_forecast_wh = float(tages_prognose[bester_tag])
                    state.legionellen_plan_revision += 1
                    state.legionellen_plan_created_at = now_local
                    gueter_tag = tages_prognose[bester_tag] >= legionellen_cfg.pv_prognose_schwelle_gut
                    # Alle Kandidaten mit ihrer Prognose nennen - der
                    # Betreiber soll sehen, WARUM dieser Tag gewaehlt
                    # wurde und wie die Konkurrenz abschnitt.
                    vergleich = ", ".join(
                        f"{_wochentag_name(tag)}={tages_prognose[tag]:.0f}"
                        + (
                            f"/ueber {kandidaten_ueberschuss[tag][0]:.0f}Wh"
                            if tag in kandidaten_ueberschuss
                            and kandidaten_ueberschuss[tag][1] is not None
                            else ""
                        )
                        for tag in sorted(tages_prognose)
                    )
                    # Die verworfenen Tage mit Grund nennen (BUGFIX
                    # 22.10.2026) - sonst ist nicht erkennbar, WARUM
                    # ein Tag nicht in der Wahl steht.
                    if verworfene_kandidaten:
                        vergleich += " | ohne " + ", ".join(
                            f"{_wochentag_name(tag)}="
                            f"{verworfene_kandidaten[tag][0]:.0f}"
                            f" ({verworfene_kandidaten[tag][1]})"
                            for tag in sorted(verworfene_kandidaten)
                        )
                    state.legionellen_planned_reason = (
                        f"Bester PV-Tag: {tages_prognose[bester_tag]:.0f} Wh/m² "
                        f"(Kandidaten: {vergleich}, "
                        + (
                            "guter PV-Tag"
                            if gueter_tag
                            else f"unter Gut-Schwelle {legionellen_cfg.pv_prognose_schwelle_gut:.0f} Wh/m²"
                        )
                        + ")"
                    )
                    save_plan(state)


async def check_periodic_tasks(session, state, last_vpn_check):
    """Führt zeitgesteuerte Hintergrundaufgaben aus."""
    now_dt = _state_now(state)
    now_local = now_dt
    
    # 1. VPN Check -- alte/ungültige Snapshots dürfen den Loop nicht beenden.
    last_vpn_check = _as_local_datetime(last_vpn_check, state.local_tz)
    if last_vpn_check is None:
        last_vpn_check = now_dt - timedelta(seconds=VPN_CHECK_INTERVAL_SEC)
    vpn_due = (
        safe_timedelta(now_dt, last_vpn_check, state.local_tz).total_seconds()
        >= VPN_CHECK_INTERVAL_SEC
    )
    if vpn_due:
        await check_vpn_status(state)
        last_vpn_check = now_dt
    
    # 2. Solar Forecast (alle FORECAST_UPDATE_INTERVAL_HOURS)
    last_forecast_update = _as_local_datetime(
        getattr(state, "last_forecast_update", None), state.local_tz
    )
    forecast_due = (
        last_forecast_update is None
        or safe_timedelta(now_local, last_forecast_update, state.local_tz).total_seconds()
        >= FORECAST_UPDATE_INTERVAL_HOURS * 3600
    )
    if forecast_due:
        # Retry-Throttle: Ein Fehlversuch (Netz/DNS weg) darf NICHT im
        # 10-s-Loop-Takt wiederholt werden - sonst API-/Log-Spam. Erst nach
        # FORECAST_RETRY_INTERVAL_MIN erneut fragen.
        letzter_versuch = _as_local_datetime(
            getattr(state, "last_forecast_attempt", None), state.local_tz
        )
        versuch_faellig = (
            letzter_versuch is None
            or safe_timedelta(now_local, letzter_versuch, state.local_tz).total_seconds()
            >= FORECAST_RETRY_INTERVAL_MIN * 60
        )
    else:
        versuch_faellig = False

    if versuch_faellig:
        state.last_forecast_attempt = now_local
        rad_today, rad_tomorrow, rad_day2, sr_today, ss_today, sr_tomorrow, ss_tomorrow, hourly_today_wm2, forecast_tage = await get_solar_forecast(session, state.config)
        # Nur ein vollständiger Tagesforecast gilt als erfolgreich. Sonst
        # dürfen weder alte Prognose noch alter Legionellenplan weiterlaufen.
        if any(value is None for value in (rad_today, rad_tomorrow, rad_day2)):
            state.last_forecast_update = None
            pcl._set_stale_forecast(state)
            # open-meteo hatte bis hierher keinen eigenen Fehlerpfad: der
            # Aufrufer sah nur "keine Daten" und konnte einen
            # Verbindungsausfall nicht von einem echten Wetterstand
            # unterscheiden. Die Fehlersammlung fuer den Telegram-Alarm
            # blieb dadurch dauerhaft leer.
            track_api_error(state, "open-meteo", "keine_daten")
        else:
            state.solar.forecast_today = rad_today
            state.solar.forecast_hourly_wm2 = hourly_today_wm2
            state.solar.forecast_tomorrow = rad_tomorrow
            state.solar.forecast_day2 = rad_day2
            # BUGFIX (21.10.2026): Die Tagesprognose fuer die kommenden
            # Tage (bis 7 Tage im Voraus) wird im State gehalten. Die
            # Legionellenplanung unten nutzt die lokale Variable (sie
            # steht im selben Block), das State-Feld macht die Auswahl in
            # der WebApp nachvollziehbar.
            state.solar.forecast_tage_wh_m2 = forecast_tage or None
            state.solar.sunrise_today = sr_today
            state.solar.sunset_today = ss_today
            state.sunrise_tomorrow = sr_tomorrow
            state.sunset_tomorrow = ss_tomorrow
            state.last_forecast_update = now_local
            state.forecast_stale = False
            state.forecast_age_s = 0

            # --- Sommer-Modus ---
            _bewerte_sommer_modus(state, now_local, rad_today, rad_tomorrow, rad_day2)
            # --- Legionellenprophylaxe Planung ---
            rad_today_wh = normalize_forecast_wh_qm(rad_today)
            rad_tomorrow_wh = normalize_forecast_wh_qm(rad_tomorrow)
            rad_day2_wh = normalize_forecast_wh_qm(rad_day2)
            _plane_legionellen(
                state, now_local, forecast_tage,
                rad_today_wh, rad_tomorrow_wh, rad_day2_wh,
            )

    return last_vpn_check

##: Mindestabstand zwischen zwei Telegram-"Kompressor blockiert"-Alarmen.
##: Nach jedem Kompressorlauf wechseln die Sperrgründe im Sekundentakt
##: (Mindestpause -> Start-Antizipation -> Mindestpause -> ...). Ohne diese
##: Drosselung entstünde pro Wechsel eine Nachricht.
ALARM_MINUTEN_MINIMUM = 15.0


async def check_and_send_alerts(session, state):
    """Prüft auf Änderungen im blocking_reason und sendet sofortige Telegram-Alarme (einmalig)."""
    current_blocking = state.control.blocking_reason
    
    # Normalisierung: Dynamische Teile (Zeiten, Temperaturen) entfernen
    # Beispiel: "Min. Pause (noch 1m 10s)" -> "Min. Pause"
    # Beispiel: "Verdampfer zu kalt (5.0°C < 6°C)" -> "Verdampfer zu kalt"
    # Beispiel: "Sensorfehler: T_Oben invalid" -> "Sensorfehler"
    import re
    def normalize(text):
        if not text:
            return ""
        # 1. Alles in Klammern entfernen (Zeiten, Werte)
        res = re.sub(r'\(.*?\)', '', text)
        # 2. Alles nach Doppelpunkt entfernen (Details)
        res = res.split(':')[0]
        return res.strip()

    current_type = normalize(current_blocking)
    current_code = _blocking_code(current_blocking)

    # Normalzustand statt Stoerung: der Boiler ist bereits heiss genug, oder
    # eine Taktschutz-Sperre (Mindestpause/Mindestlaufzeit/Start-Antizipation)
    # verhindert bewusst einen Start. Das ist gewolltes Verhalten, kein
    # Eingriff und kein Grund fuer einen Alarm. Sichtbar bleibt es in Log und
    # WebApp, Telegram bleibt still.
    if current_blocking and current_code in INFO_BLOCKING_CODES:
        state.control.blocking_code = current_code
        state.control.last_blocking_reason = current_blocking
        # Drosselung je Sperrfamilie: Vorher teilten sich alle vier Faelle
        # EINEN 30-Minuten-Merkspeicher. Ein Wechsel (z.B. von der
        # Startnaehe-Sperre zur Mindestpause) wurde dadurch gar nicht
        # protokolliert - die neue Sperre blieb unsichtbar.
        if check_log_throttle(
            state, f"log_sperre_{current_code}", interval_minutes=30
        ):
            logging.info(
                "%s (Sperre '%s'): %s",
                _INFO_MELDUNGEN.get(current_code, _INFO_FALLBACK),
                current_code,
                current_blocking,
            )
        return

    last_type = getattr(state.control, 'last_alert_type', "")
    try:
        now_alert = _state_now(state)
    except (TypeError, ValueError):
        now_alert = datetime.now()
    last_attempt = getattr(state.control, "_last_alert_attempt_at", None)
    raw_retry_count = getattr(state.control, "_alert_retry_count", 0)
    retry_count = int(raw_retry_count) if isinstance(raw_retry_count, (int, float)) else 0
    failed_type = getattr(state.control, "_last_alert_failed_type", None)
    if not isinstance(failed_type, str):
        failed_type = None
    if (
        current_code == failed_type
        and current_blocking
        and isinstance(last_attempt, datetime)
        and safe_timedelta(now_alert, last_attempt, state.local_tz).total_seconds()
        < min(300, 15 * (2 ** min(retry_count - 1, 4)))
    ):
        state.control.last_blocking_reason = current_blocking
        return

    if current_code != last_type:
        if current_blocking:
            state.control.blocking_code = current_code
        else:
            state.control.blocking_code = None
        # Filtere bekannte Infos, die keine Alarme sein sollen
        is_solar = "Solarfenster" in current_type
        is_zieltemp = "Zieltemp" in current_type

        # Globale Mindestpause zwischen zwei Telegram-Alarmen: Nach jedem
        # Kompressorlauf wechseln die Sperrgruende im Sekundentakt
        # (Mindestpause -> Start-Antizipation -> Mindestpause ...). Ohne diese
        # Sperre entstuende je ein Alarm pro Wechsel. Echte Stoerungen fallen
        # weiterhin sofort auf, werden aber hoechstens alle
        # ALARM_MINUTEN_MINIMUM gesendet.
        # Ausgenommen ist der Retry einer bereits fehlgeschlagenen Zustellung:
        # er gehoert zum selben Alarm und darf die Drossel nicht verbrauchen.
        ist_retry = bool(failed_type) and current_code == failed_type
        if not ist_retry and current_blocking and not (is_solar or is_zieltemp):
            if not check_log_throttle(
                state, "log_alarm_global_drossel", interval_minutes=ALARM_MINUTEN_MINIMUM
            ):
                logging.debug(
                    "Alarm gedrosselt (Sperre '%s', bereits kuerzlich gemeldet)",
                    current_code,
                )
                state.control.last_blocking_reason = current_blocking
                return

        if current_blocking and not (is_solar or is_zieltemp):
            # Boiler-Max-Naehe: pro Tag nur 1x senden (sonst Telegram-Spam
            # bei vollem Boiler an sonnigen Tagen - Empfehlung 3.1).
            sende_erlaubt = True
            if "Boiler-Max-Naehe" in current_type:
                sende_erlaubt = check_log_throttle(
                    state, "log_boiler_naehe_alert", interval_minutes=24 * 60)
            if sende_erlaubt:
                emoji = "⚠"
                if any(x in current_type for x in ["Fehler", "Sicherheit", "🚨"]):
                    emoji = "🚨"
                elif any(x in current_type for x in ["Pause", "Mindestlaufzeit"]):
                    emoji = "⏳"

                # Wir schicken die VOLLE Nachricht (inkl. Details/Zeit) beim ersten Mal
                msg = f"{emoji} *Kompressor blockiert:* {escape_markdown(current_blocking)}"
                logging.info(f"Sende Einmal-Alarm: {current_type} (Voll: {current_blocking})")
                delivered = await control_logic.send_telegram_message(
                    session, state.config.Telegram.CHAT_ID, msg, state.config.Telegram.BOT_TOKEN, parse_mode="Markdown"
                )
                if delivered:
                    state.control.last_alert_type = current_code
                    state.control._last_alert_failed_type = None
                    state.control._alert_retry_count = 0
                else:
                    state.control._last_alert_failed_type = current_code
                    state.control._last_alert_attempt_at = _state_now(state)
                    state.control._alert_retry_count += 1
                    logging.warning(
                        "Telegram-Alarm nicht zugestellt: %s (Versuch %d)",
                        current_type, state.control._alert_retry_count,
                    )
    
    if not current_blocking:
        state.control.blocking_code = None
        state.control.last_alert_type = ""
        state.control._last_alert_attempt_at = None
        state.control._last_alert_failed_type = None
        state.control._alert_retry_count = 0
    # Der technische Statuswechsel wird weiterhin für andere Zwecke geloggt/gespeichert
    state.control.last_blocking_reason = current_blocking

def _wende_set_mode_an(state, params):
    """Setzt Bademodus/Urlaubsmodus und persistiert sie (auch bei Sensorfehler).

    Befund 17.12.2026: Der Bademodus-Schalter hing an ``run_logic_step`` und
    damit an ``data_update_ok`` - bei kaputter Sensorlage wurde ``set_mode``
    still verworfen. Ein Bedienmodus braucht keine Sensordaten, deshalb wird
    er wie Not-Aus/Aufhebung vor der Kontrollphase angewandt.
    """
    from modi import setze_modus

    daten = params or {}
    mode = daten.get("mode")
    active = bool(daten.get("active"))
    if not setze_modus(state, mode, active):
        return False
    try:
        import modi_persistenz
        modi_persistenz.speichere_modi(state)
    except Exception:
        logging.exception("Modi-Zustand konnte nicht gespeichert werden")
    return True


async def _fuehre_sperrbefehle_aus(session, state, befehle):
    """Fuehrt Not-Aus, Aufhebung und set_mode sofort aus; Rest zurueck.

    Bewusst getrennt von ``run_logic_step``: dort liegt die Abarbeitung
    der manuellen Befehle, und ``_run_control_phase`` ruft dieses nur auf,
    wenn der Sensor-Update erfolgreich war. Sonst kehrt sie frueh zurueck
    (``data_update_ok``) - und die Befehlsschiene wird gar nicht geleert.
    Ein Not-Aus, der genau bei kaputter Sensorlage liegen bleibt, ist der
    schlimmste Fall: Die Anlage laeuft weiter, weil niemand den Befehl
    abholt. Dasselbe gilt fuer Bademodus/Urlaubsmodus: sie brauchen keine
    Sensorwerte und duerfen nicht an einem Sensorfehler scheitern.

    Nach einem Not-Aus wird der Rest verworfen: die Regelung endet gleich
    ohnehin, und ein wartendes ``force_on`` darf danach nichts einschalten.
    """
    rest = []
    for command, params in befehle:
        if command == "notaus":
            await notaus_ausloesen(
                state, params.get("grund") or "ueber Telegram/WebApp", session
            )
            return []
        if command == "notaus_aus":
            if notaus.notaus_loeschen():
                state.control.notaus_aktiv = False
                state.control.notaus_grund = None
                state.control.notaus_ts = None
                state.control.blocking_reason = None
                logging.warning(
                    "NOT-AUS aufgehoben, die Steuerung heizt wieder"
                )
            # Bei gescheiterter Loeschung bleibt die Sperre stehen und der
            # Zustand unveraendert - im Zweifel blockiert, nicht freigegeben.
            continue
        if command == "set_mode":
            _wende_set_mode_an(state, params)
            continue
        rest.append((command, params))
    return rest


async def run_logic_step(session, state, learning_engine=None, befehle=None):
    """Fuehrt einen Schritt der Steuerungslogik aus (Pareto-Prioritaeten)."""
    # Manuelle API-Befehle werden nur hier im Main-Loop verarbeitet.
    # Die Reihenfolge innerhalb eines Queue-Batches ist relevant: Ein späteres
    # force_on nach force_off darf nicht durch das frühere force_off verworfen
    # werden.
    manual_force_on = getattr(state.control, "manual_force_on_pending", False) is True
    force_off_requested = False
    # `befehle` kommt vom Main-Loop, der die Sperrbefehle bereits vorab
    # abgearbeitet hat. Ohne Argument wird die Queue hier direkt geleert -
    # das deckt direkte Aufrufe aus den Tests ab.
    for command, params in (befehle if befehle is not None else _pop_control_commands()):
        if command == "force_off":
            force_off_requested = True
            manual_force_on = False
            state.control.manual_force_on_pending = False
            # Auch ein manueller Off-Befehl muss den laufenden
            # Legionellen-Lifecycle sauber beenden.
            off_ok = await set_kompressor_status(state, False, force=True, end_grund="api_manuell")
            if not off_ok:
                state.control.blocking_reason = "Manuelles Ausschalten fehlgeschlagen"
                return None
            if getattr(state, "legionellen_aktiv", False):
                # Der zentrale Hardware-Stop hat den Lifecycle bereits bereinigt.
                # Kein zweites, abweichendes Nachpflegen hier.
                pass
        elif command == "set_mode":
            # Direkte Aufrufer (Tests) reichen set_mode hier herein; der
            # Main-Loop verarbeitet ihn bereits in _fuehre_sperrbefehle_aus.
            _wende_set_mode_an(state, params)
        elif command == "force_on":
            manual_force_on = True
            state.control.manual_force_on_pending = True
        elif command == "notaus":
            # NOT-AUS hat Vorrang vor allem anderen im Batch, auch vor einem
            # force_on. Der Rueckgabewert der Abschaltung wird bewusst nicht
            # ausgewertet: notaus_ausloesen loggt selbst lauter, wenn das
            # Ausschalten scheitert, und setzt stop_event in jedem Fall.
            await notaus_ausloesen(
                state, params.get("grund") or "ueber Telegram/WebApp", session
            )
            return None
        elif command == "notaus_aus":
            if notaus.notaus_loeschen():
                state.control.notaus_aktiv = False
                state.control.notaus_grund = None
                state.control.notaus_ts = None
                state.control.blocking_reason = None
                logging.warning(
                    "NOT-AUS aufgehoben, die Steuerung heizt wieder"
                )
            # Bei gescheiterter Loeschung bleibt die Sperre stehen und der
            # Zustand unveraendert - im Zweifel blockiert, nicht freigegeben.

    # Not-Aus sperrt die gesamte Kontrollphase. Auch ein force_on im selben
    # Batch darf danach nichts mehr einschalten.
    # Strikt `is True`: ein Mock/Truthy-Wert darf die Steuerung nicht
    # stilllegen, ein fehlendes Attribut erst recht nicht.
    if getattr(state.control, "notaus_aktiv", False) is True:
        if state.control.kompressor_ein:
            await notaus_ausloesen(state, "Nachlaufabsicherung", session)
        elif check_log_throttle(state, "log_notaus_return", interval_minutes=10):
            # Der Kompressor ist bereits aus, deshalb feuert im Normalfall
            # nichts. Genau deshalb war dieser Pfad 12,5 Stunden lang
            # unsichtbar: kein Log, kein blocking_reason, keine Regel.
            logging.warning(
                "Kontrollphase durch NOT-AUS uebersprungen - Grund: %s, "
                "seit %s. Regelbewertung und Entscheidungslog entfallen.",
                state.control.notaus_grund or "unbekannt",
                state.control.notaus_ts or "unbekannt",
            )
        return None

    # Nur ein reiner Off-Batch beendet diesen Durchlauf. Folgt danach ein
    # force_on im selben Batch, wird der On-Wunsch noch in diesem Zyklus
    # nach den Sicherheitsprüfungen ausgeführt.
    if force_off_requested and not manual_force_on:
        # Auch dieser Return war bisher völlig stumm: kein blocking_reason,
        # keine Regelbewertung, kein Logeintrag. Da beide frühen Returns in
        # derselben Konstellation auftreten (Sperre bei ausgeschaltetem
        # Kompressor), ist die Unterscheidung ohne diese Zeile unmöglich.
        if check_log_throttle(state, "log_force_off_return", interval_minutes=10):
            logging.warning(
                "Kontrollphase nur wegen eines Off-Befehls uebersprungen - "
                "Regelbewertung und Entscheidungslog entfallen fuer diesen Zyklus."
            )
        return None

    # 1. Druckschalter & Config
    if not await pcl.check_pressure_and_config(
            session, state, handle_pressure_check, set_kompressor_status
        ):
        return None  # Druckfehler: Restliche Logik ueberspringen

    # 2. Kompressor-Verifizierung
    if state.control.kompressor_ein:
        is_running, error_msg = await control_logic.verify_compressor_running(state, session, state.sensors.t_verd, state.sensors.t_unten)
        if not is_running and state.kompressor_verification_error_count >= COMPRESSOR_VERIFICATION_ERROR_THRESHOLD:
            logging.error(f"Kompressor-Verifizierung fehlgeschlagen (2x): {error_msg} - Schalte aus!")
            await set_kompressor_status(
                state, False, force=True, end_grund="kompressor_verifizierung"
            )
            state.control.ausschluss_grund = "Kompressor laeuft nicht (Verifizierung fehlgeschlagen)"
            # Explizite Neustartsperre statt Zukunftszeitstempel in last_compressor_off_time
            pcl.setze_neustartsperre(state, minuten=10)

    # 3. Sensoren & Safety (Sicherheits-Check)
    # `pcl.check_safety_limits` bündelt ALLE Schutzabschaltungen: Sensor-
    # pruefung, Ueberhitzung (oben + unten) und den Verdampfer-Eisfrei-Schutz.
    # Ein zweiter Aufruf waere redundant.
    #
    # BUGFIX (Befund 21.10.2026): Der Kommentar behauptete hier seit dem
    # 02.09.2026 eine Delegation an `safety_logic.check_sensors_and_safety` -
    # die es nicht gab. `check_safety_limits` rief die Schutzfunktion nie auf,
    # wodurch Verdampfer-Eisfrei-Schutz, Sensorfehler-Sperre und die
    # Ubertemperaturpruefung am unteren Fuehler tot waren. Die Delegation
    # existiert jetzt wieder (in check_safety_limits).
    if await pcl.check_safety_limits(session, state, state.sensors.t_oben, state.sensors.t_unten, state.sensors.t_mittig, state.sensors.t_verd, set_kompressor_status):
        if manual_force_on and pcl.notbetrieb.sensor_notbetrieb_aktiv(state):
            # Sensor-Notbetrieb (siehe notbetrieb.py): Ein manueller
            # force_on darf die reduzierte Ueberwachung NICHT umgehen -
            # es heizt nur der Notfallschutz. Der Wunsch wird verworfen.
            state.control.manual_force_on_pending = False
            _nb_fuehler = pcl.notbetrieb.sensor_notbetrieb_fuehler(state) or "?"
            state.control.blocking_reason = (
                f"Manuelles Einschalten im Sensor-Notbetrieb blockiert "
                f"(Fuehler '{_nb_fuehler}' defekt, nur Notfallschutz aktiv)"
            )
            logging.warning(state.control.blocking_reason)
            # Alarm ist Diagnose, nie Teil des Schutzpfads: ein Fehler
            # darin darf den Notbetrieb-Abbruch niemals brechen.
            try:
                await check_and_send_alerts(session, state)
            except Exception:
                logging.exception("Alarm nach Manual-Force-Sperre fehlgeschlagen")
            return False
        if manual_force_on:
            state.control.requested_rule_name = "API force_on"
            state.control.effective_rule_name = "API force_on"
            state.control.effective_source = "Manuell"
            state.control._lauf_start_regel = "API force_on"
            ok = await set_kompressor_status(state, True, force=True, end_grund="api_manuell")
            if not ok:
                state.control.blocking_reason = "Manuelles Einschalten blockiert: Sicherheitsprüfung/GPIO"
                # Befund 17.12.2026: Der Fehlschlag blieb im Log unsichtbar -
                # in der WebApp sah es aus, als haette der Knopf keine Funktion.
                logging.warning(state.control.blocking_reason)
            else:
                state.control.manual_force_on_pending = False
                logging.info("Manuelles Einschalten ueber WebApp/API ausgefuehrt")
            return bool(ok)
        # 4. Prioritaeten-Engine: Regel bewerten
        result = await pcl.determine_mode_and_setpoints(state, state.sensors.t_unten, state.sensors.t_mittig, learning_engine=learning_engine)
        
        # 5. Schaltentscheidung
        should_on = result.get("soll_einschalten", False)
        state.control._soll_einschalten = should_on

        # Gewinner-Regel fuer eindeutige AUS-Logs durchreichen
        # (unterscheidet "Regel X sagt AUS" von "keine Regel aktiv")
        gewinner = result.get("gewinner_ergebnis")
        gewinner_name = gewinner.name if gewinner is not None else None

        regelfuehler = result["regelfuehler"]
        ausschaltpunkt = state.control.aktueller_ausschaltpunkt
        einschaltpunkt = state.control.aktueller_einschaltpunkt

        if state.control.kompressor_ein:
            # Kompressor laeuft: Ausschalten pruefen
            await pcl.handle_compressor_off(
                state, session, regelfuehler, ausschaltpunkt,
                state.min_laufzeit, state.sensors.t_oben, set_kompressor_status,
                regel_name=gewinner_name
            )
        else:
            # Kompressor aus: Einschalten pruefen
            await pcl.handle_compressor_on(
                state, session, regelfuehler, einschaltpunkt, ausschaltpunkt,
                state.min_laufzeit, state.min_pause, state.sensors.t_oben,
                state.sensors.t_mittig,
                set_kompressor_status,
                # Der Gewinner wird fuer die Start-Antizipation gebraucht:
                # `active_rule_name` ist im Aus-Zustand per Definition None,
                # die PV-Mindestlaufzeit (10 min) wuerde dadurch nie greifen.
                regel_name=gewinner_name,
            )
        
        # 6. Sofort-Alarme pruefen
        await check_and_send_alerts(session, state)

        # 7. Legionellen-Lifecycle nach dem tatsächlichen Hardware-Start
        await _aktualisiere_legionellen_lifecycle(session, state, result)
        if not state.legionellen_aktiv and state.legionellen_temp_override is not None:
            state.legionellen_temp_override = None
    return None


# Die CSV-/last_state-Helfer (build_heizungsdaten_zeile,
# restore_persisted_compressor_pause, write_last_state_snapshot, _fmt_temp,
# LAST_STATE_FILE) liegen in `main_state_io.py`. Re-Export vor dem __main__-Block.


# LCD-Schutz (Befund 07.12.2026, 121 min Log-/CSV-Luecke ohne Neustart):
# Der I2C-Write ist synchron und kann ohne Exception haengen. Er laeuft
# deshalb in einem Thread mit harter Deadline; ein Lock verhindert
# parallele Writes (ein abgebrochener Thread kann nativ weiterlaufen),
# und nach LCD_FEHLER_BIS_PAUSE Fehlern wird das Display fuer
# LCD_PAUSE_NACH_FEHLERN_SEC ausgesetzt statt die Schleife zu belasten.
_lcd_schreib_lock = threading.Lock()
_lcd_fehler_zaehler = 0
_lcd_fehler_fenster_start_mono: float | None = None
_lcd_pause_bis_mono: float | None = None
_lcd_warnung_zuletzt_mono: float | None = None
# Erholungszustand (Befund 14.12.2026): Nach einer Pause wurde derselbe
# (ggf. desynchronisierte) LCD-/Bus-Zustand weiterverwendet. Jetzt wird
# nach der Pause der Bus per Clock-Pulse zurueckgesetzt; hilft das nicht,
# wird das LCD neu initialisiert. Zaehler fuer /health (Diagnose).
_lcd_letzter_write_mono: float | None = None
_lcd_pause_reset_noetig: bool = False
_lcd_bus_resets: int = 0
_lcd_reinits: int = 0


def _lcd_warnung_darf(state, schluessel: str) -> bool:
    """Warn-Drossel: gleichartige LCD-Warnungen hoechstens 1x je Intervall.

    Ein sporadischer I2C-Haenger schreibt sonst alle paar Minuten dieselbe
    Warnung ins Log (Befund 13.12.2026). Der Zaehler/Fenster bleibt davon
    unberuehrt - nur das Log wird ruhig. Der Schluessel bleibt fuer
    spaetere Trennung (timeout/fehler) reserviert.
    """
    global _lcd_warnung_zuletzt_mono
    jetzt = _state_monotonic(state)
    if (_lcd_warnung_zuletzt_mono is not None
            and jetzt - _lcd_warnung_zuletzt_mono < LCD_WARNUNG_DROSSEL_SEC):
        return False
    _lcd_warnung_zuletzt_mono = jetzt
    return True


def _lcd_fehler_vermerken(state) -> None:
    """Fehler/Timeout im Fenster zaehlen; ab der Schwelle das LCD pausieren."""
    global _lcd_fehler_zaehler, _lcd_pause_bis_mono, _lcd_fehler_fenster_start_mono, _lcd_pause_reset_noetig
    jetzt = _state_monotonic(state)
    if (_lcd_fehler_fenster_start_mono is None
            or jetzt - _lcd_fehler_fenster_start_mono > LCD_FEHLER_FENSTER_SEC):
        _lcd_fehler_fenster_start_mono = jetzt
        _lcd_fehler_zaehler = 0
    _lcd_fehler_zaehler += 1
    if _lcd_fehler_zaehler >= LCD_FEHLER_BIS_PAUSE:
        _lcd_pause_bis_mono = jetzt + LCD_PAUSE_NACH_FEHLERN_SEC
        _lcd_pause_reset_noetig = True
        logging.warning(
            "LCD nach %d Fehlversuchen fuer %ds pausiert - Anzeige aus, "
            "Regelung/Logging laufen weiter",
            _lcd_fehler_zaehler, LCD_PAUSE_NACH_FEHLERN_SEC,
        )
        _lcd_fehler_zaehler = 0
        _lcd_fehler_fenster_start_mono = None


def _lcd_bus_erholung(state, manager) -> None:
    """Nach einer Pause: LCD neu initialisieren (frisches RPLCD-Objekt).

    Laeuft synchron im Worker-Thread des Aufrufers - I2C-Zugriffe duerfen
    die Hauptschleife nie blockieren, deshalb wird diese Funktion nur aus
    _runner heraus aufgerufen.

    Review 15.12.2026: KEIN GPIO-Bit-Banging mehr auf SCL/SDA. RPi.GPIO
    schaltet die Pin-Funktion von ALT0 auf GPIO um und nimmt damit dem
    Kernel-I2C-Treiber (bcm2835) die Pins - der Bus waere danach bis zum
    Neustart tot. Die Erholung laeuft ueber ein frisches CharLCD
    (Init-Sequenz ueber den normalen I2C-Treiber); zusaetzlich versucht
    write_lcd() nach einem Fehler selbst eine Neuinitialisierung.
    """
    global _lcd_reinits, _lcd_pause_reset_noetig
    if not _lcd_pause_reset_noetig:
        return
    _lcd_pause_reset_noetig = False
    try:
        if hasattr(manager, "reinitialisiere_lcd") and callable(manager.reinitialisiere_lcd):
            if manager.reinitialisiere_lcd():
                _lcd_reinits += 1
    except Exception:  # noqa: BLE001 - Erholung darf nie werfen
        logging.debug("LCD-Erholung fehlgeschlagen", exc_info=True)


_lcd_watch_tasks: set[asyncio.Task] = set()


def _lcd_timeout_verarbeiten(state, manager, timeout: float) -> None:
    if _lcd_warnung_darf(state, "timeout"):
        _detail = ""
        try:
            _teile = [
                str(getattr(manager, "_lcd_fortschritt", "") or ""),
                str(getattr(manager, "_lcd_letzter_fehler", "") or ""),
            ]
            _teile = [t for t in _teile if t]
            if _teile:
                _detail = " (" + "; ".join(_teile) + ")"
        except Exception:  # Diagnose darf nie werfen
            _detail = ""
        logging.warning(
            "LCD-Write nach %.1fs nicht fertig (I2C haengt?)%s - "
            "Anzeige uebersprungen, CSV/Regelung laufen weiter",
            timeout, _detail,
        )
    _lcd_fehler_vermerken(state)


def _lcd_ergebnis_verarbeiten(state, manager, ausgang: dict[str, object]) -> None:
    global _lcd_letzter_write_mono
    if "fehler" in ausgang:
        if _lcd_warnung_darf(state, "fehler"):
            logging.error("LCD-Write fehlgeschlagen: %s", ausgang["fehler"])
        _lcd_fehler_vermerken(state)
    elif ausgang.get("ergebnis") is False:
        if _lcd_warnung_darf(state, "fehler"):
            _fehl = str(getattr(manager, "_lcd_letzter_fehler", "") or "unbekannt")
            logging.warning(
                "LCD-Write fehlgeschlagen (%s) - Anzeige uebersprungen, "
                "naechster Zyklus initialisiert neu", _fehl)
        _lcd_fehler_vermerken(state)
    else:
        _lcd_letzter_write_mono = _state_monotonic(state)
    # Erfolg loescht das Fehlerfenster NICHT mehr: sonst setzt ein einzelner
    # erfolgreicher Write die Haenger-Historie zurueck und die Pause greifen
    # bei sporadischen Haengern nie (Befund 13.12.2026).


async def _lcd_watch_thread(state, manager, thread, ausgang, timeout: float) -> None:
    try:
        await asyncio.wait_for(
            asyncio.to_thread(thread.join), timeout=timeout
        )
    except asyncio.TimeoutError:
        _lcd_timeout_verarbeiten(state, manager, timeout)
        return
    except asyncio.CancelledError:
        raise
    except Exception:
        logging.debug("LCD-Watcher fehlgeschlagen", exc_info=True)
        return
    _lcd_ergebnis_verarbeiten(state, manager, ausgang)


async def _schreibe_lcd_sicher(state, zeilen) -> None:
    """LCD-Write entkoppelt ausfuehren; Fehler/Timeout nie weiterreichen.

    Der synchrone I2C-Zugriff laeuft via asyncio.to_thread mit Deadline.
    ``asyncio.wait_for`` kann einen haengenden nativen Thread nicht
    abbrechen - deshalb Lock (kein paralleler Write) plus Pause nach
    mehreren Fehlern. Ein LCD-Fehler darf CSV/Regelung niemals stoppen.
    """
    global _lcd_fehler_zaehler, _lcd_pause_bis_mono, _lcd_letzter_write_mono
    if _lcd_pause_bis_mono is not None:
        if _state_monotonic(state) < _lcd_pause_bis_mono:
            return
        _lcd_pause_bis_mono = None
        logging.info("LCD-Pause abgelaufen - Anzeige wird wieder versucht")
    manager = hardware_manager
    if manager is None or _lcd_schreib_lock.locked():
        return
    # Mindest-Schreibabstand: Das Display muss nicht alle 10 s neu
    # geschrieben werden - unveraenderte Anzeige bleibt stehen. Der
    # Zeilen-Cache in write_lcd ueberspringt zusaetzlich gleiche Zeilen.
    jetzt_mono = _state_monotonic(state)
    if (_lcd_letzter_write_mono is not None
            and jetzt_mono - _lcd_letzter_write_mono < LCD_MIN_WRITE_SEC
            and not _lcd_pause_reset_noetig):
        return
    vollrefresh = bool(getattr(manager, "_lcd_vollrefresh_noetig", False))
    timeout = LCD_FULL_REFRESH_TIMEOUT_SEC if vollrefresh else LCD_WRITE_TIMEOUT_SEC
    _lcd_schreib_lock.acquire()
    ausgang: dict[str, object] = {}

    def _runner() -> None:
        # Der Lock gehoert zum Worker: Bei einem Timeout haelt er ihn so
        # lange, bis der native I2C-Aufruf wirklich zurueckkehrt. Dadurch
        # kann kein zweiter Write parallel auf dem Bus landen.
        try:
            _lcd_bus_erholung(state, manager)
            ausgang["ergebnis"] = manager.write_lcd(*zeilen)  # type: ignore[union-attr]
        except Exception as exc:  # noqa: BLE001 - wird unten nur geloggt/gezaehlt
            ausgang["fehler"] = exc
        finally:
            _lcd_schreib_lock.release()

    thread = threading.Thread(target=_runner, daemon=True, name="lcd-write")
    try:
        thread.start()
    except Exception:
        logging.exception("LCD-Worker konnte nicht gestartet werden")
        _lcd_schreib_lock.release()
        _lcd_fehler_vermerken(state)
        return
    if vollrefresh:
        # Full-Refresh nicht in der Hauptschleife abwarten. Der Watcher
        # uebernimmt Timeout, Fehlerzaehlung und Erfolg asynchron.
        task = asyncio.create_task(
            _lcd_watch_thread(state, manager, thread, ausgang, timeout)
        )
        _lcd_watch_tasks.add(task)
        task.add_done_callback(_lcd_watch_tasks.discard)
        return

    try:
        await asyncio.wait_for(
            asyncio.to_thread(thread.join),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        if _lcd_warnung_darf(state, "timeout"):
            # Detail aus dem Worker (Review 15.12.2026): welcher Schritt
            # haengt (Zeile/Zeichen) bzw. welcher Fehler zuletzt kam - statt
            # nur "I2C haengt?" zu raten.
            _detail = ""
            try:
                _teile = [
                    str(getattr(manager, "_lcd_fortschritt", "") or ""),
                    str(getattr(manager, "_lcd_letzter_fehler", "") or ""),
                ]
                _teile = [t for t in _teile if t]
                if _teile:
                    _detail = " (" + "; ".join(_teile) + ")"
            except Exception:  # noqa: BLE001 - Diagnose darf nie werfen
                _detail = ""
            logging.warning(
                "LCD-Write nach %.1fs nicht fertig (I2C haengt?)%s - "
                "Anzeige uebersprungen, CSV/Regelung laufen weiter",
                timeout, _detail,
            )
        _lcd_fehler_vermerken(state)
        return
    if "fehler" in ausgang:
        if _lcd_warnung_darf(state, "fehler"):
            logging.error("LCD-Write fehlgeschlagen: %s", ausgang["fehler"])
        _lcd_fehler_vermerken(state)
    elif ausgang.get("ergebnis") is False:
        # Schreibt der Worker False (I/O-Fehler im write_lcd), den Grund
        # gedrosselt sichtbar machen - vorher stand nur der Zaehler.
        if _lcd_warnung_darf(state, "fehler"):
            _fehl = str(getattr(manager, "_lcd_letzter_fehler", "") or "unbekannt")
            logging.warning(
                "LCD-Write fehlgeschlagen (%s) - Anzeige uebersprungen, "
                "naechster Zyklus initialisiert neu", _fehl)
        _lcd_fehler_vermerken(state)
    else:
        _lcd_letzter_write_mono = _state_monotonic(state)
    # Erfolg loescht das Fehlerfenster NICHT mehr: sonst setzt ein einzelner
    # erfolgreicher Write die Haenger-Historie zurueck und die Pause greift
    # bei sporadischen Haengern nie (Befund 13.12.2026).


async def log_system_state(state):
    """Schreibt CSV-Log, aktualisiert LCD und loggt Temperaturen + Entscheidungen."""
    # Stunde einmalig pruefen, damit auch ein dauerhaft laufender Pi
    # heizungsdaten.csv zum Monatswechsel atomar archiviert.
    if check_log_throttle(state, "_last_csv_rotation_check", interval_minutes=60.0):
        archiv = rotiere_csv_monatlich(HEIZUNGSDATEN_CSV)
        if archiv:
            logging.info(f"CSV-Monatsrotation im Betrieb: {archiv}")

    # Temperaturmaxima des laufenden Zyklus mit jedem 10-s-Sample fortschreiben.
    update_cycle_maxima(state)

    # 1. Temperatur- und Entscheidungs-Logging (gethrottelt alle 5 Min)
    if check_log_throttle(state, '_last_temp_log', interval_minutes=5.0):
        # Ein fehlender Sensor ist "n/a", nicht "0.0°C" (Review 14.12.2026):
        # `t_oben or 0` las sich im Log wie eine echte Messung bei 0 Grad.
        def _fmt_temp(c):
            if c is None:
                return "n/a"
            try:
                return f"{float(c):.1f}°C"
            except (TypeError, ValueError):
                return "n/a"

        logging.info(
            f"Sensoren: Oben={_fmt_temp(getattr(state.sensors, 't_oben', None))} | "
            f"Mittig={_fmt_temp(getattr(state.sensors, 't_mittig', None))} | "
            f"Unten={_fmt_temp(getattr(state.sensors, 't_unten', None))} | "
            f"Verd={_fmt_temp(getattr(state.sensors, 't_verd', None))}"
        )
        komp_status = "EIN" if state.control.kompressor_ein else "AUS"
        # Kontext-Anreicherung (Empfehlung "Log-Analyse"): PV-Leistung,
        # Einspeisung, SOC und Datenalter der letzten Solax-Daten direkt in
        # die Status-Zeile schreiben, damit Entscheidungen aus dem Log heraus
        # ohne Nachrecherche nachvollziehbar sind.
        def _fmt_w(w):
            if w is None:
                return "n/a"
            try:
                return f"{float(w):.0f}W"
            except (TypeError, ValueError):
                return "n/a"

        def _fmt_soc(w):
            if w is None:
                return "n/a"
            try:
                return f"{float(w):.0f}%"
            except (TypeError, ValueError):
                return "n/a"

        def _fmt_batt(w):
            # Nutzerwunsch 15.12.2026: Richtung der Batterie sichtbar machen.
            # Solax-Rohwert: + = laedt, - = entlaedt (energy_source.py).
            # Ausgeschrieben, weil das Vorzeichen allein nicht selbsterklaerend
            # ist: "Batt=+312W laedt" / "Batt=-450W entlaedt" / "Batt=0W".
            if w is None:
                return "n/a"
            try:
                wert = float(w)
            except (TypeError, ValueError):
                return "n/a"
            if wert > 0.5:
                return f"+{wert:.0f}W laedt"
            if wert < -0.5:
                return f"{wert:.0f}W entlaedt"
            return "0W"

        solar_now = _state_now(state)
        last_call = getattr(state.solar, 'last_api_call', None)
        alter_s = None
        if last_call is not None:
            try:
                alter_s = round(max((solar_now - last_call).total_seconds(), 0))
            except (TypeError, ValueError):
                alter_s = None
        alter_txt = "n/a" if alter_s is None else f"{alter_s}s"
        # Stale-Daten-Marker (Empfehlung 3.5): Kennzeichnet Entscheidungen, die
        # auf veralteten Solax-Daten beruhen - fuer die spätere Analyse sofort
        # erkennbar, ob eine Ausschaltung einer Stillstand-Phase geschuldet war.
        #
        # BEFUND 18.10.2026: Angezeigt wurde erst ab der Pausengrenze
        # (15 min). Um 18:40 stand "Alter=427s" (7 min) ohne Hinweis, obwohl
        # die Regelung mit 7 Minuten alten Werten entschied und die Meldung
        # "Solax-Refresh nach 45s nicht fertig" schon lief. Jetzt gibt es eine
        # Vorwarnstufe (`SOLAR_DATA_ALTER_WARNUNG_MIN`, 5 min) - die Regeln
        # pausieren weiterhin erst bei SOLAR_DATA_STALE_THRESHOLD_MIN.
        stale_flag = ""
        if alter_s is not None and alter_s >= SOLAR_DATA_ALTER_WARNUNG_MIN * 60:
            if alter_s > SOLAR_DATA_STALE_THRESHOLD_MIN * 60:
                stale_flag = " | STALE"
            else:
                stale_flag = " | Daten altern"

        # Aktuelle Energiequelle (PV/Batterie/Netz/"keine Quelle") - sie
        # erklaert zusammen mit Batt/Haus, warum der Speicher gerade so
        # versorgt ist (Nutzerwunsch 15.12.2026).
        quelle_txt = (
            getattr(state.control, "source_current", None)
            or getattr(state.solar, "energy_source", None)
            or "n/a"
        )
        log_line = (
            f"Status: {komp_status} | "
            f"EP={_fmt_temp(getattr(state.control, 'aktueller_einschaltpunkt', None))} | "
            f"AP={_fmt_temp(getattr(state.control, 'aktueller_ausschaltpunkt', None))} | "
            f"PV={_fmt_w(getattr(state.solar, 'pv_erzeugung', None))} | "
            f"Einspeis={_fmt_w(getattr(state.solar, 'feedinpower', None))} | "
            f"SOC={_fmt_soc(getattr(state.solar, 'soc', None))} | "
            # Nutzerwunsch 15.12.2026: Batterie-Richtung + Hausverbrauch,
            # damit die Energiebilanz in einer Zeile lesbar ist.
            f"Batt={_fmt_batt(getattr(state.solar, 'batpower', None))} | "
            f"Haus={_fmt_w(getattr(state.solar, 'hausverbrauch', None))} | "
            f"Quelle={quelle_txt} | "
            f"Alter={alter_txt}{stale_flag}"
        )
        # PV-Fenster (Nutzerfrage 18.10.2026): ausserhalb zaehlt die
        # PV-Momentanmessung nicht mehr als Quelle - das gehoert sichtbar
        # in die Statuszeile, sonst wirkt der wartende Zustand wie eine
        # Stoerung. Innerhalb zeigt die Zeile jetzt das Fensterende (Ende der
        # letzten Prognose-Stunde), damit erkennbar ist, wie lange die
        # PV-Quelle noch zaehlt (Nutzerwunsch 15.12.2026).
        _pv_stunde = getattr(state.control, "pv_fenster_stunde", None)
        if getattr(state.control, "pv_fenster_ausserhalb", False):
            log_line += " | kein PV-Fenster"
        elif _pv_stunde is not None and getattr(
                state.control, "pv_fenster_aktiv", True):
            try:
                _pv_ende = (int(float(_pv_stunde)) + 1) % 24
                log_line += f" | PV-Fenster bis {_pv_ende:02d}:00"
            except (TypeError, ValueError):
                pass
        # Laufzeit des laufenden Zyklus: macht Mindestlaufzeit/Taktschutz im
        # Log nachvollziehbar (nur wenn der Kompressor laeuft).
        if state.control.kompressor_ein:
            _cr = getattr(getattr(state, "stats", None), "current_runtime", None)
            try:
                _lauf_min = (
                    int(max(_cr.total_seconds(), 0.0) // 60)
                    if _cr is not None else None
                )
            except (AttributeError, TypeError, ValueError):
                _lauf_min = None
            if _lauf_min is not None:
                log_line += f" | Laufzeit={_lauf_min}min"
        if state.control.blocking_reason:
            # "Boiler bereits heiss" ist ein Normalzustand und wird deshalb
            # nicht als Blockade gemeldet - sonst sieht die Stunden nach einer
            # Legionellenfahrt nach einer Stoerung aus.
            if _blocking_code(state.control.blocking_reason) in INFO_BLOCKING_CODES:
                log_line += f" | Info: {state.control.blocking_reason}"
            else:
                log_line += f" | Blocking: {state.control.blocking_reason}"
        # Laufzeit-Indikator (15.12.2026): PV-Ueberschuss bleibt ungenutzt,
        # weil der Start in der Mindestpause steht (Einspeisung statt Heizen).
        _pvung_seit = getattr(state.control, "pv_ungenutzt_seit", None)
        if _pvung_seit is not None:
            try:
                _pvung_min = max(
                    0.0, (solar_now - _pvung_seit).total_seconds() / 60.0
                )
                _pvung_txt = f" | PV-Ueberschuss ungenutzt ({_pvung_min:.0f} min"
                _pvung_w = getattr(
                    state.control, "pv_ungenutzt_einspeisung_w", None
                )
                if isinstance(_pvung_w, (int, float)):
                    _pvung_txt += f", {float(_pvung_w):.0f}W"
                log_line += _pvung_txt + ")"
            except (TypeError, ValueError):
                pass
        if getattr(state.control, "notaus_aktiv", False) is True:
            # Die Sperre setzt keinen blocking_reason und blieb deshalb im
            # Journal unsichtbar - die Statuszeile sah waehrend 12,5 Stunden
            # gesperrter Steuerung vollstaendig normal aus (03./04.10.2026).
            log_line += f" | NOT-AUS: {state.control.notaus_grund or 'aktiv'}"
        if state.control.active_rule_name:
            log_line += f" | Regel: {state.control.active_rule_name}"
        # Modus nur nennen, wenn er von der aktiven Regel abweicht (Modus =
        # zuletzt bestaetigter Gewinner; waehrend eines laufenden Zyklus ist
        # das i. d. R. dieselbe Regel) - spart doppelte Angaben (Review
        # 15.12.2026).
        if (state.control.previous_modus
                and state.control.previous_modus != state.control.active_rule_name):
            log_line += f" | Modus: {state.control.previous_modus}"
        logging.info(log_line)

    # 3. LCD Update
    # Fehlende Messwerte erscheinen als "--" statt "0.0" (Review 15.12.2026):
    # ein ausgefallener Fuehler sah auf dem Display wie eine echte Messung
    # bei 0 Grad aus. Eine echte 0.0 bleibt "0.0".
    def _lcd_wert(wert, nachkomma=1):
        if wert is None:
            return "--"
        try:
            return f"{float(wert):.{nachkomma}f}"
        except (TypeError, ValueError):
            return "--"

    pv_w = getattr(state.solar, "feedinpower", None)
    rule_name = getattr(state.control, 'active_rule_name', '') or ''
    if rule_name and len(rule_name) > 12:
        rule_name = rule_name[:12]
    await _schreibe_lcd_sicher(state, [
        f"E:{_lcd_wert(getattr(state.sensors, 't_oben', None))} U:{_lcd_wert(getattr(state.sensors, 't_unten', None))}",
        f"M:{_lcd_wert(getattr(state.sensors, 't_mittig', None))} V:{_lcd_wert(getattr(state.sensors, 't_verd', None), 0)}",
        f"{'ON' if state.control.kompressor_ein else 'OFF'} PV:{_lcd_wert(pv_w, 0)}W {rule_name[:7]}",
        f"{_lcd_wert(getattr(state.solar, 'soc', None), 0)}% {state.control.previous_modus[:7] if state.control.previous_modus else ''}",
    ])

    # 4. CSV Logging
    try:
        csv_file = HEIZUNGSDATEN_CSV
        log_dir = os.path.dirname(csv_file)
        # Wie beim Startcheck: Pfadpruefung asynchron, damit der 10-s-Takt
        # nicht von einem `exists()` auf der SD-Karte abhaengt (ASYNC240).
        if log_dir and not await aiofiles.os.path.exists(log_dir):
            await aiofiles.os.makedirs(log_dir)

        if not await aiofiles.os.path.exists(csv_file):
            async with aiofiles.open(csv_file, mode="w", encoding="utf-8") as f:
                await f.write(",".join(EXPECTED_CSV_HEADER) + "\n")
        # Optimization: Header check removed from loop (done at startup)

        csv_line = build_heizungsdaten_zeile(state)
        async with aiofiles.open(csv_file, mode="a", encoding="utf-8") as f:
            await f.write(",".join(csv_line) + "\n")
    except Exception as e:
        logging.error(f"Fehler beim Schreiben der CSV: {e}")

    # 5. Haltbarer Zustands-Schnappschuss auf der SD (ueberlebt harten Reset)
    write_last_state_snapshot(state)

# Die Diagnose-/RAM-/Startup-Helfer (_git_revision, _melde_unsauberen_lauf,
# _logge_speicher, _pruefe_ram_schwelle, _markiere_sensor_update_fehler)
# liegen in `main_diagnose.py`. Re-Export vor dem __main__-Block.


# Die Main-Loop-Phasen (_run_*_phase) liegen in `main_phases.py`
# (Router-Split). Re-Export vor dem __main__-Block, damit main_loop sie sieht.


async def main_loop():
    session = None
    try:
        session = await setup_application()

        # Versionsmarker: Welche Repo-Version dieses Log erzeugt hat (GitHub-Rev).
        # Damit laesst sich bei spaeteren Analysen der genaue Steuerungsstand
        # jedes Logs rekonstruieren.
        logging.info(f"Start WPSteuerung | GitHub-Rev: {_git_revision()}")

        # Send Startup Message
        if state.bot_token and state.chat_id:
            try:
                await send_welcome_message(session, state.chat_id, state.bot_token, state)
                logging.info("Startup message sent.")
            except Exception:
                logging.exception("Failed to send startup message")

        # Diagnose: unsauber beendeten Vorlauf melden (OOM-Kill/Crash/Reset).
        await _melde_unsauberen_lauf(session, state)
        letzter_speicher_log = _logge_speicher(state, None)
        last_vpn_check = _state_now(state) - timedelta(minutes=1)

        while not stop_event.is_set():
            iteration_started = _state_monotonic(state)
            # Manuelle Befehle VOR den Phasen abholen. Der Not-Aus darf
            # nicht davon abhaengen, ob die Sensorlage auswertbar war -
            # bei kaputten Sensoren braucht man ihn am ehesten. Vorher lag
            # die Abarbeitung in run_logic_step, das _run_control_phase bei
            # fehlgeschlagenem Sensor-Update gar nicht mehr aufrief: die
            # Queue blieb liegen, ohne dass jemand etwas bemerkte.
            befehle = await _fuehre_sperrbefehle_aus(
                session, state, _pop_control_commands()
            )
            try:
                now = _state_now(state)
                state.loop_heartbeat = now
                handle_day_transition(state, now)

                # Urlaubsmodus: automatisches Beenden nach Ablauf von urlaubsmodus_ende
                urlaub_ende = getattr(state, "urlaubsmodus_ende", None)
                if (
                    getattr(state, "urlaubsmodus_aktiv", False) is True
                    and isinstance(urlaub_ende, (datetime, date))
                    and now >= urlaub_ende
                ):
                    state.urlaubsmodus_aktiv = False
                    state.urlaubsmodus_ende = None
                    state.urlaubsmodus_start = None
                    logging.info("Urlaubsmodus automatisch beendet (Endzeitpunkt erreicht).")
                if state.control.kompressor_ein and state.stats.last_compressor_on_time:
                    state.stats.current_runtime = safe_timedelta(
                        now, state.stats.last_compressor_on_time, state.local_tz
                    )
                else:
                    state.stats.current_runtime = timedelta()
            except Exception:
                # Tageswechsel/Statistik ist nicht sicherheitskritisch.
                logging.exception("Fehler in der Tageswechsel-/Laufzeitphase")

            data_update_ok = await _run_data_phase(session, state)
            last_vpn_check = await _run_periodic_phase(session, state, last_vpn_check)
            try:
                letzter_speicher_log = _logge_speicher(state, letzter_speicher_log)
                _pruefe_ram_schwelle(state)
            except Exception:
                logging.exception("Fehler in der Speicher-Diagnosephase")
            await _run_api_health_phase(session, state)
            await _run_control_phase(session, state, data_update_ok, befehle)
            await _run_logging_phase(state)
            await _run_status_snapshot_phase(state)

            # In kurzen Abschnitten schlafen, damit ein Stop-Signal zuegig reagiert.
            elapsed = _state_monotonic(state) - iteration_started
            remaining = max(0.0, MAIN_LOOP_INTERVAL_SEC - elapsed)
            while remaining > 0 and not stop_event.is_set():
                step = min(remaining, 0.5)
                await asyncio.sleep(step)
                remaining -= step

    except asyncio.CancelledError:
        pass
    except Exception:
        logging.critical("Unbehandelter Fehler in Main Loop", exc_info=True)
        _melde_startfehler("Main Loop / Setup")
    finally:
        logging.info("Shutting down...")
        # Sauberes Ende markieren, damit der naechste Start einen kontrollierten
        # Stopp von einem OOM-Kill/Crash unterscheiden kann.
        try:
            startup_diagnose.markiere_sauberes_ende()
        except Exception:
            logging.debug("Laufstatus konnte beim Shutdown nicht geschrieben werden", exc_info=True)
        # Hintergrund-Tasks kontrolliert beenden, BEVOR die Session geschlossen wird.
        tasks = list(background_tasks)
        background_tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        # Bei einem laufenden Prozess muss der GPIO-AUS auch als echter
        # Abschluss mit technischem Grund verbucht werden. Sonst erzeugt der
        # naechste Start einen scheinbar neuen Zyklus und verliert die Pause.
        if state is not None and getattr(state.control, "kompressor_ein", False) is True:
            try:
                await set_kompressor_status(
                    state, False, force=True, end_grund="dienst_neustart"
                )
            except Exception:
                logging.exception("Kompressor konnte beim Shutdown nicht sauber beendet werden")
        if state is not None:
            try:
                write_last_state_snapshot(state)
            except Exception:
                logging.debug("Letzter Zustands-Snapshot beim Shutdown fehlgeschlagen", exc_info=True)
        if hardware_manager:
            try:
                hardware_manager.cleanup()
            except Exception:
                logging.exception("GPIO-Cleanup beim Shutdown fehlgeschlagen")
        if session is not None:
            try:
                await session.close()
            except Exception:
                logging.exception("HTTP-Session beim Shutdown konnte nicht geschlossen werden")


# Haltbarer Zustands-Schnappschuss direkt auf der SD (kein tmpfs/log2ram!).
# Ueberlebt einen harten Watchdog-/Strom-Reset. `main_state_io` liest den Pfad
# ueber ``main.LAST_STATE_FILE`` (die Tests patchen ihn genau hier).
LAST_STATE_FILE = os.path.join(os.getcwd(), "last_state.txt")


# --- main_state_io Re-Export (vor __main__, damit main_loop die Namen sieht) ---
from main_state_io import (  # noqa: E402, F401
    build_heizungsdaten_zeile,
    restore_persisted_compressor_pause,
    write_last_state_snapshot,
)

# --- main_phases Re-Export (vor __main__, damit main_loop die Phasen sieht) ---
from main_phases import (  # noqa: E402, F401
    _run_data_phase,
    _run_periodic_phase,
    _run_api_health_phase,
    _run_control_phase,
    _run_logging_phase,
    _run_status_snapshot_phase,
)

# --- main_diagnose Re-Export (vor __main__, damit main_loop sie sieht) ---
from main_diagnose import (  # noqa: E402, F401
    _git_revision,
    _melde_unsauberen_lauf,
    _logge_speicher,
    _pruefe_ram_schwelle,
    _markiere_sensor_update_fehler,
)

if __name__ == "__main__":
    signal.signal(signal.SIGINT, handle_exit)
    signal.signal(signal.SIGTERM, handle_exit)
    
    # Neustart-Schleife daempfen. Die Unit startet den Dienst bewusst immer
    # neu (Restart=always, RestartSec=10) - eine Heizungssteuerung darf nach
    # einem Absturz nicht aufgeben. Startet der Dienst aber dauerhaft fehl
    # (fehlende Sensoren, kaputte Konfiguration), entstehen sonst 8.640
    # Neustarts pro Tag mit Stacktrace im Journal. Deshalb: ab dem dritten
    # Fehlstart in 10 Minuten wartet der Prozess in-place und versucht es
    # erneut - ohne Neustart durch systemd, ohne Journal-Spam. Der Dienst
    # beendet sich dabei NICHT, das Aufraeumen im finally-Block bleibt
    # unberuehrt.
    while True:
        try:
            asyncio.run(main_loop())
            # Normaler Betriebsende (Signal, Not-Aus) - keine Schleife.
            break
        except KeyboardInterrupt:
            break
        except SystemExit:
            # Der Not-Aus-Exitcode (42) muss unveraendert durchkommen.
            raise
        except BaseException as _startfehler:  # noqa: BLE001
            import traceback
            _tb = "".join(traceback.format_exception(
                type(_startfehler), _startfehler, _startfehler.__traceback__))
            logging.critical(
                "Dienst konnte nicht starten - Fehler:\n" + _tb[-4000:]
            )
            _melde_startfehler("Start", sys.exc_info())
            # GPIO/Releais freigeben, bevor es der naechste Versuch
            # uebernimmt. Sonst haengt der Kompressor-Ausgang im Fehlerfall.
            try:
                if hardware_manager is not None:
                    hardware_manager.cleanup()
            except Exception:
                # Der Dienst startet gleich neu - ein Fehler beim Freigeben
                # darf den Neustart nicht verhindern, muss aber sichtbar sein.
                logging.debug(
                    "Hardware-Cleanup nach Startfehler fehlgeschlagen",
                    exc_info=True,
                )
            # Ein gesetztes stop_event (z. B. "Ausschalten scheitert")
            # wuerde den naechsten Versuch sofort beenden.
            try:
                stop_event.clear()
            except Exception:
                logging.debug(
                    "stop_event nach Startfehler nicht loeschbar", exc_info=True)
            try:
                import start_daempfung
                start_daempfung.warte_bei_fehlerschleife(logger=logging.getLogger())
            except Exception as _daempf_exc:
                logging.error(f"Neustart-Daempfung nicht moeglich: {_daempf_exc}")

    # Der Dienst lief erfolgreich: die Fehlstart-Historie loeschen, damit
    # ein spaeterer Fehler nicht als "Schleife" gewertet wird.
    try:
        import start_daempfung
        start_daempfung.fehlstart_zuruecksetzen()
    except Exception:
        # Kein Abbruchgrund: der Dienst laeuft ja. Aber ohne Log bliebe ein
        # dauerhaft falscher "Fehlstart"-Zaehler uner erklaert.
        logging.debug("Fehlstart-Historie konnte nicht geloescht werden", exc_info=True)
    # Not-Aus beendet den Dienst mit einem eigenen Exitcode. In
    # wpsteuerung.service steht dafuer RestartPreventExitStatus=42, damit
    # systemd nach dem Not-Aus NICHT wieder anfaehrt. Die Sperrdatei
    # notaus.lock haelt den Zustand auch dann, wenn die Unit auf dem
    # Zielsystem noch nicht aktualisiert wurde.
    try:
        _code = notaus.EXIT_CODE_NOTAUS if notaus.notaus_gesetzt() else 0
    except Exception:
        _code = 0
    if _code:
        logging.critical(
            f"NOT-AUS: Dienst beendet mit Exitcode {_code} - kein automatischer "
            "Neustart. Aufheben: 'systemctl restart wpsteuerung' und dann "
            "'notaus aus'."
        )
    sys.exit(_code)
