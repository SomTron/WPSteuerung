import logging
import asyncio
import time

from hardware_interface import HardwareInterface

try:
    from RPi import GPIO
    from RPLCD.i2c import CharLCD
except ImportError:
    logging.warning("RPi.GPIO oder RPLCD nicht verfügbar. Mocking wird aktiviert (falls nicht auf Raspberry Pi).")
    # Simple Mock classes would go here or be handled by conditional imports
    GPIO = None
    CharLCD = None

class HardwareManager(HardwareInterface):
    def __init__(self, i2c_addr=0x27, i2c_bus=1):
        self.GIO21_PIN = 21  # Kompressor
        self.PRESSURE_SENSOR_PIN = 17 # Druckschalter
        self.lcd = None
        self.i2c_addr = i2c_addr
        self.i2c_bus = i2c_bus
        self.gpio_initialized = False
        # Zeilen-Cache (Befund 14.12.2026): Das Display wurde alle 10 s
        # komplett neu geschrieben, auch wenn sich nichts geaendert
        # hatte - jeder Write ist eine neue I2C-Haenger-Chance. Jetzt
        # werden nur geaenderte Zeilen geschrieben; dieselbe Zeile
        # wird uebersprungen. Der Cache wird bei jedem Fehler und bei
        # Bus-Reset/Reinit geleert (dann Full-Refresh).
        self._lcd_cache: list[str] = []
        self._lcd_cache_zeit: float = 0.0

    def init_gpio(self):
        """Initialisiert GPIO Pins."""
        if GPIO:
            try:
                GPIO.setmode(GPIO.BCM)
                GPIO.setup(self.GIO21_PIN, GPIO.OUT)
                GPIO.setup(self.PRESSURE_SENSOR_PIN, GPIO.IN)  # Legacy: Externer Pull-up vorhanden
                # Sicherstellen, dass Kompressor initial aus ist, falls Logik das verlangt? 
                # Besser: Status quo behalten oder explizit ausschalten.
                # GPIO.output(self.GIO21_PIN, GPIO.LOW) 
                self.gpio_initialized = True
                logging.info("GPIO initialisiert")
            except Exception as e:
                logging.error(f"Fehler bei GPIO Init: {e}")
        else:
            logging.info("Mock GPIO aktiviert (keine echte Hardware)")

    async def init_lcd(self):
        """Initialisiert das LCD Display."""
        if CharLCD:
            try:
                self.lcd = await asyncio.to_thread(
                    lambda: CharLCD('PCF8574', self.i2c_addr, port=self.i2c_bus, cols=20, rows=4)
                )
                self.lcd.clear()
                self._lcd_cache = []
                logging.info("LCD initialisiert")
            except Exception as e:
                logging.error(f"Fehler bei LCD Init: {e}")
                self.lcd = None

    def _erstelle_lcd(self):
        """Erzeugt ein frisches CharLCD-Objekt (nach Bus-Reset/Reinit)."""
        if not CharLCD:
            return None
        try:
            lcd = CharLCD('PCF8574', self.i2c_addr, port=self.i2c_bus,
                          cols=20, rows=4)
            lcd.clear()
            self._lcd_cache = []
            return lcd
        except Exception as e:
            logging.error(f"LCD-Neuinitialisierung fehlgeschlagen: {e}")
            return None

    def bus_reset(self) -> bool:
        """Bus-Erholung: 9 Clock-Pulse auf SCL, um einen verklemmten
        Slave (PCF8574/HD44780) aus der Warteschleife zu holen.

        Standard-I2C-Recovery: SCL als GPIO-Ausgang takten; danach ein
        STOP-Zustand (SDA LOW->HIGH bei SCL HIGH). Defensiv: schlaegt
        etwas fehl, wird das LCD per _erstelle_lcd() ohnehin neu
        erzeugt. Auf dem Pi (Bus 1, SCL=GPIO3, SDA=GPIO2)."""
        if not GPIO:
            return False
        try:
            scl = 3  # BCM GPIO3 = SCL auf Bus 1
            GPIO.setup(scl, GPIO.OUT, initial=GPIO.HIGH)
            for _ in range(9):
                GPIO.output(scl, GPIO.LOW)
                time.sleep(0.001)
                GPIO.output(scl, GPIO.HIGH)
                time.sleep(0.001)
            sda = 2  # BCM GPIO2 = SDA auf Bus 1
            GPIO.setup(sda, GPIO.OUT, initial=GPIO.LOW)
            time.sleep(0.001)
            GPIO.output(sda, GPIO.HIGH)
            time.sleep(0.001)
            logging.info("LCD-Bus-Reset (9 Clock-Pulse) ausgefuehrt")
            return True
        except Exception as e:
            logging.debug("LCD-Bus-Reset fehlgeschlagen: %s", e)
            return False

    def set_compressor_state(self, state: bool) -> bool:
        """Schaltet den Kompressor und bestätigt den Erfolg der GPIO-Schaltung."""
        if not (self.gpio_initialized and GPIO):
            logging.error("GPIO-Schaltung nicht möglich: GPIO nicht initialisiert")
            return False
        try:
            GPIO.output(self.GIO21_PIN, GPIO.HIGH if state else GPIO.LOW)
            return True
        except Exception as e:
            logging.error(f"Fehler beim Schalten des Kompressors: {e}")
            return False

    def read_pressure_sensor(self) -> bool:
        """Liest den Druckschalter. True = OK (Geschlossen?), False = Fehler (Offen?)."""
        # Annahme: Normal Closed? Muss Logik in main.py prüfen.
        # main.py: PRESSURE_SENSOR_PIN = 17 
        # Logik in main.py war: if GPIO.input(PRESSURE_SENSOR_PIN) == GPIO.HIGH (oder LOW?)
        # Standard PullUP -> Wenn Schalter schließt nach GND -> LOW.
        # Ich muss nachsehen, wie es in main.py verwendet wurde.
        if self.gpio_initialized and GPIO:
            try:
                # Returnwert muss zur Logik passen.
                # Legacy logic: raw_value == GPIO.LOW -> OK (True)
                return GPIO.input(self.PRESSURE_SENSOR_PIN) == GPIO.LOW
            except Exception as e:
                logging.error(f"Fehler beim Lesen des Drucksensors: {e}")
                return False # Fehler-Status als Fallback
        return True # Mock: Immer OK

    def write_lcd(self, line1="", line2="", line3="", line4=""):
        """Schreibt auf das LCD Display mit Retry-Logik bei I/O Fehlern.

        Rueckgabe True = geschrieben oder kein Display vorhanden (Mock-
        Fall), False = alle Versuche fehlgeschlagen. Der Aufrufer
        (main.log_system_state) fuehrt den Write im Thread mit Deadline
        aus; hier bleibt nur die synchrone I2C-Logik selbst.
        """
        if not self.lcd:
            return True
        zeilen = [line1.ljust(20)[:20], line2.ljust(20)[:20],
                  line3.ljust(20)[:20], line4.ljust(20)[:20]]
        # Nur geaenderte Zeilen schreiben: unveraenderte Zeilen sind
        # dieselben I2C-Transaktionen ohne neuen Informationswert -
        # jeder Write ist eine Haenger-Chance (Befund 14.12.2026).
        # Der Cache wird bei jedem Fehler geleert, damit der naechste
        # Aufruf einen Full-Refresh macht.
        for attempt in range(3):
            try:
                for idx, text in enumerate(zeilen):
                    if idx < len(self._lcd_cache) and self._lcd_cache[idx] == text:
                        continue
                    self.lcd.cursor_pos = (idx, 0)
                    self.lcd.write_string(text)
                self._lcd_cache = zeilen
                self._lcd_cache_zeit = time.monotonic()
                return True
            except Exception as e:
                self._lcd_cache = []
                if attempt < 2:
                    logging.warning(f"LCD Schreibfehler (Versuch {attempt+1}/3): {e}")
                    # Kurze Pause: Ein sofortiger Voll-Rewrite auf einem
                    # haengenden Bus verlaengert den Timeout nur.
                    time.sleep(0.05)
                else:
                    logging.error(f"LCD Schreibfehler final fehlgeschlagen: {e}")
        return False

    def reinitialisiere_lcd(self) -> bool:
        """Schliesst das alte LCD-Objekt und erzeugt ein frisches.

        Nach einem Bus-Reset, wenn der Bus wieder antwortet, aber das
        alte RPLCD-Objekt (interner SMBus-Handle) haengt. Defensiv:
        schlaegt das Schliessen fehl, wird das neue Objekt trotzdem
        verwendet."""
        alt = self.lcd
        self.lcd = None
        if alt is not None:
            try:
                alt.close()
            except Exception:
                logging.debug("Altes LCD-Objekt nicht schliessbar", exc_info=True)
        neu = self._erstelle_lcd()
        if neu is not None:
            self.lcd = neu
            logging.info("LCD neu initialisiert (nach Bus-Reset)")
            return True
        return False

    def cleanup(self):
        """Bereinigt GPIO und LCD Ressourcen."""
        if self.gpio_initialized and GPIO:
            GPIO.output(self.GIO21_PIN, GPIO.LOW)
            GPIO.cleanup()
            self.gpio_initialized = False
            logging.info("GPIO Cleanup durchgeführt")
        
        if self.lcd:
            try:
                self.lcd.clear()
                self.lcd.write_string("System aus")
                self.lcd.close()
            except Exception as e:
                logging.error(f"Fehler beim LCD Cleanup: {e}")
