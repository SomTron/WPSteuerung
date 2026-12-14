import logging
from collections import deque
from datetime import timedelta
from typing import Callable
from telegram_api import send_telegram_message
from logic_utils import is_valid_temperature, check_log_throttle
from utils import safe_timedelta
from clock import now_for
import alert_throttle
from constants import (
    TEMP_VERD_MIN_VALID, TEMP_VERD_MAX_VALID,
    COMPRESSOR_VERIFICATION_DELAY_MIN, COMPRESSOR_VERIFICATION_CHECK_INTERVAL_MIN,
    COMPRESSOR_VERD_DELTA_MIN, COMPRESSOR_VERD_START_TEMP_COLD,
    COMPRESSOR_VERD_DELTA_COLD_MIN, COMPRESSOR_VERD_COLD_MAX,
    COMPRESSOR_UNTEN_DELTA_MIN,
    LEGIONELLEN_VERIFY_NUR_VERDAMPFER,
)

VERDAMPFER_LIMIT_DEFAULT_C = 6.0
VERDAMPFER_RESTART_DEFAULT_C = 9.0


def verdampfer_grenzen(state):
    """(Eisfrei-Grenze, Restart-Temperatur) aus der INI-Config.

    Robust gegen MagicMock/Partial-States: ein nicht-numerischer Wert
    faellt auf die Defaults (6/9 C) zurueck. Der Restart-Wert liegt
    immer ueber der Grenze (Hysterese muss enden koennen).
    """
    verd_limit = VERDAMPFER_LIMIT_DEFAULT_C
    restart_temp = VERDAMPFER_RESTART_DEFAULT_C
    try:
        roh_limit = state.config.Heizungssteuerung.VERDAMPFERTEMPERATUR
        if isinstance(roh_limit, (int, float)) and not isinstance(roh_limit, bool):
            verd_limit = float(roh_limit)
        roh_restart = state.config.Heizungssteuerung.VERDAMPFER_RESTART_TEMP
        if isinstance(roh_restart, (int, float)) and not isinstance(roh_restart, bool):
            restart_temp = float(roh_restart)
    except (AttributeError, TypeError, ValueError):
        pass
    if restart_temp <= verd_limit:
        restart_temp = verd_limit + 3.0
    return verd_limit, restart_temp


def _now_for_state(state):
    """Einheitliche Zeitquelle (injizierbar ueber now_for/state.clock).

    Der fruehere ``datetime``-Monkeypatch-Fallback ist entfallen (analog zu
    priority_control_logic); Tests patchen ``safety_logic.now_for``.
    Der Wrapper loest ``now_for`` als Modulattribut auf, damit ein Patch
    wirksam wird (reiner Alias wuerde ihn nicht sehen).
    """
    return now_for(state)

async def handle_critical_compressor_error(session, state, error_context: str):
    """Behandelt kritische Fehler beim Kompressor-Ausschalten.

    Sicherheitsrelevant und deshalb *nicht* stumm: der Kompressor laeuft
    weiter. Trotzdem kann dieser Pfad im 10-Sekunden-Takt erneut
    durchlaufen, wenn das Ausschalten dauerhaft fehlschlaegt (z.B. GPIO- oder
    Relaisfehler). Ohne Drosselung waeren das bis zu sechs Nachrichten pro
    Minute. Deshalb: erste Meldung sofort, danach gestaffelt wiederholen.
    """
    msg = f"🚨 KRITISCHER FEHLER: Kompressor bleibt {error_context} eingeschaltet!"
    logging.critical(f"Kritischer Fehler: Kompressor konnte {error_context} nicht ausgeschaltet werden!")
    # Getrennte Drosselung je Fehlerart: Ein Ueberhitzungsfehler und ein
    # Boiler-Maximum sollen nicht gegenseitig die Meldung unterdruecken.
    key = f"tg_kritisch_{_kritisch_key(error_context)}"
    if not alert_throttle.soll_senden(
        state, key, _now_for_state(state), getattr(state, "local_tz", None)
    ):
        return
    # Kritische Alarme awaiten statt fire-and-forget: Task-Referenz wuerde sonst
    # vom GC eingesammelt, bevor die Nachricht zugestellt ist (stiller Fehler).
    await send_telegram_message(
        session, state.config.Telegram.CHAT_ID, msg, state.config.Telegram.BOT_TOKEN)


def _kritisch_key(error_context: str) -> str:
    """Stabile Sperrfamilie fuer einen kritischen Abschaltfehler."""
    text = (error_context or "").strip().lower()
    if "ueberhitzung" in text or "überhitzung" in text:
        return "ueberhitzung"
    if "boiler" in text or "max" in text:
        return "boiler_max"
    return "allgemein"


async def check_for_sensor_errors(session, state, t_boiler_oben, t_boiler_unten, t_mittig):
    """Prueft alle für die Regelung benötigten Boiler-Sensoren."""
    errors = []
    if not is_valid_temperature(t_boiler_oben):
        errors.append(f"T_Oben invalid: {t_boiler_oben}")
    if not is_valid_temperature(t_boiler_unten):
        errors.append(f"T_Unten invalid: {t_boiler_unten}")
    if not is_valid_temperature(t_mittig):
        errors.append(f"T_Mittig invalid: {t_mittig}")
    
    if errors:
        error_msg = ", ".join(errors)
        state.control.blocking_reason = f"Sensorfehler: {error_msg}"
        state.last_sensor_error_time = _now_for_state(state)
        # Separater Throttle-Marker: last_sensor_error_time fachlich der letzte
        # Fehlerzeitpunkt; sonst wird die erste Meldung durch das sofortige Setzen
        # des Markers unterdrückt.
        if check_log_throttle(state, "_last_sensor_error_log"):
            logging.error(f"Sensorfehler: {error_msg}")
        return False
    state.last_sensor_error_time = None
    state._last_sensor_error_log = None
    return True

def ermittle_sicherheitstemperatur(state) -> float:
    """Die eine Ueberhitzungsschwelle fuer alle Schutzpfade.

    Normalfall: `sicherheit.ueberhitzung_c` (Default 58 C).
    Waehrend einer aktiven Legionellenfahrt: `legionellen_max_temp_c`
    (Default 65 C), damit die Prophylaxe (Ziel 60/65 C) nicht vom
    Ueberhitzungsschutz abgebrochen wird. Beruecksichtigt sowohl
    `legionellen_aktiv` als auch `legionellen_temp_override` (robust gegen
    Mocks/Neustart-Zustaende).

    Diese Funktion ist die WIRKLICH verantwortliche Quelle der Wahrheit.
    Vorher berechneten `check_sensors_and_safety` (hier) und
    `_effektive_ueberhitzung_schwelle` (priority_control_logic) die Schwelle
    unabhaengig voneinander - mit unterschiedlichen Ergebnissen im
    Legionellen-Nachlauf. Das ist jetzt zentral.

    Wichtig: Der Nachlauf-/Abkuehlphase-Bypass (der Boiler bleibt nach der
    Prophylaxe bewusst heiss, bis er wieder abgekuehlt ist) sitzt in
    `_effektive_ueberhitzung_schwelle` in priority_control_logic. Dieses
    Modul importiert priority_control_logic NICHT (das waere ein
    Circular-Import) - deshalb kann der Bypass hier nicht nachgebaut
    werden. Stattdessen ruft `check_safety_limits` (priority_control_logic)
    die Schwelle selbst und reicht sie hier ueber `schwelle_override` ein.
    """
    if hasattr(state, 'priority_config') and getattr(state.priority_config, 'sicherheit', None):
        legionellen_betrieb = (
            getattr(state, 'legionellen_aktiv', False) is True
            or getattr(state, 'legionellen_temp_override', None) is not None
        )
        if legionellen_betrieb:
            lle_val = getattr(
                getattr(state.priority_config, 'legionellen', None),
                'legionellen_max_temp_c', None,
            )
            if isinstance(lle_val, (int, float)) and not isinstance(lle_val, bool):
                if float(lle_val) > 40.0:
                    return float(lle_val)
        val = getattr(state.priority_config.sicherheit, 'ueberhitzung_c', None)
        # Nur echte numerische Werte (int/float) akzeptieren, keine Mocks/MagicMocks
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            try:
                candidate = float(val)
                if candidate > 40.0:  # Plausibilitaetscheck: Sicherheitstemp muss > 40 C sein
                    return candidate
            except (TypeError, ValueError):
                pass

    val = getattr(getattr(state, 'config', None), 'Heizungssteuerung', None)
    if val is not None:
        raw_temp = getattr(val, 'SICHERHEITS_TEMP', 58.0)
        try:
            safety_temp = float(raw_temp) if isinstance(raw_temp, (int, float)) else 58.0
            if not (40.0 < safety_temp < 150.0):
                safety_temp = 58.0
            return safety_temp
        except (TypeError, ValueError):
            return 58.0
    return 58.0


async def check_verdampfer_schutz(state, t_verd, set_kompressor_status_func: Callable) -> bool:
    """Verdampfer-Schutz: gueltige Temperatur + Eisfrei-Hysterese.

    Ein vereister Verdampfer kann den Kompressor mechanisch zerstoeren
    (Druckstoesse, Kolbenbruch). Dieser Schutz ist deshalb ein harter
    Eingriff: der Kompressor wird abgeschaltet, bis der Verdampfer wieder
    oberhalb der Restart-Temperatur liegt.

    BUGFIX (Befund 21.10.2026): Aus `check_sensors_and_safety` herausgelost.
    Der gesamte Schutzpfad war seit dem 02.09.2026 tot (der Aufruf in
    main.py war geloescht worden) - die Funktion selbst war vorhanden, wurde
    aber nie mehr ausgefuehrt. Durch das Herausloesten ist der Verdampfer-
    Schutz als eigener, testbarer Schritt sichtbar.
    """
    if not is_valid_temperature(t_verd, min_temp=TEMP_VERD_MIN_VALID, max_temp=TEMP_VERD_MAX_VALID):
        state.control.ausschluss_grund = "Verdampfertemperatur ungültig"
        state.control.blocking_reason = "Verdampfer ungültig"
        # Failsafe-Audit 12/2026: Dieser Schutzpfad loggte gar nichts. Die
        # anderen Schutzfaelle melden sich auf ERROR/CRITICAL und erreichen
        # ueber den TelegramHandler (ab WARNING am Root) den Betreiber; der
        # Verdampfer-Schutz blieb stumm (nur blocking_reason/WebApp). Jetzt
        # gedrosselte Warnung, damit ein Dauer-Block sichtbar wird, ohne den
        # 10-s-Takt zu fluten.
        if check_log_throttle(state, "_last_verdampfer_ungueltig_log", interval_minutes=30):
            logging.warning(
                "Verdampfer-Schutz blockiert: Verdampfertemperatur %s ungueltig "
                "- Kompressorstart verhindert, laufender Kompressor wird abgeschaltet",
                t_verd,
            )
        if state.control.kompressor_ein:
            await set_kompressor_status_func(
                state, False, force=True, end_grund="verdampfer_ungueltig"
            )
        return False

    # Schwellen aus der INI-Konfiguration (zentrale Ermittlung oben).
    verd_limit, restart_temp = verdampfer_grenzen(state)

    # Logic for evaporator hysteresis
    already_blocked = getattr(state, 'verdampfer_blocked', False)
    too_cold = t_verd < verd_limit
    recovering = already_blocked and t_verd < restart_temp

    if too_cold or recovering:
        state.verdampfer_blocked = True
        # Verdampfer-Abschaltung tracken (nur bei erstem Blockieren pro Zyklus)
        if not already_blocked:
            now = _now_for_state(state)
            state.verdampfer_shutdowns.append(now)
            # KPI: Laufzeit-Abbruch getrennt vom Hysterese-Fenster zaehlen.
            # Ein Vorstart-Guard (handle_compressor_on) startet erst gar
            # nicht - dieser Zaehler bleibt deshalb ein reiner
            # Diagnosewert fuer echte Laufzeit-Abbrueche.
            if getattr(state.control, "kompressor_ein", False):
                try:
                    state.verdampfer_abbrueche_laufzeit = (
                        int(getattr(state, "verdampfer_abbrueche_laufzeit", 0) or 0) + 1
                    )
                except (TypeError, ValueError):
                    state.verdampfer_abbrueche_laufzeit = 1
            # Altvte Einträge außerhalb der letzten Stunde bereinigen
            cutoff = now - timedelta(hours=1)
            state.verdampfer_shutdowns = [t for t in state.verdampfer_shutdowns if t >= cutoff]
            # Warnung bei häufigem Vereisen (> 2 Abschaltungen/Stunde)
            if len(state.verdampfer_shutdowns) > 2:
                logging.warning(
                    f"Verdampfer-Vereisung: {len(state.verdampfer_shutdowns)} Abschaltungen in der letzten Stunde. "
                    "Mögliche Ursachen: schlechter Luftstrom, Kältemittelmangel, oder Filter verschmutzt."
                )
        if already_blocked:
            state.control.ausschluss_grund = f"Verdampfer: Warten auf Erwärmung ({t_verd:.1f} Grad < {restart_temp} Grad)"
            state.control.blocking_reason = f"Verdampfer zu kalt ({t_verd:.1f}°C, warte auf >{restart_temp}°C)"
        else:
            state.control.ausschluss_grund = f"Verdampfertemperatur zu niedrig ({t_verd:.1f} Grad < {verd_limit} Grad)"
            state.control.blocking_reason = f"Verdampfer zu kalt ({t_verd:.1f}°C < {verd_limit}°C)"

        # Failsafe-Audit 12/2026: ohne diese Meldung blieb ein blockierender
        # Verdampfer-Schutz fuer den Betreiber unsichtbar (siehe oben beim
        # ungueltigen Wert). Gedrosselt wie alle Schutzmeldungen hier.
        if check_log_throttle(state, "_last_verdampfer_block_log", interval_minutes=30):
            logging.warning(
                "Verdampfer-Schutz blockiert: %s (Verdampfer %s C, Grenze %s C) "
                "- Kompressorstart verhindert, laufender Kompressor wird abgeschaltet",
                state.control.blocking_reason, t_verd, verd_limit,
            )

        if state.control.kompressor_ein:
            await set_kompressor_status_func(
                state, False, force=True, end_grund="verdampfer_zu_kalt"
            )
        return False

    state.verdampfer_blocked = False
    return True


async def check_sensors_and_safety(session, state, t_oben, t_unten, t_mittig, t_verd, set_kompressor_status_func: Callable, schwelle_override: float = None):
    """Kompatibilitaets-Wrapper: delegiert an ``check_safety_limits``.

    Historisch war dies eine EIGENE Sicherheitskette (Sensorfehler,
    Ueberhitzung oben/unten, Verdampfer). Produktiv laeuft seit dem
    Router-Split ausschliesslich ``pcl_steuerung.check_safety_limits``
    (inkl. Sensor-Notbetrieb) - zwei parallele Fassungen koennen
    auseinanderlaufen (Befund 14.12.2026). Damit es nur EINE Schutzlogik
    gibt, ruft dieser Wrapper (fuer Tests/Altaufrufer erhalten) genau
    dieselbe Funktion auf und uebernimmt wie frueher die Sensorwerte in
    den State.

    ``schwelle_override`` bleibt aus Kompatibilitaetsgruenden im
    Signaturvertrag, hat aber keine Wirkung mehr: die Ueberhitzungsschwelle
    wird allein in ``check_safety_limits`` bestimmt (inkl. Legionellen-Bypass).
    """
    state.sensors.t_oben, state.sensors.t_unten, state.sensors.t_mittig, state.sensors.t_verd = t_oben, t_unten, t_mittig, t_verd
    state.sensors.t_boiler = t_oben if t_oben is not None else ((t_mittig if t_mittig is not None else t_unten))

    # Lazy-Import: pcl_steuerung importiert priority_control_logic, das dieses
    # Modul importiert - ein Import auf Modulebene waere ein Zirkelbezug.
    from pcl_steuerung import check_safety_limits

    return await check_safety_limits(
        session, state, t_oben, t_unten, t_mittig, t_verd,
        set_kompressor_status_func,
    )


async def verify_compressor_running(state, session, current_t_verd, current_t_unten, verification_delay_minutes=COMPRESSOR_VERIFICATION_DELAY_MIN):
    """Verifiziert den Lauf des Kompressors über Temperaturänderungen."""
    now = _now_for_state(state)
    if not state.control.kompressor_ein or state.kompressor_verification_start_time is None:
        state.kompressor_verification_start_time = None
        return True, None

    elapsed = safe_timedelta(now, state.kompressor_verification_start_time, state.local_tz)
    if elapsed < timedelta(minutes=verification_delay_minutes):
        return True, None

    if state.kompressor_verification_last_check:
        if safe_timedelta(now, state.kompressor_verification_last_check, state.local_tz) < timedelta(minutes=COMPRESSOR_VERIFICATION_CHECK_INTERVAL_MIN):
            return True, None
    state.kompressor_verification_last_check = now

    start_verd = state.kompressor_verification_start_t_verd
    start_unten = state.kompressor_verification_start_t_unten
    # Fuehlerausfall (z. B. abgerissener DS18B20): Ohne Verdampferwert ist
    # keine Verifizierung moeglich. Frueher lief hier eine None-Subtraktion in
    # einen TypeError (Befund 14.12.2026) - der riss die Regelphase in den
    # Fail-safe und etikettierte den Stopp als "Regelungsfehler", statt den
    # Sensor-Notbetrieb (im selben Durchlauf, check_safety_limits) greifen zu
    # lassen. Jetzt: Verifizierung ueberspringen, Sicherheitskette entscheidet.
    if current_t_verd is None or start_verd is None:
        logging.debug(
            "Kompressor-Verifizierung uebersprungen: Verdampferwert fehlt "
            "(start=%s, jetzt=%s)", start_verd, current_t_verd,
        )
        return True, None

    verd_delta = float(start_verd) - float(current_t_verd)
    unten_delta = None
    if current_t_unten is not None and start_unten is not None:
        unten_delta = abs(float(current_t_unten) - float(start_unten))

    # Legionellenmodus (Incident 11.09): unten saettigt mit ~0.5 C/h und
    # erfuellt die 0.2-K-Schwelle nie -> nur der Verdampfer zaehlt als
    # Betriebsbeweis, solange state.legionellen_temp_override gesetzt ist.
    # (isinstance-Check: der Override ist eine Zahl; schuetzt vor MagicMock-True)
    legionellen_aktiv = isinstance(
        getattr(state, "legionellen_temp_override", None), (int, float))
    nur_verdampfer = bool(legionellen_aktiv and LEGIONELLEN_VERIFY_NUR_VERDAMPFER)

    verd_ok = verd_delta >= COMPRESSOR_VERD_DELTA_MIN
    if not verd_ok and start_verd < COMPRESSOR_VERD_START_TEMP_COLD:
        if verd_delta >= COMPRESSOR_VERD_DELTA_COLD_MIN and current_t_verd < COMPRESSOR_VERD_COLD_MAX:
            verd_ok = True

    unten_ok = True if nur_verdampfer else (
        unten_delta is not None and unten_delta >= COMPRESSOR_UNTEN_DELTA_MIN
    )

    # Im Normalbetrieb genuegt ein plausibles Aktivitaetssignal. Log 20.09.:
    # Der Verdampfer stieg sensorbedingt um ~2.9 K, waehrend der Boiler
    # zugleich klar um >1 K stieg. Ein UND-Zwang wertete das als Stillstand.
    # Im Legionellenmodus bleibt der Verdampfer alleiniger Beweis, weil der
    # untere Fuehler dort saettigen kann.
    betriebsbeweis = verd_ok if nur_verdampfer else (verd_ok or unten_ok)
    if nur_verdampfer:
        checks = getattr(state.control, "_legionellen_verify_checks", None)
        if not isinstance(checks, deque):
            checks = deque(maxlen=3)
            state.control._legionellen_verify_checks = checks
        checks.append(bool(betriebsbeweis))
        if len(checks) < 3 or sum(checks) >= 2:
            state.kompressor_verification_failed = False
            state.kompressor_verification_error_count = 0
            alert_throttle.reset(state, "tg_verifizierung")
            return True, None
        betriebsbeweis = False
    if betriebsbeweis:
        state.kompressor_verification_failed = False
        state.kompressor_verification_error_count = 0
        # Erholung: Drosselung zuruecksetzen, damit ein spaeter auftretendes,
        # neues Ereignis sofort wieder gemeldet wird.
        alert_throttle.reset(state, "tg_verifizierung")
        return True, None
    
    state.kompressor_verification_failed = True
    state.kompressor_verification_error_count += 1
    
    error_parts = []
    if not verd_ok:
        error_parts.append(f"Verdampfer: nur {verd_delta:.1f}°C Abfall (Soll: >{COMPRESSOR_VERD_DELTA_MIN}°C)")
    if not nur_verdampfer and not unten_ok:
        if unten_delta is None:
            error_parts.append("Unterer Fühler: kein gueltiger Wert")
        else:
            error_parts.append(f"Unterer Fühler: nur {unten_delta:.1f}°C Änderung (Soll: >{COMPRESSOR_UNTEN_DELTA_MIN}°C)")
    
    error_msg = "⚠️ Wärmepumpe läuft möglicherweise NICHT:\n" + "\n".join(error_parts)
    if state.bot_token:
        # Die Pruefung laeuft einmal pro Minute. Schlaegt anschliessend auch
        # das Ausschalten fehl, laeuft sie hier weiter und wuerde jede Minute
        # eine Nachricht schicken. Deshalb gestaffelt wiederholen; die erste
        # Meldung und jede Fehlerstufe gehen weiterhin raus.
        if alert_throttle.soll_senden(
            state,
            "tg_verifizierung",
            _now_for_state(state),
            getattr(state, "local_tz", None),
            alert_throttle.VERIFIKATION_STEPS_MIN,
        ):
            # Verifizierungsfehler synchron mit begrenzten Telegram-Retries senden;
            # ein fehlgeschlagener Versand darf nicht still verschwinden.
            sent = await send_telegram_message(
                session, state.config.Telegram.CHAT_ID,
                f"{error_msg}\nFehler #{state.kompressor_verification_error_count}",
                state.config.Telegram.BOT_TOKEN,
            )
            if not sent:
                logging.warning("Telegram-Warnung zur Kompressorverifizierung nicht zugestellt")
    return False, error_msg
