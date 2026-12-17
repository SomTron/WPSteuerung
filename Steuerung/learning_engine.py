"""
Self-Learning Engine für die WP-Steuerung.

Lernt aus dem Betrieb:
1. Heizrate (°C/h) – saisonal getrennt (Winter/Übergang/Sommer)
2. Optimale Zielzeit – wann wird abends Wasser gezapft?
3. Persistenz als JSON-Datei
"""
import json
import logging
import os
import shutil
import time
from datetime import datetime, timedelta
from typing import Any, Optional, Dict, List
from dataclasses import dataclass, field, asdict, fields

from utils import to_naive
from logic_utils import saison_von_datum
from constants import (
    DEFAULT_KALTWASSER_C,
    DEFAULT_PV_ARRAY_SIZE_QM,
    DEFAULT_SPEICHER_VOLUMEN_L,
)


LEARNING_DATA_FILE = "learning_data.json"

# Geschaetzter Strompreis fuer die Ableitung der "verpassten Ersparnis" aus
# verschenkten PV-Wh nach einem ZU-FRUEH-Event (Empfehlung "WARNINGS anreichern").
ZU_FRUEH_STROMPREIS_EUR_KWH = 0.35

# --- Haertung (11/2026) -----------------------------------------------------
# Plausible Bnder fuer gelernte Werte. Ausserhalb dieser Bnder ist der Wert
# vermutlich eine Fehlkalibrierung (Altbestand, Null-/Ausreisser-Samples) und
# wuerde die Regelwirkung verzerren. Die Werte werden bewusst konservativ
# gewählt (weit um den realistischen Bereich).
# Fallback-Grenzen der Forecast-Kalibrierung (nur wenn die Config keine
# gueltigen Werte liefert). Muessen zu LearningConfig passen
# (forecast_ratio_min/max = 0.3/2.0) - die Modulkonstanten sind bewusst
# die einzige Fallback-Quelle, damit Getter/Kalibrierung nie mit
# unterschiedlichen Grenzen rechnen.
FORECAST_RATIO_MIN: float = 0.3
FORECAST_RATIO_MAX: float = 2.0
#: Untergrenze fuer eine gelernte Heizrate (C/h) - verhindert 0/negative Rate.
HEATING_RATE_MIN_C_H: float = 0.5
#: Default-Heizrate (C/h), wenn zu wenig Samples vorliegen: unten / gesamt.
RATE_DEFAULT_UNTEN_C_H: float = 3.0
RATE_DEFAULT_GESAMT_C_H: float = 2.0
#: Skalierung der "unten"-Rate auf den GANZEN Speicher (gesamt).
RATE_GESAMT_FAKTOR: float = 0.67
#: Default-Grenze (C) fuer Komfort-Verletzungen (Fallback; die Config hat Vorrang).
KOMFORT_GRENZ_DEFAULT_C: float = 40.0

# ── Prio-1-Haertung (12/2026) ──────────────────────────────────────────────
#: Aufbewahrungszeit fuer surplus_by_hour-Buckets (Tage). Das Feld waechst
#: sonst unbegrenzt (24 Eintraege/Tag): Die JSON wird bei jedem _save()
#: komplett neu geschrieben (indent + fsync) - auf der SD-Karte des Pi
#: waere das nach einem Jahr ~8.760 Eintraege. Der Getter nutzt ohnehin
#: nur die letzten 7 Tage je Stunde.
SURPLUS_AUFBEWAHRUNG_TAGE: int = 28
#: Intervall (Sekunden, monoton), in dem die Tages-Akkumulatoren
#: eigenstaendig gesichert werden. Bei einem Neustart gehen dann max.
#: fuenf Minuten Tagesintegral verloren statt des ganzen Tages.
TAGES_AKK_SPEICHER_INTERVALL_SEC: float = 300.0
#: Zapfmenge: Spanne fuer den Peak (letzte plausible Zapfungen) und das
#: Perzentil. Ein einzelnes extremes Ereignis (Baden + Sensorartefakt)
#: darf die Vorhaltung nicht fuer immer erhoehen - deshalb kein Maximum
#: mehr, sondern ein rollierendes Perzentil ueber die letzten Ereignisse.
ZAPFMENGE_PEAK_FENSTER: int = 30
ZAPFMENGE_PEAK_PERZENTIL: float = 0.90
#: Stundenprofil (Nr. 6): Freigabe erst ab so vielen unterschiedlichen
#: Tagen. Vorher genuegten 5 Zehntelsekunden-Samples (50 s) - ein einziger
#: Tag machte das Profil "brauchbar" und fror dann auf dem Tageswert ein.
SURPLUS_MIN_TAGE: int = 3
#: Je Stunde brauchbar ab so vielen Tageswerten (letzte 14 Tage).
SURPLUS_MIN_TAGESWERTE_PRO_STUNDE: int = 3
#: Wie viele Tage je Stunde in den Mittelwert eingehen.
SURPLUS_FENSTER_TAGE: int = 14
#: Zapf-Fenster (Nr. 7): Perzentile statt min/max. Ein einzelnes
#: fruehes/spaetes Ereignis weitete das Fenster sofort aus.
ZAPF_FENSTER_PERZENTIL_UNTER: float = 0.10
ZAPF_FENSTER_PERZENTIL_OBER: float = 0.90


@dataclass
class LearningConfig:
    """Sämtliche konfigurierbaren Lernparameter.

    Wird als Unterfeld von LearningData persistiert, damit Aenderungen
    auch nach einem Neustart erhalten bleiben. Defaults sind die
    empirisch ermittelten Produktionswerte.
    """
    # ── Heizrate ──
    heating_rate_ewma_alpha: float = 0.10
    heating_rate_min_samples: int = 3
    # Mindestdauer eines Zyklus, damit er in die Planungsrate eingeht.
    # Befund aus dem Entscheidungslog 18.09.-01.10.2026: die ueber KURZYKLEN
    # gelernte Rate lag bei 13,86 K/h, die nachhaltige Rate (Kaltstart
    # 26.09., 92 % Laufzeit) aber nur bei 4,73 K/h. Faktor 2,9 - der
    # Startvorlauf des CalcStart fiel damit rund zwei Drittel zu kurz aus.
    # Kurze Zyklen messen die lokale Reaktion des unteren Knotens, nicht
    # das Durchheizen des Speichers.
    heating_rate_lern_min_minuten: float = 30.0
    # Physikalische Obergrenze fuer die Planungsrate: 300-L-Speicher
    # (1254 kJ/K) mit 600 W elektrisch und COP >= 3 ergibt ~5,2 K/h fuer
    # den GANZEN Speicher. Laeuft der untere Knoten sichtbar schneller,
    # ist das ein Lokaleffekt und kein Mass fuer die Startplanung.
    heating_rate_max_c_h: float = 6.0
    # Mindest-Anstieg, damit ein Zyklus in die Planungsrate eingeht. Ohne
    # diese Grenze zaehlten Zyklen, in denen der Fuehler GEFALLEN ist: die
    # Zyklus-Rate wird auf 0,1 K geklemmt und wurde so als "0,54 C/h" bzw.
    # "0,0 C/h" gelernt (Befund 18.10.2026: 11-min-Zyklus mit 0,54 C/h bei
    # fallender Temperatur, ein 1215-min-"Zyklus" mit 0,0 C/h). Bei alpha=0,1
    # senkt ein solcher Eintrag das Lernmittel um 10 %.
    heating_rate_min_anstieg_k: float = 0.5
    # ── Heizraten-Trend / Verschlechterungs-Fruehwarnung (12/2026) ──
    # Vergleicht die letzten N zaehlfaehigen Zyklen (ohne Zapfung, >=30 min)
    # mit den N davor und mit einer persistierten Basis (erste N Zyklen je
    # Saison). Faellt die Rate um >= Warn-Schwelle, wird EINMAL je Episode
    # gewarnt (Log = Telegram) und die Warnung bleibt im Lern-Drift sichtbar,
    # bis sie sich auf die Erholungs-Schwelle erholt hat (Hysterese gegen
    # Flackern). Woechentliche Snapshots der gelernten Raten ueberleben die
    # 50-Zyklen-Grenze und machen Langzeit-Vergleiche moeglich.
    heizrate_trend_aktiv: bool = True
    heizrate_trend_fenster_n: int = 10
    heizrate_trend_min_n: int = 5
    heizrate_warn_abfall_prozent: float = 20.0
    heizrate_warn_erholung_prozent: float = 15.0
    heizrate_snapshot_tage: int = 7
    heizrate_snapshot_max: int = 104

    # ── Zielzeit (Zapfverhalten) ──
    target_hour_ewma_alpha: float = 0.15
    target_hour_min_samples: int = 3
    # "Richtig berechnet" fuer den Abend (12.12.2026, Nutzerentscheid):
    # Die gelernte Zapfzeit darf die feste 18:00 nur ueberschreiben, wenn
    # genuegend aktuelle, plausible Abend-Zapfungen im passenden Tagtyp
    # vorliegen und deren Streuung klein ist. Sonst bleibt 18:00 der
    # Rueckfall - ein einzelner/alter/weit gestreuter EWMA-Wert darf die
    # Abendgarantie nicht verschieben (Live: gelernt 21:25 hinter der
    # Sperre, bzw. 19:87 global).
    target_hour_learned_override_min_samples: int = 6
    target_hour_learned_override_max_tage: int = 30
    target_hour_learned_override_max_streuung_h: float = 1.5
    max_usage_events: int = 100
    # ── Zapfung: ein Abfallvorgang darf nicht bei jedem 10-s-Sample neu zählen ──
    usage_event_cooldown_min: int = 10
    # Zapfungs-Erkennung (Befund 18.10.2026): Das Ereignis wurde beim ERSTEN
    # Sample ueber der Schwelle abgeschlossen und mit diesem Ein-Sample-Delta
    # gespeichert. Im Betriebslog 14.09.-18.10.2026 hatten dadurch 26 von 27
    # Ereignissen einen gewichteten Abfall < 1 K (die meisten exakt 0,50 K =
    # Schwellwert) - und der 10-min-Cooldown verschluckte danach die ECHTE
    # Zapfung: Am 18.10. wurde um 18:28 "gew. 0,56K" gelernt, waehrend der
    # Speicher von 41,8 auf 22,2 C fiel. Der wert steuerte ausserdem die
    # gelernte Abend-Zielzeit (18,4 h) und damit den CalcStart-Fahrplan.
    #
    # Jetzt wird das Ereignis ueber ein Fenster verfolgt (maximaler Abfall ab
    # Beginn), und nur PLAUSIBLE Vorgaenge fliessen in die Zielzeit ein:
    # staerkster Abfall >= usage_event_min_drop_k UND Flanke >= min_slope.
    # Damit fallen sowohl das Sensorrauschen (kleiner Abfall) als auch das
    # langsame Abkuehlen des Speichers (grosse Summe, flache Flanke) heraus -
    # beide werden weiterhin protokolliert, aber nicht gelernt.
    usage_event_ruhe_min: float = 5.0
    usage_event_fenster_max_min: float = 20.0
    usage_event_min_drop_k: float = 2.0
    #: Ab dieser Flanke gilt ein Sample als "steile Phase". Der Speicher kuehlt
    #: im Leerlauf mit bis zu 0,5 K/min ab (Log 14.09.-18.10.2026), eine
    #: Zapfung bewegt den unteren Fuehler mit mehreren K/min - 1,0 trennt beides.
    usage_event_min_slope_k_min: float = 1.0
    # BUGFIX (22.10.2026): Speichervolumen fuer die Schaetzung der
    # Zapfungsmenge. Ohne Volumen laesst sich der Temperaturabfall nicht
    # in eine Menge umrechnen.
    # Konsistenz (12/2026): Volumen und Kaltwasser kommen aus EINER
    # Quelle - der WP-Config `boiler_modell` (volumen_l/kaltwasser_c).
    # `_hole_gelernte_werte` synchronisiert sie bei jedem update() hierher
    # (analog pv_array_size_qm); die Werte hier sind nur noch Fallback,
    # wenn der Aufrufer sie nicht liefert.
    speicher_volumen_l: float = DEFAULT_SPEICHER_VOLUMEN_L
    kaltwasser_c: float = DEFAULT_KALTWASSER_C
    # Mindestanzahl gelernter Zapfungen, bevor die Menge verwendet wird.
    zapfmenge_min_samples: int = 2
    # Mindestanzahl Zapfungen je Wochentag, bevor der wochentags-
    # spezifische Wert verwendet wird.
    zapfmenge_min_samples_per_wochentag: int = 2


    max_usage_per_half_day: int = 2

    # ── Start-Korrektur (Ziel-Verfehlung / Zu-frueh) ──
    # Selbstlernend (EWMA), aber konservativ und geklemmt: Aus der
    # Temperaturabweichung am Zyklus-Ende wird ueber die gelernte Heizrate
    # ein Minuten-Vorschlag berechnet und per EWMA geglaettet. Ziel verfehlt
    # -> positiv (frueher), Ueberschuss -> negativ (spaeter), im Zielbereich
    # -> laeuft zu 0. Getrennt fuer Werktag (Mo-Fr) / Wochenende (Sa-So).
    start_korrektur_aktiv: bool = True
    #: Start-Korrektur adaptiv (EWMA) - siehe Kommentar oben.
    #: (EWMA ersetzt die frueheren Zaehler-Schwellen)
    start_korrektur_ewma_alpha: float = 0.2
    #: Maximaler Sprung je Beobachtung (Minuten).
    #: (EWMA ersetzt die frueheren Zaehler-Schwellen)
    start_korrektur_max_step_min: float = 20.0
    # (die frueheren Zaehler-/Sprung-Schwellen sind durch EWMA ersetzt)
    #: Harter Deckel (Minuten) fuer die Gesamtkorrektur - verhindert, dass die
    #: Regel "ueberschiesst" und den Start unsinnig weit nach vorne legt.
    start_korrektur_max_min: float = 45.0
    #: Toleranz (K) um den Sollwert: nur wenn der KAELTESTE der drei Fuehler
    #: mehr als diesen Wert unter Soll liegt, gilt das Ziel als verfehlt.
    start_korrektur_toleranz_k: float = 1.0
    #: Ab diesem Ueberschuss (K) ueber Soll (kaeltester Fuehler) gilt der Lauf
    #: als "zu frueh" gestartet.
    start_korrektur_overshoot_k: float = 4.0
    #: Schutzfenster (Minuten) VOR dem Zyklus: Gab es darin eine plausible
    #: Zapfung, wird der Lauf NICHT als Verfehlung gewertet (sonst verfrueht
    #: eine ungewoehnliche Zapfung den Start ueber Stunden).
    start_korrektur_zapf_schutz_min: float = 90.0
    #: Nach so vielen Tagen OHNE CalcStart-Zyklus (oder bei Saisonwechsel)
    #: werden die gelernten Werte auf 0 zurueckgesetzt - verhindert, dass ein
    #: veralteter Wert (z. B. aus dem Winter) in die naechste Saison wandert.
    start_korrektur_reset_tage: int = 30

    # ── Gelernte Fenster ──
    window_vorlauf_evening_h: float = 1.5
    window_nachlauf_evening_h: float = 0.75
    window_vorlauf_morning_h: float = 1.5
    window_nachlauf_morning_h: float = 0.75
    window_days: int = 14
    window_min_samples: int = 4

    # ── Komfort-Verletzungen ──
    comfort_grenz_c: float = 40.0
    comfort_max_pro_tag: int = 3
    comfort_max_entries: int = 200
    #: Eine anhaltende Kuehlphase ist EIN Ereignis, nicht drei. Ohne diese
    #: Sperre zaehlte und meldete der 10-s-Takt dieselbe Verletzung dreimal
    #: hintereinander (Nutzer-Log 28.09.2026, 18:43:18/28/37) und blaehte
    #: zusaetzlich die Statistik in api.py (`verletzungen_7d`) auf das
    #: Dreifache. Analog zur Zapfungs-Entprellung `usage_event_cooldown_min`.
    comfort_cooldown_min: int = 30
    comfort_bonus_schwellwert: int = 2
    comfort_bonus_vorlauf_h: float = 0.5
    # ── Blinde Zeiten rückwärts lernen (12.12.2026) ──
    # Die Tageszählung oben sieht nur "Kompressor aus + ausserhalb
    # Nachtsperre". Die Offline-Auswertung der CSVs (Analyse/
    # komfort_rueckwaerts.py, Sept.-Dez. 2026) fand die eigentlichen
    # Unterversorgungen aber genau in den blinden Zeiten:
    #   * Mittag/Nachmittag bei laufendem Kompressor (oben < 40 C
    #     waehrend des Heizens, Volumen < 45 l in 5,7-7,6 % der Minuten)
    #   * Duschen 19-22 Uhr in der Nachtsperre (3,4 % der Minuten
    #     < 45 l nutzbar) - live wurde dort gar nichts gezaehlt.
    # Diese Episoden werden getrennt gezaehlt (eigene Liste, s.
    # LearningData.komfort_blind_episoden) und als begrenzter
    # Zusatz-Vorlauf in die Start-Korrektur der betroffenen Etappe
    # eingespeist (Mittag/Abend) - NICHT in PV-Regeln oder
    # Sicherheitsgrenzen. Tagesgrenze/Cooldown der klassischen
    # Zaehlung bleiben unveraendert (compat zu bestehenden Tests).
    comfort_blind_aktiv: bool = True
    comfort_blind_schwellwert: int = 3
    comfort_blind_bonus_min: float = 15.0
    comfort_blind_max_min: float = 30.0

    # ── Quellen-Attribution / Zu-frueh ──
    zu_frueh_fenster_min: int = 45
    zu_frueh_threshold_w: float = 800.0
    zu_frueh_max_entries: int = 100

    # ── Surplus-Profil ──
    surplus_ewma_alpha: float = 0.08
    surplus_min_samples_pro_stunde: int = 5
    surplus_min_brauchbare_stunden: int = 4

    # ── Forecast-Kalibrierung ──
    forecast_ewma_alpha: float = 0.3
    forecast_min_samples: int = 3
    forecast_ratio_min: float = 0.3
    forecast_ratio_max: float = 2.0
    forecast_kalibrierung_ab_stunde: int = 20
    #: PV-Arrayflaeche in m2. Wird fuer die Forecast-Kalibrierung
    #: gebraucht, um die Prognose (Wh/m2) in Wh umzurechnen.
    #:
    #: ACHTUNG: Dieselbe Groesse liegt als `wp.pv_array_size_qm` in
    #: `wp_steuerung_parameter.json` (dort auch fuer die Stundensprognose
    #: verwendet). Der Wert hier ist nur der Rueckfall, falls die
    #: LearningEngine die WP-Config nicht bekommt - sonst wuerden zwei
    #: getrennte Werte auseinanderlaufen. `set_pv_array_size()` in
    #: `LearningEngine.update()` haelt beide synchron.
    pv_array_size_qm: float = DEFAULT_PV_ARRAY_SIZE_QM

    # ── Allgemein ──
    max_cycles: int = 50
    config_version: int = 1

    def __post_init__(self):
        """Plausibilitaets-Aenderung (begrenzen statt ablehnen).

        Verhindert Fehlkonfiguration, die die Start-Korrektur "überschiessen"
        oder ausser Kontrolle geraten liesse (z. B. alpha > 1, negativer
        Deckel, max_step > max_min). Werte werden bewusst geklemmt, damit ein
        alter/merkwürdiger persistierter Wert nicht den ganzen Zyklus bricht.
        """
        def _clamp(name, wert, lo, hi):
            try:
                wert = float(wert)
            except (TypeError, ValueError):
                wert = lo
            setattr(self, name, max(lo, min(hi, wert)))

        self.start_korrektur_ewma_alpha = max(
            0.0, min(1.0, float(self.start_korrektur_ewma_alpha)))
        _clamp("start_korrektur_max_min", self.start_korrektur_max_min, 0.0, 240.0)
        _clamp("start_korrektur_max_step_min",
               self.start_korrektur_max_step_min, 0.0, self.start_korrektur_max_min)
        _clamp("start_korrektur_toleranz_k",
               self.start_korrektur_toleranz_k, 0.0, 20.0)
        _clamp("start_korrektur_overshoot_k",
               self.start_korrektur_overshoot_k, 0.0, 30.0)
        _clamp("start_korrektur_zapf_schutz_min",
               self.start_korrektur_zapf_schutz_min, 0.0, 720.0)
        try:
            self.start_korrektur_reset_tage = max(
                0, int(self.start_korrektur_reset_tage))
        except (TypeError, ValueError):
            self.start_korrektur_reset_tage = 30


def _filtere_config_keys(config_raw):
    """Nur bekannte LearningConfig-Felder uebernehmen.

    Ein unbekannter Schluessel (z. B. aus einer neueren/aelteren Version) darf
    nicht dafuer sorgen, dass der komplette Lernstand verworfen wird - bisher
    liess ``LearningConfig(**config_raw)`` bei einem Fremd-Key einen TypeError
    fallen, der im Lade- except landete und alle gelernten Werte auf Defaults
    zuruecksetzte.
    """
    if not isinstance(config_raw, dict):
        return {}
    bekannte = {f.name for f in fields(LearningConfig)}
    return {k: v for k, v in config_raw.items() if k in bekannte}


def _beschraenke_surplus_by_hour(
        buckets: Dict[str, Any],
        heute: Optional[object] = None) -> Dict[str, Any]:
    """Nur die letzten ``SURPLUS_AUFBEWAHRUNG_TAGE`` Tages-Buckets behalten.

    Die Keys sind "YYYY-MM-DD-HH" (Tag+Stunde). Ohne diese Beschraenkung
    waechst das Feld unbegrenzt (24 Eintraege/Tag), und die JSON wird bei
    jedem _save() komplett neu geschrieben - auf der SD-Karte des Pi ein
    Jahr lang ~8.760 Eintraege. Der Getter nutzt ohnehin nur die letzten
    7 Tage je Stunde. Unlesbare Keys werden verworfen.

    ``heute`` ist ein ``datetime.date`` (oder datetime); Default ist das
    Systemdatum. Beim Tageswechsel in update() wird das Engine-``now``
    uebergeben, damit historische (Test-)Daten nicht am Systemdatum
    gemessen werden.
    """
    if not isinstance(buckets, dict) or not buckets:
        return {}
    if heute is None:
        heute_d = datetime.now().date()
    elif isinstance(heute, datetime):
        heute_d = heute.date()
    else:
        heute_d = heute  # type: ignore[assignment]
    try:
        grenze = heute_d - timedelta(days=SURPLUS_AUFBEWAHRUNG_TAGE)  # type: ignore[operator]
    except (TypeError, AttributeError):
        return dict(buckets)
    behalten: Dict[str, Any] = {}
    for key, wert in buckets.items():
        try:
            tag = datetime.strptime(str(key)[:10], "%Y-%m-%d").date()
        except (TypeError, ValueError):
            continue
        if tag >= grenze:
            behalten[key] = wert
    return behalten


def _perzentil(sorted_werte, p: float) -> float:
    """Perzentil (naechster Rang) einer bereits sortierten Liste."""
    if not sorted_werte:
        raise ValueError("leere Liste")
    idx = int(round(p * (len(sorted_werte) - 1)))
    idx = max(0, min(len(sorted_werte) - 1, idx))
    return float(sorted_werte[idx])


def _sanitisiere_heat_rates(heat_rates, fallback):
    """Jede Saison auf ein valides ``{"avg": float, "count": int}`` normalisieren.

    Ein malformed Saison-Eintrag (fehlendes ``count``/``avg`` oder falscher
    Typ) wuerde sonst spaeter beim Lesen (KeyError/TypeError) den Regelzyklus
    abstuerzen lassen - ausserhalb des Lade- try/except.
    """
    if not isinstance(heat_rates, dict):
        return fallback
    bereinigt = {}
    for saison, werte in heat_rates.items():
        if not isinstance(werte, dict):
            continue
        try:
            avg = float(werte.get("avg", 3.0))
        except (TypeError, ValueError):
            avg = 3.0
        try:
            count = int(werte.get("count", 0))
        except (TypeError, ValueError):
            count = 0
        eintrag = {"avg": avg, "count": count}
        # Nr. 5: Mitten-Rate (avg_mitte/count_mitte) mit uebernehmen,
        # wenn vorhanden und plausibel - sonst geht sie beim Laden
        # verloren (Roundtrip-Test).
        try:
            if isinstance(werte.get("avg_mitte"), (int, float)) \
                    and not isinstance(werte.get("avg_mitte"), bool):
                eintrag["avg_mitte"] = float(werte["avg_mitte"])
            if isinstance(werte.get("count_mitte"), (int, float)) \
                    and not isinstance(werte.get("count_mitte"), bool):
                eintrag["count_mitte"] = int(werte["count_mitte"])
        except (TypeError, ValueError):
            pass
        bereinigt[saison] = eintrag
    return bereinigt or fallback


def _sanitisiere_start_korrektur(raw_value):
    """Jeden Tagtyp auf ``{"Mittag": float, "Abend": float}`` normalisieren.

    Migration bestehender Formen:
      * neue Etappen-Form ``{"Mittag":..,"Abend":..}`` -> direkt uebernehmen,
      * alte Float-Form ``{"werk": 12.5}`` -> auf beide Etappen verteilen,
      * alte Zaehler-Form ``{"verfehlt":..,"zu_frueh":..}`` -> 0.0.

    Ein malformed Eintrag darf den Regelzyklus nicht abstuerzen lassen. Werte
    werden defensiv auf +/-120 min begrenzt (der harte Deckel kommt spaeter aus
    der Config).
    """
    def _ein_wert(wert):
        if isinstance(wert, dict):
            # Neue Etappen-Form?
            if "Mittag" in wert or "Abend" in wert:
                out = {}
                for etappe in ("Mittag", "Abend"):
                    try:
                        v = float(wert.get(etappe, 0.0))
                    except (TypeError, ValueError):
                        v = 0.0
                    out[etappe] = max(-120.0, min(120.0, v))
                return out
            # Alte Zaehler-Form -> 0.0.
            return {"Mittag": 0.0, "Abend": 0.0}
        try:
            v = float(wert)
        except (TypeError, ValueError):
            v = 0.0
        v = max(-120.0, min(120.0, v))
        return {"Mittag": v, "Abend": v}

    fallback = {"werk": {"Mittag": 0.0, "Abend": 0.0},
                "we": {"Mittag": 0.0, "Abend": 0.0}}
    if not isinstance(raw_value, dict):
        return fallback
    return {tag: _ein_wert(raw_value.get(tag, 0.0)) for tag in ("werk", "we")}


@dataclass
class HeatingCycle:
    """Ein abgeschlossener Aufheizvorgang."""
    start_time: str  # ISO-Format
    end_time: str
    start_temp_unten: float
    end_temp_unten: float
    start_temp_mitte: float
    end_temp_mitte: float
    duration_min: float
    rate_unten_c_h: float
    rate_gesamt_c_h: float
    season: str  # winter / transition / summer
    # Energie-Quellen-Attribution (optional, alte Datensaetze ohne diese Felder)
    avg_feedin_watt: Optional[float] = None
    avg_soc: Optional[float] = None
    quelle: str = ""  # pv / batterie / gemischt / netz
    # Prio 2 (12/2026): Ob dieser Zyklus zur Raten-/Modellbildung zaehlte
    # (Sensoren da, lang genug, Anstig, keine Zapfung waehrend des Laufs).
    # Altbestaende ohne das Feld gelten in der Diagnose als nicht zaehlfaehig,
    # bis sie durch neue Zyklen ersetzt sind - die Diagnose vergleicht dann
    # nur noch vergleichbare (zaehlfaehige) Zyklen statt Rohzyklen.
    zaehlfaehig: bool = False


@dataclass
class UsageEvent:
    """Erkannte Warmwasser-Zapfung.
    
    Temperaturabfall an allen drei Fühler:
    unten kühlt zuerst, mitte folgt, oben zuletzt.
    """
    timestamp: str  # ISO-Format
    # Temperaturwerte VOR der Zapfung (Stand des vorherigen Zyklus)
    temp_before_unten: float
    temp_before_mitte: float
    temp_before_oben: float
    # Temperaturwerte NACH der Zapfung (aktueller Zyklus)
    temp_after_unten: float
    temp_after_mitte: float
    temp_after_oben: float
    # Temperaturabfall je Fühler in Kelvin
    drop_unten_k: float
    drop_mitte_k: float
    drop_oben_k: float
    # Gewichteter Gesamt-Abfall (gewichtet nach Sensorempfindlichkeit)
    drop_gesamt_k: float
    #: True, wenn der Vorgang die Plausibilitaetsgrenzen erfuellt
    #: (staerkster Abfall UND Flanke, siehe LearningConfig) und deshalb in
    #: die gelernte Zielzeit einfliesst. Altbestand kennt das Feld nicht und
    #: wird als plausibel gelesen.
    plausibel: bool = True
    #: Geschaetzte Zapfungsmenge in Litern (BUGFIX 22.10.2026).
    #:
    #: Aus dem Abfall des unteren Fuehlers und dem Speichervolumen:
    #:   V = Q * (T_vor - T_nach) / (rho * c_p * V_speicher)
    #: mit Q = zapfmenge, T = Temperatur, V_speicher = Volumen.
    #: 0.0, wenn das Volumen unbekannt ist.
    zapfmenge_l: float = 0.0


@dataclass
class LearningData:
    """Persistente Lerndaten."""
    # Heizraten (saisonal)
    cycles: List[Dict]
    heat_rates: Dict[str, Dict]
    
    # Zielzeit (Zapfverhalten)
    usage_events: List[Dict]
    learned_target_hour: float
    target_hour_samples: int

    # Gelernte MORGENliche Zapf-Zeit (Duschen frueh morgens)
    learned_morning_target_hour: float = 7.0
    morning_target_hour_samples: int = 0
    # Gelernte MITTAGS-Zapf-Zeit (12.12.2026, Nutzerentscheid: CalcStart-Mittag
    # wie Abend behandeln). Band 11-17 Uhr (wie das Blind-Fenster "Mittag");
    # Zapfungen ausserhalb der Baender morgen (5-12) / abend (16-24) landen
    # hier NICHT, sie bleiben eigene Tracks. Default 12.0 nur als EWMA-Start;
    # der Getter liefert erst nach dem Qualitaets-Gate einen Wert.
    learned_mittag_target_hour: float = 12.0
    mittag_target_hour_samples: int = 0
    learned_mittag_target_hour_werk: float = 0.0
    learned_mittag_target_hour_we: float = 0.0
    mittag_target_hour_samples_werk: int = 0
    mittag_target_hour_samples_we: int = 0
    # Morgen-Zielzeit je Tagtyp (Technik-Aufarbeitung): analog zur
    # Abend-Zielzeit getrennt fuer Werktag/Wochenende gelernt.
    learned_morning_target_hour_werk: float = 0.0
    learned_morning_target_hour_we: float = 0.0
    morning_target_hour_samples_werk: int = 0
    morning_target_hour_samples_we: int = 0

    # Zapfungsmenge (BUGFIX 22.10.2026): Aus dem Temperaturabfall des
    # unteren Fuehlers und dem Speichervolumen geschaetzt.
    learned_zapfmenge_l: float = 0.0
    zapfmenge_samples: int = 0
    #: Zapfungsmenge je Wochentag (BUGFIX 22.10.2026).
    #:
    #: Sonntag wird durch Baden mehr Warmwasser gebraucht als fuer eine
    #: Dusche unter der Woche. Live-Messung (Entscheidungslog
    #: 09.-15.10.2026): groesster steiler Temperaturabfall am unteren
    #: Fuehler - Sa 5,8 K, Fr 4,2 K, Do 3,2 K, Mi 2,7 K, Mo 2,1 K.
    #:
    #: Schluessel: "0"=Montag .. "6"=Sonntag. Gespeichert wird der
    #: Mittelwert je Wochentag (Median waere robuster, ist aber hier
    #: bewusst nicht implementiert - die Vorhaltung nutzt ohnehin den
    #: Peak als uebergeordneten Wert).
    learned_zapfmenge_je_wochentag: Dict[str, float] = field(default_factory=dict)
    #: Zaehler je Wochentag, damit erst nach genug Beobachtungen
    #: gelernt wird (sonst wuerde ein einzelner Montag die Vorhaltung
    #: fuer den ganzen Monat bestimmen).
    zapfmenge_samples_je_wochentag: Dict[str, int] = field(default_factory=dict)
    #: Peak aus den gelernten Zapfungen (die groesste Menge) - fuer die
    #: Vorhaltung ist der schlimmste Fall relevant, nicht der Mittelwert.
    learned_zapfmenge_peak_l: float = 0.0

    # v5 (12/2026, Prio 1): Stunden-Abweichungen vor dem Watt-Fix
    # (doppelte Flaechen-Multiplikation, Commit a849c55, Deploy 09.12.)
    # werden beim Laden einmalig verworfen - siehe _migriere_stunden_abweichungen.
    version: int = 5
    komfort_verletzungen: List[str] = field(default_factory=list)
    # Blinde-Zeiten-Episoden (rueckwaerts gelernt, 12.12.2026): Dicts
    # {"ts": iso, "fenster": "Mittag"|"Abend", "art": "laufend"|"sperre",
    #  "oben_c": float, "volumen_l": float}. Getrennt von
    # komfort_verletzungen, damit Tagesgrenze/Morgen-Bonus unveraendert
    # bleiben. Fehlt in alten Dateien -> Default leer (robuster Loader).
    komfort_blind_episoden: List[Dict[str, Any]] = field(default_factory=list)
    # Letzter Sample-Zeitpunkt einer blinden Episode ZUR ERKENNUNG
    # (RAM-nahe Persistenz ueber dieses Feld): verhindert Doppelzaehlung
    # derselben zusammenhaengenden Episode nach Neustart/Luecke.
    komfort_blind_letzte_episode: str = ""

    # ── Baustein A: Quellen-Attribution ──
    runtime_by_quelle_sec: Dict[str, float] = field(default_factory=lambda: {
        "pv": 0.0, "batterie": 0.0, "gemischt": 0.0, "netz": 0.0,
    })
    # Zyklen mit Nicht-PV-Quelle, nach denen binnen 45 min doch >800W kamen:
    zu_frueh_events: List[str] = field(default_factory=list)

    # ── Baustein B: Forecast-Kalibrierung ──
    # EWMA von (taeglicher Netzeinschuss Wh / Prognose Wh/m2), geklemmt 0.3-2.0
    forecast_ratio: float = 1.0
    forecast_ratio_samples: int = 0
    # Stundenscharfe Deviation: {stunde: {forecast, actual, deviation}}
    forecast_hourly_deviations: Dict[str, Dict[str, float]] = field(default_factory=dict)

    # ── Verbrauchsbewusstsein: Stundensurplus-Profil ──
    # {"8": {"avg": 350.0, "n": 12}, ...}: gemitelte Netzeinspeisung je Stunde,
    # nur gesampelt bei AUSgeschaltetem Kompressor (= Haushaltsmuster pur).
    #
    # ACHTUNG (Befund 21.10.2026): Dieses Profil ist KEIN Tagesprofil. Es
    # unterscheidet weder Wochentag noch Saison, und der EWMA laeuft im
    # 10-Sekunden-Takt - der Wert ist nach 50 Sekunden "belastbar" und
    # friert dann auf dem aktuellen Tag ein. Fuer Aussagen ueber einen
    # ganzen TAG ist es deshalb unbrauchbar. Siehe dafuer
    # `tages_haushalt` (Tagesbilanz aus echten Tagessummen).
    surplus_by_hour: Dict[str, Dict[str, float]] = field(default_factory=dict)

    # ── Tages-Haushaltsbilanz (Befund 21.10.2026) ──
    # [{"ts": "2026-10-21", "verbrauch_wh": 1234.0}, ...]
    # Verbrauch des Haushalts je TAG, getrennt nach Wochentag ausgewertet.
    # Grundlage: erzeugte Energie (Wh) minus Einspeisung (Wh) des Tages.
    tages_haushalt: List[Dict] = field(default_factory=list)

    # ── Start-Korrektur: EWMA-Wert je Tagtyp UND Etappe (Minuten) ──
    # {"werk": {"Mittag": float, "Abend": float}, "we": {...}}
    # "werk" = Montag-Freitag, "we" = Samstag/Sonntag. Positiv = frueher,
    # negativ = spaeter. Adaptiv gelernt (EWMA), geklemmt - siehe
    # LearningConfig.start_korrektur_*.
    start_korrektur: Dict[str, Dict[str, float]] = field(
        default_factory=lambda: {
            "werk": {"Mittag": 0.0, "Abend": 0.0},
            "we": {"Mittag": 0.0, "Abend": 0.0},
        }
    )
    #: Letzter CalcStart-Zyklus (ISO-Datum) + dessen Saison - fuer den
    #: Reset nach Inaktivitaet / Saisonwechsel (#2).
    start_korrektur_last: str = ""
    start_korrektur_season: str = ""

    # ── Zielzeit je Tagtyp (Nr. 7) ──
    # Die globale learned_target_hour mischt Werktag und Wochenende. Diese
    # EWMA-Werte (Abend-Band) werden getrennt gelernt und vom Getter
    # bevorzugt genutzt, sobald genug Samples je Tagtyp vorliegen.
    learned_target_hour_werk: float = 0.0
    learned_target_hour_we: float = 0.0
    target_hour_samples_werk: int = 0
    target_hour_samples_we: int = 0

    # ── Online-Kalibrierung Speichermodell (Nr. 5) ──
    # Skalierungsfaktor auf die Heizleistung des thermischen Modells,
    # aus dem Vorhersagefehler je Heizzyklus gelernt (EWMA, geklemmt).
    speicher_leistung_faktor: float = 1.0
    speicher_leistung_samples: int = 0

    # ── Konfigurierbare Lernparameter (persistiert) ──
    config: LearningConfig = field(default_factory=LearningConfig)

    # ── Tages-Akkumulatoren (persistiert, Prio-1-Fix) ──
    # Diese Werte waren frueher nur im RAM. Bei einem Neustart am Abend
    # kalibrierte die Forecast-Logik mit einem fast leeren Tagesintegral
    # (oder doppelt, weil das Kalibrierungsdatum verloren war) und die
    # Tages-Haushaltsbilanz ging verloren. Sie werden jetzt mitgespeichert;
    # beim Laden nur uebernommen, wenn ihr Datum dem heutigen entspricht,
    # und beim Tageswechsel zurueckgesetzt.
    tages_akkumulator_tag: str = ""
    tages_akk_vortag: Dict[str, Any] = field(default_factory=dict)
    tages_akk_pv_wh: float = 0.0
    tages_akk_surplus_wh: float = 0.0
    tages_akk_haus_wh: float = 0.0
    tages_akk_mess_secs: float = 0.0
    kalibriert_datum: str = ""
    pending_zu_frueh: List[Dict[str, Any]] = field(default_factory=list)

    # ── Heizraten-Verlauf (12/2026) ──
    # Basis: Mittel der ersten heizrate_trend_fenster_n zaehlfaehigen Zyklen
    # je Saison (persistiert, sobald genug da sind) - ueberlebt die
    # 50-Zyklen-Rotation der cycles und erlaubt den Langzeit-Vergleich
    # "erste 10 vs. letzte 10" auch nach Monaten. Snapshots: woechentliche
    # Kopien der gelernten EWMA-Raten je Saison (max heizrate_snapshot_max).
    # Warnzustand: aktive Verschlechterungs-Episode je Saison (Hysterese) -
    # einmalige Log-Meldung beim Ausloesen, dauerhafte Anzeige im Drift.
    heizraten_baseline: Dict[str, Any] = field(default_factory=dict)
    heizraten_snapshots: List[Dict[str, Any]] = field(default_factory=list)
    heizrate_warnstatus: Dict[str, Any] = field(default_factory=dict)


def _get_season(month: int) -> str:
    """Bestimmt die Jahreszeit.

    Robustifizierung: Fruehling und Herbst werden getrennt gelernt
    (frueher gemeinsam als "transition"). Der Getter faellt fuer die
    beiden neuen Buckets auf den Altbestand "transition" zurueck,
    sodass keine Lernwerte verloren gehen (s. get_learned_heating_rate).
    """
    if month in (12, 1, 2):
        return "winter"
    if month in (3, 4, 5):
        return "fruehling"
    if month in (9, 10, 11):
        return "herbst"
    return "summer"


# Erster voller Tag mit sauberer Stundenbuchung nach dem Watt-Fix
# (Commit a849c55, deployed 09.12.2026): Die Buckets vom 09.12. selbst sind
# gemischt (vor dem Deploy x10, danach korrekt) und werden mit verworfen.
# Eintraege davor (21.10.-08.12.) wurden korrekt als W/m2 x Flaeche
# gerechnet und bleiben erhalten.
_STUNDEN_ABWEICHUNG_AB_TAG = "2026-12-10"


def _migriere_stunden_abweichungen(raw_deviations, version):
    """Einmalige Migration (v4 -> v5): verfälschte Stunden-Abweichungen weg.

    Vor dem Watt-Fix (a849c55) rechnete ``_erfasse_stunden_abweichung``
    die bereits in Watt vorliegenden Eingaben nochmals mit der
    Arrayflaeche (Faktor ~10 zu gross, live: 14 Uhr = 16048 Wh statt
    ~1605 Wh). Solange solche Tage im Median der Stundenfaktoren
    stecken, klemmen die Faktoren auf 0,2 und das PV-Fenster faellt auf
    den globalen fc_ratio zurueck statt auf die Stundenkorrektur.

    Strategie: Nur Eintraege mit Tag >= ``_STUNDEN_ABWEICHUNG_AB_TAG``
    behalten (die sind nachweislich sauber gebucht). Bei ``version >= 5``
    passiert nichts mehr (idempotent). Unlesbare Keys fallen weg.
    """
    if not isinstance(raw_deviations, dict) or not raw_deviations:
        return {}
    try:
        ver = int(version)
    except (TypeError, ValueError):
        ver = 0
    if ver >= 5:
        return dict(raw_deviations)
    behalten = {
        k: v for k, v in raw_deviations.items()
        if isinstance(v, dict) and str(k)[:10] >= _STUNDEN_ABWEICHUNG_AB_TAG
    }
    verworfen = len(raw_deviations) - len(behalten)
    if verworfen:
        logging.info(
            "Learning: Stunden-Abweichungen migriert (v%d -> v5): "
            "%d verfaelschte Buckets vor %s verworfen, %d behalten",
            ver, verworfen, _STUNDEN_ABWEICHUNG_AB_TAG, len(behalten))
    return behalten


def _learning_data_aus_raw(raw, defaults, usage_events):
    """Generischer Loader: alle ``LearningData``-Felder aus ``raw``.

    Technik-Aufarbeitung (12/2026): Frueher wurden die Felder von Hand
    aufgelistet - ein vergessenes Feld (z. B. die Zapfmenge, Prio 1)
    ging bei jedem Neustart verloren. Jetzt wird jedes Dataclass-Feld,
    das in der Datei vorhanden ist, uebernommen; fehlende/ungueltige
    Werte fallen auf den Dataclass-Default zurueck, Fremdfelder werden
    ignoriert. Die bekannten Spezialbehandlungen bleiben erhalten:
    Heat-Rate-Sanitisierung, Surplus-Pruning (28 Tage), Tagesbilanz-
    Filter (nur Eintraege mit "saison"), Start-Korrektur-Migration,
    Stunden-Abweichungs-Migration (v4 -> v5, Prio 1) und
    Config-Key-Filterung.
    """
    if not isinstance(raw, dict):
        return defaults
    kwargs = {}
    for f in fields(LearningData):
        if f.name == "config":
            kwargs[f.name] = LearningConfig(
                **_filtere_config_keys(raw.get("config", {})))
            continue
        if f.name == "heat_rates":
            kwargs[f.name] = _sanitisiere_heat_rates(
                raw.get("heat_rates", defaults.heat_rates),
                defaults.heat_rates)
            continue
        if f.name == "usage_events":
            kwargs[f.name] = usage_events
            continue
        if f.name == "surplus_by_hour":
            kwargs[f.name] = _beschraenke_surplus_by_hour(
                raw.get("surplus_by_hour", {}) or {})
            continue
        if f.name == "tages_haushalt":
            # BUGFIX (21.10.2026): Alte Eintraege OHNE "saison" (fehlerhafte
            # Formel "Erzeugung - Einspeisung") werden verworfen.
            kwargs[f.name] = [
                dict(e) for e in (raw.get("tages_haushalt", []) or [])
                if isinstance(e, dict) and e.get("saison")
            ]
            continue
        if f.name == "forecast_hourly_deviations":
            # Prio-1-Migration (v4 -> v5): Vor dem Watt-Fix mit der
            # Flaeche doppelt multiplizierte Tages-Buckets verwerfen.
            # Version aus dem Roh-JSON lesen (noch nicht verarbeitet).
            kwargs[f.name] = _migriere_stunden_abweichungen(
                raw.get("forecast_hourly_deviations", {}) or {},
                raw.get("version", 0))
            continue
        if f.name == "start_korrektur":
            kwargs[f.name] = _sanitisiere_start_korrektur(
                raw.get("start_korrektur"))
            continue
        if f.name not in raw:
            continue
        wert = raw.get(f.name)
        # Typkoerzion wie bisher fuer die numerischen Felder; sonst
        # Rohwert uebernehmen, Defaults bleiben bei None aus der Datei.
        if f.type in ("float", float) or (isinstance(f.type, str)
                                          and f.type == "float"):
            try:
                wert = float(wert or 0.0)
            except (TypeError, ValueError):
                continue
        elif f.type in ("int", int) or (isinstance(f.type, str)
                                        and f.type == "int"):
            try:
                wert = int(wert or 0)
            except (TypeError, ValueError):
                continue
        elif f.type in ("str", str) or (isinstance(f.type, str)
                                        and f.type == "str"):
            wert = str(wert or "")
        kwargs[f.name] = wert
    # Pflichtfelder ohne Dataclass-Default (cycles, learned_target_hour,
    # target_hour_samples) aus den Defaults ergaenzen, falls sie in der
    # Datei fehlen - sonst wuerde LearningData() fehlschlagen und der
    # komplette Lernstand verworfen.
    for _pflicht in ("cycles", "learned_target_hour", "target_hour_samples"):
        if _pflicht not in kwargs:
            kwargs[_pflicht] = getattr(defaults, _pflicht)
    # Versions-Anhebung der Stunden-Abweichungs-Migration (Prio 1):
    # Der generische Durchlauf uebernimmt sonst die alte Version (4) aus
    # dem JSON - dann wuerde beim naechsten Start erneut migriert und
    # dabei evtl. schon sauber gelernte Eintraege verworfen. Wer migriert
    # wurde, traegt ab jetzt v5 (Dataclass-Default der neuen Datei).
    try:
        _ver_geladen = int(kwargs.get("version", 0) or 0)
    except (TypeError, ValueError):
        _ver_geladen = 0
    if _ver_geladen < 5:
        kwargs["version"] = 5
    return LearningData(**kwargs)


class LearningEngine:
    """Hauptklasse für das selbstlernende Verhalten."""

    def __init__(self, data_path: str = LEARNING_DATA_FILE):
        self.data_path = data_path
        self.data = self._load()
        self._last_compressor_state = False
        # Nach einem Neustart keine laufende Abkühlung doppelt als neue
        # Zapfung zählen. Die zuletzt persistierte Event-Zeit ist der Startwert.
        self._last_usage_event_time: Optional[datetime] = None
        for event in reversed(self.data.usage_events):
            parsed = self._parse_ts(event.get("timestamp"))
            if parsed is not None:
                self._last_usage_event_time = parsed
                break
        self._cycle_start_time: Optional[datetime] = None
        self._cycle_start_temps: Optional[Dict[str, float]] = None
        # Start-Regel des laufenden Zyklus (fuer die Start-Korrektur: nur
        # CalcStart-Laeufe zaehlen, keine Legionellen-/PV-/Netz-Laeufe).
        self._cycle_start_regel: Optional[str] = None
        # Zielkriterium des laufenden Zyklus (Etappen-Nutzvolumen, Review
        # 14.12.2026) - siehe _vermerke_startkorrektur.
        self._cycle_calcstart_ziel: Optional[Dict[str, Any]] = None
        # Start-Korrektur-Flag des aktuellen Zyklus; Sondermodi werden beim
        # Zyklusstart erfasst und nicht erst am Zyklusende neu bewertet.
        self._cycle_start_korrektur_aktiv: Optional[bool] = None
        self._cycle_start_korrektur_soll_c: Optional[float] = None
        self._last_temps: Optional[Dict[str, Optional[float]]] = None
        self._last_temp_time: Optional[datetime] = None
        # Laufender Zapfungs-Vorgang (max. Abfall/Flanke werden verfolgt,
        # siehe _detect_usage/_verfolge_usage). Nur im RAM - ein Neustart
        # verwirft ihn, das Ereignis ist dann verloren (unkritisch).
        self._pending_usage: Optional[Dict] = None
        self._komfort_grenz_c: float = self.data.config.comfort_grenz_c
        # Blinde-Zeiten-Episoden (12.12.2026): RAM-Zeitstempel der
        # letzten Episode - Luecken > cooldown trennen neue Episode.
        self._blind_letzte_ts: Optional[datetime] = self._parse_ts(
            str(getattr(self.data, "komfort_blind_letzte_episode", "") or ""))
        # Solar-Tracking (Attribution/Kalibrierung/Surplus-Profil)
        self._cycle_feedin_ws: float = 0.0   # Zeitintegral Einspeisung [Ws]
        self._cycle_soc_sum_ws: float = 0.0
        self._cycle_secs: float = 0.0
        self._pending_zu_frueh: List[Dict] = []   # {"ende": iso, "verpasste_wh": Wh}
        self._day_surplus_wh: float = 0.0
        self._day_pv_wh: float = 0.0
        # BUGFIX (21.10.2026): Tagesbilanz des echten Hausverbrauchs
        # (Wechselrichterbilanz: acpower - feedin - batPower).
        self._day_haus_wh: float = 0.0
        self._day_mess_secs: float = 0.0
        self._surplus_tag: str = ""
        self._kalibriert_datum: str = ""
        # Prio-1-Fix: Tages-Akkumulatoren aus der Datei wiederherstellen,
        # wenn sie zum HEUTIGEN Tag gehoeren. Sonst (Ablauf gestern) faengt
        # der Tag sauber bei 0 an - der Tageswechsel in update() erledigt
        # das dann ueber _bilanziere_vortag. Zusaetzlich: Die Vortag-Werte
        # (pv/haus/mess) fuer die Bilanzierung nach einem Neustart ueber
        # Mitternacht.
        _heute = datetime.now().strftime("%Y-%m-%d")
        if self.data.tages_akkumulator_tag == _heute:
            self._day_pv_wh = float(self.data.tages_akk_pv_wh or 0.0)
            self._day_surplus_wh = float(self.data.tages_akk_surplus_wh or 0.0)
            self._day_haus_wh = float(self.data.tages_akk_haus_wh or 0.0)
            self._day_mess_secs = float(self.data.tages_akk_mess_secs or 0.0)
            self._surplus_tag = self.data.tages_akkumulator_tag
            self._pending_zu_frueh = list(self.data.pending_zu_frueh or [])
        elif self.data.tages_akk_vortag:
            # Neustart nach Mitternacht: Vortag-Werte fuer _bilanziere_vortag.
            _v = self.data.tages_akk_vortag
            self._day_pv_wh = float(_v.get("pv_wh", 0.0) or 0.0)
            self._day_surplus_wh = float(_v.get("surplus_wh", 0.0) or 0.0)
            self._day_haus_wh = float(_v.get("haus_wh", 0.0) or 0.0)
            self._day_mess_secs = float(_v.get("mess_secs", 0.0) or 0.0)
            self._surplus_tag = str(_v.get("tag", "") or "") or None
        self._kalibriert_datum = str(self.data.kalibriert_datum or "")
        # Monotoner Zeitstempel der letzten Tages-Akkumulator-Speicherung.
        self._letzte_tages_speicherung: float = 0.0
        self._last_update_time: Optional[datetime] = None
        # Zeitstempel der letzten echten Speicherung (monoton) - koalesziert
        # mehrfaches _save() im selben Zyklus (SD-Karte schonen).
        self._letzte_speicherung: float = 0.0

    def _load(self) -> LearningData:
        """Lerndaten aus JSON laden oder Defaults erstellen."""
        defaults = LearningData(
            cycles=[], usage_events=[],
            heat_rates={"winter": {"avg": 3.0, "count": 0},
                       "transition": {"avg": 3.0, "count": 0},
                       "summer": {"avg": 3.0, "count": 0}},
            learned_target_hour=17.0, target_hour_samples=0, version=5
        )
        try:
            if os.path.exists(self.data_path):
                with open(self.data_path, 'r', encoding='utf-8') as f:
                    raw = json.load(f)
                # Abwaertskompatibilitaet: alte Zapfungsereignisse
                # (temp_before/temp_after/drop_k) in neues Format
                # konvertieren
                usage_events = raw.get("usage_events", [])
                for ev in usage_events:
                    if "drop_unten_k" not in ev and "drop_k" in ev:
                        # Altes Format -> neues Format
                        ev["temp_before_unten"] = ev.get("temp_before", 0.0)
                        ev["temp_before_mitte"] = 0.0
                        ev["temp_before_oben"] = ev.get("temp_before", 0.0)
                        ev["temp_after_unten"] = ev.get("temp_after", 0.0)
                        ev["temp_after_mitte"] = 0.0
                        ev["temp_after_oben"] = ev.get("temp_after", 0.0)
                        ev["drop_unten_k"] = ev.get("drop_k", 0.0)
                        ev["drop_mitte_k"] = 0.0
                        ev["drop_oben_k"] = ev.get("drop_k", 0.0)
                        ev["drop_gesamt_k"] = ev.get("drop_k", 0.0)
                        # Alte Felder entfernen
                        ev.pop("temp_before", None)
                        ev.pop("temp_after", None)
                        ev.pop("drop_k", None)
                return _learning_data_aus_raw(raw, defaults, usage_events)
        except Exception as e:
            logging.warning(f"Konnte Lern-Daten nicht laden: {e}")
            self._sichere_korrupte_datei()
        return defaults

    def _sichere_korrupte_datei(self):
        """Bewahrt eine unlesbare Lerndatei auf, bevor Defaults sie ueberschreiben."""
        try:
            if os.path.exists(self.data_path):
                backup = f"{self.data_path}.korrupt-{datetime.now().strftime('%Y%m%d_%H%M%S')}"
                shutil.copy2(self.data_path, backup)
                logging.warning(f"Korrupte Lern-Datei gesichert als {backup}")
        except Exception as e:
            logging.error(f"Konnte korrupte Lern-Datei nicht sichern: {e}")

    def _save(self, force: bool = False):
        """Lerndaten atomar speichern: erst .tmp schreiben, dann os.replace().

        Schuetzt vor Datenverlust bei Stromausfall/Absturz mitten im Schreiben
        (SD-Karte des Pi): Die Zieldatei ist danach immer entweder die alte
        oder die vollstaendig neue Version -- niemals ein halbes JSON.

        Nicht erzwungene Aufrufe werden koalesziert: mehrfaches Speichern
        innerhalb einer Sekunde (z. B. mehrere Ereignisse im selben Zyklus)
        wird zusammengefasst. Wichtige Aufrufer (Zyklus-Abschluss) nutzen
        ``force=True`` und schreiben garantiert.
        """
        jetzt = time.monotonic()
        if not force and (jetzt - self._letzte_speicherung) < 1.0:
            return
        tmp_path = self.data_path + ".tmp"
        try:
            with open(tmp_path, 'w', encoding='utf-8') as f:
                json.dump(asdict(self.data), f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.data_path)
            self._letzte_speicherung = jetzt
        except Exception as e:
            logging.error(f"Fehler beim Speichern der Lern-Daten: {e}")
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass

    def _sichere_tages_akkumulatoren(self, *, erzwingen: bool = False) -> None:
        """RAM-Tagesakkumulatoren in die persistierten Felder spiegeln.

        Laeuft beim Tageswechsel (immer) und sonst alle
        ``TAGES_AKK_SPEICHER_INTERVALL_SEC`` Sekunden (monoton): Bei einem
        Neustart geht dann hoechstens das Integral der letzten fuenf
        Minuten verloren statt des ganzen Tages (Forecast-Kalibrierung
        und Tagesbilanz bleiben gueltig).
        """
        jetzt = time.monotonic()
        if (not erzwingen
                and jetzt - self._letzte_tages_speicherung
                < TAGES_AKK_SPEICHER_INTERVALL_SEC):
            return
        # Test-Fakes mit leerem Pfad: nichts zu speichern (wie _save()
        # wuerde der Sync sonst bei jedem Aufruf einen Fehler loggen).
        if not self.data_path:
            return
        self._letzte_tages_speicherung = jetzt
        if self._surplus_tag:
            self.data.tages_akkumulator_tag = self._surplus_tag
            self.data.tages_akk_pv_wh = round(float(self._day_pv_wh), 1)
            self.data.tages_akk_surplus_wh = round(
                float(self._day_surplus_wh), 1)
            self.data.tages_akk_haus_wh = round(float(self._day_haus_wh), 1)
            self.data.tages_akk_mess_secs = round(
                float(self._day_mess_secs), 1)
        self.data.kalibriert_datum = str(self._kalibriert_datum or "")
        self.data.pending_zu_frueh = [dict(p) for p in self._pending_zu_frueh]
        self._save()

    # ── Öffentliche API ────────────────────────────────────

    def get_learned_heating_rate(self, month: int, sensor: str = "unten") -> float:
        """
        Gibt die gelernte Heizrate für die aktuelle Jahreszeit zurück.
        Default: 3.0 (unten) / 2.0 (gesamt).

        Nr. 5: Fuer ``gesamt`` wird die getrennt gelernte Mitten-Rate
        (``avg_mitte``) genutzt, sobald genug Samples vorliegen; sonst
        Rueckfall auf ``avg * RATE_GESAMT_FAKTOR`` (Altverhalten).
        """
        season = _get_season(month)
        hr = self.data.heat_rates.get(season, {"avg": RATE_DEFAULT_UNTEN_C_H, "count": 0})
        # Robustifizierung/Migration: Fruehling/Herbst ohne eigene
        # Samples fallen auf den Altbestand "transition" zurueck, damit
        # die Saisontrennung keine gelernten Werte verwirft.
        if season in ("fruehling", "herbst") \
                and hr.get("count", 0) < self.data.config.heating_rate_min_samples:
            _alt = self.data.heat_rates.get("transition")
            if isinstance(_alt, dict) and _alt.get("count", 0) >= \
                    self.data.config.heating_rate_min_samples:
                hr = _alt
        if hr.get("count", 0) < self.data.config.heating_rate_min_samples:
            return RATE_DEFAULT_UNTEN_C_H if sensor == "unten" else RATE_DEFAULT_GESAMT_C_H
        if sensor != "unten":
            # Nr. 5: getrennt gelernte Mitten-Rate bevorzugen.
            count_m = int(hr.get("count_mitte", 0) or 0)
            avg_m = hr.get("avg_mitte")
            if count_m >= self.data.config.heating_rate_min_samples \
                    and isinstance(avg_m, (int, float)) and avg_m > 0:
                wert = float(avg_m)
                wert = max(wert, HEATING_RATE_MIN_C_H)
                rate_max = float(
                    getattr(self.data.config, "heating_rate_max_c_h", 0.0) or 0.0)
                if rate_max > 0:
                    wert = min(wert, rate_max)
                return round(wert, 2)
            factor = RATE_GESAMT_FAKTOR
        else:
            factor = 1.0
        wert = hr.get("avg", RATE_DEFAULT_UNTEN_C_H) * factor
        # Auch BEREITS PERSISTIERTE Werte begrenzen. Die Kappung beim Lernen
        # greift fuer den Altbestand erst mit der EWMA-Zeitkonstante
        # (alpha=0.10), also erst nach Wochen. Ohne diese Begrenzung blieb
        # im Betriebslog vom 02.10.2026 die alte Rate stehen:
        #   "noch 13.8K bei 14.2 C/h -> erreicht ca. 09:34 (in 58 min)"
        rate_max = float(
            getattr(self.data.config, "heating_rate_max_c_h", 0.0) or 0.0)
        if rate_max > 0:
            wert = min(wert, rate_max)
        # Untergrenze: eine gelernte Rate <= 0 (Altbestand/Null-Samples) wuerde
        # die Startrechnung kippen - konservativ auf HEATING_RATE_MIN_C_H heben.
        wert = max(wert, HEATING_RATE_MIN_C_H)
        return round(wert, 2)

    def _zapfqualitaet_ok(
            self, band: str, wochentag: Optional[int] = None,
            now: Optional[datetime] = None) -> bool:
        """True, wenn die gelernte Zapfzeit eines Bandes verlaesslich gilt.

        Kriterien (Config ``target_hour_learned_override_*``): genug
        plausible Zapfungen des Bandes (``"abend"`` 16-24 Uhr,
        ``"mittag"`` 11-17 Uhr) im passenden Tagtyp innerhalb des
        Zeitfensters und kleine Stunden-Streuung. Altbestand ohne
        ``plausibel``-Feld zaehlt nur mit (rueckwaertskompatibel),
        explizit unplausible Events nie. ``now`` ist nur fuer Tests/
        Simulation injizierbar; produktiv gilt die Systemzeit.
        """
        if band == "mittag":
            _von, _bis = 11, 17
        else:
            _von, _bis = 16, 24
        cfg = self.data.config
        try:
            min_n = int(getattr(
                cfg, "target_hour_learned_override_min_samples", 6) or 6)
            max_tage = int(getattr(
                cfg, "target_hour_learned_override_max_tage", 30) or 30)
            max_streuung = float(getattr(
                cfg, "target_hour_learned_override_max_streuung_h", 1.5) or 1.5)
        except (TypeError, ValueError):
            return False
        if min_n <= 0 or max_tage <= 0 or max_streuung <= 0:
            return False
        jetzt = to_naive(now) if now is not None else datetime.now()
        grenze = jetzt - timedelta(days=max_tage)
        wd = None
        if wochentag is not None:
            try:
                wd = int(wochentag)  # type: ignore[arg-type]
                if not 0 <= wd <= 6:
                    wd = None
            except (TypeError, ValueError):
                wd = None
        stunden: List[float] = []
        for e in self.data.usage_events or []:
            if not isinstance(e, dict) or not e.get("plausibel", True):
                continue
            ts = self._parse_ts(e.get("timestamp"))
            if ts is None or ts < grenze or not (_von <= ts.hour < _bis):
                continue
            if wd is not None and (ts.weekday() >= 5) != (wd >= 5):
                continue
            stunden.append(ts.hour + ts.minute / 60.0 + ts.second / 3600.0)
        if len(stunden) < min_n:
            return False
        mittel = sum(stunden) / len(stunden)
        streuung = (sum((s - mittel) ** 2 for s in stunden) / len(stunden)) ** 0.5
        return streuung <= max_streuung

    def _abend_zapfqualitaet_ok(
            self, wochentag: Optional[int] = None,
            now: Optional[datetime] = None) -> bool:
        """True, wenn die gelernte Abend-Zapfzeit als verlaesslich gilt
        (Band 16-24 Uhr; s. ``_zapfqualitaet_ok``)."""
        return self._zapfqualitaet_ok("abend", wochentag, now=now)

    def _mittag_zapfqualitaet_ok(
            self, wochentag: Optional[int] = None,
            now: Optional[datetime] = None) -> bool:
        """True, wenn die gelernte Mittags-Zapfzeit als verlaesslich gilt
        (Band 11-17 Uhr; Kriterien wie beim Abend)."""
        return self._zapfqualitaet_ok("mittag", wochentag, now=now)

    def get_learned_target_hour(self, wochentag: Optional[int] = None,
                                now: Optional[datetime] = None) -> Optional[float]:
        """Verlaesslich gelernte ABEND-Zapfzeit, sonst ``None``.

        Nr. 7: Mit ``wochentag`` wird der tagtyp-spezifische EWMA
        (werk/we) bevorzugt, sobald dafuer genug Samples vorliegen;
        sonst gilt der globale Wert.

        Rueckfall-/Qualitaetsregel (12.12.2026): Ein EWMA-Wert darf die
        feste Abend-Rueckfallzeit (Etappe Abend, 18:00) nur ueberschreiben,
        wenn ``_abend_zapfqualitaet_ok`` ausreichende, aktuelle und eng
        gestreute plausible Abend-Zapfungen bestaetigt. Liefert der
        Getter dafuer bisher pauschal 18.0, konnte der Aufrufer
        "gelernt" nicht von "Rueckfall" unterscheiden - und der neue
        Ziel-Vorlauf (``calculated_start.ziel_vorlauf_h``, 1 h vor der
        Zapfzeit) haette dann auch den Rueckfall falsch um 1 h frueher
        angesetzt. Der Getter liefert deshalb ``None``, solange keine
        verlaessliche Lernung vorliegt; die Regel faellt auf die
        konfigurierte Etappen-Zielzeit zurueck. ``now`` dient nur
        Tests/Simulation.
        """
        if wochentag is not None:
            try:
                wd = int(wochentag)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                wd = -1
            if 0 <= wd <= 6:
                if wd >= 5:
                    if self.data.target_hour_samples_we >= self.data.config.target_hour_min_samples:
                        if self._abend_zapfqualitaet_ok(wd, now=now):
                            return self.data.learned_target_hour_we
                        return None
                elif self.data.target_hour_samples_werk >= self.data.config.target_hour_min_samples:
                    if self._abend_zapfqualitaet_ok(wd, now=now):
                        return self.data.learned_target_hour_werk
                    return None
        if self.data.target_hour_samples < self.data.config.target_hour_min_samples:
            return None
        if not self._abend_zapfqualitaet_ok(wochentag, now=now):
            return None
        return self.data.learned_target_hour

    def get_learned_target_hour_zuverlaessig(
            self, wochentag: Optional[int] = None,
            now: Optional[datetime] = None) -> bool:
        """True, wenn ein verlaesslicher Lernwert vorliegt (s. Getter)."""
        return self.get_learned_target_hour(wochentag, now=now) is not None

    def get_learned_mittag_target_hour(
            self, wochentag: Optional[int] = None,
            now: Optional[datetime] = None) -> Optional[float]:
        """Verlaesslich gelernte MITTAGS-Zapfzeit, sonst ``None``.

        Symmetrisch zum Abend (12.12.2026): Der EWMA aus plausiblen
        Mittags-Zapfungen (Band 11-17 Uhr, tagtyp-getrennt) darf die
        feste Etappen-Zielzeit Mittag (12:00) nur ueberschreiben, wenn
        ``_mittag_zapfqualitaet_ok`` genug aktuelle, plausible und eng
        gestreute Ereignisse im passenden Tagtyp bestaetigt. Sonst
        ``None`` -> CalcStart-Mittag faellt auf die konfigurierte
        Etappen-Zielzeit zurueck (ohne Vorlauf-Abzug, wie der Abend).
        """
        if wochentag is not None:
            try:
                wd = int(wochentag)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                wd = -1
            if 0 <= wd <= 6:
                if wd >= 5:
                    if self.data.mittag_target_hour_samples_we >= self.data.config.target_hour_min_samples:
                        if self._mittag_zapfqualitaet_ok(wd, now=now):
                            return self.data.learned_mittag_target_hour_we
                        return None
                elif self.data.mittag_target_hour_samples_werk >= self.data.config.target_hour_min_samples:
                    if self._mittag_zapfqualitaet_ok(wd, now=now):
                        return self.data.learned_mittag_target_hour_werk
                    return None
        if self.data.mittag_target_hour_samples < self.data.config.target_hour_min_samples:
            return None
        if not self._mittag_zapfqualitaet_ok(wochentag, now=now):
            return None
        return self.data.learned_mittag_target_hour

    def get_learned_mittag_target_hour_zuverlaessig(
            self, wochentag: Optional[int] = None,
            now: Optional[datetime] = None) -> bool:
        """True, wenn eine verlaessliche Mittags-Lernung vorliegt."""
        return self.get_learned_mittag_target_hour(wochentag, now=now) is not None

    def get_learned_zapfmenge_l(self, peak: bool = False) -> float:
        """Gelernte Zapfungsmenge in Litern (0.0, wenn noch keine Daten).

        BUGFIX (22.10.2026): Aus dem Temperaturabfall des unteren
        Fuehlers und dem Speichervolumen geschaetzt. Daraus berechnet der
        CalcStart die Vorhaltung: damit "unten" nach der Zapfung warm
        bleibt und nicht ueber Nacht auskuehlt.

        ``peak=True`` liefert die groesste beobachtete Menge - fuer die
        Vorhaltung ist der schlimmste Fall relevant, nicht der Mittelwert.
        """
        if self.data.zapfmenge_samples < self.data.config.zapfmenge_min_samples:
            return 0.0
        if peak:
            return float(self.data.learned_zapfmenge_peak_l or 0.0)
        return float(self.data.learned_zapfmenge_l or 0.0)

    def get_learned_zapfmenge_je_wochentag(self, wochentag: int) -> float:
        """Gelernte Zapfungsmenge fuer einen Wochentag (0=Mo..6=So).

        BUGFIX (22.10.2026): Sonntag wird durch Baden mehr Warmwasser
        gebraucht als fuer eine Dusche unter der Woche. Die Live-Messung
        (09.-15.10.2026) zeigt: groesster steiler Temperaturabfall am
        unteren Fuehler - Sa 5,8 K, Fr 4,2 K, Do 3,2 K, Mi 2,7 K,
        Mo 2,1 K.

        Wird je Wochentag getrennt gelernt, damit die WP am Wochenende
        mehr vorheizt als unter der Woche - und umgekehrt montags nicht
        auf dem Sonntags-Niveau.

        Rueckfall auf den globalen Wert, solange fuer den Wochentag noch
        zu wenige Beobachtungen vorliegen (dann ist der globale Wert
        die bessere Naeherung als gar keiner).
        """
        try:
            wd = int(wochentag)
        except (TypeError, ValueError):
            return self.get_learned_zapfmenge_l()
        if not 0 <= wd <= 6:
            return self.get_learned_zapfmenge_l()
        key = str(wd)
        n = self.data.zapfmenge_samples_je_wochentag.get(key, 0)
        if n >= int(self.data.config.zapfmenge_min_samples_per_wochentag):
            return float(
                self.data.learned_zapfmenge_je_wochentag.get(key, 0.0) or 0.0
            )
        # Zu wenige Daten fuer diesen Wochentag: globaler Wert.
        return self.get_learned_zapfmenge_l()

    def get_learned_morning_target_hour(self, wochentag: Optional[int] = None) -> float:
        """Gelernte MORGEN-Zielzeit (Default 07:00 bei < config.target_hour_min_samples Samples).

        Mit ``wochentag`` wird der tagtyp-spezifische EWMA (werk/we)
        bevorzugt, sobald dafuer genug Samples vorliegen.
        """
        if wochentag is not None:
            try:
                wd = int(wochentag)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                wd = -1
            if 0 <= wd <= 6:
                _min = self.data.config.target_hour_min_samples
                if wd >= 5:
                    if self.data.morning_target_hour_samples_we >= _min:
                        return self.data.learned_morning_target_hour_we
                elif self.data.morning_target_hour_samples_werk >= _min:
                    return self.data.learned_morning_target_hour_werk
        if self.data.morning_target_hour_samples < self.data.config.target_hour_min_samples:
            return 7.0
        return self.data.learned_morning_target_hour

    def get_start_korrektur_min(self, wochentag: int, etappe: str = "Abend",
                                now: Optional[datetime] = None) -> float:
        """Aktuelle Start-Korrektur (Minuten) fuer den CalcStart - adaptiv (EWMA).

        Der Wert wird aus Ziel-Verfehlungen / "zu frueh"-Laeufen kontinuierlich
        gelernt (EWMA, siehe ``_vermerke_startkorrektur``) und ist bereits
        geklemmt. Getrennt nach Tagtyp (0=Mo..6=So; Mo-Fr = "werk", Sa/So =
        "we") UND Etappe (``etappe`` = "Mittag" / "Abend").

        Rueckgabe: Korrektur in Minuten (positiv = frueher, negativ = spaeter),
        0.0 wenn inaktiv oder keine Daten.
        """
        cfg = self.data.config
        if not getattr(cfg, "start_korrektur_aktiv", True):
            return 0.0
        # Reset nach Inaktivitaet/Saisonwechsel auch LESEND anwenden
        # (Nr. 8): Frueher lief der Check nur im Schreibpfad
        # (_vermerke_startkorrektur) - ein veralteter Wert aus der
        # Vorsaison blieb aktiv, bis ein CalcStart-Zyklus ohne
        # Nahe-Zapfung endete. Nur mit explizitem ``now`` (Produktivpfad
        # ueber pcl_pv); ohne Zeitangabe bleibt der Getter rein lesend
        # (Tests/Simulation mit historischer Zeit).
        if now is not None:
            _vorher = dict(self.data.start_korrektur or {})
            self._reset_startkorrektur_if_needed(now)
            if self.data.start_korrektur != _vorher:
                self._save(force=True)
        try:
            wd = int(wochentag)
        except (TypeError, ValueError):
            return 0.0
        tag = "we" if wd >= 5 else "werk"
        etappe = "Mittag" if str(etappe).strip().lower().startswith("mittag") else "Abend"
        eintrag = (self.data.start_korrektur or {}).get(tag, {})
        # Migration: alte Float-Form (eintrag ist float) -> beide Etappen.
        if not isinstance(eintrag, dict):
            try:
                wert = float(eintrag or 0.0)
            except (TypeError, ValueError):
                wert = 0.0
        else:
            try:
                wert = float(eintrag.get(etappe, 0.0) or 0.0)
            except (TypeError, ValueError):
                wert = 0.0
        max_min = float(getattr(cfg, "start_korrektur_max_min", 45.0))
        wert = max(-max_min, min(max_min, wert))
        # Age-Decay (Nr. 8): Der EWMA zerfaellt mit der Zeit gegen 0,
        # Halbwertszeit 30 Tage seit dem letzten CalcStart-Zyklus.
        # Ohne ihn blieben selten gelesene Werte (z. B. Wochenende-
        # Abend) ueber Monate stehen, obwohl die Randbedingungen
        # (Saison, Verhalten) sich laengst geaendert haben.
        if now is not None and wert:
            _letzter = self._parse_ts(
                str(getattr(self.data, "start_korrektur_last", "") or ""))
            if _letzter is not None:
                _tage = max(
                    0.0,
                    (to_naive(now) - _letzter).total_seconds() / 86400.0)
                wert *= 0.5 ** (_tage / 30.0)
                if abs(wert) < 0.5:
                    wert = 0.0
        # Blinde Zeiten rueckwaerts lernen (12.12.2026): Unter-
        # versorgungen bei laufendem Kompressor (11-19 Uhr) oder in
        # der Sperre (19-22 Uhr) erzeugen einen begrenzten Zusatz-
        # Vorlauf NUR fuer die betroffene Etappe. Gedeckelt auf
        # comfort_blind_max_min (30) und auf start_korrektur_max_min.
        try:
            _blind = self.get_komfort_blind_bonus_min(etappe)
        except Exception:  # noqa: BLE001 - Bonus darf Getter nie brechen
            _blind = 0.0
        if _blind > 0:
            wert += _blind
            wert = max(-max_min, min(max_min, wert))
        return round(wert, 1)

    @classmethod
    def _parse_ts(cls, wert) -> Optional[datetime]:
        """ISO-Zeitstempel robust parsen und auf naiv normalisieren.

        Die Lern-Datei enthaelt historisch GEMISCHTE Formate: aeltere Eintraege
        wurden mit Offset geschrieben ('2026-08-27T17:18:44+02:00'), neuere ohne.
        Ein direkter Vergleich warf
        'TypeError: can't compare offset-naive and offset-aware datetimes' und
        liess die Learning-Info in /status ins Leere laufen (Incident 15.09.:
        'Learning-Engine-Info nicht verfuegbar: can't compare ...').
        Unlesbare Werte ergeben None statt einer Exception.
        """
        if not isinstance(wert, str):
            return None
        try:
            return to_naive(datetime.fromisoformat(wert))
        except (ValueError, TypeError):
            return None

    def get_learned_morning_window(
        self,
        vorlauf_h: float = 1.0,
        nachlauf_h: float = 0.75,
        now: Optional[datetime] = None,
        tage: int = 14,
        min_samples: int = 4,
        wochentag: Optional[int] = None,
    ) -> Optional[tuple]:
        """Gelerntes MORGEN-Zapffenster (05-12 Uhr) analog zum Abendfenster.

        Grundlage fuer die dynamische Frueh-Garantie der MindestTemp-Regel.
        Returns: (frueheste_h, spaeteste_h) inkl. Puffer, oder None bei
        weniger als min_samples Zapfungen im Zeitraum.
        """
        if now is None:
            now = datetime.now()
        grenze = to_naive(now - timedelta(days=tage))
        stunden = []
        stunden_tagtyp = []
        _wd = None
        if wochentag is not None:
            try:
                _wd = int(wochentag)  # type: ignore[arg-type]
                if not 0 <= _wd <= 6:
                    _wd = None
            except (TypeError, ValueError):
                _wd = None
        for e in self.data.usage_events:
            # Nur plausible Zapfungen: Sonst verschieben Sensorrauschen und das
            # langsame Abkuehlen des Speichers das gelernte Fenster (Befund
            # 18.10.2026: 26 von 27 Ereignissen waren Kleinabfaelle < 1 K).
            if not e.get("plausibel", True):
                continue
            ts = self._parse_ts(e.get("timestamp"))
            if ts is None:
                continue
            if ts < grenze or not (5 <= ts.hour < 12):
                continue
            stunden.append(ts.hour + ts.minute / 60.0)
            # Tagtyp-Filterung: Werktag/Wochenende getrennt (wie Zielzeit).
            if _wd is not None and (ts.weekday() >= 5) == (_wd >= 5):
                stunden_tagtyp.append(ts.hour + ts.minute / 60.0)
        if _wd is not None and len(stunden_tagtyp) >= min_samples:
            stunden = stunden_tagtyp
        if len(stunden) < min_samples:
            return None
        # Nr. 7: Perzentile statt min/max - ein einzelnes fruehes/spaetes
        # Ereignis darf das Fenster nicht sofort ausweiten.
        stunden_sorted = sorted(stunden)
        if len(stunden_sorted) >= 6:
            frueh = _perzentil(stunden_sorted, ZAPF_FENSTER_PERZENTIL_UNTER)
            spaet = _perzentil(stunden_sorted, ZAPF_FENSTER_PERZENTIL_OBER)
        else:
            frueh, spaet = stunden_sorted[0], stunden_sorted[-1]
        frueheste = max(frueh - vorlauf_h, 4.5)
        spaeteste = min(spaet + nachlauf_h, 11.5)
        return round(frueheste, 2), round(spaeteste, 2)

    def get_learned_evening_window(
            self,
            vorlauf_h: float = 1.5,
            nachlauf_h: float = 0.75,
            now: Optional[datetime] = None,
            tage: int = 14,
            min_samples: int = 4,
            wochentag: Optional[int] = None,
        ) -> Optional[tuple]:
            """Gelerntes Abend-Zapffenster aus den letzten `tage` Tagen.

            Aus ALLEN erkannten Zapfungen (16-24 Uhr) wird frueheste und spaeteste
            Zapfzeit bestimmt und mit Vor-/Nachlauf gepuffert. Die MindestTemp-Regel
            kann ihr Zeitfenster daraus dynamisch ableiten ("Zeiten anpassen"),
            statt starr auf die konfigurierten Stunden zu warten.

            Returns:
                (frueheste_uhrzeit_h, spaeteste_uhrzeit_h) oder None, wenn weniger
                als min_samples Zapfungen im Betrachtungszeitraum liegen.
            """
            if now is None:
                now = datetime.now()
            grenze = to_naive(now - timedelta(days=tage))
            stunden = []
            stunden_tagtyp = []
            _wd = None
            if wochentag is not None:
                try:
                    _wd = int(wochentag)  # type: ignore[arg-type]
                    if not 0 <= _wd <= 6:
                        _wd = None
                except (TypeError, ValueError):
                    _wd = None
            for e in self.data.usage_events:
                # Nur plausible Zapfungen (Befund 18.10.2026): Sensorrauschen
                # und langsames Abkuehlen wuerden das Fenster verbreitern.
                if not e.get("plausibel", True):
                    continue
                ts = self._parse_ts(e.get("timestamp"))
                if ts is None:
                    continue
                if ts < grenze or not (16 <= ts.hour < 24):
                    continue
                stunden.append(ts.hour + ts.minute / 60.0)
                if _wd is not None and (ts.weekday() >= 5) == (_wd >= 5):
                    stunden_tagtyp.append(ts.hour + ts.minute / 60.0)
            if _wd is not None and len(stunden_tagtyp) >= min_samples:
                stunden = stunden_tagtyp
            if len(stunden) < min_samples:
                return None
            # Nr. 7: Perzentile statt min/max (s. Morgenfenster).
            stunden_sorted = sorted(stunden)
            if len(stunden_sorted) >= 6:
                frueh = _perzentil(stunden_sorted, ZAPF_FENSTER_PERZENTIL_UNTER)
                spaet = _perzentil(stunden_sorted, ZAPF_FENSTER_PERZENTIL_OBER)
            else:
                frueh, spaet = stunden_sorted[0], stunden_sorted[-1]
            frueheste = max(frueh - vorlauf_h, 16.0)
            spaeteste = min(spaet + nachlauf_h, 23.75)
            return round(frueheste, 2), round(spaeteste, 2)

    @staticmethod
    def _komfort_fenster(hour: int) -> Optional["tuple[str, str]"]:
        """(etappe, art) fuer blinde Zeiten, sonst None.

        Mittag 11-14 / Nachmittag 14-17 -> ("Mittag", "laufend");
        Abend 17-19 -> ("Abend", "laufend"); Duschen 19-22 (Sperre)
        -> ("Abend", "sperre"). Morgen/Nacht: keine blinde Episode
        (die klassische Tageszaehlung deckt den Morgen ab, die Nacht
        ist bewusst unbeheizt).
        """
        if 11 <= hour < 17:
            return ("Mittag", "laufend")
        if 17 <= hour < 19:
            return ("Abend", "laufend")
        if 19 <= hour < 22:
            return ("Abend", "sperre")
        return None

    def _detect_blinde_episode(self, now, t_oben, fenster_art, grenz_c, temp_dict, volumen_l, schwelle_l):
        """Zaehlt EINE zusammenhaengende blinde Episode (Cooldown-Trennung)."""
        etappe, art = fenster_art
        cooldown_s = max(0, int(getattr(self.data.config, "comfort_cooldown_min", 30))) * 60
        if self._blind_letzte_ts is not None:
            try:
                delta = (to_naive(now) - self._blind_letzte_ts).total_seconds()
            except (TypeError, ValueError):
                delta = cooldown_s + 1
            if delta < cooldown_s:
                return
        detail = (
            f"nutzbar {volumen_l:.0f}l < {schwelle_l:.0f}l (oben {t_oben}C)"
            if volumen_l is not None and schwelle_l is not None
            else f"t_oben {t_oben:.1f}C"
        )
        ts_iso = now.isoformat(timespec="seconds")
        self.data.komfort_blind_episoden.append({
            "ts": ts_iso,
            "fenster": etappe,
            "art": art,
            "oben_c": float(t_oben) if t_oben is not None else None,
            "volumen_l": float(volumen_l) if volumen_l is not None else None,
            "detail": detail,
        })
        max_e = int(getattr(self.data.config, "comfort_max_entries", 200) or 200)
        if len(self.data.komfort_blind_episoden) > max_e:
            self.data.komfort_blind_episoden = self.data.komfort_blind_episoden[-max_e:]
        self.data.komfort_blind_letzte_episode = ts_iso
        self._blind_letzte_ts = to_naive(now)
        self._save(force=True)
        logging.warning(
            "KOMFORT-BLIND (%s/%s): %s um %s",
            etappe, art, detail, ts_iso,
        )

    def get_komfort_blind_bonus_min(self, etappe: str, tage: int = 7) -> float:
        """Begrenzter Zusatz-Vorlauf (Minuten) aus blinden Episoden.

        Pro Episode im Fenster: +bonus_min, gedeckelt auf
        comfort_blind_max_min. Erst ab comfort_blind_schwellwert
        Episoden im Zeitraum (7 Tage) wirksam. Nur positiv (frueher) -
        nie negativ, nie mehr als der Deckel der Start-Korrektur.
        """
        cfg = self.data.config
        if not bool(getattr(cfg, "comfort_blind_aktiv", True)):
            return 0.0
        schwellwert = int(getattr(cfg, "comfort_blind_schwellwert", 3) or 3)
        bonus = float(getattr(cfg, "comfort_blind_bonus_min", 15.0) or 0.0)
        maxi = float(getattr(cfg, "comfort_blind_max_min", 30.0) or 0.0)
        if bonus <= 0 or maxi <= 0:
            return 0.0
        grenze = to_naive(datetime.now() - timedelta(days=tage))
        anzahl = 0
        for e in getattr(self.data, "komfort_blind_episoden", []) or []:
            if not isinstance(e, dict):
                continue
            if str(e.get("fenster", "")).lower() != str(etappe).lower():
                continue
            ts = self._parse_ts(e.get("ts"))
            if ts is not None and ts >= grenze:
                anzahl += 1
        if anzahl < schwellwert:
            return 0.0
        return min(maxi, anzahl * bonus)

    def _detect_komfort_verletzung(self, now, t_oben, nachtsperre_aktiv, grenz_c=KOMFORT_GRENZ_DEFAULT_C, max_pro_tag=3, temp_dict=None, kompressor_ein=False):
        """Prueft ob nutzbares Warmwasser unter die Komfort-Grenze gefallen ist
        und zaehlt die Verletzung (ausserhalb Nachtsperre, max. max_pro_tag).

        P1b (Befund 11.12.2026): Geprueft wurde frueher nur `oben`.
        Bei geschichtetem Speicher (oben 42,9 C, mitte 17,1 C,
        unten 16,6 C am 04.12. um 19:00 Uhr) war `oben` warm, nutzbar
        aber fast nichts. Jetzt zaehlt das nutzbare Volumen
        (>= grenz_c, Boiler-Modell) - mit Rueckfall aufs alte
        `oben`-Verhalten, wenn keine Fühler vorliegen. Sind
        Fühler da, aber das Volumen nicht berechenbar, gilt die
        alte Logik (oben < grenz_c) als Verletzung.

        Entprellung: Eine anhaltende Kuehlphase ist EIN Ereignis. Ohne die
        Sperre zaehlte der 10-s-Takt dieselbe Verletzung dreimal in Folge
        (Nutzer-Log 28.09.2026, 18:43:18/28/37) - dreifache Warnung UND
        dreifache Verzerrung der Statistik (`verletzungen_7d` in api.py).

        Blinde Zeiten (12.12.2026): Die klassische Tageszaehlung bleibt
        unveraendert (Kompressor aus + ausserhalb Sperre). ZUSAETZLICH
        werden Episoden in den blinden Fenstern gezaehlt
        (``_detect_blinde_episode``): 11-19 Uhr bei laufendem
        Kompressor und 19-22 Uhr in der Sperre - getrennt gespeichert,
        eigener Bonus in ``get_start_korrektur_min``.
        """
        try:
            _stunde = int(now.hour)
        except (AttributeError, TypeError, ValueError):
            _stunde = -1
        _fenster = self._komfort_fenster(_stunde) if _stunde >= 0 else None
        # Blind nur, wenn die Situation wirklich blind ist:
        #  * laufend: Kompressor laeuft 11-19 Uhr AUSSERHALB der
        #    Sperre (in der Sperre waere laufend = Notfall/Legionelle)
        #  * sperre: Kompressor aus IN der Sperre 19-22 Uhr (echte
        #    Config-Sperre, nicht nur die Uhrzeit - mit Sperre ab
        #    20 Uhr ist 19:30 normale Tageszaehlung, s. Tests).
        _blind_zulaessig = bool(
            getattr(self.data.config, "comfort_blind_aktiv", True)
            and _fenster is not None
            and (
                (kompressor_ein and _fenster[1] == "laufend"
                 and not nachtsperre_aktiv)
                or (not kompressor_ein and nachtsperre_aktiv
                    and _fenster[1] == "sperre")
            )
        )
        # Klassische Tageszaehlung: weiterhin nur ausserhalb der Sperre
        # und (ueber den Aufrufer in update) bei ausgeschaltetem
        # Kompressor. Direkte Test-Aufrufe ohne kompressor_ein=False
        # bleiben wie bisher kompatibel (Default False).
        if nachtsperre_aktiv and not _blind_zulaessig:
            return
        if nachtsperre_aktiv and kompressor_ein:
            # Mit Kompressor in der Sperre (Legionellen/Notfall) keine
            # Tageszaehlung - und kein Blind-Signal (kein normales
            # Duschen-Szenario).
            return
        _volumen = None
        if isinstance(temp_dict, dict):
            try:
                from boiler_modell import schaetze_warmwasser

                _v, _anteil = schaetze_warmwasser(
                    {
                        "unten": temp_dict.get("unten"),
                        "mittig": temp_dict.get("mittig"),
                        "oben": temp_dict.get("oben"),
                    },
                    volumen_l=float(
                        getattr(self.data.config, "speicher_volumen_l", 300.0) or 300.0
                    ),
                    nutztemp_c=float(grenz_c),
                )
                _volumen = float(_v)
            except Exception:
                _volumen = None
        # Schwelle: 15 % des Speichervolumens (300 l -> 45 l).
        # Der Live-Fall 04.12. liefert exakt 30,0 l nutzbar bei
        # oben 42,9 C - praktisch leer. Ein fast voller Speicher
        # (40/41/38 C -> 195 l) waere dagegen keine Verletzung.
        _schwelle_l = 0.15 * float(
            getattr(self.data.config, "speicher_volumen_l", 300.0) or 300.0
        )
        _verletzung = False
        _detail = ""
        if _volumen is not None:
            if _volumen < _schwelle_l:
                _verletzung = True
                _detail = f"nutzbar {_volumen:.0f}l < {_schwelle_l:.0f}l (oben {t_oben}C)"
        else:
            if t_oben is not None and t_oben < grenz_c:
                _verletzung = True
                _detail = f"t_oben {t_oben:.1f}C"
        if not _verletzung:
            return
        # Blinde Episode (getrennt): laufender Kompressor 11-19 Uhr
        # oder Sperre 19-22 Uhr (Kompressor aus). Die klassische
        # Tageszaehlung unten laeuft fuer diese Faelle NICHT.
        if _blind_zulaessig and _fenster is not None:
            self._detect_blinde_episode(
                now, t_oben, _fenster, grenz_c, temp_dict,
                _volumen, _schwelle_l if _volumen is not None else None,
            )
            return
        if nachtsperre_aktiv:
            return
        if kompressor_ein:
            # Laufender Kompressor ausserhalb der blinden Fenster
            # (z. B. Morgen): keine Tageszaehlung (bisheriges
            # Verhalten via update()).
            return
        heute_mitternacht = to_naive(
            now.replace(hour=0, minute=0, second=0, microsecond=0))
        heute_count = sum(
            1 for v in self.data.komfort_verletzungen
            if (ts := self._parse_ts(v)) is not None and ts >= heute_mitternacht
        )
        if heute_count >= self.data.config.comfort_max_pro_tag:
            return
        # Innerhalb des Cooldowns schon erfasst? Dann zaehlt und meldet
        # diese Kuehlphase nicht erneut.
        cooldown_s = max(0, int(self.data.config.comfort_cooldown_min)) * 60
        if cooldown_s and self.data.komfort_verletzungen:
            vor_ts = self._parse_ts(self.data.komfort_verletzungen[-1])
            if vor_ts is not None:
                try:
                    if 0 <= (to_naive(now) - vor_ts).total_seconds() < cooldown_s:
                        return
                except (TypeError, ValueError):
                    pass
        ts = now.isoformat(timespec="seconds")
        self.data.komfort_verletzungen.append(ts)
        # Auf letzte config.comfort_max_entries Eintraege begrenzen
        if len(self.data.komfort_verletzungen) > self.data.config.comfort_max_entries:
            self.data.komfort_verletzungen = self.data.komfort_verletzungen[-self.data.config.comfort_max_entries:]
        self._save()
        logging.warning(f"KOMFORT-VERLETZUNG: {_detail} um {ts}")

    def get_komfort_verletzung_rate(self, tage=7) -> int:
        """Gibt Anzahl Komfort-Verletzungen der letzten tage zurueck."""
        if not self.data.komfort_verletzungen:
            return 0
        # Datumsvergleich statt String-Vergleich: die Eintraege koennen
        # historisch mit/ohne Zeitzonen-Offset vorliegen (s. _parse_ts).
        grenze = to_naive(datetime.now() - timedelta(days=tage))
        return sum(
            1 for v in self.data.komfort_verletzungen
            if (ts := self._parse_ts(v)) is not None and ts >= grenze
        )

    def get_komfort_bonus_vorlauf(self, schwellwert=None, tage=7) -> float:
        """Gibt zusaetzlichen Vorlauf fuer das Morgenfenster,
        wenn in den letzten tage mehr als schwellwert Verletzungen auftraten.

        Konsistenz: Ohne explizite Argumente gelten die Config-Werte
        ``comfort_bonus_schwellwert`` und ``comfort_bonus_vorlauf_h``
        (frueher hart 2 / 0.5 h, Aenderungen in der Config wirkungslos).
        """
        cfg = self.data.config
        if schwellwert is None:
            schwellwert = int(getattr(cfg, "comfort_bonus_schwellwert", 2) or 2)
        rate = self.get_komfort_verletzung_rate(tage=tage)
        if rate > schwellwert:
            return float(getattr(cfg, "comfort_bonus_vorlauf_h", 0.5) or 0.0)
        return 0.0

    def _forecast_ratio_grenzen(self):
        """Einheitliche Klemmgrenzen aus der Config (Fallback: Konstanten)."""
        cfg = self.data.config
        lo = float(getattr(cfg, "forecast_ratio_min", FORECAST_RATIO_MIN)
                   or FORECAST_RATIO_MIN)
        hi = float(getattr(cfg, "forecast_ratio_max", FORECAST_RATIO_MAX)
                   or FORECAST_RATIO_MAX)
        if hi < lo:
            lo, hi = hi, lo
        return lo, hi

    def get_forecast_ratio(self) -> float:
        """Kalibrierte Prognose (tatsaechlicher Netzeinschuss/Prognose).

        Neutral 1.0 bis mindestens 3 Tageswerte vorliegen.
        Konsistenz: Klemmung auf die Config-Grenzen
        (``forecast_ratio_min/max``, Default 0.3-2.0) - dieselben Werte
        wie in der Kalibrierung. Frueher klemmte der Getter auf 0.3-3.0.
        """
        if self.data.forecast_ratio_samples < 3:
            return 1.0
        lo, hi = self._forecast_ratio_grenzen()
        return min(hi, max(lo, self.data.forecast_ratio))

    def get_lernstand_drift(self) -> Dict:
        """Fruehwarnung: unplausible Werte / Drift im Lernstand.

        Rein additive Diagnose (keine Verhaltensänderung): meldet gelernte
        Werte ausserhalb plausibler Bnder, damit eine Fehlkalibrierung früh
        auffaellt - statt erst ueber die Regelwirkung.
        """
        warnungen: List[str] = []
        details: Dict[str, Any] = {}
        if self.data.forecast_ratio_samples >= 3:
            details["forecast_ratio"] = round(
                float(self.data.forecast_ratio), 3)
            details["forecast_ratio_samples"] = int(
                self.data.forecast_ratio_samples or 0)
            r = self.data.forecast_ratio
            _lo, _hi = self._forecast_ratio_grenzen()
            if r < _lo or r > _hi:
                warnungen.append(
                    f"forecast_ratio {r:.2f} ausserhalb "
                    f"[{_lo}, {_hi}]"
                )
        min_samples = self.data.config.heating_rate_min_samples
        _rate_max = float(getattr(
            self.data.config, "heating_rate_max_c_h", 0.0) or 0.0)
        raten_details: Dict[str, Any] = {}
        for season, hr in self.data.heat_rates.items():
            try:
                avg = float(hr.get("avg", 0.0) or 0.0)
                count = int(hr.get("count", 0) or 0)
                avg_m = hr.get("avg_mitte")
                count_m = int(hr.get("count_mitte", 0) or 0)
            except (TypeError, ValueError, AttributeError):
                continue
            raten_details[season] = {
                "avg": round(avg, 2), "count": count,
                "avg_mitte": (round(float(avg_m), 2)
                              if isinstance(avg_m, (int, float))
                              and not isinstance(avg_m, bool) else None),
                "count_mitte": count_m,
            }
            # Trend (letzte N vs. vorherige N zaehlfaehige Zyklen + Basis):
            # macht eine Verschlechterung/Verbesserung sichtbar, die der
            # EWMA allein verschleiert (er folgt der Drift ja gerade hinterher).
            try:
                _trend = self._heizrate_trend_fuer(season)
            except Exception:
                _trend = None
            if _trend is not None:
                raten_details[season]["trend"] = _trend
                _warn_saison = (getattr(self.data, "heizrate_warnstatus", {})
                                or {}).get(season)
                if isinstance(_warn_saison, dict) and _warn_saison.get("aktiv"):
                    warnungen.append(
                        f"Heizrate {season} verschlechtert: "
                        f"letzte {_trend['n_aktuell']} Zyklen "
                        f"{_trend['mittel_aktuell']:.2f} C/h vs. "
                        f"Referenz {_trend['referenz']:.2f} C/h "
                        f"({_trend['aenderung_prozent']:+.0f} %) - "
                        f"Filter/Verdampfer pruefen?"
                    )
            if count >= min_samples and avg <= 0:
                warnungen.append(
                    f"Heizrate {season} <= 0 trotz {count} Samples"
                )
            elif count >= min_samples and _rate_max > 0 and avg > _rate_max:
                warnungen.append(
                    f"Heizrate {season} {avg:.2f} C/h ueber physikalischer "
                    f"Obergrenze {_rate_max:.1f} C/h (Fehlkalibrierung?)"
                )
            if count_m >= min_samples and isinstance(avg_m, (int, float)) \
                    and not isinstance(avg_m, bool):
                if float(avg_m) <= 0:
                    warnungen.append(
                        f"Heizrate mitte {season} <= 0 trotz {count_m} Samples"
                    )
                elif _rate_max > 0 and float(avg_m) > _rate_max:
                    warnungen.append(
                        f"Heizrate mitte {season} {float(avg_m):.2f} C/h "
                        f"ueber Obergrenze {_rate_max:.1f} C/h"
                    )
        details["heat_rates"] = raten_details
        # ── Alter gelernter Werte ──
        _jetzt = datetime.now()

        def _alter_tage(iso_wert):
            ts = self._parse_ts(str(iso_wert or ""))
            if ts is None:
                return None
            try:
                return round(max(0.0, (_jetzt - ts).total_seconds() / 86400.0), 1)
            except TypeError:
                return None

        _letzte_zapfung = None
        for _ev in reversed(self.data.usage_events or []):
            _letzte_zapfung = _alter_tage(_ev.get("timestamp"))
            if _letzte_zapfung is not None:
                break
        details["alter_letzte_zapfung_tage"] = _letzte_zapfung
        if _letzte_zapfung is not None and _letzte_zapfung > 30:
            warnungen.append(
                f"Keine plausible Zapfung seit {_letzte_zapfung:.0f} Tagen "
                f"- Zielzeit/Fenster koennten veraltet sein")
        _letzter_zyklus = None
        for _zy in reversed(self.data.cycles or []):
            if isinstance(_zy, dict):
                _letzter_zyklus = _alter_tage(_zy.get("end_time"))
                if _letzter_zyklus is not None:
                    break
        details["alter_letzter_zyklus_tage"] = _letzter_zyklus
        if _letzter_zyklus is not None and _letzter_zyklus > 30:
            warnungen.append(
                f"Kein Heizzyklus seit {_letzter_zyklus:.0f} Tagen "
                f"- Heizraten koennten veraltet sein")
        _letzte_bilanz = None
        for _e in reversed(self.data.tages_haushalt or []):
            if isinstance(_e, dict):
                _letzte_bilanz = _alter_tage(_e.get("ts"))
                if _letzte_bilanz is not None:
                    break
        details["alter_letzte_tagesbilanz_tage"] = _letzte_bilanz
        details["stundenprofil_tage"] = len({
            str(k)[:10] for k in (self.data.surplus_by_hour or {})
        })
        details["alter_start_korrektur_tage"] = _alter_tage(
            getattr(self.data, "start_korrektur_last", ""))
        # ── Speichermodell-Faktor + Residuen ──
        _faktor = float(getattr(self.data, "speicher_leistung_faktor", 1.0) or 1.0)
        _faktor_n = int(getattr(self.data, "speicher_leistung_samples", 0) or 0)
        details["speicher_leistung_faktor"] = round(_faktor, 3)
        details["speicher_leistung_samples"] = _faktor_n
        if _faktor_n >= 3 and (_faktor <= 0.51 or _faktor >= 1.79):
            warnungen.append(
                f"Speichermodell-Faktor {_faktor:.2f} an der Klemmgrenze "
                f"(Modell passt nicht zum Speicher?)"
            )
        try:
            _saison_jetzt = _get_season(_jetzt.month)
            hr_jetzt = self.data.heat_rates.get(_saison_jetzt) or {}
            _gelernt = float(hr_jetzt.get("avg", 0.0) or 0.0)
            # Prio 2: Nur ZAEHLFAEHIGE Zyklen (Sensoren da, lang genug,
            # Anstieg, keine Zapfung waehrend des Laufs) in die Residuen
            # aufnehmen. Altbestand ohne "zaehlfaehig"-Feld gilt als nicht
            # zaehlfaehig; gibt es (noch) keine markierten Zyklen, faellt
            # die Diagnose auf alle Zyklen zurueck (bisheriges Verhalten),
            # damit frische Installationen nicht leer laufen.
            _alle = [z for z in (self.data.cycles or []) if isinstance(z, dict)]
            _zaehl = [z for z in _alle if z.get("zaehlfaehig")]
            _pool = _zaehl if _zaehl else _alle
            details["zyklus_zaehlfaehig_anzahl"] = len(_zaehl)
            _residuen = []
            for _zy in _pool[-10:]:
                if _zy.get("season") not in (None, _saison_jetzt):
                    continue
                try:
                    _r = float(_zy.get("rate_unten_c_h") or 0.0)
                except (TypeError, ValueError):
                    continue
                if _r > 0:
                    _residuen.append(_r)
            details["zyklus_raten_letzte10"] = [round(x, 2) for x in _residuen]
            if _gelernt > 0 and _residuen:
                _mittel = sum(_residuen) / len(_residuen)
                details["zyklus_rate_mittel_letzte10"] = round(_mittel, 2)
                details["gelernte_rate_aktuell"] = round(_gelernt, 2)
                if _mittel > 0 and abs(_mittel - _gelernt) / _gelernt > 0.30:
                    warnungen.append(
                        f"Letzte Zyklen mitteln {_mittel:.2f} C/h, gelernt "
                        f"{_gelernt:.2f} C/h (Abweichung >30 %) "
                        f"- Rate/Messung auseinanderdriftend?"
                    )
        except Exception:
            pass
        return {"warnungen": warnungen, "anzahl": len(warnungen),
                "details": details}

    # ── Heizraten-Trend / Verlauf / Fruehwarnung (12/2026) ─────
    # Teil 1: zaehlfaehige Raten + Trend je Saison (Snapshot/Warnung: Teil 2).

    def _zaehlfaehige_raten(self, season: Optional[str] = None) -> List[float]:
        """Raten (C/h, unten) der zaehlfaehigen Zyklen - chronologisch.

        Nur Zyklen mit ``zaehlfaehig=True`` (Sensoren ok, >=30 min, Anstieg,
        keine plausible Zapfung waehrend des Laufs - gesetzt in
        ``_finalize_cycle``). Altbestand ohne das Feld zaehlt NICHT (er
        mischt Kurzlauf-Kunstwerte wie 0,03/16,53 C/h ein); ohne ein
        einziges markiertes Feld kein Trend (lieber keine Aussage).
        """
        alle = [z for z in (self.data.cycles or []) if isinstance(z, dict)]
        markiert = [z for z in alle if z.get("zaehlfaehig")]
        if not markiert:
            return []
        raten: List[float] = []
        for z in markiert:
            if season is not None and z.get("season") not in (None, season):
                continue
            try:
                r = float(z.get("rate_unten_c_h") or 0.0)
            except (TypeError, ValueError):
                continue
            if r > 0:
                raten.append(r)
        return raten

    def _heizrate_trend_fuer(self, season: str) -> Optional[Dict[str, Any]]:
        """Trend je Saison: letzte N vs. Referenz (vorherige N oder Basis).

        Rueckgabe None, solange zu wenige zaehlfaehige Zyklen vorliegen
        (keine Fehlalarm-Aussage aus 2 Zyklen). Felder: mittel_aktuell,
        mittel_vorher (letzte N davor), referenz (vorherige N, sonst
        persistierte Basis), basis, aenderung_prozent (negativ = schlechter),
        pfeil ('^'/'v'/'='), n_aktuell/n_vorher, warn_aktiv.
        """
        cfg = self.data.config
        if not getattr(cfg, "heizrate_trend_aktiv", True):
            return None
        try:
            fenster_n = int(getattr(cfg, "heizrate_trend_fenster_n", 10) or 10)
            min_n = int(getattr(cfg, "heizrate_trend_min_n", 5) or 5)
        except (TypeError, ValueError):
            fenster_n, min_n = 10, 5
        fenster_n = max(1, fenster_n)
        min_n = max(1, min_n)
        raten = self._zaehlfaehige_raten(season)
        if len(raten) < min_n:
            return None
        aktuell = raten[-fenster_n:]
        vorher = raten[-2 * fenster_n:-fenster_n] if len(raten) > fenster_n else []
        mittel_aktuell = sum(aktuell) / len(aktuell)
        mittel_vorher = (sum(vorher) / len(vorher)) if vorher else None
        basis_raw = ((getattr(self.data, "heizraten_baseline", {}) or {})
                     .get(season))
        basis: Optional[float] = None
        if isinstance(basis_raw, dict):
            try:
                b = float(basis_raw.get("mittel") or 0.0)
                basis = b if b > 0 else None
            except (TypeError, ValueError):
                basis = None
        referenz = mittel_vorher if mittel_vorher else basis
        if not referenz or referenz <= 0:
            return None
        aenderung = (mittel_aktuell - referenz) / referenz * 100.0
        if aenderung > 5.0:
            pfeil = "^"
        elif aenderung < -5.0:
            pfeil = "v"
        else:
            pfeil = "="
        warn = (getattr(self.data, "heizrate_warnstatus", {}) or {}).get(season)
        return {
            "mittel_aktuell": round(mittel_aktuell, 2),
            "mittel_vorher": (round(mittel_vorher, 2)
                              if mittel_vorher is not None else None),
            "n_aktuell": len(aktuell),
            "n_vorher": len(vorher),
            "referenz": round(referenz, 2),
            "referenz_art": "vorherige" if mittel_vorher else "basis",
            "basis": round(basis, 2) if basis else None,
            "aenderung_prozent": round(aenderung, 1),
            "pfeil": pfeil,
            "warn_aktiv": bool(isinstance(warn, dict) and warn.get("aktiv")),
        }

    def get_heizraten_trend(self) -> Dict[str, Any]:
        """Trend + Verlauf + Warnstatus je Saison - fuer API/UI.

        Pendant zu ``get_lernstand_drift``: der Drift-Detailblock traegt den
        Trend je Saison; hier kompakt als Top-Level fuer die WebApp-Karte.
        """
        jahreszeiten = ("winter", "fruehling", "summer", "herbst")
        out: Dict[str, Any] = {}
        for saison in jahreszeiten:
            try:
                trend = self._heizrate_trend_fuer(saison)
            except Exception:
                trend = None
            if trend is not None:
                out[saison] = trend
        snaps = getattr(self.data, "heizraten_snapshots", None) or []
        return {
            "je_saison": out,
            # (Basis/Snapshot/Warnung: siehe Teil-2-Methoden unten.)
            "snapshots_anzahl": len(snaps),
            "letzter_snapshot": snaps[-1] if snaps else None,
            "warnungen_aktiv": {
                s: w for s, w in
                (getattr(self.data, "heizrate_warnstatus", {}) or {}).items()
                if isinstance(w, dict) and w.get("aktiv")
            },
        }

    def _aktualisiere_heizrate_basis_und_snapshot(
            self, end: datetime, season: str) -> None:
        """Basis setzen (erste N) + woechentlichen Snapshot festhalten.

        Laeuft nur bei zaehlwert-Zyklen (Aufrufer-Gate). ``_save`` uebernimmt
        der Aufrufer (``_finalize_cycle`` speichert danach mit force=True).
        """
        try:
            cfg = self.data.config
            if not getattr(cfg, "heizrate_trend_aktiv", True):
                return
            fenster_n = max(1, int(getattr(
                cfg, "heizrate_trend_fenster_n", 10) or 10))
            tage = max(1, int(getattr(cfg, "heizrate_snapshot_tage", 7) or 7))
            max_snap = max(1, int(getattr(
                cfg, "heizrate_snapshot_max", 104) or 104))
        except (TypeError, ValueError):
            return
        # Basis: Mittel der ersten fenster_n zaehlfaehigen Zyklen je Saison.
        # Einmal gesetzt, nie mehr anfassen - sonst laeuft die Referenz der
        # Drift hinterher und der Langzeit-Vergleich wird wertlos.
        basis_dict = getattr(self.data, "heizraten_baseline", None)
        if not isinstance(basis_dict, dict):
            basis_dict = {}
            self.data.heizraten_baseline = basis_dict
        if season not in basis_dict:
            raten = self._zaehlfaehige_raten(season)
            if len(raten) >= fenster_n:
                basis_dict[season] = {
                    "mittel": round(sum(raten[:fenster_n]) / fenster_n, 2),
                    "n": fenster_n,
                    "gesetzt_am": end.isoformat(timespec="seconds"),
                }
        # Snapshot: hoechstens einer je Intervall (Tagesvergleich ueber ts).
        snaps = getattr(self.data, "heizraten_snapshots", None)
        if not isinstance(snaps, list):
            snaps = []
            self.data.heizraten_snapshots = snaps
        faellig = True
        if snaps:
            letzter = self._parse_ts(str(snaps[-1].get("ts") or ""))
            if letzter is not None:
                faellig = (to_naive(end) - letzter).total_seconds() >= tage * 86400.0
        if faellig:
            raten_snapshot: Dict[str, Any] = {}
            for saison, hr in (self.data.heat_rates or {}).items():
                try:
                    avg = float(hr.get("avg", 0.0) or 0.0)
                    cnt = int(hr.get("count", 0) or 0)
                except (TypeError, ValueError, AttributeError):
                    continue
                if avg > 0 and cnt > 0:
                    raten_snapshot[saison] = {"avg": round(avg, 2), "count": cnt}
            if raten_snapshot:
                snaps.append({
                    "ts": end.isoformat(timespec="seconds"),
                    "raten": raten_snapshot,
                })
                if len(snaps) > max_snap:
                    del snaps[:-max_snap]

    def _pruefe_heizrate_warnung(self, season: str) -> None:
        """Hysterese-Fruehwarnung: einmal je Episode laut ins Log (= Telegram).

        Ausloeser: Trend-Aenderung <= -Warn-Schwelle (Default -20 %) gegen
        die Referenz (vorherige N, sonst Basis). Erholung: Aenderung steigt
        auf > -Erholungs-Schwelle (Default -15 %) - erst dann wird die
        Episode geschlossen (kein Flackern um die Schwelle). Zustand wird
        persistiert; die Anzeige steht dauerhaft im Lern-Drift.
        """
        try:
            cfg = self.data.config
            if not getattr(cfg, "heizrate_trend_aktiv", True):
                return
            warn_ab = abs(float(getattr(
                cfg, "heizrate_warn_abfall_prozent", 20.0) or 20.0))
            erholung = abs(float(getattr(
                cfg, "heizrate_warn_erholung_prozent", 15.0) or 15.0))
        except (TypeError, ValueError):
            return
        try:
            trend = self._heizrate_trend_fuer(season)
        except Exception:
            trend = None
        if trend is None:
            return
        status_dict = getattr(self.data, "heizrate_warnstatus", None)
        if not isinstance(status_dict, dict):
            status_dict = {}
            self.data.heizrate_warnstatus = status_dict
        zustand = status_dict.get(season)
        aktiv = bool(isinstance(zustand, dict) and zustand.get("aktiv"))
        aenderung = float(trend["aenderung_prozent"])
        if not aktiv and aenderung <= -warn_ab:
            status_dict[season] = {
                "aktiv": True,
                "seit": datetime.now().isoformat(timespec="seconds"),
                "aenderung_prozent": trend["aenderung_prozent"],
                "mittel_aktuell": trend["mittel_aktuell"],
                "referenz": trend["referenz"],
            }
            logging.warning(
                "Heizrate %s VERSCHLECHTERT: letzte %d Zyklen mitteln %.2f C/h "
                "gegen Referenz %.2f C/h (%+.0f %%) - moegliche Ursachen: "
                "verschmutzter Verdampfer/Filter, Kaeltemittel, Sensor. "
                "Bitte pruefen (die Warnung bleibt sichtbar, bis sich die "
                "Rate erholt).",
                season, trend["n_aktuell"], trend["mittel_aktuell"],
                trend["referenz"], aenderung,
            )
        elif aktiv and aenderung > -erholung:
            status_dict[season] = {"aktiv": False}
            logging.info(
                "Heizrate %s erholt: %+.0f %% gegen Referenz %.2f C/h - "
                "Verschlechterungs-Warnung zurueckgenommen.",
                season, aenderung, trend["referenz"],
            )
        elif aktiv and isinstance(zustand, dict):
            # Fortgeschriebener Stand fuer die Anzeige, KEINE neue Meldung.
            zustand["aenderung_prozent"] = trend["aenderung_prozent"]
            zustand["mittel_aktuell"] = trend["mittel_aktuell"]
            zustand["referenz"] = trend["referenz"]

    @staticmethod
    def _saison_von_datum(tag: str) -> str:
        """Jahreszeit aus einem ISO-Datum ("2026-01-15").

        BUGFIX (21.10.2026): Der Hausverbrauch haengt nicht nur vom
        Wochentag ab, sondern auch von der Jahreszeit (Heizung, mehr
        Licht, mehr Kochen). Ohne Saisontrennung vermischte der Median
        Sommer (400 W/Tag) und Winter (1500 W/Tag) zu einem
        unbrauchbaren Zwischenwert (gemessen: 5200 Wh statt 9600
        bzw. 36000 Wh).

        Geteilt wird nach meteorologischen Jahreszeiten:
        Winter (12,1,2), Fruehling (3,4,5), Sommer (6,7,8), Herbst (9,10,11)
        """
        return saison_von_datum(tag)

    def get_haushaltsprofil_je_tag(self, tage: int = 28) -> Dict[str, float]:
        """Tages-Haushaltsbilanz: {Wochentag: geschätzter Verbrauch in Wh}.

        BUGFIX (21.10.2026): `surplus_by_hour` taugt NICHT als
        Haushaltsprofil. Es ist nachweislich kein Tagesprofil, sondern der
        aktuellste Wert der jeweiligen Stunde:

          * Der Schluessel ist NUR die Stunde - Wochentag und Saison werden
            nicht unterschieden (gemessen: Montag/Dienstag 2000 W und
            Wochenende 200 W ergeben fuer alle Stunden denselben Wert
            922,9 W).
          * Der EWMA laeuft im 10-Sekunden-Takt. Ein Tagesprofil braucht
            aber TAGE, nicht Takte - der Wert ist nach 50 Sekunden
            "belastbar" (n>=5 Takte) und friert dann auf dem Wert des
            aktuellen Tages ein.

        Fuer die Legionellen-Tageswahl brauchen wir aber genau das, was
        dieses Profil NICHT liefert: wie viel Energie der HAUSHALT an
        einem Tag verbraucht. Ein Tag mit 3000 Wh/m2 Ertrag ist schlecht,
        wenn der Haushalt an diesem Tag 3000 Wh zieht.

        Deshalb wird hier etwas anderes gemessen: die TAGESSUMME der
        tatsaechlichen Erzeugung (`_day_pv_wh`) minus die TAGESSUMME der
        Einspeisung (`_day_surplus_wh`) ergibt den Tagesverbrauch des
        Haushalts - inklusive der Batterie, genauer als jeder Stundenwert.

        Das Ergebnis wird je Wochentag (Mo..So) getrennt gehalten, weil
        der Verbrauch am Wochenende typisch anders ist als werktags.

        Returns: {wochentag_str: wh} - nur Tage mit ausreichend
        Messpunkten (mind. `min_tage_pro_wochentag` Tage).
        """
        min_tage_pro_wochentag = 2
        werte: Dict[str, list] = {}
        werte_saison: Dict[str, list] = {}
        for eintrag in self.data.tages_haushalt:
            try:
                ts = self._parse_ts(eintrag.get("ts"))
            except (AttributeError, TypeError):
                ts = None
            if ts is None:
                continue
            verbrauch = eintrag.get("verbrauch_wh")
            if not isinstance(verbrauch, (int, float)) or isinstance(verbrauch, bool):
                continue
            if verbrauch < 0 or verbrauch > 40000:
                continue
            # Wochentag 0=Mo..6=So
            key = str(ts.weekday())
            werte.setdefault(key, []).append(float(verbrauch))
            # Zusaetzlich je Wochentag+SAISON. Der Hausverbrauch haengt
            # stark von der Jahreszeit ab (Heizung, Licht, Kochen).
            # Ohne diese Trennung vermischte der Median Sommer und
            # Winter zu einem unbrauchbaren Zwischenwert.
            saison = eintrag.get("saison") or self._saison_von_datum(
                eintrag.get("ts", ""))
            werte_saison.setdefault(f"{key}-{saison}", []).append(
                float(verbrauch))

        def _median(liste: list) -> float:
            # Median statt Mittelwert: ein einzelner Ausreißer-Tag (Party,
            # Waschmaschine) soll den Plan nicht verschieben.
            liste = sorted(liste)
            mitte = len(liste) // 2
            if len(liste) % 2:
                return liste[mitte]
            return (liste[mitte - 1] + liste[mitte]) / 2.0

        profil: Dict[str, float] = {}
        for key, liste in werte.items():
            if len(liste) < min_tage_pro_wochentag:
                continue
            profil[key] = round(_median(liste), 1)
        # Saison-Werte zusaetzlich (Schluessel "wd-saison")
        for key, liste in werte_saison.items():
            if len(liste) < min_tage_pro_wochentag:
                continue
            profil[key] = round(_median(liste), 1)
        return profil

    def get_haushaltsverbrauch_fuer_wochentag(self, wochentag: int,
                                             datum: Optional[str] = None
                                             ) -> Optional[float]:
        """Geschaetzter Haushaltsverbrauch fuer einen Wochentag (in Wh).

        None, wenn fuer diesen Wochentag noch keine brauchbare Messung
        vorliegt - dann darf der Plan nicht darauf gestuetzt werden.

        BUGFIX (21.10.2026): Der Verbrauch haengt auch von der
        Jahreszeit ab. Deshalb wird zuerst der wochentags- UND
        saisonbezogene Wert gesucht (Schluessel "wd-saison"), und
        nur wenn der fehlt, auf den reinen Wochentagswert zurueckgefallen.
        Ein Sommerwert fuer einen Wintertag waere eine Falschaussage
        (gemessen: 9600 Wh/Tag im Sommer gegen 36000 Wh/Tag im
        Winter bei identischem Wochentag).
        """
        profil = self.get_haushaltsprofil_je_tag()
        wd = str(int(wochentag))
        if datum:
            saison = self._saison_von_datum(datum)
            wert = profil.get(f"{wd}-{saison}")
            if wert is not None:
                return float(wert)
        wert = profil.get(wd)
        if wert is None:
            return None
        return float(wert)

    def get_surplus_profile_with_forecast(self, forecast_today_wh_qm=None,
                                           forecast_hourly_wh=None,
                                           wochentag=None, saison=None):
        """Surplus-Profil je Stunde - Haushaltsprofil fuer den CalcStart.

        BUGFIX (21.10.2026): Diese Methode wurde am 04.09.2026 vom Aufrufer
        in priority_control_logic aufgerufen (mit `forecast_today_wh_qm` und
        `forecast_hourly_wh`), aber NIE implementiert. `getattr(...)` lieferte
        deshalb `None`, und `surplus_profil` war IMMER None - die
        Mittagstief-Erkennung (`_mittagstief_stunden`, die den Start bei
        wenig Netzeinschuss frueher ansetzt) lief nie.

        Das gelernte Profil `surplus_by_hour` misst die Netzeinspeisung bei
        AUSgeschaltetem Kompressor - also den Haushalt: in der Mittagstunde
        mit grossem Verbrauch ist die Einspeisung niedrig.

        Wichtig zur Semantik: Die Einspeisung ist bereits "Erzeugung minus
        Haushalt". Die Prognose wird deshalb NICHT abgezogen - das hiesse
        den Haushalt doppelt zu rechnen. Sie dient als Plausibilitaets-
        PRUEFUNG: eine Stunde ganz ohne Prognose (Nacht, oder die
        Stundensprognose fehlt) liefert keine verwertbare
        Haushaltsinformation und wird verworfen. So bleibt das Profil
        belastbar, ohne die Aussage zu erfinden.

        Rueckgabe: {stunde(str): watt} oder None (noch unbrauchbar).
        """
        # BUGFIX (21.10.2026): Optional nach Wochentag / Jahreszeit
        # filtern - der Hausverbrauch unterscheidet sich danach stark.
        profil = self.get_surplus_profile(wochentag=wochentag, saison=saison)
        if not profil:
            return None

        # Stunden ohne Prognose sind nicht verwertbar (Nachtstunden oder
        # fehlende Stundensprognose).
        nutzbar = dict(profil)
        if forecast_hourly_wh:
            mit_prognose = {}
            for stunde_s, wert in profil.items():
                try:
                    key = int(stunde_s)
                except (TypeError, ValueError):
                    continue
                wm2 = forecast_hourly_wh.get(key)
                if wm2 is None:
                    continue
                try:
                    wm2 = float(wm2)
                except (TypeError, ValueError):
                    continue
                if wm2 <= 0:
                    continue
                mit_prognose[stunde_s] = float(wert)
            if mit_prognose:
                nutzbar = mit_prognose

        return nutzbar if len(nutzbar) >= 4 else None

    def get_stunden_korrekturfaktor(self) -> Dict[int, float]:
        """Je Stunde: gelernter Korrekturfaktor auf die Prognose.

        BUGFIX (21.10.2026): Die gesammelten Stunden-Abweichungen
        ("zu welcher Tageszeit liegt die Prognose daneben?") wurden
        gespeichert, aber NIRGENDS gelesen. Sie sind genau die
        Information, die fuer die PV-Fenster-Ende-Berechnung fehlt:
        wenn die Prognose um 16 Uhr zu optimistisch ist, endet das
        PV-Fenster frueher als berechnet.

        Der Faktor ist der Quotient aus tatsaechlicher und prognostizier-
        ter Erzeugung, je Stunde ueber die letzten Tage (Median, damit ein
        einzelner Ausreisser-Tag nicht durchschlaegt). Begrenzt auf
        0,2 .. 2,0, damit ein Ausreisser die Steuerung nicht kippt.

        Returns: {Stunde: Faktor} - leer, wenn noch nichts gelernt ist.
        """
        werte: Dict[int, List[float]] = {}
        for key, e in self.data.forecast_hourly_deviations.items():
            try:
                stunde = int(str(key).rsplit("-", 1)[-1])
                prognose = float(e.get("forecast", 0.0))
                actual = float(e.get("actual", 0.0))
            except (TypeError, ValueError, KeyError):
                continue
            # Nur relative Abweichungen sind nutzbar - eine Prognose von
            # fast 0 W liefert keinen stabilen Quotienten. 50 Wh als
            # Untergrenze (Befund 12.12.2026): Stunde 08 Live 21 Wh
            # Prognose vs. 399 Wh real wuerde sonst einen Faktor ~19
            # (gekappt 2,0) aus einem einzigen Tag erzeugen.
            if prognose < 50.0 or actual <= 0:
                continue
            werte.setdefault(stunde, []).append(actual / prognose)
        faktor: Dict[int, float] = {}
        for stunde, quotienten in werte.items():
            quotienten = sorted(quotienten)[-14:]
            if len(quotienten) < 3:
                continue
            mitte = len(quotienten) // 2
            if len(quotienten) % 2:
                median = quotienten[mitte]
            else:
                median = (quotienten[mitte - 1] + quotienten[mitte]) / 2.0
            faktor[stunde] = round(min(2.0, max(0.2, median)), 3)
        return faktor

    def get_forecast_hourly_deviations(self) -> Dict:
        """Stundenscharfe Forecast-Abweichungen {stunde: {forecast, actual, deviation}}.

        deviation = actual - forecast (positiv = Forecast zu niedrig, negativ = zu hoch)."""
        return dict(self.data.forecast_hourly_deviations)

    def get_surplus_profile(self, wochentag=None, saison=None):
        """Stundensurplus-Profil {stunde: watt} oder None (noch unbrauchbar).

        BUGFIX (21.10.2026): Der Hausverbrauch haengt stark vom
        Wochentag und von der Jahreszeit ab (Berufstagen vs. Wochenende,
        Heizung im Winter, mehr Kochen am Wochenende). Ohne Trennung
        mittelt das Profil ueber alles - gemessen: Werktag 1800 W gegen
        Wochenende 400 W in derselben Stunde wurden zu 1100 W
        gemittelt, und der CalcStart rechnete 6,7 h statt 2,9 h
        (Werktag) bzw. 0,7 h (Wochenende) Heizzeit.

        Mit `wochentag` (0=Mo..6=So) und/oder `saison` werden nur die
        passenden Tage ausgewertet. Fehlen passende Daten, wird auf das
        Gesamtprofil zurueckgefallen (lieber ein Mittelwert als gar
        keiner).

        Eine Stunde gilt als brauchbar ab `SURPLUS_MIN_TAGESWERTE_PRO_STUNDE`
        Tageswerten; das Profil als Ganzes ab 4 brauchbaren Stunden und
        `SURPLUS_MIN_TAGE` unterschiedlichen Tagen (Nr. 6: frueher genuegten
        5 Zehntelsekunden-Samples = 50 s - ein einziger Tag machte das
        Profil "brauchbar").

        BUGFIX (21.10.2026): Die Buckets sind jetzt tag+stunden-basiert
        ("2026-10-05-08"). Davor war der Key nur die Stunde, wodurch
        sich die Tage im EWMA vermischten (gemessen: Stunde 8 nach zwei
        Tagen 545,7 W statt 900 W - die WebApp-Anzeige war um Stunden
        verschoben).

        Fuer die Anzeige wird je Stunde der MITTELWERT der letzten
        Tage genommen: ein einzelner Tag (Regen, Party) soll das Profil
        nicht verschieben. Ohne das ist die Anzeige der letzte Tag -
        und der kann voellig untypisch sein.
        """
        # Buckets nach Stunde sammeln (Tag+Stunde -> Tageswert).
        #
        # Nr. 6: Massgeblich sind TAGE, nicht Ticks. Jeder Tages-Bucket
        # zaehlt als ein Tageswert (sein Mittel), unabhaengig davon, wie
        # viele 10-s-Samples darin stecken. Freigabe: >=3 Tageswerte je
        # Stunde (letzte SURPLUS_FENSTER_TAGE) und >=SURPLUS_MIN_TAGE
        # unterschiedliche Tage im Profil.
        #
        # BUGFIX (21.10.2026): Der Key enthaelt den TAG ("2026-10-05-08").
        # Damit lassen sich die Tage nach Wochentag und Jahreszeit
        # filtern - der Hausverbrauch unterscheidet sich danach stark.
        def _passt(key: str) -> bool:
            """Passt der Bucket zum gewuenschten Wochentag / zur Saison?"""
            if wochentag is None and saison is None:
                return True
            datum = str(key)[:10]
            if wochentag is not None:
                try:
                    ts = datetime.fromisoformat(datum)
                except (TypeError, ValueError):
                    return True
                if ts.weekday() != int(wochentag):
                    return False
            if saison is not None:
                if self._saison_von_datum(datum) != saison:
                    return False
            return True

        je_stunde: Dict[int, List[float]] = {}
        tage_gesamt = set()
        for key, e in self.data.surplus_by_hour.items():
            try:
                # Schluessel-Format: "YYYY-MM-DD-HH"
                stunde = int(str(key).rsplit("-", 1)[-1])
            except (TypeError, ValueError):
                continue
            if not _passt(key):
                continue
            tage_gesamt.add(str(key)[:10])
            try:
                # Tagesmittel: mit summe/n exakt, sonst avg (Altbestand).
                if isinstance(e, dict) and e.get("n"):
                    tageswert = float(e.get("summe", 0.0)) / float(e["n"])
                else:
                    tageswert = float(e.get("avg", 0.0))  # type: ignore[attr-defined]
            except (TypeError, ValueError, KeyError, AttributeError):
                continue
            je_stunde.setdefault(stunde, []).append(tageswert)
        nutzbar = {}
        for stunde, tageswerte in je_stunde.items():
            # Die letzten SURPLUS_FENSTER_TAGE Tageswerte (neueste zuerst).
            fenster = tageswerte[-SURPLUS_FENSTER_TAGE:]
            if len(fenster) < SURPLUS_MIN_TAGESWERTE_PRO_STUNDE:
                continue
            nutzbar[stunde] = round(sum(fenster) / len(fenster), 1)
        if len(tage_gesamt) < SURPLUS_MIN_TAGE:
            nutzbar = {}
        if len(nutzbar) < 4 and (wochentag is not None or saison is not None):
            # Zu wenige passende Daten (z.B. der Wochentag kam erst
            # zweimal vor): auf das Gesamtprofil zurueckfallen. Lieber
            # ein Mittelwert ueber alle Tage als gar kein Profil.
            return self.get_surplus_profile()
        return nutzbar if len(nutzbar) >= 4 else None

    def get_quellen_statistik(self) -> Dict:
        """Laufzeit-Split je Quelle + Zaehlung der Zu-frueh-Events."""
        z14 = 0
        if self.data.zu_frueh_events:
            # Neuester Event als Referenz (fuer Test-Simulationen); Vergleich
            # robust ueber _parse_ts, da Eintraege gemischte Formate haben.
            ref = self._parse_ts(self.data.zu_frueh_events[-1])
            if ref is not None:
                grenze = ref - timedelta(days=14)
                z14 = sum(
                    1 for v in self.data.zu_frueh_events
                    if (ts := self._parse_ts(v)) is not None and ts >= grenze
                )
        return {
            "runtime_sec": dict(self.data.runtime_by_quelle_sec),
            "zu_frueh_events_gesamt": len(self.data.zu_frueh_events),
            "zu_frueh_14d": z14,
        }

    def get_info(self) -> Dict:
        """Übersicht der gelernten Werte für API/UI."""
        fenster = self.get_learned_evening_window()
        # BUGFIX (22.10.2026): Aktuelle Jahreszeit fuer den
        # Lernstand (der Saison-Vergleich braucht sie).
        _saison_jetzt = self._saison_von_datum(
            datetime.now().strftime("%Y-%m-%d"))
        _target_stunde_roh = self.data.learned_target_hour
        _target_zuverlaessig = self.get_learned_target_hour()
        _mittag_roh = self.data.learned_mittag_target_hour
        _mittag_wirksam = self.get_learned_mittag_target_hour()
        return {
            "heat_rates": self.data.heat_rates,
            # Roher EWMA + die verlaesslich (Qualitaets-Gate) gelernte
            # Zapfzeit getrennt ausweisen: Die WebApp zeigt die Zapfzeit
            # und daraus die wirksame CalcStart-Zielzeit (Zapfzeit minus
            # Vorlauf aus der Config, berechnet in der Anzeige).
            "learned_target_hour": _target_stunde_roh,
            "learned_target_hour_zuverlaessig": (
                _target_zuverlaessig is not None),
            "learned_target_hour_wirksam": _target_zuverlaessig,
            # Mittags-Zapfzeit analog zum Abend (12.12.2026): roher EWMA,
            # Verlaesslichkeit (Qualitaets-Gate) und wirksamer Lernwert.
            "learned_mittag_target_hour": _mittag_roh,
            "learned_mittag_target_hour_zuverlaessig": (
                _mittag_wirksam is not None),
            "learned_mittag_target_hour_wirksam": _mittag_wirksam,
            "mittag_target_hour_samples": self.data.mittag_target_hour_samples,
            "target_hour_samples": self.data.target_hour_samples,
            "total_cycles": len(self.data.cycles),
            "total_usage_events": len(self.data.usage_events),
            # Gelerntes Abend-Zapffenster [frueheste_h, spaeteste_h] oder None
            # (Grundlage fuer die dynamischen MindestTemp-Fenster)
            "learned_evening_window": list(fenster) if fenster else None,
            "learned_morning_target_hour": self.get_learned_morning_target_hour(),
            "morning_target_hour_samples": self.data.morning_target_hour_samples,
            "learned_morning_target_hour_werk": self.data.learned_morning_target_hour_werk,
            "learned_morning_target_hour_we": self.data.learned_morning_target_hour_we,
            "morning_target_hour_samples_werk": self.data.morning_target_hour_samples_werk,
            "morning_target_hour_samples_we": self.data.morning_target_hour_samples_we,
            "learned_morning_window": list(m_fenster) if (m_fenster := self.get_learned_morning_window()) else None,
            "komfort_verletzungen_7d": self.get_komfort_verletzung_rate(tage=7),
            "komfort_verletzungen_1d": self.get_komfort_verletzung_rate(tage=1),
            # Blinde Zeiten (12.12.2026): Episoden bei laufendem
            # Kompressor / in der Sperre - getrennt ausgewiesen, damit
            # die Tages-KPI ehrlich bleibt.
            "komfort_blind_episoden_7d": sum(
                1 for e in (getattr(self.data, "komfort_blind_episoden", []) or [])
                if isinstance(e, dict)
                and (ts := self._parse_ts(e.get("ts"))) is not None
                and ts >= to_naive(datetime.now() - timedelta(days=7))
            ),
            "komfort_blind_bonus_min": {
                "Mittag": self.get_komfort_blind_bonus_min("Mittag"),
                "Abend": self.get_komfort_blind_bonus_min("Abend"),
            },
            # Baustein A+B + Surplus-Profil
            "forecast_ratio": self.get_forecast_ratio(),
            "forecast_ratio_samples": self.data.forecast_ratio_samples,
            "lernstand_drift": self.get_lernstand_drift(),
            # Heizraten-Trend/Verlauf (12/2026): je Saison letzte N vs.
            # vorherige N/Basis, Snapshot-Zahl, aktive Warnungen - fuer die
            # WebApp-Lernkarte ("verschlechtert sich die Heizung?").
            "heizraten_trend": self.get_heizraten_trend(),
            "forecast_hourly_deviations": self.get_forecast_hourly_deviations(),
            # BUGFIX (21.10.2026): Die Tages-Haushaltsbilanz fuer die
            # WebApp. Ausgewiesen wird sie je Wochentag (Median der
            # gemessenen Tage) - damit ist sichtbar, OB und WIE der
            # Hausverbrauch vom Wochentag abhaengt. Das ist die
            # Grundlage der Legionellen-Tageswahl (bester UEBERSCHUSS
            # statt hoechste Prognose).
            "haushalt_je_wochentag": self.get_haushaltsprofil_je_tag(),
            "haushalt_tage_erfasst": len(self.data.tages_haushalt),
            # BUGFIX (21.10.2026): Die gelernten Korrekturfaktoren je
            # Stunde sichtbar machen. Sie zeigen, OB und WIE stark die
            # Wetterprognose von der Realitaet abweicht - und ob die
            # Korrektur ueberhaupt greift.
            "stunden_korrekturfaktor": {
                str(h): f for h, f in self.get_stunden_korrekturfaktor().items()
            },
            "stunden_abweichung_anzahl": len(self.data.forecast_hourly_deviations),
            # BUGFIX (22.10.2026): Die Zapfungsmenge sichtbar machen -
            # je Wochentag und der Peak. Damit ist im Betrieb erkennbar,
            # OB die Vorhaltung greift (das ist der ganze Zweck der
            # Vorhaltung: "unten" soll nach der Zapfung warm bleiben).
            "zapfmenge_global_l": self.get_learned_zapfmenge_l(),
            "zapfmenge_peak_l": self.get_learned_zapfmenge_l(peak=True),
            "zapfmenge_samples": self.data.zapfmenge_samples,
            "zapfmenge_je_wochentag": {
                str(wd): self.get_learned_zapfmenge_je_wochentag(wd)
                for wd in range(7)
            },
            "zapfmenge_rohdaten_je_wochentag": {
                str(wd): self.data.learned_zapfmenge_je_wochentag.get(str(wd), 0.0)
                for wd in range(7)
            },
            "zapfmenge_samples_je_wochentag": {
                str(wd): self.data.zapfmenge_samples_je_wochentag.get(str(wd), 0)
                for wd in range(7)
            },
            # BUGFIX (22.10.2026): Der LERNSTAND - wie viele Rohdaten
            # liegen vor und wie weit ist das Gelernte fortgeschritten.
            # Ohne das ist nicht erkennbar, ob die Steuerung wirklich
            # lernt oder nur auf Defaults faehrt.
            "lernstand": {
                "stundenprofil_tage": len({
                    str(k)[:10] for k in (self.data.surplus_by_hour or {})
                }),
                "stundenprofil_stunden": len(self.get_surplus_profile() or {}),
                "tagesbilanz_tage": len(self.data.tages_haushalt or []),
                "tagesbilanz_wochentage": len({
                    str(k) for k in self.get_haushaltsprofil_je_tag() or {}
                    if "-" not in str(k)
                }),
                # BUGFIX (22.10.2026): Die Tagesbilanz wird je Wochentag
                # UND Jahreszeit gefuehrt. Fuer die aktuelle Saison zaehlt,
                # wie viele Wochentage bereits einen saisonbezogenen
                # Wert haben - nur dann trifft die Legionellenwahl den
                # Verbrauch des jeweiligen Tages.
                "tagesbilanz_wochentage_saison": len({
                    str(k) for k in self.get_haushaltsprofil_je_tag() or {}
                    if str(k).endswith("-" + _saison_jetzt)
                }),
                "saison": _saison_jetzt,
                "korrektur_stunden": len(self.get_stunden_korrekturfaktor() or {}),
                "zyklen": len(self.data.cycles or []),
                "zapfungen": len(self.data.usage_events or []),
            },
            # Die aktuelle Jahreszeit - damit die WebApp die
            # saisonbezogenen Werte ("wd-saison") zuordnen kann.
            "saison": self._saison_von_datum(
                datetime.now().strftime("%Y-%m-%d")),
            "quellen": self.get_quellen_statistik(),
            # Start-Korrektur (adaptiv, EWMA) je Tagtyp UND Etappe - fuer die WebApp.
            "start_korrektur_min": {
                "werk": {
                    "Mittag": self.get_start_korrektur_min(0, "Mittag"),
                    "Abend": self.get_start_korrektur_min(0, "Abend"),
                },
                "we": {
                    "Mittag": self.get_start_korrektur_min(5, "Mittag"),
                    "Abend": self.get_start_korrektur_min(5, "Abend"),
                },
                "aktiv": bool(getattr(self.data.config, "start_korrektur_aktiv", True)),
            },
            "surplus_stunden": sorted(self.get_surplus_profile().keys())
                if self.get_surplus_profile() else [],
            # Volles Profil {stunde: watt} fuer das Balkendiagramm im UI
            # (None solange unbrauchbar, <4 brauchbare Stunden)
            "surplus_profil": (
                {str(h): round(w, 0)
                 for h, w in self.get_surplus_profile().items()}
                if self.get_surplus_profile() else None
            ),
            # ── Multisensor-Zapfungsdaten ──
            "usage_events": self.data.usage_events[-20:],   # Letzte 20 Ereignisse
            # Letzte erkannte Zapfung fuer CalcStart
            "letzte_zapfung": self.data.usage_events[-1] if self.data.usage_events else None,
        }

    # ── Zyklus-Update ──────────────────────────────────────

    def update(
        self,
        now: datetime,
        temp_dict: Dict[str, Optional[float]],
        compressor_is_on: bool,
        nachtsperre_start: Optional[int] = None,
        nachtsperre_ende: Optional[int] = None,
        feedin_watt: Optional[float] = None,
        pv_acpower_watt: Optional[float] = None,
        pv_erzeugung_watt: Optional[float] = None,
        soc: Optional[float] = None,
        forecast_today_wh_qm: Optional[float] = None,
        legionellen_end_time: Optional[datetime] = None,
        forecast_hourly_wh: Optional[Dict[int, float]] = None,
        pv_array_size_qm: Optional[float] = None,
        hausverbrauch_watt: Optional[float] = None,
        hausverbrauch_stunden_profil: bool = False,
        calcstart_soll_c: Optional[float] = None,
        lauf_start_regel: Optional[str] = None,
        kaltwasser_c: Optional[float] = None,
        speicher_volumen_l: Optional[float] = None,
        calcstart_ziel: Optional[Dict[str, Any]] = None,
        start_korrektur_aktiv: Optional[bool] = None,
    ):
        """
        Wird jeden Regelzyklus aufgerufen.
        Erkennt Heizzykus-Start/Ende und Warmwasser-Zapfung sowie
        Quellen-Attribution, Forecast-Kalibrierung und Surplus-Profil.

        `pv_array_size_qm` ist die PV-Flaeche aus `wp.pv_array_size_qm`. Sie
        wird hier uebernommen, damit die Forecast-Kalibrierung mit exakt
        derselben Groesse rechnet wie die Stundensprognose in
        `priority_control_logic`. Ohne diesen Wert bliebe nur der Default
        (10 m2) - bei einer anderen Anlagengrösse waere der Faktor dann um
        den Flaechenquotienten daneben.
        """
        if isinstance(pv_array_size_qm, (int, float)) and not isinstance(
            pv_array_size_qm, bool
        ):
            if float(pv_array_size_qm) > 0:
                self.data.config.pv_array_size_qm = float(pv_array_size_qm)
        # Konsistenz: Kaltwasser/Volumen aus der WP-Config (boiler_modell)
        # hierher synchronisieren, damit Zapfmenge und Vorhaltung mit
        # derselben Quelle rechnen wie Boiler-Modell/Anzeige.
        if isinstance(kaltwasser_c, (int, float)) \
                and not isinstance(kaltwasser_c, bool):
            try:
                _kw = float(kaltwasser_c)
                if -5.0 <= _kw <= 30.0:
                    self.data.config.kaltwasser_c = _kw
            except (TypeError, ValueError):
                pass
        if isinstance(speicher_volumen_l, (int, float)) \
                and not isinstance(speicher_volumen_l, bool):
            try:
                _vol = float(speicher_volumen_l)
                if 20.0 <= _vol <= 2000.0:
                    self.data.config.speicher_volumen_l = _vol
            except (TypeError, ValueError):
                pass
        # Sensorfilter vor Lernentscheidungen (12/2026): Unplausible
        # Werte (wie _parse_sensor: -20..100 C) werden als None
        # behandelt, damit Glitches keine Zapf-/Raten-/Komfort-
        # Entscheidungen ausloesen. Der Produktivpfad filtert zusaetzlich
        # im SensorManager (Median-of-3); dies ist die zweite Linie.
        if isinstance(temp_dict, dict):
            _gefiltert = {}
            for _k, _v in temp_dict.items():
                if _v is None:
                    _gefiltert[_k] = None
                elif isinstance(_v, (int, float)) and not isinstance(_v, bool) \
                        and -20.0 <= float(_v) <= 100.0:
                    _gefiltert[_k] = float(_v)
                else:
                    _gefiltert[_k] = None
            temp_dict = _gefiltert
        # ── Solar-Tracking ──
        # now immer auf naive-UTC reduzieren, damit interne Speicherung
        # (JSON naive-Timestamps) mit Produktions-now (timezone-aware)
        # konsistent bleibt.
        now = to_naive(now)

        dt_secs = 0.0
        if self._last_update_time is not None:
            dt_secs = (now - self._last_update_time).total_seconds()
            if dt_secs < 0 or dt_secs > 3600:  # Zeitprung/Neustart
                dt_secs = 0.0
        self._last_update_time = now

        # Tages-Energie integrieren und abends gegen die Prognose kalibrieren (B).
        heute = now.strftime("%Y-%m-%d")
        if self._surplus_tag != heute:
            # BUGFIX (21.10.2026): Beim Tageswechsel den VERGANGENEN Tag
            # bilanzieren, BEVOR die Zaehler zurueckgesetzt werden. Ohne
            # das ginge die Tagesbilanz verloren und die Haushalts-
            # schaetzung (fuer die Legionellen-Tageswahl) haette nie Daten.
            # Prio-1-Fix: Vortag-Werte VOR dem Reset aufbewahren, damit ein
            # Neustart nach Mitternacht den Vortag noch bilanzieren kann
            # (die persistierten tages_akk_*-Felder zeigen sonst schon auf
            # den neuen Tag).
            if self._surplus_tag:
                self.data.tages_akk_vortag = {
                    "tag": self._surplus_tag,
                    "pv_wh": round(float(self._day_pv_wh), 1),
                    "surplus_wh": round(float(self._day_surplus_wh), 1),
                    "haus_wh": round(float(self._day_haus_wh), 1),
                    "mess_secs": round(float(self._day_mess_secs), 1),
                }
            if self._surplus_tag is not None:
                self._bilanziere_vortag(self._surplus_tag)
            self._surplus_tag = heute
            self._day_surplus_wh = 0.0
            self._day_pv_wh = 0.0
            # BUGFIX (21.10.2026): Tagesbilanz des HAUSVERBRAUCHS. Die
            # Differenz Erzeugung - Einspeisung erfasst nur, was am Tag
            # mit Sonne floss; der Nachtverbrauch (Haus + Batterie) fehlte
            # komplett (gemessen: 5200 statt 9600 Wh/Tag). Deshalb wird der
            # echte Hausverbrauch aus der Wechselrichterbilanz akkumuliert:
            #   hausverbrauch = acpower - feedin - batPower
            self._day_haus_wh = 0.0
            self._day_mess_secs = 0.0
            # Prio-1-Fix: Alte surplus_by_hour-Buckets (Tag+Stunde) jetzt
            # beschneiden statt unbegrenzt wachsen zu lassen (s. Helper).
            self.data.surplus_by_hour = _beschraenke_surplus_by_hour(
                self.data.surplus_by_hour, heute=now)
            # Neue Tages-Akkumulatoren sofort persistieren (Tag=heute, 0).
            self._sichere_tages_akkumulatoren(erzwingen=True)
        if feedin_watt is not None and dt_secs > 0:
            self._day_surplus_wh += max(feedin_watt, 0.0) * dt_secs / 3600.0
        # Die Kalibrierung braucht die ERZEUGTE Energie, nicht die
        # exportierte. Vorher stand hier nur `_day_surplus_wh`, also reine
        # Netzeinspeisung; alles was das Haus verbrauchte und alles was die
        # Batterie aufnahm, fehlte im Zaehler. Der Quotient war damit
        # 1 - Hausanteil an der PV und lag dauerhaft unter 1 (beobachtet
        # x0,62): die Prognose wurde nicht kalibriert, sondern
        # systematisch zu pessimistisch bewertet.
        #
        # Ab hier kommt die Korrektur der naechsten Ebene: auch
        # `pv_acpower_watt` ist NICHT die Erzeugung, sondern der
        # Wechselstromausgang des Wechselrichter (Haus + Netz). Nachts
        # liefert die Gleichstromseite 0 W, die AC-Seite dagegen rund
        # 250 W. Ueber `pv_acpower_watt` wurde also weiterhin der
        # Hausverbrauch gezaehlt - nur eben mit Einspeisung statt mit
        # Erzeugung. Der Quotient blieb deshalb dauerhaft falsch und
        # wurde durch Nachjustieren des Faktors kaschiert.
        #
        # `pv_erzeugung_watt` kommt aus powerdc1 + powerdc2 und ist die
        # tatsaechliche Erzeugung. Ohne diesen Wert (aeltere Aufrufer)
        # wird auf das alte Verhalten zurueckgefallen, damit sich das
        # Verhalten nicht unbemerkt still aendert.
        erzeugung_w = (
            pv_erzeugung_watt if pv_erzeugung_watt is not None else pv_acpower_watt
        )
        if erzeugung_w is not None and dt_secs > 0:
            self._day_pv_wh += max(erzeugung_w, 0.0) * dt_secs / 3600.0

        # Tagesbilanz des echten Hausverbrauchs (inkl. Nacht und Batterie)
        if hausverbrauch_watt is not None and hausverbrauch_watt >= 0:
            self._day_haus_wh += hausverbrauch_watt * dt_secs / 3600.0
            self._day_mess_secs += dt_secs
        # Wichtig: Der Aufrufer liefert die HEUTE-Prognose bereits in Wh/m2
        # (priority_control_logic normalisiert dort mit kwh_m2). Deshalb hier
        # NUR die Gueltigkeit pruefen, nicht noch einmal umrechnen - eine
        # zweite Normalisierung mit value_unit="wh_m2" wuerde 5060 Wh/m2 als
        # "5.06 Wh/m2" lesen und die Tagesprognose immer als zu klein einstufen.
        # Symptom: "Kalibrierung uebersprungen (keine brauchbare Tagesprognose)"
        # und ein dauerhaftes "samples 0/3" in der WebApp.
        self._kalibriere_forecast(now, heute, forecast_today_wh_qm)

        # ── Stündliche Prognose-Abweichung (BUGFIX 21.10.2026) ──
        #
        # Die Stundensprognose war bis hierher ein toter Parameter: sie
        # wurde entgegengesetzt (`forecast_hourly_wh`) und NIE gelesen.
        # Ebenso blieb `data.forecast_hourly_deviations` leer - das Feld
        # existierte, wurde aber nie befuellt.
        #
        # Nutzen: Die Tageskalibrierung vergleicht die ERZEUGTE Tagesenergie
        # mit der Tagesprognose. Das ist ein Mittelwert ueber den ganzen Tag
        # und verwechselt "Prognose zu pessimistisch" mit "Prognose zu
        # optimistisch". Der stuendliche Vergleich zeigt dagegen, ZU WELCHER
        # TAGESZEIT die Prognose danebenliegt - das ist genau die Information,
        # die fuer die PV-Fenster-Berechnung (Ende des PV-Fensters) zaehlt.
        #
        # Ein hour_key- Eintrag bekommt:
        #   forecast: erwartete Erzeugung dieser Stunde in Wh (Prognose in W
        #              x Zeitanteil)
        #   actual:   tatsaechlich erzeugte Wh in dieser Stunde
        #   deviation: actual - forecast (positiv = Prognose zu niedrig)
        if forecast_hourly_wh and erzeugung_w is not None and dt_secs > 0:
            vorher = len(self.data.forecast_hourly_deviations)
            self._erfasse_stunden_abweichung(now, forecast_hourly_wh, erzeugung_w, dt_secs)
            # BUGFIX (21.10.2026): Die Abweichungen wurden gesammelt,
            # aber erst beim naechsten Zyklusabschluss gespeichert - das
            # kann 12 Stunden dauern (nachts laeuft keine WP) oder bis
            # zum Neustart. Auf dem Pi stand das Feld dadurch dauerhaft
            # auf "0 Eintraege".
            #
            # Gespeichert wird nur, wenn sich der Bestand geaendert hat
            # (neue Stunde) - das ist selten und schreibt nicht bei
            # jedem 10-Sekunden-Takt auf die Platte.
            if len(self.data.forecast_hourly_deviations) != vorher:
                self._save(force=True)

        # Stundensurplus-Profil: Nur bei AUSgeschaltetem Kompressor sampeln,
        # sonst verfaelscht die WP-Leistung das Haushaltsmuster. Persistenz
        # opportunistisch ueber die _save()-Aufrufe der anderen Events.
        #
        # BUGFIX (21.10.2026): Der Key war nur die STUNDE ("8"). Beim
        # Tageswechsel wurde der Zaehler zurueckgesetzt, die
        # Stundenbuckets aber NICHT - der Bucket "8" enthielt danach einen
        # EWMA aus dem Vortag und dem heutigen Tag. Gemessen: der Wert
        # fuer Stunde 8 war nach zwei Tagen 545,7 W statt 900 W, und die
        # Anzeige in der WebApp war um Stunden verschoben.
        #
        # Der Key enthaelt jetzt den TAG: "2026-10-05-08". Damit ist der
        # Bucket wirklich "die Einspeisung am 05.10. um 8 Uhr".
        #
        # BUGFIX (21.10.2026): Der Wert muss der HAUSVERBRAUCH sein,
        # nicht die Einspeisung. Die Einspeisung ist tagsueber
        # "PV minus Haushalt" und nachts 0 - sie beschreibt den
        # PV-Ueberschuss, nicht das Haushaltsmuster. Auf dem Pi zeigte
        # das gelernte Profil consequently ~0 W fuer ALLE Stunden
        # (Werte -4 bis +1 W).
        #
        # Folge: jede Stunde galt als "Surplus-schwach" (< 250 W) und
        # wurde als Mittagstief gezaehlt. Gemessen auf dem Pi:
        #   ohne Profil: brauche 0.7h bis 17:00, Puffer 12.5h
        #   mit Profil:  brauche 6.7h bis 17:00, Puffer  3.5h
        # Der Start wurde also um Stunden zu spaet berechnet.
        #
        # Der Hausverbrauch (acpower - feedin) ist der echte
        # Haushalts-Wert: nachts 487 W, tagsueber je nach Last.
        # Ohne ihn (kein Messwert) wird nicht gesampelt - lieber kein
        # Profil als ein falsches.
        if hausverbrauch_stunden_profil and hausverbrauch_watt is not None \
                and not compressor_is_on:
            key = f"{heute}-{now.hour:02d}"
            wert = max(0.0, float(hausverbrauch_watt))
            # Nr. 6: Echtes Tagesmittel (Summe + Zaehler) statt EWMA pro
            # 10-s-Tick. Mit alpha=0.08 war der Bucket nach ~8 Samples
            # (80 s) praktisch eingefroren - ein "Stundenwert" aus der
            # letzten Minute statt aus der Stunde.
            alt_e = self.data.surplus_by_hour.get(key) or {}
            try:
                summe_alt = float(alt_e.get("summe",
                                            float(alt_e.get("avg", 0.0))
                                            * int(alt_e.get("n", 0) or 0)))
                n_alt = int(alt_e.get("n", 0) or 0)
            except (TypeError, ValueError):
                summe_alt, n_alt = 0.0, 0
            summe_neu = summe_alt + wert
            n_neu = n_alt + 1
            self.data.surplus_by_hour[key] = {
                "avg": round(summe_neu / n_neu, 1) if n_neu else wert,
                "summe": round(summe_neu, 1),
                "n": n_neu}

        # Zyklus-Akkumulation fuer die Quellen-Attribution
        if compressor_is_on and dt_secs > 0:
            self._cycle_secs += dt_secs
            if feedin_watt is not None:
                self._cycle_feedin_ws += feedin_watt * dt_secs
            if soc is not None:
                self._cycle_soc_sum_ws += soc * dt_secs

        # "Zu frueh"-Erkennung: Kamen nach einem Nicht-PV-Zyklus binnen
        # 45 min doch noch >800 W Einspeisung, war der Start verfrueht.
        # Waehrend des offenen Fensters wird die verschenkte PV-Energie
        # (Netzeinspeisung in Wh) integriert und zusammen mit der daraus
        # abgeleiteten Ersparnis in die Warnung geschrieben. Hinweis: Sind
        # mehrere Nicht-PV-Zyklen gleichzeitig offen, wird das gemeinsame
        # Surplus je Pending gezaehlt (vernachlaessigbar in der Praxis).
        if self._pending_zu_frueh:
            noch_offen = []
            for pend in self._pending_zu_frueh:
                ende = self._parse_ts(pend.get("ende"))
                if ende is None:
                    continue
                # JSON-Timestamps sind naive; now ist bereits naiv (wurde in update() reduziert)
                # _parse_ts normalisiert zusaetzlich auf naive (sichert gemischte Formate)
                if feedin_watt is not None and dt_secs > 0:
                    pend["verpasste_wh"] += max(feedin_watt, 0.0) * dt_secs / 3600.0
                if (now - ende).total_seconds() < self.data.config.zu_frueh_fenster_min * 60:
                    noch_offen.append(pend)
                    continue
                if feedin_watt is not None and feedin_watt >= self.data.config.zu_frueh_threshold_w:
                    self.data.zu_frueh_events.append(
                        now.isoformat(timespec="seconds"))
                    # Auf config.zu_frueh_max_entries begrenzen
                    del self.data.zu_frueh_events[:-self.data.config.zu_frueh_max_entries]
                    verpasst = pend.get("verpasste_wh", 0.0)
                    ersparnis = verpasst / 1000.0 * ZU_FRUEH_STROMPREIS_EUR_KWH
                    logging.warning(
                        f"Learning: ZU FRUEH geheizt - 45 min nach "
                        f"Nicht-PV-Zyklus ({pend['ende']}) kommen "
                        f"{feedin_watt:.0f}W Einspeisung "
                        f"(verpasste ~{verpasst:.0f}Wh, "
                        f"~{ersparnis:.2f} EUR PV-Verlust @ "
                        f"{ZU_FRUEH_STROMPREIS_EUR_KWH:.2f} EUR/kWh)")
            self._pending_zu_frueh = noch_offen

        # Heizzyklus erkennen
        if compressor_is_on and not self._last_compressor_state:
            self._cycle_start_time = now
            self._cycle_start_temps = {
                "unten": temp_dict.get("unten"),
                "mittig": temp_dict.get("mittig"),
                "oben": temp_dict.get("oben"),
            }
            # Start-Regel beim Zyklus-Start festhalten (nur CalcStart zaehlt).
            self._cycle_start_regel = lauf_start_regel
            # Etappen-Ziel (Nutzvolumen) fuer die Start-Korrektur festhalten -
            # beim Zyklus-Ende ist der Lauf-Kontext ggf. schon gewechselt.
            self._cycle_calcstart_ziel = (
                calcstart_ziel if isinstance(calcstart_ziel, dict) else None
            )
            self._cycle_start_korrektur_aktiv = (
                bool(start_korrektur_aktiv)
                if start_korrektur_aktiv is not None
                else bool(getattr(self.data.config, "start_korrektur_aktiv", True))
            )
            self._cycle_start_korrektur_soll_c = calcstart_soll_c
            self._cycle_feedin_ws = 0.0
            self._cycle_soc_sum_ws = 0.0
            self._cycle_secs = 0.0

        elif not compressor_is_on and self._last_compressor_state and self._cycle_start_time is not None:
            self._finalize_cycle(
                now, temp_dict, calcstart_soll_c=calcstart_soll_c,
                calcstart_ziel=self._cycle_calcstart_ziel,
                start_korrektur_aktiv=start_korrektur_aktiv,
            )

        # Zapfung erkennen (nur bei ausgeschaltetem Kompressor)
        if not compressor_is_on:
            self._detect_usage(
                now, temp_dict, legionellen_end_time=legionellen_end_time
            )

        self._last_compressor_state = compressor_is_on
        # Komfort-Verletzung erkennen (Punkt B) + blinde Zeiten
        # (rueckwaerts gelernt, 12.12.2026): klassisch nur bei
        # ausgeschaltetem Kompressor, zusaetzlich blinde Episoden
        # (laufend 11-19 Uhr / Sperre 19-22 Uhr) getrennt gezaehlt.
        t_oben_aktuell = temp_dict.get("oben")
        if t_oben_aktuell is not None:
            h = now.hour
            # Konsistenz: Nachtsperre aus der Config (sicherheit.*),
            # vom Aufrufer uebergeben. Fallback 19-8 fuer Aufrufer ohne
            # diese Werte (Tests/Simulation).
            _ns_start = 19 if nachtsperre_start is None else int(nachtsperre_start)
            _ns_ende = 8 if nachtsperre_ende is None else int(nachtsperre_ende)
            if _ns_start <= _ns_ende:
                nachtsperre = _ns_start <= h < _ns_ende
            else:
                nachtsperre = h >= _ns_start or h < _ns_ende
            self._detect_komfort_verletzung(
                now, t_oben_aktuell, nachtsperre_aktiv=nachtsperre,
                grenz_c=self._komfort_grenz_c, temp_dict=temp_dict,
                kompressor_ein=compressor_is_on,
            )

        # Kopie der Temperaturen speichern (nicht die Referenz auf
        # das temp_dict von außen, um unerwartete Aenderungen zu vermeiden)
        self._last_temps = dict(temp_dict)
        self._last_temp_time = now

        # Prio-1-Fix: Tages-Akkumulatoren regelmaessig persistieren (alle
        # 5 min, monoton gedrosselt) - sonst gehen sie bei einem Neustart
        # komplett verloren (s. _sichere_tages_akkumulatoren).
        self._sichere_tages_akkumulatoren()

    # ── Heizzyklus auswerten ───────────────────────────────

    def _bilanziere_vortag(self, tag: str) -> None:
        """Bildet die Tagesbilanz des VORTAGES und speichert sie.

        Der Haushaltsverbrauch eines Tages ist die ERZEUGTE Energie minus
        die EINSPEISUNG. Die Differenz ist der Verbrauch von Haus und
        Batterie - also genau das, was die Legionellen-Tageswahl braucht:
        ein Tag mit viel Ertrag ist nutzlos, wenn der Haushalt an diesem
        Tag mehr zieht als die PV hergibt.

        Ein Tag mit weniger als 5 Minuten Messdauer wird verworfen: dann
        waere die Bilanz nur ein Ausschnitt des Tages und wuerde den
        Verbrauch unterschaetzen.
        """
        # BUGFIX (21.10.2026): Der Hausverbrauch wird direkt aus der
        # Wechselrichterbilanz akkumuliert
        #   hausverbrauch = acpower - feedin - batPower
        # (inkl. Nachtverbrauch und Batterie). Die frueher genutzte
        # Differenz Erzeugung - Einspeisung erfasste nur den
        # Sonnentag: gemessen 5200 statt 9600 Wh/Tag, weil die
        # naechtlichen 4400 Wh fehlten.
        #
        # Reicht der Tag nicht fuer eine Bilanz, wird er verworfen
        # (lieber keine Zahl als eine falsche).
        if self._day_haus_wh <= 0:
            # Kein Hausverbrauch gemessen - der Tag taugt nicht.
            return
        if self._day_mess_secs < 300:
            # Weniger als 5 Minuten Messdauer: die Bilanz waere nur
            # ein Ausschnitt des Tages und wuerde den Verbrauch
            # unterschaetzen.
            return
        verbrauch = self._day_haus_wh
        self.data.tages_haushalt.append({
            "ts": tag,
            "verbrauch_wh": round(verbrauch, 1),
            "saison": self._saison_von_datum(tag),
        })
        # Historie begrenzen (die Medianberechnung nutzt die letzten
        # Wochen; aeltere Eintraege bringen nichts).
        max_eintraege = 120
        if len(self.data.tages_haushalt) > max_eintraege:
            self.data.tages_haushalt = self.data.tages_haushalt[-max_eintraege:]
        # force=True: Tages-Ereignis. Ein nicht-erzwungenes _save() koennte
        # im 1-s-Koaleszenzfenster nach dem Tageswechsel-Sync des
        # Tagesakkumulator-Speichers verschluckt werden - die Bilanz
        # gaenge dann beim Neustart verloren.
        self._save(force=True)

    def _erfasse_stunden_abweichung(self, now: datetime,
                                     forecast_hourly_wh: Dict[int, float],
                                     erzeugung_w: float, dt_secs: float):
        """Sammelt die stuendliche Prognose-Abweichung.

        BUGFIX (21.10.2026): Fuellt `data.forecast_hourly_deviations`, das
        seit Anlage existierte, aber nie befuellt wurde - und nutzt damit
        den bis dahin toten Parameter `forecast_hourly_wh`.

        Einheit: `forecast_hourly_wh` enthaelt die Stundenprognose bereits
        in WATT (der Aufrufer `priority_control_logic` rechnet
        W/m2 x Flaeche -> W, und dieselben Watt-Werte steuern PV-Fenster und
        Regeln). Die Energie folgt daher direkt aus Watt x Zeitanteil -
        eine zweite Multiplikation mit der Flaeche wuerde die Prognose um
        den Flaechenfaktor (hier 10) aufblaehen. Live-Befund 09.12.2026:
        Stunde 14 mit 159 W/m2 wurde als 16048 Wh gebucht statt ~1605 Wh,
        alle Stunden-Korrekturfaktoren klemmten auf 0,2.

        Je Stunde werden die Intervalle SUMMIERT (Nr. 6):
            actual   = erzeugte Energie dieser Stunde (Wh, Summe)
            forecast = erwartete Energie dieser Stunde (Wh, Summe)
        Die Abweichung (actual - forecast) zeigt, OB und WIE
        stark die Prognose danebenliegt. Frueher wurde ein EWMA ueber
        die 10-s-Intervallenergien gebildet - das Verhaeltnis
        actual/forecast stimmte naeherungsweise, aber der Absolutwert
        war keine Stundenenergie.

        Wichtig: Die Stundenwerte werden pro Kalendertag getrennt
        gesammelt (Schluessel "YYYY-MM-DD-HH"), damit der Vergleich
        taeglich neu bewertet wird. Eine alte Prognose vom Vortag darf
        nicht in die heutige Bewertung einlaufen.

        Nur Stunden MIT Prognose werden erfasst - Nachtstunden ohne
        Prognose (0 W) wuerden sonst als "Prognose daneben" zaehlen.
        """
        stunde = now.hour
        watt = forecast_hourly_wh.get(stunde)
        if watt is None:
            return
        try:
            watt = float(watt)
        except (TypeError, ValueError):
            return
        if watt <= 0:
            return
        # Prognose-Wh dieser Stunde: Watt (bereits Flaeche eingerechnet)
        # x Zeitanteil. KEINE weitere Flaechen-Multiplikation.
        forecast_wh = watt * (dt_secs / 3600.0)
        actual_wh = max(erzeugung_w, 0.0) * dt_secs / 3600.0
        schluessel = f"{now.strftime('%Y-%m-%d')}-{stunde:02d}"
        alt = self.data.forecast_hourly_deviations.get(schluessel)
        if alt and alt.get("n"):
            # Nr. 6: Summieren statt EWMA. Altbestand (EWMA-Werte ohne
            # Summenfelder) wird als Basis uebernommen: forecast/actual
            # als bisherige Summe interpretieren (n-fach zurueckgewichtet
            # ist nicht moeglich - die Quotienten bleiben brauchbar).
            forecast_wh = float(alt.get("forecast", forecast_wh)) + forecast_wh
            actual_wh = float(alt.get("actual", actual_wh)) + actual_wh
            n = int(alt.get("n", 0)) + 1
        else:
            n = 1
        self.data.forecast_hourly_deviations[schluessel] = {
            "forecast": round(forecast_wh, 2),
            "actual": round(actual_wh, 2),
            "deviation": round(actual_wh - forecast_wh, 2),
            "n": n,
        }
        # Alte Eintraege verwerfen: die Auswertung interessiert nur die
        # letzten Tage, sonst waechst die Datei unbegrenzt.
        grenze = (now - timedelta(days=14)).strftime("%Y-%m-%d")
        if len(self.data.forecast_hourly_deviations) > 24 * 14 * 2:
            self.data.forecast_hourly_deviations = {
                k: v for k, v in self.data.forecast_hourly_deviations.items()
                if k[:10] >= grenze
            }

    def _kalibriere_forecast(self, now: datetime, heute: str,
                             forecast_today_wh_qm: Optional[float]):
        """Taegliche Kalibrierung (ab config.forecast_kalibrierung_ab_stunde, einmal pro Tag).

        Verhaeltnis der TATSACHLICH ERZEUGTEN Energie (Wh, aus `acpower`
        integriert) zur Tagesprognose (Wh/m2 mal Arrayflaeche) als EWMA
        (alpha=config.forecast_ewma_alpha), geklemmt auf
        config.forecast_ratio_min..config_ratio_max.

        Wichtig: als Zaehler dient die Erzeugung, NICHT die Netzeinspeisung.
        Mit dem Export im Zaehler war der Quotient fachlich
        ``1 - Hausanteil an der PV`` und lag dadurch dauerhaft unter 1
        (beobachtet x0,62). Die Prognose wurde also nicht am
        Hausverbrauch kalibriert, sondern systematisch zu pessimistisch
        bewertet - CalcStart wartete daraufhin zu lange.
        """
        cfg = self.data.config
        if self._kalibriert_datum == heute or now.hour < cfg.forecast_kalibrierung_ab_stunde:
            return
        self._kalibriert_datum = heute
        # Forecast-Werte werden an der Integrationsgrenze ausdrücklich
        # normalisiert. Keine Größen-Heuristik: 50 Wh/m² sind ein gültiger
        # niedriger Tageswert und dürfen nicht zu 50.000 Wh/m² werden.
        # Einheiten: Der Aufrufer (priority_control_logic) liefert die
        # HEUTE-Prognose bereits normalisiert in Wh/m2. Hier wird sie
        # deshalb NICHT erneut umgerechnet.
        #
        # Bug (2026-09): value_unit="wh_m2" las einen bereits in Wh/m2
        # liegenden Wert als kWh/m2. 5060 Wh/m2 wurden so zu "5.06 Wh/m2"
        # und lagen immer unter der 1000-Wh/m2-Schranke. Folge: keine
        # Kalibrierung, Faktor dauerhaft x1 und "samples 0/3" in der WebApp.
        if forecast_today_wh_qm is None or forecast_today_wh_qm < 1000:
            logging.info("Learning: Kalibrierung uebersprungen "
                         "(keine brauchbare Tagesprognose)")
            return
        if self._day_pv_wh <= 50:
            logging.info("Learning: Kalibrierung uebersprungen "
                         "(zu wenig PV-Erzeugungsdaten heute)")
            return
        # Einheiten: _day_pv_wh ist Wh (ERZEUGTE Energie aus acpower),
        # forecast_today_wh_qm ist Wh/m2. Fuer einen Quotienten wird die
        # Prognose mit der Arrayflaeche in Wh umgerechnet. Ohne das war
        # der Quotient um die Flaeche (~10x) zu gross und klemmte im
        # Testlauf dauerhaft am forecast_ratio_max.
        flaeche_qm = float(getattr(cfg, "pv_array_size_qm", 0.0) or 0.0)
        prognose_wh = float(forecast_today_wh_qm) * flaeche_qm
        if prognose_wh <= 0:
            logging.info("Learning: Kalibrierung uebersprungen "
                         "(keine PV-Arrayflaeche konfiguriert)")
            return
        ratio = max(cfg.forecast_ratio_min, min(
            cfg.forecast_ratio_max, self._day_pv_wh / prognose_wh))
        alpha = cfg.forecast_ewma_alpha
        n = self.data.forecast_ratio_samples + 1
        self.data.forecast_ratio = (
            round(ratio, 3) if n <= 1
            else round(self.data.forecast_ratio * (1 - alpha) + ratio * alpha, 3))
        self.data.forecast_ratio_samples = n
        self._save()
        logging.info(
            f"Learning: Forecast-Kalibrierung {heute}: Erzeugung "
            f"{self._day_pv_wh:.0f}Wh (Einspeisung {self._day_surplus_wh:.0f}Wh) "
            f"/ Prognose {prognose_wh:.0f}Wh ({forecast_today_wh_qm:.0f}Wh/m2 x "
            f"{flaeche_qm:.0f}m2) -> Faktor "
            f"{self.data.forecast_ratio:.2f} (n={n})")

    def _kalibriere_speichermodell(self, start, end, start_temps, end_temps):
        """Online-Kalibrierung des Speichermodells (Nr. 5).

        Simuliert den abgeschlossenen Zyklus mit dem kalibrierten
        Modell und vergleicht den Mitteltemperatur-Anstieg mit der
        Messung. Der Quotient (gemessen/simuliert) geht als EWMA in
        ``speicher_leistung_faktor`` ein (geklammert 0.5..1.8). Der
        Faktor wird in ``regel_helpers._etappen_heizzeit_h`` auf die
        Heizleistung angewendet - so lernt das physikalische Modell
        aus dem Betrieb statt nur die Raten-EWMA.
        """
        try:
            from thermal_modell import Speicher, SpeicherParameter
        except ImportError:
            return
        try:
            su = float(start_temps.get("unten"))
            sm = float(start_temps.get("mittig"))
            so = float(start_temps.get("oben"))
            eu = float(end_temps.get("unten"))
            em = float(end_temps.get("mittig"))
            eo = float(end_temps.get("oben"))
        except (TypeError, ValueError, AttributeError):
            return
        dauer_h = (end - start).total_seconds() / 3600.0
        if dauer_h <= 0:
            return
        # Gemessener (kapazitaetsgewichteter) Anstieg.
        ist_start = (su * 0.28 + sm * 0.34 + so * 0.38)
        ist_ende = (eu * 0.28 + em * 0.34 + eo * 0.38)
        delta_ist = ist_ende - ist_start
        if delta_ist < 0.5:
            return
        parameter = SpeicherParameter.gemessen_oktober_2026()
        speicher = Speicher(parameter, start_unten=su, start_mitte=sm,
                            start_oben=so)
        minuten = 0.0
        schritt_s = 900.0
        while minuten < dauer_h * 60.0:
            speicher.schritt(schritt_s, kompressor_ein=True)
            minuten += schritt_s / 60.0
        sim_start = ist_start
        sim_ende = speicher.mitteltemperatur
        delta_sim = sim_ende - sim_start
        if delta_sim <= 0.1:
            return
        quotient = delta_ist / delta_sim
        quotient = max(0.5, min(1.8, quotient))
        alpha = 0.15
        alt = float(self.data.speicher_leistung_faktor or 1.0)
        if int(self.data.speicher_leistung_samples or 0) <= 0:
            neu = quotient
        else:
            neu = alt * (1.0 - alpha) + quotient * alpha
        neu = max(0.5, min(1.8, neu))
        self.data.speicher_leistung_faktor = round(neu, 3)
        self.data.speicher_leistung_samples = int(
            self.data.speicher_leistung_samples or 0) + 1
        logging.info(
            "Speichermodell-Kalibrierung: gemessen %+.1fK, simuliert "
            "%+.1fK -> Faktor %.3f (n=%d)",
            delta_ist, delta_sim, neu, self.data.speicher_leistung_samples)

    def _finalize_cycle(self, now: datetime, temp_dict: Dict[str, Optional[float]],
                        calcstart_soll_c: Optional[float] = None,
                        calcstart_ziel: Optional[Dict[str, Any]] = None,
                        start_korrektur_aktiv: Optional[bool] = None):
        """Wertet einen abgeschlossenen Heizzyklus aus."""
        if self._cycle_start_time is None or self._cycle_start_temps is None:
            return

        start = self._cycle_start_time
        end = now
        duration_min = (end - start).total_seconds() / 60.0

        if duration_min < 5:
            self._cycle_start_time = None
            self._cycle_start_korrektur_aktiv = None
            self._cycle_start_korrektur_soll_c = None
            return

        # Robustifizierung: Fehlende Sensorwerte NICHT als 0.0 C
        # interpretieren. Ein fehlender Fuehler am Start/Ende ist kein
        # Messwert - der Zyklus wird protokolliert, zaehlt aber nicht
        # zur Rate (keine 0-C-Kunstzyklen mit unendlicher Rate).
        _s_unten = self._cycle_start_temps.get("unten")
        _e_unten = temp_dict.get("unten")
        _s_mitte = self._cycle_start_temps.get("mittig")
        _e_mitte = temp_dict.get("mittig")
        sensor_ok = all(
            isinstance(v, (int, float)) and not isinstance(v, bool)
            for v in (_s_unten, _e_unten, _s_mitte, _e_mitte)
        )
        # sensor_ok garantiert numerische Werte - mypy kann das aus dem
        # any()-Check nicht ableiten, daher explizit auf float verengt.
        start_unten = float(_s_unten) if sensor_ok and _s_unten is not None else 0.0
        end_unten = float(_e_unten) if sensor_ok and _e_unten is not None else 0.0
        start_mitte = float(_s_mitte) if sensor_ok and _s_mitte is not None else 0.0
        end_mitte = float(_e_mitte) if sensor_ok and _e_mitte is not None else 0.0

        delta_unten = max(0.1, end_unten - start_unten)
        delta_mitte = max(0.1, end_mitte - start_mitte)

        rate_unten = delta_unten / (duration_min / 60.0)
        rate_gesamt = delta_mitte / (duration_min / 60.0)
        season = _get_season(end.month)

        # Quellen-Attribution: Mittelwerte aus den Zyklus-Akkumulatoren
        avg_feedin = (self._cycle_feedin_ws / self._cycle_secs
                      if self._cycle_secs > 0 else None)
        avg_soc = (self._cycle_soc_sum_ws / self._cycle_secs
                   if self._cycle_secs > 0 else None)
        quelle = "gemischt"
        if avg_feedin is not None:
            if avg_feedin >= 400.0:
                quelle = "pv"
            elif avg_soc is not None and avg_soc >= 90.0 and avg_feedin >= -50.0:
                quelle = "batterie"
            elif avg_feedin < -50.0:
                quelle = "netz"
        elif avg_soc is not None and avg_soc >= 90.0:
            quelle = "batterie"

        # Zaehlwert-Entscheidung wird weiter unten (nach Sensor-/Laufzeit-
        # Gate) getroffen; hier vorlaeufig False, unten korrigiert. Das
        # Dataclass-Feld macht die Diagnose (Prio 2) ehrlich: Nur
        # zaehlfaehige Zyklen fliessen in Residuen/Vergleiche ein.
        cycle = HeatingCycle(
            start_time=start.isoformat(),
            end_time=end.isoformat(),
            start_temp_unten=round(start_unten, 1),
            end_temp_unten=round(end_unten, 1),
            start_temp_mitte=round(start_mitte, 1),
            end_temp_mitte=round(end_mitte, 1),
            duration_min=round(duration_min, 1),
            rate_unten_c_h=round(rate_unten, 2),
            rate_gesamt_c_h=round(rate_gesamt, 2),
            season=season,
            avg_feedin_watt=round(avg_feedin, 0) if avg_feedin is not None else None,
            avg_soc=round(avg_soc, 1) if avg_soc is not None else None,
            quelle=quelle,
            zaehlfaehig=False,
        )

        self.data.cycles.append(asdict(cycle))

        # Laufzeit je Quelle + Zu-frueh-Pruefung vormerken (Nicht-PV only)
        self.data.runtime_by_quelle_sec[quelle] = round(
            self.data.runtime_by_quelle_sec.get(quelle, 0.0)
            + self._cycle_secs, 1)
        if quelle != "pv":
            self._pending_zu_frueh.append(
                {"ende": end.isoformat(), "verpasste_wh": 0.0})
        self._cycle_feedin_ws = 0.0
        self._cycle_soc_sum_ws = 0.0
        self._cycle_secs = 0.0
        if len(self.data.cycles) > self.data.config.max_cycles:
            self.data.cycles = self.data.cycles[-self.data.config.max_cycles:]

        # Saisonale Heizrate: exponentiell geglaetteter Mittelwert (EWMA,
        # alpha=0.10) statt kumulativer Mittelwert - reagiert auf
        # Jahreszeit/Sensoraenderungen, statt fuer immer am alten Wert zu kleben.
        #
        # NUR aus repräsentativen Zyklen lernen: kurze Läufe messen die
        # lokale Reaktion des unteren Knotens. Ueber sie gemittelt ergab sich
        # im Log 18.09.-01.10.2026 eine Rate von 13,86 K/h gegenueber einer
        # nachhaltigen Rate von 4,73 K/h - der Startvorlauf des CalcStart
        # war dadurch rund zwei Drittel zu kurz (Belege: "brauche 1.1h" bei
        # physikalisch noetigen 3,96 h am 28.09., sowie "ZU SPAET!" am 30.09.).
        hr = self.data.heat_rates.get(season, {"avg": 3.0, "count": 0})
        lern_min = float(getattr(self.data.config, "heating_rate_lern_min_minuten", 0.0))
        rate_max = float(getattr(self.data.config, "heating_rate_max_c_h", 0.0))
        # BEFUND 18.10.2026: `delta_unten` wird oben auf 0,1 K geklemmt, damit
        # die Zyklus-Rate nie 0 wird. Ein Zyklus, in dem der Fuehler NICHT
        # gestiegen ist (Zapfung waehrend des Laufs, Abkuehlphase), wurde damit
        # als "0,54 C/h" bzw. "0,0 C/h" gezaehlt und zog das Lernmittel nach
        # unten: Im Betriebslog 14.09.-18.10.2026 standen 11-min-Zyklen mit
        # 0,54 C/h bei fallender Temperatur und ein 1215-min-"Zyklus" mit
        # 0,0 C/h. Bei alpha=0,1 senkt ein solcher Eintrag den Mittelwert um
        # 10 % - die Planungsrate (Heizplan) ist aber die Grundlage des
        # gesamten CalcStart-Fahrplans.
        anstieg_k = end_unten - start_unten
        min_anstieg = float(
            getattr(self.data.config, "heating_rate_min_anstieg_k", 0.5))
        lang_genug = duration_min >= lern_min if lern_min > 0 else True
        gewaermt = anstieg_k >= max(min_anstieg, 0.0)
        # Robustifizierung: Zapfung WAEHREND des Zyklus schliesst ihn
        # vom Raten- und Modelllernen aus (der Temperaturverlauf ist
        # dann kein reiner Heizvorgang mehr).
        zapfung_waehrend = False
        try:
            for _ev in self.data.usage_events:
                if not _ev.get("plausibel", True):
                    continue
                _ts = self._parse_ts(_ev.get("timestamp"))
                if _ts is not None and start <= _ts <= end:
                    zapfung_waehrend = True
                    break
        except Exception:
            zapfung_waehrend = False
        zaehlwert = bool(sensor_ok and lang_genug and gewaermt
                         and not zapfung_waehrend)
        # Prio 2: Entscheidung im persistierten Zyklus festhalten, damit
        # die Diagnose (get_lernstand_drift) nur zaehlfaehige Zyklen
        # vergleicht - Kurzzlaeufe/Kunstwerte (0,03 / 16,53 C/h im Live-
        # Bestand) verfaelschen sonst Residuen und Mittelwerte.
        if self.data.cycles:
            self.data.cycles[-1]["zaehlfaehig"] = bool(zaehlwert)
        if not zaehlwert:
            # Zyklus wird weiter protokolliert, zaehlt aber nicht zur Rate.
            new_avg, count = hr.get("avg", 3.0), hr.get("count", 0)
            if not sensor_ok:
                grund = ", Sensor fehlt (keine Rate aus Kunstwerten)"
            elif zapfung_waehrend:
                grund = ", Zapfung waehrend des Zyklus"
            elif not lang_genug:
                grund = ", zu kurz fuer die Rate"
            elif anstieg_k <= 0:
                grund = f", keine Aufwaermung (unten {anstieg_k:+.1f}K)"
            else:
                grund = f", Anstieg {anstieg_k:.1f}K < {min_anstieg:.1f}K"
        else:
            grund = ""
            rate_fuer_lernen = rate_unten
            gekappt = False
            if rate_max > 0 and rate_fuer_lernen > rate_max:
                rate_fuer_lernen = rate_max
                gekappt = True
            count = hr.get("count", 0) + 1
            if count <= 1:
                # Robustifizierung: Erster Sample nur gedaempft uebernehmen
                # (50 % Default + 50 % Messung) statt 100 % Rohwert - ein
                # einzelner Ausreisser-Zyklus darf die Saisonrate nicht
                # sofort auf seinen Wert ziehen.
                new_avg = 0.5 * RATE_DEFAULT_UNTEN_C_H + 0.5 * rate_fuer_lernen
            else:
                alpha_hr = self.data.config.heating_rate_ewma_alpha
                _alt = float(hr.get("avg", RATE_DEFAULT_UNTEN_C_H) or RATE_DEFAULT_UNTEN_C_H)
                # Sprungbegrenzung: Zielwert je Zyklus auf +/-20 % des
                # bisherigen Werts klemmen, bevor die EWMA ihn mittelt.
                _ziel = max(_alt * 0.8, min(_alt * 1.2, rate_fuer_lernen))
                new_avg = _alt * (1.0 - alpha_hr) + _ziel * alpha_hr
            if gekappt:
                logging.info(
                    "Heizrate auf %.1f C/h gekappt (Zyklus meldete %.1f C/h) - "
                    "lokaler Knoten, nicht der ganze Speicher",
                    rate_max, rate_unten,
                )
        _alt_hr = self.data.heat_rates.get(season, {}) or {}
        self.data.heat_rates[season] = {
            "avg": round(new_avg, 3),
            "count": count,
            # Nr. 5: Mitten-Felder des Vorzyklus erhalten (werden unten
            # ggf. fortgeschrieben) - sonst gehen sie bei jedem Zyklus
            # verloren und count_mitte zaehlt immer neu ab 1.
            **{k: _alt_hr[k] for k in ("avg_mitte", "count_mitte")
               if k in _alt_hr},
        }
        # Nr. 5: Mitten-Rate getrennt lernen (statt starr avg*0.67).
        # Gleiche Gate-Regeln (lang genug + Anstieg), eigener EWMA.
        # WICHTIG: Aus dem AKTUELLEN Dict lesen (mit avg_mitte aus dem
        # letzten Zyklus), nicht aus dem gerade frisch geschriebenen
        # Basis-Dict - sonst zaehlt count_mitte jeden Zyklus neu ab 1.
        try:
            hr_m = dict(self.data.heat_rates.get(season, {}) or {})
            anstieg_mitte_k = end_mitte - start_mitte
            if lang_genug and anstieg_mitte_k >= max(min_anstieg, 0.0) \
                    and rate_gesamt > 0:
                rate_m = rate_gesamt
                if rate_max > 0 and rate_m > rate_max:
                    rate_m = rate_max
                cnt_m = int(hr_m.get("count_mitte", 0) or 0) + 1
                avg_m_alt = hr_m.get("avg_mitte")
                if cnt_m <= 1 or not isinstance(avg_m_alt, (int, float)):
                    # Wie unten-Rate: erster Sample gedaempft uebernehmen.
                    avg_m_neu = 0.5 * RATE_DEFAULT_GESAMT_C_H + 0.5 * rate_m
                else:
                    _a = self.data.config.heating_rate_ewma_alpha
                    _alt_m = float(avg_m_alt)
                    _ziel_m = max(_alt_m * 0.8, min(_alt_m * 1.2, rate_m))
                    avg_m_neu = _alt_m * (1.0 - _a) + _ziel_m * _a
                hr_m["avg_mitte"] = round(avg_m_neu, 3)
                hr_m["count_mitte"] = cnt_m
                self.data.heat_rates[season] = hr_m
        except Exception:  # Lernen darf den Zyklus nie brechen.
            pass
        # Nr. 5: Online-Kalibrierung des Speichermodells (Skalierungs-
        # faktor auf die Heizleistung) aus dem Vorhersagefehler.
        # Nur bei zaehlwert-Zyklen mit allen drei Fuehlern; der Faktor
        # wird von _etappen_heizzeit_h (regel_helpers) angewendet.
        try:
            if zaehlwert:
                self._kalibriere_speichermodell(
                    start, end, self._cycle_start_temps or {}, temp_dict)
        except Exception:
            pass
        # Heizraten-Verlauf (12/2026): Basis/Snapshot + Verschlechterungs-
        # Fruehwarnung (Hysterese) NACH dem EWMA-Update, nur bei zaehlwert-
        # Zyklen (gleiche Gates wie die Rate selbst). Fehler hier duerfen den
        # Abschluss nie brechen - die _save unten persistiert alles zusammen.
        try:
            if zaehlwert:
                self._aktualisiere_heizrate_basis_und_snapshot(end, season)
                self._pruefe_heizrate_warnung(season)
        except Exception:
            pass

        self._save(force=True)
        logging.info(
            f"Learning: Heizzyklus - {duration_min:.0f}min, "
            f"unten {start_unten:.1f}->{end_unten:.1f}C = {rate_unten:.2f}C/h "
            f"({season}, MW={new_avg:.2f}, n={count}" + grund + ")"
        )

        # Start-Korrektur: Ziel-Verfehlung / Zu-frueh zaehlen (nicht lernend).
        self._vermerke_startkorrektur(
            now, start, temp_dict, calcstart_soll_c=calcstart_soll_c,
            calcstart_ziel=calcstart_ziel,
            start_korrektur_aktiv=start_korrektur_aktiv,
        )

        self._cycle_start_time = None
        self._cycle_start_temps = None
        self._cycle_start_regel = None
        self._cycle_calcstart_ziel = None
        self._cycle_start_korrektur_aktiv = None
        self._cycle_start_korrektur_soll_c = None

    # ── Start-Korrektur (Ziel-Verfehlung / Zu-frueh) ───────

    def _zapfung_in_naehe(self, start: datetime) -> bool:
        """True, wenn im Schutzfenster VOR ``start`` eine plausible Zapfung lag.

        Dann darf der abgeschlossene Zyklus NICHT als Ziel-Verfehlung zaehlen -
        sonst verfrueht eine (ungewoehnliche) Zapfung den naechsten Start ueber
        Stunden, obwohl gar kein systematischer Fehlstart vorlag.
        """
        try:
            schutz = float(
                getattr(self.data.config, "start_korrektur_zapf_schutz_min", 0.0)
                or 0.0
            )
        except (TypeError, ValueError):
            schutz = 0.0
        if schutz <= 0:
            return False
        grenze = start - timedelta(minutes=schutz)
        for e in reversed(self.data.usage_events):
            # Nur PLAUSIBLE Zapfungen zaehlen (Sensorrauschen/langsames
            # Abkuehlen darf den Schutz nicht ausloesen).
            if not e.get("plausibel", True):
                continue
            ts = self._parse_ts(e.get("timestamp"))
            if ts is None:
                continue
            if grenze <= ts <= start:
                return True
            if ts < grenze:
                break
        return False

    def _vermerke_startkorrektur(self, now: datetime, start: datetime,
                                 temp_dict: Dict[str, Optional[float]],
                                 calcstart_soll_c: Optional[float] = None,
                                 calcstart_ziel: Optional[Dict[str, Any]] = None,
                                 start_korrektur_aktiv: Optional[bool] = None):
        """EWMA-Start-Korrektur je Tagtyp UND Etappe (Mittag/Abend).

        Aus der Temperaturabweichung am Zyklus-Ende wird ueber die gelernte
        Heizrate ein Minuten-Vorschlag berechnet und per EWMA geglaettet. Alle
        DREI Fuehler gehen ein (der kaelteste entscheidet). Nur CalcStart-Laeufe
        zaehlen; die Etappe wird aus dem Regelnamen abgeleitet. Nach
        Inaktivitaet oder Saisonwechsel wird zurueckgesetzt (#2).

        Fuer konfigurierte Etappen gilt das ETAPPEN-Ziel (Nutzvolumen, z. B.
        Abend 120 l ab 40 C) - siehe unten (Review 14.12.2026).
        """
        cfg = self.data.config
        # Flag und Ziel wurden beim Zyklusstart erfasst. Sondermodi pausieren
        # die Start-Korrektur. Ein Modus- oder Zielwechsel waehrend des Laufs
        # macht die Bewertung fuer diesen Zyklus ungueltig.
        if self._cycle_start_korrektur_aktiv is False:
            return
        if start_korrektur_aktiv is None:
            start_korrektur_aktiv = getattr(cfg, "start_korrektur_aktiv", True)
        if (
            self._cycle_start_korrektur_aktiv is not None
            and start_korrektur_aktiv != self._cycle_start_korrektur_aktiv
        ):
            return
        if (
            self._cycle_start_korrektur_soll_c is not None
            and calcstart_soll_c != self._cycle_start_korrektur_soll_c
        ):
            return
        if not getattr(cfg, "start_korrektur_aktiv", True):
            return
        if calcstart_soll_c is None:
            return
        # Nur CalcStart-Laeufe zaehlen. Legionellen-/PV-/Netz-/Batterie-Laeufe
        # heizen legitim auf 48-65 C (bzw. enden kalt) und wuerden sonst als
        # "zu frueh" oder als Verfehlung den Zaehler verfaelschen.
        regel = (self._cycle_start_regel or "")
        if "calcstart" not in regel.lower():
            return
        # Etappe aus dem Regelnamen ableiten (#3): CalcStart-Mittag / -Abend.
        etappe = "Mittag" if "mittag" in regel.lower() else "Abend"
        try:
            soll = float(calcstart_soll_c)
        except (TypeError, ValueError):
            return
        # Alle drei Fuehler muessen vorliegen - sonst keine Aussage.
        # Explizite Schleife statt any()-Check: mypy verfeinert den Typ so
        # (CI-Fehler learning_engine.py:2072 - float() auf float|None).
        # Zur Laufzeit bleibt das Verhalten identisch.
        werte: List[float] = []
        for k in ("unten", "mittig", "oben"):
            v = temp_dict.get(k)
            if v is None:
                return
            try:
                werte.append(float(v))
            except (TypeError, ValueError):
                return
        min_sensor = min(werte)

        # Schutz: ungewoehnliche Zapfung in der Naehe -> nicht werten.
        if self._zapfung_in_naehe(start):
            return

        toleranz = float(getattr(cfg, "start_korrektur_toleranz_k", 1.0))
        overshoot = float(getattr(cfg, "start_korrektur_overshoot_k", 4.0))
        alpha = float(getattr(cfg, "start_korrektur_ewma_alpha", 0.2))
        max_min = float(getattr(cfg, "start_korrektur_max_min", 45.0))
        max_step = float(getattr(cfg, "start_korrektur_max_step_min", 20.0))
        # Heizrate fuer die Umrechnung Temperaturabweichung -> Minuten.
        try:
            rate = float(self.get_learned_heating_rate(now.month, "unten"))
        except (TypeError, ValueError):
            rate = 0.0
        if rate <= 0.0:
            return

        # Etappen-Ziel (Review 14.12.2026): Konfigurierte Etappen beenden den
        # Lauf an ihrem NUTZVOLUMEN. Vergleicht man danach min(alle drei) mit
        # dem Soll, ist jeder planmaessige Lauf eine "Ziel-Verfehlung" (unten
        # ist am Etappenende regulaer kuehler als 41 C) - die Korrektur lief
        # bis an den +45-min-Anschlag (Betriebslog 13.12.2026: "+43min").
        # Deckt der Lauf das Nutzvolumen, war er planmaessig (beob = 0).
        _ziel_met: Optional[bool] = None
        if isinstance(calcstart_ziel, dict):
            try:
                _nv = float(calcstart_ziel.get("nutzvolumen_l") or 0.0)
            except (TypeError, ValueError):
                _nv = 0.0
            if _nv > 0.0:
                try:
                    from boiler_modell import schaetze_warmwasser
                    _gv = float(
                        calcstart_ziel.get("volumen_l")
                        or DEFAULT_SPEICHER_VOLUMEN_L)
                    _gt = float(calcstart_ziel.get("nutztemp_c") or 40.0)
                    _liter, _ = schaetze_warmwasser(
                        {"unten": temp_dict.get("unten"),
                         "mittig": temp_dict.get("mittig"),
                         "oben": temp_dict.get("oben")},
                        volumen_l=_gv, nutztemp_c=_gt,
                    )
                    _ziel_met = float(_liter) >= _nv
                except Exception:
                    _ziel_met = None

        # Beobachtung (Minuten): + = zu spaet (Start frueher), - = zu frueh.
        if _ziel_met is True:
            beob = 0.0
            grund = "im Zielbereich"
        elif min_sensor < soll - toleranz:
            deficit_k = (soll - toleranz) - min_sensor
            beob = deficit_k / rate * 60.0
            grund = "Ziel-Verfehlung"
        elif min_sensor >= soll + overshoot:
            ueber_k = min_sensor - (soll + overshoot)
            beob = -ueber_k / rate * 60.0
            grund = "zu frueh"
        else:
            # Im Zielbereich: Korrektur sanft zurueck nach 0 ziehen.
            beob = 0.0
            grund = "im Zielbereich"

        # Einzelnen Sprung begrenzen - kein einzelnes Ereignis darf weit springen.
        beob = max(-max_step, min(max_step, beob))

        # Reset nach Inaktivitaet / Saisonwechsel (#2), dann Tagtyp/Bucket.
        self._reset_startkorrektur_if_needed(now)
        tag = "we" if now.weekday() >= 5 else "werk"
        if not isinstance(self.data.start_korrektur, dict):
            self.data.start_korrektur = {
                "werk": {"Mittag": 0.0, "Abend": 0.0},
                "we": {"Mittag": 0.0, "Abend": 0.0}}
        eintrag = self.data.start_korrektur.get(tag)
        if not isinstance(eintrag, dict):
            # Alte Float-Form -> Etappen-Form migrieren (beide Etappen gleich).
            try:
                v = float(eintrag or 0.0)
            except (TypeError, ValueError):
                v = 0.0
            eintrag = {"Mittag": v, "Abend": v}
            self.data.start_korrektur[tag] = eintrag
        try:
            alt = float(eintrag.get(etappe, 0.0) or 0.0)
        except (TypeError, ValueError):
            alt = 0.0
        # EWMA-Glaettung, danach hart klemmen (kein Ueberschiessen).
        neu = alt * (1.0 - alpha) + beob * alpha
        neu = max(-max_min, min(max_min, neu))
        eintrag[etappe] = neu
        # Letzten Zyklus + Saison merken (#2).
        self.data.start_korrektur_last = now.isoformat()
        self.data.start_korrektur_season = _get_season(now.month)
        logging.info(
            "Start-Korrektur: %s (%s/%s) - kaelster Fuehler %.1fC, Soll %.1fC, "
            "Beobachtung %+.1f min -> EWMA %+.1f min",
            grund, tag, etappe, min_sensor, soll, beob, neu,
        )
        # GESCHIEBEN: Der Zyklus-Abschluss hat weiter oben bereits mit
        # force=True gespeichert - ein nicht erzwungenes _save() wuerde im
        # 1-Sekunden-Koaleszenzfenster verschluckt und der Wert ginge beim
        # Neustart verloren. Ereignisse sind selten (einmal je Zyklus-Ende).
        self._save(force=True)

    def _setze_startkorrektur_zurueck(self):
        """EWMA-Werte aller Tagtyp/Etappen auf 0 setzen (#2)."""
        self.data.start_korrektur = {
            "werk": {"Mittag": 0.0, "Abend": 0.0},
            "we": {"Mittag": 0.0, "Abend": 0.0},
        }
        logging.info(
            "Start-Korrektur: zurueckgesetzt (Inaktivitaet/Saisonwechsel)")

    def _reset_startkorrektur_if_needed(self, now: datetime):
        """Nach Inaktivitaet (N Tage) oder Saisonwechsel auf 0 zuruecksetzen (#2)."""
        cfg = self.data.config
        try:
            reset_tage = int(getattr(cfg, "start_korrektur_reset_tage", 0) or 0)
        except (TypeError, ValueError):
            reset_tage = 0
        saison = _get_season(now.month)
        # Saisonwechsel hat Vorrang (auch bei kurzer Pause).
        if self.data.start_korrektur_season and self.data.start_korrektur_season != saison:
            self._setze_startkorrektur_zurueck()
            return
        # Inaktivitaet: zu viele Tage seit dem letzten CalcStart-Zyklus.
        if reset_tage > 0 and self.data.start_korrektur_last:
            letzter = self._parse_ts(self.data.start_korrektur_last)
            if letzter is not None:
                try:
                    tage = (to_naive(now) - letzter).days
                except (TypeError, ValueError):
                    tage = 0
                if tage > reset_tage:
                    self._setze_startkorrektur_zurueck()

    def _detect_usage(
        self, now: datetime, temp_dict: Dict[str, Optional[float]], legionellen_end_time: Optional[datetime] = None
    ):
        """
        Erkennt Warmwasser-Zapfung durch Temperaturabfall an ALLEN drei
        Fühler (unten kühlt zuerst, mitte folgt, oben zuletzt).
        
        Schwellwerte pro Fühler:
          - unten:  0.5 K (empfindlichster, kühlt zuerst)
          - mitte:  0.8 K
          - oben:   1.5 K (bisheriger Schwellwert)
        
        Ein Ereignis wird erkannt, wenn mindestens EIN Fühler seinen
        Schwellwert überschreitet. Alle drei Abfälle werden gespeichert
        und fließen in die Startzeitenberechnung (CalcStart) ein.
        """
        if not (5 <= now.hour < 23):
            return

        # Legionellen-Filter: Nach Legionellenfahrten kühlt der Boiler ab
        # (Gradient: oben 60°C, unten 45°C). Das darf nicht als Zapfung 
        # interpretiert werden. Filtere abkühlende Phase nach Legionellen.
        if legionellen_end_time is not None:
            try:
                end_naiv = to_naive(legionellen_end_time)
                now_naiv = to_naive(now)
                if (now_naiv - end_naiv).total_seconds() / 3600.0 < 4.0:
                    return
            except (TypeError, ValueError):
                pass

        # Temperaturwerte von aktuell und vorherigem Zyklus
        current = {
            "unten": temp_dict.get("unten"),
            "mittig": temp_dict.get("mittig"),
            "oben": temp_dict.get("oben"),
        }
        previous = {
            "unten": self._last_temps.get("unten") if self._last_temps else None,
            "mittig": self._last_temps.get("mittig") if self._last_temps else None,
            "oben": self._last_temps.get("oben") if self._last_temps else None,
        }

        # Prüfen ob alle benötigten Sensoren Werte liefern
        # BUGFIX (11.2026): Der Guard muss ALLE Sensoren in current UND previous
        # abdecken. Vorher fuehrte ein einzelnes fehlendes ``None`` (z.B.
        # ``current['oben']`` oder ``previous['unten']``) in der
        # ``drops``-/Flanken-Berechnung zu
        # ``TypeError: unsupported operand type(s) for -: 'NoneType' and 'float'``
        # (mypy: ``learning_engine.py:1769 operator``). Ein unvollständiger
        # Sample ist kein Zapf-Ereignis.
        if any(current[s] is None for s in ["unten", "mittig", "oben"]):
            return
        if any(previous[s] is None for s in ["unten", "mittig", "oben"]):
            return

        # Temperaturabfall je Fühler berechnen
        drops = {}
        for sensor in ["unten", "mittig", "oben"]:
            if current[sensor] is not None and previous[sensor] is not None:
                drops[sensor] = previous[sensor] - current[sensor]
            else:
                drops[sensor] = 0.0

        # Schwellwerte pro Fühler
        SCHWELLWENGE = {
            "unten": 0.5,   # kühlt zuerst, niedriger Schwellwert
            "mittig": 0.8,
            "oben": 1.5,    # bester Schwellwert
        }

        # Zapfungs-Verfolgung (Befund 18.10.2026): Einen laufenden Vorgang
        # zuerst weiterverfolgen - waehrend einer Zapfung entstehen weitere
        # Abfaelle, aber kein zweites Ereignis.
        cfg = self.data.config
        dt_min = 0.0
        if isinstance(self._last_temp_time, datetime):
            dt_min = max((now - self._last_temp_time).total_seconds() / 60.0, 0.0)
        if self._pending_usage is not None:
            self._verfolge_usage(now, current, previous, dt_min)
            return

        # Ereignis erkennen: mindestens EIN Fühler ueberschreitet Schwellwert
        if not any(drops[s] >= SCHWELLWENGE[s] for s in drops):
            return

        if self._last_temp_time is None:
            return

        # Ein einziger Zapfvorgang erzeugt ueber mehrere Loop-Samples hinweg
        # viele Temperaturabfaelle. Ohne Entprellung wurden daraus bis zu 17
        # Events und die Lernzeit/-fenster wurden mit einem einzigen Vorgang
        # mehrfach gewichtet. Seit dem Befund vom 18.10.2026 zaehlt das Fenster
        # ab dem ENDE des letzten Vorgangs (vorher ab dessen Beginn) - der
        # laufende Vorgang wird ohnehin verfolgt, der Cooldown schuetzt nur
        # gegen Doppelzaehlung.
        cooldown_s = max(0, int(cfg.usage_event_cooldown_min)) * 60
        if self._last_usage_event_time is not None:
            try:
                seit_event = to_naive(now) - to_naive(self._last_usage_event_time)
                if 0 <= seit_event.total_seconds() < cooldown_s:
                    return
            except (TypeError, ValueError):
                pass

        # Vorgang eroeffnen: Beginn, Ausgangswerte und die erste Flanke.
        self._pending_usage = {
            "start": now,
            "bewegung": now,
            "before": dict(previous),
            "after": dict(current),
            "max_drop": {s: max(0.0, drops.get(s, 0.0)) for s in SCHWELLWENGE},
            #: Abfall, der in der STELLEN Phase entstanden ist - nur er
            #: entscheidet, ob der Vorgang als Zapfung gelernt wird.
            "schnell_drop": {s: max(0.0, drops.get(s, 0.0)) for s in SCHWELLWENGE},
            "max_slope": {
                s: (max(0.0, drops.get(s, 0.0)) / dt_min if dt_min > 0 else 0.0)
                for s in SCHWELLWENGE
            },
        }

    def _verfolge_usage(self, now, current, previous, dt_min):
        """Verfolgt einen laufenden Zapf-Vorgang bis zur Ruhe oder Fenstergrenze.

        Gespeichert wird der maximale Abfall ab Vorgangsbeginn (nicht die Summe
        der Sample-Deltas: der Speicher erholt sich zwischen zwei Zapfungen).
        Angesammelt wird nur in der STELLEN Phase - die Flanke wird aus dem
        Schritt zum VORIGEN Sample gebildet, nicht aus dem kumulierten Abfall:
        sonst wirkte auch langsames Abkuehlen (2 K ueber 20 min) wie ein
        schneller Abfall.
        """
        pend = self._pending_usage
        cfg = self.data.config
        grenze = float(cfg.usage_event_min_slope_k_min)
        for sensor in list(pend["max_drop"]):
            vorher = pend["before"].get(sensor)
            letzter = previous.get(sensor)
            jetzt = current.get(sensor)
            if vorher is None or jetzt is None:
                continue
            abfall = vorher - jetzt
            schritt = 0.0
            if letzter is not None:
                schritt = max(0.0, letzter - jetzt)
            flanke = (schritt / dt_min) if dt_min > 0 else 0.0
            if flanke >= grenze:
                # steile Phase: hier entsteht die Zapfung
                pend["schnell_drop"][sensor] = max(
                    pend["schnell_drop"].get(sensor, 0.0), abfall)
                pend["bewegung"] = now
            if abfall > pend["max_drop"][sensor]:
                # Gesamtabfall seit Vorgangsbeginn (auch die flache Auslauf-
                # phase des Zapfstrahls) - wird protokolliert, nicht bewertet.
                pend["max_drop"][sensor] = abfall
                pend["after"][sensor] = jetzt
            pend["max_slope"][sensor] = max(pend["max_slope"][sensor], flanke)

        ruhe_min = (now - pend["bewegung"]).total_seconds() / 60.0
        alter_min = (now - pend["start"]).total_seconds() / 60.0
        if (ruhe_min >= float(cfg.usage_event_ruhe_min)
                or alter_min >= float(cfg.usage_event_fenster_max_min)):
            self._finalisiere_usage(now)

    def _aktualisiere_zapfmenge_peak(self) -> None:
        """Zapf-Peak als Perzentil der letzten Zapfungen (Prio-1-Fix).

        Frueher war der Peak das Maximum ueber die GESAMTE Historie und
        wuchs nie zurueck: Ein einzelnes extremes Ereignis (Baden +
        Sensorartefakt) erhoehte die Vorhaltung fuer immer. Jetzt wird
        das ``ZAPFMENGE_PEAK_PERZENTIL``-Perzentil (0,90) der letzten
        ``ZAPFMENGE_PEAK_FENSTER`` plausiblen Zapfungen mit bekannter
        Menge genommen - der schlimmste Fall bleibt abgedeckt, ein
        einzelner Ausreisser faellt mit der Zeit heraus.
        """
        mengen = [
            float(e.get("zapfmenge_l", 0.0) or 0.0)
            for e in self.data.usage_events
            if e.get("plausibel", True)
            and isinstance(e.get("zapfmenge_l"), (int, float))
            and not isinstance(e.get("zapfmenge_l"), bool)
            and float(e.get("zapfmenge_l", 0.0) or 0.0) > 0.0
        ]
        if not mengen:
            return
        mengen = sorted(mengen[-ZAPFMENGE_PEAK_FENSTER:])
        idx = int(ZAPFMENGE_PEAK_PERZENTIL * (len(mengen) - 1) + 0.5)
        idx = max(0, min(len(mengen) - 1, idx))
        self.data.learned_zapfmenge_peak_l = round(mengen[idx], 1)

    def _finalisiere_usage(self, now):
        """Legt den verfolgten Vorgang als Ereignis ab und lernt die Zielzeit.

        Gelernt wird nur ein PLAUSIBLER Vorgang (staerkster Abfall UND steilste
        Flanke ueber den Grenzen). Sensorrauschen und das langsame Abkuehlen des
        Speichers werden protokolliert (WebApp/Diagnose), veraendern die
        gelernte Zielzeit aber nicht - vorher waren 26 von 27 Ereignissen
        solche Kleinabfaelle (Betriebslog 14.09.-18.10.2026).
        """
        pend = self._pending_usage
        self._pending_usage = None
        if pend is None:
            return
        cfg = self.data.config
        max_drop = pend["max_drop"]
        schnell_drop = pend.get("schnell_drop", max_drop)
        max_slope = pend["max_slope"]
        gewichte = {"unten": 1.0, "mittig": 0.5, "oben": 0.25}
        drop_gesamt = sum(max_drop.get(s, 0.0) * gewichte[s] for s in gewichte)
        # Geurteilt wird ueber die STELLE Phase: ein 0,5-K-Sprung plus danach
        # 2 K langsames Abkuehlen ergaebe sonst eine "Zapfung" von 2,5 K.
        staerkster = max(schnell_drop.values()) if schnell_drop else 0.0
        steilster = max(max_slope.values()) if max_slope else 0.0
        plausibel = staerkster >= float(cfg.usage_event_min_drop_k)

        def _wert(werte, sensor):
            wert = werte.get(sensor)
            if isinstance(wert, (int, float)) and not isinstance(wert, bool):
                return round(float(wert), 1)
            return 0.0

        # BUGFIX (22.10.2026): Zapfungsmenge schaetzen.
        #
        # Aus dem Abfall des unteren Fuehlers folgt die entnommene
        # Waermemenge:  Q = V * dT / (rho * c_p)
        # Mit dem Speichervolumen V_speicher laesst sich daraus die
        # Zapfmenge bestimmen:
        #     Q_zapf = Q / (rho * c_p * V_speicher)
        # Beispiel (Live-Fall 15.10.2026): 300 l, Abfall 16 K am unteren
        # Fuehler -> ca. 150 l entnommen. Ohne diese Groesse kann die
        # Steuerung das "unten am Abend warm" nicht vorhalten.
        #
        # BEACHTUNG: der untere Fuehler zeigt nur den KALTEN Punkt. Der
        # Abfall dort ist groesser als der Abfall im Mittel des Speichers.
        # Deshalb wird mit einem Faktor 0,5 gerechnet (die Haelfte des
        # Speichers liegt unterhalb des Fuehlers) - das ist die
        # uebliche Naeherung fuer einen Schichtspeicher.
        zapfmenge_l = 0.0
        vol_l = float(getattr(cfg, "speicher_volumen_l", 0.0) or 0.0)
        if vol_l > 0:
            abfall_unten = float(max_drop.get("unten", 0.0) or 0.0)
            if abfall_unten > 0:
                # Waermekapazitaet des Speichers: 1,163 Wh/(l*K)
                waerme_wh = abfall_unten * vol_l * 1.163 * 0.5
                # Prio-1-Fix: Echte Spreizung statt fester 45 K. Das
                # entnommene Wasser verlaesst den Speicher mit der
                # OBEREN Temperatur (Zapfaustritt), das Kaltwasser
                # kommt mit ~10 C zurueck. Bei 42 C Speicher sind das
                # 32 K statt 45 K - die Menge wurde bisher um ~30 %
                # unterschaetzt. Plausibilitaetsband 10..55 K, sonst
                # Fallback auf 45 K (Altverhalten).
                t_oben_vor = pend["before"].get("oben")
                t_oben_vor_f = (
                    float(t_oben_vor)
                    if isinstance(t_oben_vor, (int, float))
                    and not isinstance(t_oben_vor, bool)
                    else None
                )
                delta_t = 45.0
                if t_oben_vor_f is not None:
                    # Konsistenz: Kaltwasser aus der Config (boiler_modell),
                    # synchronisiert in update() - keine zweite Hartkopie.
                    _kalt = float(getattr(cfg, "kaltwasser_c", 10.0) or 10.0)
                    kandidat = t_oben_vor_f - _kalt
                    if 10.0 <= kandidat <= 55.0:
                        delta_t = kandidat
                zapfmenge_l = round(waerme_wh / (1.163 * delta_t), 1)

        event = UsageEvent(
            timestamp=pend["start"].isoformat(),
            temp_before_unten=_wert(pend["before"], "unten"),
            temp_before_mitte=_wert(pend["before"], "mittig"),
            temp_before_oben=_wert(pend["before"], "oben"),
            temp_after_unten=_wert(pend["after"], "unten"),
            temp_after_mitte=_wert(pend["after"], "mittig"),
            temp_after_oben=_wert(pend["after"], "oben"),
            drop_unten_k=_wert(max_drop, "unten"),
            drop_mitte_k=_wert(max_drop, "mittig"),
            drop_oben_k=_wert(max_drop, "oben"),
            drop_gesamt_k=round(drop_gesamt, 2),
            plausibel=plausibel,
            zapfmenge_l=zapfmenge_l,
        )
        self.data.usage_events.append(asdict(event))
        # Cooldown ab dem ENDE des Vorgangs.
        self._last_usage_event_time = now
        if len(self.data.usage_events) > cfg.max_usage_events:
            self.data.usage_events = self.data.usage_events[-cfg.max_usage_events:]
        # Prio-1-Fix: Peak aus den letzten Ereignissen neu berechnen
        # (Perzentil statt monotonem Maximum, s. _aktualisiere_...).
        self._aktualisiere_zapfmenge_peak()

        uhrzeit = pend["start"].strftime("%H:%M")
        dauer_min = (now - pend["start"]).total_seconds() / 60.0
        if not plausibel:
            logging.info(
                f"Learning: Zapfung {uhrzeit} nur protokolliert "
                f"({dauer_min:.0f} min, unten {max_drop.get('unten', 0.0):.1f}K, "
                f"mitte {max_drop.get('mittig', 0.0):.1f}K, "
                f"oben {max_drop.get('oben', 0.0):.1f}K, gew. {drop_gesamt:.2f}K; "
                f"steile Phase nur {staerkster:.1f}K < "
                f"{float(cfg.usage_event_min_drop_k):.1f}K, steilste Flanke "
                f"{steilster:.1f}K/min) -> Zielzeit unveraendert"
            )
            self._save()
            return

        # Nr. 7: Bänder statt Tageshälften. Eine 13-Uhr-Zapfung darf die
        # Abend-Zielzeit nicht Richtung Mittag ziehen (die Fenster-Getter
        # trennen schon 5-12 und 16-24). Mittags-Zapfungen lernen seit
        # 12.12.2026 die EIGENE Mittags-Zielzeit (Band 11-17 Uhr, wie das
        # Blind-Fenster) - CalcStart-Mittag wird damit wie der Abend
        # behandelt (Zielzeit = Zapfzeit - Vorlauf). Reihenfolge wichtig:
        # Das Mittagsband wird ZUERST geprueft, damit eine Zapfung um
        # 11:30 in den Mittag-EWMA geht (nicht in den Morgen-EWMA) und
        # eine um 16:30 in den Mittag (nicht in den Abend) - die Baender
        # morgen (5-12) und mittag (11-17) ueberlappen an den Raendern.
        start_std = pend["start"].hour
        if 16 <= start_std < 17:
            band = "mittag"
        elif 5 <= start_std < 11:
            band = "morgen"
        elif 11 <= start_std < 16:
            band = "mittag"
        elif 17 <= start_std < 24:
            band = "abend"
        else:
            band = None
        if band is None:
            logging.info(
                f"Learning: Zapfung {uhrzeit} ausserhalb aller Zielzeit-Baender "
                f"({start_std} Uhr) nur protokolliert -> keine Zielzeit")
            self._save()
            return
        ist_morgen = band == "morgen"
        ist_mittag = band == "mittag"
        _band_von, _band_bis = {
            "morgen": (5, 11), "mittag": (11, 17), "abend": (17, 24),
        }[band]
        today_str = now.strftime("%Y-%m-%d")
        today_events = [
            e for e in self.data.usage_events
            if e["timestamp"].startswith(today_str)
            and (ts := self._parse_ts(e["timestamp"])) is not None
            and (_band_von <= ts.hour < _band_bis)
            and e.get("plausibel", True)
        ]
        if len(today_events) <= cfg.max_usage_per_half_day:
            hour_f = pend["start"].hour + pend["start"].minute / 60.0
            # EWMA (alpha=0.15): reagiert auf Veraenderungen des
            # Duschverhaltens schneller als ein kumulativer Mittelwert
            if ist_mittag:
                count = self.data.mittag_target_hour_samples + 1
                alt = self.data.learned_mittag_target_hour
                alpha_t = cfg.target_hour_ewma_alpha
                new_target = hour_f if count <= 1 else alt * (1.0 - alpha_t) + hour_f * alpha_t
                self.data.learned_mittag_target_hour = round(new_target, 2)
                self.data.mittag_target_hour_samples = count
                # Tagtyp-getrennt (werk/we) mitlernen, wie beim Abend.
                if pend["start"].weekday() >= 5:
                    _c = self.data.mittag_target_hour_samples_we + 1
                    _a = (hour_f if _c <= 1 else
                          self.data.learned_mittag_target_hour_we * (1.0 - alpha_t)
                          + hour_f * alpha_t)
                    self.data.learned_mittag_target_hour_we = round(_a, 2)
                    self.data.mittag_target_hour_samples_we = _c
                else:
                    _c = self.data.mittag_target_hour_samples_werk + 1
                    _a = (hour_f if _c <= 1 else
                          self.data.learned_mittag_target_hour_werk * (1.0 - alpha_t)
                          + hour_f * alpha_t)
                    self.data.learned_mittag_target_hour_werk = round(_a, 2)
                    self.data.mittag_target_hour_samples_werk = _c
            elif ist_morgen:
                count = self.data.morning_target_hour_samples + 1
                alt = self.data.learned_morning_target_hour
                alpha_t = cfg.target_hour_ewma_alpha
                new_target = hour_f if count <= 1 else alt * (1.0 - alpha_t) + hour_f * alpha_t
                self.data.learned_morning_target_hour = round(new_target, 2)
                self.data.morning_target_hour_samples = count
                # Tagtyp-getrennt (werk/we) mitlernen, wie beim Abend.
                if pend["start"].weekday() >= 5:
                    _c = self.data.morning_target_hour_samples_we + 1
                    _a = (hour_f if _c <= 1 else
                          self.data.learned_morning_target_hour_we * (1.0 - alpha_t)
                          + hour_f * alpha_t)
                    self.data.learned_morning_target_hour_we = round(_a, 2)
                    self.data.morning_target_hour_samples_we = _c
                else:
                    _c = self.data.morning_target_hour_samples_werk + 1
                    _a = (hour_f if _c <= 1 else
                          self.data.learned_morning_target_hour_werk * (1.0 - alpha_t)
                          + hour_f * alpha_t)
                    self.data.learned_morning_target_hour_werk = round(_a, 2)
                    self.data.morning_target_hour_samples_werk = _c
            else:
                count = self.data.target_hour_samples + 1
                alt = self.data.learned_target_hour
                alpha_t = cfg.target_hour_ewma_alpha
                new_target = hour_f if count <= 1 else alt * (1.0 - alpha_t) + hour_f * alpha_t
                self.data.learned_target_hour = round(new_target, 2)
                self.data.target_hour_samples = count
                # Nr. 7: Tagtyp-getrennt (werk/we) mitlernen.
                if pend["start"].weekday() >= 5:
                    _c = self.data.target_hour_samples_we + 1
                    _a = (hour_f if _c <= 1 else
                          self.data.learned_target_hour_we * (1.0 - alpha_t)
                          + hour_f * alpha_t)
                    self.data.learned_target_hour_we = round(_a, 2)
                    self.data.target_hour_samples_we = _c
                else:
                    _c = self.data.target_hour_samples_werk + 1
                    _a = (hour_f if _c <= 1 else
                          self.data.learned_target_hour_werk * (1.0 - alpha_t)
                          + hour_f * alpha_t)
                    self.data.learned_target_hour_werk = round(_a, 2)
                    self.data.target_hour_samples_werk = _c
            # BUGFIX (22.10.2026): Zapfungsmenge MITlernen. Aus ihr
            # berechnet der CalcStart die Vorhaltung, damit "unten" nach
            # der Zapfung warm bleibt. Ohne die Menge war das nicht
            # moeglich - der Live-Fall vom 15.10.2026 zeigte 16 K Abfall
            # am unteren Fuehler, was ohne Menge nicht interpretierbar war.
            if zapfmenge_l > 0:
                count_m = self.data.zapfmenge_samples + 1
                alt_m = self.data.learned_zapfmenge_l
                alpha_m = cfg.target_hour_ewma_alpha
                neu_m = (
                    zapfmenge_l if count_m <= 1
                    else alt_m * (1.0 - alpha_m) + zapfmenge_l * alpha_m
                )
                self.data.learned_zapfmenge_l = round(neu_m, 1)
                self.data.zapfmenge_samples = count_m
                # BUGFIX (22.10.2026): Zusätzlich je Wochentag lernen.
                # Sonntag wird durch Baden mehr Warmwasser gebraucht als
                # fuer eine Dusche unter der Woche - mit einem globalen
                # Mittelwert wuerde die WP auch montags auf dem
                # Sonntags-Niveau vorheizen.
                _wd = str(pend["start"].weekday())
                _count_wd = self.data.zapfmenge_samples_je_wochentag.get(
                    _wd, 0) + 1
                _alt_wd = self.data.learned_zapfmenge_je_wochentag.get(
                    _wd, 0.0)
                _neu_wd = (
                    zapfmenge_l if _count_wd <= 1
                    else _alt_wd * (1.0 - alpha_m) + zapfmenge_l * alpha_m
                )
                self.data.learned_zapfmenge_je_wochentag[_wd] = round(
                    _neu_wd, 1)
                self.data.zapfmenge_samples_je_wochentag[_wd] = _count_wd
                # Der Peak wird oben in _aktualisiere_zapfmenge_peak()
                # als Perzentil ueber die letzten Zapfungen berechnet
                # (Prio-1-Fix: frueher monotones Maximum, das nie sank).
            self._save()
            logging.info(
                f"Learning: Zapfung {uhrzeit} "
                f"({dauer_min:.0f} min, unten {max_drop.get('unten', 0.0):.1f}K, "
                f"mitte {max_drop.get('mittig', 0.0):.1f}K, "
                f"oben {max_drop.get('oben', 0.0):.1f}K, gew. {drop_gesamt:.2f}K) -> "
                f"{'Morgen-' if ist_morgen else ('Mittags-' if ist_mittag else 'Abend-')}"
                f"Zielzeit {new_target:.1f}h (n={count})"
            )

    def get_recent_usage_events(
        self,
        hours: int = 2,
        now: Optional[datetime] = None,
        nur_unkompensierte: bool = True,
    ) -> List[Dict]:
        """Gibt Zapfungsereignisse zurueck, deren Temperaturverlust die
        Startzeitberechnung noch beeinflusst.

        Zwei Filter:

        1. ``hours`` - harte Obergrenze gegen sehr alte Eintraege.
        2. ``nur_unkompensierte`` - Ereignisse, die VOR dem zuletzt
           abgeschlossenen Heizzyklus liegen, fallen weg. Grund: sobald
           danach geheizt wurde, ist der Temperaturverlust ausgeglichen und
           der CalcStart darf den Start NICHT mehr verfruehen. Ohne diesen
           Filter zog derselbe Abzug ueber Stunden weiter den Start vor
           (Beobachtung 28.09.2026: Zapfung 13:57, Abzug um 14:48 noch
           aktiv - 0.25h dauerhafte Verfruehung des Starts).

        Der 2-h-Filter allein war dafuer nicht praezise genug: Innerhalb von
        zwei Stunden kann problemlos ein kompletter Heizzyklus gelaufen
        sein, der den Verlust laengst ausgeglichen hat.
        """
        if now is None:
            now = datetime.now()
        grenze = to_naive(now - timedelta(hours=hours))
        treffer = [
            e for e in self.data.usage_events
            if (ts := self._parse_ts(e.get("timestamp"))) is not None and ts >= grenze
            # Nur plausible Zapfungen: ein Kleinabfall (Rauschen) darf die
            # Startzeit nicht verfruehen (Befund 18.10.2026).
            and e.get("plausibel", True)
        ]
        if nur_unkompensierte:
            letzter_zyklus = self._letzter_zyklus_ende()
            if letzter_zyklus is not None:
                treffer = [
                    e for e in treffer
                    if (ts := self._parse_ts(e.get("timestamp"))) is not None
                    and ts > letzter_zyklus
                ]
        return treffer

    def _letzter_zyklus_ende(self) -> Optional[datetime]:
        """Ende des juengsten abgeschlossenen Heizzyklus (naiv) oder None."""
        if not self.data.cycles:
            return None
        letzter = self.data.cycles[-1]
        if isinstance(letzter, dict):
            return self._parse_ts(letzter.get("end_time"))
        return None
