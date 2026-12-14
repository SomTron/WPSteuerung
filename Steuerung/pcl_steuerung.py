"""Steuerungs-/Sicherheits-Einstieg (Router-Split aus priority_control_logic).

check_safety_limits ist der einzige Sicherheits-Einstieg des Hauptloops;
handle_mode_switch und _is_nachtsperre_aktiv ergaenzen ihn. Fuer gemeinsame
Helfer (check_for_sensor_errors, check_verdampfer_schutz, check_log_throttle,
_effektive_ueberhitzung_schwelle) wird zur Laufzeit auf priority_control_logic
zugegriffen (pcl.<name>).
"""
import logging
from datetime import datetime
from typing import Callable

from json_config import WPSteuerungConfig

import priority_control_logic as pcl


def _merke_start_sperre(state, text, start_gewuenscht: bool) -> None:
    """Setzt den Sperrgrund einer Start-Schutzregel - nur bei Startwunsch.

    BEFUND 18.10.2026: `handle_compressor_on` laeuft auch dann, wenn keine
    Regel heizen will (Gewinner sagt AUS). Die Start-Schutzregeln setzten
    ihren Grund trotzdem und ueberschrieben damit den spaeteren
    `blocking_reason = None`-Zweig: Im Betriebslog 14.09.-18.10.2026 standen
    51 Statuszeilen mit "Info: Start-Antizipation", obwohl in diesen Zyklen
    gar kein Start beantragt war - der echte Grund (AdaptivePV: "Speicher oben
    voll") fehlte dadurch im Journal. Ohne Startwunsch gehoert hier kein
    Sperrgrund hin.
    """
    if start_gewuenscht:
        state.control.blocking_reason = text


def _regelfuehler_fuer(gewinner, t_oben, t_mittig, t_unten):
    """Regelfuehler des Gewinners: explizites Feld bevorzugt, sonst Textsuche.

    Seit 14.12.2026 setzt jede Regel ``RegelErgebnis.temperaturfuehler``.
    Die alte Textsuche (``unten`` zuerst) bleibt nur als Rueckfall fuer
    Fremd-/Alt-Ergebnisse ohne Feld erhalten - sie konnte bei einem
    Regeltext, der "unten" nur beilaeufig nennt, den falschen Fuehler
    waehlen (Befund 14.12.2026).
    """
    if gewinner is None:
        return t_unten
    fuehler_text = str(
        getattr(gewinner, "temperaturfuehler", None) or ""
    ).strip().lower()
    if fuehler_text in ("mitte", "mittig"):
        return t_mittig
    if fuehler_text == "oben":
        return t_oben
    if fuehler_text == "unten":
        return t_unten
    grund = (getattr(gewinner, "grund", None) or "").lower()
    name = (getattr(gewinner, "name", None) or "").lower()
    if "unten" in grund or "unten" in name:
        return t_unten
    if "mitte" in grund or "mitte" in name:
        return t_mittig
    if "oben" in grund or "oben" in name:
        return t_oben
    return t_unten


async def handle_mode_switch(
    state, session, t_oben, t_mittig, set_kompressor_status_func: Callable
):
    """
    Prueft ob bei Regelwechsel der Kompressor ausgeschaltet werden sollte.
    Wird nur bei Wechsel von EIN->EIN (andere Regel) relevant.
    """
    if not state.control.kompressor_ein:
        return False

    # Bei Prioritaeten-System: Der neue Regel-Zyklus bestimmt automatisch
    # ob weiterlaufen soll. Kein aktives Ausschalten noetig bei Moduswechsel.
    # Das handle_compressor_off uebernimmt die Temp-Logik.
    return False


async def check_safety_limits(
    session,
    state,
    t_oben,
    t_unten,
    t_mittig,
    t_verd,
    set_kompressor_status_func: Callable,
):
    """
    Erweiterte Sicherheitspruefungen basierend auf der JSON-Config.

    Einziger Sicherheits-Einstieg des Hauptloops. Hier laufen SIE alle
    Schutzabschaltungen zusammen:

    1. Sensorpruefung (oben/unten/mittig): ungueltige Werte (NaN, Inf,
       -127 C eines abgerissenen DS18B20, Ausserhalb des plausiblen
       Bereichs) blockieren das Einschalten.
    2. Ueberhitzungsschutz am oberen UND am unteren Fuehler.
    3. Verdampfer-Schutz: ungueltige Verdampfertemperatur sowie der
       Eisfrei-Schutz mit Hysterese (ein vereister Verdampfer kann den
       Kompressor mechanisch zerstoeren).
    4. Max-Temperatur-Warnung (KEIN Abschalten, nur sichtbar).

    BUGFIX (Befund 21.10.2026): Der Aufruf von `check_sensors_and_safety`
    wurde am 02.09.2026 (Commit 51540d3, "redundante Safety-Pruefung
    entfernt") geloescht - in der Annahme, `check_safety_limits` delegiere
    bereits intern. Das tat es NICHT: `check_sensors_and_safety` wurde
    nirgends mehr aufgerufen. Damit waren drei Schutzabschaltungen seit
    dem 02.09.2026 tot:
      * der Verdampfer-Eisfrei-Schutz (Hardware-Risiko!),
      * die Sensorfehler-Sperre (abgerissener Fühler),
      * die Ubertemperaturpruefung am unteren Fuehler.

    Der Kommentar in main.py behauptete die Delegation - jetzt stimmt er.
    """
    # Die Ueberhitzungsschwelle wird HIER berechnet und durchgereicht:
    # `_effektive_ueberhitzung_schwelle` kennt den Nachlauf-/Abkuehlphase-
    # Bypass der Legionellenfahrt (der Boiler bleibt nach der Prophylaxe
    # bewusst heiss). Die Berechnung in safety_logic kann das nicht
    # kennen (Circular-Import) - deshalb der Override.
    ueberhitz = pcl._effektive_ueberhitzung_schwelle(state)

    # Schritt 1: Sensorpruefung + Sensor-Notbetrieb.
    # - 0 defekte Fuehler: normal weiter.
    # - Genau 1 defekter Fuehler: Notbetrieb (siehe notbetrieb.py) - es
    #   heizt nur noch der Notfallschutz mit gekappter Schwelle. Eintritt,
    #   taegliche Erinnerung und Entwarnung gehen an Telegram.
    # - >= 2 defekte Fuehler: wie bisher alles aus (keine Aussage moeglich).
    _nb_fuehler = await pcl.notbetrieb.pruefe_sensor_notbetrieb(
        session, state, t_oben, t_unten, t_mittig
    )
    if _nb_fuehler is None and not await pcl.check_for_sensor_errors(
            session, state, t_oben, t_unten, t_mittig):
        state.control.ausschluss_grund = "Sensorfehler"
        state.control.blocking_reason = "Sensor-Fehler"
        if state.control.kompressor_ein:
            await set_kompressor_status_func(
                state, False, force=True, end_grund="sensorfehler"
            )
        return False
    if _nb_fuehler is not None:
        ueberhitz = pcl.notbetrieb.effektive_ueberhitz_schwelle(state, ueberhitz)

    # Schritt 2: Ueberhitzungsschutz (Ausschalten). Waehrend einer
    # Legionellenfahrt dynamisch auf legionellen_max_temp_c angehoben,
    # damit der Schutz die Prophylaxe nicht abbricht.
    #
    # Befund 14.12.2026: Geprueft wurden nur `oben` und `unten` - der
    # mittlere Fuehler fehlte, obwohl `boiler_max_fuehler` auch "mitte"/"max"
    # erlaubt (dann ist er die Bezugsgroesse der Regelung) und im
    # Sensor-Notbetrieb genau der verbliebene heisse Fuehler sein kann.
    # Jetzt zaehlen alle drei Boiler-Fuehler.
    _heisse = [
        (name, wert)
        for name, wert in (("oben", t_oben), ("unten", t_unten), ("mittig", t_mittig))
        if wert is not None and wert >= ueberhitz
    ]
    if _heisse:
        _name, _wert = max(_heisse, key=lambda item: item[1])
        state.control.blocking_reason = (
            f"UEBERHITZUNG ({_name} {_wert:.1f}C >= {ueberhitz:.1f}C)"
        )
        state.control.ausschluss_grund = (
            f"Übertemperatur (>= {ueberhitz:.1f} Grad)"
        )
        if state.control.kompressor_ein:
            logging.critical(
                f"UEBERHITZUNG: {_wert:.1f}C ({_name}) - Sofort-Abschaltung!"
            )
            # BEFUND 31.10.2026: Ohne end_grund landete der Freitext
            # "UEBERHITZUNG (58.0C >= 58.0C)" als Zyklus-Endgrund in der CSV
            # und der reason_code wurde "unbekannt". Jetzt ein stabiler Code.
            await set_kompressor_status_func(
                state, False, force=True, end_grund="uebertemperatur"
            )
        return False

    # Schritt 3: Verdampfer-Schutz (Eisfrei + Gueltigkeit). Ein vereister
    # Verdampfer kann den Kompressor mechanisch zerstoeren.
    if not await pcl.check_verdampfer_schutz(state, t_verd, set_kompressor_status_func):
        return False

    # Defensiv: States ohne priority_config (Alt-/Test-States) fallen auf die
    # Standardgrenze zurueck, statt hier zu scheitern - noetig, seit
    # `safety_logic.check_sensors_and_safety` an diese Funktion delegiert.
    cfg = getattr(getattr(state, "priority_config", None), "sicherheit", None)

    # 4. Max-Temperatur nur als Warnung (kein Abschalten, Schwellwert: max_temp_c + 2)
    # Während Legionellenbetrieb auf 65°C erhöhen, dann bis Temp um 1°C unter normal gefallen
    # (49°C wenn normal 50°C) auf 65°C belassen, danach normale Grenzwerte
    normal_max_temp_warn = float(getattr(cfg, "max_temp_c", 48.0)) + 2.0  # Normal 50°C
    if hasattr(state.control, 'active_rule_name') and state.control.active_rule_name == 'Legionellen':
        max_temp_warn = 65.0  # Während Legionellenbetrieb
    else:
        # Nach Legionellenbetrieb: Warnung erst wieder bei normaler Temp wenn vorher Legionellen
        # None-Guard: im Sensor-Notbetrieb kann t_oben fehlen (defekter
        # Fuehler) - der Vergleich darf dann nicht crashen.
        last_was_legionellen = getattr(state, '_last_was_legionellen', False)
        if last_was_legionellen and t_oben is not None and t_oben >= normal_max_temp_warn:
            max_temp_warn = 65.0  # Noch erhöht bis Temp unter normal - 1°C fällt
        else:
            max_temp_warn = normal_max_temp_warn
        # Reset wenn unter normal - 1°C gefallen
        if t_oben is not None and t_oben < normal_max_temp_warn - 1.0:
            state._last_was_legionellen = False

    if t_oben is not None and t_oben >= max_temp_warn:
        # Hysteresis: Warnung erst wieder aktiv wenn Temp um 1°C unter aktuellen Warnwert gefallen
        last_warned_at = getattr(state, '_last_temp_warn_threshold', None)
        is_valid_threshold = isinstance(last_warned_at, (int, float))
        if last_warned_at is None or not is_valid_threshold or t_oben < last_warned_at - 1.0:
            state._last_temp_warn_threshold = max_temp_warn
            if pcl.check_log_throttle(state, 'log_max_temp_warn', interval_minutes=5):
                logging.warning(
                    f'Temperatur ueber Normalbereich: {t_oben:.1f}°C >= {max_temp_warn}°C (kein Abschalten)'
                )
    return True



def _is_nachtsperre_aktiv(cfg: WPSteuerungConfig, now: datetime) -> bool:
    """Prueft ob die Nachtsperre aktiv ist."""
    start = cfg.sicherheit.nachtsperre_start
    ende = cfg.sicherheit.nachtsperre_ende
    h = now.hour
    if start <= ende:
        return start <= h < ende
    return h >= start or h < ende
