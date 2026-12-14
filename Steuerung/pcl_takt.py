"""Takt-/Debounce-/Haltezeit-Helfer (Router-Split aus priority_control_logic).

Fuer gemeinsame Globals (_now_for_state, _REAL_DATETIME,
GEWINNER_MINDESTHALTE_MIN, _fmt_stunde) wird zur Laufzeit auf
priority_control_logic zugegriffen (pcl.<name>), damit dort die einzige
Quelle bleibt.
"""
import logging
from collections import deque
from datetime import timedelta

from logic_utils import check_log_throttle
from priority_control import _fmt_stunde
from utils import to_naive

import priority_control_logic as pcl


def _track_wechsel(state, gewinner_name):
    """Trackt echte Entscheidungswechsel (Punkt D) im letzten 60min-Fenster.

    Nur tatsaechliche Wechsel des Gewinners werden erfasst, nicht jede
    Bewertung (siehe Kommentar unten).
    """
    now = pcl._now_for_state(state)
    hist = getattr(state.control, "_wechsel_historie", None)
    if not isinstance(hist, deque):
        hist = deque()
        try:
            state.control._wechsel_historie = hist
        except (AttributeError, TypeError):
            # Mock-/Alt-States ohne control-Attribut: defensiv ignorieren.
            pass
    # Alte Eintraege immer entfernen - auch ohne neuen Wechsel
    grenze = now - timedelta(hours=1)
    while hist and hist[0][0] < grenze:
        hist.popleft()
    # Nur echte Wechsel erfassen: erster Eintrag oder anderer Gewinner als
    # zuvor. Der Loop laeuft alle ~13 s - ohne diesen Vergleich waechst der
    # Zaehler mit jedem Durchlauf und der Taktschutz feuert dauerhaft,
    # obwohl der Kompressor gar nicht getaktet hat.
    if hist and hist[-1][1] == gewinner_name:
        return
    hist.append((now, gewinner_name))


def _gewinner_debounce(state, modus):
    """Bestaetigt einen Gewinnerwechsel erst nach 2 identischen Bewertungen.

    Hintergrund: Mehrere Regeln teilen sich scharfe Kanten (z.B. Batterie-EIN
    bei unten <= 42.0C gegen Komfort-AUS bei unten >= 42.0C). Sensor-/SOC-
    Jitter an diesen Kanten liess den Gewinner sonst im Sekundentakt pendeln -
    jeder Hub war ein echter Wechsel fuer Taktschutz und Log.
    """
    control = getattr(state, "control", None)
    if control is None:
        return True  # ohne Control-Objekt kein Debouncing moeglich
    if modus == getattr(control, "previous_modus", None):
        control._pending_modus = None
        return False
    pend = getattr(control, "_pending_modus", None)
    name, cnt = pend if isinstance(pend, tuple) else (None, 0)
    if name == modus:
        cnt += 1
    else:
        name, cnt = modus, 1
    try:
        control._pending_modus = (name, cnt)
    except Exception:
        return True
    if cnt >= 2:
        control._pending_modus = None
        return True
    return False


def _gewinner_haltezeit_blockiert(state, modus) -> bool:
    """True, wenn ein frisch bestaetigter Gewinner noch geschuetzt ist (D(c)).

    Ein bestaetigter Gewinnerwechsel darf erst nach ``pcl.GEWINNER_MINDESTHALTE_MIN``
    wieder abgeloest werden; bis dahin bleibt ``previous_modus`` (und damit die
    wirksame Schaltempfehlung) stehen. Ein Wechsel AUF denselben Gewinner ist
    nie blockiert. Robust gegen Mock-States - nur ``getattr``.
    """
    control = getattr(state, "control", None)
    if control is None:
        return False
    if modus == getattr(control, "previous_modus", None):
        return False
    seit = getattr(control, "_gewinner_bestaetigt_seit", None)
    # pcl._REAL_DATETIME statt `datetime`: einige Tests patchen das Modul-Attribut
    # `datetime` (siehe _now_for_state), dann waere `isinstance(x, datetime)`
    # ein TypeError.
    if not isinstance(seit, pcl._REAL_DATETIME):
        return False
    try:
        vergangen_min = (pcl._now_for_state(state) - seit).total_seconds() / 60.0
    except (TypeError, ValueError, OverflowError):
        return False
    return bool(0.0 <= vergangen_min < pcl.GEWINNER_MINDESTHALTE_MIN)


def _taktschutz_blockiert(state, cfg) -> float:
    """Prueft echte Hardware-Schaltvorgaenge und wendet die Zusatzpause an.
    Returns: zusaetzliche Pause in Sekunden (0 = keine Blockade).

    Meldungen erscheinen nur beim Uebergang (Episode startet/endet), nicht
    bei jedem Loop-Durchlauf.
    """
    ts_cfg = getattr(cfg, "taktschutz", None)
    if ts_cfg is None or not getattr(ts_cfg, "aktiv", False):
        return 0.0
    # Regelwechsel bleiben diagnostisch erhalten, fuehren aber nicht mehr zur
    # Hardware-Pause. Produktiv zaehlt nur die in set_kompressor_status()
    # aufgezeichnete Hardware-Historie. Der Fallback dient alten States/Tests.
    hardware_hist = getattr(state.control, "_hardware_wechsel_historie", None)
    hist = hardware_hist if isinstance(hardware_hist, deque) else getattr(
        state.control, "_wechsel_historie", deque()
    )
    kontrolle = getattr(state, "control", None)

    def _merker(wert):
        if kontrolle is not None:
            try:
                kontrolle._taktschutz_aktiv_merker = wert
            except (AttributeError, TypeError):
                # Mock-/Alt-States ohne control-Attribut: defensiv ignorieren.
                pass

    def _episode_beenden():
        if getattr(kontrolle, "_taktschutz_aktiv_merker", False):
            logging.info(
                f"Taktschutz beendet: weniger als "
                f"{ts_cfg.max_wechsel_pro_stunde} Wechsel/h"
            )
            _merker(False)

    if len(hist) < ts_cfg.max_wechsel_pro_stunde:
        _episode_beenden()
        return 0.0
    # Sind die Wechsel innerhalb der letzten Stunde?
    now = pcl._now_for_state(state)
    grenze = now - timedelta(hours=1)
    aktuelle = sum(1 for ts, _ in hist if ts >= grenze)
    if aktuelle >= ts_cfg.max_wechsel_pro_stunde:
        if not getattr(kontrolle, "_taktschutz_aktiv_merker", False):
            # Nur beim Uebergang in die Episode melden - nicht jeden Loop
            logging.warning(
                f"Taktschutz aktiv: {aktuelle} Wechsel/h >= "
                f"{ts_cfg.max_wechsel_pro_stunde}, zusaetzliche Pause "
                f"{ts_cfg.zusatz_pause_minuten} min (Meldung 1x pro Episode)"
            )
            _merker(True)
        return float(ts_cfg.zusatz_pause_minuten * 60.0)
    _episode_beenden()
    return 0.0


# --- Heiz-/Startplan-Log (Nutzerwunsch 28.09.2026, alle 15 min) -----------
#
# Die Meldung ist bewusst kontextabhaengig: Ein "Startplan" ist sinnlos,
# wenn der Kompressor bereits laeuft - dann interessiert die Frage, WANN die
# Solltemperatur erreicht ist und fuer welchen Fuehler (Nutzer-Log 19:13:
# "Startplan (WP laeuft): kein Start geplant - Nachtsperre aktiv").
def _fmt_uhrzeit(dt) -> str:
    try:
        return str(dt.strftime("%H:%M"))
    except (AttributeError, TypeError, ValueError):
        return "?"


def _logge_heizplan(
    state, gewinner, alle_ergebnisse, regelfuehler, sensor_name,
    ziel_c, rate_c_h, now,
) -> None:
    """Alle 15 min entweder die Heizprognose ODER den Startplan melden."""
    jetzt_naiv = to_naive(now) if now is not None else None
    if pcl._last_heizplan_log is not None and jetzt_naiv is not None:
        if jetzt_naiv - pcl._last_heizplan_log < timedelta(
            minutes=pcl._HEIZPLAN_LOG_INTERVAL_MIN
        ):
            return
    pcl._last_heizplan_log = jetzt_naiv

    laeuft = bool(getattr(state.control, "kompressor_ein", False))
    regel_name = getattr(gewinner, "name", None) or "keine Regel"

    if laeuft:
        # Die Ausschaltgrenze der aktiven Regel ist genau das Ziel, das der
        # Lauf erreichen soll (Notfallschutz 38 C, PV 48 C, ...).
        regel_txt = f", {regel_name}" if gewinner is not None else ""
        # CalcStart (Review 14.12.2026): Das Ziel des Laufs ist das ETAPPEN-
        # Ziel (Soll am Etappen-Fuehler, z. B. Mittag 40 C an "mitte"), nicht
        # die Boiler-Max-Sicherheitsgrenze (tmax 48 C). Die Engine-Ausschalt-
        # grenze lieferte im Log "unten 24.3C -> 48.0C, erreicht ca. 13:44" -
        # obwohl die Mittags-Etappe (150 l ab 40 C) um 12:00 erreicht sein
        # soll. Rein diagnostische Prognose - das Regelverhalten aendert sich
        # nicht.
        if str(regel_name).startswith("CalcStart"):
            _et = (getattr(gewinner, "regel_dict", None) or {}).get("etappen") or []
            _dr = next(
                (e for e in _et if isinstance(e, dict) and e.get("dringendste")),
                None,
            ) or next((e for e in _et if isinstance(e, dict)), None)
            if _dr:
                try:
                    if _dr.get("solltemperatur_c") is not None:
                        ziel_c = float(_dr["solltemperatur_c"])
                    if _dr.get("temperaturfuehler"):
                        sensor_name = str(_dr["temperaturfuehler"])
                except (TypeError, ValueError):
                    pass
        if regelfuehler is None or ziel_c is None:
            logging.info(
                f"Heizplan (WP laeuft{regel_txt}): Zieldaten unvollstaendig - "
                "keine Zeitprognose moeglich"
            )
            return
        ziel_txt = f"{float(ziel_c):.1f}C"
        rest_k = float(ziel_c) - float(regelfuehler)
        if rest_k <= 0.05:
            logging.info(
                f"Heizplan (WP laeuft{regel_txt}): {sensor_name} "
                f"{float(regelfuehler):.1f}C hat das Ziel {ziel_txt} bereits erreicht"
            )
            return
        if not isinstance(rate_c_h, (int, float)) or rate_c_h <= 0.2:
            logging.info(
                f"Heizplan (WP laeuft{regel_txt}): {sensor_name} "
                f"{float(regelfuehler):.1f}C -> {ziel_txt}, noch {rest_k:.1f}K, "
                "aber keine brauchbare Heizrate bekannt -> keine Zeitprognose"
            )
            return
        minuten = rest_k / float(rate_c_h) * 60.0
        wann = jetzt_naiv + timedelta(minutes=minuten) if jetzt_naiv else None
        logging.info(
            f"Heizplan (WP laeuft{regel_txt}): {sensor_name} "
            f"{float(regelfuehler):.1f}C -> {ziel_txt}, noch {rest_k:.1f}K "
            f"bei {float(rate_c_h):.1f} C/h -> erreicht ca. {_fmt_uhrzeit(wann)} "
            f"(in {minuten:.0f} min)"
        )
        return

    # Kompressor aus: den berechneten naechsten Start melden.
    # Audit 13.12.2026: Die erste CalcStart-Regel ist die Mittag-Etappe -
    # ihre 12:00-Zielzeit ist abends laengst vorbei und die Zeile meldete
    # einen sinnlosen "Start 12:00" um 18:11. Jetzt gewinnt die erste
    # Regel mit einem Plan in der ZUKUNFT; gibt es keine, die Abend-Regel
    # (naechster relevanter Start) - ihr vergangener Plan bleibt sichtbar,
    # aber als Abend-Ziel gekennzeichet statt als "naechster Start".
    _cs = [e for e in (alle_ergebnisse or []) if e.name.startswith("CalcStart")]
    _jetzt_h = None
    try:
        _jetzt_h = float(jetzt_naiv.hour) + float(jetzt_naiv.minute) / 60.0
    except Exception:
        _jetzt_h = None
    calc = None
    for _e in _cs:
        _p = (_e.regel_dict or {}).get("planned_start_hour")
        if _p is not None and (_jetzt_h is None or float(_p) >= _jetzt_h):
            calc = _e
            break
    if calc is None:
        calc = next((e for e in _cs if e.name.endswith("Abend")), None) or (_cs[0] if _cs else None)
    plan = (calc.regel_dict or {}) if calc is not None else {}
    geplant = plan.get("planned_start_hour")
    if geplant is None:
        grund = (calc.grund if calc is not None and calc.grund else "nicht berechnet")
        if len(grund) > 110:
            grund = grund[:107] + "..."
        logging.info(f"Startplan (WP aus): kein Start geplant - {grund}")
        return
    teile = [f"Startplan (WP aus): naechster Start {_fmt_stunde(geplant)}"]
    spaetester = plan.get("spaetester_start_hour")
    if spaetester is not None:
        teile.append(f"spaetestens {_fmt_stunde(spaetester)}")
    ziel = plan.get("target_hour")
    if ziel is not None:
        teile.append(f"Soll {int(round(float(ziel))):02d}:00")
    for label, schluessel in (
        ("Heizzeit", "hours_needed"),
        ("Restzeit", "time_left_hours"),
    ):
        wert = plan.get(schluessel)
        if isinstance(wert, (int, float)) and not isinstance(wert, bool):
            teile.append(f"{label} {float(wert):.1f}h")
    # Nutzeranfrage 07.12.2026: Die angewandte Lern-Korrektur (EWMA, +/-45 min
    # geklemmt) im Startplan-Zeilen-Format EXPLIZIT zeigen. Bisher floss sie
    # nur unsichtbar in die Heizzeit - aus dem Log war nicht erkennbar, DASS
    # das Learning den Start frueher/spaeter legt. Vorzeichen wie in der
    # WebApp: positiv = frueher, negativ = spaeter. Unter 0,5 min bleibt die
    # Zeile ruhig (kein Rauschen um neutral).
    korr = plan.get("start_korrektur_min")
    if (
        isinstance(korr, (int, float))
        and not isinstance(korr, bool)
        and abs(float(korr)) >= 0.5
    ):
        teile.append(f"Korrektur {float(korr):+.0f}min (gelernt)")
    logging.info(" | ".join(teile))


def _beobachte_schichtung_netz(state, gewinner) -> bool:
    """Beobachtet einen Schichtungs-Warmstart OHNE Quelle (V7).

    Der Warmstart-Zweig der Abweichungs-Regel liegt VOR dem Quellen-Gate und
    koennte theoretisch mit Netzstrom heizen. Im Bestandslog 24.08.-11.10.2026
    trat das nie auf (407 Warmstarts, alle mit PV/Batterie). Damit ein
    Rueckfall sofort auffaellt, zaehlen wir ihn als Flanke (nicht pro Loop)
    und melden ihn gedrosselt - OHNE das Verhalten zu aendern.

    Rueckgabe: True, wenn der aktuell gewinnende Warmstart ohne Quelle laeuft.
    """
    regel_dict = getattr(gewinner, "regel_dict", None)
    aktiv = bool(
        isinstance(regel_dict, dict) and regel_dict.get("schichtung_netz_fallback")
    )
    control = getattr(state, "control", None)
    if control is None:
        return aktiv
    vorher = bool(getattr(control, "_schichtung_netz_aktiv", False))
    try:
        control._schichtung_netz_aktiv = aktiv
    except (AttributeError, TypeError):
        # Mock-/Alt-States ohne control-Attribut: defensiv ignorieren.
        pass
    if aktiv and not vorher:
        try:
            control.schichtung_netz_warmstarts = int(
                getattr(control, "schichtung_netz_warmstarts", 0)
            ) + 1
        except (TypeError, ValueError):
            control.schichtung_netz_warmstarts = 1
        if check_log_throttle(state, "_log_schichtung_netz", interval_minutes=60):
            logging.warning(
                "SCHICHTUNGS-WARMSTART MIT NETZ: die Abweichungs-Regel heizt "
                "ohne PV/Batterie-Quelle (Tiefenschutz). Im Bestandslog trat "
                "das nie auf - bitte Quelle/Schichtung pruefen."
            )
    return aktiv


def _spiegele_schichtungsdeckel(control, regel_dict, t_oben) -> None:
    """Uebernimmt Basis und Deckel des Schichtungs-Warmstarts in den State.

    Ausgelagert aus `determine_mode_and_setpoints`, damit die Logik direkt
    testbar ist (Regression 28.09.2026).

    Kern der Korrektur: Der Deckel der Regel lautet "aktueller Oberwert +
    schichtung_max_steig_k". Uebernimmt man ihn unveraendert, waechst der
    erlaubte Spielraum mit jedem Lauf (55->56, 56->57, ... bis zum
    Ueberhitzungsschutz bei 58 C). Deshalb:

    * Die BASIS ueberlebt Laeufe, solange `oben` nicht unter sie faellt.
    * Der DECKEL wird zusaetzlich auf `Basis + erlaubter Steig` geklemmt.

    Der erlaubte Gesamtspielraum des Warmstarts ist damit einmalig
    `schichtung_max_steig_k` und nicht `schichtung_max_steig_k` pro Lauf.
    Faellt `oben` unter die Basis (echtes Abkuehlen), beginnt eine neue
    Phase mit frischer Basis.
    """
    if not isinstance(regel_dict, dict) or "schichtung_oben_max" not in regel_dict:
        return

    basis_alt = getattr(control, "schichtung_oben_start", None)
    if (
        isinstance(basis_alt, (int, float))
        and not isinstance(basis_alt, bool)
        and isinstance(t_oben, (int, float))
        and not isinstance(t_oben, bool)
        and float(t_oben) >= float(basis_alt)
    ):
        basis = float(basis_alt)          # Oberfühler nicht unter der Basis
    else:
        basis = float(
            regel_dict.get("schichtung_oben_start", t_oben or 0.0)
        )
    control.schichtung_oben_start = basis
    steig = float(regel_dict.get("schichtung_max_steig_k", 1.0))
    control.schichtung_oben_max = min(
        float(regel_dict["schichtung_oben_max"]), basis + max(steig, 0.1)
    )
