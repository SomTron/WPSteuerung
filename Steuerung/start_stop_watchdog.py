"""Start-/Stopp-Watchdog: erkennt einen "haengenden" Kompressor.

Ein Kompressor, der EIN ist, aber ueber ``WATCHDOG_MIN_MIN`` keinen
nachweisbaren Waermeeintrag liefert, wird als "vermutlich haengt"
gemeldet - gedrosselt auf eine Warnung je 10 min. Beim AUS wird der
Zustand zurueckgesetzt.

Die Funktion ist bewusst rein lesend und defensiv (nur getattr): sie
greift NIE in die Regelung ein und wirft nie. Sie wird aus der
Control-Phase (main_phases._run_control_phase) aufgerufen.

Befund 11.12.2026 (False Positives): Die alte Pruefung verglich
``unten`` nur mit dem zuletzt gespeicherten Schwellenwert. Steigt die
Temperatur langsam aber stetig (z. B. 0,7 K/20 min nahe am
Legionellen-Ziel), loeste sie trotzdem "haengt" aus, obwohl unten,
mittig und oben nachweislich weiter heizten. Jetzt zaehlen:

1. **Fenster-Trend**: Temperatur-Aenderung am Fensteranfang
   (unten/mittig/oben je Fühler >= WATCHDOG_FENSTER_DELTA_K).
2. **Nominale Rate**: >= WATCHDOG_MIN_RATE_C_H ueber das Fenster
   (unten oder mittig) - langsames, echtes Heizen ist kein Haenger.
3. **Nahe am Ausschaltpunkt**: Ist der Resthub kleiner als
   WATCHDOG_NAHE_K, ist langsames Steigen normal (Asymptotik) -
   nur ein echtes Plateau (|Delta| < WATCHDOG_PLATEAU_DELTA_K auf
   allen Fuehlern) zaehlt dann als Haenger.
4. **Verdampfer-Quercheck**: Faellt ``t_verd`` im Fenster deutlich,
   arbeitet der Kaeltekreis - kein Haenger, auch wenn der untere
   Fuehler gesaettigt ist (Legionellen-Befund 11.09.).
"""
import logging
import os
from datetime import datetime

from clock import now_for
from logic_utils import check_log_throttle

# Schwellen (per Env ueberschreibbar). 20 min ohne nachweisbaren
# Waermeeintrag bei laufendem Kompressor ist ein starkes Signal.
WATCHDOG_MIN_MIN: float = float(os.environ.get("WPS_WATCHDOG_MIN_MIN", "20"))
WATCHDOG_TEMP_DELTA_K: float = float(
    os.environ.get("WPS_WATCHDOG_TEMP_DELTA_K", "1.0"))
# Fenster-Trend: Aenderung eines Fuehlers gegenueber dem Fensteranfang.
WATCHDOG_FENSTER_DELTA_K: float = float(
    os.environ.get("WPS_WATCHDOG_FENSTER_DELTA_K", "0.4"))
# Nominale Mindest-Heizrate (K/h) ueber das Fenster (unten/mittig).
WATCHDOG_MIN_RATE_C_H: float = float(
    os.environ.get("WPS_WATCHDOG_MIN_RATE_C_H", "0.5"))
# Resthub bis zum Ausschaltpunkt, ab dem langsames Steigen normal ist.
WATCHDOG_NAHE_K: float = float(os.environ.get("WPS_WATCHDOG_NAHE_K", "3.0"))
# Plateau: alle Fuehler bewegen sich weniger als das im Fenster.
WATCHDOG_PLATEAU_DELTA_K: float = float(
    os.environ.get("WPS_WATCHDOG_PLATEAU_DELTA_K", "0.2"))
# Verdampfer: Deutlicher Abfall im Fenster belegt Kaeltearbeit.
WATCHDOG_VERD_DELTA_K: float = float(
    os.environ.get("WPS_WATCHDOG_VERD_DELTA_K", "1.0"))


def _zahl(wert):
    """Numerischer Sensorwert oder None (bool ist kein Messwert)."""
    if isinstance(wert, bool):
        return None
    if isinstance(wert, (int, float)):
        return float(wert)
    return None


def _temps(state):
    """(unten, mittig, oben, verd) defensiv aus dem State lesen."""
    sensors = getattr(state, "sensors", None)
    return (
        _zahl(getattr(sensors, "t_unten", None)),
        _zahl(getattr(sensors, "t_mittig", None)),
        _zahl(getattr(sensors, "t_oben", None)),
        _zahl(getattr(sensors, "t_verd", None)),
    )


def _zuruecksetzen(control):
    control._watchdog_ein_seit = None
    control._watchdog_letzte_temp = None
    control._watchdog_letzte_temp_zeit = None
    control._watchdog_fenster_start = None
    control._watchdog_fenster_temps = None
    control._watchdog_fenster_verd = None


def pruefe_start_stop(state, now=None):
    """Prueft, ob ein laufender Kompressor "haengt" (kein Waermeeintrag).

    Rueckgabe: {"status": "ok"|"haengt", "grund": str|None,
    "lauf_min": float, "still_min": float, "delta_unten_k": float|None,
    "rate_c_h": float|None}

    "haengt" gilt nur, wenn ueber >= WATCHDOG_MIN_MIN Minuten weder
    ein Fuehler einen Fenster-Trend zeigt, noch eine nominale Rate
    erreicht wird, noch der Verdampfer Kaeltearbeit belegt - und
    (nahe am Ausschaltpunkt) auch kein Plateau vorliegt.
    """
    control = getattr(state, "control", None)
    if control is None:
        return {"status": "ok", "grund": None, "lauf_min": 0.0,
                "still_min": 0.0, "delta_unten_k": None, "rate_c_h": None}
    try:
        if not bool(getattr(control, "kompressor_ein", False)):
            _zuruecksetzen(control)
            return {"status": "ok", "grund": None, "lauf_min": 0.0,
                    "still_min": 0.0, "delta_unten_k": None, "rate_c_h": None}

        now = now or now_for(state)
        ein_seit = getattr(control, "_watchdog_ein_seit", None)
        if ein_seit is None:
            control._watchdog_ein_seit = now
            ein_seit = now

        t_unten, t_mittig, t_oben, t_verd = _temps(state)

        # Legacy-Anker weiter pflegen (Signatur/Diagnose unveraendert).
        if t_unten is not None:
            letzte = _zahl(getattr(control, "_watchdog_letzte_temp", None))
            if letzte is None or abs(t_unten - letzte) >= WATCHDOG_TEMP_DELTA_K:
                control._watchdog_letzte_temp = t_unten
                control._watchdog_letzte_temp_zeit = now

        # Fenster-Anker setzen (Startwerte fuer Trend/Rate/Verdampfer).
        if getattr(control, "_watchdog_fenster_start", None) is None:
            control._watchdog_fenster_start = now
            control._watchdog_fenster_temps = (t_unten, t_mittig, t_oben)
            control._watchdog_fenster_verd = t_verd

        if not isinstance(ein_seit, datetime):
            return {"status": "ok", "grund": None, "lauf_min": 0.0,
                    "still_min": 0.0, "delta_unten_k": None, "rate_c_h": None}

        lauf_min = (now - ein_seit).total_seconds() / 60.0
        letzte_temp_zeit = getattr(control, "_watchdog_letzte_temp_zeit", None)
        still_min = (
            (now - letzte_temp_zeit).total_seconds() / 60.0
            if isinstance(letzte_temp_zeit, datetime) else lauf_min
        )
        fenster_start = getattr(control, "_watchdog_fenster_start", None)
        start_temps = getattr(control, "_watchdog_fenster_temps", None)
        fenster_min = (
            (now - fenster_start).total_seconds() / 60.0
            if isinstance(fenster_start, datetime) else 0.0
        )
        deltas = [None, None, None]
        if isinstance(start_temps, tuple) and len(start_temps) == 3:
            for i, (start_wert, aktuell) in enumerate(
                zip(start_temps, (t_unten, t_mittig, t_oben), strict=False)
            ):
                if start_wert is not None and aktuell is not None:
                    deltas[i] = aktuell - float(start_wert)
        delta_unten, delta_mittig = deltas[0], deltas[1]
        rate_c_h = None
        if fenster_min > 0:
            raten = [
                d / (fenster_min / 60.0)
                for d in (delta_unten, delta_mittig) if d is not None
            ]
            if raten:
                rate_c_h = max(raten)

        def _ok():
            return {"status": "ok", "grund": None,
                    "lauf_min": round(lauf_min, 1),
                    "still_min": round(still_min, 1),
                    "delta_unten_k": delta_unten, "rate_c_h": rate_c_h}

        # 1) Verdampfer-Quercheck: deutlicher Abfall = Kaeltearbeit.
        verd_start = _zahl(getattr(control, "_watchdog_fenster_verd", None))
        if verd_start is not None and t_verd is not None:
            if verd_start - t_verd >= WATCHDOG_VERD_DELTA_K:
                return _ok()
        # 2) Fenster-Trend an einem Fuehler -> Waermeeintrag belegt.
        if any(d is not None and d >= WATCHDOG_FENSTER_DELTA_K for d in deltas):
            return _ok()
        # 3) Nominale Rate -> langsam, aber echt am Heizen.
        if rate_c_h is not None and rate_c_h >= WATCHDOG_MIN_RATE_C_H:
            return _ok()
        # 4) Nahe am Ausschaltpunkt: nur echtes Plateau zaehlt.
        aus = _zahl(getattr(control, "aktueller_ausschaltpunkt", None))
        ref = t_unten if t_unten is not None else t_mittig
        if aus is not None and ref is not None and (aus - ref) < WATCHDOG_NAHE_K:
            plateau = all(
                d is None or abs(d) < WATCHDOG_PLATEAU_DELTA_K for d in deltas
            )
            if not plateau:
                return _ok()

        if lauf_min >= WATCHDOG_MIN_MIN and fenster_min >= WATCHDOG_MIN_MIN:
            grund = (
                f"Kompressor laeuft {lauf_min:.0f} min, aber unten seit "
                f"{still_min:.0f} min unveraendert - Start/Stopp-Watchdog"
            )
            if check_log_throttle(state, "watchdog_start_stop", interval_minutes=10):
                logging.warning("%s", grund)
            return {"status": "haengt", "grund": grund,
                    "lauf_min": round(lauf_min, 1),
                    "still_min": round(still_min, 1),
                    "delta_unten_k": delta_unten, "rate_c_h": rate_c_h}
    except Exception:
        logging.debug("Start/Stopp-Watchdog nicht ermittelbar", exc_info=True)
    return {"status": "ok", "grund": None, "lauf_min": 0.0,
            "still_min": 0.0, "delta_unten_k": None, "rate_c_h": None}