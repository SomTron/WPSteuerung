import asyncio
import logging
from collections import deque
import hashlib
import pytz
from datetime import datetime, timedelta, date
from typing import Optional, Dict, Any
from constants import DEFAULT_TIMEZONE
from clock import Clock
from json_config import WPSteuerungConfigManager, WPSteuerungConfig

class SensorsState:
    def __init__(self) -> None:
        self.t_oben: Optional[float] = None
        self.t_unten: Optional[float] = None
        self.t_mittig: Optional[float] = None
        self.t_verd: Optional[float] = None
        self.t_boiler: Optional[float] = None
        self.last_readings: Dict = {}

class SolarState:
    def __init__(self) -> None:
        self.acpower: Optional[float] = None
        self.feedinpower: Optional[float] = None
        # Solax-Rohwert: + Ladung, - Entladung (gegen Messreihen geprueft,
        # siehe energy_source.py Modul-Docstring)
        self.batpower: Optional[float] = None
        self.battery_discharge_watt: Optional[float] = None
        self.battery_charge_watt: Optional[float] = None
        self.energy_source: str = "Netz"
        self.soc: Optional[float] = None
        self.consumeenergy: Optional[float] = None  # API-Zaehler, KEINE Leistung
        # ACPower ist der Wechselstromausgang des Wechselrichter (Haus + Netz),
        # NICHT die PV-Erzeugung. Nachts liefert die Gleichstromseite 0 W,
        # die AC-Seite dagegen rund 250 W.
        self.acpower: Optional[float] = None
        # Tatsaechliche Erzeugung aus powerdc1 + powerdc2
        # (energy_source.pv_erzeugung_watt), mit AC-Naeherung als Rueckfall.
        self.pv_erzeugung: Optional[float] = None
        # Aus der Bilanz abgeleitet (energy_source.hausverbrauch_watt):
        #   hausverbrauch = acpower - feedinpower
        # Die Batterie gehoert nicht hinein: sie steht zwischen DC- und
        # AC-Seite und aendert am Wechselrichterausgang nichts.
        self.hausverbrauch: Optional[float] = None
        self.pv_ueberschuss: Optional[float] = None  # feedin + batPower
        self.last_api_call: Optional[datetime] = None
        self.last_api_data: Optional[dict] = None
        self.forecast_today: Optional[float] = None
        self.forecast_tomorrow: Optional[float] = None
        self.forecast_day2: Optional[float] = None  # Übermorgen-Prognose (Sommer-Modus)
        self.forecast_hourly_wm2: Optional[Dict[int, float]] = None  # W/m²
        # Tagesprognose fuer die kommenden Tage: {ISO-Datum: Wh/m²}.
        # Wird fuer die Legionellenplanung gebraucht: der beste der drei
        # Tage Freitag/Samstag/Sonntag wird nach Prognose gewaehlt - das
        # setzt eine Prognose ueber 3 Tage hinaus voraus.
        #
        # BUGFIX (21.10.2026): Das Feld wird seit der Erweiterung auf 7
        # Tage befuellt und in der API ausgeliefert - damit ist die
        # Tagwahl in der WebApp nachvollziehbar.
        self.forecast_tage_wh_m2: Optional[Dict[str, float]] = None
        self.sunrise_today: Optional[str] = None
        self.sunset_today: Optional[str] = None

class ControlState:
    def __init__(self, config: Any) -> None:
        self.kompressor_ein: bool = False
        self.solar_ueberschuss_aktiv: bool = False
        self.ausschluss_grund: Optional[str] = None
        self.previous_modus: Optional[str] = None
        self.aktueller_ausschaltpunkt = config.Heizungssteuerung.AUSSCHALTPUNKT
        self.aktueller_einschaltpunkt = config.Heizungssteuerung.EINSCHALTPUNKT
        self.pressure_error_sent: bool = False
        self.last_pressure_state: Optional[bool] = None
        self.current_pause_reason: Optional[str] = None
        self.active_rule_sensor: Optional[str] = None
        self.active_rule_name: Optional[str] = None
        self.blocking_reason: Optional[str] = None
        self.blocking_code: Optional[str] = None
        self.last_blocking_reason: Optional[str] = None
        self.last_alert_type: Optional[str] = None
        self._last_alert_attempt_at: Optional[datetime] = None
        self._last_alert_failed_type: Optional[str] = None
        self._alert_retry_count: int = 0
        self.komfort_aktiv: bool = False
        # True, solange der aktuell laufende Zyklus vom Notfallschutz (Prio 110)
        # gestartet wurde. Die Notfall-Hysterese darf NUR diesen eigenen Lauf
        # beenden - nie einen Lauf, den Komfort/PV/CalcStart/Abweichung
        # gestartet haben (sonst wuerde der Schutzleiter bei warmem `oben`
        # jeden Heizlauf mit Prio 110 abwuergen).
        self.notfall_aktiv: bool = False
        # Sensor-Notbetrieb (siehe notbetrieb.py): genau EIN defekter
        # Boiler-Fuehler -> nur der Notfallschutz heizt noch, mit
        # gekappter Ueberhitzungs-Schwelle; Lernen + Manual-Force pausieren.
        self.sensor_notbetrieb: bool = False
        self.sensor_notbetrieb_fuehler: Optional[str] = None
        self._soll_einschalten: bool = False
        self._soll_einschalten_bestaetigt: bool = False
        self._lauf_start_regel: Optional[str] = None
        self.schichtung_oben_max: Optional[float] = None
        self.schichtung_oben_start: Optional[float] = None
        self.zyklus_id: int = 0
        self._hardware_wechsel_historie: deque = deque(maxlen=32)
        self.requested_rule_name: Optional[str] = None
        # Gewinner der letzten Regel-Bewertung (None = keine Regel mit klarer
        # EIN/AUS-Entscheidung). Anders als `requested_rule_name` enthaelt es
        # NIE eine bloss wartende Regel; anders als `effective_rule_name` ist
        # es kein laufender Hardware-Zyklus, sondern die aktuelle Entscheidung.
        # Fuer die WebApp-Karte "Aktive Regel" (Befund 17.12.2026: Liste und
        # Zusammenfassung markierten sonst die Startregel des laufenden Zyklus
        # als "Gewinner", waehrend die Karte eine andere gewuenschte Regel
        # nannte).
        self.winner_rule_name: Optional[str] = None
        self.effective_rule_name: Optional[str] = None
        self.effective_source: Optional[str] = None
        self.source_at_start: Optional[str] = None
        self.source_current: Optional[str] = None
        self.manual_force_on_pending: bool = False
        self._pending_start_rule: Optional[str] = None
        self._pending_start_source: Optional[str] = None
        # Zeitpunkt der letzten bestaetigten Gewinner-Wahl. Traegt die
        # Mindesthaltezeit (D(c)): ein frisch bestaetigter Gewinner bleibt
        # GEWINNER_MINDESTHALTE_MIN lang, bevor ein anderer uebernehmen darf.
        self._gewinner_bestaetigt_seit: Optional[datetime] = None
        # V7-Beobachtung: Anzahl Schichtungs-Warmstarts OHNE PV/Batterie-Quelle
        # (Abweichungs-Regel, Zweig VOR dem Quellen-Gate). Im Bestandslog
        # 24.08.-11.10.2026 nie aufgetreten - dient nur der Frueherkennung.
        self.schichtung_netz_warmstarts: int = 0
        self._schichtung_netz_aktiv: bool = False
        self.consecutive_control_errors: int = 0
        self._rate_messungen: deque = deque(maxlen=5)
        self._rate_confidence: float = 0.0
        self._last_start_anticipation: dict = {}
        self._legionellen_completion_pending: bool = False
        # PV-Fenster (Nutzerfrage 18.10.2026): Werte aus der stuendlichen
        # Prognose, gespiegelt von `determine_mode_and_setpoints`. Ausserhalb
        # (`pv_fenster_ausserhalb`) zaehlt die PV-Momentanmessung nicht mehr
        # als Quelle; `starts_ausserhalb_pv_fenster` zaehlt die Starts dort
        # (Journal-Messung, ohne das Verhalten zu bewerten).
        self.pv_fenster_stunde = None
        self.pv_fenster_watt = None
        self.pv_fenster_aktiv = True
        self.pv_fenster_ausserhalb = False
        self.starts_ausserhalb_pv_fenster = 0
        # Laufzeit-Indikator "PV-Ueberschuss ungenutzt" (15.12.2026):
        # Einspeisung >= PV-Ueberschuss-Schwelle, Kompressor AUS, Start
        # blockiert durch die Mindestpause -> der Ueberschuss wird eingespeist
        # statt verheizt. `pv_ungenutzt_seit` = Beginn der laufenden Episode
        # (None = keine), `*_episoden` zaehlt die Episoden,
        # `*_minuten_gesamt` summiert deren Dauer.
        self.pv_ungenutzt_seit: Optional[datetime] = None
        self.pv_ungenutzt_einspeisung_w: Optional[float] = None
        self.pv_ungenutzt_episoden: int = 0
        self.pv_ungenutzt_minuten_gesamt: float = 0.0
        self._legionellen_verify_checks: deque = deque(maxlen=3)
        self.alle_ergebnisse: list = []  # Ergebnisse aller Regeln aus der letzten Bewertung
        # Explizite Neustartsperre (z.B. nach Kompressor-Verifizierungsfehler).
        # Ersetzt den alten Hack, last_compressor_off_time in die Zukunft zu setzen.
        self.restart_lockout_until: Optional[datetime] = None
        # --- Not-Aus (siehe notaus.py) ---
        # Solange aktiv, darf KEINE Regel den Kompressor einschalten. Die
        # belastbare Sperre liegt in notaus.lock; diese Felder spiegeln sie
        # nur fuer Log, WebApp und Telegram.
        self.notaus_aktiv: bool = False
        self.notaus_grund: Optional[str] = None
        self.notaus_ts: Optional[str] = None
        # --- Start-/Stopp-Watchdog (siehe start_stop_watchdog.py) ---
        # Rein diagnostisch: erkennt einen laufenden Kompressor ohne
        # nachweisbaren Waermeeintrag. Historisch nur als dynamische
        # Attribute angelegt; hier deklariert, damit der Zustand
        # vollstaendig und typisiert im State steht.
        self._watchdog_ein_seit: Optional[datetime] = None
        self._watchdog_letzte_temp: Optional[float] = None
        self._watchdog_letzte_temp_zeit: Optional[datetime] = None
        self._watchdog_fenster_start: Optional[datetime] = None
        self._watchdog_fenster_temps: Optional[tuple] = None
        self._watchdog_fenster_verd: Optional[float] = None

class StatsState:
    def __init__(self, now: datetime) -> None:
        self.current_runtime = timedelta()
        self.last_runtime = timedelta()
        self.total_runtime_today = timedelta()
        # Endstand des Vortags (inkl. ueber-Mitternacht-Anteil), wird beim
        # Tageswechsel gesichert statt verworfen (Bugfix Tageswechsel-Runtime).
        self.total_runtime_yesterday = timedelta()
        self.last_day = now.date()
        self.start_time: Optional[datetime] = None
        self.last_compressor_on_time: Optional[datetime] = None
        self.last_compressor_off_time: Optional[datetime] = None
        self.last_completed_cycle: Optional[datetime] = None

class State:
    def __init__(self, config_manager: Any) -> None:
        self.config_manager = config_manager
        self.config = config_manager.get()
        self.local_tz = pytz.timezone(DEFAULT_TIMEZONE)
        self.clock = Clock(self.local_tz)
        now = self.clock.now()

        # --- JSON Priority Config (Pareto) ---
        self.priority_config_manager = WPSteuerungConfigManager("wp_steuerung_parameter.json")
        self.priority_config_manager.load_config()
        self.priority_config: WPSteuerungConfig = self.priority_config_manager.get()

        # Sub-States
        self.sensors = SensorsState()
        self.solar = SolarState()
        self.control = ControlState(self.config)
        self.stats = StatsState(now)
        self._cycle_log: Optional[dict] = None
        self.energy_source = "Netz"

        # Solax-Livedaten: Freshness-Status und Zaehler der Stale-Alarme.
        # `solar_stale_meldungen` wird bei jedem Datenupdate inkrementiert und
        # erst bei frischen Daten zurueckgesetzt - so entfaellt die Entwarnung
        # und der Alarm wiederholt sich weiter (main._melde_solar_ausfall).
        self.solar_stale: bool = False
        self.solar_stale_meldungen: int = 0
        
        # Urlaubs/Bademodus (Legacy/Simple Group)
        self.urlaubsmodus_aktiv: bool = False
        self.urlaubsmodus_start: Optional[datetime] = None
        self.urlaubsmodus_ende: Optional[datetime] = None
        self.bademodus_aktiv: bool = False
        self.awaiting_urlaub_duration: bool = False
        self.awaiting_custom_duration: bool = False

        # Persistenz: Bademodus/Urlaubsmodus ueberleben Dienst-Neustarts
        # (Befund 07.10.2026: Deployment warf den Bademodus still weg).
        try:
            import modi_persistenz
            modi_persistenz.lade_modi(self)
        except Exception:  # pragma: no cover - nur bei Import-Problemen
            logging.exception("Modi-Persistenz konnte nicht geladen werden")
        
        # Sommer-Modus: Temperaturoffset bei mehrtägig guter PV-Prognose
        self.sommer_modus_aktiv: bool = False
        self.sommer_modus_zaehler: int = 0
        self.sommer_letzter_bewertungstag: Optional[date] = None  # Kalendertag der letzten guten Bewertung (Serienschutz)

        # Legionellen-Lifecycle und Lernstatus
        self.legionellen_aktiv: bool = False
        self.legionellen_last_done: Optional[date] = None
        self.legionellen_started_at: Optional[datetime] = None
        self.legionellen_target_reached_at: Optional[datetime] = None
        self.legionellen_wochennummer: Optional[int] = None
        self.legionellen_planned_day: Optional[str] = None
        self.legionellen_planned_tag: Optional[int] = None
        self.legionellen_planned_time: Optional[str] = None
        self.legionellen_planned_date: Optional[date] = None
        self.legionellen_planned_forecast_wh: Optional[float] = None
        self.legionellen_plan_revision: int = 0
        self.legionellen_plan_created_at: Optional[datetime] = None
        self.legionellen_end_time: Optional[datetime] = None
        self.legionellen_planned_reason: Optional[str] = None
        self.legionellen_telegram_start_sent: bool = False
        self.legionellen_telegram_done_sent: bool = False
        self.legionellen_temp_override: Optional[float] = None
        # True, wenn eine Legionellenfahrt vor Erreichen des Ziels abgebrochen
        # wurde. Solange das Flag steht, darf die Regel erneut starten - auch
        # ausserhalb des Wochentagsfensters. Ohne dieses Flag fiel die Prophylaxe
        # bei einem einzigen Abbruch still aus: im Log 18.09.-01.10.2026 wurden
        # am 25.09. drei Anlaeufe bei max. 53,0 C abgebrochen (Ziel 60 C).
        self.legionellen_unvollstaendig: bool = False
        self.forecast_stale: bool = False
        self.forecast_age_s: Optional[int] = None
        self.energy_source_detail: str = "Noch keine Solarquelle bewertet"
        self.learning_engine: Optional[object] = None
        self._today_usage_count: int = 0
        self._learned_morning_window: Optional[dict] = None
        self._learned_evening_window: Optional[dict] = None
        self._legionellen_completion_pending: bool = False
        self._legionellen_verify_checks: deque = deque(maxlen=3)

        # System/Internal
        self.gpio_lock = asyncio.Lock()
        self.session = None
        self.last_forecast_update: Optional[datetime] = None
        self.last_forecast_attempt: Optional[datetime] = None
        self.last_data_update_ok: Optional[bool] = None
        self.loop_heartbeat: Optional[datetime] = None
        self.last_control_success: Optional[datetime] = None
        self.last_sensor_success: Optional[datetime] = None
        self.last_status_snapshot_at: Optional[datetime] = None
        self.letzter_lauf: dict = {}
        self.vpn_ip: Optional[str] = None
        self.last_healthcheck_ping: Optional[datetime] = None
        self.last_solar_window_status: bool = False
        self.last_telegram_command_time: Optional[datetime] = None  # Rate-Limiting
        self._last_priority_log: Optional[datetime] = None
        self._last_temp_log: Optional[datetime] = None

        # --- Compressor Verification ---
        self.kompressor_verification_start_time: Optional[datetime] = None
        self.kompressor_verification_start_t_verd: Optional[float] = None
        self.kompressor_verification_start_t_unten: Optional[float] = None
        self.kompressor_verification_failed: bool = False
        self.kompressor_verification_error_count: int = 0
        self.kompressor_verification_last_check: Optional[datetime] = None

        # --- Safety & Error Handling ---
        self.verdampfer_blocked: bool = False
        # Verdampfer-KPIs (P1, Befund 11.12.2026): Laufzeit-Abbrueche
        # und Vorstart-Blockaden getrennt zaehlen. Die bisherige
        # verdampfer_shutdowns-Liste ist ein 1-Stunden-Fenster.
        self.verdampfer_abbrueche_laufzeit: int = 0
        self.verdampfer_vorstart_blockaden: int = 0
        self.last_sensor_error_time: Optional[datetime] = None
        self._last_sensor_error_log: Optional[datetime] = None
        self.last_pressure_error_time: Optional[datetime] = None
        self.verdampfer_shutdowns: list = []
        self._last_config_check: Optional[datetime] = now
        self.last_config_hash: Optional[str] = None
        self.api_errors: dict = {}
        self._last_api_health_warning: Optional[datetime] = None
        self.last_state_write_ok: Optional[bool] = None
        self.last_state_write_error: Optional[str] = None
        self._last_state_write_log: Optional[datetime] = None

    # --- Properties representing Config Values ---
    @property
    def sicherheits_temp(self) -> float:
        return self.config.Heizungssteuerung.SICHERHEITS_TEMP

    @property
    def verdampfertemperatur(self) -> float:
        return self.config.Heizungssteuerung.VERDAMPFERTEMPERATUR
    
    @property
    def verdampfer_restart_temp(self) -> float:
        return self.config.Heizungssteuerung.VERDAMPFER_RESTART_TEMP
    
    @property
    def min_laufzeit(self) -> timedelta:
        return timedelta(minutes=self.config.Heizungssteuerung.MIN_LAUFZEIT)
    
    @property
    def min_pause(self) -> timedelta:
        return timedelta(minutes=self.config.Heizungssteuerung.MIN_PAUSE)

    @property
    def einschaltpunkt_erhoeht(self) -> float:
        return self.config.Heizungssteuerung.EINSCHALTPUNKT_ERHOEHT

    @property
    def ausschaltpunkt_erhoeht(self) -> float:
        return self.config.Heizungssteuerung.AUSSCHALTPUNKT_ERHOEHT
    
    @property
    def basis_einschaltpunkt(self) -> float:
        return self.config.Heizungssteuerung.EINSCHALTPUNKT

    @property
    def basis_ausschaltpunkt(self) -> float:
        return self.config.Heizungssteuerung.AUSSCHALTPUNKT

    @property
    def bot_token(self) -> str:
        return self.config.Telegram.BOT_TOKEN

    @property
    def chat_id(self) -> str:
       return self.config.Telegram.CHAT_ID

    @property
    def healthcheck_url(self) -> str:
       return self.config.Healthcheck.HEALTHCHECK_URL

    @property
    def healthcheck_interval(self) -> float:
       return float(self.config.Healthcheck.HEALTHCHECK_INTERVAL_MINUTES)

    @property
    def adaptive_hysteresis(self) -> float:
       """Berechnet eine adaptive Hysterese basierend auf der Ausschaltpunkt-Erhoehung."""
       basis = self.config.Heizungssteuerung.AUSSCHALTPUNKT - self.config.Heizungssteuerung.EINSCHALTPUNKT
       erhoeht = self.config.Heizungssteuerung.AUSSCHALTPUNKT_ERHOEHT - self.config.Heizungssteuerung.EINSCHALTPUNKT_ERHOEHT
       return max(basis, erhoeht, 3.0)

    def set_blocking_reason(self, reason: Optional[str]) -> bool:
       """Setzt den blocking_reason und gibt True zurueck wenn sich der Wert geaendert hat."""
       if self.control.blocking_reason != reason:
           self.control.blocking_reason = reason
           return True
       return False

    def update_config(self) -> None:
       """Reload config only if file has changed (detected via MD5 hash)."""
       try:
           with open(self.config_manager.config_path, 'rb') as f:
               new_hash = hashlib.md5(f.read()).hexdigest()

           if new_hash != self.last_config_hash:
               if self.last_config_hash is None:
                   # Erster Check nach dem Start: das ist KEINE Aenderung,
                   # denn last_config_hash ist dann noch None. Ohne diese
                   # Unterscheidung meldete jeder Start faelschlich einen
                   # 'hash mismatch' (Betriebslog 02.10.2026).
                   logging.info("Konfiguration geladen: %s",
                                self.config_manager.config_path)
               else:
                   logging.info("Konfiguration geaendert, lade neu: %s",
                                self.config_manager.config_path)
               self.config_manager.load_config()
               self.config = self.config_manager.get()
               self.last_config_hash = new_hash
           else:
               # DEBUG-Meldung entfernt - nervt im Log bei jedem Config-Check-Intervall
               pass

           # JSON Priority Config
           if self.priority_config_manager.reload_if_changed():
               self.priority_config = self.priority_config_manager.get()
               logging.info("Priority config reloaded: %s", self.priority_config.beschreibung)
       except Exception as e:
           logging.error("Error checking config hash: %s", e)
