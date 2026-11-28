"""CSV-/last_state-Snapshot-Helfer (aus main.py ausgelagert).

Diese Funktionen sind weitgehend eigenstaendig (Zustand kommt als ``state``
herein). Fuer den gemeinsamen Helfer ``_state_now`` wird zur Laufzeit auf
``main`` zugegriffen (``main._state_now``), damit ein etwaiges Patchen
wirksam bleibt.
"""
import logging
import os
from datetime import datetime

import main
from energy_source import batterie_entladung_watt, classify_energy_source
from logic_utils import check_log_throttle

# ``LAST_STATE_FILE`` und ``atomic_write_text`` werden bewusst ueber ``main``
# gelesen (nicht importiert): die Tests patchen ``main.LAST_STATE_FILE`` bzw.
# ``main.atomic_write_text`` per monkeypatch - ein direkter Import wuerde den
# gepatchten Wert nicht sehen.


def build_heizungsdaten_zeile(state):
    """Baut die CSV-Datenzeile fuer heizungsdaten.csv (20 Spalten).

    Muss mit utils.EXPECTED_CSV_HEADER uebereinstimmen -- abgesichert
    durch tests/test_csv_konsistenz.py.
    """
    def fmt_csv(val):
        return str(val) if val is not None else "N/A"

    solax = getattr(state.solar, "last_api_data", None) or {}

    # Power Source aus der zentralen, validierten Klassifikation uebernehmen.
    # Keine erneute lokale Heuristik aus einzelnen Rohwerten.
    power_source = getattr(state.solar, "energy_source", None) or getattr(
        state, "energy_source", None
    )
    if not power_source:
        source_status = classify_energy_source(
            pv_acpower=getattr(state.solar, "acpower", None),
            feedin_watt=getattr(state.solar, "feedinpower", None),
            batpower_raw=getattr(state.solar, "batpower", None),
            soc=getattr(state.solar, "soc", None),
            solar_stale=bool(getattr(state, "solar_stale", False)),
            pv_erzeugung_watt=getattr(state.solar, "pv_erzeugung", None),
            pv_erlaubt=not bool(getattr(state, "pv_fenster_ausserhalb", False)),
        )
        power_source = source_status.quelle.value
        # Rueckwaertskompatibilitaet fuer historische/teilweise befuellte States:
        # Die Produktionsklassifikation verlangt fuer Batterie zusaetzlich SOC.
        # Im Diagnose-CSV darf ein eindeutig negatives BatPower-Signal bei
        # fehlendem SOC dennoch als historische Batteriequelle markiert werden.
        # Vorzeichen: negativ = Entladung (siehe energy_source.py).
        if (
            power_source == "Netz"
            and not bool(getattr(state, "solar_stale", False))
            and batterie_entladung_watt(getattr(state.solar, "batpower", None)) is not None
            and float(getattr(state.solar, "batpower", 0.0)) <= -50.0
            and getattr(state.solar, "feedinpower", None) is not None
            and float(state.solar.feedinpower) >= -50.0
        ):
            power_source = "Batterie"

    if power_source == "Daten stale":
        # Nicht als Netzstrom interpretieren: Dann wuerde spaeterer CSV-Export
        # behaupten, die WP habe mit Netz geheizt, obwohl die Messung stale war.
        power_source = "unbekannt"
    elif power_source == "PV":
        # Historischer CSV-Vertrag: "Solar" statt der internen Bezeichnung "PV".
        power_source = "Solar"

    return [
        main._state_now(state).strftime("%Y-%m-%d %H:%M:%S"),
        fmt_csv(state.sensors.t_oben), fmt_csv(state.sensors.t_unten), fmt_csv(state.sensors.t_mittig),
        fmt_csv(state.sensors.t_boiler), fmt_csv(state.sensors.t_verd),
        "1" if state.control.kompressor_ein else "0",
        fmt_csv(getattr(state.solar, "acpower", None)),
        fmt_csv(getattr(state.solar, "feedinpower", None)),
        fmt_csv(state.solar.batpower), fmt_csv(state.solar.soc),
        fmt_csv(solax.get("powerdc1", 0)), fmt_csv(solax.get("powerdc2", 0)),
        fmt_csv(solax.get("consumeenergy", 0)),
        fmt_csv(state.control.aktueller_einschaltpunkt), fmt_csv(state.control.aktueller_ausschaltpunkt),
        "1" if state.control.solar_ueberschuss_aktiv else "0",
        "1" if getattr(state, "urlaubsmodus_aktiv", False) else "0",
        power_source, fmt_csv(state.solar.forecast_tomorrow)
    ]
def restore_persisted_compressor_pause(state):
    """Uebernimmt den letzten bekannten AUS-Zeitpunkt aus ``last_state.txt``.

    Der Snapshot wird bei jedem Loop geschrieben. Nach einem systemctl-
    Neustart ist der RAM-State otherwise leer und die Mindestpause beginnt
    erneut bei null. Ein alter Snapshot wird bewusst nur bis zu 24h genutzt;
    danach ist eine Pause ohnehin nicht mehr wirksam.
    """
    try:
        if not os.path.exists(main.LAST_STATE_FILE):
            return False
        with open(main.LAST_STATE_FILE, "r", encoding="utf-8") as f:
            line = f.readline().strip()
        if not line:
            return False
        zeit_text, _, rest = line.partition(" | ")
        zeit = datetime.strptime(zeit_text, "%Y-%m-%d %H:%M:%S")
        if state.local_tz is not None:
            zeit = state.local_tz.localize(zeit)
        if zeit.tzinfo is None:
            zeit = zeit.replace(tzinfo=state.local_tz)
        aus_seit_marker = ""
        for feld in rest.split(" | "):
            if feld.startswith("AUS_seit="):
                aus_seit_marker = feld.split("=", 1)[1].strip()
                break
        if "Komp=EIN" in rest:
            # Der Snapshot lief waehrend eines aktiven Laufs. Der sichere
            # Fallback ist der Startzeitpunkt des neuen Prozesses; ein alter
            # AUS_seit-Marker darf hier nicht die Pause wieder veralten lassen.
            zeit = main._state_now(state)
        elif aus_seit_marker not in ("", "-"):
            zeit = datetime.strptime(aus_seit_marker, "%Y-%m-%d %H:%M:%S")
            if state.local_tz is not None:
                zeit = state.local_tz.localize(zeit)
        now = main._state_now(state)
        if (now - zeit).total_seconds() > 24 * 3600:
            return False
        state.stats.last_compressor_off_time = zeit
        logging.info(
            "Letzte AUS-Zeit aus last_state.txt uebernommen: %s (%s)",
            zeit.isoformat(timespec="seconds"),
            "Snapshot AUS" if "Komp=AUS" in rest else "Snapshot EIN, Neustart-Fallback",
        )
        return True
    except (OSError, ValueError, TypeError) as exc:
        logging.debug("Letzte Kompressorpause konnte nicht gelesen werden: %s", exc)
        return False


def _fmt_temp(v):
    return f"{v:.1f}" if isinstance(v, (int, float)) else "-"


def write_last_state_snapshot(state):
    """Schreibt atomar; Persistenzfehler werden im Health-Status sichtbar."""
    try:
        now = main._state_now(state)
        komp = "EIN" if state.control.kompressor_ein else "AUS"
        rule = getattr(state.control, "active_rule_name", "") or "-"
        blocking = getattr(state.control, "blocking_reason", "") or "-"
        off_at = getattr(state.stats, "last_compressor_off_time", None)
        line = (
            f"{now:%Y-%m-%d %H:%M:%S} | Komp={komp} | Regel={rule} | "
            f"Blocking={blocking} | "
            f"AUS_seit={off_at.strftime('%Y-%m-%d %H:%M:%S') if off_at is not None else '-'} | "
            f"T_oben={_fmt_temp(getattr(state.sensors, 't_oben', None))} | "
            f"T_mittig={_fmt_temp(getattr(state.sensors, 't_mittig', None))} | "
            f"T_unten={_fmt_temp(getattr(state.sensors, 't_unten', None))} | "
            f"T_verd={_fmt_temp(getattr(state.sensors, 't_verd', None))} | "
            f"PV={getattr(state.solar, 'pv_erzeugung', None) or 0.0:.0f}W | "
            f"SOC={getattr(state.solar, 'soc', None) or 0.0:.0f}%\n"
        )
        main.atomic_write_text(main.LAST_STATE_FILE, line)
        state.last_state_write_ok = True
        state.last_state_write_error = None
    except Exception as exc:
        state.last_state_write_ok = False
        state.last_state_write_error = f"{type(exc).__name__}: {exc}"
        if check_log_throttle(state, "_last_state_write_log", interval_minutes=5.0):
            logging.error("last_state.txt konnte nicht geschrieben werden: %s", exc)