"""
Zentralisierte Konstanten fuer die Waermepumpensteuerung.

Alle Magic Numbers werden hier definiert, um Wartbarkeit und Konsistenz zu gewaehrleisten.
"""

# --- Timezone ---
DEFAULT_TIMEZONE: str = "Europe/Berlin"

# --- Temperature Validation ---
TEMP_MIN_VALID: float = -50.0
TEMP_MAX_VALID: float = 150.0
TEMP_VERD_MIN_VALID: float = -20.0
TEMP_VERD_MAX_VALID: float = 50.0
# Zieltrennung: ohne Solarquelle Basiskomfort, mit PV optionaler Solarbuffer.
BASIS_COMFORT_TEMP_C: float = 42.0
MAX_SOLAR_BUFFER_TEMP_C: float = 48.0

# --- Zentrale Fallback-Defaults (Prio 2, 12/2026) ---
# Diese Konstanten sind die EINZIGE Quelle fuer Fallback-Werte, wenn ein
# Aufrufer eine Groesse nicht aus der (Fach-)Config lesen konnte. Die
# Defaults der Pydantic-Modelle in json_config.py sowie die Fallbacks in
# Lernengine/Regelung/Anzeige muessen dieselben Werte verwenden - sonst
# driften Anzeige, Diagnose und Regelung bei geaenderter Config auseinander.
# Produktiv gilt immer der Config-Wert (boiler_modell / wp / sicherheit);
# hier steht nur der Notnagel fuer fehlende/unlesbare Configs.
DEFAULT_PV_ARRAY_SIZE_QM: float = 10.0
DEFAULT_SPEICHER_VOLUMEN_L: float = 300.0
DEFAULT_KALTWASSER_C: float = 10.0
DEFAULT_BOILER_MAX_C: float = 48.0

# --- Reduction Limits ---
REDUCTION_MIN: float = 0.0
REDUCTION_MAX: float = 35.0

# --- Time Intervals ---
SOLAR_WINDOW_HOURS: int = 2
CONFIG_CHECK_INTERVAL_SEC: int = 60
LOG_THROTTLE_DEFAULT_MIN: float = 5.0
MAIN_LOOP_INTERVAL_SEC: int = 10
SOLAR_UPDATE_INTERVAL_SEC: int = 300
FORECAST_UPDATE_INTERVAL_MIN: int = 60
FORECAST_UPDATE_INTERVAL_HOURS: int = 6
FORECAST_MAX_AGE_HOURS: int = 12
# Nach einem FEHLGESCHLAGENEN Prognose-Abruf (Netz/DNS weg) erst nach dieser
# Zeit erneut fragen. Ohne Throttle wuerde der 10-s-Loop die Open-Meteo-API
# dauerhaft anfragen und das Log fluten (beobachtet im Pi-Log 12.09.).
FORECAST_RETRY_INTERVAL_MIN: int = 15
# Wartezeit zwischen zwei Solax-Retry-Versuchen. Als Konstante, damit die
# Retry-Logik in Tests ohne echte Wartezeit pruefbar ist (3 Versuche x 2
# Wartezeiten x 5 s = 10 s pro Test, sonst 40 s nur fuer diese Pfade).
SOLAX_RETRY_DELAY_SEC: float = 5.0
SOLAX_MAX_RETRIES: int = 3
# Gleiche Situation fuer den Open-Meteo-Abruf: die Retry-Wartezeit als
# Konstante, damit die Timeout-/Fehlerpfade ohne echte Wartezeit testbar sind
# (2 Versuche x 3 s = 3 s pro Test, sonst der teuerste Einzelposten).
FORECAST_API_TIMEOUT_SEC: int = 10
FORECAST_MAX_RETRIES: int = 2
FORECAST_RETRY_DELAY_SEC: float = 3.0
HEALTHCHECK_PING_INTERVAL_MIN: float = 1.0
VPN_CHECK_INTERVAL_SEC: int = 60
WEATHER_UPDATE_INTERVAL_MIN: int = 60
# Wie oft RSS/verfuegbarer RAM ins Log geschrieben werden. Macht OOM-Faelle
# (Kernel-Kill, status=9/KILL) im Steuerungs-Log nachvollziehbar - vorher
# waren sie nur im Kernel-Journal sichtbar.
MEMORY_LOG_INTERVAL_SEC: int = 3600
# Ab wie wenig freiem RAM die Steuerung von "knapp" spricht: Vorstufe zum
# OOM-Kill (Befund 15.09. und 23.10.2026 - beide Male killte der Kernel den
# Prozess bei 416 MB Gesamt-RAM). Wird fuer die Warnung im Hauptloop UND
# fuer den RAM-Schutz der teuren /status-Auswertungen genutzt.
RAM_KRITISCH_VERFUEGBAR_KB: int = 60 * 1024

# Wie oft die /status-Caches (PV-Profil, 14-Tage-Wh/m2) im Hintergrund neu
# gefuellt werden. Die Caches selbst haben 30 Minuten TTL - wird erst dann
# gerechnet, zahlt der zufaellig naechste Request die ~3 s (gemessen:
# 4,4 s statt 1,3 s). Mit 25 Minuten ist der Cache immer schon warm, wenn
# er ablaeuft. BUGFIX (23.10.2026): genau dieser Effekt war nach dem
# Neustart als "/status brauchte 10,7 s" aufgefallen.
AUSWERTUNG_CACHE_REFRESH_SEC: int = 25 * 60

# --- Compressor Verification ---
COMPRESSOR_VERIFICATION_DELAY_MIN: int = 10
COMPRESSOR_VERIFICATION_CHECK_INTERVAL_MIN: int = 1
COMPRESSOR_VERD_DELTA_MIN: float = 1.5
COMPRESSOR_VERD_START_TEMP_COLD: float = 15.0
COMPRESSOR_VERD_DELTA_COLD_MIN: float = -0.5
COMPRESSOR_VERD_COLD_MAX: float = 12.0
COMPRESSOR_UNTEN_DELTA_MIN: float = 0.2
COMPRESSOR_VERIFICATION_ERROR_THRESHOLD: int = 2

# Verifizierung im Legionellenmodus: Der untere Fuehler saettigt am oberen
# Boilerende (Nettorate < 0.2 K/10 min, Incident 11.09) und wuerde Fehlalarm
# erzeugen, obwohl der Verdampfer den Kompressor einwandfrei bestaetigt.
# Im Legionellenmodus genuegt daher der Verdampfer-Abfall als Beweis.
LEGIONELLEN_VERIFY_NUR_VERDAMPFER: bool = True

# --- Solar Data Freshness ---
# Einheitliche Frischegrenze für Solax-Livedaten und API/Regelung.
# Ab diesem Alter pausieren die reinen Solax-/Prognose-Regeln (PV, Batterie,
# Einspeisung, AdaptivePV, Forecast). CalcStart bleibt aktiv: es ist die
# Komfort-Garantie mit Netz-Fallback; veraltete PV-Werte werden im Quellen-Gate
# verworfen, nicht die Garantie selbst.
SOLAR_DATA_STALE_THRESHOLD_MIN: int = 15
# Vorwarnstufe fuer die Statuszeile (Befund 18.10.2026): Ab diesem Alter steht
# " | Daten altern" im Status, damit sichtbar ist, dass die Regelung mit alten
# Werten arbeitet - noch bevor die Regeln pausieren. Die Pausengrenze bleibt
# SOLAR_DATA_STALE_THRESHOLD_MIN (" | STALE").
SOLAR_DATA_ALTER_WARNUNG_MIN: int = 5
SOLAR_API_TIMEOUT_SEC: int = 10
# Hintergrund-Refresh bleibt hart begrenzt; niemals den 10-s-Hauptloop blockieren.
# Der Wert muss aber zum Retry-Budget passen, sonst bricht die Deadline die
# Wiederholungen ab und der innere Fallback ("verwende Fallback-Daten") wird
# nie erreicht: 3 x SOLAR_API_TIMEOUT_SEC (10 s) + 2 x SOLAX_RETRY_DELAY_SEC
# (5 s) = 40 s, plus Reserve. Befund Betriebslog 02.10.2026: mit 15 s endete
# der Lauf nach Versuch 2 mit TimeoutError statt sauberer Fallback.
SOLAR_REFRESH_DEADLINE_SEC: int = 45
SOLAR_REFRESH_INTERVAL_SEC: int = 60

# --- API-Fehlerdichte (Telegram-Alarm) ---
# Wie viele Fehler einer API in 30 Minuten sichern den Alarm.
#
# Je API eine eigene Zahl, weil der Abruftakt um eine Groessenordnung
# auseinanderliegt:
#   solax      - Abruf jede Minute, hoechstens 30 Versuche / 30 min
#   open-meteo - Abruf hoechstens alle FORECAST_RETRY_INTERVAL_MIN (15 min),
#                also hoechstens 2 Versuche / 30 min
# Eine gemeinsame Zahl koennte open-meteo gar nicht erreichen und
# wuerde bei solax zu frueh ausloesen.
#
# solax = 25: bei einer Minute Takt sind das 25 Minuten. Der
# Stale-Alarm fuer Solax greift bereits nach 15 Minuten
# (SOLAR_DATA_STALE_THRESHOLD_MIN); der Dichte-Alarm kommt bewusst
# DANACH und ergaenzt ihn um die Fehlerarten-Aufteilung. Umgekehrt
# waere es Spam ueber dieselbe Stoerung - genau das vermeidet
# _melde_solar_ausfall laut seinem Docstring ausdruecklich.
#
# open-meteo = 2: zwei aufeinanderfolgende Fehlversuche im Abstand
# von 15 Minuten. Ein einzelner Fehlversuch ist normal (Netzblaupause,
# Rate-Limit); zwei hintereinander sind ein Muster.
API_FEHLER_SCHWELLE: dict[str, int] = {
    "solax": 25,
    "open-meteo": 2,
}
#: Fallback fuer eine API ohne eigenen Eintrag.
API_FEHLER_SCHWELLE_DEFAULT: int = 10

# --- Bademodus ---
BADEMODUS_HYSTERESIS: float = 4.0

# --- Frostschutz ---
FROSTSCHUTZ_AUSSCHALTPUNKT_BOOST: float = 3.0

# --- Sensor ---
SENSOR_RETRY_COUNT: int = 3

# --- Telegram ---
TELEGRAM_MAX_RETRIES: int = 10
TELEGRAM_RETRY_DELAY_SEC: float = 2.0
TELEGRAM_RATE_LIMIT_SECONDS: float = 2.0

# --- Energiebilanz / Stromquellen-Klassifikation ---
# EINE Quelle der Wahrheit fuer die Zuordnung "WP laeuft mit PV / Batterie /
# Netz". Vorher stand -50 W zusaetzlich in entscheidungs_log.py UND
# (dupliziert) in Analyse/analysis_core.py - bei Aenderung einer Schwelle
# drifteten KPI-Anzeige und Offline-Analyse auseinander.
#
# SEMANTIK (am 02.10.2026 mit dem Betreiber geklaert): `feedin` ist die Leistung,
# die INS NETZ gespeist wird - nicht die PV-Erzeugung. Die Anlage ist
# wechselrichtergekoppelt: PV speist erst Haus und WP, der Rest laedt die
# Batterie, erst der allrestliche Rest wird eingespeist.
#   feedin > 0  -> echter Export
#   feedin = 0  -> PV deckt den Lokalbezug, Ueberschuss laedt die Batterie
#   feedin < 0  -> Haus kauft Netzstrom
# Warum die alte Heuristik nicht ausreichte: sie kannte nur feedin, nicht die
# Batterie, und verbuchte deshalb "feedin >= -50 -> pv_batterie" pauschal -
# Folge im Log 18.09.-01.10.2026: 100 % PV-Anteil an 13 von 14 Tagen.
NETZKAUF_GRENZE_W: float = -50.0
# Ab hier ist es ein echter, nutzbarer PV-Ueberschuss (nicht nur "kein
# Netzzukauf"). Darunter entscheidet das Batterie-Feld.
PV_UEBERSCHUSS_MIN_W: float = 100.0
# Lädt die Batterie, ist Solarstrom im Spiel: die Batterie kann nur aus dem
# PV-Ueberschuss gespeist werden, also erzeugt die PV mehr als den Lokalbezug
# (Haus + WP) - der WP-Lauf ist damit solar gedeckt, auch bei feedin = 0.
# Der kleine Totbereich faengt Leerlauf-Rauschen um 0 W ab.
BATTERIE_LADUNG_MIN_W: float = 50.0
# Kennzeichnung fuer Luecken in der Messung: unterhalb dieser Leistung UND ohne
# Batterie-Bewegung laesst sich die Quelle nicht bestimmen (weder PV noch
# Batterie). Wird als "unklar" ausgewiesen, statt faelschlich als PV.
QUELLE_UNKLAR_MAX_W: float = 0.0

# --- Safety ---
SOLAR_ERROR_MIN_PAUSE_MIN: int = 30

# Wiederholungsintervall des Telegram-Alarms bei fehlenden Solax-Livedaten.
# Nicht "einmal": ein Ausfall, der nach 20 min endet, und einer ueber den
# ganzen Tag muessen unterschiedlich auffallen. 90 min haelt den Kanal
# sichtbar, ohne zu fluten.
STALE_ALARM_MINUTEN: float = 90.0

# --- GPIO / Hardware ---
RELAY_ON_STATE: int = 1
RELAY_OFF_STATE: int = 0
# LCD: Der synchrone I2C-Write laeuft in main.log_system_state() in einem
# Thread mit harter Deadline. Nach 3 Fehl-/Timeout-Versuchen bleibt das
# Display fuer LCD_PAUSE_NACH_FEHLERN_SEC aus, statt die Hauptschleife
# weiter zu belasten. Befund 07.12.2026: 121 min ohne Log-/CSV-Zeile nach
# der ersten Statuszeile - ein haengender Display-Write ist im synchronen
# Pfad die einzige Stelle, die genau dieses Bild ohne Neustart erzeugt.
LCD_WRITE_TIMEOUT_SEC: float = 2.0
# Full-Refresh nach Reinit/Start geschrieben bis zu 80 Zeichen. Diese seltene
# Operation bekommt eine eigene Deadline; inkrementelle Updates bleiben bei 2 s.
LCD_FULL_REFRESH_TIMEOUT_SEC: float = 5.0
LCD_PAUSE_NACH_FEHLERN_SEC: int = 300
LCD_FEHLER_BIS_PAUSE: int = 3
# Sporadische I2C-Haenger (Befund 13.12.2026, 15:16/15:23) fallen einzeln
# aus, dazwischen schreibt das Display normal - der alte Zaehler wurde bei
# JEDEM Erfolg genullt, sodass die Pause nie griff und jede Haenger-Warnung
# ungedrosselt im Log landete. Fehler zaehlen jetzt in einem Fenster;
# die Warnung selbst wird auf LCD_WARNUNG_DROSSEL_SEC gedrosselt.
LCD_FEHLER_FENSTER_SEC: int = 600
LCD_WARNUNG_DROSSEL_SEC: int = 300
# Befund 14.12.2026: Das Display wurde alle 10 s komplett neu geschrieben,
# auch unveraendert - jeder Write ist eine neue I2C-Haenger-Chance. Jetzt:
# nur geaenderte Zeilen/Bereiche schreiben (Display-Cache in HardwareManager)
# und hoechstens alle LCD_MIN_WRITE_SEC ein Full-Refresh als Sicherheitsnetz.
# Befund 15.12.2026: write_lcd() versuchte es dreimal in derselben 2-s-
# Deadline (I2C-Timeout ~1 s + Retry) -> wiederkehrende Meldung "nach 2.0s
# nicht fertig". Jetzt ein Versuch je Zyklus, danach Neuinitialisierung.
# Kein GPIO-Bit-Banging auf SCL/SDA mehr (RPi.GPIO.setup() nimmt dem Kernel-
# I2C die Pins); LCD_BUS_RESET_SEC bleibt nur als Alt-Attribut stehen.
LCD_MIN_WRITE_SEC: float = 2.0
LCD_BUS_RESET_SEC: int = 3600

# --- Network / API ---
# ACHTUNG: Das sind die DEFAULT-Werte. Tatsaechlich verwendet wird
# AppConfig.Heizungssteuerung.API_HOST/API_PORT (config_manager.py importiert
# diese Konstanten als Default) - Port hier NICHT separat pflegen.
API_SERVER_HOST: str = "0.0.0.0"
API_SERVER_PORT: int = 8000
REQUEST_TIMEOUT_SEC: int = 10
HEALTHCHECK_REQUEST_TIMEOUT_SEC: int = 5

# --- Deployment ---
NGINX_PORT: int = 80
NGINX_SSL_PORT: int = 443
