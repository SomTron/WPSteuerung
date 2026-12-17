"""Setpoint-/Sollwert-Helfer (Router-Split aus priority_control_logic).

Die Funktionen sind weitgehend rein (Zustand kommt als ``state``/``config``
herein). Fuer gemeinsame Globals (Konstanten, _gelerntes_morgenfenster) wird
zur Laufzeit auf ``priority_control_logic`` zugegriffen (``pcl.<name>``), damit
die Modul-Konstanten/Helfer dort die einzige Quelle bleiben.
"""
from json_config import WPSteuerungConfig
from priority_control import RegelErgebnis

import priority_control_logic as pcl


def wende_sommer_offset_an(config) -> None:
    """Wendet die Sommermodus-Absenkungen auf eine (Kopie-)Config an.

    Hintergrund (Nutzeranforderung): Bei mehrtaetig gutem PV-Wetter soll der
    Boiler-Buffer bewusst NICHT voll aufgebaut werden - die maximale
    Temperatur wird minimiert, da morgen wieder genug PV-Strom kommt.

    - calculated_start.solltemperatur_c und alle Etappenziele werden um
      temperatur_offset_c veraendert; der Abweichungs-Soll bleibt unveraendert
    - PV-Regeln + AdaptivePV: ausschalten_bei_c += pv_ausschalt_offset_c
      (PV-Shaping laeuft bei Dauer-Sonne z.B. nur bis 46 statt 48C),
      geklemmt, damit die Einschalthysterese erhalten bleibt.
    """
    offset = config.sommer_modus.temperatur_offset_c
    calc = config.calculated_start
    untere_grenze = 20.0
    obere_grenze = max(untere_grenze, float(calc.tmax_c) - 1.0)
    calc.solltemperatur_c = min(
        max(float(calc.solltemperatur_c) + offset, untere_grenze), obere_grenze
    )
    for etappe in calc.etappen:
        etappe.solltemperatur_c = min(
            max(float(etappe.solltemperatur_c) + offset, untere_grenze),
            obere_grenze,
        )

    pv_offset = config.sommer_modus.pv_ausschalt_offset_c
    einschalt_offset = getattr(
        config.sommer_modus, "pv_einschalt_offset_c", pv_offset
    )
    for pv in config.pv_regeln:
        neuer_aus = pv.ausschalten_bei_c + pv_offset
        # Klemme: Ausschaltpunkt bleibt mind. 2K ueber dem Einschaltpunkt
        pv.ausschalten_bei_c = max(neuer_aus, pv.einschalten_bei_c + 2.0)
        # NEU (Sommer-Hysterese): Einschaltpunkt synchron senken (42 -> 40C),
        # damit die Hysterese im Sommer nicht schrumpft und es nicht taktet.
        pv.einschalten_bei_c = max(pv.einschalten_bei_c + einschalt_offset, 20.0)

    # --- NEU: Auch Einspeisung im Sommermodus kappen (wie PV-Regeln) ---
    # Die Einspeisung-Regel (Prio 83) ist die hoechste Heiz-Prioritaet und
    # heizte bisher ungebremst bis 48C, obwohl der Boiler im Sommer jeden
    # Tag wieder PV bekommt. Mit diesem Offset senkt sie ihr Ziel auf 46C
    # (ausschalten_bei_c=48 + pv_ausschalt_offset_c=-2 = 46C).
    einsp_aus = config.einspeisung.ausschalten_bei_c + pv_offset
    # Klemme: Ausschaltpunkt nicht unter 42C (Regel hat keinen eigenen EP)
    config.einspeisung.ausschalten_bei_c = max(einsp_aus, 42.0)

    apv = config.adaptive_pv
    # Absoluter Boden 42C, damit die Regel nicht wirkungslos/kippelig wird
    apv.tmax_c = max(apv.tmax_c + pv_offset, 42.0)

    # --- NEU (Nutzerwunsch 10.11.2026): PV-Ueberschuss im Sommer spaeter ---
    # Im Winter ist jeder Ueberschuss wertvoll (ab 500 W heizen). Im Sommer
    # scheint die Sonne fast taeglich: Wuerde die Regel schon bei 500 W
    # heizen, waere der Speicher am Vormittag voll, kuehlte bis zum Abend aus
    # und die Einspeisung muesste gar nicht begrenzt werden. Deshalb gilt im
    # Sommer-Modus die hoehere Schwelle `einspeisung_min_watt_sommer`
    # (Auslegung 5000 W, Netzlimit ist 7500 W). Die Temperaturgrenzen werden
    # wie bei den PV-Regeln mit abgesenkt, damit die Hysterese erhalten bleibt.
    ueb_cfg = getattr(config, "pv_ueberschuss", None)
    if ueb_cfg is not None:
        ueb_cfg.ausschalten_bei_c = max(
            ueb_cfg.ausschalten_bei_c + pv_offset, 42.0
        )
        ueb_cfg.einschalten_bei_c = max(
            ueb_cfg.einschalten_bei_c + einschalt_offset, 20.0
        )
        sommer_schwelle = float(
            getattr(ueb_cfg, "einspeisung_min_watt_sommer", 0.0) or 0.0
        )
        if sommer_schwelle > 0.0:
            ueb_cfg.einspeisung_min_watt = sommer_schwelle
def _extract_einschaltpunkt(
    ergebnis: RegelErgebnis, config: WPSteuerungConfig
) -> float:
    """Extrahiert den Einschaltpunkt aus dem Regel-Ergebnis fuer Statusanzeige."""
    name = ergebnis.name

    if name.startswith("PV_"):
        # PV-Regel: Finde die passende
        for pv in config.pv_regeln:
            if pv.name == name:
                return pv.einschalten_bei_c
    elif name == "Komfort":
        return config.komfort.komfort_einschalten_bei_c
    elif name == "Zeitfenster":
        return config.zeitfenster.max_temp_fuer_einschalten_c
    elif name == "Abweichung":
        return (
            config.abweichung.solltemperatur_c
            - config.abweichung.einschalten_bei_abweichung_k
        )
    elif name == "Forecast":
        return config.forecast.t_vorheiz_ab_c
    elif name == "AdaptivePV":
        adaptive_cfg = getattr(config, "adaptive_pv", None)
        direct = getattr(adaptive_cfg, "einschalten_bis_c", None)
        if isinstance(direct, (int, float)) and not isinstance(direct, bool):
            return float(direct)
        t_max = getattr(adaptive_cfg, "tmax_c", None)
        if isinstance(t_max, (int, float)) and not isinstance(t_max, bool):
            return float(t_max) - 3.0
        return config.sicherheit.max_temp_c
    elif name.startswith("CalcStart"):
        return config.calculated_start.solltemperatur_c
    elif name.startswith("MinTemp-"):
        for eintrag in config.mindest_temp.eintraege:
            if name == f"MinTemp-{eintrag.name}":
                return eintrag.min_temp_c
    elif name == "Batterie":
        return config.batterie.einschalten_bei_c
    elif name == "Einspeisung":
        direct = getattr(config.einspeisung, "einschalten_bis_c", None)
        if isinstance(direct, (int, float)) and not isinstance(direct, bool):
            return float(direct)
        return config.einspeisung.ausschalten_bei_c - 6.0  # Anzeige-Wert
    elif name == "Notfallschutz":
        return config.notfallschutz.einschalten_bei_c
    elif name == "Legionellen":
        return config.legionellen.target_temp_c - 5.0  # EIN unter 55C

    return config.sicherheit.max_temp_c


def _pv_quelle_aktiv(state) -> bool:
    """True nur bei aktueller, zentral bestätigter PV-Quelle."""
    source = getattr(getattr(state, "solar", None), "energy_source", None)
    if isinstance(source, str) and source.lower() in {"pv", "solar"}:
        return True
    if source is not None and not isinstance(source, str):
        return False
    acpower = getattr(getattr(state, "solar", None), "acpower", None)
    feedin = getattr(getattr(state, "solar", None), "feedinpower", None)
    try:
        return (
            float(acpower) >= 50.0
            and float(feedin) >= -50.0
            and not bool(getattr(state, "solar_stale", False))
        )
    except (TypeError, ValueError, OverflowError):
        return False


def _solarziel_c(config: WPSteuerungConfig) -> float:
    """Kleinstes konfiguriertes Solarziel; Sommermodus kann es z. B. auf 46 senken."""
    ziele = []
    if getattr(config, "adaptive_pv", None) is not None:
        ziele.append(float(config.adaptive_pv.tmax_c))
    if getattr(config, "forecast", None) is not None:
        ziele.append(float(config.forecast.tmax_c))
    if getattr(config, "einspeisung", None) is not None:
        ziele.append(float(config.einspeisung.ausschalten_bei_c))
    ziele.extend(float(regel.ausschalten_bei_c) for regel in config.pv_regeln)
    return min(ziele, default=float(config.sicherheit.max_temp_c))


def _setpoints_ohne_gewinner(state, config: WPSteuerungConfig) -> tuple[float, float]:
    """Liefert EIN-/AUS-Setpoint, wenn keine Regel eine klare Aktion hat.

    Ohne PV gilt das effektive CalcStart-Ziel (inkl. Sommer-/Bademodus).
    Mit PV gilt das tatsaechlich gueltige Solarziel statt pauschal 48 °C.
    Bei gleichzeitig aktivem Urlaubsmodus wird fuer das normale Auslaufen der
    urspruengliche CalcStart-Soll verwendet, nicht der Bademodus-Wert.
    """
    max_temp = float(config.sicherheit.max_temp_c)
    if _pv_quelle_aktiv(state):
        ausp = min(
            _solarziel_c(config), pcl.MAX_SOLAR_BUFFER_TEMP_C, max_temp
        )
    else:
        calc = getattr(config, "calculated_start", None)
        if getattr(state, "urlaubsmodus_aktiv", False):
            calc = getattr(
                getattr(state, "priority_config", None), "calculated_start", calc
            )
        basis = float(
            getattr(calc, "solltemperatur_c", pcl.BASIS_COMFORT_TEMP_C)
        )
        ausp = min(max(basis, 0.0), max_temp)
    return max_temp, ausp


def _calcstart_basis_soll(ergebnis: RegelErgebnis, config: WPSteuerungConfig) -> float:
    """Wirksames CalcStart-Ziel inkl. der gewaehlten Etappe."""
    calc = config.calculated_start
    regel_dict = getattr(ergebnis, "regel_dict", None) or {}
    plan = regel_dict.get("etappen") or []
    dringend = next((e for e in plan if e.get("dringendste")), None)
    if dringend is None:
        etappen_name = None
        if ergebnis.name.endswith("-Mittag"):
            etappen_name = "mittag"
        elif ergebnis.name.endswith("-Abend"):
            etappen_name = "abend"
        if etappen_name is not None:
            dringend = next(
                (
                    e for e in plan
                    if str(e.get("name", "")).strip().lower() == etappen_name
                ),
                None,
            )
    if dringend is None and len(plan) == 1:
        dringend = plan[0]
    if dringend is not None and dringend.get("solltemperatur_c") is not None:
        return float(dringend["solltemperatur_c"])
    return float(calc.solltemperatur_c)


def _begrenze_ohne_pv(
    ergebnis: RegelErgebnis,
    setpoint: float,
    state,
    config: WPSteuerungConfig,
) -> float:
    """42°C Basisziel; ein laufender Wunsch darf mit PV bis 48°C werden."""
    name = ergebnis.name
    if name in {"Legionellen", "Notfallschutz"}:
        return float(setpoint)
    bademodus = bool(getattr(state, "bademodus_aktiv", False))
    basis_comfort = pcl.BASIS_COMFORT_TEMP_C
    if bademodus:
        # Der Bademodus ist jetzt eine direkte CalcStart-Sollwert-erhoehung.
        # Bei einer Gewinner-Etappe gilt deren erhoehtes Ziel, nicht das
        # globale Soll der anderen CalcStart-Etappe.
        if name.startswith("CalcStart"):
            basis_comfort = _calcstart_basis_soll(ergebnis, config)
        else:
            basis_comfort = max(
                basis_comfort, float(config.calculated_start.solltemperatur_c)
            )
    if _pv_quelle_aktiv(state):
        solarziel = min(_solarziel_c(config), pcl.MAX_SOLAR_BUFFER_TEMP_C)
        if ergebnis.einschalten is True:
            return solarziel
        # Eine bestaetigte PV-Abschaltung darf nicht auf 42 C verwassert werden.
        return min(float(setpoint), solarziel)
    return min(float(setpoint), basis_comfort)


def _extract_ausschaltpunkt(
    ergebnis: RegelErgebnis, config: WPSteuerungConfig
) -> float:
    """Extrahiert den Ausschaltpunkt aus dem Regel-Ergebnis fuer Statusanzeige."""
    name = ergebnis.name

    if name.startswith("PV_"):
        for pv in config.pv_regeln:
            if pv.name == name:
                return pv.ausschalten_bei_c
    elif name == "Komfort":
        return config.komfort.ausschalten_bei_c
    elif name == "Zeitfenster":
        return config.zeitfenster.max_temp_fuer_einschalten_c
    elif name == "Abweichung":
        return (
            config.abweichung.solltemperatur_c
            - config.abweichung.ausschalten_bei_abweichung_k
        )
    elif name == "Forecast":
        return config.forecast.tmax_c
    elif name == "AdaptivePV":
        return config.adaptive_pv.tmax_c
    elif name.startswith("CalcStart"):
        return config.calculated_start.tmax_c
    elif name.startswith("MinTemp-"):
        for eintrag in config.mindest_temp.eintraege:
            if name == f"MinTemp-{eintrag.name}":
                return eintrag.min_temp_c + eintrag.hysterese_k
    elif name == "Batterie":
        return config.batterie.ausschalten_bei_c
    elif name == "Einspeisung":
        return config.einspeisung.ausschalten_bei_c
    elif name == "Notfallschutz":
        return config.notfallschutz.ausschalten_bei_c
    elif name == "Legionellen":
        return config.legionellen.target_temp_c

    return config.sicherheit.max_temp_c


def _gelerntes_morgenfenster_mit_bonus(state, learning_engine, wochentag=None):
    """Morgenfenster + Komfort-Bonus (Punkt B): Bei Verletzungen 0.5h Vorlauf."""
    fenster = pcl._gelerntes_morgenfenster(learning_engine, wochentag)
    if fenster is None:
        return None
    bonus = 0.0
    if learning_engine is not None:
        bonus = getattr(learning_engine, "get_komfort_bonus_vorlauf", lambda: 0.0)()
    if bonus > 0:
        fruehe, spaete = fenster
        fenster = (max(fruehe - bonus, 4.5), spaete)
    return fenster