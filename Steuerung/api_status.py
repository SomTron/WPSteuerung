"""Status-Antwort-Builder (Router-Split aus api.py).

_status_daten baut das /status-Payload. Es liest den gemeinsamen Zustand
und die teuren Caches ausschliesslich ueber ``api.<name>`` (shared_state,
HEIZUNGSDATEN_CSV, _hole_entscheidungen_und_kpis, ...), damit die
monkeypatch-basierten Tests wirksam bleiben und die Caches in api.py die
einzige Quelle sind.
"""
import logging
import time
from datetime import datetime

from api_contract import validate_status_shape, with_contract_metadata
from clock import now_for
from constants import (
    DEFAULT_KALTWASSER_C,
    DEFAULT_PV_ARRAY_SIZE_QM,
    DEFAULT_SPEICHER_VOLUMEN_L,
)
from fastapi import HTTPException
from logic_utils import forecast_kwh_m2_to_wh_m2

import api


def _status_daten(rechne_auswertung: bool = False):
    _status_start = time.perf_counter()
    if not api.shared_state:
        raise HTTPException(status_code=503, detail="System not initialized")

    pc = api.shared_state.priority_config
    priority_info = {}
    if pc:
        nightsperre = False
        if api._is_nachtsperre_aktiv:
            nightsperre = api._is_nachtsperre_aktiv(pc, api._api_now(api.shared_state))
        priority_info = {
            "beschreibung": pc.beschreibung,
            "wp_leistung": pc.wp.leistung_watt,
            "zyklus_interval": pc.zyklus.interval_minuten,
            "zyklus_min_laufzeit": pc.zyklus.mindestlaufzeit_minuten,
            "zyklus_min_pause": pc.zyklus.mindestpausenzeit_minuten,
            "zyklus_pv_min_laufzeit": pc.zyklus.pv_min_laufzeit_minuten,
            "nachtsperre_aktiv": nightsperre,
            "nachtsperre_start": pc.sicherheit.nachtsperre_start,
            "nachtsperre_ende": pc.sicherheit.nachtsperre_ende,
            "sicherheit_max": pc.sicherheit.max_temp_c,
            "sicherheit_ueberhitzung": pc.sicherheit.ueberhitzung_c,
            # BEFUND 05.11.2026: `sicherheit.notfall_c` wird von KEINER Regel
            # gelesen - der Notfallschutz (Prio 110) entscheidet ueber
            # `notfallschutz.einschalten_bei_c`. Hier stand der tote Wert,
            # sodass die Statusanzeige eine Schwelle zeigte, die nichts
            # steuert (beide waren zufaellig 36). Ausgeliefert wird jetzt die
            # wirksame Schwelle.
            "sicherheit_notfall": pc.notfallschutz.einschalten_bei_c,
            "regeln": [],
        }
        # PV-Regeln
        for pv in pc.pv_regeln:
            priority_info["regeln"].append({
                "name": pv.name, "typ": "pv", "prio": pv.prioritaet,
                "schwellwert": pv.pv_schwelle_watt,
                "sensor": pv.temperaturfuehler,
                "ein": pv.einschalten_bei_c,
                "aus": pv.ausschalten_bei_c,
            })
        # Notfallschutz (Prio 110, ausgekoppelter Schutzleiter)
        priority_info["regeln"].append({
            "name": "Notfallschutz", "typ": "notfallschutz", "prio": pc.notfallschutz.prioritaet,
            "ein": pc.notfallschutz.einschalten_bei_c,
            "aus": pc.notfallschutz.ausschalten_bei_c,
        })
        # Komfort (ohne Notfall - der steckt jetzt im Notfallschutz)
        priority_info["regeln"].append({
            "name": "Komfort", "typ": "komfort", "prio": pc.komfort.prioritaet,
            "min_pvid": pc.komfort.min_pv_fuer_komfort_watt,
            "ein": pc.komfort.komfort_einschalten_bei_c,
            "aus": pc.komfort.ausschalten_bei_c,
        })
        # Zeitfenster
        priority_info["regeln"].append({
            "name": "Zeitfenster", "typ": "zeitfenster", "prio": pc.zeitfenster.prioritaet,
            "start": pc.zeitfenster.start_uhr,
            "ende": pc.zeitfenster.ende_uhr,
            "ein": pc.zeitfenster.max_temp_fuer_einschalten_c,
            "aus": pc.zeitfenster.max_temp_fuer_einschalten_c,
            "min_pv": pc.zeitfenster.min_pv_watt,
        })
                # Abweichung
        priority_info["regeln"].append({
            "name": "Abweichung", "typ": "abweichung", "prio": pc.abweichung.prioritaet,
            "soll": pc.abweichung.solltemperatur_c,
            "sensor": pc.abweichung.temperaturfuehler,
            "ein": pc.abweichung.einschalten_bei_abweichung_k,
            "aus": pc.abweichung.ausschalten_bei_abweichung_k,
        })
        # Wochenende
        priority_info["regeln"].append({
            "name": "Wochenende", "typ": "wochenende", "prio": pc.wochenende.prioritaet,
            "aktiv": pc.wochenende.aktiv,
            "fruehestens_uhr": pc.wochenende.fruehestens_uhr,
        })
        # MindestTemp-Garantien
        for _mt in pc.mindest_temp.eintraege:
            priority_info["regeln"].append({
                "name": f"MinTemp-{_mt.name}", "typ": "mindesttemp",
                "prio": pc.mindest_temp.prioritaet,
                "sensor": _mt.temperaturfuehler,
                "min_c": _mt.min_temp_c,
                "start": _mt.start_uhr,
                "ende": _mt.ende_uhr,
                "nachtsperre_ueberschreiben": _mt.nachtsperre_ueberschreiben,
            })
        # Batterie-Regel
        priority_info["regeln"].append({
            "name": "Batterie", "typ": "batterie", "prio": pc.batterie.prioritaet,
            "aktiv": pc.batterie.aktiv,
            "min_soc": pc.batterie.min_soc_prozent,
            "max_netzbezug_w": pc.batterie.max_netzbezug_watt,
        })
        # Einspeise-Begrenzung (PV-Shaping am Netzlimit)
        priority_info["regeln"].append({
            "name": "Einspeisung", "typ": "einspeisung", "prio": pc.einspeisung.prioritaet,
            "grenze_w": pc.einspeisung.einspeisegrenze_watt,
            "weiterlauf_w": pc.einspeisung.weiterlauf_ab_watt,
            "aus_c": pc.einspeisung.ausschalten_bei_c,
        })
        # Forecast-Regel (Prognose)
        priority_info["regeln"].append({
            "name": "Forecast", "typ": "forecast", "prio": pc.forecast.prioritaet,
            "aktiv": pc.forecast.aktiv,
            "vorheiz_c": pc.forecast.t_vorheiz_ab_c,
            "max_c": pc.forecast.tmax_c,
            "schlecht_wmq": pc.forecast.fc_schwelle_niedrig_wh,
            "gut_wmq": pc.forecast.fc_schwelle_hoch_wh,
        })
        # AdaptivePV-Regel
        priority_info["regeln"].append({
            "name": "AdaptivePV", "typ": "adaptivepv", "prio": pc.adaptive_pv.prioritaet,
            "aktiv": pc.adaptive_pv.aktiv,
            "basis_w": pc.adaptive_pv.base_threshold_watt,
            "sensor": pc.adaptive_pv.temperaturfuehler,
            "max_c": pc.adaptive_pv.tmax_c,
        })
        # PV-Ueberschuss-Regel (Eigenverbrauch ab einstellbarer Einspeisung,
        # Nutzerwunsch 10.11.2026). Misst die Einspeisung, nicht die Erzeugung.
        # Winter- und Sommer-Schwelle werden beide geliefert: im Sommer-Modus
        # gilt die hoehere Schwelle (erst heizen, wenn die Einspeisung ins
        # Netzlimit laeuft).
        priority_info["regeln"].append({
            "name": "PV_Ueberschuss", "typ": "ueberschuss",
            "prio": pc.pv_ueberschuss.prioritaet,
            "aktiv": pc.pv_ueberschuss.aktiv,
            "schwelle_w": pc.pv_ueberschuss.einspeisung_min_watt,
            "schwelle_w_sommer": getattr(
                pc.pv_ueberschuss, "einspeisung_min_watt_sommer", 0.0
            ),
            "weiterlauf_w": pc.pv_ueberschuss.weiterlauf_ab_watt,
            "sensor": pc.pv_ueberschuss.temperaturfuehler,
            "ein": pc.pv_ueberschuss.einschalten_bei_c,
            "aus": pc.pv_ueberschuss.ausschalten_bei_c,
            "max_c": pc.pv_ueberschuss.oben_max_start_c,
            # Nutzerwunsch 10.11.2026: Batterieladung zaehlt als Ueberschuss -
            # dann nur bis zum Minimum-Soll unten (batterie_aus_c).
            "batterie_w": getattr(
                pc.pv_ueberschuss, "batterie_ladung_min_w", 0.0
            ),
            "batterie_aus_c": getattr(
                pc.pv_ueberschuss, "batterie_ausschalten_bei_c", 0.0
            ),
        })
        # CalcStart-Regel (Mittag und Abend)
        for _cs_name, _cs_uhr in (
            ("CalcStart-Mittag", pc.calculated_start.target_mittag_uhr),
            ("CalcStart-Abend", pc.calculated_start.target_uhr),
        ):
            priority_info["regeln"].append({
                "name": _cs_name, "typ": "calcstart", "prio": pc.calculated_start.prioritaet,
                "aktiv": pc.calculated_start.aktiv,
                "soll_c": pc.calculated_start.solltemperatur_c,
                "ziel_uhr": _cs_uhr,
                "max_c": pc.calculated_start.tmax_c,
            })

    # Regel-Ergebnisse (Entscheidungen) aus State
    regel_ergebnisse = []
    if api.shared_state.control.alle_ergebnisse:
        for e in api.shared_state.control.alle_ergebnisse:
            regel_ergebnisse.append({
                "name": e.name,
                "prio": e.prioritaet,
                "aktiv": e.aktiv,
                "einschalten": e.einschalten,  # True/False/None
                "grund": e.grund,
                "reason_code": getattr(e, "reason_code", None),
                "regel_dict": getattr(e, "regel_dict", None),
                # Fuehler, auf den die Regel schaut (WebApp-Karte "Fuehler"
                # zeigt damit den Fuehler der Entscheidungsregel, nicht einen
                # stehengebliebenen der Startregel - Befund 17.12.2026).
                "temperaturfuehler": getattr(e, "temperaturfuehler", None),
            })

    # Entscheidungs-Historie + KPIs (gecacht fuer schnelle Antwortzeiten auf dem Pi).
    # Nur der Vorwaerme-/Hintergrundpfad rechnet, der Request liest den Cache.
    entscheidungen_info, kpi_info = api._hole_entscheidungen_und_kpis(
        pc, api.shared_state, rechne_auswertung=rechne_auswertung
    )

    # Boiler-Fuellstand + Taktschutz + Komfort (Punkte A/B/D)
    boiler_info: dict = {}
    try:
        if api.boiler_modell is not None:
            cfg_bm = getattr(api.shared_state.priority_config, "api.boiler_modell", None)
            liter, anteil = api.boiler_modell.schaetze_warmwasser(
                {"unten": api.shared_state.sensors.t_unten,
                 "mittig": api.shared_state.sensors.t_mittig,
                 "oben": api.shared_state.sensors.t_oben},
                volumen_l=getattr(cfg_bm, "volumen_l", DEFAULT_SPEICHER_VOLUMEN_L),
                nutztemp_c=getattr(cfg_bm, "nutztemp_c", 40.0),
                kaltwasser_c=getattr(cfg_bm, "kaltwasser_c", DEFAULT_KALTWASSER_C),
            )
            boiler_info = {"liter_warm": liter, "anteil_prozent": anteil,
                           "volumen_l": getattr(cfg_bm, "volumen_l", DEFAULT_SPEICHER_VOLUMEN_L)}
    except Exception as e:
        logging.debug(f"Boiler-Modell nicht verfuegbar: {e}")

    taktschutz_info: dict = {}
    try:
        cfg_ts = getattr(api.shared_state.priority_config, "taktschutz", None)
        hardware_hist = getattr(api.shared_state.control, "_hardware_wechsel_historie", None)
        regel_hist = getattr(api.shared_state.control, "_wechsel_historie", None)
        taktschutz_info = {
            "wechsel_pro_stunde": len(hardware_hist) if hardware_hist else 0,
            "hardware_schaltvorgaenge_pro_stunde": len(hardware_hist) if hardware_hist else 0,
            "regelwechsel_pro_stunde": len(regel_hist) if regel_hist else 0,
            "max_wechsel": getattr(cfg_ts, "max_wechsel_pro_stunde", 8),
            "aktiv_cfg": getattr(cfg_ts, "aktiv", True),
        }
    except Exception as e:
        logging.debug(f"Taktschutz-Status nicht verfuegbar: {e}")

    komfort_info: dict = {}
    try:

        le = getattr(api.shared_state, "learning_engine_summary", None)
        if le is not None:
            komfort_info = {
                "verletzungen_7d": le.get("komfort_verletzungen_7d", 0),
                "verletzungen_1d": le.get("komfort_verletzungen_1d", 0),
                "grenz_c": 40.0,
                "bonus_vorlauf_h": 0.0,
            }
    except Exception as e:
        logging.debug(f"Komfort-Info nicht verfuegbar: {e}")

    learning_info: dict = {}
    try:
        le = getattr(api.shared_state, "learning_engine_summary", None)
        if le is not None:
            learning_info = dict(le) if isinstance(le, dict) else {}
    except Exception as e:
        # Ein Fehler im Lernmodul darf nie den kompletten /status in einen
        # HTTP 500 zwingen (sonst zeigt die WebApp dauerhaft nur "500").
        logging.warning(f"Learning-Engine-Info nicht verfuegbar: {e}")
        learning_info = {}

    # Einmal ermitteln und in 'energy' + 'status_indikatoren' wiederverwenden
    solar_stale = api._solar_stale_status()
    # Datenalter der Solax-Livedaten (B4b): macht die ~5-min-Cache-Granularitaet
    # sichtbar, ohne den Abruftakt zu aendern (Rate-Limit).
    solar_age_s = api._solar_age_s()

    pv_profil_info: dict = {}
    forecast_info: dict = {}
    # RAM-Schutz (BUGFIX 23.10.2026): bei knappem Speicher werden die
    # 14-Tage-Auswertungen uebersprungen - /status darf die Steuerung nicht
    # in den OOM-Kill ziehen. Die Regelung nutzt diese Werte nicht.
    _auswertung_erlaubt = api._pv_profil_modul is not None and not api._ram_knapp()
    # Kein Single-Flight-Lock mehr im Request: gerechnet wird nur noch im
    # Hintergrund (erwaerme_auswertungen). Der Request liest ausschliesslich
    # den Cache - auch waehrend eine Berechnung laeuft, denn dann steht dort
    # noch der letzte gueltige Wert.
    if api._pv_profil_modul is not None:
        # Nur beim Wechsel melden - /status wird alle 5 s abgefragt.
        if not _auswertung_erlaubt and not api._RAM_SCHUTZ_AKTIV["aktiv"]:
            api._RAM_SCHUTZ_AKTIV["aktiv"] = True
            logging.warning(
                "RAM knapp (< %d MB frei) - PV-Profil und PV-Historie in "
                "/status werden bis zur Erholung uebersprungen",
                api.RAM_SCHUTZ_MIN_VERFUEGBAR_KB // 1024,
            )
        elif _auswertung_erlaubt and api._RAM_SCHUTZ_AKTIV["aktiv"]:
            api._RAM_SCHUTZ_AKTIV["aktiv"] = False
            logging.info("RAM wieder ausreichend - /status rechnet PV-Werte wieder")
    try:
        if _auswertung_erlaubt:
            # Forecast-Scaling berechnen (heute vs historisch)
            forecast_today = getattr(api.shared_state.solar, 'forecast_today', None)
            historische_einspeisung_wh = None
            if api._pv_profil_modul is not None and hasattr(api._pv_profil_modul, 'berechne_forecast_scaling'):
                # Historischer Wert: 14-Tage-Durchschnitt der CSV. Die Funktion
                # integriert FeedinPower zeitbasiert und liefert Wh (Gesamtanlage).
                if rechne_auswertung:
                    historische_einspeisung_wh = api._historisches_wh_qm(api.HEIZUNGSDATEN_CSV)
                else:
                    historische_einspeisung_wh = api._historisches_wh_qm_gecacht(
                        api.HEIZUNGSDATEN_CSV
                    )
                    if historische_einspeisung_wh is None:
                        # Kalt: Antwort nicht aufhalten, im Hintergrund rechnen.
                        api._starte_auswertung_im_hintergrund()

            # Forecast und historische Einspeisung auf dieselbe flächenbezogene
            # Energie beziehen. FeedinPower wird dafür durch die PV-Fläche geteilt.
            forecast_today_wh_m2 = forecast_kwh_m2_to_wh_m2(forecast_today)
            try:
                pv_area = float(
                    getattr(getattr(api.shared_state.priority_config, "wp", None),
                            "pv_array_size_qm", DEFAULT_PV_ARRAY_SIZE_QM)
                )
            except (TypeError, ValueError, OverflowError):
                pv_area = DEFAULT_PV_ARRAY_SIZE_QM
            if pv_area <= 0:
                pv_area = DEFAULT_PV_ARRAY_SIZE_QM
            historical_wh_m2 = (
                historische_einspeisung_wh / pv_area
                if historische_einspeisung_wh is not None else None
            )
            scaling = None
            if (
                historical_wh_m2 is not None
                and historical_wh_m2 > 0
                and forecast_today_wh_m2 is not None
                and forecast_today_wh_m2 > 0
            ):
                scaling = round(forecast_today_wh_m2 / historical_wh_m2, 3)
                forecast_info["scaling"] = scaling
                forecast_info["historical_feed_in_wh"] = round(historische_einspeisung_wh, 0)
                forecast_info["forecast_irradiation_wh_m2"] = round(forecast_today_wh_m2, 0)
                forecast_info["forecast_vs_historical"] = f"{round((scaling - 1) * 100, 1)}%"

            if rechne_auswertung:
                profil_total = api._pv_profil_modul.berechne_profil(
                    forecast_scaling=scaling
                )
            else:
                profil_total = api._pv_profil_modul.hole_gecachtes_profil(
                    forecast_scaling=scaling
                )
                if profil_total is None:
                    # Kalt: sofort ohne Profil antworten, im Hintergrund
                    # rechnen. Beim naechsten Poll (5 s) ist es da.
                    api._starte_auswertung_im_hintergrund()
                    profil_total = {}
            profil = {hour: round(value / pv_area, 1) for hour, value in profil_total.items()}
            peak = api._pv_profil_modul.get_peak_leistung(profil)

            # Forecast ist W/m²; das gelernte Profil ist ebenfalls W/m².
            forecast_hourly = getattr(api.shared_state.solar, 'forecast_hourly_wm2', None)
            if forecast_hourly and isinstance(forecast_hourly, dict):
                try:
                    forecast_hourly = {k: round(float(v), 1) for k, v in forecast_hourly.items()}
                except (TypeError, ValueError, OverflowError):
                    forecast_hourly = None
            else:
                forecast_hourly = None
            
            pv_profil_info = {
                "stunden": {str(k): v for k, v in sorted(profil.items())},
                "peak_watt": peak,
                "peak_wm2": peak,
                "forecast_stunden": forecast_hourly,
                "forecast_available": forecast_hourly is not None,
            }
    except Exception as e:
        logging.debug(f"PV-Profil/Forecast nicht verfuegbar: {e}")

    status_now = api._api_now(api.shared_state)
    status_age_s = None
    snapshot_at = getattr(api.shared_state, "_is_status_snapshot_created_at", None)
    if isinstance(snapshot_at, datetime):
        try:
            status_age_s = max(0, int((now_for(api.shared_state) - snapshot_at).total_seconds()))
        except (TypeError, ValueError, OverflowError):
            status_age_s = None

    response = with_contract_metadata({
        "temperatures": {
            "oben": api.shared_state.sensors.t_oben,
            "mittig": api.shared_state.sensors.t_mittig,
            "unten": api.shared_state.sensors.t_unten,
            "verdampfer": api.shared_state.sensors.t_verd,
            "boiler": api.shared_state.sensors.t_boiler
        },
        "compressor": {
            "status": "EIN" if api.shared_state.control.kompressor_ein else "AUS",
            "runtime_current": str(api.shared_state.stats.current_runtime).split('.')[0] if api.shared_state.control.kompressor_ein else "0:00:00",
            "runtime_today": str(api.shared_state.stats.total_runtime_today).split('.')[0]
        },
        "setpoints": {
            "einschaltpunkt": api.shared_state.control.aktueller_einschaltpunkt,
            "ausschaltpunkt": api.shared_state.control.aktueller_ausschaltpunkt,
            "sicherheits_temp": api.shared_state.sicherheits_temp,
            "verdampfertemperatur": api.shared_state.verdampfertemperatur
        },
        "mode": api.build_mode_payload(api.shared_state),
        "energy": {
            "battery_power": api.shared_state.solar.batpower,
            "battery_discharge_watt": getattr(api.shared_state.solar, "battery_discharge_watt", None),
            "battery_charge_watt": getattr(api.shared_state.solar, "battery_charge_watt", None),
            "energy_source": getattr(api.shared_state.solar, "energy_source", None),
            "energy_source_detail": getattr(api.shared_state, "energy_source_detail", None),
            "soc": api.shared_state.solar.soc,
            "feed_in": api.shared_state.solar.feedinpower,
            "ac_power": getattr(api.shared_state.solar, 'acpower', None),
            # Die tatsaechliche PV-Erzeugung (powerdc1 + powerdc2). Nicht zu
            # verwechseln mit `ac_power`: das ist der Wechselstromausgang des
            # Wechselrichter, also Haus plus Netz. Nachts betraegt er rund
            # 250 W, waehrend die Gleichstromseite 0 meldet.
            "pv_generation_w": getattr(api.shared_state.solar, 'pv_erzeugung', None),
            "hausverbrauch_w": getattr(api.shared_state.solar, 'hausverbrauch', None),
            "pv_ueberschuss_w": getattr(api.shared_state.solar, 'pv_ueberschuss', None),
            "forecast_today": getattr(api.shared_state.solar, 'forecast_today', None),
            "forecast_tomorrow": getattr(api.shared_state.solar, 'forecast_tomorrow', None),
            "solar_stale": solar_stale,
            # Alter der Livedaten in Sekunden (B4b). Zeigt die ~5-min-Cache-
            # Granularitaet, auch wenn `solar_stale` noch False ist.
            "solar_age_s": solar_age_s,
            "forecast_day2": getattr(api.shared_state.solar, 'forecast_day2', None),
            # Tagesprognose der kommenden Tage: {ISO-Datum: Wh/m2}.
            # BUGFIX (21.10.2026): Die Legionellenwahl (bester der drei
            # Tage Fr/Sa/So) basiert darauf. Das Feld macht die Auswahl in
            # der WebApp nachvollziehbar - der Plan selbst nennt die
            # Kandidaten bereits in `legionellen_planned_reason`.
            "forecast_tage_wh_m2": getattr(
                api.shared_state.solar, 'forecast_tage_wh_m2', None),
            "forecast_stale": bool(getattr(api.shared_state, "forecast_stale", False)),
            "forecast_age_s": getattr(api.shared_state, "forecast_age_s", None),
            "sunrise": getattr(api.shared_state.solar, 'sunrise_today', ''),
            "sunset": getattr(api.shared_state.solar, 'sunset_today', ''),
        },
        "forecast": forecast_info,
        "learning": learning_info,
                "system": {
            "exclusion_reason": api.shared_state.control.ausschluss_grund or "",
            "last_update": status_now.isoformat(timespec="seconds"),
            "last_update_age_s": status_age_s,
            "loop_heartbeat": getattr(api.shared_state, "loop_heartbeat", None),
            "consecutive_control_errors": getattr(api.shared_state.control, "consecutive_control_errors", 0),
        },
        "priority": priority_info,
        "regel_ergebnisse": regel_ergebnisse,
        # Entscheidungs-Historie (letzte 30) + Energiebilanz-KPIs
        "entscheidungen": entscheidungen_info,
        "kpi": kpi_info,
        "boiler": boiler_info,
        "taktschutz": taktschutz_info,
        "komfort": komfort_info,
        "legionellen": {
            "aktiv": getattr(api.shared_state, 'legionellen_aktiv', False),
            "planned_day": getattr(api.shared_state, 'legionellen_planned_day', None),
            "planned_time": getattr(api.shared_state, 'legionellen_planned_time', None),
            "planned_reason": getattr(api.shared_state, 'legionellen_planned_reason', None),
            "last_done": str(getattr(api.shared_state, 'legionellen_last_done', '')) if getattr(api.shared_state, 'legionellen_last_done', None) else None,
            "target_temp_c": getattr(getattr(api.shared_state, 'priority_config', None), 'legionellen', None).target_temp_c if getattr(getattr(api.shared_state, 'priority_config', None), 'legionellen', None) else None,
            "max_duration_hours": getattr(getattr(api.shared_state, 'priority_config', None), 'legionellen', None).max_duration_hours if getattr(getattr(api.shared_state, 'priority_config', None), 'legionellen', None) else None,
        },
        "pv_profil": pv_profil_info,
        "status_indikatoren": {
            "solar_stale": solar_stale,
            "solar_age_s": solar_age_s,
            # V7: Anzahl Schichtungs-Warmstarts ohne PV/Batterie-Quelle.
            # Im Bestandslog 0 - der Zaehler macht einen Rueckfall sichtbar,
            # ohne das Verhalten zu aendern.
            "schichtung_netz_warmstarts": int(
                getattr(api.shared_state.control, "schichtung_netz_warmstarts", 0) or 0
            ),
            # Neu: macht die FOLGE des Stale-Zustands sichtbar. Ohne diese
            # Information wirkt "Solar-Daten veraltet" wie eine Nebensache -
            # tatsaechlich pausieren dann alle Quellenregeln und die
            # verbleibende Heizung laeuft ueber das Netz.
            "solar_stale_alarme": int(getattr(api.shared_state, "solar_stale_meldungen", 0) or 0),
            "solar_stale_hinweis": (
                "PV-/Batterie-/Einspeisungsregeln pausiert - "
                "verbleibende Heizung laeuft aus dem Netz"
                if solar_stale else ""
            ),
            "forecast_stale": bool(getattr(api.shared_state, "forecast_stale", False)),
            "forecast_age_s": getattr(api.shared_state, "forecast_age_s", None),
            "verdampfer_shutdowns_stunde": getattr(api.shared_state.control, 'verdampfer_shutdowns', []),
        },
        "learning_engine": learning_info,
        "debug_info": {
            "solar_power": getattr(api.shared_state.solar, 'acpower', None),
            "feedin_power": getattr(api.shared_state.solar, 'feedinpower', None),
            "battery_soc": getattr(api.shared_state.solar, 'soc', None),
            "kompressor_on": getattr(api.shared_state.control, 'kompressor_ein', False),
            "active_rule": getattr(api.shared_state.control, 'active_rule_name', None),
        },
    })
    validate_status_shape(response)
    # BUGFIX (23.10.2026): Dauer messen und ins Log melden. Die WebApp
    # bricht nach WEBAPP_STATUS_TIMEOUT_SEC ab - eine langsamere Route
    # liefert NIE Werte, im Log sah der Dienst bis dahin gesund aus.
    api._melde_langsame_antwort("/status", (time.perf_counter() - _status_start) * 1000.0)
    return response

