"""Sicherheits-/Mindestlaufzeit-Helfer (Router-Split aus priority_control_logic).

Fuer gemeinsame Globals (_now_for_state, _erhoehtes_legionellen_limit,
_effektives_legionellen_limit) wird zur Laufzeit auf priority_control_logic
zugegriffen (pcl.<name>), damit dort die einzige Quelle bleibt.
"""
from collections import deque
from datetime import datetime, timedelta

import priority_control_logic as pcl


def _zyklus_id(state) -> str:
    """Lesbarer Zyklus-ID-String fuer Event-Kodierung (robust gegen Mock-State)."""
    try:
        return str(getattr(state.control, "zyklus_id", "?"))
    except Exception:
        return "?"


#: Zeitfenster, in dem eine Live-Heizrate als aktuell gilt. Danach ist der
#: Speicher abgekuehlt und die Rate beschreibt keinen laufenden Vorgang mehr.
#: 30 min passen zum Main-Loop (10 s) und zum HEARTBEAT (75 s) mit Puffer,
#: lassen aber genug Zeit fuer drei Messungen.
RATE_MESSFENSTER_MIN: float = 30.0

#: Konfidenz-Stufen der Planungsrate. 0.1 = Fallback (keine Quelle),
#: 0.3 = Saisonmittel, 0.4 = gelernte Rate; pro frischer Live-Messung kommen
#: 0.2 dazu (bis 1.0). Vorher als Literale ueber die Funktion verstreut.
RATE_CONFIDENCE_FALLBACK: float = 0.1
RATE_CONFIDENCE_SAISON: float = 0.3
RATE_CONFIDENCE_GELERNT: float = 0.4
RATE_CONFIDENCE_PRO_LIVEMESSUNG: float = 0.2

#: Fallback-Heizrate (C/h), wenn weder Live-Messung noch Lern-Engine eine
#: brauchbare Rate liefern. Ein Default statt drei gleicher Literale.
RATE_FALLBACK_C_H: float = 12.0


def _planungsraten_grenzen(state):
    """(lern_min_minuten, rate_max_c_h) aus der Lern-Konfiguration.

    Bewusst DIESELBE Quelle wie ``learning_engine``: dort sind beide Werte
    begruendet (kurze Zyklen messen die lokale Reaktion des unteren Knotens,
    nicht das Durchheizen des Speichers; 300-l-Speicher mit 600 W und COP >= 3
    ergibt ~5,2 K/h fuer den ganzen Speicher).

    Fehlt die Konfiguration (Mocks, Alt-Zustaende, Zustand ohne
    ``learning_engine``), gilt "keine Grenze" - dann verhaelt sich
    ``_rate_fuer_entscheidung`` wie vor dem Befund vom 18.10.2026.
    """
    cfg = getattr(
        getattr(getattr(state, "learning_engine", None), "data", None),
        "config",
        None,
    )

    def _zahl(name) -> float:
        wert = getattr(cfg, name, None)
        if isinstance(wert, (int, float)) and not isinstance(wert, bool):
            return float(wert)
        return 0.0

    return _zahl("heating_rate_lern_min_minuten"), _zahl("heating_rate_max_c_h")


def _rate_fuer_entscheidung(state, t_unten):
    """Robuste Heizrate (Median der jüngsten Messfenster) + Confidence.

    Ein einzelner Sensor-Tick kann die Startentscheidung stark verfälschen.
    Deshalb werden bis zu fünf positive Live-Messungen gespeichert und der
    Median der letzten drei Werte verwendet. Die Confidence ist 0.1 bei
    Fallback, 0.3 beim Saisonmittel, 0.4 bei gelernter Rate und bis 1.0 bei
    mindestens drei plausiblen Live-Messungen.

    Alle Quellen unterliegen den Grenzen der Lern-Konfiguration (Zyklusdauer,
    physikalische Obergrenze) - siehe ``_planungsraten_grenzen`` und die
    Begruendung am Ende dieser Funktion.
    """
    jetzt = pcl._now_for_state(state)
    # Grenzen der Lern-Konfiguration einmal je Aufruf bestimmen: sie gelten
    # fuer ALLE Quellen (Live-Proben, gelernter Zyklus, Saisonmittel).
    lern_min, rate_max = _planungsraten_grenzen(state)
    messung = getattr(state.control, "_rate_messung", None)
    samples = getattr(state.control, "_rate_messungen", None)
    if not isinstance(samples, deque):
        samples = deque(maxlen=5)
        state.control._rate_messungen = samples

    live_rate = None
    if isinstance(t_unten, (int, float)) and not isinstance(t_unten, bool):
        if isinstance(messung, dict):
            try:
                dt_h = (jetzt - messung["ts"]).total_seconds() / 3600.0
                diff = t_unten - messung["unten"]
                if 0.03 <= dt_h <= 2.0 and diff > 0.05:
                    live_rate = diff / dt_h
            except (KeyError, TypeError, ValueError, OverflowError):
                pass
        state.control._rate_messung = {"ts": jetzt, "unten": t_unten}

    if live_rate is not None:
        samples.append((jetzt, float(live_rate)))
        # Zeitfenster begrenzen; die Schleife ist robust gegen Mock-Zeitstempel.
        while len(samples) > 5:
            samples.popleft()

    # Nur frische Proben verwenden. Eine Heizrate beschreibt einen LAUFENDEN
    # Aufwaertsvorgang; nach dem Ausschalten kuehlt der Speicher und die
    # Rate ist nicht mehr aussagekraeftig. Ohne diese Grenze blieb die Rate
    # eines frueheren Zyklus stehen (gemessen: nach 3 h Pause weiterhin
    # 24,0 K/h mit Confidence 1,00) und blockierte die Start-Antizipation
    # einen Start, der real 60 statt der vorhergesagten 45 min brauchte.
    # Achtung: das Verringern des Fensters erhoeht die Confidence gerade
    # nicht - ohne frische Proben greift der gelernte Fallback (0.4).
    frisch = []
    for ts, wert in samples:
        if not isinstance(wert, (int, float)) or wert <= 0:
            continue
        try:
            if abs((jetzt - ts).total_seconds()) <= RATE_MESSFENSTER_MIN * 60.0:
                frisch.append(float(wert))
        except TypeError:
            continue
    werte = frisch
    if werte:
        # Die Reihenfolge ist zeitlich (deque). Den Median der jüngsten drei
        # Werte bilden, nicht die drei größten historischen Raten.
        werte = werte[-3:]
        n = len(werte)
        middle = n // 2
        rate = werte[middle] if n % 2 else (werte[middle - 1] + werte[middle]) / 2.0
        confidence = min(1.0, RATE_CONFIDENCE_GELERNT + RATE_CONFIDENCE_PRO_LIVEMESSUNG * n)
    else:
        engine = getattr(state, "learning_engine", None)
        data = getattr(engine, "data", None)
        zyklen = getattr(data, "cycles", None)
        learned = None
        if zyklen and isinstance(zyklen[-1], dict):
            letzter = zyklen[-1]
            dauer = letzter.get("duration_min")
            # BEFUND 18.10.2026 (Log 17:31-18:41): Der Lauf 17:40-17:53
            # dauerte 13,5 min; die Lern-Engine hat seine 35,79 C/h
            # ausdruecklich NICHT uebernommen ("zu kurz fuer die Rate",
            # MW blieb 5,45). Die Entscheidungen rechneten trotzdem mit
            # genau diesem verworfenen Wert: Die Start-Antizipation blockte
            # von 18:06 bis 18:30 jeden Start (zuletzt einen 12,5-K-Hub,
            # real 138 statt 21 min) und die Overshoot-Vorhersage beendete
            # einen planmaessigen Lauf nach 13,5 von 60 min Mindestlaufzeit
            # (Alarm Telegram). Ein Zyklus unter der Lern-Mindestdauer
            # liefert daher keine Rate. Fehlt die Dauer im Datensatz (Alt-
            # bestand), bleibt das Verhalten wie bisher.
            zu_kurz = (
                lern_min > 0
                and isinstance(dauer, (int, float))
                and not isinstance(dauer, bool)
                and float(dauer) < lern_min
            )
            if not zu_kurz:
                learned = letzter.get("rate_unten_c_h")
        if (
            isinstance(learned, (int, float))
            and not isinstance(learned, bool)
            and learned > 0
        ):
            rate = float(learned)
            confidence = RATE_CONFIDENCE_GELERNT
        else:
            # Kein brauchbarer letzter Zyklus: Das SAISONMITTEL der
            # Learning-Engine ist die naechstbeste Quelle - dieselbe, die
            # Heizplan und CalcStart schon verwenden. Damit gibt es fuer die
            # Planungsrate eine Quelle statt zwei (Befund 14.10.2026: 21 C/h
            # in der Antizipation gegen 5,7 C/h im selben Heizplan).
            saison = None
            ermittle = getattr(engine, "get_learned_heating_rate", None)
            if callable(ermittle):
                try:
                    saison = ermittle(jetzt.month)
                except (TypeError, ValueError, AttributeError, OverflowError):
                    saison = None
            if (
                isinstance(saison, (int, float))
                and not isinstance(saison, bool)
                and saison > 0
            ):
                rate = float(saison)
                confidence = RATE_CONFIDENCE_SAISON
            else:
                cfg = getattr(getattr(state, "priority_config", None), "sicherheit", None)
                fallback = getattr(cfg, "rate_fallback_c_h", RATE_FALLBACK_C_H)
                try:
                    rate = float(fallback) if float(fallback) > 0 else RATE_FALLBACK_C_H
                except (TypeError, ValueError, OverflowError):
                    rate = RATE_FALLBACK_C_H
                confidence = RATE_CONFIDENCE_FALLBACK

    # Physikalische Obergrenze fuer ALLE Quellen. Laeuft der untere Knoten
    # sichtbar schneller als der ganze Speicher (oben bereits warm,
    # unten kalt nach Zapfung), ist das ein Lokaleffekt und kein Mass fuer
    # die Hochrechnung bis zur Obergrenze: Am 18.10.2026 wurden aus
    # 35 C/h "unten 48,0C + 46min -> 74,9C" prognostiziert, real blieb der
    # Speicher bei 48,8 C stehen (+0,7 K in zwei Minuten). Die Lern-Engine
    # kappt aus demselben Grund (heating_rate_max_c_h, 6 C/h).
    if rate_max > 0:
        rate = min(float(rate), rate_max)

    state.control._rate_confidence = round(float(confidence), 2)
    return float(rate)


def _fmt_float(wert, einheit="", nachkomma=0) -> str:
    """Formatiert einen Optional-float robust (None -> 'n/a')."""
    if wert is None:
        return "n/a"
    try:
        return f"{float(wert):.{nachkomma}f}{einheit}"
    except (TypeError, ValueError):
        return "n/a"


def _boiler_max_kontext(state, lauf_regel=None, gewinner_regel=None) -> str:
    """Kontext fuer BOILERMAX-Meldungen (Empfehlung "WARNINGS anreichern").

    Fuegt die aktive Regel, die aktuelle PV-Einspeisung, den Batterie-SOC
    sowie die zuletzt gemessene unten-Heizrate (aus der Learning-Engine,
    letzter abgeschlossener Zyklus) hinzu, damit die Abschaltung aus dem Log
    heraus vollstaendig nachvollziehbar ist.

    Regelangaben werden per Parameter uebergeben statt aus ``state`` gelesen:
    ``set_kompressor_status`` loescht beim Abschalten ``_lauf_start_regel``,
    ``effective_rule_name`` und ``active_rule_name``. Wurde der Kontext erst
    NACH dem Abschalten gebildet, stand dort nichts mehr - im Betriebslog
    02.10.2026, 12:19 daher "Regel=unbekannt", obwohl der Lauf minutes zuvor
    sauber gestartet worden war.

    ``gewinner_regel`` ist die Regel, die in diesem Moment den Ausschaltpunkt
    bestimmt hat, ``lauf_regel`` die Regel, die den Lauf gestartet hat. Bei
    einem Regelwechsel waehrend des Laufs werden beide genannt.
    """
    aktive_regel = (
        lauf_regel
        or gewinner_regel
        or getattr(state.control, "_lauf_start_regel", None)
        or getattr(state.control, "active_rule_name", None)
        or "unbekannt"
    )
    if lauf_regel and gewinner_regel and lauf_regel != gewinner_regel:
        regel_text = f"Regel={aktive_regel} (Lauf), Gewinner={gewinner_regel}"
    else:
        regel_text = f"Regel={aktive_regel}"
    solar = getattr(state, "solar", None)
    feedin = getattr(solar, "feedinpower", None) if solar is not None else None
    soc = getattr(solar, "soc", None) if solar is not None else None
    rate = None
    engine = getattr(state, "learning_engine", None)
    zyklen = getattr(getattr(engine, "data", None), "cycles", None)
    if zyklen:
        letzter = zyklen[-1]
        if isinstance(letzter, dict):
            rate = letzter.get("rate_unten_c_h")
    # Achtung: die Lern-Engine verbucht einen Zyklus erst NACH dem Abschalten.
    # Beim Melden einer Boiler-Max-Abschaltung ist zyklen[-1] daher der
    # VORHERIGE Lauf, nicht der gerade beendete - deshalb lautet das Etikett
    # "vorheriger Lauf". Im Betriebslog 02.10.2026, 12:19 standen so 19,9 C/h
    # in der Meldung, waehrend der beendete Lauf mit 5,19 C/h gelernt wurde.
    return (
        f"{regel_text} | "
        f"PV={_fmt_float(feedin, 'W')} | "
        f"SOC={_fmt_float(soc, '%')} | "
        f"Rate(vorheriger Lauf)={_fmt_float(rate, 'C/h', 1)}"
    )


#: Regeln, bei denen die Startquelle ueber die Mindestlaufzeit entscheidet:
#: mit PV/Batterie gilt die kurze PV-Schutzzeit, mit Netz die volle.
_QUELLENABHAENGIGE_MINDESTLAUFZEIT_REGELN = {"CalcStart-Mittag", "CalcStart-Abend", "Abweichung"}


def _ist_pv_gesteuerter_lauf(name, quelle=None) -> bool:
    """True, wenn der laufende Kompressor-Lauf von einer PV-/Einspeisung-
    Regel gestartet wurde (fuer die PV-Mindestlaufzeit-Entkopplung).

    CalcStart und Abweichung zaehlen nur dann dazu, wenn sie mit PV oder
    Batterie gestartet sind (Befund 18.10.2026): CalcStart startet
    quellengesteuert oder als Netz-Notfall. Im Betriebslog 14.09.-18.10.2026
    startete er 8 Laeufe; fuer den Lauf 17:40-17:53 galt deshalb die volle
    60-min-Mindestlaufzeit, obwohl das Ziel nach 13,5 min erreicht war - der
    Lauf endete erst durch die Overshoot-Vorhersage (Alarm). Die Quelle steht
    beim Start fest (`state.control.source_at_start`); fehlt sie, bleibt es
    bei der vollen Mindestlaufzeit (konservativ).

    BEFUND 01.11.2026: Die Abweichungs-Regel fehlte in dieser Liste. Ein
    Schichtungs-Warmstart um 09:00 (oben 57 C, unten 21 C) wurde ueber
    880 W PV-Erzeugung freigegeben, lief aber 60 min weiter, obwohl
    AdaptivePV nach 5 min "Speicher oben voll" meldete - 55 min Netz/Batterie
    ohne Nutzen. Auch hier entscheidet jetzt die Startquelle.
    """
    if not isinstance(name, str) or not name:
        return False
    if name in _QUELLENABHAENGIGE_MINDESTLAUFZEIT_REGELN:
        return str(quelle or "").strip().lower() in ("pv", "batterie")
    return name in ("Einspeisung", "AdaptivePV") or name.startswith("PV_")


def _quelle_fuer_mindestlaufzeit(state, regel_name):
    """Startquelle des laufenden Zyklus (fuer CalcStart und Abweichung).

    ``source_at_start`` setzt der Hardware-Start (main.set_kompressor_status);
    ``source_current`` traegt die Quelle des laufenden Betriebs. Nur wenn dabei
    PV oder Batterie steht, darf ein quellenabhaengiger Lauf die kurze
    PV-Mindestlaufzeit nutzen - ein Netz-Start behaelt die volle.
    """
    if not isinstance(regel_name, str) or regel_name not in _QUELLENABHAENGIGE_MINDESTLAUFZEIT_REGELN:
        return None
    control = getattr(state, "control", None)
    for feld in ("source_at_start", "source_current", "_lauf_start_source"):
        wert = getattr(control, feld, None)
        if isinstance(wert, str) and wert.strip():
            return wert
    return None


def _effektive_mindestlaufzeit(state, min_laufzeit, regel_name=None) -> timedelta:
    """Effektive Mindestlaufzeit fuer den aktuellen Lauf.

    Die JSON-Fachkonfiguration ist die fuehrende Quelle: Netz-/Batterie-
    laeufe duerfen nicht auf einen veralteten INI-Wert verkuerzt werden.
    PV-/Einspeisungslaeufe duerfen dagegen nach der konfigurierten
    Hardware-Schutzzeit enden. PV_Mindestlaufzeit wird nur fuer PV_Regeln
    verwendet; Batterie bleibt bewusst im Schutzbereich der vollen
    Mindestlaufzeit.
    """
    basis = min_laufzeit if isinstance(min_laufzeit, timedelta) else timedelta()
    # Ohne benannte Regel bleibt der uebergebene Basiswert erhalten.
    # ACHTUNG: `handle_compressor_on` kann `active_rule_name` NICHT nutzen -
    # determine_mode_and_setpoints loescht das Feld im Aus-Zustand, und
    # genau dort laeuft der Start. Der Aufrufer muss daher `regel_name`
    # uebergeben (der Gewinner der Regelbewertung).
    if regel_name is None:
        return basis
    if regel_name == "Legionellen":
        # NUTZERANFORDERUNG (25.10.2026): Ein einmaliges Erreichen der
        # Zieltemperatur (60 C unten) beendet das Heizen sofort. Mit der
        # normalen Mindestlaufzeit (60 min) wuerde der Speicher nach dem
        # Erreichen weiter aufgeheizt - genau das soll nicht passieren.
        # Der Kompressor ist durch die Mindestpause weiter geschuetzt.
        return timedelta()
    if regel_name == "Notfallschutz":
        # BEFUND 09.11.2026 (Log 06:56-11:17): Ein Notfallschutz-Lauf endet
        # PLANMAESSIG am Ausschaltpunkt des oberen Fuehlers (38 C). Bei
        # oben 34,3 C sind das 3,7 K Hub - bei 6 C/h rund 37 min. Gegen die
        # normale Mindestlaufzeit (60 min) gerechnet war JEDE solche Fahrt
        # ein Laufzeit-Bruch, und die Start-Antizipation verweigerte den
        # Start dauerhaft (sie loest sich erst bei oben ~31,8 C - der
        # Speicher kuehlte 4 h aus, statt zu heizen).
        # Eigene, kurze Schutzzeit: verhindert nur das sofortige Abwuergen.
        # Boiler-Maximum, Ueberhitzungsschutz und Mindestpause bleiben.
        cfg_notfall = getattr(
            getattr(state, "priority_config", None), "notfallschutz", None)
        notfall_min = getattr(cfg_notfall, "mindestlaufzeit_min", None)
        if (
            isinstance(notfall_min, (int, float))
            and not isinstance(notfall_min, bool)
            and float(notfall_min) > 0
        ):
            return timedelta(minutes=float(notfall_min))
    if _ist_pv_gesteuerter_lauf(regel_name, _quelle_fuer_mindestlaufzeit(state, regel_name)):
        cfg = getattr(getattr(state, "priority_config", None), "zyklus", None)
        wert = getattr(cfg, "pv_min_laufzeit_minuten", None)
        if isinstance(wert, (int, float)) and not isinstance(wert, bool):
            return timedelta(minutes=max(float(wert), 0.0))

    cfg = getattr(getattr(state, "priority_config", None), "zyklus", None)
    json_wert = getattr(cfg, "mindestlaufzeit_minuten", None)
    if isinstance(json_wert, (int, float)) and not isinstance(json_wert, bool):
        return max(basis, timedelta(minutes=max(float(json_wert), 0.0)))
    return basis


def _effektive_ueberhitzung_schwelle(state) -> float:
    """Ueberhitzungsschwelle inkl. Legionellen-Bypass.

    Nutzeranforderung: Waehrend einer aktiven Legionellenfahrt wird
    ueberhitzung_c dynamisch auf legionellen_max_temp_c (z.B. 65C) angehoben,
    damit der Ueberhitzungsschutz die Prophylaxefahrt (Ziel 60/65C) nicht
    vorzeitig abbricht.

    Seit der Nutzeranforderung „Schutz bleibt oben, bis der Boiler wieder
    abgekuehlt ist" gilt die Anhebung auch im Nachlauf/der Abkuehlphase
    (``_erhoehtes_legionellen_limit``) - sonst wuerde ein Start mit oben 60C
    sofort am 58er-Schutz abgebrochen, obwohl das Boiler-Max noch auf 65C steht.
    """
    cfg = getattr(state, "priority_config", None)
    sicherheit = getattr(cfg, "sicherheit", None)
    base = getattr(sicherheit, "ueberhitzung_c", 58.0)
    if not isinstance(base, (int, float)):
        base = 58.0
    # Legionellen aktiv ODER temp_override gesetzt (robust gegen MagicMocks /
    # Neustart-Zustaende, in denen legionellen_aktiv evtl. erst im naechsten
    # Lifecycle-Zyklus wieder True ist) - plus Nachlauf/Abkuehlphase.
    legionellen_limit = pcl._erhoehtes_legionellen_limit(state, sicherheit)
    if (
        legionellen_limit is not None
        and legionellen_limit > float(base)
    ):
        return float(legionellen_limit)
    return float(base)


def _pruefe_nachtabschaltung(state, now, min_laufzeit, regel_name=None):
    """Passt die Mindestlaufzeit vor der Nachtabschaltung (bis_uhr)?

    Nutzerwunsch 28.09.2026: "vor jedem Einschalten pruefen, ob nicht vor
    Ende der Mindestlaufzeit es zur Nachtabschaltung kommt."

    Ein Start um 21:40 mit 60 min Mindestlaufzeit wuerde bis 22:40 laufen
    und damit ueber den Cutoff hinaus. Ohne diese Pruefung wuerde der Lauf
    entweder hart im Min-Lauf-Zwang abgebrochen (Hardware-Stress) oder -
    schlimmer - der Cutoff waere wirkungslos.

    Ein Start um 03:00 ist durch die Nachtsperre ohnehin gesperrt; hier
    zaehlt nur der Fall, dass der Cutoff noch am selben Tag kommt.

    Rueckgabe: (erlaubt, begruendung_bei_gesperrt)
    """
    cfg = getattr(state, "priority_config", None)
    nf_cfg = getattr(cfg, "notfallschutz", None)
    cutoff = getattr(nf_cfg, "bis_uhr", None)
    if not isinstance(cutoff, (int, float)) or isinstance(cutoff, bool):
        return True, None       # kein Cutoff konfiguriert -> alte Logik
    if int(cutoff) <= 0 or int(cutoff) > 23:
        return True, None       # ungueltiger Wert -> json_config.validiert bereits

    # Legionella laeuft bewusst ueber die Nacht (Ziel 60 C, bis zu
    # max_duration_hours) und MUSS starten duerfen, sonst faellt die
    # Prophylaxe aus. Erkannt ueber den aktiven Lauf ODER die bestaetigte
    # Wunschregel "Legionellen" (sonst wuerde der Start am Vorabend greifen,
    # wenn legionellen_aktiv erst nach dem Hardware-Start gesetzt wird).
    if pcl._effektives_legionellen_limit(state) is not None or (
        regel_name == "Legionellen"
    ):
        return True, None

    jetzt = now if isinstance(now, datetime) else None
    if jetzt is None:
        return True, None       # keine Zeitbasis -> nicht blockieren

    eff_ml = _effektive_mindestlaufzeit(state, min_laufzeit, regel_name=regel_name)
    if eff_ml <= timedelta():
        return True, None

    ende = jetzt + eff_ml
    # Nur der heutige Cutoff zaehlt. Laeuft der Start nach dem Cutoff, ist
    # der naechste Cutoff erst morgen - das regelt die Nachtsperre.
    ziel = jetzt.replace(
        hour=int(cutoff), minute=0, second=0, microsecond=0
    )
    if ziel <= jetzt:
        return True, None

    rest = ziel - jetzt
    return (
        True,
        None,
    ) if eff_ml <= rest else (
        False,
        f"Mindestlaufzeit ({int(eff_ml.total_seconds() // 60)} min) "
        f"endet erst {ende:%H:%M}, Nachtabschaltung ist {int(cutoff):02d}:00 "
        f"(noch {int(rest.total_seconds() // 60)} min)",
    )


