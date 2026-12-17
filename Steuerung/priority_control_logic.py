# -*- coding: utf-8 -*-
"""
Prioritaetenbasierte Steuerungslogik (Pareto-optimiert).

Ersetzt die modusbasierte Logik durch eine Regelengine mit Prioritaeten.
Jede Regel bewertet unabhaengig die aktuelle Situation.
Die Regel hoechster Prioritaet bestimmt das Schaltverhalten.
"""

import logging
import datetime as _datetime_module
from datetime import date, datetime, timedelta
from typing import Callable, Optional

from utils import safe_timedelta
from clock import now_for
from constants import (
    BASIS_COMFORT_TEMP_C,  # noqa: F401 - Re-Export fuer pcl_setpoints
    CONFIG_CHECK_INTERVAL_SEC,
    DEFAULT_PV_ARRAY_SIZE_QM,
    FORECAST_MAX_AGE_HOURS,
    MAX_SOLAR_BUFFER_TEMP_C,  # noqa: F401  (von pcl_setpoints ueber pcl. genutzt)
    SOLAR_DATA_STALE_THRESHOLD_MIN,
)
from logic_utils import (
    check_log_throttle,
    normalize_forecast_wh_qm,
)
from legionellen_plan import clear_plan
from safety_logic import (
    verdampfer_grenzen,  # noqa: F401  (Vorstart-Guard in handle_compressor_on)
    check_for_sensor_errors,  # noqa: F401  (von pcl_steuerung ueber pcl. genutzt)
    check_verdampfer_schutz,  # noqa: F401  (von pcl_steuerung ueber pcl. genutzt)
    handle_critical_compressor_error,
)
import notbetrieb  # noqa: F401  (von pcl_steuerung ueber pcl.notbetrieb genutzt)
from priority_control import (
    bewerte_alle_regeln,
    calcstart_nachtsperre_konflikt,
    calcstart_wirksame_zielzeit,
    formatiere_ergebnisse,
    _uhr_text,
)

# Stabile Referenz auf die echte datetime-Klasse. Einige Tests patchen das
# Modul-Attribut `datetime`; isinstance-Pruefungen nutzen daher _REAL_DATETIME.
_REAL_DATETIME = datetime


def _now_for_state(state):
    """Einheitliche Zeitquelle fuer State.

    Injizierbar ueber ``state.clock`` (siehe ``clock.now_for``); Tests, die
    eine feste Zeit brauchen, patchen ``priority_control_logic.now_for`` oder
    setzen ``state.clock``. Der fruehere ``datetime``-Monkeypatch-Fallback ist
    damit entfallen. Der Wrapper loest ``now_for`` als Modulattribut auf,
    damit ein Patch von ``now_for`` wirksam wird (ein reiner Alias
    ``_now_for_state = now_for`` wuerde den Patch nicht sehen).
    """
    return now_for(state)


def _sic(state):
    """Sicherheits-Config aus dem State (robust gegen Mock-/Alt-States).

    Zentralisiert die mehrfach wiederholte Kette
    ``getattr(getattr(state, "priority_config", None), "sicherheit", None)``.
    """
    return getattr(getattr(state, "priority_config", None), "sicherheit", None)

try:
    import entscheidungs_log
except ImportError:
    entscheidungs_log = None

try:
    from telegram_api import send_telegram_message  # noqa: F401 - Verfuegbarkeits-Probe
except ImportError:
    pass

# Sicherheitsabstand zum harten Boiler-Maximum beim Neueinschalten (K).
# Default 2.0: Bei Bezugsfuehler >= 46C (Limit 48C) wird kein EIN mehr
# ausgeloest, damit ein Start das Limit nicht innerhalb der Mindestlaufzeit
# erreicht (Incident 26.08.: EIN bei unten 47.94C -> nach 2 min BOILERMAX-AUS).
BOILER_MAX_EIN_ABSTAND_K = 2.0

# Mindesthaltezeit des Gewinners (Nutzerentscheidung D(c), 5 min).
# Ein einmal bestaetigter Gewinner bleibt mindestens so lange gueltig, bevor
# ein ANDERER Gewinner uebernehmen darf. Hintergrund: Im Bestandslog flatterte
# der Notfallschutz am 03.09.2026 40-mal in 30 min, weil `oben` zwischen 36.0
# und 36.06C pendelte - der 2-Loop-Debounce (~20 s) ist gegen ein 0.06-K-
# Rauschen zu kurz. Wichtig: Die Sicherheits-Abschaltungen (Boiler-Max,
# Ueberhitzung, Not-Aus, Druckschalter) liegen AUSSERHALB dieser Gewinner-Wahl
# und greifen unveraendert sofort; nur die Wahl zwischen den Regeln wird
# gedaempft.
GEWINNER_MINDESTHALTE_MIN = 5.0

#: Obergrenze der Abkuehlphase nach einer Legionellenfahrt (Stunden).
#: Nutzeranforderung: Nach der Prophylaxe bleibt das angehobene Limit
#: (legionellen_max_temp_c) so lange aktiv, bis `oben` das normale Limit
#: DEUTLICH unterschritten hat - sonst wuerde das 48-C-Limit einen noch
#: heissen Boiler sofort abwuergen. Diese Frist begrenzt die Phase, damit der
#: Schutz nicht dauerhaft ausser Kraft bleibt.
LEGIONELLEN_ABKUEHL_MAX_H = 12.0


def set_last_compressor_off_time(state, time_val):
    """Setzt den Zeitpunkt des letzten Kompressor-Ausschaltens."""
    state.stats.last_compressor_off_time = time_val


def _sperrinfo_fuer_log(state) -> dict:
    """Sperrzustand der Takt-/Laufzeitschutzlogik fuer das Entscheidungslog.

    Ohne diese Felder war im Log nicht erkennbar, warum eine Zeile mit
    "soll_einschalten=True" bei ruhendem Kompressor nicht zu einem Start
    fuehrte (Log 22.09.: 87 min Standby bei 6,6-7,7 kW PV, Ursache im alten
    Log nicht aufloesbar). Robust gegen Mock-States - nur getattr.
    """
    out = {}
    jetzt = _now_for_state(state)
    sperre = getattr(state.control, "restart_lockout_until", None)
    if isinstance(sperre, datetime):
        try:
            out["neustartsperre_bis"] = sperre.isoformat(timespec="seconds")
            rest = (sperre - jetzt).total_seconds() / 60.0
            if rest > 0:
                out["neustartsperre_rest_min"] = round(rest, 1)
        except (TypeError, ValueError, OverflowError):
            pass
    letzte_aus = getattr(state.stats, "last_compressor_off_time", None)
    if isinstance(letzte_aus, datetime):
        try:
            out["seit_letzter_aus_min"] = round(
                (jetzt - letzte_aus).total_seconds() / 60.0, 1
            )
        except (TypeError, ValueError, OverflowError):
            pass
    if "neustartsperre_bis" in out:
        out["sperrend"] = ["neustartsperre_bis"]
    return out


def setze_neustartsperre(state, minuten: int = 10) -> None:
    """Setzt eine explizite Neustartsperre fuer den Kompressor.

    Ersetzt den alten Trick, last_compressor_off_time in die Zukunft zu
    setzen: Die Sperre ist jetzt ein eigenes Feld mit klar lesbarem
    Blocking-Reason, statt eine Mindestpausen-Rechnung zu verfaelschen."""
    state.control.restart_lockout_until = _now_for_state(state) + timedelta(
        minutes=minuten
    )


async def check_pressure_and_config(
    session,
    state,
    handle_pressure_check_func: Callable,
    set_kompressor_status_func: Callable,
    only_pressure: bool = False,
):
    """Prueft Druckschalter und aktualisiert Konfiguration bei Bedarf."""
    pressure_ok = await handle_pressure_check_func(session, state)
    if state.control.last_pressure_state != pressure_ok:
        logging.info(f"Druckschalter: {'OK' if pressure_ok else 'Fehler'}")
        state.control.last_pressure_state = pressure_ok
    if not pressure_ok:
        state.control.ausschluss_grund = "Druckschalterfehler"
        state.control.blocking_reason = "Druckschalter-Fehler"
        if state.control.kompressor_ein:
            await set_kompressor_status_func(
                state, False, force=True, end_grund="druckfehler"
            )
        return False

    if not only_pressure:
        if safe_timedelta(
            _now_for_state(state), state._last_config_check, state.local_tz
        ) > timedelta(seconds=CONFIG_CHECK_INTERVAL_SEC):
            state.update_config()
            state._last_config_check = _now_for_state(state)
    return True


def _solar_daten_veraltet(state) -> bool:
    """True, wenn die Solax-Daten aelter als der Stale-Schwellwert sind.

    Die PV-abhaengigen Regeln werden dann pausiert (siehe priority_control);
    main.py setzt zusaetzlich die Werte selbst auf 0."""
    last_api_call = getattr(state.solar, "last_api_call", None)
    if not isinstance(last_api_call, _datetime_module.datetime):
        return True  # nicht lieferbar oder Mock/ungültig -> fail-safe
    try:
        alter_min = safe_timedelta(
            _now_for_state(state), last_api_call, state.local_tz
        ).total_seconds() / 60.0
    except (TypeError, ValueError) as exc:
        # Fehlerhafte Zeitdaten sind nicht frisch. Fail-safe: Solarregeln
        # pausieren, statt mit einem unkontrollierbaren Zustand zu arbeiten.
        logging.debug("Alter der Solax-Daten nicht bestimmbar; stale=%s", exc)
        return True
    return alter_min < 0 or alter_min > SOLAR_DATA_STALE_THRESHOLD_MIN


def _forecast_daten_veraltet(state) -> bool:
    """Forecast ist nach der Update-Frist nicht mehr vertrauenswürdig."""
    updated = getattr(state, "last_forecast_update", None)
    if updated is None:
        # Ohne erfolgreichen Abruf darf weder ein gespeicherter noch ein
        # bereits gesetzter Forecast als aktuell verwendet werden.
        hat_forecast = any(
            getattr(state.solar, name, None) is not None
            for name in ("forecast_today", "forecast_tomorrow", "forecast_day2")
        )
        hat_plan = getattr(state, "legionellen_planned_date", None) is not None
        state.forecast_stale = bool(hat_forecast or hat_plan)
        state.forecast_age_s = None
        if state.forecast_stale:
            logging.debug("Forecast-Daten ohne Aktualisierungszeitpunkt -> stale")
        return state.forecast_stale
    if not isinstance(updated, _datetime_module.datetime):
        state.forecast_age_s = None
        return True
    try:
        age = safe_timedelta(
            _now_for_state(state), updated, state.local_tz
        ).total_seconds()
        state.forecast_age_s = max(0, int(age))
        stale = age < 0 or age > FORECAST_MAX_AGE_HOURS * 3600
        state.forecast_stale = stale
        return stale
    except (TypeError, ValueError):
        state.forecast_age_s = None
        state.forecast_stale = True
        return True


def _invalidate_legionellen_plan(state, reason: str = "Forecast veraltet") -> None:
    """Alten Legionellen-Tagesplan verwerfen, statt ihn weiter zu starten.

    Ein noch gültiger Plan bleibt dabei erhalten. Vorher wurde jeder Plan
    verworfen, sobald die Tagesprognose einmal unvollständig war - und die
    3-Tage-Prognose erreicht das Planungsfenster Freitag-Sonntag montags
    und dienstags nicht. Ein einzelner fehlender day2-Wert kostete damit
    zwei Tage ohne Termin.

    Der Plan wird nur verworfen, wenn er inhaltlich nicht mehr trägt:
      - sein Datum liegt in der Vergangenheit,
      - er ist aelter als FORECAST_MAX_AGE_HOURS, oder
      - es gab nie einen.

    Erhalten bleibt er nur bis zum nächsten vollständigen Prognose-Update;
    dann wird ohnehin neu bewertet, und der Start ist zusätzlich
    quellen-gegated (PV/Batterie).
    """
    tag = getattr(state, "legionellen_planned_tag", None)
    plan_datum = getattr(state, "legionellen_planned_date", None)
    erstellt = getattr(state, "legionellen_plan_created_at", None)

    # Typprüfung: Mock-/Partial-States liefern Attribute, gegen die weder
    # verglichen noch gerechnet werden kann.
    if (
        isinstance(tag, int)
        and isinstance(plan_datum, date)
        and isinstance(erstellt, datetime)
    ):
        heute = _now_for_state(state).date()
        if plan_datum >= heute:
            try:
                alter = (_now_for_state(state) - erstellt).total_seconds()
            except (TypeError, ValueError):
                alter = None
            if alter is not None and alter <= FORECAST_MAX_AGE_HOURS * 3600:
                logging.info(
                    "Legionellenplan bleibt erhalten (%s): %s, aber Plan (%s) "
                    "noch gueltig - Neubewertung beim naechsten Forecast",
                    reason, plan_datum, tag,
                )
                return
            logging.info(
                "Legionellenplan veraltet (%.1f h > %.1f h) -> verworfen",
                (alter or 0) / 3600.0, FORECAST_MAX_AGE_HOURS,
            )
    clear_plan(state, reason, persist=True)


def _set_stale_forecast(state) -> None:
    """Alle prognoseabhängigen Felder neutralisieren, nie alte Werte weitergeben."""
    state.forecast_stale = True
    state.forecast_age_s = None
    _invalidate_legionellen_plan(state, "Forecast veraltet")
    if check_log_throttle(state, "_log_forecast_stale", interval_minutes=30):
        logging.warning(
            "Forecast veraltet/ungültig -> Prognose-Regeln werden nicht mehr gesteuert"
        )
    for name in (
        "forecast_today",
        "forecast_tomorrow",
        "forecast_day2",
        "forecast_hourly_wm2",
    ):
        setattr(state.solar, name, None)


def _gelerntes_morgenfenster(learning_engine, wochentag=None):
    """Gelerntes Morgen-Zapffenster defensiv abfragen (alte Fakes fehlt es)."""
    if not learning_engine or not hasattr(
        learning_engine, "get_learned_morning_window"
    ):
        return None
    try:
        # Wochentag durchreichen, damit die tagtyp-getrennte Morgen-
        # Zielzeit greift (aeltere Engines/Fakes ohne Parameter fallen
        # ueber TypeError auf den bisherigen Aufruf zurueck).
        if wochentag is not None:
            try:
                return learning_engine.get_learned_morning_window(
                    wochentag=wochentag)
            except TypeError:
                pass
        return learning_engine.get_learned_morning_window()
    except Exception as e:  # pragma: no cover - Lernen darf nie blockieren
        logging.debug(f"Morgenfenster nicht ermittelbar: {e}")
        return None


# Die PV-/Quellen-/Fenster-Helfer (inkl. PV_WEITERLAUF_REGELN) liegen in
# `pcl_pv.py` (Router-Split). Re-Export am Ende dieser Datei.


def _pruefe_calcstart_nachtsperre(state, gelernte_zielzeit):
    """Konfigurations-Guard: CalcStart-Zielzeit vs. Nachtsperre (Abschnitt 4).

    Eine Zielzeit innerhalb/hinter der Sperre macht die Regel stumm - einmal
    pro Konfigurations-/Lernstand-Aenderung warnen, damit der Betreiber den
    Konflikt sieht statt sich ueber kaltes Wasser zu wundern.
    """
    try:
        _cs_cfg = state.priority_config.calculated_start
        # Die gelernte Zeit ist die ZAPFZEIT; die Regel plant mit der
        # WIRKSAMEN Zielzeit = Zapfzeit - ziel_vorlauf_h (Default 1 h).
        # Der Guard muss dieselbe Zeit pruefen - sonst meldete er z. B.
        # "Zielzeit 20.64:00" (Zapfzeit 20:38), obwohl CalcStart-Abend
        # gegen 19:38 plant (Review 15.12.2026).
        try:
            _vorlauf = max(
                0.0, float(getattr(_cs_cfg, "ziel_vorlauf_h", 1.0) or 0.0))
        except (TypeError, ValueError):
            _vorlauf = 1.0
        if gelernte_zielzeit is not None:
            ziel_pruefung = max(0.0, float(gelernte_zielzeit) - _vorlauf)
        else:
            ziel_pruefung = float(_cs_cfg.target_uhr)
        calc_tot, _, calc_hinweis = calcstart_nachtsperre_konflikt(
            float(ziel_pruefung),
            state.priority_config.sicherheit.nachtsperre_start,
            state.priority_config.sicherheit.nachtsperre_ende,
        )
        # Stabile Signatur: Die gelernte Zielzeit ist ein EWMA und
        # driftet staendig (Live 19,08 -> 21,53 Uhr). Mit der rohen
        # Zielzeit als Signatur warnte der Guard bei JEDER Drift neu
        # (19 Meldungen in 5 Tagen). Signatur = Konfliktart +
        # gekappte Zielzeit (der Sperrenbeginn bzw. die Zielzeit,
        # wenn sie gesund ist) - dieselbe Lage warnt nur einmal.
        _wirksame_ziel = calcstart_wirksame_zielzeit(
            float(ziel_pruefung),
            state.priority_config.sicherheit.nachtsperre_start,
            state.priority_config.sicherheit.nachtsperre_ende,
        )
        signatur = (calc_tot, round(float(_wirksame_ziel), 2))
        if (calc_tot or calc_hinweis) and getattr(
            state, "_calcstart_warn_signatur", None
        ) != signatur:
            state._calcstart_warn_signatur = signatur
            # Herkunft der Zielzeit mitliefern, wenn sie aus dem Lernen
            # kommt: "gelernte Zapfzeit 20:38 - 1h Vorlauf" erklaert, WARUM
            # die Zielzeit hinter der Nachtsperre liegt (Nutzerfrage
            # 15.12.2026: "Warum wird abends nicht erreicht?").
            _quelle_txt = ""
            if gelernte_zielzeit is not None:
                _quelle_txt = (
                    f" [gelernte Zapfzeit {_uhr_text(float(gelernte_zielzeit))}"
                    + (f" - {_vorlauf:g}h Vorlauf" if _vorlauf > 0 else "")
                    + "]"
                )
            if calc_tot:
                logging.error(f"CalcStart-Konflikt: {calc_hinweis}{_quelle_txt}")
            else:
                # Kein Alarm: Die Zielzeit auf den Nachtsperren-Beginn zu legen
                # ist das gewollte Verhalten (Nutzerentscheid 15.12.2026) -
                # einmal pro Prozess als INFO dokumentieren.
                logging.info(f"CalcStart: {calc_hinweis}{_quelle_txt}")
    except (TypeError, ValueError):
        pass  # ungueltige Lernwerte: Regel-Engine faengt das selbst ab


def _logge_bewertung(state, alle_ergebnisse):
    """Regel-Bewertung kompakt loggen (nur bei Aenderung) - Abschnitt 7."""
    if _soll_priority_loggen(state, alle_ergebnisse):
        stale_marker = "[STALE] " if _solar_daten_veraltet(state) else ""
        logging.info(
            f"Regel-Bewertung {stale_marker}({len(alle_ergebnisse)} Regeln):\n"
            f"{formatiere_ergebnisse(alle_ergebnisse)}"
        )


def _ziehe_notfall_nach(state, alle_ergebnisse, effektive_config):
    """Notfall-Lauf (Prio 110) nachziehen - Abschnitt 9.

    Der Notfallschutz darf seine Abschalt-Hysterese nur auf den Lauf anwenden,
    den er selbst gestartet hat. Sonst wuerde er bei warmem `oben` jeden Lauf
    einer anderen Regel (Prio 60/47/78) ueber den Hysterese-Zweig mit Prio 110
    abwuergen.
    """
    _notfall_erg = next((e for e in alle_ergebnisse if e.name == "Notfallschutz"), None)
    if _notfall_erg is None:
        return
    vorher = bool(getattr(state.control, "notfall_aktiv", False))
    if _notfall_erg.einschalten is True:
        # Notfall laeuft (frisch gestartet ODER per Hysterese fortgesetzt)
        nachher = True
    elif _notfall_erg.einschalten is False:
        # Der Notfallschutz beendet seinen eigenen Lauf -> Zustand loeschen
        nachher = False
    else:
        # Stumm: Zustand unveraendert, solange der Kompressor laeuft.
        nachher = vorher and bool(state.control.kompressor_ein)
    state.control.notfall_aktiv = nachher
    if vorher != nachher:
        logging.info(
            f"Notfallschutz-Lauf {'gestartet' if nachher else 'beendet'} "
            f"(Fühler-Schwelle {effektive_config.notfallschutz.einschalten_bei_c}"
            f"-{effektive_config.notfallschutz.ausschalten_bei_c}C)"
        )


def _baue_ergebnis_objekt(state, gewinner, alle_ergebnisse, regelfuehler,
                          solar_ueberschuss_aktiv, should_on):
    """Ergebnis-Objekt (Rueckgabe-Wert) bauen - Abschnitt 13."""
    return {
        "modus": gewinner.name if gewinner else "Keine Regel aktiv",
        "einschaltpunkt": state.control.aktueller_einschaltpunkt,
        "ausschaltpunkt": state.control.aktueller_ausschaltpunkt,
        "regelfuehler": regelfuehler,
        "solar_ueberschuss_aktiv": solar_ueberschuss_aktiv,
        "soll_einschalten": should_on,
        "gewinner_ergebnis": gewinner,
        "alle_ergebnisse": alle_ergebnisse,
    }


def _schreibe_setpoints(state, gewinner, alle_ergebnisse, effektive_config):
    """Gewinner + Ein-/Ausschaltpunkte in State schreiben (Abschnitt 8).

    `requested_rule_name` darf eine wartende Regel sein; die `effective_*`-Felder
    beschreiben dagegen ausschliesslich einen laufenden Hardware-Zyklus und
    werden bei AUS nicht aus dem letzten Modus geerbt.
    """
    if not state.control.kompressor_ein:
        state.control.active_rule_sensor = None
    if gewinner is None:
        waiting = _wartende_quellenregel(alle_ergebnisse)
        state.control.requested_rule_name = waiting.name if waiting else None
        state.control.winner_rule_name = None
    else:
        state.control.requested_rule_name = gewinner.name
        state.control.winner_rule_name = gewinner.name

    state.control.source_current = _aktuelle_quellenbezeichnung(state)
    if state.control.kompressor_ein:
        state.control.effective_rule_name = (
            getattr(state.control, "effective_rule_name", None)
            or getattr(state.control, "_lauf_start_regel", None)
            or getattr(state.control, "previous_modus", None)
        )
        state.control.active_rule_name = state.control.effective_rule_name
        state.control.effective_source = (
            getattr(state.control, "source_at_start", None)
            or state.control.source_current
        )
    else:
        state.control.effective_rule_name = None
        state.control.active_rule_name = None
        state.control.effective_source = None
        state.control.source_at_start = None

    if gewinner is not None:
        if gewinner.name == state.control.effective_rule_name:
            # Sensor-Name aus der aktuell bestaetigten Regel ermitteln:
            # bevorzugt das explizite Feld `temperaturfuehler` (14.12.2026),
            # sonst wie bisher die Textsuche (Rueckfall fuer Alt-Ergebnisse).
            _fuehler_text = str(
                getattr(gewinner, "temperaturfuehler", None) or ""
            ).strip().lower()
            if _fuehler_text in ("mitte", "mittig"):
                state.control.active_rule_sensor = "Mittig"
            elif _fuehler_text == "unten":
                state.control.active_rule_sensor = "Unten"
            elif _fuehler_text == "oben":
                state.control.active_rule_sensor = "Oben"
            elif "mitte" in gewinner.grund.lower():
                state.control.active_rule_sensor = "Mittig"
            elif "unten" in gewinner.grund.lower():
                state.control.active_rule_sensor = "Unten"
            elif "oben" in gewinner.grund.lower():
                state.control.active_rule_sensor = "Oben"

        # WICHTIG: effektive_config (mit den Modus-Offsets) verwenden, nicht
        # state.priority_config - sonst melden die Setpoints einen anderen
        # Sollwert, als die Regeln tatsaechlich ausgewertet haben.
        eps = _extract_einschaltpunkt(gewinner, effektive_config)
        ausp = _extract_ausschaltpunkt(gewinner, effektive_config)
        if gewinner.einschalten is True:
            state.control.aktueller_einschaltpunkt = eps
            state.control.aktueller_ausschaltpunkt = _begrenze_ohne_pv(
                gewinner, ausp, state, effektive_config
            )
        else:
            # Regel sagt AUS: korrekte Setpoints extrahieren, damit
            # handle_compressor_off() den Kompressor auch abschalten kann.
            ausp = _begrenze_ohne_pv(gewinner, ausp, state, effektive_config)
            # Einschaltpunkt hoch, damit kein Neueinschalten.
            state.control.aktueller_einschaltpunkt = max(eps, ausp)
            state.control.aktueller_ausschaltpunkt = ausp
    else:
        # Keine Regel will einschalten: dennoch die effektiven Modus- und
        # Solar-Ziele verwenden, damit ein laufender Zyklus nicht faelschlich
        # auf einen festen 42-°C-Wert begrenzt wird.
        eps, ausp = _setpoints_ohne_gewinner(state, effektive_config)
        state.control.aktueller_einschaltpunkt = eps
        state.control.aktueller_ausschaltpunkt = ausp

    # Komfort-Einschaltstatus (fuer Komfort-Regel)
    state.control.komfort_aktiv = any(
        e.name == "Komfort" and e.aktiv and e.einschalten is True
        for e in alle_ergebnisse
    )


def _schreibe_entscheidungslog(state, gewinner, soll_an_hardware, pv_leistung,
                              t_unten, wechsel_grund, netz_warmstart,
                              forecast_today_wh, gelernte_zielzeit, fc_ratio):
    """Entscheidungs-Historie (JSONL) fuer Webapp/KPIs schreiben (Abschnitt 15).

    Darf nie blockieren - Fehler werden geloggt, nicht verschluckt.
    """
    if entscheidungs_log is None:
        return
    try:
        # Alter der Solax-Daten (STALE-Kennzeichnung fuer Analysen, 3.5)
        stale_s = None
        _last_call = getattr(state.solar, "last_api_call", None)
        if _last_call is not None:
            try:
                stale_s = int(max(
                    (_now_for_state(state) - _last_call).total_seconds(), 0,
                ))
            except (TypeError, ValueError):
                stale_s = None
        # Kein Gewinner heisst: keine Regel fordert Heizbetrieb. Der Idle-Fall
        # wird zentral in entscheidungs_log.schreibe_eintrag erzeugt.
        entscheidungs_log.schreibe_eintrag(
            gewinner_name=gewinner.name if gewinner else None,
            gewinner_grund=gewinner.grund if gewinner else "",
            soll_einschalten=bool(soll_an_hardware),
            kompressor_laeuft=bool(state.control.kompressor_ein),
            feedin_watt=pv_leistung,
            batpower_watt=getattr(state.solar, "batpower", None),
            pv_acpower_watt=getattr(state.solar, "acpower", None),
            pv_erzeugung_watt=getattr(state.solar, "pv_erzeugung", None),
            hausverbrauch_watt=getattr(state.solar, "hausverbrauch", None),
            pv_ueberschuss_watt=getattr(state.solar, "pv_ueberschuss", None),
            soc=getattr(state.solar, "soc", None),
            t_unten=t_unten,
            t_oben=getattr(state.sensors, "t_oben", None),
            t_mitte=getattr(state.sensors, "t_mittig", None),
            t_verdampfer=getattr(state.sensors, "t_verd", None),
            setpoint_ein=getattr(state.control, "aktueller_einschaltpunkt", None),
            setpoint_aus=getattr(state.control, "aktueller_ausschaltpunkt", None),
            stale_s=stale_s,
            reason_code=getattr(gewinner, "reason_code", None) if gewinner else None,
            regel_empfehlung=(
                getattr(gewinner, "einschalten", None) if gewinner else None
            ),
            ts=_now_for_state(state),
            diagnostics={
                "reason_code": getattr(gewinner, "reason_code", None) if gewinner else None,
                "requested_rule": getattr(state.control, "requested_rule_name", None),
                "effective_rule": getattr(state.control, "effective_rule_name", None),
                "source_at_start": getattr(state.control, "source_at_start", None),
                "forecast_stale": bool(getattr(state, "forecast_stale", False)),
                "forecast_age_s": getattr(state, "forecast_age_s", None),
                "rate_confidence": getattr(state.control, "_rate_confidence", None),
                "forecast_today_wh_qm": forecast_today_wh,
                "learned_target_hour": gelernte_zielzeit,
                "fc_ratio": fc_ratio,
                "start_anticipation": getattr(state.control, "_last_start_anticipation", {}),
                "blocking_reason": getattr(state.control, "blocking_reason", None),
                "blocking_code": getattr(state.control, "blocking_code", None),
                "regelwechsel_grund": wechsel_grund,
                "schichtung_netz_warmstart": netz_warmstart,
                "ausschluss_grund": getattr(state.control, "ausschluss_grund", None),
                "sperrinfo": _sperrinfo_fuer_log(state),
                "soll_einschalten_bestaetigt": bool(
                    getattr(state.control, "_soll_einschalten_bestaetigt", False)
                ),
                "legionellen_aktiv": bool(getattr(state, "legionellen_aktiv", False)),
                "legionellen_unvollstaendig": bool(
                    getattr(state, "legionellen_unvollstaendig", False)
                ),
            },
        )
    except Exception as e:  # pragma: no cover
        # Das Log ist das einzige Diagnosewerkzeug fuer die Regelentscheidungen -
        # hier darf der Fehler nicht untergehen.
        logging.warning(f"Entscheidungslog-Fehler: {e}")


def _debounce_und_bestaetige(state, modus, gewinner, should_on):
    """Debounce + Mindesthaltezeit + Bestaetigung (Abschnitt 14).

    `soll_einschalten` wird erst an die Hardware uebergeben, wenn der
    Gewinner-Moduswechsel per Debounce bestaetigt ist. Solange ein neuer
    Gewinner nur "pending" ist, gilt die letzte bestaetigte Empfehlung
    (verhindert Hardware-Takten an Regel-Kanten).

    Rueckgabe: (soll_an_hardware, wechsel_grund).
    """
    prev_modus = getattr(state.control, "previous_modus", None)
    # Ursache, falls ein Wechsel zurueckgehalten wird (Debounce/Mindestthaltezeit).
    wechsel_grund = None

    if gewinner is not None and modus != prev_modus:
        if _gewinner_debounce(state, modus):
            ist_bestaetigt = True
        else:
            ist_bestaetigt = False
            wechsel_grund = "Gewinnerwechsel noch nicht bestaetigt (Debounce)"
    else:
        # Kein Wechsel / keine Regel aktiv: sofort uebernehmen und einen
        # ggf. pendelnden Pending-Zustand aufloesen.
        ist_bestaetigt = True
        try:
            state.control._pending_modus = None
        except (AttributeError, TypeError):
            # Mock-/Alt-States ohne control-Attribut: defensiv ignorieren.
            pass

    # Mindesthaltezeit (D(c)): ein bestaetigter Wechsel wird zusaetzlich
    # verzoegert, solange der zuletzt bestaetigte Gewinner noch nicht
    # GEWINNER_MINDESTHALTE_MIN steht (Log 03.09.2026: Notfallschutz 40x/30min).
    if ist_bestaetigt and _gewinner_haltezeit_blockiert(state, modus):
        ist_bestaetigt = False
        wechsel_grund = (
            f"Mindesthaltezeit des Gewinners aktiv "
            f"({GEWINNER_MINDESTHALTE_MIN:.0f} min)"
        )

    if ist_bestaetigt:
        state.control.previous_modus = modus
        # effective_rule_name/active_rule_name bleiben hier unveraendert; erst
        # handle_compressor_on bestaetigt sie nach erfolgreichem Hardware-Start.
        state.control._soll_einschalten_bestaetigt = bool(should_on)
        if modus != prev_modus:
            # Startzeitpunkt der Haltezeit erst nach der Haltezeit-Pruefung.
            state.control._gewinner_bestaetigt_seit = _now_for_state(state)
            logging.info(
                f"Wechsel zu Regel: {modus} ({'EIN' if should_on else 'AUS'})"
            )
            _track_wechsel(state, modus)  # Taktschutz (Punkt D)
        soll_an_hardware = bool(should_on)
    else:
        # Wechsel noch nicht bestaetigt: letzte bestaetigte Empfehlung behalten.
        soll_an_hardware = bool(
            getattr(state.control, "_soll_einschalten_bestaetigt", False)
        )
    return soll_an_hardware, wechsel_grund


async def determine_mode_and_setpoints(state, t_unten, t_mittig, learning_engine=None):
    """
    Bestimmt den Betriebsmodus basierend auf den Prioritaeten-Regeln.

    Statt fester Modus-Logik wird die Prioritaeten-Engine befragt.
    """
    # === 1. Eingaben (Sensoren, PV-Leistung) ===
    temp_dict = {
        "oben": state.sensors.t_oben,
        "unten": t_unten,
        "mittig": t_mittig,
        "verd": state.sensors.t_verd,
    }

    pv_leistung = state.solar.feedinpower if state.solar.feedinpower else 0.0

    # === 2. Effektive Config + Forecast-Daten ===
    # --- Modus-Offsets ---
    # Wir arbeiten mit einer Kopie der Config, um die original-Config nicht zu
    # aendern. Die Offset-Logik ist in `_baue_effektive_config` ausgelagert.
    effektive_config = _baue_effektive_config(state)

    # Forecast-Daten aus State holen
    forecast_stale = _forecast_daten_veraltet(state)
    if forecast_stale:
        _set_stale_forecast(state)
        # Nach der Invalidierung bleiben die PV-/Batterie-Livewerte nutzbar;
        # nur die Prognose ist nicht mehr vertrauenswürdig.
    else:
        state.forecast_stale = False
    # Forecast + AdaptivePV brauchen die MORGEN-Prognose (Vorheizen/Sparen)
    forecast_wh_qm = getattr(state.solar, "forecast_tomorrow", None)
    forecast_wh_qm = normalize_forecast_wh_qm(forecast_wh_qm)
    # CalcStart braucht die HEUTE-Prognose (PV-Erwartung zum Warten/Heizen)
    forecast_today_wh = getattr(state.solar, "forecast_today", None)
    forecast_today_wh = normalize_forecast_wh_qm(forecast_today_wh)
    # PV-Arrayflaeche: EINE Quelle der Wahrheit fuer alle Umrechnungen
    # (Stundensprognose Wh/m2 -> W und die Forecast-Kalibrierung der
    # Lernengine). Bewusst VOR dem hourly-Block gelesen, damit die Flaeche
    # auch dann verfuegbar ist, wenn keine Stundensprognose vorliegt.
    try:
        pv_flaeche = float(getattr(
            effektive_config.wp, "pv_array_size_qm", DEFAULT_PV_ARRAY_SIZE_QM))
    except (TypeError, ValueError):
        pv_flaeche = DEFAULT_PV_ARRAY_SIZE_QM
    if not (pv_flaeche > 0):
        pv_flaeche = DEFAULT_PV_ARRAY_SIZE_QM
    # Stundenscharfe Forecast-Daten in Watt (W/m² -> W)
    hourly_forecast_watt = None
    hourly_mw2 = getattr(state.solar, "forecast_hourly_wm2", None)
    if hourly_mw2 is not None:
        hourly_forecast_watt = {h: w * pv_flaeche for h, w in hourly_mw2.items()}

    planned_date = getattr(state, "legionellen_planned_date", None)
    planned_tag = getattr(state, "legionellen_planned_tag", None)
    if not isinstance(planned_date, date):
        planned_date = None
    now_local = _now_for_state(state)
    if planned_date is not None and planned_date < now_local.date():
        _invalidate_legionellen_plan(state, "Geplanter Legionellen-Termin ist verstrichen")
        planned_date = None

    # === 3. Gelernte Werte (Raten, Zapfung, Prognose-Kalibrierung) ===
    # Learning Engine aktualisieren (Heizzyklen + Zapfprofil + Solar-Tracking)
    # Die Abfrage ist in `_hole_gelernte_werte` ausgelagert.
    #
    # Sensor-Notbetrieb (siehe notbetrieb.py): Im Notbetrieb wird die
    # Lernengine NICHT mit unvollstaendigen Daten gefuettert (kein falsches
    # Lernen aus einem defekten Fuehler) - die gelernten Werte bleiben
    # eingefroren, bis alle Fuehler wieder gueltig sind.
    _sensor_notbetrieb = notbetrieb.sensor_notbetrieb_aktiv(state)
    if _sensor_notbetrieb:
        gelernte_rate_unten = gelernte_rate_gesamt = None
        gelernte_zielzeit = gelerntes_abendfenster = None
        gelernte_mittag_zielzeit = None
        gelernte_zapfmenge_l = 0.0
        zapf_vorhaltung_k = 0.0
        fc_ratio = 1.0
        surplus_profil = None
        recent_usage_events = []
        start_korrektur_mittag = start_korrektur_abend = 0.0
        speicher_leistung_faktor = 1.0
        boiler_max_fuehler = "unten"
    else:
        (
            gelernte_rate_unten,
            gelernte_rate_gesamt,
            gelernte_zielzeit,
            gelerntes_abendfenster,
            gelernte_zapfmenge_l,
            zapf_vorhaltung_k,
            fc_ratio,
            surplus_profil,
            recent_usage_events,
            start_korrektur_mittag,
            start_korrektur_abend,
            speicher_leistung_faktor,
            boiler_max_fuehler,
            gelernte_mittag_zielzeit,
        ) = _hole_gelernte_werte(
            state, learning_engine, temp_dict, effektive_config, pv_leistung,
            forecast_today_wh, hourly_forecast_watt, pv_flaeche, now_local,
            planned_date,
        )
    # ENDE LERNWERTE-AUSLAGERUNG


    # === 4. Konfigurations-Guard (CalcStart vs. Nachtsperre) ===
    _pruefe_calcstart_nachtsperre(state, gelernte_zielzeit)

    # === 5. PV-Fenster + Quellen-Gate ===
    # PV-Fenster (Nutzerfrage 18.10.2026): "Sollte nicht nach dem
    # Sonnenuntergang geregelt werden, sondern nach dem PV-Forecast?" - Ja,
    # und die stuendliche Prognose liegt hier bereits vor. Darin steckt der
    # Sonnenuntergang automatisch, zusaetzlich die Bewoelkung. Das Fenster
    # steuert zwei Dinge: (a) die Journal-Messzeile/Zaehler und (b) das
    # Quellen-Gate - ausserhalb zaehlt die PV-Momentanmessung nicht mehr,
    # dort traegt nur die Batterie (Befund 18.10.2026: 93-100 % der Laeufe
    # nach Sonnenuntergang kamen aus dem Netz).
    # Die Berechnung ist in `_berechne_pv_fenster` ausgelagert.
    (
        pv_fenster_stunde,
        pv_fenster_aktiv,
        pv_quelle_erlaubt,
        pv_fenster_reserve_h,
    ) = _berechne_pv_fenster(
        state, effektive_config, learning_engine, surplus_profil,
        fc_ratio, now_local, hourly_forecast_watt,
    )
    # ENDE PV-FENSTER-AUSLAGERUNG

    # === 6. Regelbewertung (Engine befragen) ===
    gewinner, alle_ergebnisse = bewerte_alle_regeln(
        config=effektive_config,
        temp_dict=temp_dict,
        pv_leistung=pv_leistung,
        kompressor_ein=state.control.kompressor_ein,
        now=_now_for_state(state),
        forecast_wh_qm=forecast_wh_qm,
        forecast_today_wh_qm=forecast_today_wh,
        soc=getattr(state.solar, "soc", None),
        battery_power=getattr(state.solar, "batpower", None),
        pv_acpower=getattr(state.solar, "acpower", None),
        # Die Quellenpruefung richtet sich nach der ERZEUGUNG (DC-Seite),
        # nicht nach dem Wechselstromausgang. Nachts betraegt der 250 W,
        # waehrend die Sonne 0 liefert.
        pv_erzeugung_watt=getattr(state.solar, "pv_erzeugung", None),
        learned_evening_window=gelerntes_abendfenster,
        learned_morning_window=_gelerntes_morgenfenster_mit_bonus(
            state, learning_engine, now_local.weekday()
        ),
        solar_stale=_solar_daten_veraltet(state),
        learned_heating_rate_unten=gelernte_rate_unten,
        learned_heating_rate_gesamt=gelernte_rate_gesamt,
        pv_fenster_stunde=pv_fenster_stunde,
        pv_fenster_aktiv=pv_fenster_aktiv,
        # Die echte Fensterlage (nicht der Master-Schalter): nur wenn wir
        # gerade IN einem PV-Fenster sind, darf die PV-Messung als Quelle
        # zaehlen. Ausserhalb zaehlt nur die Batterie.
        pv_quelle_erlaubt=pv_quelle_erlaubt,
        pv_fenster_reserve_h=pv_fenster_reserve_h,
        # Nutzerwunsch 10.11.2026: PV_Ueberschuss laeuft nur eigene Zyklen
        # weiter (Modus-Anzeige + kein Uebernehmen fremder Netz-Laeufe).
        lauf_start_regel=getattr(state.control, "_lauf_start_regel", None),
        # BUGFIX (22.10.2026): Stundenprognose fuer den Rest-Ertrag-Check
        # im PV-Warten. Ohne sie wartet die Regel auch dann noch auf die
        # Sonne, wenn der Rest-Tagesertrag den Bedarf nicht mehr deckt.
        forecast_hourly_wh=hourly_forecast_watt,
        learned_target_hour=gelernte_zielzeit,
        # Mittags-Zapfzeit (12.12.2026): eigener Kanal fuer CalcStart-Mittag.
        learned_mittag_target_hour=gelernte_mittag_zielzeit,
        # BUGFIX (22.10.2026): Zapfungs-Vorhaltung (aus der gelernten
        # Zapfungsmenge) - haelt "unten" nach der Zapfung warm.
        zapf_vorhaltung_k=zapf_vorhaltung_k,
        zapfmenge_l=gelernte_zapfmenge_l,
        start_korrektur_mittag=start_korrektur_mittag,
        start_korrektur_abend=start_korrektur_abend,
        speicher_leistung_faktor=speicher_leistung_faktor,
        boiler_max_fuehler=boiler_max_fuehler,
        fc_ratio=fc_ratio,
        surplus_profile=surplus_profil,
        recent_usage_events=recent_usage_events,
        urlaubsmodus_aktiv=bool(state.urlaubsmodus_aktiv),
        legionellen_aktiv=bool(state.legionellen_aktiv),
        legionellen_last_done=state.legionellen_last_done,
        legionellen_started_at=state.legionellen_started_at,
        legionellen_unvollstaendig=bool(
            getattr(state, "legionellen_unvollstaendig", False)
        ),
        legionellen_target_reached_at=getattr(state, "legionellen_target_reached_at", None),
        legionellen_planned_tag=(
            planned_tag if isinstance(planned_tag, int) and 0 <= planned_tag <= 6 else None
        ),
        legionellen_planned_date=planned_date,
        notfall_aktiv=bool(getattr(state.control, "notfall_aktiv", False)),
        sensor_notbetrieb=_sensor_notbetrieb,
        # Fix A (B9): Startzeitpunkt des laufenden Zyklus fuer die
        # Nacht-Mindestdauer des Notfallschutz-Cutoffs. Defensiv:
        # Minimal-States (Tests) haben kein `stats`.
        lauf_startzeit=getattr(getattr(state, "stats", None),
                               "last_compressor_on_time", None),
        # Boiler-Modell (12.12.2026): Volumen/Nutztemp aus der Config
        # statt hart 300 l / 40 C in der Etappen-Simulation.
        boiler_volumen_l=float(
            getattr(getattr(effektive_config, "boiler_modell", None),
                    "volumen_l", 0.0) or 0.0) or None,
        boiler_nutztemp_c=float(
            getattr(getattr(effektive_config, "boiler_modell", None),
                    "nutztemp_c", 0.0) or 0.0) or None,
    )

    # === 7. Bewertung loggen (kompakt, nur bei Aenderung) ===
    _logge_bewertung(state, alle_ergebnisse)

    # === 8. Gewinner + Setpoints in State schreiben ===
    _schreibe_setpoints(state, gewinner, alle_ergebnisse, effektive_config)

    # === 9. Notfall-Lauf (Prio 110) nachziehen ===
    _ziehe_notfall_nach(state, alle_ergebnisse, effektive_config)

    # Alle Ergebnisse im State speichern fuer API/HTML-Anzeige
    state.control.alle_ergebnisse = alle_ergebnisse

    # === 10. Schichtungs-Beobachtung + Soll-EIN + PV-Weiterlauf ===
    # V7-Beobachtung: laeuft ein Schichtungs-Warmstart ohne PV/Batterie-Quelle?
    # Nur zaehlen/melden - das Verhalten bleibt unveraendert.
    netz_warmstart = _beobachte_schichtung_netz(state, gewinner)

    # Ergebnis aufbereiten
    should_on = gewinner is not None and gewinner.einschalten is True

    # PV-Weiterlauf-Band (Empfehlung 3.2): Kurze Wolken/PV-Einbrueche beenden
    # einen laufenden PV-Zyklus nicht sofort (verhindert 10-Minuten-Takte).
    should_on = _pv_weiterlauf_block(state, gewinner, should_on)

    # === 11. Regelfuehler + Heiz-/Startplan (15 min) ===
    # Der Regelfuehler kommt aus dem expliziten Feld
    # `RegelErgebnis.temperaturfuehler` (14.12.2026; jede Regel setzt ihren
    # Sensor selbst). Frueher wurde er per Textsuche aus `grund`/`name`
    # geraten ("unten" zuerst) - ein Regeltext, der "unten" beilaeufig nennt,
    # waehlte dann den falschen Fuehler. Die Textsuche bleibt als Rueckfall
    # fuer Fremd-/Alt-Ergebnisse ohne das Feld.
    regelfuehler = _regelfuehler_fuer(
        gewinner, state.sensors.t_oben, t_mittig, t_unten
    )

    # Heiz-/Startplan alle 15 min (Nutzerwunsch 28.09.2026). Laeuft der
    # Kompressor, wird die Zeit bis zur Solltemperatur geschaetzt; steht er,
    # der berechnete naechste Start. Bewusst hier: erst jetzt sind
    # Regelfuehler, Zielgrenze und Heizrate bekannt.
    try:
        # Beschriftung des Regelfuehlers (Review 14.12.2026): "mitte" fehlte
        # in der Zuordnung - die Heizplan-Zeile zeigte fuer eine Regel auf
        # "mitte" (z. B. CalcStart-Mittag) den Text "unten". Das explizite
        # Feld des Gewinners hat Vorrang vor dem gespeicherten Spiegel.
        _sensor_roh = str(
            getattr(gewinner, "temperaturfuehler", None)
            or getattr(state.control, "active_rule_sensor", "") or ""
        ).strip().lower()
        sensor_txt = {
            "unten": "unten", "mitte": "mitte", "mittig": "mittig", "oben": "oben",
        }.get(_sensor_roh, "unten")
        ziel_c = None
        if gewinner is not None:
            ziel_c = _extract_ausschaltpunkt(gewinner, effektive_config)
        if ziel_c is None:
            # Kein Gewinner: denselben effektiven Zielwert wie bei den
            # gesetzten Setpoints verwenden (CalcStart-/Modus-Offsets inkl.).
            _, ziel_c = _setpoints_ohne_gewinner(state, effektive_config)
        if regelfuehler is None or regelfuehler is t_unten:
            rate = gelernte_rate_unten or _rate_fuer_entscheidung(state, regelfuehler)
        else:
            rate = gelernte_rate_gesamt or _rate_fuer_entscheidung(state, regelfuehler)
        _logge_heizplan(
            state, gewinner, alle_ergebnisse, regelfuehler, sensor_txt,
            ziel_c, rate, _now_for_state(state),
        )
    except Exception:
        # Diagnosemeldung darf die Regelung nie beeinflussen.
        logging.debug("Heizplan-Log nicht moeglich", exc_info=True)

    # === 12. Schichtungsdeckel spiegeln + Solarueberschuss ===
    # Schichtungs-Warmstart: Der Gewinner (Abweichung) kann eine dynamische
    # Obergrenze fuer die obere Schicht mitgeben (nach Legionellenmodus etc.).
    # Sie wird an state.control gespiegelt, damit handle_compressor_off() den
    # Lauf stoppen kann, sobald oben die Grenze erreicht - ohne dass die WP
    # dauerhaft blockiert wird. Eine bestehende Grenze bleibt erhalten, solange
    # der Kompressor laeuft (auch bei anderen Gewinnern wie PV/Batterie).
    try:
        if gewinner is not None and gewinner.regel_dict:
            _spiegele_schichtungsdeckel(
                state.control, gewinner.regel_dict, state.sensors.t_oben
            )
    except Exception:
        # Bei MagicMock/Fehlern defensiv zuruecksetzen
        state.control.schichtung_oben_max = None
        state.control.schichtung_oben_start = None

    # Solarueberschuss aktiv wenn PV-Leistung >= niedrigste Schwelle aller PV-Regeln
    if state.priority_config.pv_regeln:
        min_pv_schwelle = min(
            r.pv_schwelle_watt for r in state.priority_config.pv_regeln
        )
        solar_ueberschuss_aktiv = pv_leistung >= min_pv_schwelle
    else:
        solar_ueberschuss_aktiv = False

    # === 13. Ergebnis-Objekt bauen ===
    res = _baue_ergebnis_objekt(
        state, gewinner, alle_ergebnisse, regelfuehler,
        solar_ueberschuss_aktiv, should_on,
    )

    # === 14. Debounce + Mindesthaltezeit + Bestaetigung ===
    soll_an_hardware, wechsel_grund = _debounce_und_bestaetige(
        state, res["modus"], gewinner, should_on
    )
    res["soll_einschalten"] = soll_an_hardware

    # === 15. Entscheidungslog (JSONL) ===
    _schreibe_entscheidungslog(
        state, gewinner, soll_an_hardware, pv_leistung, t_unten,
        wechsel_grund, netz_warmstart, forecast_today_wh,
        gelernte_zielzeit, fc_ratio,
    )

    # === 16. Rueckgabe ===
    return res


# Die Setpoint-/Sollwert-Helfer liegen in `pcl_setpoints.py` (Router-Split).
# Re-Export am Ende, damit die bare-Namen-Aufrufe in determine_mode_and_setpoints
# unveraendert bleiben.


# Die Takt-/Debounce-/Haltezeit-Helfer liegen in `pcl_takt.py` (Router-Split).
# Re-Export am Ende, damit die bare-Namen-Aufrufe unveraendert bleiben.



# Die Legionellen-/Boiler-Maximum-Helfer liegen in `pcl_legionellen.py`
# (Router-Split). Re-Export am Ende dieser Datei, damit die bare-Namen-Aufrufe
# in determine_mode_and_setpoints/handle_compressor_* unveraendert bleiben.

# Die Sicherheits-/Mindestlaufzeit-Helfer liegen in `pcl_sicherheit.py`
# (Router-Split). Re-Export am Ende, damit bare-Namen-Aufrufe unveraendert bleiben.

async def _pruefe_boiler_max_off(state, session, set_kompressor_status_func, *,
                                 t_oben, min_laufzeit, regelfuehler,
                                 ausschaltpunkt, regel_name):
    """Hartes Boiler-Maximum am Bezugsfuehler (handle_compressor_off).

    Bricht die Mindestlaufzeit - Schutz geht vor Taktschutz. Ohne diesen Bruch
    heizt der Kompressor nach Erreichen des Limits weiter und treibt v.a. die
    obere Schicht unnoetig weiter hoch.

    Rueckgabe: True = abgeschaltet, False = kritischer Fehler,
    None = nicht ausgeloest (naechster Zweig).
    """
    t_max, limit, wiederein, fuehler = _boiler_max_info(state)
    if t_max is None or t_max < limit:
        return None
    # Fakten VOR dem Abschalten sichern: danach ist last_compressor_on_time
    # nicht mehr auswertbar.
    lauf_regel = getattr(state.control, "_lauf_start_regel", None)
    minz = _effektive_mindestlaufzeit(state, min_laufzeit, lauf_regel).total_seconds() / 60.0
    laufzeit_min = 0.0
    if getattr(state.stats, "last_compressor_on_time", None) is not None:
        laufzeit_min = safe_timedelta(
            _now_for_state(state),
            state.stats.last_compressor_on_time,
            state.local_tz,
        ).total_seconds() / 60.0
    laufzeit_gebrochen = laufzeit_min < minz

    # Stand die Gewinner-Regel ohnehin schon auf AUS? Dann endet der Zyklus
    # planmaessig und die Boiler-Max-Sperre bestaetigt nur dieselbe
    # Entscheidung - kein Eingriff, kein Alarm.
    regel_am_ausschaltpunkt = (
        regelfuehler is not None
        and ausschaltpunkt is not None
        and regelfuehler >= ausschaltpunkt
    )

    if await set_kompressor_status_func(
        state, False, force=True, t_boiler_oben=t_oben,
        end_grund="boiler_max",
    ):
        state.control.boiler_max_blockiert = wiederein
        if regel_am_ausschaltpunkt:
            state.control.blocking_reason = (
                f"Boiler-Maximum erreicht, Zyklus planmaessig beendet "
                f"({fuehler} {t_max:.1f}C)"
            )
        else:
            state.control.blocking_reason = (
                f"Boiler-Maximum ({fuehler} {t_max:.1f}C >= {limit:.1f}C)"
            )
        if laufzeit_gebrochen:
            laufzeit_text = (
                f"Mindestlaufzeit gebrochen ({laufzeit_min:.0f}min "
                f"< {minz:.0f}min)"
            )
        else:
            laufzeit_text = (
                f"Laufzeit {laufzeit_min:.0f}min >= Mindestlaufzeit "
                f"{minz:.0f}min"
            )
        nachricht = (
            f"BOILERMAX AUS (cycle={_zyklus_id(state)}) - "
            f"{fuehler} {t_max:.1f}C >= {limit:.1f}C - "
            f"{laufzeit_text}, Freigabe erst <= {wiederein:.1f}C "
            f"reason=boiler_max "
            f"[{_boiler_max_kontext(state, lauf_regel=lauf_regel, gewinner_regel=regel_name)}]"
        )
        # Nur der echte Eingriff gegen den Regelwillen ist ein Warnfall; der
        # planmaessige Abschluss gehoert auf INFO.
        if regel_am_ausschaltpunkt:
            logging.info(nachricht)
        else:
            logging.warning(nachricht)
        return True
    await handle_critical_compressor_error(session, state, "bei Boiler-Maximum")
    return False


def _pruefe_boiler_max_naehe(state, start_gewuenscht):
    """Boiler-Max-Kuehlphase + Ein-Sperre in Limitnaehe (handle_compressor_on).

    Rueckgabe: True = Start gesperrt (Aufrufer sollte `return False`),
    False = frei.
    """
    # Kuehlphase: nur nach einem tatsaechlichen Limit-Abschalten aktiv
    # (Flag boiler_max_blockiert). Der normale EIN-Bereich unterhalb des
    # Limits bleibt unangetastet - bewusst KEINE pauschale Hysterese.
    schwelle = getattr(state.control, "boiler_max_blockiert", None)
    if schwelle is not None:
        t_max, _limit, _wiederein, fuehler = _boiler_max_info(state)
        if t_max is not None and t_max > schwelle:
            state.control.blocking_reason = (
                f"Boiler-Maximum-Kuehlphase ({fuehler} {t_max:.1f}C, "
                f"Einschalten erst <= {schwelle:.1f}C)"
            )
            return True
        state.control.boiler_max_blockiert = None  # abgekuehlt -> freigegeben

    # Ein-Sperre in Limitnaehe (Default 2K): Reicht der Bezugsfuehler dicht an
    # das Maximum heran, erreicht ein Start das harte Limit noch innerhalb der
    # Mindestlaufzeit - die Folge waere ein Kurzlauf. Greift dauerhaft im
    # Naehbereich und hebt sich automatisch auf, sobald wieder Luft besteht.
    _sicher_cfg = _sic(state)
    ein_abstand = float(
        getattr(_sicher_cfg, "boiler_max_ein_abstand_k", BOILER_MAX_EIN_ABSTAND_K)
    )
    t_nahe, nahe_limit, _kuehl_schwelle, fuehler_nahe = _boiler_max_info(state)
    t_mittig = getattr(getattr(state, "sensors", None), "t_mittig", None)
    max_modus = getattr(_sicher_cfg, "boiler_max_fuehler", None) == "max"
    mittig_close = (
        t_mittig is not None and t_mittig >= nahe_limit - ein_abstand
        if t_mittig is not None else False
    )
    ref_close = t_nahe is not None and t_nahe >= nahe_limit - ein_abstand
    if ref_close and (mittig_close or max_modus):
        # Im `max`-Modus zaehlt der heisseste Fuehler: Die 2-Zonen-Ausnahme
        # ("unten nahe am Limit, aber mittig noch kalt -> starten") waere dort
        # genau verkehrt. Ohne `max` gilt die alte Zonenlogik unveraendert.
        # `t_mittig` wird defensiv formatiert (None -> 'n/a'), damit ein
        # f-string mit 'None:.1f' die Regelschleife nicht abwuergt.
        _mittig_txt = "n/a" if t_mittig is None else f"{t_mittig:.1f}C"
        _merke_start_sperre(
            state,
            (
                f"Boiler-Max-Naehe ({fuehler_nahe} {t_nahe:.1f}C, "
                f"mittig {_mittig_txt}, "
                f"Einschalten erst < {nahe_limit - ein_abstand:.1f}C)"
            ),
            start_gewuenscht,
        )
        return True
    # 2-Zonen-Faelle (unten nahe/mittig kalt bzw. mittig nahe/unten kalt):
    # nicht blockieren -> frei.
    return False


def _pruefe_start_antizipation(state, *, regelfuehler, ausschaltpunkt,
                               min_laufzeit, regel_name, start_gewuenscht):
    """Start-Antizipation (Empfehlung 3.1) - handle_compressor_on.

    Nur einschalten, wenn der freie Hub bis zum Ausschaltpunkt reicht, um die
    Mindestlaufzeit inkl. Reserve zu fuellen. Sonst entsteht ein Kurzlauf, der
    die Obergrenze erreicht und in den erzwungenen Laufzeit-Bruch/Kuehlphase
    laeuft.

    Rueckgabe: True = Start gesperrt (Aufrufer sollte `return False`),
    False = frei.
    """
    _sic_cfg = _sic(state)
    # Ausnahme fuer die Mindest-Temperatur-Garantien (Nutzerentscheidung
    # 20.10.2026: "der Abendkomfort geht vor"). Die Antizipation verlangt bei
    # ~4,3 K/h und 1,0 K freiem Hub 15 min, die Mindestlaufzeit der Garantie
    # ist aber 60 min - der Start wuerde immer blockiert. Die Ausnahme gilt
    # NUR fuer die Garantie-Regeln; die PV-Regeln bleiben geschuetzt.
    _ausnahme = getattr(_sic_cfg, "start_vorhersage_ausnahme_regeln", None)
    _regel_fuer_ausnahme = regel_name or getattr(
        state.control, "active_rule_name", None)
    _von_ausnahme_betroffen = bool(
        _ausnahme and _regel_fuer_ausnahme in _ausnahme
    )
    if not (
        getattr(_sic_cfg, "start_vorhersage_aktiv", True)
        and not _von_ausnahme_betroffen
        and isinstance(regelfuehler, (int, float))
        and min_laufzeit is not None
    ):
        return False

    rate_var = _rate_fuer_entscheidung(state, float(regelfuehler))
    _ausschalt = float(ausschaltpunkt or 0.0)
    hub_k = _ausschalt - float(regelfuehler)
    if hub_k <= 0:
        return False
    erwartet_min = hub_k / max(rate_var, 1.0) * 60.0
    puffer_min = float(getattr(_sic_cfg, "start_vorhersage_puffer_min", 1.0))
    low_conf = float(getattr(_sic_cfg, "start_vorhersage_niedrig_confidence", 0.4))
    high_conf = float(getattr(_sic_cfg, "start_vorhersage_hoch_confidence", 0.7))
    rate_confidence = float(getattr(state.control, "_rate_confidence", 0.1))
    if rate_confidence < low_conf:
        confidence_category = "niedrig"
        extra_puffer = float(
            getattr(_sic_cfg, "start_vorhersage_niedrig_zusatzpuffer_min", 2.0)
        )
    elif rate_confidence < high_conf:
        confidence_category = "mittel"
        extra_puffer = 0.0
    else:
        confidence_category = "hoch"
        extra_puffer = 0.0
    effective_puffer_min = puffer_min + extra_puffer
    minz = _effektive_mindestlaufzeit(
        state, min_laufzeit,
        # BEFUND 04.10.2026: hier stand `active_rule_name` (None im Aus-Zustand).
        # Folge: JEDER PV-Lauf wurde gegen die volle Mindestlaufzeit (60 min)
        # geprueft statt gegen `pv_min_laufzeit_minuten` (10).
        regel_name or getattr(state.control, "active_rule_name", None)
    )
    minz_min = float(minz.total_seconds() / 60.0)
    # Fuer die Start-ERLAUBNIS muss ein Start einen laengeren Hub
    # rechtfertigen (Befund Oktober 2026: 9-14-Minuten-Starts am Boiler-Max).
    mindest_min = float(
        getattr(_sic_cfg, "start_vorhersage_mindestlaufzeit_min", 0.0) or 0.0
    )
    minz_min = max(minz_min, mindest_min)
    state.control._last_start_anticipation = {
        "blocked": erwartet_min + effective_puffer_min < minz_min,
        "hub_k": round(hub_k, 2),
        "rate_c_h": round(rate_var, 2),
        "rate_confidence": round(rate_confidence, 2),
        "confidence_category": confidence_category,
        "expected_min": round(erwartet_min, 1),
        "effective_min": round(minz_min, 1),
        "buffer_min": round(puffer_min, 1),
        "extra_buffer_min": round(extra_puffer, 1),
        "effective_buffer_min": round(effective_puffer_min, 1),
    }
    if erwartet_min + effective_puffer_min < minz_min:
        grund = (
            f"Start-Antizipation: hub zur Obergrenze nur {hub_k:.1f}K "
            f"(Rate {rate_var:.0f}C/h, Confidence {rate_confidence:.0%} -> "
            f"{erwartet_min:.0f}min < {minz_min:.0f}min Mindestlaufzeit + "
            f"{effective_puffer_min:.0f}min Reserve, Konfidenz {confidence_category})"
        )
        _merke_start_sperre(state, grund, start_gewuenscht)
        if start_gewuenscht and check_log_throttle(
            state, "log_start_vorhersage_block", 10
        ):
            logging.info(
                f"Start blockiert reason=start_vorhersage "
                f"(cycle={_zyklus_id(state)}): {grund}"
            )
        return True
    return False


async def handle_compressor_off(
    state,
    session,
    regelfuehler,
    ausschaltpunkt,
    min_laufzeit,
    t_oben,
    set_kompressor_status_func: Callable,
    regel_name=None,
):
    """Prueft Abschaltbedingungen und schaltet aus.

    regel_name: Name der Gewinner-Regel, die explizit AUS entschieden hat.
    None heisst: gar keine Regel aktiv (z.B. wegen Nachtsperre). Dient der
    sauberen Trennung in Log und Blocking-Reason - frueher lief beides unter
    "Keine Regel aktiv" und verschleierte die eigentliche Entscheidung."""
    if not state.control.kompressor_ein:
        return False

    # Absolute Sicherheitsgrenze (dynamisch: waehrend einer Legionellenfahrt
    # auf legionellen_max_temp_c angehoben)
    ueberhitz = _effektive_ueberhitzung_schwelle(state)
    if t_oben is not None and t_oben >= ueberhitz:
        if await set_kompressor_status_func(
            state, False, force=True, t_boiler_oben=t_oben,
            end_grund="ueberhitzungsschutz",
        ):
            state.control.blocking_reason = f"Ueberhitzungsschutz ({t_oben:.1f}C >= {ueberhitz:.1f}C)"
            logging.warning(f"SICHERHEIT AUS: Ueberhitzung ({t_oben:.1f}C)")
            return True
        await handle_critical_compressor_error(session, state, "bei Ueberhitzung")
        return False

    # Hartes Boiler-Maximum am Bezugsfuehler (Standard: unten).
    _bm = await _pruefe_boiler_max_off(
        state, session, set_kompressor_status_func,
        t_oben=t_oben, min_laufzeit=min_laufzeit,
        regelfuehler=regelfuehler, ausschaltpunkt=ausschaltpunkt,
        regel_name=regel_name,
    )
    if _bm is not None:
        return _bm

    # AUS-Vorhersage (Empfehlung 3.1): Verhindert, dass die Mindestlaufzeit
    # den Kompressor ueber die Obergrenze treibt. Falls der Fuehler mit der
    # aktuellen Rate bis zum Laufzeit-Ende die Obergrenze erreicht, wird VOR
    # der 48.0-C-Grenze abgeschaltet - statt den Bruch bei 49C zu erleben.
    _sic_cfg = _sic(state)
    # t_max (Bezugsfuehler) hier selbst bestimmen - der frühere Boiler-Max-Block
    # lieferte es als Nebenprodukt, ist aber nun in `_pruefe_boiler_max_off`
    # ausgelagert.
    t_max, limit, _wiederein, fuehler = _boiler_max_info(state)
    if (
        _sic_cfg is not None
        and getattr(_sic_cfg, "overshoot_vorhersage_aktiv", True)
        and t_max is not None
        and state.stats.last_compressor_on_time is not None
        # Nur relevant, wenn die Regel den Abschaltpunkt erreicht hat und die
        # Mindestlaufzeit den Nachlauf erzwungen wuerde (48 -> 49C).
        and regelfuehler is not None
        and regelfuehler >= ausschaltpunkt
    ):
        lauf_regel = getattr(state.control, "_lauf_start_regel", None)
        minz = _effektive_mindestlaufzeit(state, min_laufzeit, lauf_regel)
        rate_var = _rate_fuer_entscheidung(state, float(t_max))
        rate_schwelle = float(getattr(_sic_cfg, "overshoot_rate_schwelle_c_h", 12.0))
        reserve_k = float(getattr(_sic_cfg, "overshoot_reserve_k", 0.8))
        elapsed_var = safe_timedelta(
            _now_for_state(state),
            state.stats.last_compressor_on_time,
            state.local_tz,
        )
        rest_min = max((minz - elapsed_var).total_seconds(), 0) / 60.0
        if rate_var >= rate_schwelle and rest_min > 0:
            t_prognose = t_max + rate_var * (rest_min / 60.0)
            if t_prognose >= limit - reserve_k:
                if await set_kompressor_status_func(
                    state, False, force=True, t_boiler_oben=t_oben,
                    end_grund="overshoot_vorhersage",
                ):
                    # BEFUND 18.10.2026: Der Zweig feuert konstruktiv nur, wenn
                    # die Regel ihren Ausschaltpunkt erreicht hat - der Lauf hat
                    # sein Ziel also erfuellt, die Mindestlaufzeit haette ihn
                    # nur weitergeheizt. Liegt die Prognose nur knapp ueber dem
                    # Limit, ist das ein planmaessiges Ende (INFO, kein
                    # Telegram-Alarm wie beim echten Eingriff): Im Log stand
                    # "unten 48.0C + 46min x 35C/h -> 74.9C (Limit 65.0C)",
                    # real blieb der Speicher bei 48,8 C stehen.
                    zusatz_k = float(
                        getattr(_sic_cfg, "overshoot_warn_zusatz_k", 2.0) or 0.0
                    )
                    ueberschreitung_k = t_prognose - limit
                    if ueberschreitung_k < zusatz_k:
                        state.control.blocking_reason = (
                            f"Overshoot-Vorhersage planmaessig ({fuehler} "
                            f"{t_max:.1f}C + {rest_min:.0f}min x "
                            f"{rate_var:.0f}C/h -> {t_prognose:.1f}C, Limit "
                            f"{limit:.1f}C) - Ziel erreicht, nur "
                            f"{ueberschreitung_k:.1f}K darueber"
                        )
                        logging.info(
                            f"OVERSHOOT-VORHERSAGE AUS (planmaessig) "
                            f"(cycle={_zyklus_id(state)}) "
                            f"reason=overshoot_planmaessig: {fuehler} "
                            f"{t_max:.1f}C + {rest_min:.0f}min x "
                            f"{rate_var:.0f}C/h -> ~{t_prognose:.1f}C "
                            f"(Limit {limit:.1f}C, nur "
                            f"{ueberschreitung_k:.1f}K darueber, Reserve "
                            f"{reserve_k:.1f}K) "
                            f"[{_boiler_max_kontext(state, lauf_regel=lauf_regel, gewinner_regel=regel_name)}]"
                        )
                        return True
                    state.control.blocking_reason = (
                        f"Overshoot-Vorhersage ({fuehler} {t_max:.1f}C + "
                        f"{rest_min:.0f}min x {rate_var:.0f}C/h "
                        f"-> {t_prognose:.1f}C >= {limit:.1f}C)"
                    )
                    logging.warning(
                        f"OVERSHOOT-VORHERSAGE AUS (cycle={_zyklus_id(state)}) "
                        f"reason=overshoot_vorhersage: {fuehler} {t_max:.1f}C steigt "
                        f"mit {rate_var:.0f}C/h auf ~{t_prognose:.1f}C "
                        f"(Limit {limit:.1f}C, Reserve {reserve_k:.1f}K) "
                        f"[{_boiler_max_kontext(state, lauf_regel=lauf_regel, gewinner_regel=regel_name)}]"
                    )
                    return True

    # Schichtungs-Warmstart-Obergrenze (Task: nach Legionellenmodus oben heiss,
    # unten/mitte kalt -> einschalten erlaubt, aber oben darf nicht weiter
    # stark steigen). Der Wert kommt aus dem Abweichungs-gewinn (regel_dict)
    # und wurde in determine_mode_and_setpoints nach state.control gespiegelt.
    #
    # Waehrend einer Legionellenfahrt/Nachlauf holt `_schichtungsdeckel_aktiv`
    # den Deckel ausser Kraft: Dort ist das Weiterheizen der oberen Schicht
    # gewollt, die harten Grenzen stehen auf legionellen_max_temp_c (65 C).
    # Befund 30.10.2026: Ein Deckel aus einem alten Warmstart beendete die
    # Prophylaxe bei unten 48,4 C mit reason=schichtung.
    schichtung_max = _schichtungsdeckel_aktiv(state)
    if (
        schichtung_max is not None
        and t_oben is not None
        and isinstance(schichtung_max, (int, float))
        and t_oben >= float(schichtung_max)
    ):
        start = getattr(state.control, "schichtung_oben_start", None)
        steig_txt = (
            f" (Start {float(start):.1f}C)" if isinstance(start, (int, float)) else ""
        )
        if await set_kompressor_status_func(
            state, False, force=True, t_boiler_oben=t_oben,
            end_grund="schichtung",
        ):
            state.control.blocking_reason = (
                f"Schichtungs-Obergrenze ({t_oben:.1f}C >= {float(schichtung_max):.1f}C{steig_txt})"
            )
            logging.info(
                f"SCHICHTUNG AUS (cycle={_zyklus_id(state)}) reason=schichtung: "
                f"oben {t_oben:.1f}C >= {float(schichtung_max):.1f}C{steig_txt}"
            )
            # Nur den DECKEL freigeben, damit der naechste normale Lauf nicht
            # durch eine alte Grenze begrenzt wird. Die BASIS
            # (schichtung_oben_start) bleibt bewusst bestehen: sie markiert,
            # bei welchem Oberwert der Warmstart engage hat. Wuerde sie hier
            # geloescht, wuerde der naechste Lauf auf dem nun hoeheren
            # Oberwert neu basen und die obere Schicht schraubte sich pro
            # Lauf um schichtung_max_steig_k weiter hoch. Sie wird nur
            # verworfen, wenn der Oberfuehler unter die Basis abgekuehlt ist
            # (siehe Spiegelung in determine_mode_and_setpoints und
            # handle_compressor_on).
            state.control.schichtung_oben_max = None
            return True
        return False

    # --- NEU: Keine Regel aktiv -> Kompressor ausschalten ---
    # Wenn keine Regel den Kompressor einschalten will (z.B. wegen Nachtsperre),
    # muss der Kompressor ausgeschaltet werden, auch wenn der regelfuehler
    # noch unter dem ausschaltpunkt liegt.
    should_on = getattr(state.control, "_soll_einschalten", False)
    if not should_on:
        # Zwei Faelle, die hier sauber getrennt werden: Eine Regel hat explizit
        # AUS entschieden (regel_name gesetzt) ODER gar keine Regel ist aktiv
        # (regel_name None, z.B. Nachtsperre). Verhalten identisch, Text ehrlich.
        if regel_name is not None:
            kontext = f"Regel '{regel_name}' sagt AUS"
        else:
            kontext = "Keine Regel aktiv"

        # Pruefe ob wir schon laenger als die Mindestlaufzeit laufen.
        # PV-Mindestlaufzeit entkoppeln (Nutzeranforderung): Wurde der Lauf von
        # einer PV-/Einspeisung-Regel gestartet, reicht nach Ablauf der
        # Hardware-Schutzzeit (zyklus.pv_min_laufzeit_minuten, 10-15 min) ein
        # PV-Einbruch zum Abschalten - die volle Mindestlaufzeit (60 min) darf
        # dann keinen Netzbezug erzwingen.
        # Fuer die Abschaltung zaehlt die Regel, die den Lauf gestartet hat.
        # Ein spaeterer Gewinner (z.B. Komfort) darf die Hardware-Schutzzeit
        # eines PV-Laufs nicht wieder auf den vollen INI-Wert zuruecksetzen.
        lauf_regel = getattr(state.control, "_lauf_start_regel", None) or regel_name
        min_laufzeit_eff = _effektive_mindestlaufzeit(
            state, min_laufzeit, lauf_regel
        )

        elapsed = safe_timedelta(
            _now_for_state(state),
            state.stats.last_compressor_on_time,
            state.local_tz,
        )
        if elapsed >= min_laufzeit_eff:
            if await set_kompressor_status_func(
                state, False, force=True, t_boiler_oben=t_oben,
                end_grund="regel_aus",
            ):
                state.control.blocking_reason = None
                state.control._lauf_start_regel = None  # Fahrt beendet
                logging.info(
                    f"{kontext}: Kompressor AUS (cycle={_zyklus_id(state)}) "
                    f"reason=regel_aus. Laufzeit: {elapsed}"
                )
                return True
        else:
            remaining_min = int((min_laufzeit_eff - elapsed).total_seconds() // 60)
            state.control.blocking_reason = (
                f"{kontext}, warte auf Mindestlaufzeit (noch {remaining_min}m)"
            )
            throttle_key = (
                "log_min_laufzeit_regel_aus"
                if regel_name is not None
                else "log_min_laufzeit_keine_regel"
            )
            if check_log_throttle(state, throttle_key, interval_minutes=5):
                logging.info(
                    f"{kontext}, aber Mindestlaufzeit noch nicht erreicht. "
                    f"Laufzeit: {elapsed}"
                )
        return False

    # Regel-basiertes Ausschalten
    #
    # NUTZERANFORDERUNG (25.10.2026): Beim einmaligen Erreichen der
    # Legionellen-Zieltemperatur (60 C unten) stoppt das Heizen sofort - es
    # wird NICHT mehr 30 min auf 60 C weitergeheizt. Die anschliessende
    # Halteprobe (10 min, min. 55 C) laeuft bei ausgeschaltetem Kompressor und
    # wird im Legionellen-Lifecycle ausgewertet. Der frueher hier sitzende
    # Probe-Bypass (``_legionellen_probe_aktiv``) ist damit entfallen.
    if regelfuehler is not None and regelfuehler >= ausschaltpunkt:
        lauf_regel = getattr(state.control, "_lauf_start_regel", None) or regel_name
        min_laufzeit_eff = _effektive_mindestlaufzeit(
            state, min_laufzeit, lauf_regel
        )
        elapsed = safe_timedelta(
            _now_for_state(state),
            state.stats.last_compressor_on_time,
            state.local_tz,
        )
        if elapsed >= min_laufzeit_eff:
            if await set_kompressor_status_func(
                state, False, force=True, t_boiler_oben=t_oben,
                end_grund="regel_aus",
            ):
                state.control.blocking_reason = None
                logging.info(
                    f"Regel AUS (cycle={_zyklus_id(state)}) reason=regel_aus: "
                    f"Regelfuehler ({regelfuehler:.1f}) >= Ziel ({ausschaltpunkt:.1f}). "
                    f"Laufzeit: {elapsed}"
                )
                return True
            await handle_critical_compressor_error(session, state, "")
        else:
            remaining_min = int((min_laufzeit_eff - elapsed).total_seconds() // 60)
            state.control.blocking_reason = (
                f"Warte auf Mindestlaufzeit (noch {remaining_min}m)"
            )
            if check_log_throttle(state, "log_min_laufzeit_off", interval_minutes=5):
                logging.info(
                    f"Abschaltwunsch unterdrueckt (cycle={_zyklus_id(state)}) "
                    f"reason=mindestlaufzeit: "
                    f"Mindestlaufzeit noch nicht erreicht. Laufzeit: {elapsed}"
                )
    return False


# _merke_start_sperre liegt in `pcl_steuerung.py` (Router-Split). Re-Export unten.


def _beende_pv_ungenutzt(state, jetzt=None) -> None:
    """Schliesst eine Episode "PV-Ueberschuss ungenutzt" ab.

    Akkumuliert die Dauer in `pv_ungenutzt_minuten_gesamt` und loescht den
    Episoden-Start. Laufzeit-Indikator (15.12.2026); robust gegen
    Mock-/Alt-States ohne die Felder.
    """
    control = getattr(state, "control", None)
    if control is None:
        return
    seit = getattr(control, "pv_ungenutzt_seit", None)
    if seit is None:
        return
    if jetzt is None:
        jetzt = _now_for_state(state)
    try:
        dauer_min = max(0.0, (jetzt - seit).total_seconds() / 60.0)
    except (TypeError, ValueError, AttributeError):
        dauer_min = 0.0
    try:
        control.pv_ungenutzt_minuten_gesamt = round(
            float(getattr(control, "pv_ungenutzt_minuten_gesamt", 0.0) or 0.0)
            + dauer_min,
            1,
        )
    except (TypeError, ValueError):
        control.pv_ungenutzt_minuten_gesamt = 0.0
    control.pv_ungenutzt_seit = None
    control.pv_ungenutzt_einspeisung_w = None


def _vermerke_pv_ungenutzt(state, pause_rest) -> None:
    """Laufzeit-Indikator: PV-Ueberschuss bleibt wegen der Mindestpause ungenutzt.

    Befund 15.12.2026: Einspeisung 1229 W bei Kompressor AUS und
    "Min. Pause (noch 13m 16s)" - der Ueberschuss ging ins Netz statt in den
    Speicher. Beim Beginn einer solchen Episode wird einmal WARNING geloggt
    (Details: Einspeisung, Schwelle, Restpause); die Felder
    `state.control.pv_ungenutzt_*` speisen Statuszeile und /health.
    """
    control = getattr(state, "control", None)
    if control is None:
        return
    try:
        ueb = getattr(getattr(state, "priority_config", None), "pv_ueberschuss", None)
        schwelle = float(getattr(ueb, "einspeisung_min_watt", 500.0) or 0.0)
        feedin = float(getattr(getattr(state, "solar", None), "feedinpower", 0.0) or 0.0)
    except (TypeError, ValueError, AttributeError):
        return
    if schwelle <= 0.0 or feedin < schwelle:
        _beende_pv_ungenutzt(state)
        return
    jetzt = _now_for_state(state)
    control.pv_ungenutzt_einspeisung_w = round(feedin, 1)
    if getattr(control, "pv_ungenutzt_seit", None) is None:
        control.pv_ungenutzt_seit = jetzt
        try:
            control.pv_ungenutzt_episoden = int(
                getattr(control, "pv_ungenutzt_episoden", 0) or 0
            ) + 1
        except (TypeError, ValueError):
            control.pv_ungenutzt_episoden = 1
        try:
            rest_s = max(pause_rest.total_seconds(), 0.0)
            rest_min, rest_sek = int(rest_s // 60), int(rest_s % 60)
        except (AttributeError, TypeError, ValueError):
            rest_min, rest_sek = 0, 0
        logging.warning(
            "PV-Ueberschuss ungenutzt: Einspeisung %.0fW >= %.0fW, aber "
            "Kompressor AUS - Start blockiert durch Mindestpause "
            "(noch %dm %ds); der Ueberschuss wird eingespeist statt verheizt",
            feedin, schwelle, rest_min, rest_sek,
        )


async def handle_compressor_on(
    state,
    session,
    regelfuehler,
    einschaltpunkt,
    ausschaltpunkt,
    min_laufzeit,
    min_pause,
    t_oben,
    t_mittig,
    set_kompressor_status_func: Callable,
    regel_name: Optional[str] = None,
):
    """Prueft Einschaltbedingungen und schaltet ein."""
    now = _now_for_state(state)

    # BEFUND 04.10.2026: Der Pending-Eintrag wird nur gesetzt, wenn
    # `should_on and pause_ok and nacht_ok` gilt, aber in mehreren
    # Rueckgabepfaden NICHT wieder geleert:
    #   * Boiler-Max-Naehe, Ein-Sperre, Start-Antizipation, Minute-Pause,
    #     Taktschutz, Neustartsperre: alle returnen, bevor der Pending-Wert
    #     dieses Zyklus gesetzt oder verworfen wuerde - der Wert eines
    #     VORHERIGEN Zyklus bleibt stehen,
    #   * `nacht_ok == False` und der generische Rueckgabepfad am Ende.
    # Konsument ist `set_kompressor_status` (main.py): es uebernimmt
    # `_pending_start_rule` als `_lauf_start_regel` fuer den Hardware-Start.
    # Eine Altlast wird damit als `effective_rule_name`/`active_rule_name`
    # gefuehrt - die Regel, die den Kompressor wirklich gestartet hat,
    # stimmt dann nicht mit Entscheidungslog und Statuszeile ueberein.
    #
    # Der Pending-Eintrag gehoert zum aktuellen Zyklus. Deshalb wird er
    # HIER am Funktionsanfang geleert - das gilt fuer jeden Rueckgabepfad.
    # Neu gefuellt wird er weiter unten, unmittelbar vor dem Startversuch.
    state.control._pending_start_rule = None
    state.control._pending_start_source = None

    if state.control.kompressor_ein:
        # Laufender Zyklus: eine Episode "PV-Ueberschuss ungenutzt" endet
        # (der Strom wird jetzt verheizt).
        _beende_pv_ungenutzt(state, now)

    # Startwunsch der Prioritaeten-Engine (Befund 18.10.2026): Start-Sperren
    # nennen ihren Grund nur, wenn ueberhaupt ein Start beantragt war - sonst
    # gehoert der AUS-Grund des Gewinners in die Statuszeile.
    _start_gewuenscht = bool(getattr(state.control, "_soll_einschalten", False))

    # Schichtungs-Warmstart: Deckel und Basis gehoeren zu EINER Phase
    # (Oberwert beim Einsetzen des Warmstarts + schichtung_max_steig_k).
    #
    # Solange `oben` die Basis haelt, bleibt der Deckel bewusst stehen: Er
    # begrenzt die obere Schicht dieser Phase auf 1 K insgesamt (Regression
    # 28.09.2026: sonst schraubte sie sich pro Lauf um 1 K hoch) und
    # verhindert einen Start, der sofort wieder abgewuergt wuerde (Befund
    # 15.10.2026: 48-Sekunden-Lauf).
    #
    # Faellt der Oberfuehler UNTER die Basis, ist die Phase vorbei - dann
    # muessen Deckel UND Basis weg, sonst blockiert ein Alt-Deckel spaetere
    # Laeufe bis er zufaellig erreicht wird (Befund 30.10.2026, 10:38: ein
    # Deckel 49,0 C aus einem alten Warmstart beendete die Legionellenfahrt).
    #
    # Die frueher hier stehende Zusatzbedingung `and not hat_grenze` machte
    # diese Aufraeumung wirkungslos: Ein Deckel existiert genau dann, wenn
    # `hat_grenze` True ist - die Bedingung war also nie erfuellt.
    _basis = getattr(state.control, "schichtung_oben_start", None)
    if (
        not state.control.kompressor_ein
        and isinstance(_basis, (int, float))
        and not isinstance(_basis, bool)
        and isinstance(t_oben, (int, float))
        and not isinstance(t_oben, bool)
        and float(t_oben) < float(_basis)
    ):
        state.control.schichtung_oben_start = None
        state.control.schichtung_oben_max = None

    # Boiler-Maximum-Kuehlphase + Ein-Sperre in Limitnaehe.
    if _pruefe_boiler_max_naehe(state, _start_gewuenscht):
        return False

    # Schichtungs-Obergrenze (Befund 15.10.2026): Der Deckel aus dem
    # Abweichungs-Warmstart wird in `handle_compressor_off` als
    # Zwangsabschaltung durchgesetzt. Fehlte hier die Start-Sperre, wurde ein
    # Lauf gestartet und 48 s spaeter (Log 15.10., 18:38) wieder abgewuergt.
    # Ein Start auf/ueber dem Deckel ist von vornherein sinnlos.
    #
    # Ausnahme Legionellenfahrt/Nachlauf (`_schichtungsdeckel_aktiv`): Dort
    # darf der Deckel den Start nicht verhindern - sonst bliebe ein
    # unvollstaendiger Lauf bis zum Ablauf der Mindestpause stehen und das
    # 60-C-Ziel waere nicht erreichbar.
    schichtung_max = _schichtungsdeckel_aktiv(state)
    if (
        isinstance(schichtung_max, (int, float))
        and not isinstance(schichtung_max, bool)
        and isinstance(t_oben, (int, float))
        and not isinstance(t_oben, bool)
        and float(t_oben) >= float(schichtung_max)
    ):
        _merke_start_sperre(
            state,
            (
                f"Schichtungs-Obergrenze aktiv (oben {float(t_oben):.1f}C >= "
                f"{float(schichtung_max):.1f}C) - kein Start"
            ),
            _start_gewuenscht,
        )
        return False

    # Start-Antizipation (Empfehlung 3.1): Nur einschalten, wenn der freie Hub
    # bis zum Ausschaltpunkt reicht, um die Mindestlaufzeit inkl. Reserve zu
    # fuellen. Ausgelagert in `_pruefe_start_antizipation`.
    if _pruefe_start_antizipation(
        state, regelfuehler=regelfuehler, ausschaltpunkt=ausschaltpunkt,
        min_laufzeit=min_laufzeit, regel_name=regel_name,
        start_gewuenscht=_start_gewuenscht,
    ):
        return False

    # Taktschutz (Punkt D): Bei zu vielen Wechseln zusaetzliche Pause
    _ts_cfg = getattr(state, "priority_config", None)
    takt_pause = _taktschutz_blockiert(state, _ts_cfg)
    if takt_pause > 0 and min_pause.total_seconds() < takt_pause:
        min_pause_orig = min_pause
        min_pause = timedelta(seconds=takt_pause)
        if check_log_throttle(
            state, "log_taktschutz_verlaengerung", interval_minutes=30
        ):
            logging.info(
                f"Taktschutz verlaengert Pause von "
                f"{min_pause_orig.total_seconds()/60:.0f} auf {takt_pause/60:.0f} min"
            )

    # Explizite Neustartsperre (z.B. nach Verifizierungsfehler): blockiert
    # VOR der Mindestpausen-Pruefung, damit der Grund eindeutig im Log steht.
    lockout_until = getattr(state.control, "restart_lockout_until", None)
    if lockout_until is not None and now < lockout_until:
        rest = lockout_until - now
        mins = int(rest.total_seconds() // 60)
        secs = int(rest.total_seconds() % 60)
        state.control.blocking_reason = f"Neustartsperre (noch {mins}m {secs}s)"
        return False

    # Die JSON-Pareto-Konfiguration ist die fachliche Mindestpause. Die alte
    # INI-Sicht MIN_PAUSE kann aelter sein (Beispiel: 3 Min) und darf die
    # dokumentierten 30 Min nicht verkuerzen. Grosse INI-Werte bleiben wirksam.
    _zyklus_cfg = getattr(getattr(state, "priority_config", None), "zyklus", None)
    json_pause_min = getattr(_zyklus_cfg, "mindestpausenzeit_minuten", None)
    if isinstance(json_pause_min, (int, float)) and not isinstance(json_pause_min, bool):
        json_pause = timedelta(minutes=max(int(json_pause_min), 0))
        min_pause = max(min_pause, json_pause)

    # Die Prioritaeten-Engine hat bereits entschieden
    # Wir muessen nur noch Mindestlaufzeit/-pause und Basis-Sicherheit pruefen

    pause_ok = True
    pause_remaining = None
    if state.stats.last_compressor_off_time:
        elapsed_pause = safe_timedelta(
            now, state.stats.last_compressor_off_time, state.local_tz
        )
        if elapsed_pause < min_pause:
            pause_ok = False
            pause_remaining = min_pause - elapsed_pause

    # Nachtabschalt-Pruefung (Nutzerwunsch 28.09.2026): Ein Start wird nur
    # freigegeben, wenn die Mindestlaufzeit noch VOR der Nachtabschaltung
    # (notfallschutz.bis_uhr, Standard 22:00) beendet werden kann.
    # Grund: Ein Start kurz vor 22:00 laeuft zwangslaeufig ueber den
    # Abschaltpunkt hinaus. Die WP muesste den Lauf dann mitten in der
    # Mindestlaufzeit abbrechen (Hardware-Stress).
    #
    # Ausgenommen: Legionellenfahrten (dauern bis zu
    # `legionellen.max_duration_hours` und muessen ihr 60-C-Ziel erreichen)
    # sowie PV-gesteuerte Laeufe, deren verkuerzte Mindestlaufzeit ohnehin
    # vor dem Cutoff liegt.
    nacht_ok, nacht_grund = _pruefe_nachtabschaltung(
        state, now, min_laufzeit,
        regel_name=getattr(state.control, "requested_rule_name", None),
    )

    # Nur pruefen ob der Regelfuehler der aktiven Regel ueber Ausschaltpunkt liegt.
    # t_oben wird hier NICHT geprueft, da:
    #   1. check_safety_limits() bereits t_oben >= max_temp_c / ueberhitzung_c abfaengt
    #   2. Der Boiler stratifiziert ist - t_oben kann hoch sein waehrend unten noch kalt ist.
    stop_condition = regelfuehler is not None and regelfuehler >= ausschaltpunkt

    if not state.control.kompressor_ein:
        # Pruefe ob die Regel einschalten will (ueber state oder Aufruf-Parameter)
        should_on = getattr(state.control, "_soll_einschalten", False)

        # BEFUND 04.10.2026: Der Pending-Eintrag wird nur gesetzt, wenn
        # `should_on and pause_ok and nacht_ok` gilt, aber in mehreren
        # Rueckgabepfaden NICHT wieder geleert:
        #   * nacht_ok == False -> return, Pending bleibt stehen,
        #   * Minute-Pause / Taktschutz / Neustartsperre / Boiler-Max:
        #     der ganze Block wird uebersprungen, der Pending-Wert eines
        #     VORHERIGEN Zyklus bleibt stehen,
        #   * der generische Rueckgabepfad am Ende.
        # Konsument ist `set_kompressor_status` (main.py): es uebernimmt
        # `_pending_start_rule` als `_lauf_start_regel` fuer den
        # Hardware-Start. Ein alter Regelname wird damit als effektive
        # Hardware-Regel gefuehrt - die Quelle der Luege im Entscheidungslog
        # und in der Statuszeile ("Regel: ...").
        #
        # Der Pending-Eintrag gehoert zum aktuellen Zyklus: zu Beginn des
        # Aus-Zweigs setzen, bei JEDER Abkehr wieder leeren.
        state.control._pending_start_rule = None
        state.control._pending_start_source = None

        # BEFUND 14.12.2026: Die Nacht-Cutoff-Pruefung stand INNERHALB von
        # `if should_on and pause_ok and nacht_ok:` und war damit toter Code
        # (innerhalb des Blocks ist nacht_ok immer wahr). Folge: der Start
        # wurde zwar verhindert, aber `blocking_reason` wurde nie auf den
        # Cutoff-Grund gesetzt - die Statuszeile zeigte einen veralteten
        # Sperrgrund. Jetzt steht die Pruefung im Block selbst.
        if should_on and pause_ok:
            state.control._pending_start_rule = getattr(
                state.control, "requested_rule_name", None
            ) or getattr(state.control, "previous_modus", None)
            state.control._pending_start_source = getattr(
                state.control, "source_current", None
            )
            if stop_condition:
                state.control._pending_start_rule = None
                state.control._pending_start_source = None
                logging.info(
                    f"Einschalten unterdrueckt: Regelfuehler ({regelfuehler:.1f}) >= "
                    f"Ausschaltpunkt ({ausschaltpunkt:.1f})"
                )
                state.control.blocking_reason = "Zieltemp erreicht"
                return False

            if not nacht_ok:
                # Start faellt aus, weil die Mindestlaufzeit die
                # Nachtabschaltung (bis_uhr) ueberleben wuerde.
                state.control._pending_start_rule = None
                state.control._pending_start_source = None
                state.control.blocking_reason = nacht_grund or "Nachtabschaltung"
                logging.info(
                    f"Einschalten unterdrueckt: {nacht_grund or 'Nachtabschaltung'} "
                    f"(Mindestlaufzeit {int(_effektive_mindestlaufzeit(state, min_laufzeit, regel_name=getattr(state.control, 'requested_rule_name', None)).total_seconds() // 60)}min)"
                )
                return False

            pending_rule = getattr(state.control, "_pending_start_rule", None)
            pending_source = getattr(state.control, "_pending_start_source", None)
            # Vorstart-Guard Verdampfer (P1, Befund 11.12.2026): Unterhalb
            # der Restart-Temperatur (9 C) gar nicht erst starten. Der
            # harte Schutz (6 C, safety_logic.check_verdampfer_schutz)
            # bleibt unveraendert - aber ein Start bei 7-8 C endet im
            # Dezember erfahrungsgemaess nach wenigen Minuten mit
            # verdampfer_zu_kalt (11 Abbrueche, u. a. 124-min-CalcStart).
            # Ausgenommen: Sensor-Notbetrieb - dort ist der Notfallschutz
            # die einzige Heizmöglichkeit und der Verdampfer-Schutz bleibt
            # die harte Grenze im Lauf.
            _verd_blockiert = bool(getattr(state, "verdampfer_blocked", False))
            _im_notbetrieb = notbetrieb.sensor_notbetrieb_aktiv(state)
            if not _verd_blockiert and not _im_notbetrieb:
                _verd_limit, _verd_restart = verdampfer_grenzen(state)
                _t_verd = getattr(getattr(state, "sensors", None), "t_verd", None)
                if isinstance(_t_verd, (int, float)) and not isinstance(_t_verd, bool):
                    if float(_t_verd) < float(_verd_restart):
                        state.control._pending_start_rule = None
                        state.control._pending_start_source = None
                        _merke_start_sperre(
                            state,
                            f"Verdampfer zu kalt fuer Start ({float(_t_verd):.1f}C < {float(_verd_restart):.1f}C Restart) - kein Start",
                            _start_gewuenscht,
                        )
                        try:
                            state.verdampfer_vorstart_blockaden = (
                                int(getattr(state, "verdampfer_vorstart_blockaden", 0) or 0) + 1
                            )
                        except (TypeError, ValueError):
                            state.verdampfer_vorstart_blockaden = 1
                        return False
            if await set_kompressor_status_func(state, True, t_boiler_oben=t_oben):
                state.control._pending_start_rule = None
                state.control._pending_start_source = None
                state.control.blocking_reason = None
                state.control.restart_lockout_until = None  # Sperre erledigt
                # Erst nach erfolgreichem Hardware-Start wird die gewünschte
                # Regel zur effektiv wirksamen Hardware-Regel.
                start_regel = pending_rule
                if not start_regel:
                    start_regel = getattr(state.control, "requested_rule_name", None)
                if not start_regel:
                    start_regel = getattr(state.control, "previous_modus", None)
                _set_effective_cycle_rule(state, start_regel, pending_source)
                # Notfall-Zustand am echten Zyklusbeginn festschreiben: Nur
                # ein von der Regel "Notfallschutz" gestarteter Lauf darf
                # spaeter ueber die Notfall-Hysterese (Prio 110) beendet
                # werden. Jeder andere Start setzt den Zustand zurueck.
                state.control.notfall_aktiv = (start_regel == "Notfallschutz")
                # Regelnamen + tatsaechliche Ausschaltgrenze loggen (nicht den
                # nur fuer die Anzeige abgeleiteten Einschaltpunkt - bei der
                # Einspeisungs-Regel waere das ein Dummy-Wert wie 42.0).
                aktive_regel = getattr(state.control, "active_rule_name", None)
                regel_txt = (
                    f"'{aktive_regel}'" if aktive_regel else "(keine Regel ermittelt)"
                )
                logging.info(
                    f"Eingeschaltet um {now}. Grund: Regel-Einschalt {regel_txt} "
                    f"(Regelfuehler={regelfuehler}, Ausschaltgrenze={ausschaltpunkt})"
                )
                # Messung (Nutzerfrage 18.10.2026): Wie oft startet die WP
                # ausserhalb des PV-Fensters? Im Modell kamen 93-100 % dieser
                # Laeufe aus dem Netz - mit dieser Zeile sehen wir es am echten
                # Objekt, ohne das Verhalten zu bewerten.
                if getattr(state.control, "pv_fenster_ausserhalb", False):
                    try:
                        state.control.starts_ausserhalb_pv_fenster = int(
                            getattr(state.control, "starts_ausserhalb_pv_fenster", 0)
                        ) + 1
                    except (TypeError, ValueError):
                        state.control.starts_ausserhalb_pv_fenster = 1
                    logging.info(
                        f"Start ausserhalb des PV-Fensters (cycle={_zyklus_id(state)}, "
                        f"bisher {state.control.starts_ausserhalb_pv_fenster}x): "
                        f"Regel {regel_txt}, Quelle {pending_source or 'unbekannt'}"
                    )
                # Laufzeit-Indikator: mit dem Start ist die Episode
                # "PV-Ueberschuss ungenutzt" beendet (Strom wird verheizt).
                _beende_pv_ungenutzt(state, now)
                return True
            # Startversuch fehlgeschlagen (GPIO/Sicherheitspruefung lieferte
            # False): Grund sichtbar machen - vorher blieb blocking_reason
            # unveraendert ("AUS" ohne Ursache, Befund 14.12.2026). Der
            # Pending-Eintrag gehoert zum Versuch und ist bereits geleert.
            state.control._pending_start_rule = None
            state.control._pending_start_source = None
            state.control.blocking_reason = (
                "Einschalten fehlgeschlagen (Hardware/Sicherheitspruefung)"
            )
            logging.warning(
                "Einschalten fehlgeschlagen (cycle=%s): "
                "set_kompressor_status lieferte False",
                _zyklus_id(state),
            )

        # Blocking-Reason setzen wenn Bedingungen nicht erfuellt
        # Nur setzen, wenn ueberhaupt eine Regel einschalten will (sonst sinnlose Warnung)
        if not state.control.kompressor_ein:
            should_on = getattr(state.control, "_soll_einschalten", False)
            if should_on and not pause_ok and pause_remaining:
                minutes = int(pause_remaining.total_seconds() // 60)
                seconds = int(pause_remaining.total_seconds() % 60)
                state.control.blocking_reason = (
                    f"Min. Pause (noch {minutes}m {seconds}s)"
                )
                # Laufzeit-Indikator (15.12.2026): PV-Ueberschuss, der in
                # dieser Pause eingespeist wird statt zu heizen.
                _vermerke_pv_ungenutzt(state, pause_remaining)
            else:
                _beende_pv_ungenutzt(state)
                if not should_on:
                    state.control.blocking_reason = None

    return False


# handle_mode_switch, check_safety_limits und _is_nachtsperre_aktiv liegen in
# `pcl_steuerung.py` (Router-Split). Re-Export unten.



# --- Legionellen-/Boiler-Max-Helfer (Router-Split) ---
from pcl_legionellen import (  # noqa: E402, F401
    _effektives_legionellen_limit,
    _boiler_max_fuehler_und_temp,
    _vergangen_seit,
    _legionellen_abkuehlphase_aktiv,
    _legionellen_nachlauf_aktiv,
    _erhoehtes_legionellen_limit,
    _schichtungsdeckel_aktiv,
    _boiler_max_info,
)

# --- Setpoint-Helfer (Router-Split) ---
from pcl_setpoints import (  # noqa: E402, F401
    wende_sommer_offset_an,
    _extract_einschaltpunkt,
    _pv_quelle_aktiv,
    _solarziel_c,
    _begrenze_ohne_pv,
    _setpoints_ohne_gewinner,
    _extract_ausschaltpunkt,
    _gelerntes_morgenfenster_mit_bonus,
)

# --- PV-Helfer (Router-Split) ---
from pcl_pv import (  # noqa: E402, F401
    PV_WEITERLAUF_REGELN,
    _ist_pv_unterbrechung,
    _pv_weiterlauf_block,
    _aktuelle_quellenbezeichnung,
    _set_effective_cycle_rule,
    _soll_priority_loggen,
    _wartende_quellenregel,
    pv_fenster_messung_oeffnet,
    _baue_effektive_config,
    _hole_gelernte_werte,
    _berechne_pv_fenster,
)

# Heiz-/Startplan-Log: Throttle-Globals. `_logge_heizplan` (in pcl_takt) liest
# sie ueber ``pcl._last_heizplan_log`` / ``pcl._HEIZPLAN_LOG_INTERVAL_MIN``,
# damit die Tests sie genau hier patchen koennen.
_HEIZPLAN_LOG_INTERVAL_MIN = 15
_last_heizplan_log = None


# --- Takt-Helfer (Router-Split) ---
from pcl_takt import (  # noqa: E402, F401
    _track_wechsel,
    _gewinner_debounce,
    _gewinner_haltezeit_blockiert,
    _taktschutz_blockiert,
    _fmt_uhrzeit,
    _logge_heizplan,
    _beobachte_schichtung_netz,
    _spiegele_schichtungsdeckel,
)

# --- Sicherheits-Helfer (Router-Split) ---
from pcl_sicherheit import (  # noqa: E402, F401
    _zyklus_id,
    RATE_MESSFENSTER_MIN,
    _planungsraten_grenzen,
    _rate_fuer_entscheidung,
    _fmt_float,
    _boiler_max_kontext,
    _QUELLENABHAENGIGE_MINDESTLAUFZEIT_REGELN,
    _ist_pv_gesteuerter_lauf,
    _quelle_fuer_mindestlaufzeit,
    _effektive_mindestlaufzeit,
    _effektive_ueberhitzung_schwelle,
    _pruefe_nachtabschaltung,
)

# --- Steuerungs-Helfer (Router-Split) ---
from pcl_steuerung import (  # noqa: E402, F401
    _merke_start_sperre,
    _regelfuehler_fuer,
    handle_mode_switch,
    check_safety_limits,
    _is_nachtsperre_aktiv,
)
