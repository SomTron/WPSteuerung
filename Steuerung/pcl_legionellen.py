"""Legionellen-/Boiler-Maximum-Helfer (Router-Split aus priority_control_logic).

Die Funktionen lesen gemeinsamen Zustand ausschliesslich ueber das uebergebene
``state``/``cfg`` und greifen fuer Modul-Globals (datetime, timedelta,
_now_for_state, LEGIONELLEN_ABKUEHL_MAX_H) auf ``priority_control_logic`` zu.
Grund: Tests patchen ``priority_control_logic.datetime`` - ein ``from
priority_control_logic import datetime`` wuerde den gepatchten Wert nicht sehen.
"""
import priority_control_logic as pcl


def _effektives_legionellen_limit(state, include_requested: bool = True):
    """Gibt das harte Legionellenlimit zurueck, ohne Schutzpfade abzuschalten.

    Waehrend eines bestaetigten Laufs zaehlen ``legionellen_aktiv`` und der
    gesetzte Override. Vor dem ersten Hardware-Start muss ausserdem die bereits
    bestaetigte Wunschregel ``Legionellen`` beruecksichtigt werden: Sonst prueft
    der Boiler-Naehe-Guard noch mit 48C und blockiert einen gueltigen Start bei
    z.B. 45C. Andere Schutzmechanismen (Sensor, Verdampfer, Druck, Pause,
    Verifikation) bleiben davon unberuehrt.
    """
    cfg = getattr(state, "priority_config", None)
    lle_cfg = getattr(cfg, "legionellen", None)
    limit = getattr(lle_cfg, "legionellen_max_temp_c", None)
    if not isinstance(limit, (int, float)) or isinstance(limit, bool):
        return None
    limit = float(limit)
    aktiv = getattr(state, "legionellen_aktiv", False) is True
    override = getattr(state, "legionellen_temp_override", None)
    override_aktiv = isinstance(override, (int, float)) and not isinstance(override, bool)
    control = getattr(state, "control", None)
    requested = (
        include_requested
        and getattr(control, "requested_rule_name", None) == "Legionellen"
    )
    if aktiv or override_aktiv or requested:
        return limit
    return None


def _boiler_max_fuehler_und_temp(state, cfg):
    """Ermittelt (fuehler_name, temp) fuer das harte Boiler-Maximum.

    Der Fuehler kommt aus ``sicherheit.boiler_max_fuehler`` (aktiv: ``"unten"``).
    ``"max"`` nimmt den HEISSESTEN verfuegbaren Fuehler (Alternative fuer stark
    geschichtete Boiler) und aendert das Abschaltverhalten. Der Schutz des
    OBEREN Bereichs ist bewusst NICHT diese Ebene, sondern der
    Ueberhitzungsschutz (58/65 C auf ``t_oben``): Ein 48-C-Deckel auf ``oben``
    wuerde das Nachheizen eines geschichteten Boilers (oben warm, unten kalt,
    z. B. nach einer Zapfung) abschneiden und den Boiler am Limit takten.
    """
    fuehler_cfg = getattr(cfg, "boiler_max_fuehler", None) or "unten"
    sensors = getattr(state, "sensors", None)
    if fuehler_cfg == "max":
        kandidaten = []
        for name in ("oben", "mittig", "unten"):
            wert = getattr(sensors, f"t_{name}", None)
            if isinstance(wert, (int, float)) and not isinstance(wert, bool):
                kandidaten.append((float(wert), name))
        if not kandidaten:
            return fuehler_cfg, None
        # Bei Gleichstand gewinnt der hoehere Name ("unten" > "mittig" > "oben");
        # fuer die Abschaltung ist ohnehin der Wert entscheidend.
        wert, name = max(kandidaten, key=lambda item: item[0])
        return name, wert
    wert = getattr(sensors, f"t_{fuehler_cfg}", None)
    if not isinstance(wert, (int, float)) or isinstance(wert, bool):
        return fuehler_cfg, None
    return fuehler_cfg, float(wert)


def _vergangen_seit(state, ende):
    """Zeitdifferenz jetzt - ende (tz-sicher); None wenn nicht bestimmbar."""
    if not isinstance(ende, pcl.datetime):
        return None
    try:
        jetzt = pcl._now_for_state(state)
        if jetzt.tzinfo is None and ende.tzinfo is not None:
            jetzt = jetzt.replace(tzinfo=ende.tzinfo)
        elif jetzt.tzinfo is not None and ende.tzinfo is None:
            ende = ende.replace(tzinfo=jetzt.tzinfo)
        return jetzt - ende
    except (TypeError, ValueError):
        return None
def _legionellen_abkuehlphase_aktiv(state, cfg) -> bool:
    """True, solange `oben` nach der Prophylaxe noch nicht deutlich abgekuehlt ist.

    Nutzeranforderung: Das angehobene Limit gilt so lange weiter, bis der
    Boiler OBEN das normale Limit DEUTLICH unterschritten hat
    (`max_temp_c - boiler_max_hysterese_k`, Standard 46 C). Sonst wuerde das
    48-C-Limit einen noch heissen, nur passiv abkuehlenden Boiler sofort
    abwuergen. Begrenzt auf LEGIONELLEN_ABKUEHL_MAX_H Stunden.
    """
    limit = getattr(cfg, "max_temp_c", None)
    hyst = getattr(cfg, "boiler_max_hysterese_k", 2.0)
    if not isinstance(limit, (int, float)) or isinstance(limit, bool):
        return False
    if not isinstance(hyst, (int, float)) or isinstance(hyst, bool):
        hyst = 2.0
    sensors = getattr(state, "sensors", None)
    oben = getattr(sensors, "t_oben", None)
    if not isinstance(oben, (int, float)) or isinstance(oben, bool):
        return False
    if float(oben) <= float(limit) - float(hyst):
        return False
    vergangen = _vergangen_seit(state, getattr(state, "legionellen_end_time", None))
    if vergangen is None:
        return False
    return bool(pcl.timedelta() <= vergangen <= pcl.timedelta(hours=pcl.LEGIONELLEN_ABKUEHL_MAX_H))


def _legionellen_nachlauf_aktiv(state, cfg) -> bool:
    """True, solange das angehobene Limit nach der Prophylaxe gilt.

    Nach dem Ende der Legionellenprophylaxe bleibt der Boiler bewusst sehr
    heiss. Ohne diesen Nachlauf wuerde das 48-C-Limit sofort greifen und jeden
    weiteren Lauf abwuergen, bis der Boiler wieder abgekuehlt ist - die
    Solltemperatur zu halten waere dann nicht mehr moeglich.

    Zwei Bedingungen (ODER), beide nur wenn `legionellen_nachlauf_min > 0`:
    * Zeitnachlauf: innerhalb `legionellen_nachlauf_min` nach dem Fahrtende.
    * Abkuehlphase: `oben` hat das normale Limit noch nicht deutlich
      unterschritten (max. LEGIONELLEN_ABKUEHL_MAX_H Stunden).
    """
    nachlauf = getattr(cfg, "legionellen_nachlauf_min", 0.0)
    if not isinstance(nachlauf, (int, float)) or isinstance(nachlauf, bool):
        return False
    if nachlauf <= 0:
        return False
    if _legionellen_abkuehlphase_aktiv(state, cfg):
        return True
    vergangen = _vergangen_seit(state, getattr(state, "legionellen_end_time", None))
    if vergangen is None:
        return False
    return bool(vergangen <= pcl.timedelta(minutes=float(nachlauf)))


def _erhoehtes_legionellen_limit(state, sicher_cfg):
    """Angehobenes Legionellen-Limit, solange es gilt - sonst None.

    Gilt waehrend einer aktiven/angeforderten Fahrt sowie im Nachlauf
    (Zeit- ODER Abkuehlphase, siehe _legionellen_nachlauf_aktiv). Damit nutzen
    Boiler-Maximum UND Ueberhitzungsschutz dieselbe Anhebung.
    """
    limit = _effektives_legionellen_limit(state)
    if limit is not None:
        return limit
    if not _legionellen_nachlauf_aktiv(state, sicher_cfg):
        return None
    lle_cfg = getattr(getattr(state, "priority_config", None), "legionellen", None)
    kandidat = getattr(lle_cfg, "legionellen_max_temp_c", None)
    if isinstance(kandidat, (int, float)) and not isinstance(kandidat, bool):
        return float(kandidat)
    return None


def _schichtungsdeckel_aktiv(state):
    """Aktuell wirksamer Schichtungsdeckel - oder None.

    Der Deckel entsteht im Schichtungs-Warmstart der Abweichungs-Regel
    ("oben warm, unten kalt") und begrenzt den Oberfuehler auf
    `oben beim Start + schichtung_max_steig_k`.

    Waehrend einer Legionellenfahrt (und im Nachlauf) ist genau dieses
    Weiterheizen der oberen Schicht gewollt: Ziel 60 C. Boiler-Maximum und
    Ueberhitzungsschutz stehen dort ueber `_erhoehtes_legionellen_limit` auf
    `legionellen_max_temp_c` (65 C) - der Deckel war die einzige Grenze ohne
    diese Ausnahme. Der Deckel wird in diesem Fall verworfen, die BASIS
    (`schichtung_oben_start`) bleibt stehen (siehe `_spiegele_schichtungsdeckel`).
    """
    control = getattr(state, "control", None)
    deckel = getattr(control, "schichtung_oben_max", None)
    if deckel is None:
        return None
    sicher_cfg = getattr(getattr(state, "priority_config", None), "sicherheit", None)
    if _erhoehtes_legionellen_limit(state, sicher_cfg) is None:
        return deckel
    # Legionellenfahrt oder Nachlauf: Deckel ausser Kraft setzen (nicht die
    # Basis - siehe Docstring).
    control.schichtung_oben_max = None
    return None


def _boiler_max_info(state):
    """Infos zum harten Boiler-Maximum: (temp, limit, wiederein, fuehler).

    temp kann None sein (Fuehler fehlt) -> die Pruefungen entfallen dann.
    Bei aktiver Legionellenprophylaxe UND waehrend des Nachlaufs
    (`sicherheit.legionellen_nachlauf_min` bzw. Abkuehlphase) wird das Limit
    auf legionellen_max_temp_c erhoeht (wenn gesetzt).
    """
    cfg = getattr(getattr(state, "priority_config", None), "sicherheit", None)
    if cfg is None:
        return None, None, None, "unten"
    fuehler, temp = _boiler_max_fuehler_und_temp(state, cfg)
    if temp is None:
        return None, None, None, fuehler
    # Standard-Limit aus Config
    limit = float(getattr(cfg, "max_temp_c", 48.0))
    # Legionellen-Uebersteuerung (Fahrt + Nachlauf/Abkuehlphase). Der
    # Standard-Schutz wird dabei nicht deaktiviert, nur sein Limit angehoben.
    legionellen_limit = _erhoehtes_legionellen_limit(state, cfg)
    if legionellen_limit is not None and legionellen_limit > limit:
        limit = legionellen_limit

    wiederein = limit - float(getattr(cfg, "boiler_max_hysterese_k", 2.0))
    return temp, limit, wiederein, fuehler