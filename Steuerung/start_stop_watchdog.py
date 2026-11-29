"""Start-/Stopp-Watchdog: erkennt einen "haengenden" Kompressor.

Ein Kompressor, der EIN ist, aber die untere Speichertemperatur ueber
``WATCHDOG_MIN_MIN`` nicht mehr ANDERT (z. B. Relais klemmt, kein
Waermeeintrag, Falschmessung), wird als "vermutlich haengt" gemeldet -
gedrosselt auf eine Warnung je 10 min. Beim AUS wird der Zustand
zurueckgesetzt.

Die Funktion ist bewusst rein lesend und defensiv (nur getattr): sie greift
NIE in die Regelung ein und wirft nie. Sie wird aus der Control-Phase
(main_phases._run_control_phase) aufgerufen.
"""
import logging
import os
from datetime import datetime

from clock import now_for
from logic_utils import check_log_throttle

# Schwellen (per Env ueberschreibbar). 20 min ohne Temperaturänderung bei
# laufendem Kompressor ist ein starkes "haengt"-Signal (ein realer Lauf hebt
# "unten" in der Regel deutlich an).
WATCHDOG_MIN_MIN: float = float(os.environ.get("WPS_WATCHDOG_MIN_MIN", "20"))
WATCHDOG_TEMP_DELTA_K: float = float(os.environ.get("WPS_WATCHDOG_TEMP_DELTA_K", "1.0"))


def pruefe_start_stop(state, now=None):
    """Prueft, ob ein laufender Kompressor "haengt" (keine Temperaturänderung).

    Rueckgabe: {"status": "ok"|"haengt", "grund": str|None, "lauf_min": float}
    """
    control = getattr(state, "control", None)
    if control is None:
        return {"status": "ok", "grund": None, "lauf_min": 0.0}
    try:
        if not bool(getattr(control, "kompressor_ein", False)):
            # Kompressor AUS: Watchdog-Zustand zuruecksetzen.
            control._watchdog_ein_seit = None
            control._watchdog_letzte_temp = None
            control._watchdog_letzte_temp_zeit = None
            return {"status": "ok", "grund": None, "lauf_min": 0.0}

        now = now or now_for(state)
        if getattr(control, "_watchdog_ein_seit", None) is None:
            control._watchdog_ein_seit = now
        # Temperatur unten als Leitwert verfolgen.
        t_unten = getattr(getattr(state, "sensors", None), "t_unten", None)
        if isinstance(t_unten, (int, float)) and not isinstance(t_unten, bool):
            letzte = getattr(control, "_watchdog_letzte_temp", None)
            if letzte is None or abs(float(t_unten) - float(letzte)) >= WATCHDOG_TEMP_DELTA_K:
                control._watchdog_letzte_temp = float(t_unten)
                control._watchdog_letzte_temp_zeit = now
        ein_seit = getattr(control, "_watchdog_ein_seit", None)
        letzte_zeit = getattr(control, "_watchdog_letzte_temp_zeit", None)
        if not isinstance(ein_seit, datetime) or not isinstance(letzte_zeit, datetime):
            return {"status": "ok", "grund": None, "lauf_min": 0.0}
        lauf_min = (now - ein_seit).total_seconds() / 60.0
        still_min = (now - letzte_zeit).total_seconds() / 60.0
        if lauf_min >= WATCHDOG_MIN_MIN and still_min >= WATCHDOG_MIN_MIN:
            grund = (
                f"Kompressor laeuft {lauf_min:.0f} min, aber unten seit "
                f"{still_min:.0f} min unveraendert - Start/Stopp-Watchdog"
            )
            if check_log_throttle(state, "watchdog_start_stop", interval_minutes=10):
                logging.warning("%s", grund)
            return {"status": "haengt", "grund": grund, "lauf_min": round(lauf_min, 1)}
    except Exception:
        logging.debug("Start/Stopp-Watchdog nicht ermittelbar", exc_info=True)
    return {"status": "ok", "grund": None, "lauf_min": 0.0}