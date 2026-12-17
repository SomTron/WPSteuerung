"""PV-/Quellen-/Fenster-Helfer (Router-Split aus priority_control_logic).

Fuer gemeinsame Globals (_now_for_state, _zyklus_id, wende_sommer_offset_an)
wird zur Laufzeit auf priority_control_logic zugegriffen (pcl.<name>), damit
dort die einzige Quelle bleibt.
"""
import logging
import re
from datetime import date, timedelta

from logic_utils import (
    check_log_throttle,
    pv_fenster_ueberschuss,
    saison_von_datum,
)
from priority_control import _debug_once
from utils import safe_timedelta

import priority_control_logic as pcl


PV_WEITERLAUF_REGELN = ("AdaptivePV", "PV_mitte", "PV_unten", "Einspeisung")


def _ist_pv_unterbrechung(grund) -> bool:
    """Prüft den stabilen Regelcode; Text-Fallback bleibt für Alt-Tests."""
    reason_code = getattr(grund, "reason_code", None)
    if reason_code:
        return bool(reason_code == "pv_unterbrechung")
    if not isinstance(grund, str) or not grund:
        text = getattr(grund, "grund", "")
        if not text:
            return False
        grund = text
    return bool(
        re.search(r"PV [\d.]+W < [\d.]+W", grund)
        or "kein PV-Ueberschuss" in grund
        or "kein Überschuss" in grund
    )


def _pv_weiterlauf_block(state, gewinner, should_on: bool) -> bool:
    """Unterdrueckt ein PV-bedingtes AUS waehrend kurzer PV-Einbrueche.

    Empfehlung 3.2: Will eine PV-Regel trotz laufendem Kompressor wegen
    'PV zu wenig' abschalten, wird das AUS fuer
    pv_weiterlauf_abschalt_delay_min Minuten zurueckgehalten (Wolke). Erst
    danach greift der AUS-Wunsch. Nicht-PV-bedingte AUS-Gruende bleiben
    unveraendert.
    """

    def _reset():
        try:
            state.control._pv_abschaltwunsch_seit = None
        except (AttributeError, TypeError):
            # Mock-/Alt-States ohne control-Attribut: defensiv ignorieren.
            pass

    if not (getattr(state.control, "kompressor_ein", False) and not should_on):
        _reset()
        return should_on
    if gewinner is None or getattr(gewinner, "name", "") not in PV_WEITERLAUF_REGELN:
        _reset()
        return should_on
    if not _ist_pv_unterbrechung(gewinner):
        _reset()
        return should_on
    try:
        _zykl = getattr(getattr(state, "priority_config", None), "zyklus", None)
        delay_min = float(getattr(_zykl, "pv_weiterlauf_abschalt_delay_min", 0.0))
    except (TypeError, ValueError):
        delay_min = 0.0
    if delay_min <= 0:
        _reset()
        return should_on
    jetzt = pcl._now_for_state(state)
    seit = getattr(state.control, "_pv_abschaltwunsch_seit", None)
    if seit is None:
        state.control._pv_abschaltwunsch_seit = jetzt
        if check_log_throttle(state, "log_pv_weiterlauf", 5):
            logging.info(
                f"PV-Weiterlauf (cycle={pcl._zyklus_id(state)}): kurzer "
                f"PV-Einbruch, Kompressor laeuft bis zu {delay_min:.0f} min weiter"
            )
        return True
    try:
        vergangen = safe_timedelta(jetzt, seit, state.local_tz)
    except (AttributeError, TypeError, ValueError):
        # Ungültiger Zeitstempel (z.B. Mock-State): Zustand zurücksetzen und
        # den Weiterlauf (fail-safe) beibehalten.
        state.control._pv_abschaltwunsch_seit = jetzt
        return True
    if vergangen < timedelta(minutes=delay_min):
        return True
    _reset()
    return should_on


def _aktuelle_quellenbezeichnung(state) -> str:
    """Trennt PV-Erzeugung, Batterieentladung und Netzbezug im Status."""
    source = getattr(getattr(state, "solar", None), "energy_source", None)
    if source in {"PV", "Batterie", "Netz", "Daten stale", "keine Quelle"}:
        return str(source)
    return "Netz"


def _set_effective_cycle_rule(state, rule_name, source_name=None) -> None:
    """Setzt die tatsächlich Hardware-steuernde Regel nach erfolgreichem Start."""
    control = getattr(state, "control", None)
    if control is None:
        return
    control.effective_rule_name = rule_name or None
    control.active_rule_name = rule_name or None
    control._lauf_start_regel = rule_name or None
    if source_name:
        control.source_at_start = source_name
        control.effective_source = source_name
    control.source_current = _aktuelle_quellenbezeichnung(state)


def _soll_priority_loggen(state, alle_ergebnisse) -> bool:
    """Kompakt-Log-Entscheidung (Empfehlung "Logvolumen reduzieren").

    Die volle 15-Zeilen-Bewertung erscheint nur noch, wenn sich eine
    EIN/AUS-Entscheidung einer Regel geaendert hat ODER als staendlicher
    Snapshot alle 60 Minuten. Dazwischen bleibt das Log ruhig - viele
    Einzelheiten stehen strukturiert in entscheidungs_log.jsonl.
    """
    signatur = tuple(
        sorted((r.name, r.einschalten) for r in alle_ergebnisse
               if r.einschalten is not None)
    )
    letzte_signatur = getattr(state, "_last_priority_signatur", None)
    if signatur != letzte_signatur:
        state._last_priority_signatur = signatur
        # Throttle-Zeitpunkt mitziehen, damit der Snapshot-Zweig (60 min)
        # nicht unmittelbar danach ein zweites Mal loggen wuerde.
        state._last_priority_log = pcl._now_for_state(state)
        return True
    return check_log_throttle(state, "_last_priority_log", interval_minutes=60.0)


def _wartende_quellenregel(alle_ergebnisse):
    """Erste Regel, die JETZT auf eine verfuegbare Quelle wartet.

    Bewusst nur `reason_code == "waiting_source"`: eine Regel, die lediglich
    auf einen in der Zukunft geplanten Termin wartet (`planned_future`, z.B.
    die Legionellenprophylaxe erst in einigen Tagen), fordert heute nichts an
    und darf nicht als "Gewuenschte Regel" erscheinen. Die Auswahl liegt hier
    als eigene Funktion, damit genau dieses Verhalten testbar bleibt.
    """
    for e in alle_ergebnisse:
        if (
            getattr(e, "aktiv", False)
            and getattr(e, "einschalten", None) is None
            and getattr(e, "reason_code", "") == "waiting_source"
        ):
            return e
    return None


def pv_fenster_messung_oeffnet(pv_erzeugung_watt: object, min_w: float) -> bool:
    """True, wenn die reale PV-Erzeugung ein geschlossenes Prognose-Fenster oeffnet.

    BEFUND 10.11.2026 (Log 14:47): Die Stundenprognose meldete "keine Stunde
    mehr >= 300 W", die Anlage lieferte aber 5.285 W. Weil zusaetzlich die
    Batterie lud (Einspeisung 0 W), fand keine Regel eine erneuerbare Quelle
    und der Speicher blieb kalt (oben 43 / unten 33 C).

    Die Messung ist die Wahrheit: Ab ``min_w`` PV-Erzeugung gilt das Gate als
    offen. ``min_w <= 0`` schaltet die Korrektur ab (reine Prognose-Logik).
    """
    if not isinstance(min_w, (int, float)) or isinstance(min_w, bool) or min_w <= 0.0:
        return False
    if not isinstance(pv_erzeugung_watt, (int, float)) or isinstance(pv_erzeugung_watt, bool):
        return False
    return float(pv_erzeugung_watt) >= float(min_w)


def _baue_effektive_config(state):
    """Erzeugt die effektive Config fuer Modus-Offsets auf einer Kopie.

    Der Bademodus erhoeht ausschliesslich die CalcStart-Zieltemperaturen.
    Der Urlaubsmodus wird dagegen als eigene Regel in `priority_control`
    behandelt und veraendert hier keine Sollwerte. Der Bademodus setzt den
    Sommer-Offset aus, damit seine Anhebung nicht neutralisiert wird.
    """
    import copy

    effektive_config = copy.deepcopy(state.priority_config)

    if state.bademodus_aktiv:
        erhoehung = float(effektive_config.bademodus.solltemperatur_erhoehung_c)
        calc = effektive_config.calculated_start
        # Das Sicherheitslimit tmax_c bleibt unveraendert. Ein Kelvin Abstand
        # zwischen Ziel und Limit erhalten, damit die Hysterese bestehen bleibt.
        obere_grenze = max(20.0, float(calc.tmax_c) - 1.0)
        calc.solltemperatur_c = min(
            float(calc.solltemperatur_c) + erhoehung, obere_grenze
        )
        for etappe in calc.etappen:
            etappe.solltemperatur_c = min(
                float(etappe.solltemperatur_c) + erhoehung, obere_grenze
            )
        _debug_once(
            "bademodus",
            f"Bademodus aktiv: CalcStart-Soll +{erhoehung:g}K auf "
            f"{calc.solltemperatur_c:.1f}C; Etappenziele ebenfalls erhoeht",
        )

    if state.urlaubsmodus_aktiv:
        _debug_once(
            "urlaubsmodus",
            "Urlaubsmodus aktiv: eigene Regel sperrt neue Heizstarts",
        )

    # Sommer-Modus: Solltemperatur senken bei mehrtägig guter PV-Prognose.
    # Im Sommer scheint fast jeden Tag die Sonne, daher braucht der Boiler nicht
    # jeden Tag auf 44°C+ hochgeheizt zu werden - morgen kommt ja wieder PV-Strom.
    # Der Offset (default -3°C) reduziert die CalcStart-Zieltemperaturen.
    if hasattr(state, "sommer_modus_aktiv") and state.sommer_modus_aktiv:
        # AUSNAHME Bademodus (Nutzeranforderung): Der Bademodus setzt den
        # Sommer-Offset temporaer aus, damit die Temp-Anhebung (+3K) nicht
        # neutralisiert wird.
        if not state.bademodus_aktiv:
            pcl.wende_sommer_offset_an(effektive_config)
        # Der Sommer-Modus kann tageelang aktiv sein - ohne Deduplizierung
        # loggte diese Zeile im 10-s-Takt durchgehend mit.
        _debug_once(
            "sommer_modus",
            f"Sommer-Modus aktiv: CalcStart-Soll {effektive_config.calculated_start.solltemperatur_c:.1f}C, "
            f"PV-Ausschaltpunkte "
            f"{', '.join(f'{r.name}:{r.ausschalten_bei_c:.0f}C' for r in effektive_config.pv_regeln)}",
        )

    return effektive_config


def _nachtsperre_kwargs(effektive_config, learning_engine=None):
    """Nachtsperre aus der Config als update-Kwargs (oder leer).

    Liefert die Kwargs nur, wenn die Lernengine die Parameter kennt
    (Signaturpruefung), damit Test-Fakes ohne diese Parameter nicht mit
    TypeError brechen. Ohne Config-Werte gilt in der Engine 19-8.
    """
    kwargs = {}
    sicherheit = getattr(effektive_config, "sicherheit", None)
    start = getattr(sicherheit, "nachtsperre_start", None)
    ende = getattr(sicherheit, "nachtsperre_ende", None)
    if start is None and ende is None:
        return kwargs
    if learning_engine is not None:
        try:
            import inspect
            params = inspect.signature(learning_engine.update).parameters
        except (TypeError, ValueError):
            return kwargs
        if "nachtsperre_start" not in params or "nachtsperre_ende" not in params:
            return kwargs
    if start is not None:
        kwargs["nachtsperre_start"] = int(start)
    if ende is not None:
        kwargs["nachtsperre_ende"] = int(ende)
    return kwargs


def _start_korrektur_kwargs(learning_engine, aktiv: bool):
    """Uebergibt das Start-Korrektur-Flag nur an kompatible Engines."""
    if learning_engine is None:
        return {}
    try:
        import inspect
        params = inspect.signature(learning_engine.update).parameters
    except (TypeError, ValueError):
        return {}
    if "start_korrektur_aktiv" not in params and not any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    ):
        return {}
    return {"start_korrektur_aktiv": bool(aktiv)}


def _hole_gelernte_werte(
    state,
    learning_engine,
    temp_dict,
    effektive_config,
    pv_leistung,
    forecast_today_wh,
    hourly_forecast_watt,
    pv_flaeche,
    now_local,
    planned_date,
):
    """Aktualisiert die Lernengine und liest alle gelernten Werte (Refactoring 11/2026).

    Ausgelagert aus `determine_mode_and_setpoints`. Der Block war ein
    klar abgrenzbarer Teil des Monolithen: `learning_engine.update(...)` plus
    alle `get_learned_*`-Abfragen.

    Rueckgabe (14 Werte):
    (gelernte_rate_unten, gelernte_rate_gesamt, gelernte_zielzeit,
     gelerntes_abendfenster, gelernte_zapfmenge_l, zapf_vorhaltung_k,
     fc_ratio, surplus_profil, recent_usage_events,
     start_korrektur_mittag, start_korrektur_abend,
     speicher_leistung_faktor, boiler_max_fuehler,
     gelernte_mittag_zielzeit)
    """
    if learning_engine is None:
        # BUGFIX (22.10.2026): Auch ohne Lernengine belegt definieren -
        # sonst bricht der Aufrufer mit UnboundLocalError ab.
        return (None, None, None, None, 0.0, 0.0, 1.0, None, [], 0.0, 0.0, 1.0, "unten", None)

    # --- Zapfmenge + Vorhaltung VOR update() bestimmen (#1) ---
    # Die Vorhaltung gehoert in den Sollwert, gegen den am Zyklus-Ende die
    # Ziel-Verfehlung gemessen wird. Ohne sie wuerde ein Lauf, der das
    # ERHOEHTE Ziel (Soll + Vorhaltung) normal erreicht, faelschlich als
    # "zu frueh" gelten und den Start nach hinten korrigieren.
    gelernte_zapfmenge_l = 0.0
    zapf_vorhaltung_k = 0.0
    _zapf_wochentag = now_local.weekday()
    _get_menge = getattr(
        learning_engine, "get_learned_zapfmenge_je_wochentag", None)
    if callable(_get_menge):
        try:
            gelernte_zapfmenge_l = float(_get_menge(_zapf_wochentag) or 0.0)
        except (TypeError, ValueError):
            gelernte_zapfmenge_l = 0.0
    else:
        _get_menge = getattr(learning_engine, "get_learned_zapfmenge_l", None)
        if callable(_get_menge):
            try:
                gelernte_zapfmenge_l = float(_get_menge(peak=True) or 0.0)
            except (TypeError, ValueError):
                gelernte_zapfmenge_l = 0.0
    _cfg_menge = getattr(getattr(learning_engine, "data", None), "config", None)
    # Konsistenz: Volumen/Kaltwasser aus EINER Quelle (WP-Config
    # boiler_modell); Fallback auf die synchronisierten Engine-Werte.
    _bm = getattr(effektive_config, "boiler_modell", None)
    _vol_l = float(
        getattr(_bm, "volumen_l", 0.0)
        or getattr(_cfg_menge, "speicher_volumen_l", 0.0) or 0.0)
    _kalt_c = float(
        getattr(_bm, "kaltwasser_c", None)
        if getattr(_bm, "kaltwasser_c", None) is not None
        else getattr(_cfg_menge, "kaltwasser_c", 10.0) or 10.0)
    _calc_soll_basis = float(
        getattr(effektive_config.calculated_start, "solltemperatur_c", 0.0)
        or getattr(effektive_config.abweichung, "solltemperatur_c", 42.0))
    # #6: Etappenspezifisches Soll. Weicht das Ziel der Etappe (z. B. "Mittag"
    # mit 40 C) vom Basis-Soll ab, wird die Ziel-Verfehlung gegen das ETAPPEN-
    # Soll gemessen - sonst waere die Messung bei abweichenden Etappenzielen
    # systematisch daneben. Die Zuordnung erfolgt ueber den Regelnamen
    # ("CalcStart-Mittag" -> Etappe "Mittag").
    _lauf_regel = (getattr(state.control, "_lauf_start_regel", None) or "")
    # Zielkriterium der Etappe (Review 14.12.2026): Konfigurierte Etappen
    # enden an ihrem NUTZVOLUMEN (Mittag 150 l, Abend 120 l ab 40 C), nicht
    # an "alle drei Fuehler >= Soll". Die Lernengine muss das wissen, sonst
    # wertet sie jeden planmaessig beendeten Lauf als Ziel-Verfehlung
    # (unten ist am Etappenende regulaer kuehler als 41 C) und treibt die
    # Start-Korrektur bis an den +45-min-Anschlag (Betriebslog "+43min").
    _calc_ziel = None
    if _lauf_regel:
        for _et in getattr(effektive_config.calculated_start, "etappen", None) or []:
            _ename = str(getattr(_et, "name", "") or "").strip().lower()
            if _ename and _ename in _lauf_regel.lower():
                _calc_soll_basis = float(
                    getattr(_et, "solltemperatur_c", _calc_soll_basis))
                _nv = getattr(_et, "nutzbares_volumen_l", None)
                if (
                    isinstance(_nv, (int, float))
                    and not isinstance(_nv, bool)
                    and float(_nv) > 0.0
                ):
                    _calc_ziel = {
                        "nutzvolumen_l": float(_nv),
                        "fuehler": str(getattr(_et, "temperaturfuehler", "") or ""),
                        "volumen_l": float(_vol_l or 0.0),
                        "nutztemp_c": float(
                            getattr(_bm, "nutztemp_c", None) or 40.0),
                    }
                break
    if gelernte_zapfmenge_l > 0 and _vol_l > 0:
        # Waermebilanz mit demselben wirksamen CalcStart-Soll wie die
        # Start-Korrektur, inklusive Etappen- und Modus-Offsets.
        zapf_vorhaltung_k = (
            gelernte_zapfmenge_l * (_calc_soll_basis - _kalt_c)
            / (1.163 * _vol_l)
        )
    # #1: Soll INKL. Vorhaltung - Grundlage der Ziel-Verfehlungsmessung.
    _calc_soll_eff = (_calc_soll_basis + max(0.0, zapf_vorhaltung_k)) or None
    sondermodus = bool(
        getattr(state, "bademodus_aktiv", False)
        or getattr(state, "urlaubsmodus_aktiv", False)
        or getattr(state, "sommer_modus_aktiv", False)
    )

    learning_engine.update(
        now=pcl._now_for_state(state),
        temp_dict=temp_dict,
        compressor_is_on=state.control.kompressor_ein,
        # Konsistenz: Nachtsperre aus der Config statt hart 19-8 in der
        # Lernengine (Komfort-Verletzungen). Aeltere Test-Fakes ohne
        # diese Parameter wuerden TypeError werfen - daher defensiv
        # ueber einen Helper mit Fallback.
        **_nachtsperre_kwargs(effektive_config, learning_engine),
        feedin_watt=pv_leistung,
        # Die Kalibrierung braucht die ERZEUGTE Energie, nicht den Export
        # und nicht den Wechselstromausgang. `pv_acpower` ist Haus + Netz
        # (nachts ~250 W trotz fehlender Sonne); die Erzeugung steht in
        # `state.solar.pv_erzeugung` (powerdc1 + powerdc2).
        #
        # Befund 20.10.2026: `pv_erzeugung_watt` wurde hier NIE
        # uebergeben. Die Lernengine fiel deshalb auf `pv_acpower`
        # zurueck und zaehlte den Hausverbrauch als Erzeugung. Der
        # Quotient blieb dauerhaft zu klein (im Winter 0,3 - also am
        # unteren Klemmwert) und die Prognose wurde systematisch
        # pessimistisch bewertet: das PV-Fenster endete zu frueh und
        # die Regel wartete vergeblich auf PV.
        pv_acpower_watt=getattr(state.solar, "acpower", None),
        pv_erzeugung_watt=getattr(state.solar, "pv_erzeugung", None),
        soc=getattr(state.solar, "soc", None),
        # Konsistenz: Kaltwasser/Volumen aus boiler_modell synchronisieren.
        kaltwasser_c=_kalt_c,
        speicher_volumen_l=_vol_l,
        forecast_today_wh_qm=forecast_today_wh,
        forecast_hourly_wh=hourly_forecast_watt,
        pv_array_size_qm=pv_flaeche,
        # BUGFIX (21.10.2026): Der echte Hausverbrauch fuer die
        # Tagesbilanz. Ohne ihn berechnete die Lernengine den
        # Tagesverbrauch als "Erzeugung minus Einspeisung" - das
        # erfasst nur den Sonnentag; die naechtlichen ~4400 Wh
        # fehlten (gemessen: 5200 statt 9600 Wh/Tag).
        hausverbrauch_watt=getattr(state.solar, "hausverbrauch", None),
        # BUGFIX (21.10.2026): Das Stundenprofil misst den
        # HAUSVERBRAUCH (nicht die Einspeisung). Ohne dieses
        # Flag wuerde weiterhin die Einspeisung gesampelt -
        # die ist nachts 0 und beschreibt den PV-Ueberschuss,
        # nicht das Haushaltsmuster.
        hausverbrauch_stunden_profil=True,
        # Start-Korrektur: Der CalcStart-Sollwert INKL. Zapf-Vorhaltung ist die
        # Grundlage, um am Zyklus-Ende zu werten, ob das Ziel (alle drei
        # Fuehler) erreicht wurde (#1). Ohne ihn bleibt die Korrektur neutral.
        calcstart_soll_c=_calc_soll_eff,
        # Etappen-Ziel (Nutzvolumen) fuer die Start-Korrektur - siehe oben.
        calcstart_ziel=_calc_ziel,
        # Start-Regel des laufenden Zyklus - nur CalcStart-Laeufe zaehlen fuer
        # die Start-Korrektur (keine Legionellen-/PV-/Netz-Laeufe).
        lauf_start_regel=getattr(state.control, "_lauf_start_regel", None),
        **_start_korrektur_kwargs(learning_engine, not sondermodus),
    )
    gelernte_rate_unten = learning_engine.get_learned_heating_rate(
        now_local.month, "unten"
    )
    gelernte_rate_gesamt = learning_engine.get_learned_heating_rate(
        now_local.month, "gesamt"
    )
    # Nr. 7: Zielzeit tagtyp-spezifisch (Wochentag des Zieltages).
    _ziel_datum_th = planned_date if isinstance(planned_date, date) else now_local.date()
    try:
        gelernte_zielzeit = learning_engine.get_learned_target_hour(
            _ziel_datum_th.weekday())
    except TypeError:
        gelernte_zielzeit = learning_engine.get_learned_target_hour()
    # Mittags-Zapfzeit analog (12.12.2026): eigener Kanal, defensiv wie
    # der Abend - alte Engines/Fakes ohne die Methode liefern None
    # (CalcStart-Mittag faellt dann auf die Etappen-Zielzeit 12:00 zurueck).
    gelernte_mittag_zielzeit = None
    _get_mittag = getattr(
        learning_engine, "get_learned_mittag_target_hour", None)
    if callable(_get_mittag):
        try:
            gelernte_mittag_zielzeit = _get_mittag(
                _ziel_datum_th.weekday())
        except TypeError:
            try:
                gelernte_mittag_zielzeit = _get_mittag()
            except Exception:
                gelernte_mittag_zielzeit = None
        except Exception:
            gelernte_mittag_zielzeit = None
    # (Zapfmenge + Vorhaltung wurden bereits VOR update() berechnet - #1.)
    # Defensiv: aeltere Lern-Engines/Fakes kennen die Methoden evtl.
    # nicht -> dann neutral bleiben (Ratio 1.0 / kein Profil).
    _get_fenster = getattr(learning_engine, "get_learned_evening_window", None)
    # Abendfenster tagtyp-getrennt (Wochentag des Zieltages), wie bei
    # Zielzeit/Morgenfenster; alte Fakes fallen auf den Aufruf ohne
    # Parameter zurueck.
    gelerntes_abendfenster = None
    if callable(_get_fenster):
        try:
            gelerntes_abendfenster = _get_fenster(
                wochentag=_ziel_datum_th.weekday())
        except TypeError:
            gelerntes_abendfenster = _get_fenster()
    _ratio_getter = getattr(learning_engine, "get_forecast_ratio", None)
    fc_ratio = _ratio_getter() if callable(_ratio_getter) else 1.0
    _profil_getter = getattr(learning_engine, "get_surplus_profile_with_forecast", None)
    # BUGFIX (21.10.2026): Das Profil wird fuer den Wochentag und die
    # Jahreszeit des ZIELTAGES geholt, nicht als Mittel ueber alle
    # Tage. Der Hausverbrauch unterscheidet sich stark (gemessen:
    # Werktag 1800 W gegen Wochenende 400 W in derselben Stunde).
    # Ohne Trennung rechnete der CalcStart 6,7 h Heizzeit statt
    # 2,9 h (Werktag) bzw. 0,7 h (Wochenende).
    _profil_kw = {}
    _ziel_datum = planned_date if isinstance(planned_date, date) else now_local.date()
    _wd_getter = getattr(learning_engine, "get_surplus_profile", None)
    if callable(_wd_getter):
        try:
            _profil_kw = {
                "wochentag": _ziel_datum.weekday(),
                "saison": saison_von_datum(_ziel_datum),
            }
        except (TypeError, ValueError):
            _profil_kw = {}
    if callable(_profil_getter):
        try:
            surplus_profil = _profil_getter(
                forecast_today_wh_qm=forecast_today_wh,
                forecast_hourly_wh=hourly_forecast_watt,
                **_profil_kw,
            )
        except TypeError:
            # Aeltere Lernengine ohne die neuen Parameter
            surplus_profil = _profil_getter(
                forecast_today_wh_qm=forecast_today_wh,
                forecast_hourly_wh=hourly_forecast_watt,
            )
    else:
        surplus_profil = None
    _usage_getter = getattr(learning_engine, "get_recent_usage_events", None)
    # Fenster aus der Config statt Magic Number 2. Zusaetzlich filtert
    # get_recent_usage_events() bereits kompensierte Zapfungen heraus
    # (Ereignis vor dem letzten Heizzyklus) - der Abzug verfrueht den
    # Start also nicht mehr ueber Stunden.
    _nutzungsfenster = float(
        getattr(effektive_config.calculated_start, "nutzung_fenster_h", 2.0)
    )
    recent_usage_events = (
        _usage_getter(hours=_nutzungsfenster) if callable(_usage_getter) else []
    )
    # Start-Korrektur (adaptiv, EWMA): zwei Werte je Tagtyp - Mittag + Abend (#3).
    # Defensiv: aeltere Lern-Engines/Fakes kennen die Methode evtl. nicht.
    start_korrektur_mittag = 0.0
    start_korrektur_abend = 0.0
    _sk_getter = getattr(learning_engine, "get_start_korrektur_min", None)
    if callable(_sk_getter):
        # Nr. 8: now uebergeben, damit Reset/Age-Decay mit der echten
        # (simulierten) Zeit laufen statt mit dem Systemdatum.
        def _sk(wd, etappe_name):
            try:
                return float(_sk_getter(wd, etappe_name, now=now_local) or 0.0)
            except TypeError:
                return float(_sk_getter(wd, etappe_name) or 0.0)
        try:
            start_korrektur_mittag = _sk(now_local.weekday(), "Mittag")
        except (TypeError, ValueError):
            start_korrektur_mittag = 0.0
        try:
            start_korrektur_abend = _sk(now_local.weekday(), "Abend")
        except (TypeError, ValueError):
            start_korrektur_abend = 0.0
    # Nr. 5: Online-gelernter Leistungsfaktor des Speichermodells.
    speicher_leistung_faktor = 1.0
    try:
        _faktor = float(
            getattr(getattr(learning_engine, "data", None),
                    "speicher_leistung_faktor", 1.0) or 1.0)
        if _faktor > 0:
            speicher_leistung_faktor = _faktor
    except (TypeError, ValueError, AttributeError):
        speicher_leistung_faktor = 1.0
    # Produktiver Boiler-Max-Referenzfuehler aus der Config.
    try:
        boiler_max_fuehler = str(
            getattr(getattr(effektive_config, "sicherheit", None),
                    "boiler_max_fuehler", "unten") or "unten")
    except (TypeError, ValueError, AttributeError):
        boiler_max_fuehler = "unten"
    return (
        gelernte_rate_unten, gelernte_rate_gesamt, gelernte_zielzeit,
        gelerntes_abendfenster, gelernte_zapfmenge_l, zapf_vorhaltung_k,
        fc_ratio, surplus_profil, recent_usage_events,
        start_korrektur_mittag, start_korrektur_abend,
        speicher_leistung_faktor, boiler_max_fuehler,
        gelernte_mittag_zielzeit,
    )


def _berechne_pv_fenster(
    state,
    effektive_config,
    learning_engine,
    surplus_profil,
    fc_ratio,
    now_local,
    hourly_forecast_watt,
):
    """Berechnet das PV-Fenster und das Quellen-Gate (Refactoring 11/2026).

    Ausgelagert aus `determine_mode_and_setpoints`. Rueckgabe:
    (pv_fenster_stunde, pv_fenster_aktiv, pv_quelle_erlaubt,
    pv_fenster_reserve_h)
    """
    fc_forecast_cfg = getattr(effektive_config, "forecast", None)
    # `pv_fenster_aktiv` ist der MASTER-SCHALTER aus der Config: er sagt nur,
    # OB das PV-Fenster-Gate ueberhaupt benutzt wird. Er sagt NICHT, ob wir
    # gerade IM Fenster sind.
    pv_fenster_aktiv = bool(getattr(fc_forecast_cfg, "pv_fenster_aktiv", True))
    pv_fenster_min_w = float(
        getattr(fc_forecast_cfg, "pv_fenster_min_w", 300.0) or 300.0
    )
    pv_fenster_reserve_h = (
        float(getattr(fc_forecast_cfg, "pv_fenster_reserve_min", 30.0) or 0.0) / 60.0
    )
    # BUGFIX (21.10.2026): Die gelernten Stunden-Korrekturfaktoren
    # werden auf die Prognose angewendet. Die Prognose allein sagt
    # nicht, ZU WELCHER TAGESZEIT sie danebenliegt - das weiss nur
    # die Lernengine. Ohne diese Korrektur endet das PV-Fenster zu
    # spaet, wenn die Prognose am Nachmittag zu optimistisch ist: die
    # Steuerung wartet dann auf PV, das nie kommt.
    stunden_korrektur = {}
    _korr_getter = getattr(learning_engine, "get_stunden_korrekturfaktor", None)
    if callable(_korr_getter):
        try:
            stunden_korrektur = _korr_getter() or {}
        except (TypeError, ValueError):
            stunden_korrektur = {}
    hourly_korrigiert = None
    if hourly_forecast_watt and stunden_korrektur:
        hourly_korrigiert = {}
        for h, w in hourly_forecast_watt.items():
            try:
                hh = int(h)
            except (TypeError, ValueError):
                continue
            f = float(stunden_korrektur.get(hh, 1.0) or 1.0)
            hourly_korrigiert[hh] = float(w) * f
    jetzt_stunde = now_local.hour + now_local.minute / 60.0
    # BUGFIX (21.10.2026): Das Fenster bewertet den UEBERSCHUSS
    # (Erzeugung minus Hausverbrauch), nicht die Brutto-Erzeugung.
    # Das gelernte Haushaltsprofil liefert den Verbrauch je Stunde.
    # Konsistenz: Liegen stundenscharfe Korrekturfaktoren vor, ersetzen
    # sie den globalen fc_ratio im Fenster - sonst wuerde dieselbe
    # Prognoseabweichung zweimal korrigiert (Stundenfaktor UND
    # Tagesfaktor). Ohne Stundenfaktoren bleibt fc_ratio wirksam.
    _fc_fenster = 1.0 if hourly_korrigiert else fc_ratio
    fenster = pv_fenster_ueberschuss(
        hourly_korrigiert or hourly_forecast_watt,
        jetzt_stunde, pv_fenster_min_w, _fc_fenster,
        haushalt_profil=surplus_profil,
    )
    pv_fenster_stunde = fenster[0] if fenster else None
    # Die Lage, die das Quellen-Gate braucht: PV zaehlt nur dann als Quelle,
    # wenn wir noch IN einem PV-Fenster sind.
    #
    # WICHTIG: "keine Stundenprognose" und "Fenster geschlossen" sind
    # verschiedene Zustaende. Ohne Prognose (z. B. Forecast veraltet ->
    # `_set_stale_forecast` setzt `forecast_hourly_wm2` auf None) kennt die
    # Steuerung das Fenster nicht - dann bleibt das Gate INAKTIV (fail-open),
    # sonst wuerde die Heizung grundlos blockiert.
    pv_fenster_bekannt = hourly_forecast_watt is not None
    pv_fenster_zu = bool(
        pv_fenster_aktiv and pv_fenster_bekannt and pv_fenster_stunde is None
    )
    # BEFUND 10.11.2026 (Log 14:47): Die Prognose schloss das Fenster
    # ("heute keine Stunde mehr >= 300 W"), waehrend die Anlage real 5.285 W
    # lieferte. Weil zusaetzlich die Batterie lud (Einspeisung 0 W), fand
    # KEINE Regel eine erneuerbare Quelle: Abweichung wartete wegen des
    # Schichtungs-Starts (oben 43 C), AdaptivePV/CalcStart warteten auf PV -
    # der Speicher blieb bei oben 43 / unten 33 C kalt.
    # Die Messung ist die Wahrheit: liefert die Anlage deutlich PV-Leistung,
    # gilt das Gate als offen. Die Schwelle ist bewusst hoeher als
    # `pv_fenster_min_w` (300 W), damit der Eigenverbrauch des Hauses
    # gedeckt ist und nicht die Nachtabschaltung ausgehebelt wird.
    _mess_min_w = float(
        getattr(fc_forecast_cfg, "pv_fenster_messung_min_w", 1000.0) or 0.0
    )
    _pv_ist = getattr(getattr(state, "solar", None), "pv_erzeugung", None)
    if pv_fenster_zu and pv_fenster_messung_oeffnet(_pv_ist, _mess_min_w):
        pv_fenster_zu = False
        if check_log_throttle(state, "log_pv_fenster_messung", interval_minutes=15):
            logging.info(
                f"PV-Fenster: Prognose geschlossen, aber Anlage liefert "
                f"{float(_pv_ist):.0f}W (>= {_mess_min_w:.0f}W) -> Gate offen "
                f"(Messung schlaegt Prognose)"
            )
    pv_quelle_erlaubt = not pv_fenster_zu
    try:
        state.control.pv_fenster_stunde = pv_fenster_stunde
        state.control.pv_fenster_watt = fenster[1] if fenster else None
        state.control.pv_fenster_aktiv = pv_fenster_aktiv
        state.control.pv_fenster_ausserhalb = pv_fenster_zu
    except AttributeError:
        pass
    if check_log_throttle(state, "log_pv_fenster", interval_minutes=15):
        if hourly_forecast_watt is None:
            logging.info(
                "PV-Fenster: keine Stundenprognose verfuegbar - Gate inaktiv"
            )
        elif pv_fenster_stunde is None:
            logging.info(
                f"PV-Fenster: heute keine Stunde mehr >= {pv_fenster_min_w:.0f}W "
                f"(kalibriert x{fc_ratio:.2f}, jetzt {jetzt_stunde:.2f}h) "
                f"-> ausserhalb; PV zaehlt nicht mehr als Quelle"
            )
        else:
            start_bis = float(pv_fenster_stunde) + 1.0 - pv_fenster_reserve_h
            logging.info(
                f"PV-Fenster: letzte Stunde >= {pv_fenster_min_w:.0f}W = "
                f"{int(pv_fenster_stunde):02d}:00 "
                f"({fenster[1]:.0f}W kalibriert, jetzt {jetzt_stunde:.2f}h) "
                f"-> Start bis {int(start_bis):02d}:{int((start_bis % 1) * 60):02d}"
            )
    return pv_fenster_stunde, pv_fenster_aktiv, pv_quelle_erlaubt, pv_fenster_reserve_h

