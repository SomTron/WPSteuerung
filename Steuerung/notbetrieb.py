"""Sensor-Notbetrieb: EIN defekter Boiler-Fuehler laeuft weiter (eingeschraenkt).

Hintergrund (Failsafe-Audit 12/2026, Befund B8-Vermerk): Bisher blockierte
JEDER ungueltige Boiler-Fuehler die gesamte Steuerung. Ein einzelner
abgerissener DS18B20 bedeutete: kalter Speicher bis zur Reparatur, obwohl
zwei gesunde Fuehler + Verdampfer eine sichere Notfall-Heizung erlauben.

Neues Verhalten (bewusst eng begrenzt):
- Genau EIN defekter Boiler-Fuehler (oben/mittig/unten) -> **Notbetrieb**:
  nur der Notfallschutz (Prio 110) heizt, Ueberhitzungs-Schwelle wird
  auf ``NOTBETRIEB_MAX_C`` (50 C) gekappt, Lernen pausiert, Manual-Force
  ist gesperrt. Telegram meldet Eintritt (sofort), Tages-Erinnerung und
  Entwarnung.
- Zwei oder mehr defekte Fuehler -> wie bisher: alles aus.
- Verdampfer-Fuehler bleibt unveraendert hart (Hardware-Schutz).

Das Modul ist bewusst klein und frei von Rueck-Importen aus ``main`` -
es wird von ``pcl_steuerung.check_safety_limits`` (dem EINZIGEN
Sicherheits-Einstieg des Hauptloops) aufgerufen und setzt nur State-Felder
plus die Telegram-Meldung. Die eigentliche Regelung (Notfallschutz als
einziger Gewinner, Lern-Freeze, Manual-Sperre) haengt an den Flags.
"""
from __future__ import annotations

import logging
from typing import Optional

import alert_throttle
from clock import now_for
from logic_utils import is_valid_temperature
from telegram_api import send_telegram_message

#: Namen der Boiler-Fuehler (Reihenfolge = Anzeige-Reihenfolge).
BOILER_FUEHLER = ("oben", "unten", "mittig")

#: Obergrenze der Ueberhitzungs-Schwelle im Notbetrieb (C). Mit einem
#: fehlenden Fuehler fehlt die feinste Ueberhitzungs-Wache (oben); die
#: verbleibenden beiden Fuehler werden frueher ernst genommen.
NOTBETRIEB_MAX_C = 50.0

#: Alarm-Key in ``alert_throttle`` (Marker-Attribut am State).
ALARM_KEY = "tg_sensor_notbetrieb"

#: Wiederholungs-Stufen (Minuten): Eintritt sofort, dann 5 min, 30 min,
#: 2 h, danach taeglich (1440) als Erinnerung, bis der Fuehler zurueck ist.
NOTBETRIEB_STEPS_MIN = (0, 5, 30, 120, 1440)


def sensor_notbetrieb_aktiv(state) -> bool:
    """Defensiver Getter: True nur bei echtem ``is True`` (Mock-sicher)."""
    return getattr(getattr(state, "control", None), "sensor_notbetrieb", False) is True


def sensor_notbetrieb_fuehler(state) -> Optional[str]:
    """Name des defekten Fuehlers (``oben``/``unten``/``mittig``) oder None."""
    if not sensor_notbetrieb_aktiv(state):
        return None
    name = getattr(getattr(state, "control", None),
                   "sensor_notbetrieb_fuehler", None)
    return name if name in BOILER_FUEHLER else None


def defekte_boiler_fuehler(t_oben, t_unten, t_mittig) -> list:
    """Namen aller ungueltigen Boiler-Fuehler (in Anzeige-Reihenfolge)."""
    werte = {"oben": t_oben, "unten": t_unten, "mittig": t_mittig}
    return [name for name in BOILER_FUEHLER if not is_valid_temperature(werte[name])]


def effektive_ueberhitz_schwelle(state, schwelle: float) -> float:
    """Schwelle im Notbetrieb auf ``NOTBETRIEB_MAX_C`` kappen.

    Ausserhalb des Notbetriebs unveraendert. Die Kappung schuetzt vor dem
    Fall, dass der fehlende (obere) Fuehler die heisseste Schicht nicht
    mehr sieht - die verbleibenden Fuehler loesen dafuer frueher aus.
    """
    if sensor_notbetrieb_aktiv(state):
        return min(float(schwelle), NOTBETRIEB_MAX_C)
    return float(schwelle)


async def _melde(session, state, text: str) -> bool:
    """Telegram senden (falls konfiguriert). Wirft nie."""
    token = getattr(state, "bot_token", None)
    chat_id = getattr(state, "chat_id", None)
    if not token or not chat_id:
        return False
    try:
        return bool(await send_telegram_message(session, chat_id, text, token))
    except Exception:
        logging.exception("Sensor-Notbetrieb: Telegram-Meldung fehlgeschlagen")
        return False


async def pruefe_sensor_notbetrieb(session, state, t_oben, t_unten, t_mittig) -> Optional[str]:
    """Zustand auswerten und Flags + Meldungen pflegen.

    Rueckgabe: Name des defekten Fuehlers im Notbetrieb, sonst ``None``
    (kein Notbetrieb - auch bei >=2 defekten Fuehlern; dann greift die
    bisherige Komplett-Sperre in ``check_safety_limits``).

    Alarmverlauf:
    - Eintritt (0 -> 1 defekt): sofortige Meldung.
    - Weiter defekt: Wiederholung nach ``NOTBETRIEB_STEPS_MIN``
      (letzte Stufe = taegliche Erinnerung).
    - Rueckkehr (1 -> 0 defekt): Entwarnung + Drossel-Reset, damit ein
      spaeterer Defekt sofort wieder gemeldet wird.
    - Wechselt der defekte Fuehler (z. B. oben -> unten): sofortige
      Meldung mit neuem Namen (anderer Sachverhalt, kein Flattern).
    """
    defekte = defekte_boiler_fuehler(t_oben, t_unten, t_mittig)
    control = getattr(state, "control", None)
    if control is None:
        return None
    vorher = sensor_notbetrieb_fuehler(state)
    jetzt = defekte[0] if len(defekte) == 1 else None

    if jetzt is None:
        control.sensor_notbetrieb = False
        control.sensor_notbetrieb_fuehler = None
        if vorher is not None:
            alert_throttle.reset(state, ALARM_KEY)
            logging.info(
                "Sensor-Notbetrieb beendet: Fuehler '%s' ist zurueck - "
                "Normalbetrieb wieder aktiv", vorher,
            )
            await _melde(
                session, state,
                "✅ *Entwarnung: Sensor-Normalbetrieb*\n"
                f"Der Fuehler '{vorher}' liefert wieder gueltige Werte.\n"
                "Die Steuerung heizt wieder im Normalbetrieb.",
            )
        return None

    control.sensor_notbetrieb = True
    control.sensor_notbetrieb_fuehler = jetzt

    if vorher is None:
        logging.warning(
            "Sensor-Notbetrieb aktiv: Fuehler '%s' defekt/ungueltig - "
            "es heizt nur noch der Notfallschutz (begrenzt auf %.0f C)",
            jetzt, NOTBETRIEB_MAX_C,
        )
        wartezeit = 0
    elif vorher != jetzt:
        logging.warning(
            "Sensor-Notbetrieb: defekter Fuehler gewechselt (%s -> %s)",
            vorher, jetzt,
        )
        wartezeit = 0
    else:
        wartezeit = None  # Dauerzustand: Drossel entscheidet unten

    if wartezeit == 0:
        # Eintritt/Wechsel: sofort melden und Drossel neu starten.
        alert_throttle.reset(state, ALARM_KEY)
        # reset() loescht den Marker -> soll_senden liefert sofort True.
        if alert_throttle.soll_senden(
                state, ALARM_KEY, now_for(state),
                getattr(state, "local_tz", None), NOTBETRIEB_STEPS_MIN):
            await _melde(
                session, state,
                "⚠️ *Sensor-Notbetrieb aktiv*\n"
                f"Der Fuehler '{jetzt}' ist defekt (keine gueltigen Werte).\n"
                "Es heizt nur noch der Notfallschutz - Legionellen/PV/"
                "CalcStart sind gesperrt, Lernen pausiert.\n"
                "Bitte den Fuehler pruefen (Stecker/Kabel).",
            )
    elif alert_throttle.soll_senden(
            state, ALARM_KEY, now_for(state),
            getattr(state, "local_tz", None), NOTBETRIEB_STEPS_MIN):
        await _melde(
            session, state,
            "⚠️ *Sensor-Notbetrieb besteht weiter*\n"
            f"Fuehler '{jetzt}' weiterhin defekt - es heizt nur der "
            "Notfallschutz. Bitte bald pruefen.",
        )
    return jetzt
