"""Hilfsfunktionen fuer die prioritaetenbasierte Regel-Engine.

Ausgelagert aus priority_control.py, um die Modulgroesse zu reduzieren und
die Hilfsfunktionen testbar zu machen. Re-Export in priority_control.py
erhaelt die Abwaertskompatibilitaet.
"""
import logging
from collections import OrderedDict
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Optional, Dict, Tuple, List

from constants import DEFAULT_BOILER_MAX_C, DEFAULT_SPEICHER_VOLUMEN_L
from json_config import ForecastConfig
from rule_types import RegelErgebnis

if TYPE_CHECKING:
    # Nur fuer die Annotation von _default_parameter(): das Modell wird im
    # Betrieb lazy importiert (import teuer, erst bei Cache-Miss noetig).
    from thermal_modell import SpeicherParameter


class MemoCache:
    """Kleiner, groessenbegrenzter Merkspeicher (FIFO-Verdraengung).

    Ersetzt die unbegrenzten Modul-Dicts `_debug_memo`/`_sensor_warn_memo`:
    deren Keys (Regel-/Sensor-Namen) wuchsen unbeschraenkt und koennen auf
    dem 512-MB-Pi ein schleichendes RAM-Leck verursachen. Die Keys sind
    heute zwar nur eine Handvoll, aber ein grosser/minutenlanger Lauf soll
    den Speicher nicht unbegrenzt füllen.

    Bewusst EIGENE Klasse statt `functools.lru_cache`: `_debug_once` will
    nur den letzten Wert pro Key (1 Wert) - `lru_cache` wuerde bei
    wechselnden Messages unbeschraenkt cachen. Ausserdem muss `.clear()`
    erhalten bleiben (Tests rufen `_debug_memo.clear()`).
    """

    def __init__(self, max_size: int = 512) -> None:
        self._max_size = max_size
        self._daten: "OrderedDict[str, object]" = OrderedDict()

    def get(self, key: str, default: object = None) -> object:
        return self._daten.get(key, default)

    def __setitem__(self, key: str, value: object) -> None:
        if key in self._daten:
            # Move-to-end, damit die FIFO-Reihenfolge = letzte Nutzung bleibt.
            self._daten.move_to_end(key)
        self._daten[key] = value
        while len(self._daten) > self._max_size:
            self._daten.popitem(last=False)

    def __len__(self) -> int:
        return len(self._daten)

    def clear(self) -> None:
        self._daten.clear()

def _fmt_stunde(dezimalstunde: float) -> str:
    """Formatiert eine Dezimalstunde als HH:MM (z.B. 16.333 -> '16:20')."""
    try:
        wert = float(dezimalstunde)
    except (TypeError, ValueError):
        return "?"
    gesamt_min = int(round(wert * 60.0))
    gesamt_min = max(0, min(24 * 60, gesamt_min))
    return f"{gesamt_min // 60:02d}:{gesamt_min % 60:02d}"


_debug_memo: MemoCache = MemoCache()


def _debug_once(key: str, message: str, identity: Optional[str] = None) -> None:
    """Loggt `message` nur, wenn sich die Identität geändert hat."""
    vergleich = message if identity is None else identity
    if _debug_memo.get(key) == vergleich:
        return
    _debug_memo[key] = vergleich
    logging.debug(message)


def _fmt_pv(value: object) -> str:
    """Formatiert die PV-Erzeugung fuer Begruendungstexte."""
    if value is None:
        return "n/a"
    try:
        return f"{float(value):.0f}"  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "n/a"


SENSOR_PLAUSIBEL_MIN_C = -30.0
SENSOR_PLAUSIBEL_MAX_C = 99.0

_sensor_warn_memo: MemoCache = MemoCache()
SENSOR_WARN_INTERVAL_MIN = 10


def _parse_sensor(
    temp_dict: Dict[str, Optional[float]], sensor_name: str,
    now: Optional[datetime] = None,
) -> Optional[float]:
    """Liest einen Sensorwert aus dem Dictionary (mit Alias-Unterstützung).

    ``now`` ist die injizierbare Uhrzeit (Default: echte Zeit) - sie steuert
    nur die Warn-Drossel, keine Regelentscheidung.
    """
    alias_map = {"mitte": "mittig"}
    resolved = alias_map.get(sensor_name, sensor_name)
    wert = temp_dict.get(resolved)
    if wert is None:
        return None
    try:
        wert = float(wert)
    except (TypeError, ValueError):
        return None
    if not (SENSOR_PLAUSIBEL_MIN_C <= wert <= SENSOR_PLAUSIBEL_MAX_C):
        jetzt = now if now is not None else datetime.now()
        letzte = _sensor_warn_memo.get(sensor_name)
        if letzte is None or (jetzt - letzte) >= timedelta(
            minutes=SENSOR_WARN_INTERVAL_MIN
        ):
            _sensor_warn_memo[sensor_name] = jetzt
            logging.warning(
                "Sensor '%s' liefert unplausiblen Wert %.1f C "
                "(Bereich %.0f..%.0f) -> wird als DEFEKT verworfen, "
                "Regeln behandeln ihn als nicht verfuegbar",
                sensor_name, wert, SENSOR_PLAUSIBEL_MIN_C, SENSOR_PLAUSIBEL_MAX_C,
            )
        return None
    return wert


def _sensor_oder_none(
    temp_dict: Dict[str, Optional[float]], name: str, result: RegelErgebnis
) -> Optional[float]:
    """Parst den Sensor; bei None setzt result auf 'inaktiv' und gibt None zurueck.

    Konsolidiert das wiederkehrende Muster:
        temp = _parse_sensor(temp_dict, name)
        if temp is None:
            result.aktiv = False
            result.grund = f"Sensor '{name}' nicht verfuegbar"
            return None
    """
    temp = _parse_sensor(temp_dict, name)
    if temp is None:
        result.aktiv = False
        result.grund = f"Sensor '{name}' nicht verfuegbar"
    return temp


def _nachtsperre_block(result: RegelErgebnis, grund: str = "Nachtsperre aktiv") -> RegelErgebnis:
    """Setzt das Ergebnis auf 'inaktiv wegen Nachtsperre' und gibt es zurueck.

    Konsolidiert das wiederkehrende Muster:
        nachtsperre = _is_nachtsperre(...)
        if nachtsperre:
            result.aktiv = False
            result.grund = "Nachtsperre aktiv"
            return result
    """
    result.aktiv = False
    result.grund = grund
    return result


def _is_nachtsperre(now_hour: int, start: int, ende: int) -> bool:
    if start <= ende:
        return start <= now_hour < ende
    return now_hour >= start or now_hour < ende


def _is_weekend(now: datetime) -> bool:
    return now.weekday() >= 5


def _is_zeitfenster_active(now_hour: int, start: int, ende: int) -> bool:
    """Alias fuer _is_nachtsperre (identische Fensterlogik)."""
    return _is_nachtsperre(now_hour, start, ende)


def calcstart_nachtsperre_konflikt(
    ziel_uhr: float,
    nachtsperre_start: int,
    nachtsperre_ende: int,
) -> Tuple[bool, Optional[int], str]:
    feuerbare_stunden = [
        h
        for h in range(24)
        if not _is_nachtsperre(h, nachtsperre_start, nachtsperre_ende) and h < ziel_uhr
    ]

    if not feuerbare_stunden:
        return (
            True,
            None,
            (
                f"CalcStart-Zielzeit {_uhr_text(ziel_uhr)} liegt innerhalb/hinter "
                f"der Nachtsperre ({nachtsperre_start}-{nachtsperre_ende} Uhr) - "
                f"die Regel kann nie aktiv werden!"
            ),
        )

    letzte_stunde = max(feuerbare_stunden)
    folge_stunde_gesperrt = letzte_stunde + 1 < 24 and _is_nachtsperre(
        letzte_stunde + 1, nachtsperre_start, nachtsperre_ende
    )
    if folge_stunde_gesperrt and (letzte_stunde + 1) < ziel_uhr:
        # Nutzerentscheid 15.12.2026: Liegt die Zielzeit hinter dem
        # Nachtsperren-Beginn, wird die wirksame Zielzeit auf den
        # Sperrenbeginn GELEGT - die Regel plant dann gegen diese Zeit.
        # Der Hinweis meldet genau das (kein "nicht erreicht"-Alarm mehr).
        return (
            False,
            letzte_stunde,
            (
                f"CalcStart-Zielzeit {_uhr_text(ziel_uhr)} liegt hinter der "
                f"Nachtsperre -> Zielzeit wird auf Sperrenbeginn "
                f"{letzte_stunde + 1}:00 Uhr gelegt"
            ),
        )

    return False, letzte_stunde, ""


def calcstart_wirksame_zielzeit(
    ziel_uhr: float,
    nachtsperre_start: int,
    nachtsperre_ende: int,
) -> float:
    """Effektive CalcStart-Zielzeit nach Kappung an der Nachtsperre.

    Befund 11.12.2026: Die gelernte Abend-Zielzeit driftete auf
    19,08-21,53 Uhr - HINTER den Sperrenbeginn (19 Uhr). Die Regel
    rechnete mit einer Zielzeit, die sie nie erreichen darf: Das
    Vorheizen wartete auf einen Zeitpunkt nach der Sperre und wurde
    um 19:00 Uhr abgeschnitten (19 Warnungen in 5 Tagen, u. a.
    Legionellen-Abbruch genau um 19:00:03 Uhr).

    Die Kappung gilt nur fuer die ABEND-Seite desselben Tages:
    Liegt das Ziel in der Sperre oder dahinter und waere es noch
    heute vor der Sperre erreichbar gewesen, ist die wirksame
    Zielzeit der Sperrenbeginn. Ziele, die erst NACH der Sperre
    (morgens) liegen, bleiben unveraendert - sonst wuerde eine
    Morgen-Zielzeit von 7 Uhr auf 19 Uhr des Vortags gekappt.
    """
    try:
        ziel = float(ziel_uhr)
    except (TypeError, ValueError):
        return float(ziel_uhr)
    if not _is_nachtsperre(int(ziel), nachtsperre_start, nachtsperre_ende):
        return ziel
    # Ziel in der Sperre: Nur bei EINER Sperre kappen, die ueber
    # Mitternacht reicht (start > ende, z. B. 19-8 Uhr). Dann ist
    # "heute Abend vor der Sperre" eindeutig vom "morgen frueh in
    # der Sperre" getrennt. Bei einer Sperre INNERHALB des Tages
    # (8-14 Uhr) waere ein Ziel von 10 Uhr ein Tagesziel, das die
    # Sperre selbst trifft - Kappen auf 8:00 (Sperrenbeginn) waere
    # falsch; hier meldet der Konflikt-Helfer stattdessen.
    if nachtsperre_start <= nachtsperre_ende:
        return ziel
    if ziel >= float(nachtsperre_start):
        return float(nachtsperre_start)
    return ziel


def _forecast_effektiv_wh_qm(forecast_today: Optional[float], fc_ratio: float = 1.0) -> float:
    """Normiert die Tages-Prognose auf Wh/m2 und wendet die Kalibrierung an.

    `state.solar.forecast_today` wird an der Integrationsgrenze bereits
    explizit in Wh/m² normalisiert. Der Parameter ist daher intern Wh/m².
    Keine Größenheuristik mehr: die Quelle bestimmt die Einheit.
    """
    if forecast_today is None:
        return 0.0
    try:
        wert = float(forecast_today)
    except (TypeError, ValueError):
        return 0.0
    # Die Integrationsgrenze liefert Wh/m². Keine heuristische Umrechnung.
    return wert * fc_ratio


def _energiequelle_ok(
    feedin_watt: float,
    soc: Optional[float],
    pv_min_watt: float,
    soc_min_prozent: float,
    max_netzkauf_watt: float,
    *,
    pv_acpower: Optional[float] = None,
    battery_power: Optional[float] = None,
    battery_min_watt: float = 50.0,
    solar_stale: bool = False,
    pv_erlaubt: bool = True,
) -> bool:
    """Gemeinsames Gate: PV oder echte Batterieentladung ohne Netzkauf.

    ``pv_erlaubt=False`` = ausserhalb des PV-Fensters (Befund 18.10.2026):
    dann zaehlt die PV-Momentanmessung nicht mehr als Quelle, nur die Batterie.

    BUGFIX: ``pv_erlaubt`` wurde hier zwar angenommen, aber NICHT an
    ``classify_energy_source`` weitergereicht. Damit war das Gate
    wirkungslos - der PV-Zweig meldete immer "Quelle vorhanden", auch
    ausserhalb des PV-Fensters. Die Zwillingsfunktion
    ``_energiequelle_mit_grund`` reichte den Wert korrekt weiter.

    Heute eine reine Buendelung: ``_energiequelle_mit_grund`` ist die einzige
    Quelle, ``_energiequelle_ok`` liefert nur den booleschen Teil.
    """
    return _energiequelle_mit_grund(
        feedin_watt, soc, pv_min_watt, soc_min_prozent, max_netzkauf_watt,
        pv_acpower=pv_acpower,
        battery_power=battery_power,
        battery_min_watt=battery_min_watt,
        solar_stale=solar_stale,
        pv_erlaubt=pv_erlaubt,
    )[0]


def _energiequelle_mit_grund(
    feedin_watt: float,
    soc: Optional[float],
    pv_min_watt: float,
    soc_min_prozent: float,
    max_netzkauf_watt: float,
    *,
    pv_acpower: Optional[float] = None,
    battery_power: Optional[float] = None,
    battery_min_watt: float = 50.0,
    solar_stale: bool = False,
    pv_erlaubt: bool = True,
) -> Tuple[bool, str]:
    """Wie _energiequelle_ok, aber mit stabiler Quelle und lesbarem Grund."""
    from priority_control import classify_energy_source as _ces
    status = _ces(
        pv_acpower=pv_acpower,
        feedin_watt=feedin_watt,
        batpower_raw=battery_power,
        soc=soc,
        solar_stale=solar_stale,
        pv_min_watt=pv_min_watt,
        battery_min_watt=battery_min_watt,
        soc_min_prozent=soc_min_prozent,
        max_netzkauf_watt=max_netzkauf_watt,
        pv_erlaubt=pv_erlaubt,
    )
    return status.ist_erneuerbar, f"{status.quelle.value}: {status.begruendung}"


def _mittagstief_stunden(
    current_time: float,
    ziel_uhr: float,
    surplus_profile: Dict[str, float],
    schwelle_w: float = 800.0,
    relativ_faktor: float = 1.4,
) -> tuple:
    """Gelernte Surplus-schwache Stunden zwischen jetzt und Zielzeit.

    Das Profil kommt aus der LearningEngine (Netzeinspeisung je Stunde,
    nur bei ausgeschaltetem WP gesampelt = Haushaltsmuster pur). Stunden
    mit typisch < schwelle_w (Kochen etc.) zaehlen nur teilweise als
    Heizzeit -> CalcStart beginnt frueher und kann im Tief pausieren.
    Returns: (anzahl_tiefstunden, lesbares_label)
    """
    # BEFUND 11.11.2026 (Log 08:00, Start aus dem Netz): Das Profil ist der
    # HAUSVERBRAUCH. Eine konstante Grundlast von 1095 W (7-17 Uhr) lag ueber
    # der absoluten Schwelle 800 W - damit galten ALLE Tagesstunden als
    # "Tief". CalcStart rechnete 3 x 0,75 h = 2,25 h extra (4,5 h statt 2,25 h)
    # und startete um 08:00 fuer das Mittagsziel 12:00.
    # Ein Tief ist eine Spitze UEBER der Tages-Grundlast (Kochen), nicht die
    # Grundlast selbst. Deshalb gilt: Wert > max(schwelle_w, Median * Faktor).
    # `relativ_faktor <= 0` schaltet die relative Pruefung ab (alte Logik).
    basis_werte = []
    if relativ_faktor > 0.0:
        for stunde, wert in surplus_profile.items():
            try:
                h_tag = int(stunde) % 24
                w = float(wert)
            except (TypeError, ValueError):
                continue
            if 6 <= h_tag <= 22 and w > 0.0:
                basis_werte.append(w)
    # Mindestens 4 bekannte Tagesstunden, sonst ist der Median nicht
    # aussagekraeftig (analog `get_surplus_profile`: Profil ab 4 Stunden).
    if len(basis_werte) >= 4:
        basis_werte.sort()
        mitte = len(basis_werte) // 2
        if len(basis_werte) % 2 == 1:
            median = basis_werte[mitte]
        else:
            median = (basis_werte[mitte - 1] + basis_werte[mitte]) / 2.0
        schwelle_w = max(schwelle_w, median * relativ_faktor)

    stunden = []
    h = int(current_time)
    # #3: Ist ``current_time`` exakt auf der Stunde (z. B. 08:00), zaehlt die
    # aktuelle Stunde mit (sie liegt voll vor uns). Nur bei teil-verstrichener
    # Stunde (08:30) wird sie zugunsten der naechsten uebersprungen.
    if current_time != h:
        h += 1
    while h < ziel_uhr and (h - current_time) <= 10.0:
        # BUGFIX (21.10.2026): Der Lookup muss beide Key-Typen
        # akzeptieren. Die Lernengine liefert int-Keys (get_surplus_
        # profile), die API serialisiert sie zu str. Mit str-Lookup
        # gegen int-Keys wurde NIE eine Stunde gefunden - die
        # Mittagstief-Erkennung war thus wirkungslos.
        wert = surplus_profile.get(h % 24)
        if wert is None:
            wert = surplus_profile.get(str(h % 24))
        # BUGFIX (21.10.2026): Das Profil misst jetzt den HAUSVERBRAUCH
        # (nicht mehr die Einspeisung). Ein "Tief" ist damit eine Stunde
        # mit HOHEM Verbrauch (z.B. Kochen) - vorher galt umgekehrt eine
        # Stunde mit WENIGER Einspeisung als Tief.
        if wert is not None and wert > schwelle_w:
            stunden.append(h % 24)
        h += 1
    if not stunden:
        return 0.0, ""
    # Mitternachtssprung (z.B. 22,23,0,1) erzeugt keinen fortlaufenden
    # Bereich - dann nur die Dauer ausgeben, nicht eine falsche Spanne.
    if stunden[-1] - stunden[0] == len(stunden) - 1:
        label = f"{stunden[0]}-{stunden[-1] + 1} Uhr"
    else:
        label = f"{len(stunden)} Std."
    return float(len(stunden)), label


def _forecast_quelle_ok(
    forecast_cfg: ForecastConfig,
    feedin_watt: float,
    soc: Optional[float],
    *,
    pv_acpower: Optional[float] = None,
    battery_power: Optional[float] = None,
    solar_stale: bool = False,
    pv_erlaubt: bool = True,
) -> tuple:
    """Energie-Quelle fuer das Vorheizen: PV-Direkt vor Batterie.

    Netz nur, wenn vorheiz_netz_erlaubt=True explizit freigegeben ist.
    Returns: (ok, beschreibung_der_quelle_bzw._des_grunds)
    """
    if getattr(forecast_cfg, "vorheiz_netz_erlaubt", False):
        return True, "Netz erlaubt (Konfig)"
    return _energiequelle_mit_grund(
        feedin_watt,
        soc,
        getattr(forecast_cfg, "pv_einspeisung_min_watt", 50.0),
        getattr(forecast_cfg, "soc_min_prozent", 90.0),
        getattr(forecast_cfg, "vorheiz_max_netzbezug_watt", -50.0),
        pv_acpower=pv_acpower,
        battery_power=battery_power,
        battery_min_watt=getattr(
            forecast_cfg, "batterie_entladung_min_watt", 50.0
        ),
        solar_stale=solar_stale,
        pv_erlaubt=pv_erlaubt,
    )




def _uhr_text(stunde: float) -> str:
    """Formatiert eine Zielzeit lesbar.

    Die gelernte Zielzeit ist ein EWMA und damit praktisch nie ganzzahlig
    (z.B. 18.5). `f"{18.5:.0f}"` liefert "18" - daraus las sich im Log
    "bis 18:00", obwohl 18:30 gemeint war. Deshalb: volle Stunden ohne
    Nachkommastellen, halbe als "18:30".
    """
    gesamt = int(round(float(stunde) * 60.0))
    return f"{gesamt // 60}:{gesamt % 60:02d}"


#: Cache fuer die Vorwaertssimulation (#2): wird pro 10-s-Zyklus je Etappe
#: aufgerufen, obwohl sich die Temperaturen meist kaum aendern. Key auf die
#: gerundeten Temperaturen + Etappen-Parameter; bei Ueberlauf wird geleert.
_ETAPPEN_CACHE: Dict[Tuple, Tuple[float, bool]] = {}

#: #4: Einmalig gebautes Standard-Modell (kalibriert). Verhindert, dass bei
#: jedem Cache-Miss ein neues SpeicherParameter-Objekt erzeugt wird.
_GEMESSENE_PARAMETER: "Optional[SpeicherParameter]" = None


def _default_parameter() -> "SpeicherParameter":
    """Gemeinsames, kalibriertes Standardmodell (Singleton, #4)."""
    global _GEMESSENE_PARAMETER
    if _GEMESSENE_PARAMETER is None:
        from thermal_modell import SpeicherParameter
        _GEMESSENE_PARAMETER = SpeicherParameter.gemessen_oktober_2026()
    return _GEMESSENE_PARAMETER


def _etappen_heizzeit_h(
    temp_dict: Dict[str, Optional[float]],
    etappe: object,
    parameter: object = None,
    max_h: float = 8.0,
    schritt_min: int = 15,
    boiler_max_c: float = DEFAULT_BOILER_MAX_C,
    monat: Optional[int] = None,
    leistung_faktor: float = 1.0,
    boiler_max_fuehler: str = "unten",
    volumen_l: Optional[float] = None,
    nutztemp_c: Optional[float] = None,
) -> Optional[Tuple[float, bool]]:
    """Heizzeit (h) bis eine Etappe ihre Zieltemperatur erreicht.

    Vorwaertssimulation des kalibrierten Speichermodells
    (``Steuerung/thermal_modell.py``) mit laufendem Kompressor.
    Rueckgabe ``(stunden, erreicht)`` oder ``None``, wenn Modell oder
    Sensoren fehlen - dann rechnet der Aufrufer mit der Raten-Schaetzung.

    WARUM SIMULATION STATT RATE (Messung 01.10.-05.11.2026): Die Rate des
    mittleren Fuehlers haengt vom Schichtungsabstand ab - bei delta <= 4 K
    steigt er mit 3,75 K/h, bei delta > 8 K FAELLT er (-1,25 K/h), waehrend
    ``unten`` mit 17-21 K/h hochgeht. Eine Konstante liegt damit je nach
    Situation um Faktor 2-3 daneben und verschiebt den Start um Stunden.

    #2: Das Ergebnis wird gecacht (gerundete Temperaturen + Parameter), weil
    die Simulation sonst alle 10 s je Etappe neu laeuft.
    """
    try:
        from thermal_modell import Speicher, SpeicherParameter
    except ImportError:      # pragma: no cover - Modell nicht vorhanden
        return None

    unten = _parse_sensor(temp_dict, "unten")
    mitte = _parse_sensor(temp_dict, "mitte")
    oben = _parse_sensor(temp_dict, "oben")
    if unten is None or mitte is None or oben is None:
        return None

    if parameter is None:
        # #2: Saisonale Parameter, wenn ein Monat bekannt ist; sonst das
        # singleton-gecachte Standardmodell (#4).
        if monat is not None:
            parameter = SpeicherParameter.fuer_monat(int(monat))
        else:
            parameter = _default_parameter()
    # Nr. 5: Online-gelernter Leistungsfaktor auf eine Kopie anwenden
    # (das geteilte/gecachte Parameterobjekt nie mutieren).
    try:
        _faktor = float(leistung_faktor or 1.0)
    except (TypeError, ValueError):
        _faktor = 1.0
    if _faktor != 1.0 and parameter is not None and hasattr(parameter, "heizleistung_w"):
        try:
            from dataclasses import replace as _dc_replace
            import typing as _typing

            _basis_leistung = float(getattr(parameter, "heizleistung_w", 0.0) or 0.0)
            # `parameter` ist als `object` deklariert (Test-Fakes erlaubt) -
            # mypy verlangt fuer replace() einen Dataclass-Typ. Das
            # hasattr-Guard oben sichert zur Laufzeit ab, die Umwandlung
            # beschreibt den intendierten Typ fuer die Typpruefung.
            parameter = _dc_replace(
                _typing.cast(SpeicherParameter, parameter),
                heizleistung_w=_basis_leistung * _faktor)
        except Exception:
            pass
    feld = getattr(etappe, "temperaturfuehler", "unten")
    ziel = float(getattr(etappe, "solltemperatur_c", 42.0))

    if feld not in ("unten", "mitte", "oben"):
        return None

    # P1b (Befund 11.12.2026): Optionales nutzbares-Volumen-Ziel.
    # Zaehlt die berechnete Warmwassermenge >= nutztemp_c
    # (Boiler-Modell) statt nur den Einzelfuehler. Live-Fall
    # 04.12. 19:00 Uhr: oben 42,9 C, mitte 17,1 C, unten 16,6 C -
    # Fuehler-Ziel "oben erreicht" waere wahr, nutzbar waeren aber
    # nur ~30 l. None = altes Verhalten (Fuehler-Ziel).
    _nutz_vol_ziel = getattr(etappe, "nutzbares_volumen_l", None)
    nutz_vol_ziel = None
    if isinstance(_nutz_vol_ziel, (int, float)) and not isinstance(_nutz_vol_ziel, bool):
        nutz_vol_ziel = float(_nutz_vol_ziel)
    # Boiler-Modell aus der Config (12.12.2026): frueher hart 300 l /
    # 40 C - bei geaendertem Kessel rechnete CalcStart still falsch.
    # None = bisherige Defaults (Tests/Altaufrufer).
    _nutztemp_c = 40.0
    if isinstance(nutztemp_c, (int, float)) and not isinstance(nutztemp_c, bool):
        if 30.0 <= float(nutztemp_c) <= 60.0:
            _nutztemp_c = float(nutztemp_c)
    _volumen_l = float(DEFAULT_SPEICHER_VOLUMEN_L)
    if isinstance(volumen_l, (int, float)) and not isinstance(volumen_l, bool):
        if 20.0 <= float(volumen_l) <= 1000.0:
            _volumen_l = float(volumen_l)

    def _ziel_erfuellt(temps: Dict[str, float]) -> bool:
        # BEFUND 17.12.2026: Das Fuehler-Ziel ist PFLICHT, das nutzbare
        # Volumen (wenn konfiguriert) kommt zusaetzlich dazu (UND statt ODER).
        # Vorher galt bei gesetztem `nutzbares_volumen_l` NUR das Volumen:
        # Live 17:45 Uhr, Etappe Abend (unten >= 42 C, 120 l): oben 42,7 /
        # mitte 42,1 / unten 28,8 C -> schaetze_warmwasser = 171 l >= 120 l
        # -> "Etappenziel erreicht", obwohl der untere Fuehler 13 K unter
        # Soll stand. CalcStart-Abend heizte nicht ("alle Etappenziele
        # erreicht"), die WP blieb bis zur Abendzapfung aus. Mit UND gilt:
        # unten muss 42 C erreichen UND es muessen >= 120 l nutzbar sein
        # (bei unten >= 42 C ist das trivial erfuellt; die Volumen-Pruefung
        # schuetzt weiterhin den P1b-Fall "oben heiss, unten kalt", z.B.
        # Fuehler-Ziel oben 40 C bei nur ~30 l nutzbar).
        if not bool(temps[feld] >= ziel):
            return False
        if nutz_vol_ziel is None:
            return True
        try:
            from boiler_modell import schaetze_warmwasser

            liter, _anteil = schaetze_warmwasser(
                {
                    "unten": temps.get("unten"),
                    "mittig": temps.get("mitte"),
                    "oben": temps.get("oben"),
                },
                volumen_l=_volumen_l,
                nutztemp_c=_nutztemp_c,
            )
            return bool(float(liter) >= nutz_vol_ziel)
        except Exception:
            # Ohne Modell zaehlt das bereits erfuellte Fuehler-Ziel.
            return True

    # #2/#4: Der Parameter ist Teil des Cache-Keys (saisonale Modelle koennen
    # sich unterscheiden).
    schluessel = (
        round(unten, 1), round(mitte, 1), round(oben, 1),
        feld, round(ziel, 1), round(float(boiler_max_c), 1),
        int(schritt_min), float(max_h),
        int(monat) if monat is not None else -1,
        round(_faktor, 3),
        str(boiler_max_fuehler or "unten"),
        nutz_vol_ziel,
        round(_volumen_l, 1),
        round(_nutztemp_c, 1),
    )
    zwischen = _ETAPPEN_CACHE.get(schluessel)
    if zwischen is not None:
        return zwischen

    speicher = Speicher(parameter, start_unten=unten, start_mitte=mitte, start_oben=oben)  # type: ignore[arg-type]
    if _ziel_erfuellt(speicher.temperaturen):
        ergebnis: Tuple[float, bool] = (0.0, True)
    else:
        minuten = 0.0
        ergebnis = (float(max_h), False)
        while minuten < max_h * 60.0:
            speicher.schritt(schritt_min * 60.0, kompressor_ein=True)
            minuten += schritt_min
            if _ziel_erfuellt(speicher.temperaturen):
                ergebnis = (minuten / 60.0, True)
                break
            # Boiler-Max am PRODUKTIVEN Referenzfuehler pruefen
            # (sicherheit.boiler_max_fuehler, Deployment "unten"): Die
            # reale WP schaltet erst ab, wenn DIESER Fuehler das Limit
            # erreicht. Frueher wurde hart auf "oben" geprueft - bei
            # geschichtetem Speicher (oben 54 C, mittig 25 C) brach die
            # Simulation sofort ab und CalcStart meldete faelschlich
            # "alle Etappenziele erreicht".
            _bmf = str(boiler_max_fuehler or "unten")
            if _bmf == "max":
                _bm_wert = max(speicher.temperaturen.values())
            elif _bmf in ("mitte", "mittig"):
                _bm_wert = speicher.temperaturen.get("mitte", 0.0)
            elif _bmf in ("unten", "oben"):
                _bm_wert = speicher.temperaturen.get(_bmf, 0.0)
            else:
                _bm_wert = speicher.temperaturen.get("unten", 0.0)
            if _bm_wert >= boiler_max_c:
                # Boiler-Max erreicht: die reale WP schaltet ab, mehr geht nicht.
                ergebnis = (minuten / 60.0, False)
                break

    if len(_ETAPPEN_CACHE) > 2048:
        _ETAPPEN_CACHE.clear()
    _ETAPPEN_CACHE[schluessel] = ergebnis
    return ergebnis


def _etappen_plan(
    calc_cfg: object,
    temp_dict: Dict[str, Optional[float]],
    current_time: float,
    ziel_uhr_default: float,
    boiler_max_c: float = DEFAULT_BOILER_MAX_C,
    parameter: object = None,
    etappen_filter: Optional[List[str]] = None,
    surplus_profile: Optional[Dict[str, float]] = None,
    monat: Optional[int] = None,
    start_korrektur_h: float = 0.0,
    leistung_faktor: float = 1.0,
    boiler_max_fuehler: str = "unten",
    volumen_l: Optional[float] = None,
    nutztemp_c: Optional[float] = None,
    ziel_uhr_override: Optional[float] = None,
) -> Tuple[Optional[float], Optional[float], Optional[float], List[Dict[str, object]]]:
    """Dringendste Etappe bestimmen.

    Rueckgabe ``(ziel_uhr, solltemperatur_c, hours_needed, plan)``.
    ``plan`` ist die vollstaendige Liste fuer die Diagnose/WebApp:
    je Etappe Zielzeit, Soll, Heizzeit und Restpuffer. Ist keine Etappe
    offen (alle Ziele erreicht), kommen ``hours_needed = 0.0`` und die
    zuletzt faellige Etappe zurueck - der Aufrufer meldet dann "Ziel
    bereits erreicht".

    ``surplus_profile`` (BUGFIX 11.11.2026): Das gelernte Verbrauchsprofil
    der LearningEngine (Haushaltsstrom je Stunde, nicht Zapfungen). Damit
    laesst sich der Mittagsstromtief-Aufschlag je Etappe VORHER rechnen - er
    gehoert in den angezeigten Restpuffer.
    Vorher zeigte die WebApp "Puffer 1.4 h", waehrend die Regel wegen
    desselben Aufschlags schon "ZU SPAET" entschied (-0.5 h). Zwei Zahlen
    fuer dieselbe Frage.

    ``start_korrektur_h`` (Nr. 8): Die gelernte Start-Korrektur der
    LearningEngine (Stunden, positiv = frueher). Sie gehoert wie der
    Tief-Aufschlag in Restpuffer, Startzeit und den zurueckgegebenen
    Bedarf - frueher wurde sie erst NACH dem Plan auf hours_needed
    addiert, sodass Anzeige ("Puffer 1.4 h") und Entscheidung
    ("ZU SPAET") auseinanderliefen.

    ``etappen_filter`` (BEFUND 09.11.2026): Liste von Etappennamen
    (kleingeschrieben). CalcStart-Mittag und CalcStart-Abend sind eigene
    Regeln und duerfen NICHT dieselbe Etappe bewerten - sonst trugen beide
    den gleichen Text und starteten mit demselben Ziel (Betriebslog
    09.11.2026: beide "bis 12:00"). ``None`` = alle Etappen (altes
    Verhalten fuer Aufrufer ohne Etappen-Zuordnung).
    """
    plan: List[Dict] = []
    spaetstart_puffer = float(getattr(calc_cfg, "spaetstart_puffer_h", 0.5))
    # Schwellen fuer das Verbrauchs-Tief - dieselben Werte wie in der Regel.
    tief_schwelle = float(getattr(calc_cfg, "mittagstief_schwelle_w", 800.0))
    tief_faktor = float(getattr(calc_cfg, "mittagstief_relativ_faktor", 1.4))
    for etappe in getattr(calc_cfg, "etappen", None) or []:
        name = str(getattr(etappe, "name", "Etappe") or "Etappe").strip().lower()
        if etappen_filter is not None and name not in etappen_filter:
            continue
        if ziel_uhr_override is not None:
            # Einzel-Etappen-Regel (CalcStart-Mittag/-Abend): Der Aufrufer hat
            # die wirksame Zielzeit bereits bestimmt (gelernte Zapfzeit minus
            # Vorlauf bzw. Etappen-Zielzeit). Sie gilt auch fuer die Anzeige -
            # vorher rechnete der Plan mit der KONFIGURIERTEN Etappen-Zielzeit
            # (18:00), waehrend die Regel mit der GELERNTEN (17:30) entschied
            # (Review 14.12.2026).
            ziel = float(ziel_uhr_override)
        elif getattr(etappe, "ziel_uhr", None) is not None:
            ziel = float(etappe.ziel_uhr)
        else:
            ziel = float(ziel_uhr_default)
        try:
            erg = _etappen_heizzeit_h(temp_dict, etappe, parameter=parameter,
                                      boiler_max_c=boiler_max_c, monat=monat,
                                      leistung_faktor=leistung_faktor,
                                      boiler_max_fuehler=boiler_max_fuehler,
                                      volumen_l=volumen_l, nutztemp_c=nutztemp_c)
        except TypeError:
            # Aeltere Test-Fakes ohne leistung_faktor/boiler_max_fuehler
            # (und ohne volumen_l/nutztemp_c).
            try:
                erg = _etappen_heizzeit_h(temp_dict, etappe, parameter=parameter,
                                          boiler_max_c=boiler_max_c, monat=monat,
                                          leistung_faktor=leistung_faktor,
                                          boiler_max_fuehler=boiler_max_fuehler)
            except TypeError:
                try:
                    erg = _etappen_heizzeit_h(temp_dict, etappe, parameter=parameter,
                                              boiler_max_c=boiler_max_c, monat=monat,
                                              leistung_faktor=leistung_faktor)
                except TypeError:
                    erg = _etappen_heizzeit_h(temp_dict, etappe, parameter=parameter,
                                              boiler_max_c=boiler_max_c, monat=monat)
        if erg is None:
            continue
        stunden, erreichbar = erg
        # BUGFIX 11.11.2026: MITTAGSSTROMTIEF je Etappe. Stunden, in denen der
        # HAUSHALT viel Strom zieht (Kochen), zaehlen nur zu 75% als Heizzeit -
        # die Regel rechnet den Aufschlag auf `hours_needed`. Die Zapfungen
        # (Warmwasser) sind hier NICHT gemeint: sie laufen als eigener
        # Lerntrack (`usage_events`) und sind fuer den Tief-Aufschlag
        # irrelevant.
        # Genau dieser Aufschlag fehlte im angezeigten `puffer_h`: die WebApp
        # zeigte "Puffer 1.4 h", waehrend die Regel schon "ZU SPAET" meldete.
        dip_h, dip_label = (
            _mittagstief_stunden(
                current_time, ziel, surplus_profile,
                schwelle_w=tief_schwelle, relativ_faktor=tief_faktor,
            )
            if surplus_profile
            else (0.0, "")
        )
        # Faktor aus der Config (Default 0.75); defensiv fuer Fakes ohne Feld.
        try:
            _dip_faktor = float(getattr(calc_cfg, "mittagstief_faktor", 0.75))
        except (TypeError, ValueError):
            _dip_faktor = 0.75
        dip_aufschlag = dip_h * _dip_faktor
        # Nr. 8: Start-Korrektur wie der Tief-Aufschlag einrechnen, damit
        # Anzeige und Entscheidung dieselbe Rechnung sehen.
        try:
            korr_h = float(start_korrektur_h or 0.0)
        except (TypeError, ValueError):
            korr_h = 0.0
        plan.append({
            "name": getattr(etappe, "name", "Etappe"),
            "ziel_uhr": round(ziel, 2),
            # GEPLANTE Startzeit: Zielzeit minus benoetigte Heizzeit UND
            # minus Mittagsstromtief-Aufschlag UND minus Start-Korrektur.
            # Das ist die Zahl, die der Betreiber in der WebApp sehen will
            # ("wann muss ich einschalten, um um 13:00 40 C zu haben?").
            #
            # BUGFIX 12.11.2026: Der Aufschlag fehlte hier. Die App zeigte
            # "Start 10:15", gestartet wurde aber um 08:00 - weil die Regel
            # mit Aufschlag rechnet. Die angezeigte Startzeit war damit nicht
            # die geplante.
            "start_uhr": round(max(0.0, min(24.0, ziel - stunden - dip_aufschlag - korr_h)), 2),
            # Letzter moeglicher Start fuer DIESE Etappe (Ziel - Heizzeit -
            # Aufschlag - Korrektur - Spaetstart-Puffer). Bewusst je Etappe
            # und mit denselben Aufschlaegen wie oben, damit "geplant" und
            # "spaetestens" zueinander passen.
            "spaetester_start_uhr": round(
                max(0.0, min(24.0, ziel - stunden - dip_aufschlag - korr_h - spaetstart_puffer)), 2),
            "solltemperatur_c": float(getattr(etappe, "solltemperatur_c", 42.0)),
            "temperaturfuehler": getattr(etappe, "temperaturfuehler", "unten"),
            "hours_needed": round(stunden, 2),
            # Restpuffer WIE DIE REGEL IHN RECHNET: Heizzeit + Tief-Aufschlag
            # + Start-Korrektur + Etappen-Puffer. Negativ = "jetzt starten,
            # sonst wird das Ziel nicht mehr erreicht".
            "puffer_h": round((ziel - current_time) - stunden - dip_aufschlag
                              - korr_h
                              - float(getattr(etappe, "puffer_h", 0.5)), 2),
            # Aufschlaege offen ausweisen, damit die Anzeige erklaeren kann,
            # warum der Puffer kleiner ist als "Ziel - jetzt - Heizzeit".
            "dip_h": round(dip_h, 2),
            "dip_aufschlag_h": round(dip_aufschlag, 2),
            "dip_label": dip_label,
            "start_korrektur_h": round(korr_h, 3),
            "start_korrektur_min": round(korr_h * 60.0, 1),
            "erreichbar": erreichbar,
        })
    if not plan:
        return (None, None, None, [])

    # #1: Nur ERREICHBARE Etappen mit Heizbedarf konkurrieren um "dringendste".
    # Eine unerreichbare Etappe (Boiler-Max erreicht, Ziel nie erreichbar) darf
    # keinen nutzlosen Fruehstart ausloesen - sie bleibt im Plan (erreichbar=
    # False) fuer die Anzeige, wird aber nicht zur Entscheidung herangezogen.
    offen = [e for e in plan
             if e["hours_needed"] > 0.0 and e.get("erreichbar", True)]
    if not offen:
        # Keine erreichbare Etappe offen: entweder alle Ziele erreicht, oder
        # nur unerreichbare (Boiler-Max). In beiden Faellen kein erzwungener
        # Start (hours_needed = 0.0 -> "Ziel erreicht"/"nichts zu tun").
        letzte = max(plan, key=lambda e: e["ziel_uhr"])
        return (letzte["ziel_uhr"], letzte["solltemperatur_c"], 0.0, plan)
    # Dringendste = kleinster Restpuffer; bei Gleichstand die fruehere Zielzeit.
    dringend = min(offen, key=lambda e: (e["puffer_h"], e["ziel_uhr"]))
    dringend["dringendste"] = True
    # Nr. 8: Der zurueckgegebene Bedarf enthaelt die Start-Korrektur, damit
    # die Regel nicht zweimal addiert (Anzeige = Entscheidung).
    try:
        _korr = float(start_korrektur_h or 0.0)
    except (TypeError, ValueError):
        _korr = 0.0
    return (dringend["ziel_uhr"], dringend["solltemperatur_c"],
            max(0.0, float(dringend["hours_needed"]) + _korr), plan)




def _legionellen_ueberfaellig(cfg: object, last_done: Optional[datetime], now: datetime) -> bool:
    """True, wenn der letzte Prophylaxe-Lauf zu lange zurueckliegt.

    Ohne PV (Dezember, Nebulaeltage) wartet die Regel sonst unbegrenzt auf
    eine Quelle, die nicht kommt. ``max_tage_ohne_lauf`` (Default 14 Tage)
    begrenzt das Warten: danach ist Hygiene wichtiger als der PV-Optimismus
    und der Lauf wird mit Netzstrom durchgefuehrt. 0 schaltet die Frist ab.
    """
    frist = getattr(cfg, "max_tage_ohne_lauf", 14)
    try:
        frist = int(frist)
    except (TypeError, ValueError):
        return False
    if frist <= 0:
        return False
    if last_done is None:
        # Noch nie gelaufen: Ohne bekannten Referenzzeitpunkt gibt es keine
        # Frist, die man ueberschreiten koennte. Dann gilt das alte Verhalten
        # (auf PV warten) - ein Frischbetrieb soll nicht ungefragt mit
        # Netzstrom auf 60 C fahren.
        return False
    try:
        tage = (now.date() - last_done.date()).days if hasattr(last_done, "date") else (now.date() - last_done).days
    except (AttributeError, TypeError, ValueError):
        return False
    return bool(tage >= frist)


def _legionellen_quelle_status(cfg: object, pv_leistung: float, battery_power: Optional[float],
                               soc: Optional[float], solar_stale: bool,
                               pv_acpower: Optional[float] = None,
                               pv_erlaubt: bool = True) -> tuple:
    """Prüft PV/Batterie anhand derselben zentralen Quellenlogik."""
    from priority_control import classify_energy_source as _ces
    status = _ces(
        pv_acpower=pv_acpower,
        feedin_watt=pv_leistung,
        batpower_raw=battery_power,
        soc=soc,
        solar_stale=solar_stale,
        pv_min_watt=float(getattr(cfg, "pv_start_min_watt", 500.0)),
        battery_min_watt=float(getattr(cfg, "batterie_start_min_watt", 50.0)),
        soc_min_prozent=float(getattr(cfg, "batterie_start_min_soc_prozent", 90.0)),
        max_netzkauf_watt=float(getattr(cfg, "max_netzbezug_watt", -50.0)),
        # BUGFIX (21.10.2026): Ausserhalb des PV-Fensters zaehlt PV
        # nicht als Quelle. Dieser Aufruf war der letzte, der den
        # Parameter nicht durchreichte - die Legionelle haette damit
        # auch nachts oder nach Sonnenuntergang aus PV starten
        # duerfen. Nachweis: PV 600 W ergab "PV erneuerbar=True",
        # obwohl das Fenster geschlossen war.
        pv_erlaubt=pv_erlaubt,
    )
    if status.ist_erneuerbar:
        return True, status.quelle.value
    return False, f"{status.quelle.value}: {status.begruendung}"




def pv_dauer_prognose_ok(
    hourly_wh: Optional[Dict[int, float]],
    now_hour_float: float,
    dauer_min: float,
    min_watt: float,
    fc_ratio: float = 1.0,
) -> Tuple[bool, str]:
    """PV-Dauer-Gate (12.12.2026): traegt die Stundenprognose die
    naechsten ``dauer_min`` Minuten mit mind. ``min_watt``?

    Ohne Stundenprognose fail-open (True). Sonst: jede Stunde im
    Fenster muss kalibriert >= min_watt liegen; die letzte Stunde
    ist anteilig (Restminuten). Rueckgabe (ok, Grundtext).
    """
    if dauer_min <= 0:
        return True, "Dauer-Gate aus"
    if not hourly_wh:
        return True, "keine Stundenprognose (fail-open)"
    try:
        schwelle = float(min_watt)
        ratio = float(fc_ratio or 1.0)
    except (TypeError, ValueError):
        return True, "Dauer-Gate: ungueltige Schwelle (fail-open)"
    if schwelle <= 0:
        schwelle = 300.0
    if ratio <= 0:
        ratio = 1.0
    ende = float(now_hour_float) + float(dauer_min) / 60.0
    h = int(now_hour_float)
    while h < ende:
        stunden_ende = float(h) + 1.0
        seg_ende = min(ende, stunden_ende)
        if seg_ende <= float(now_hour_float):
            h += 1
            continue
        wert = hourly_wh.get(h)
        if wert is None:
            wert = hourly_wh.get(str(h))  # type: ignore[arg-type]
        if wert is None:
            return True, "Dauer-Gate: Stunde ohne Prognose (fail-open)"
        try:
            watt = float(wert) * ratio
        except (TypeError, ValueError):
            return True, "Dauer-Gate: ungueltiger Prognosewert (fail-open)"
        if watt < schwelle:
            return False, (
                f"Stunde {h:02d} nur {watt:.0f}W < {schwelle:.0f}W"
            )
        h += 1
    return True, f"Prognose traegt {dauer_min:.0f} min (>={schwelle:.0f}W)"


def _wochentag_name(tag: int) -> str:
    """Gibt den deutschen Wochentagsnamen zurueck (0=Montag..6=Sonntag)."""
    namen = [
        "Montag",
        "Dienstag",
        "Mittwoch",
        "Donnerstag",
        "Freitag",
        "Samstag",
        "Sonntag",
    ]
    if 0 <= tag < 7:
        return namen[tag]
    return f"Unbekannt ({tag})"


def _marke_regel_ursache(result: RegelErgebnis, code: str) -> RegelErgebnis:
    """Setzt einen stabilen Grundcode ohne Änderung des Lesetexts."""
    result.set_reason_code(code)
    return result




