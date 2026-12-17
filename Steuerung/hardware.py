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
        # werden nur geaenderte Zeilen (und innerhalb der Zeile nur der
        # geaenderte Zeichenbereich, 15.12.2026) geschrieben; dieselbe
        # Zeile wird uebersprungen. Der Cache wird bei jedem Fehler und
        # bei Reinit geleert (dann Full-Refresh).
        self._lcd_cache: list[str] = []
        self._lcd_cache_zeit: float = 0.0
        # True, wenn der naechste Schreibvorgang ein Full-Refresh ist.
        self._lcd_vollrefresh_noetig: bool = True
        # Diagnose (Review 15.12.2026): letzter Schreibschritt und letzter
        # Fehlertext - landet bei einem Timeout in der Warnung der
        # Hauptschleife, damit "I2C haengt?" nicht mehr geraten werden muss.
        self._lcd_fortschritt: str = ""
        self._lcd_letzter_fehler: str = ""
        # Nach einem Fehler wird das LCD beim naechsten Schreibversuch neu
        # initialisiert (frisches CharLCD-Objekt statt derselben evtl.
        # desynchronisierten Instanz).
        self._lcd_reinit_noetig: bool = False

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

    @staticmethod
    def _lcd_aenderungsspanne(alt, neu):
        """Erster/letzter geaenderter Zeichenindex (Ende exklusiv).

        Befund 15.12.2026: Statt der ganzen 20-Zeichen-Zeile wird nur der
        geaenderte Bereich geschrieben. Jedes Zeichen kostet ueber den
        PCF8574 mehrere SMBus-Transaktionen - weniger Transaktionen heisst
        weniger Gelegenheiten fuer einen I2C-Haenger und deutlich kuerzere
        Writes. ``None`` = keine Aenderung; ohne Vorzeile (Cache leer) wird
        die ganze Zeile geschrieben.

        Hinweis: Ein GPIO-Bit-Banging auf SCL/SDA (frueres "bus_reset")
        wurde bewusst ENTFERNT: RPi.GPIO.setup() schaltet die Pin-Funktion
        von ALT0 auf GPIO um und nimmt damit dem Kernel-I2C (bcm2835) die
        Pins - der Bus waere danach bis zum Neustart tot. Die Erholung
        laeuft jetzt ueber ein frisches CharLCD-Objekt (Init-Sequenz ueber
        den normalen I2C-Treiber).
        """
        if alt is None or len(alt) != len(neu):
            return 0, len(neu)
        if alt == neu:
            return None
        von = 0
        while von < len(neu) and neu[von] == alt[von]:
            von += 1
        bis = len(neu)
        while bis > von and neu[bis - 1] == alt[bis - 1]:
            bis -= 1
        return (von, bis) if von < bis else None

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
        """Schreibt auf das LCD Display - nur geaenderte Bereiche, EIN Versuch.

        Rueckgabe True = geschrieben oder kein Display vorhanden (Mock-Fall),
        False = Schreibfehler (der Aufrufer zaehlt ihn; der naechste Zyklus
        initialisiert das LCD neu und versucht es erneut).

        Befund 15.12.2026: Der frueher dreifache Retry MIT 50-ms-Pause
        innerhalb eines Aufrufs war die Ursache der wiederkehrenden Meldung
        "LCD-Write nach 2.0s nicht fertig": Ein kernel-seitiger I2C-Timeout
        blockiert rund 1 s; der sofortige zweite Versuch riss dann die
        2-s-Deadline des Aufrufers. Jetzt: ein Versuch, Fehlertext merken,
        beim naechsten Mal frisches CharLCD (Init-Sequenz) + Full-Refresh.
        """
        if self.lcd is None and not CharLCD:
            return True  # keine LCD-Hardware (Mock/Entwicklung)
        if self._lcd_reinit_noetig or self.lcd is None:
            self._lcd_reinit_noetig = False
            self.reinitialisiere_lcd()
        if self.lcd is None:
            return False
        zeilen = [line1.ljust(20)[:20], line2.ljust(20)[:20],
                  line3.ljust(20)[:20], line4.ljust(20)[:20]]
        self._lcd_vollrefresh_noetig = not self._lcd_cache
        try:
            for idx, text in enumerate(zeilen):
                alt = self._lcd_cache[idx] if idx < len(self._lcd_cache) else None
                spanne = self._lcd_aenderungsspanne(alt, text)
                if spanne is None:
                    continue
                von, bis = spanne
                self._lcd_fortschritt = f"Zeile {idx + 1}, Zeichen {von + 1}-{bis}"
                self.lcd.cursor_pos = (idx, von)
                self.lcd.write_string(text[von:bis])
            self._lcd_cache = zeilen
            self._lcd_cache_zeit = time.monotonic()
            self._lcd_vollrefresh_noetig = False
            self._lcd_fortschritt = ""
            self._lcd_letzter_fehler = ""
            return True
        except Exception as e:
            # KEIN Retry in derselben Deadline (s. Docstring).
            self._lcd_cache = []
            self._lcd_vollrefresh_noetig = True
            self._lcd_reinit_noetig = True
            self._lcd_fortschritt = ""
            self._lcd_letzter_fehler = f"{type(e).__name__}: {e}"
            logging.debug("LCD-Write fehlgeschlagen: %s", e)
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
