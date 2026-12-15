"""CalcStart-Regel (berechneter Start fuer gelernte Zapf-Zeit).

Ausgelagert aus priority_control.py. Re-Export in priority_control.py.
"""
from typing import Optional, Dict, List

from rule_types import RegelErgebnis
from constants import DEFAULT_KALTWASSER_C, DEFAULT_SPEICHER_VOLUMEN_L
from json_config import CalculatedStartConfig
from regel_helpers import _debug_once, _energiequelle_mit_grund, _etappen_plan, _is_nachtsperre, _mittagstief_stunden, _parse_sensor, _uhr_text, calcstart_nachtsperre_konflikt, calcstart_wirksame_zielzeit

def evaluate_calculated_start(
    calc_cfg: CalculatedStartConfig,
    temp_dict: Dict[str, Optional[float]],
    now_hour: int,
    now_minute: int,
    nachtsperre_start: int = 19,
    nachtsperre_ende: int = 8,
    forecast_wh_qm: Optional[float] = None,
    learned_heating_rate_unten: Optional[float] = None,
    learned_heating_rate_gesamt: Optional[float] = None,
    learned_target_hour: Optional[float] = None,
    # Gelernte MITTAGS-Zapfzeit (12.12.2026): eigener Kanal wie der
    # Abend. None = keine verlaessliche Mittags-Lernung -> Etappen-
    # Rueckfall (12:00) ohne Vorlauf-Abzug.
    learned_mittag_target_hour: Optional[float] = None,
    feedin_watt: float = 0.0,
    soc: Optional[float] = None,
    fc_ratio: float = 1.0,
    surplus_profile: Optional[Dict[str, float]] = None,
    recent_usage_events: Optional[List[Dict]] = None,
    pv_acpower: Optional[float] = None,
    battery_power: Optional[float] = None,
    solar_stale: bool = False,
    pv_fenster_stunde: Optional[float] = None,
    pv_fenster_aktiv: bool = True,
    pv_quelle_erlaubt: bool = True,
    pv_fenster_reserve_h: float = 0.5,
    # BUGFIX (22.10.2026): Zapfungs-Vorhaltung.
    #
    # Aus der gelernten Zapfungsmenge laesst sich berechnen, wie viel
    # der Speicher nach der Zapfung kalt ist:
    #     dT = Q * (T_speicher - T_kaltwasser) / (rho * c_p * V_speicher)
    # Beispiel (Live-Fall 15.10.2026): 150 l aus einem 300-l-Speicher
    # mit 42 C, Kaltwasser 10 C -> der Speicher verliert ca. 5,7 K.
    # Ohne diese Vorhaltung bleibt "unten" nach der Zapfung kalt - die
    # WP kann den Speicher von unten nicht mehr fuellen (oben ist voll).
    zapf_vorhaltung_k: float = 0.0,
    zapfmenge_l: float = 0.0,
    speicher_volumen_l: float = DEFAULT_SPEICHER_VOLUMEN_L,
    kaltwasser_c: float = DEFAULT_KALTWASSER_C,
    # Aufteilung in Mittag und Abend (Nutzerwunsch).
    name_override: Optional[str] = None,
    target_uhr_override: Optional[int] = None,
    etappen_filter: Optional[List[str]] = None,
    # Start-Korrektur (nicht lernend, aus der Lernengine): wiederholte
    # Ziel-Verfehlungen -> positiv (frueher), zu viele "zu frueh"-Laeufe ->
    # negativ (spaeter). Bereits in der Engine geklemmt.
    start_korrektur_min: float = 0.0,
    # #2: Monat fuer die saisonale Modellwahl der Etappenrechnung.
    now_month: Optional[int] = None,
    # Netz-Fallback pro Etappe; None = globaler Config-Wert.
    netz_fallback_ab_uhr_override: Optional[int] = None,
    # Nr. 5: Online-gelernter Leistungsfaktor des Speichermodells.
    speicher_leistung_faktor: float = 1.0,
    # Produktiver Boiler-Max-Referenzfuehler (sicherheit.boiler_max_fuehler).
    boiler_max_fuehler: str = "unten",
    # Boiler-Modell (12.12.2026): Volumen/Nutztemp aus wp.boiler_modell
    # statt hart 300 l / 40 C in der Etappen-Simulation. None = Defaults.
    boiler_volumen_l: Optional[float] = None,
    boiler_nutztemp_c: Optional[float] = None,
    # Laufzustand fuer die Nach-Zielzeit-Hysterese (12.12.2026): Kompressor
    # laeuft bereits und wurde von genau dieser Regel gestartet.
    kompressor_ein: bool = False,
    lauf_start_regel: Optional[str] = None,
) -> RegelErgebnis:
    """
    Berechnete-Startzeit-Regel: Schaltet rechtzeitig vor der Zielzeit ein.

    Berechnet aus Temperaturdifferenz und Heizrate die benötigte Zeit.
    Wenn die verbleibende Zeit knapp wird -> einschalten.

    ``pv_fenster_stunde`` (Nutzerfrage 18.10.2026): letzte Stunde mit
    erwarteter PV ueber der Schwelle, aus der stuendlichen Prognose. Der
    Spaetest-Start wird dann auf ``Fensterende - pv_fenster_reserve_min``
    vorgezogen, damit der Lauf noch aus PV gedeckt ist; ohne diesen Wert
    (keine Prognose) bleibt das Verhalten unveraendert.

    ``pv_fenster_aktiv`` = Master-Schalter der Fensterlogik (Config).
    ``pv_quelle_erlaubt`` = ob die PV-Momentanmessung gerade als Quelle
    zaehlen darf (False = ausserhalb des Fensters).
    """
    _name = name_override if name_override is not None else "CalcStart"
    _target_uhr = target_uhr_override if target_uhr_override is not None else calc_cfg.target_uhr

    result = RegelErgebnis(
        name=_name, prioritaet=calc_cfg.prioritaet, aktiv=calc_cfg.aktiv
    )

    if not calc_cfg.aktiv:
        result.grund = "CalcStart-Regel inaktiv"
        return result

    # Nachtsperre: Kein Einschalten waehrend der Sperrzeit
    nachtsperre = _is_nachtsperre(now_hour, nachtsperre_start, nachtsperre_ende)
    if nachtsperre:
        result.aktiv = False
        # Konflikt-Hinweis: Liegt die Zielzeit hinter/innerhalb der Sperre,
        # kann die Regel NIE feuern - das soll im Grund lesbar sein.
        ziel = (
            learned_target_hour
            if learned_target_hour is not None
            else float(_target_uhr)
        )
        tot, _, hinweis = calcstart_nachtsperre_konflikt(
            ziel, nachtsperre_start, nachtsperre_ende
        )
        result.grund = "Nachtsperre aktiv" + (f" | {hinweis}" if tot else "")
        return result

    temp_unten = _parse_sensor(temp_dict, "unten")
    temp_mitte = _parse_sensor(temp_dict, "mitte")
    temp_oben = _parse_sensor(temp_dict, "oben")

    # Der untere Fuehler ist der Referenzpunkt der Zapf-Garantie und zwingend
    # erforderlich. `mittig`/`oben` sind optional: Fällt einer aus, entfaellt
    # nur die Vorwaertssimulation des Speichers; die Regel rechnet dann mit
    # den verbleibenden Fuehlern und gelernten Raten weiter. Das verhindert,
    # dass ein einzelner Sensorausfall die gesamte Komfort-Garantie deaktiviert.
    if temp_unten is None:
        result.aktiv = False
        result.grund = "Sensor 'unten' nicht verfuegbar"
        return result

    # Bereits erreicht? Nur unteren Fuehler pruefen (kaltester Punkt im Boiler)
    # Der obere/mittige Fuehler kann durch Schichtung heiss sein, obwohl
    # die WP noch viel Energie unten reinstecken kann (vor allem bei PV!)
    if temp_unten is not None and temp_unten >= calc_cfg.tmax_c:
        result.einschalten = False
        result.grund = (
            f"CalcStart: Zieltemp {calc_cfg.tmax_c}C unten bereits erreicht -> AUS"
        )
        return result

    # Aktuelle Zeit
    current_time = now_hour + now_minute / 60.0

    # Netz-Fallback-Stunde EINMAL bestimmen: Etappen-Override schlaegt den
    # globalen Wert. Der globale Default bleibt 12, damit ein fehlender
    # Etappenwert nicht ungewollt ab 0 Uhr Netzstrom freigibt.
    try:
        netzfallback_ab_uhr = int(
            netz_fallback_ab_uhr_override
            if netz_fallback_ab_uhr_override is not None
            else getattr(calc_cfg, "netz_fallback_ab_uhr", 12)
        )
    except (TypeError, ValueError):
        netzfallback_ab_uhr = 12
    netzfallback_ab_uhr = max(0, min(23, netzfallback_ab_uhr))

    # BEFUND 04.10.2026: Die Zielzeit wird ZWEIMAL bestimmt, und die beiden
    # Stellen unterschieden sich:
    #   * hier (Nachtsperre-Hinweis) und in allen folgenden Rechnungen
    #     `ziel_uhr` - die GELERNTE Zielzeit (Default 17:00),
    #   * in der Abbruchbedingung "Nach Zielzeit" dagegen die KONFIGURIERTE
    #     `calc_cfg.target_uhr`.
    # Nachgerechnet mit gelernter Abend-Zielzeit 18:30 und konfiguriert
    # 17:00: ab 17:00 meldete die Regel "Nach Zielzeit" und war damit tot -
    # genau waehrend der Zeit, fuer die die Zapfgarantie stehen soll. Die
    # Regel selbst hatte vorher (16:45) noch "Puffer reicht -> warte"
    # entschieden, weil sie auf die 18:30-Zielzeit rechnete.
    #
    # Umgekehrt erzwingt eine zu FRUEH gelernte Zielzeit (14:00) von 11:00
    # bis 17:00 durchgehend "ZU SPAET! -> EIN (Notfall)".
    #
    # Die Zielzeit wird deshalb genau einmal bestimmt und fuer alles
    # verwendet - Abbruch, Restzeit und Meldungen.
    #
    # BEFUND 09.11.2026: Mit den getrennten Regeln CalcStart-Mittag und
    # CalcStart-Abend gewann hier IMMER `learned_target_hour` - die gelernte
    # ABEND-Zapfzeit (Default 17:00) - auch fuer den Mittag. Im else-Zweig
    # wurde zusaetzlich `calc_cfg.target_uhr` statt `_target_uhr` verwendet,
    # sodass `target_mittag_uhr` NIE ankam. Folge im Betriebslog: beide
    # Regeln meldeten wortgleich "bis 12:00" (aus der Etappenwahl) und
    # starteten mit demselben Ziel.
    #
    # Jetzt gilt: Hat der Aufrufer die Regel einer Etappe zugeordnet
    # (`target_uhr_override`), ist seine Zielzeit die Grundlage. Die
    # gelernte Zapfzeit korrigiert nur die Abend-Regel - dort liegt die
    # gelernte Zapfung (Befund 04.10.2026).
    # Quelle der wirksamen Zielzeit fuer Diagnose/Meldung festhalten.
    # BUGFIX 12.12.2026 (Log 13:54): CalcStart-Mittag meldete
    # "12:00 gelernt, konfiguriert 12:00", obwohl die 12:00 die
    # konfigurierte Etappen-Zielzeit ist und die gelernte Abend-Zapfzeit
    # fuer den Mittag bewusst NICHT gilt. Die Quelle wird deshalb hier
    # einmal bestimmt - dieselbe Entscheidung wie fuer `ziel_uhr`.
    # Ziel-Vorlauf vor der gelernten Zapfzeit (12.12.2026, Nutzerentscheid):
    # Die gelernte Zapfzeit ist der erwartete Zapfzeitpunkt - der Speicher
    # muss aber schon VORHER warm sein, weil die echte Zapfung vom
    # Mittelwert abweichen kann (Streuung) und die Heizzeit eine Schaetzung
    # ist. Wirksame Zielzeit = Zapfzeit - ziel_vorlauf_h (Default 1 h).
    # Der Abzug gilt NUR fuer die verlaesslich gelernte Abend-Zapfzeit
    # (das Qualitaets-Gate sitzt in der LearningEngine; hier kommt nur ein
    # gepruefter Wert oder None an) - die konfigurierte Rueckfall-Zielzeit
    # bleibt unverändert. 0 = kein Abzug (altes Verhalten).
    try:
        _ziel_vorlauf_h = max(0.0, float(
            getattr(calc_cfg, "ziel_vorlauf_h", 1.0) or 0.0))
    except (TypeError, ValueError):
        _ziel_vorlauf_h = 1.0
    # Zeigt die Meldung die Zapfzeit + Vorlauf statt nur der Zielzeit?
    # Je Etappe der eigene Zapfzeit-Kanal (12.12.2026): -Abend nutzt die
    # Abend-Zapfzeit, -Mittag die Mittags-Zapfzeit. Ohne Etappen-Zuordnung
    # (Direktaufruf) gilt der Abend-Kanal wie bisher.
    _zapf_txt = ""
    _zapfwert = None
    if _name.endswith("-Mittag"):
        _zapfwert = learned_mittag_target_hour
    elif _name.endswith("-Abend"):
        _zapfwert = learned_target_hour
    else:
        _zapfwert = learned_target_hour
    if target_uhr_override is not None:
        ziel_uhr = float(_target_uhr)
        ziel_uhr_quelle = "konfiguriert"
        if _zapfwert is not None and (
            _name.endswith("-Abend") or _name.endswith("-Mittag")
        ):
            ziel_uhr = max(0.0, float(_zapfwert) - _ziel_vorlauf_h)
            ziel_uhr_quelle = "gelernt"
            if _ziel_vorlauf_h > 0.0:
                _zapf_txt = (
                    f" (Zapfzeit {_uhr_text(float(_zapfwert))} "
                    f"minus {_ziel_vorlauf_h:g}h Vorlauf)"
                )
    else:
        if _zapfwert is not None:
            ziel_uhr = max(0.0, float(_zapfwert) - _ziel_vorlauf_h)
            ziel_uhr_quelle = "gelernt"
            if _ziel_vorlauf_h > 0.0:
                _zapf_txt = (
                    f" (Zapfzeit {_uhr_text(float(_zapfwert))} "
                    f"minus {_ziel_vorlauf_h:g}h Vorlauf)"
                )
        else:
            ziel_uhr = float(calc_cfg.target_uhr)
            ziel_uhr_quelle = "konfiguriert"
    # Fuer regel_dict/Grundtexte: die je Etappe wirksame Zapfzeit.
    _wirksame_zapfzeit = (
        float(_zapfwert) if (_zapfwert is not None and ziel_uhr_quelle == "gelernt")
        else None
    )

    # Befund 11.12.2026: Eine (gelernte) Zielzeit hinter dem
    # Nachtsperren-Beginn macht die Vorheiz-Rechnung falsch - die
    # Regel wartet auf einen Zeitpunkt, den die Sperre nie freigibt
    # (Live: gelernte Abend-Zielzeit 21,25 Uhr bei Sperre ab 19 Uhr,
    # Vorheizen wird um 19:00 Uhr abgeschnitten). Wirksames Ziel =
    # hoechstens der Sperrenbeginn; die urspruengliche Zielzeit
    # bleibt fuer die Diagnose im Grundtext erhalten (s. unten).
    _ziel_uhr_ungekappt = float(ziel_uhr)
    ziel_uhr = calcstart_wirksame_zielzeit(
        float(ziel_uhr), nachtsperre_start, nachtsperre_ende
    )

    # Etappenplan (Nutzerentscheidung 05.11.2026): mehrere Bedarfszeitpunkte,
    # Heizzeit je Etappe per Vorwaertssimulation des kalibrierten Speichers.
    # Die DRINGENDSTE Etappe liefert Zielzeit, Sollwert und Heizzeit; der
    # restliche Entscheidungsweg (PV-Fruehstart, Spaetest-Start, Netz-
    # Fallback, Notfall) bleibt unveraendert.
    # `etappen_filter` sorgt dafuer, dass jede Regel nur ihre eigene Etappe
    # bewertet (Mittag <-> "Mittag", Abend <-> "Abend").
    etappen_plan: List[Dict] = []
    etappen_hours: Optional[float] = None
    # Wirksame Zielzeit VOR dem Etappenplan bestimmen (Review 14.12.2026):
    # Bei einer Einzel-Etappen-Regel (etappen_filter) muessen Anzeige und
    # Entscheidung dieselbe Zielzeit sehen. Vorher rechnete der Plan mit der
    # KONFIGURIERTEN Etappen-Zielzeit (18:00), waehrend die Regel mit der
    # GELERNTEN Zapfzeit minus Vorlauf (17:30) entschied - die WebApp zeigte
    # "Start ... -> 18:00 (gelernt)" und einen zu grossen Puffer.
    _etappen_ziel_override: Optional[float] = None
    if etappen_filter:
        _et_eigene_ziel = None
        for _et in getattr(calc_cfg, "etappen", []) or []:
            if (str(getattr(_et, "name", "")).strip().lower()
                    == str(etappen_filter[0]).lower()
                    and getattr(_et, "ziel_uhr", None) is not None):
                _et_eigene_ziel = float(_et.ziel_uhr)
                break
        if _wirksame_zapfzeit is not None and ziel_uhr_quelle == "gelernt":
            _et_roh = max(0.0, float(_wirksame_zapfzeit) - _ziel_vorlauf_h)
        elif _et_eigene_ziel is not None:
            _et_roh = _et_eigene_ziel
        else:
            _et_roh = float(ziel_uhr)
        _etappen_ziel_override = calcstart_wirksame_zielzeit(
            _et_roh, nachtsperre_start, nachtsperre_ende
        )
    if getattr(calc_cfg, "etappen", None):
        etappen_ziel, etappen_soll, etappen_std, etappen_plan = _etappen_plan(
            calc_cfg, temp_dict, current_time, ziel_uhr,
            boiler_max_c=float(calc_cfg.tmax_c),
            etappen_filter=etappen_filter,
            # BUGFIX 11.11.2026: Das Verbrauchsprofil wird jetzt schon hier
            # gebraucht - der Tief-Aufschlag gehoert in den angezeigten
            # Restpuffer (`puffer_h`). Sonst zeigte die WebApp "Puffer 1.4 h",
            # waehrend die Regel wegen desselben Aufschlags "ZU SPAET" meldete.
            surplus_profile=surplus_profile,
            monat=now_month,
            # Nr. 8: Start-Korrektur gehoert in den Etappenplan (Anzeige =
            # Entscheidung), nicht erst als Aufschlag danach.
            start_korrektur_h=(
                float(start_korrektur_min) / 60.0
                if start_korrektur_min else 0.0
            ),
            # Nr. 5: gelernter Leistungsfaktor des Speichermodells.
            leistung_faktor=float(speicher_leistung_faktor or 1.0),
            # Boiler-Max am produktiven Referenzfuehler pruefen.
            boiler_max_fuehler=str(boiler_max_fuehler or "unten"),
            volumen_l=boiler_volumen_l,
            nutztemp_c=boiler_nutztemp_c,
            ziel_uhr_override=_etappen_ziel_override,
        )
        if etappen_ziel is not None:
            # Hat die gefilterte Etappe eine EIGENE ziel_uhr (Live-Config:
            # Abend = 18.0), ist DIESE die wirksame Zielzeit nur als
            # Rueckfall. Eine VERLAESSLICH gelernte Abend-Zapfzeit
            # (Qualitaets-Gate in der LearningEngine: genug aktuelle,
            # plausible, eng gestreute Abend-Zapfungen) darf sie
            # ueberschreiben - dann meldet die Regel "gelernt". Ohne
            # eigene Etappen-Zielzeit bleibt die oben bestimmte
            # (gelernte bzw. globale) Zeit maßgeblich; die Quelle bleibt.
            _etappen_eigene_ziel = None
            if etappen_filter:
                for _et in getattr(calc_cfg, "etappen", []) or []:
                    if (str(getattr(_et, "name", "")).strip().lower()
                            == str(etappen_filter[0]).lower()
                            and getattr(_et, "ziel_uhr", None) is not None):
                        _etappen_eigene_ziel = float(_et.ziel_uhr)
                        break
            else:
                # Kein Filter: Der Plan hat die dringendste Etappe gewaehlt;
                # hat SIE eine eigene Zielzeit, gilt diese als Rueckfall.
                _dring_name = next(
                    (str(e.get("name", "")).strip().lower()
                     for e in etappen_plan if e.get("dringendste")),
                    None,
                )
                if _dring_name:
                    for _et in getattr(calc_cfg, "etappen", []) or []:
                        if (str(getattr(_et, "name", "")).strip().lower() == _dring_name
                                and getattr(_et, "ziel_uhr", None) is not None):
                            _etappen_eigene_ziel = float(_et.ziel_uhr)
                            break
            if _etappen_eigene_ziel is not None:
                _gelernt_ok = (
                    _wirksame_zapfzeit is not None
                    and ziel_uhr_quelle == "gelernt"
                )
                if _gelernt_ok and _wirksame_zapfzeit is not None:
                    # Ziel-Vorlauf: wirksame Zielzeit = Zapfzeit minus
                    # Vorlauf (s. oben). Der Plan (etappen_plan) wurde
                    # oben schon mit der abgezogenen Zeit gerechnet -
                    # Anzeige und Entscheidung bleiben deckungsgleich.
                    _ziel_roh = max(
                        0.0, float(_wirksame_zapfzeit) - _ziel_vorlauf_h)
                else:
                    _ziel_roh = _etappen_eigene_ziel
                    ziel_uhr_quelle = "konfiguriert"
                    _zapf_txt = ""
            else:
                _ziel_roh = float(etappen_ziel)
            ziel_uhr = calcstart_wirksame_zielzeit(
                _ziel_roh, nachtsperre_start, nachtsperre_ende
            )
            etappen_hours = etappen_std
            if etappen_soll is not None:
                calc_cfg = calc_cfg.model_copy(
                    update={"solltemperatur_c": float(etappen_soll)}
                )

    # BUGFIX (22.10.2026): Zapfungs-Vorhaltung in die Zielzeit einrechnen.
    #
    # Nach einer Zapfung ist der Speicher unten kalt: Q Liter warmes Wasser
    # werden durch dieselbe Menge Kaltwasser ersetzt. Die Waermebilanz:
    #     dT = Q * (T_speicher - T_kalt) / (rho * c_p * V_speicher)
    # Damit das "unten" am Abend warm bleibt, muss der Speicher VOR der
    # Zapfung um genau diesen Betrag wärmer sein.
    #
    # Fühler des Nach-Zielzeit-Fallbacks: die Etappen-Temperaturfuehler-
    # Zuordnung (Mittag=mitte, Abend=unten) gilt auch hier. Bisher mass der
    # Fallback immer "unten" gegen das Etappen-Soll - bei der Mittag-Etappe
    # (Soll 40 C an "mitte") loeste ein kalter Unterbau (unten 31,8 C um
    # 18:19) den Start aus, obwohl mitte (47,7 C) das Mittagsziel laengst
    # erfuellt hatte (Live-Befund 13.12.2026). Ausserhalb einer Etappe gilt
    # wie bisher "unten".
    _fb_fuehler = "unten"
    _fb_temp = temp_unten
    if etappen_filter:
        for _et in getattr(calc_cfg, "etappen", []) or []:
            if str(getattr(_et, "name", "")).strip().lower() == str(etappen_filter[0]).lower():
                _fb_fuehler = str(getattr(_et, "temperaturfuehler", "unten") or "unten").strip().lower()
                break
        if _fb_fuehler == "mitte":
            _fb_temp = temp_mitte if temp_mitte is not None else temp_unten
        elif _fb_fuehler == "oben":
            _fb_temp = temp_oben if temp_oben is not None else temp_unten
    result.temperaturfuehler = _fb_fuehler

    # Noch vor Zielzeit?
    if current_time >= ziel_uhr:
        # Nach Zielzeit ist der Fahrplan erfuellt - bewusst kein genereller
        # Notfall-Start (Vertrag: `test_calcstart_zielzeit.py`; die zu frueh
        # gelernte Zielzeit darf keine Dauerstarts erzwingen). Prio 3: Nur
        # bei deutlichem Defizit unten und freigegebener Quelle bzw.
        # aktiviertem Netzfallback greift unten ein begrenzter Fallback.
        # Die Abweichungs-Regel ist in der ausgelieferten Config
        # deaktiviert und kann diese Luecke sonst nicht schliessen.
        defizit_unten = max(0.0, calc_cfg.solltemperatur_c - _fb_temp)
        mindestdef = float(getattr(calc_cfg, "notfall_mindestdefizit_k", 0.0) or 0.0)
        # Prio 3: Begrenzter Fallback statt nur Hinweistext. Die
        # Abweichungs-Regel ist in der ausgelieferten Config deaktiviert,
        # daher wuerde der alte Hinweis sonst ins Leere zeigen. Starten
        # darf der Fallback nur bei SEHR deutlichem Defizit (>= 8 K oder
        # unten unter der Notfall-Grenze; kleine Restdefizite nach der
        # Zielzeit bleiben bewusst ohne Start, damit eine falsch
        # gelernte Zielzeit keine Dauerstarts erzwingt und die
        # Abweichungs-Regel (Prio 47, wo aktiv) nicht verdeckt wird)
        # UND mit freigegebener Quelle oder aktiviertem Netzfallback.
        _quelle_ok, _quelle_grund = _energiequelle_mit_grund(
            feedin_watt,
            soc,
            getattr(calc_cfg, "pv_einspeisung_min_watt", 50.0),
            getattr(calc_cfg, "soc_min_prozent", 90.0),
            getattr(calc_cfg, "max_netzbezug_watt", -50.0),
            pv_acpower=pv_acpower,
            battery_power=battery_power,
            battery_min_watt=getattr(calc_cfg, "batterie_entladung_min_watt", 50.0),
            solar_stale=solar_stale,
            pv_erlaubt=pv_quelle_erlaubt,
        )
        _netzfallback_ok = (
            bool(getattr(calc_cfg, "netz_fallback_erlaubt", False))
            and now_hour >= netzfallback_ab_uhr
        )
        aktiv_defizit = max(mindestdef, 8.0)
        _notfall_grenze = float(getattr(calc_cfg, "notfall_unten_c", 32.0))
        _sehr_deutlich = (
            defizit_unten >= aktiv_defizit or _fb_temp < _notfall_grenze
        )
        # Hysterese fuer einen laufenden Fallback (Live-Befund 12.12.2026,
        # 13:43 -> 13:54): Bei 9,1 K startete der Fallback, bei 7,9 K und
        # unten 32,1 C endete er sofort wieder - eine 0,1-K-Kante, obwohl
        # noch ein erhebliches Restdefizit bestand. Ein NEUER Start bleibt
        # strikt an >= aktiv_defizit / Notfall-Grenze gebunden; laeuft der
        # Fallback bereits (Kompressor an, diese Regel ist die Lauf-Regel),
        # endet er erst bei Restdefizit <= mindestdef (Live-Config 1 K)
        # bzw. sobald keine Quelle mehr freigegeben ist. So bleibt die
        # 8-K-Schwelle gegen Dauerstarts bestehen, ohne einen begonnenen
        # Ausgleich mitten im Defizit abzuwuergen.
        _lauf_regel = str(lauf_start_regel or "")
        _fallback_laeuft = bool(
            kompressor_ein
            and _lauf_regel == _name
        )
        if _fallback_laeuft and mindestdef > 0.0:
            _sehr_deutlich = defizit_unten > mindestdef
        if _sehr_deutlich and (_quelle_ok or _netzfallback_ok):
            _quelle_label = _quelle_grund if _quelle_ok else "Netzfallback"
            result.einschalten = True
            result.grund = (
                f"CalcStart: Nach Zielzeit, aber {_fb_fuehler} {defizit_unten:.1f}K "
                f"unter Soll {calc_cfg.solltemperatur_c:.0f}C -> EIN "
                f"(begrenzter Fallback; Quelle: {_quelle_label})"
            )
            result.regel_dict = {
                "planned_start_hour": round(current_time, 2),
                "spaetester_start_hour": round(ziel_uhr, 2),
                "target_hour": round(ziel_uhr, 2),
                "learned_zapf_hour": (
                    round(float(_wirksame_zapfzeit), 2)
                    if _wirksame_zapfzeit is not None
                    else None
                ),
                "ziel_vorlauf_h": round(_ziel_vorlauf_h, 2),
                "hours_needed": 0.0,
                "time_left_hours": 0.0,
                "effective_buffer_hours": 0.0,
                "nach_zielzeit": True,
                "nach_zielzeit_fallback": True,
                "start_korrektur_min": round(float(start_korrektur_min or 0.0), 1),
            }
            return result
        hinweis = ""
        if mindestdef > 0.0 and defizit_unten >= mindestdef:
            hinweis = (
                f" | {_fb_fuehler} {defizit_unten:.1f}K unter "
                f"{calc_cfg.solltemperatur_c:.0f}C: kein Nach-Zielzeit-Fallback "
                f"(Defizit < {aktiv_defizit:.1f}K oder keine freigegebene Quelle); "
                f"Abweichungs-Regel ist in der Config ggf. deaktiviert"
            )
        _ziel_txt = (
            f"{_uhr_text(ziel_uhr)} gelernt{_zapf_txt}"
            if ziel_uhr_quelle == "gelernt"
            else f"{_uhr_text(ziel_uhr)} konfiguriert"
        )
        result.grund = (
            f"CalcStart: Nach Zielzeit ({now_hour}:{now_minute:02d} > "
            f"{_ziel_txt})"
            + hinweis
        )
        # #5: Auch nach der Zielzeit ein (kompaktes) Regel-Dict liefern, damit
        # WebApp/Diagnose die Plan-Info (Zielzeit, Korrektur) nicht verlieren.
        # Rein Anzeige - keine Verhaltensänderung.
        result.regel_dict = {
            "planned_start_hour": round(min(current_time, ziel_uhr), 2),
            "spaetester_start_hour": round(ziel_uhr, 2),
            "target_hour": round(ziel_uhr, 2),
            "learned_zapf_hour": (
                round(float(_wirksame_zapfzeit), 2)
                if _wirksame_zapfzeit is not None
                else None
            ),
            "ziel_vorlauf_h": round(_ziel_vorlauf_h, 2),
            "hours_needed": 0.0,
            "time_left_hours": 0.0,
            "effective_buffer_hours": 0.0,
            "nach_zielzeit": True,
            "start_korrektur_min": round(float(start_korrektur_min or 0.0), 1),
        }
        return result

    # BUGFIX (22.10.2026): Zapfungs-Vorhaltung als ZielTEMPERATUR.
    #
    # Die Reserve gehoert in den SOLLwert, nicht in die Zielzeit: der
    # Speicher muss VOR der Zapfung um diesen Betrag waermer sein, damit
    # "unten" danach warm bleibt. Eine Erhoehung der Zielzeit dagegen
    # verschiebt nur den Start um Minuten (gemessen: 6 K Vorhaltung ->
    # 6 Minuten frueherer Start) - der Effekt war damit praktisch null.
    #
    # Beispiel (Live-Fall 15.10.2026): 150 l aus einem 300-l-Speicher mit
    # 42 C, Kaltwasser 10 C -> der Speicher verliert ca. 5,7 K unten.
    # Mit 5,7 K Vorhaltung heizt die WP auf 47,7 C - nach der Zapfung
    # bleiben 42 C, "unten" ist warm.
    # Kappungs-Hinweis fuer den Grundtext (nur Diagnose, kein Verhalten):
    # zeigt dem Betreiber, dass die gelernte/konfigurierte Zielzeit
    # hinter der Nachtsperre lag und auf deren Beginn gekappt wurde.
    kappungs_hinweis = ""
    if _ziel_uhr_ungekappt > float(nachtsperre_start) and ziel_uhr == float(
        nachtsperre_start
    ):
        kappungs_hinweis = (
            f" [Zielzeit {_uhr_text(_ziel_uhr_ungekappt)} auf "
            f"Nachtsperren-Beginn {nachtsperre_start}:00 gelegt]"
        )

    soll_effektiv_c = float(calc_cfg.solltemperatur_c) + max(
        0.0, float(zapf_vorhaltung_k)
    )
    # Der Hinweis fuer die Grundtexte: der Betreiber soll sehen, dass der
    # Sollwert wegen der erwarteten Zapfung angehoben wurde.
    vorhaltung_hinweis = ""
    if zapf_vorhaltung_k > 0.0:
        vorhaltung_hinweis = (
            f" [Vorhaltung +{zapf_vorhaltung_k:.1f}K fuer "
            f"{zapfmenge_l:.0f}l Zapfung -> Soll "
            f"{soll_effektiv_c:.1f}C statt {calc_cfg.solltemperatur_c:.1f}C]"
        )

    # Temperaturdifferenz berechnen
    diff_unten = max(0, soll_effektiv_c - temp_unten)
    # Fehlende optionale Fuehler zahlen mit 0 K - die Berechnung laeuft mit den
    # verbleibenden Messpunkten weiter, statt die ganze Regel abzuschalten.
    diff_mitte = (
        max(0, soll_effektiv_c - temp_mitte) if temp_mitte is not None else 0.0
    )
    diff_oben = (
        max(0, soll_effektiv_c - temp_oben) if temp_oben is not None else 0.0
    )
    diff_gesamt = diff_unten + diff_mitte + diff_oben

    if etappen_hours is not None:
        if etappen_hours <= 0.0:
            # Unterscheiden: Ziel erreicht vs. unerreichbar (Boiler-Max
            # am Referenzfuehler). Frueher meldete beides "alle
            # Etappenziele erreicht" - bei oben 54 C / mittig 25 C war
            # das irrefuehrend (die Simulation brach am falschen
            # Fuehler ab).
            _unerreichbar = [
                e for e in etappen_plan
                if not e.get("erreichbar", True)
            ]
            if _unerreichbar:
                _namen = ", ".join(str(e.get("name", "?")) for e in _unerreichbar)
                result.grund = (
                    f"CalcStart: Etappenziel(e) {_namen} nicht erreichbar "
                    f"(Boiler-Max {float(calc_cfg.tmax_c):.0f}C am Fuehler "
                    f"{boiler_max_fuehler}) - kein Start"
                )
            else:
                result.grund = (
                    "CalcStart: alle Etappenziele erreicht (%d Etappen geprueft)"
                    % len(etappen_plan)
                )
            # Ziel-/Plan-Info auch OHNE Heizbedarf (Nutzerbefund 15.12.2026):
            # Vorher fehlte `regel_dict` hier komplett - die WebApp zeigte
            # weder Zielzeit noch einen Hinweis, fuer wann CalcStart-Abend
            # geplant ist ("Boiler ist schon warm genug und startet nicht").
            # Jetzt traegt das Dict Zielzeit, Etappenplan (hours_needed 0) und
            # die Kennzeichnung, warum nicht geheizt wird.
            result.regel_dict = {
                "planned_start_hour": None,
                "spaetester_start_hour": None,
                "target_hour": round(ziel_uhr, 2),
                "learned_zapf_hour": (
                    round(float(_wirksame_zapfzeit), 2)
                    if _wirksame_zapfzeit is not None
                    else None
                ),
                "ziel_vorlauf_h": round(_ziel_vorlauf_h, 2),
                "hours_needed": 0.0,
                "time_left_hours": round(max(0.0, ziel_uhr - current_time), 2),
                "effective_buffer_hours": 0.0,
                "kein_heizbedarf": True,
                "unerreichbar": bool(_unerreichbar),
                "start_korrektur_min": round(float(start_korrektur_min or 0.0), 1),
                "etappen": etappen_plan,
            }
            return result
    elif diff_gesamt <= 0:
        result.grund = f"CalcStart: Soll {calc_cfg.solltemperatur_c}C bereits erreicht"
        # Gleiche Info wie im Etappen-Zweig: Zielzeit + "kein Heizbedarf",
        # damit die WebApp auch ohne Etappen einen Hinweis hat (15.12.2026).
        result.regel_dict = {
            "planned_start_hour": None,
            "spaetester_start_hour": None,
            "target_hour": round(ziel_uhr, 2),
            "learned_zapf_hour": (
                round(float(_wirksame_zapfzeit), 2)
                if _wirksame_zapfzeit is not None
                else None
            ),
            "ziel_vorlauf_h": round(_ziel_vorlauf_h, 2),
            "hours_needed": 0.0,
            "time_left_hours": round(max(0.0, ziel_uhr - current_time), 2),
            "effective_buffer_hours": 0.0,
            "kein_heizbedarf": True,
            "unerreichbar": False,
            "start_korrektur_min": round(float(start_korrektur_min or 0.0), 1),
        }
        return result

    # Gelernte Heizraten verwenden (falls vorhanden), sonst Config-Defaults
    heizrate_unten = (
        learned_heating_rate_unten
        if learned_heating_rate_unten is not None
        else calc_cfg.heizrate_unten_c_h
    )
    heizrate_gesamt = (
        learned_heating_rate_gesamt
        if learned_heating_rate_gesamt is not None
        else calc_cfg.heizrate_gesamt_c_h
    )
    # `ziel_uhr` wird weiter oben einmalig bestimmt (siehe dort) und hier
    # bewusst NICHT erneut zugewiesen - zwei getrennte Bestimmungen waren
    # die Ursache des Befunds vom 04.10.2026.

    # Benoetigte Heizzeit: mit Etappen aus der Vorwaertssimulation, sonst aus
    # den gelernten Raten (altes Verhalten mit einem Ziel).
    if etappen_hours is not None:
        hours_needed = float(etappen_hours)
    else:
        hours_needed = diff_unten / max(heizrate_unten, 0.1)
        hours_needed_mitte = diff_mitte / max(heizrate_gesamt, 0.1)
        hours_needed = max(hours_needed, hours_needed_mitte)

    # === Multisensor-Zapfungsdaten einbeziehen (Punkt 4) ===
    # Prio 3: Vorzeichen korrigiert. Der aktuelle Speicherzustand enthaelt
    # den Zapfungsverlust bereits in diff_unten/diff_mitte; ihn zusaetzlich
    # vom Bedarf abzuziehen, verzoegerte den Start. Die Config beschreibt
    # die Wirkung dagegen als Vorverlagerung des Starts.
    #
    # Deshalb wird nur der Anteil als Zusatzbedarf beruecksichtigt, der
    # oberhalb des bereits aus dem aktuellen Unten-Defizit folgenden
    # Bedarfs liegt und auf 50 % des Drops begrenzt bleibt. So kann eine
    # frische Zapfung den Start frueher ausloesen, ohne den Verlust
    # doppelt zu verrechnen.
    usage_drop_gesamt_k = 0.0
    usage_vorverlagerung_h = 0.0
    if recent_usage_events and etappen_hours is None:
        neueste = recent_usage_events[-1]
        try:
            drop = float(neueste.get("drop_gesamt_k", 0.0) or 0.0)
        except (TypeError, ValueError):
            drop = 0.0
        usage_drop_gesamt_k = round(max(drop, 0.0) * 0.5, 2)
        if usage_drop_gesamt_k > 0:
            _rate = max(float(heizrate_unten or 0.0), 0.1)
            # Begrenzte Vorverlagerung: 50 % des Drops als Zusatzbedarf.
            # Der aktuelle Speicherzustand enthaelt den Verlust bereits;
            # dieser Aufschlag stellt daher nur die konfigurierte
            # Vorverlagerung wieder her und ersetzt den frueheren,
            # starts verzoegernden Abzug.
            usage_vorverlagerung_h = usage_drop_gesamt_k / _rate
            hours_needed = max(0.0, hours_needed + usage_vorverlagerung_h)
            _debug_once(
                "calcstart_nutzungsevent",
                f"CalcStart: Nutzungsevent {neueste.get('timestamp','')} "
                f"drop {drop:.1f}K -> Start um "
                f"{usage_vorverlagerung_h:.2f}h vorverlagert "
                f"(aktuelles Defizit {diff_unten:.1f}K, Bedarf "
                f"{hours_needed:.2f}h)",
                identity=f"{neueste.get('timestamp','')}|{drop:.3f}",
            )

    time_left = ziel_uhr - current_time

    # === Saisonale + Prognose-basierte Puffer-Berechnung ===
    # Saison erkennen (0=Winter, 1=Sommer)
    # Wir nutzen now_hour/min + wissen nicht direkt den Monat, aber wir
    # kriegen ihn ueber das now datetime objekt... da wir nur now_hour haben,
    # nutzen wir die Config-Puffer direkt mit Prognose-Anpassung.

    # Basis-Puffer aus Config
    # Prognose-Anpassung: Heute viel PV erwartet? -> laenger warten.
    # fc_ratio kalibriert die Prognose am gemessenen Netzeinschuss der
    # Vergangenheit (Haus-spezifischer Langfehler des Forecast-Dienstes).
    prognose_eff = forecast_wh_qm
    kalibrier_label = ""
    if forecast_wh_qm is not None and fc_ratio != 1.0:
        prognose_eff = forecast_wh_qm * fc_ratio
        kalibrier_label = f", Kalibrierung x{fc_ratio:.2f}"
    pv_faktor = 1.0
    if prognose_eff is not None:
        # Schwellen aus der Config (CalculatedStartConfig). Vorher standen
        # hier fest 3000/1500/500 im Code - eine Aenderung an
        # `forecast.fc_schwelle_hoch_wh` wirkte auf CalcStart dadurch nicht.
        #
        # Prio 3: Die Stufen 0.5/1.5/2.0 sind durch eine stueckweise
        # lineare Interpolation ersetzt. Ein Forecast knapp unter oder
        # ueber einer Schwelle darf den Puffer nicht sprunghaft
        # verdoppeln/hal­bieren. Die Endpunkte bleiben erhalten:
        # <= bewoelkt -> 0.5, sonnig -> 1.5, sehr sonnig -> 2.0.
        _sehr_sonnig = float(getattr(calc_cfg, "fc_schwelle_sehr_sonnig_wh", 3000.0))
        _sonnig = float(getattr(calc_cfg, "fc_schwelle_sonnig_wh", 1500.0))
        _bewoelkt = float(getattr(calc_cfg, "fc_schwelle_bewoelkt_wh", 500.0))
        # Schwellen defensiv ordnen, falls die Config sie vertauscht.
        _bewoelkt, _sonnig, _sehr_sonnig = sorted((_bewoelkt, _sonnig, _sehr_sonnig))
        if prognose_eff <= _bewoelkt:
            pv_faktor = 0.5
            pv_label = f"bewoelkt{kalibrier_label}"
        elif prognose_eff >= _sehr_sonnig:
            pv_faktor = 2.0
            pv_label = f"sehr sonnig{kalibrier_label}"
        elif prognose_eff >= _sonnig:
            _spanne = max(_sehr_sonnig - _sonnig, 1.0)
            pv_faktor = 1.5 + (prognose_eff - _sonnig) / _spanne * 0.5
            pv_label = f"sonnig{kalibrier_label}"
        else:
            _spanne = max(_sonnig - _bewoelkt, 1.0)
            pv_faktor = 0.5 + (prognose_eff - _bewoelkt) / _spanne * 1.0
            pv_label = f"{prognose_eff:.0f} Wh/qm{kalibrier_label}"
    else:
        pv_label = "keine Prognose"

    # Verbrauchsbewusstsein: Gelernte Stunden mit wenig Netzeinschuss
    # (Mittags Kochen etc.) zaehlen nur zu 75% als Heizzeit -> frueherer
    # Start, damit waehrend des Tiefs pausiert werden kann.
    #
    # BUGFIX 11.11.2026: Bei konfigurierten Etappen wird der Aufschlag NICHT
    # mehr hier gerechnet, sondern aus dem Etappenplan uebernommen. Der Plan
    # braucht ihn ohnehin fuer den angezeigten Restpuffer (`puffer_h`) -
    # zwei getrennte Rechnungen liefen sonst auseinander (Anzeige "Puffer
    # 1.4 h" vs. Entscheidung "ZU SPAET"). Die Formel ist identisch
    # (gleiches Profil, gleiches Ziel, gleiche Schwellen).
    _dringendste = None
    if etappen_hours is not None:
        _dringendste = next(
            (e for e in etappen_plan if e.get("dringendste")), None
        )
    if _dringendste is not None:
        dip_h = float(_dringendste.get("dip_h", 0.0) or 0.0)
        dip_label = str(_dringendste.get("dip_label", "") or "")
    else:
        dip_h, dip_label = (
            _mittagstief_stunden(
                current_time, ziel_uhr, surplus_profile,
                # BUGFIX (21.10.2026): Die Schwelle ist konfigurierbar, weil
                # das Profil jetzt den HAUSVERBRAUCH misst (vorher die
                # Einspeisung). Der alte Wert 250 W war fuer Einspeisung
                # gedacht - als Verbrauchsschwelle lag er unter dem
                # Grundverbrauch und jede Stunde galt als Spitze.
                schwelle_w=float(getattr(calc_cfg, "mittagstief_schwelle_w", 800.0)),
                # BEFUND 11.11.2026: Zusaetzlich relativ zur Tages-Grundlast -
                # sonst gilt eine konstante Grundlast (1095 W) als Dauer-Tief
                # und CalcStart startet Stunden zu frueh aus dem Netz.
                relativ_faktor=float(
                    getattr(calc_cfg, "mittagstief_relativ_faktor", 1.4)
                ),
            )
            if surplus_profile
            else (0.0, "")
        )
    if dip_h:
        try:
            _dip_faktor = float(getattr(calc_cfg, "mittagstief_faktor", 0.75))
        except (TypeError, ValueError):
            _dip_faktor = 0.75
        hours_needed = hours_needed + dip_h * _dip_faktor

    # Start-Korrektur (NICHT lernend): wiederholte Ziel-Verfehlungen haben den
    # Start frueher gelegt (positiv), zu viele "zu frueh"-Laeufe ihn spaeter
    # (negativ). Der Betrag kommt bereits fest geklemmt aus der Lernengine -
    # hier nur anwenden, damit die Regel nicht "ueberschiesst".
    # Nr. 8: Mit konfigurierten Etappen steckt die Korrektur bereits im
    # Etappenplan (`etappen_hours` und angezeigter Puffer) - ein zweiter
    # Aufschlag wuerde doppelt zaehlen. Nur im Raten-Fallback (ohne
    # Etappen) wird sie hier addiert.
    start_korrektur_h = 0.0
    if start_korrektur_min and etappen_hours is None:
        try:
            start_korrektur_h = float(start_korrektur_min) / 60.0
        except (TypeError, ValueError):
            start_korrektur_h = 0.0
        hours_needed = max(0.0, hours_needed + start_korrektur_h)

    buffer_hours = time_left - hours_needed
    effektiver_puffer = buffer_hours * pv_faktor

    quelle_ok, quelle_grund = _energiequelle_mit_grund(
        feedin_watt,
        soc,
        getattr(calc_cfg, "pv_einspeisung_min_watt", 50.0),
        getattr(calc_cfg, "soc_min_prozent", 90.0),
        getattr(calc_cfg, "max_netzbezug_watt", -50.0),
        pv_acpower=pv_acpower,
        battery_power=battery_power,
        battery_min_watt=getattr(calc_cfg, "batterie_entladung_min_watt", 50.0),
        solar_stale=solar_stale,
        pv_erlaubt=pv_quelle_erlaubt,
    )

    # Strukturierte Startplanung fuer API/WebApp/Diagnose. Die menschliche
    # Grundmeldung bleibt fuer Logs erhalten; die WebApp muss die Uhrzeit
    # nicht aus Freitext erraten.
    ideal_start_h = ziel_uhr - hours_needed - max(effektiver_puffer, 0.0)
    spaetester_start_h = ziel_uhr - hours_needed - float(
        getattr(calc_cfg, "spaetstart_puffer_h", 0.5)
    )
    # Ohne freigegebene Quelle ist der spaeteste Start der frueheste
    # tatsaechlich moegliche Start. Mit Quelle darf der Idealpuffer genutzt werden.
    geplanter_start_h = ideal_start_h if quelle_ok else spaetester_start_h
    result.regel_dict = {
        "planned_start_hour": round(max(current_time, geplanter_start_h), 2),
        "spaetester_start_hour": round(spaetester_start_h, 2),
        "target_hour": round(ziel_uhr, 2),
        "hours_needed": round(hours_needed, 2),
        "time_left_hours": round(time_left, 2),
        "effective_buffer_hours": round(effektiver_puffer, 2),
        # BUGFIX (22.10.2026): Die Vorhaltung sichtbar machen - der
        # Betreiber soll sehen, dass der Sollwert wegen der erwarteten
        # Zapfung angehoben wurde.
        "zapf_vorhaltung_k": round(max(0.0, float(zapf_vorhaltung_k)), 2),
        "zapfmenge_l": round(max(0.0, float(zapfmenge_l)), 1),
        "soll_effektiv_c": round(soll_effektiv_c, 1),
        # Gelernte Zapfzeit + Ziel-Vorlauf fuer Diagnose/WebApp: die
        # wirksame Zielzeit (target_hour) ist die um den Vorlauf
        # verschobene Zeit; hier steht, woher sie kam.
        "learned_zapf_hour": (
            round(float(_wirksame_zapfzeit), 2)
            if _wirksame_zapfzeit is not None
            else None
        ),
        "ziel_vorlauf_h": round(_ziel_vorlauf_h, 2),
        # Start-Korrektur (nicht lernend) fuer Diagnose/WebApp.
        "start_korrektur_min": round(float(start_korrektur_min or 0.0), 1),
    }
    if etappen_plan:
        # Der ganze Plan (alle Etappen mit Restpuffer) gehoert in die
        # Diagnose: nur so ist nachvollziehbar, WARUM jetzt geheizt wird.
        result.regel_dict["etappen"] = etappen_plan

    # Netz-Start mit REDUZIERTEM Soll (Nutzerwunsch 28.09.2026).
    # Steht bewusst VOR dem Zeitablauf-/Spätest-Start-Zweig: Ohne PV wird
    # nicht mehr auf eine Quelle gewartet, sondern nur noch bis
    # `netz_solltemperatur_c` vorgeheizt. Die Zapfgarantie bleibt damit
    # erhalten, der Netzstrom-Verbrauch faellt aber kleiner aus als beim
    # Start bis zum vollen Soll. 0 = deaktiviert (alte Warte-Logik).
    netz_soll = float(getattr(calc_cfg, "netz_solltemperatur_c", 0.0) or 0.0)
    if not quelle_ok and netz_soll > 0.0:
        min_defizit = float(getattr(calc_cfg, "netz_einschalten_ab_k", 1.0))
        # Bedarf NUR fuer das reduzierte Ziel am ETAPPEN-Fuehler
        # (Audit 13.12.2026: vorher max(unten, mitte) - ein kalter
        # Unterbau loeste den Netz-Start auch fuer die Mittag-Etappe aus,
        # deren Ziel (mitte) laengst erreicht war). Ohne Etappe bleibt
        # der kaeltere der beiden Fuehler massgeblich.
        if etappen_filter:
            std_n = max(0.0, netz_soll - float(_fb_temp))
        else:
            std_n = max(0.0, netz_soll - float(temp_unten))
            if temp_mitte is not None:
                std_n = max(std_n, netz_soll - float(temp_mitte))
        stunden_n = std_n / max(heizrate_unten, 0.1)
        if std_n < min_defizit:
            # Reduzierter Soll praktisch erreicht: Netzstrom für <1 K lohnt nicht.
            result.einschalten = None
            result.grund = (
                f"CalcStart: reduzierter Netz-Soll {netz_soll:.0f}C nahezu "
                f"erreicht (unten {temp_unten:.1f}C, Defizit {std_n:.1f}K < "
                f"{min_defizit:.1f}K) -> warte auf PV/Batterie ({quelle_grund})"
            )
            return result
        if stunden_n <= time_left:
            result.einschalten = True
            result.grund = (
                f"CalcStart: Netz-Start ohne PV auf reduziertem Soll "
                f"{netz_soll:.0f}C statt {calc_cfg.solltemperatur_c:.0f}C "
                f"(unten {temp_unten:.1f}C = {std_n:.1f}K, {stunden_n:.1f}h <= "
                f"{time_left:.1f}h Restzeit bis {_uhr_text(ziel_uhr)}) -> EIN "
                f"({quelle_grund})"
                + _zapf_txt + kappungs_hinweis
            )
            return result
        result.einschalten = None
        result.grund = (
            f"CalcStart: Netz-Start auf reduziertem Soll {netz_soll:.0f}C noch "
            f"zu frueh (brauche {stunden_n:.1f}h, habe {time_left:.1f}h bis "
            f"{_uhr_text(ziel_uhr)}); warte auf PV/Batterie ({quelle_grund})"
        )
        return result

    if buffer_hours < 0:
        # Befund 15.10.2026, 18:37: "ZU SPAET! Zeitablauf -> EIN (Notfall)" bei
        # oben 48,4 C, mitte 48,0 C - nur unten fehlten 0,44 K. Der Speicher war
        # zu zwei Dritteln auf Soll; der Notfall-Start haette nur einen Kurzlauf
        # gegen das Boiler-Maximum erzeugt. Notfall nur bei echtem Defizit.
        mindestdef = float(getattr(calc_cfg, "notfall_mindestdefizit_k", 0.0) or 0.0)
        if (
            mindestdef > 0.0
            and temp_oben is not None
            and temp_mitte is not None
            and temp_oben >= calc_cfg.solltemperatur_c
            and temp_mitte >= calc_cfg.solltemperatur_c
            and (
                # Audit 13.12.2026: Auch hier den ETAPPEN-Fuehler messen
                # (Mittag=mitte), nicht hart "unten" - sonst loest ein
                # kalter Unterbau einen Notfall-Start aus, obwohl das
                # Etappenziel (mitte) laengst erreicht ist.
                (_fb_temp >= calc_cfg.solltemperatur_c)
                if etappen_filter else (diff_unten < mindestdef)
            )
        ):
            result.einschalten = None
            result.grund = (
                f"CalcStart: Zeitablauf, aber Speicher oben/mitte auf Soll "
                f"({temp_oben:.1f}/{temp_mitte:.1f}C) und unten nur "
                f"{diff_unten:.1f}K unter Ziel -> kein Notfall-Start"
            )
            return result
        # Bereits ueber Zielzeit oder zu spaet -> sofort heizen.
        # Netzfallback ist nur erlaubt, wenn explizit aktiviert und ab der
        # konfigurierten Uhrzeit freigegeben; sonst bleibt die Zapf-Garantie
        # sichtbar, aber die Regel wartet auf eine freigegebene Quelle.
        notfall_grenze = float(getattr(calc_cfg, "notfall_unten_c", 32.0))
        netzfallback_ok = (
            bool(getattr(calc_cfg, "netz_fallback_erlaubt", False))
            and now_hour >= netzfallback_ab_uhr
        )
        if not quelle_ok and not netzfallback_ok and temp_unten > notfall_grenze:
            result.einschalten = None
            result.grund = (
                f"CalcStart: ZU SPAET ({time_left:.1f}h < {hours_needed:.1f}h), "
                f"aber Netzfallback ist deaktiviert; warte auf PV/Batterie "
                f"({quelle_grund}){vorhaltung_hinweis}{_zapf_txt}"
            )
            return result
        result.einschalten = True
        result.grund = (
            f"CalcStart: ZU SPAET! Zeitablauf ({time_left:.1f}h bis "

            f"{_uhr_text(ziel_uhr)} < {hours_needed:.1f}h) -> EIN (Notfall)"
            + _zapf_txt + kappungs_hinweis
        )
        return result

    if quelle_ok and effektiver_puffer < 0.5:
        # Weniger als 30min effektiven Puffer + guenstige Quelle -> heizen
        result.einschalten = True
        result.grund = (
            f"CalcStart: Nur {effektiver_puffer:.1f}h Puffer (PV={pv_label}, "
            f"brauche {hours_needed:.1f}h bis {_uhr_text(ziel_uhr)}) -> EIN "
            f"[{quelle_grund}]{vorhaltung_hinweis}{_zapf_txt}"
        )
        return result

    # Spaetest-Start-Schwelle: Der Puffer ist der Abstand zum berechneten
    # Spaetest-Start. Nutzerfrage 18.10.2026: Im Winter faellt dieser "letzte
    # Moment" hinter den Sonnenuntergang (gelernte Zielzeit 18:26, Vorlauf
    # 0,3 h -> 17:36; Sonnenuntergang Anfang Dezember ~16:00) - der Lauf waere
    # dann nicht mehr aus PV gedeckt. Deshalb wird die Schwelle auf das Ende
    # des PV-FENSTERS vorgezogen (letzte Prognose-Stunde ueber der Schwelle,
    # abzueglich Reserve). Rechnung in Puffer-Schreibweise:
    #   Start bei  t = Fensterende - Reserve
    #   Puffer(t) = (ziel - t) - hours_needed   <=   S
    #   -> S = ziel - hours_needed - (Fensterende - Reserve)
    # Nur wenn das frueher greift als der konfigurierte Puffer (max), und nur
    # bei aktiver Prognose. Ohne Stundenprognose bleibt alles unveraendert.
    puffer_schwelle = float(getattr(calc_cfg, "spaetstart_puffer_h", 0.5))
    if pv_fenster_stunde is not None and pv_fenster_aktiv:
        t_start_fenster = (
            float(pv_fenster_stunde) + 1.0 - max(float(pv_fenster_reserve_h), 0.0)
        )
        puffer_schwelle = max(
            puffer_schwelle, ziel_uhr - hours_needed - t_start_fenster
        )

    if buffer_hours <= puffer_schwelle:
        # Errechneter SPAETEST-START: Netzfallback nur explizit und zeitlich
        # freigegeben; sonst wartet die Regel auf PV/Batterie.
        netzfallback_ok = (
            bool(getattr(calc_cfg, "netz_fallback_erlaubt", False))
            and now_hour >= netzfallback_ab_uhr
        )
        if not quelle_ok and not netzfallback_ok:
            result.einschalten = None
            result.grund = (
                f"CalcStart: SPAETEST-START ({buffer_hours:.1f}h Restpuffer), "
                f"aber Netzfallback ist deaktiviert; warte auf PV/Batterie "
                f"({quelle_grund}){vorhaltung_hinweis}{_zapf_txt}"
            )
            return result
        result.einschalten = True
        dip_txt = f" | Mittagsstromtief {dip_label}" if dip_h else ""
        result.grund = (
            f"CalcStart: SPAETEST-START ({buffer_hours:.1f}h Restpuffer, "
            f"brauche {hours_needed:.1f}h bis {_uhr_text(ziel_uhr)}{dip_txt}) -> EIN "
            f"(Zapf-Garantie; Quelle: {quelle_grund})"
            + kappungs_hinweis
        )
        return result

    # Genug Puffer -> warten; ohne Quelle explizit benennen, worauf gewartet wird
    if not quelle_ok:
        dip_txt = f" | Mittagsstromtief {dip_label}" if dip_h else ""
        result.einschalten = None
        result.grund = (
            f"CalcStart: {effektiver_puffer:.1f}h Puffer reicht, warte auf "
            f"PV/Batterie ({quelle_grund}; brauche {hours_needed:.1f}h bis "
            f"{_uhr_text(ziel_uhr)}{dip_txt}){vorhaltung_hinweis}"
        )
        return result
    result.einschalten = None
    dip_txt = f" | Mittagsstromtief {dip_label}" if dip_h else ""
    result.grund = (
        f"CalcStart: {effektiver_puffer:.1f}h Puffer reicht (PV={pv_label}, "
        f"brauche {hours_needed:.1f}h bis {_uhr_text(ziel_uhr)}{dip_txt}) -> warte auf PV"
        + (f" (Soll {soll_effektiv_c:.1f}C statt {calc_cfg.solltemperatur_c:.1f}C "
           f"wegen {zapfmenge_l:.0f}l Zapfung)" if zapf_vorhaltung_k > 0.0 else "")
    )
    return result


