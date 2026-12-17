# -*- coding: utf-8 -*-
"""LCD-Schreibpfad des HardwareManager (Review 15.12.2026).

Befund: Trotz Zeilen-Cache und Fehlerpause kam die Meldung "LCD-Write nach
2.0s nicht fertig" weiter. Ursache im Schreibpfad: write_lcd() versuchte es
dreimal MIT 50-ms-Pause in derselben 2-s-Deadline - ein kernel-seitiger
I2C-Timeout (~1 s) plus sofortiger Retry riss die Deadline. Jetzt:
  * nur der GEAENDERTE Zeichenbereich je Zeile (weniger Transaktionen),
  * EIN Versuch (kein Retry in derselben Deadline),
  * nach Fehler: Reinit-Flag + Fehlertext fuer die Diagnose.
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import hardware  # noqa: E402


class _FakeLcd:
    def __init__(self, fehler_ab=None):
        self.aufrufe = []          # (cursor_pos, text)
        self.versuche = 0
        self.cursor_pos = (0, 0)
        self.fehler_ab = fehler_ab  # n-ter Aufruf wirft OSError(110)

    def write_string(self, text):
        self.versuche += 1
        if self.fehler_ab is not None and self.versuche >= self.fehler_ab:
            raise OSError(110, "simulierter I2C-Timeout")
        self.aufrufe.append((self.cursor_pos, text))


def _hw(lcd):
    hw = hardware.HardwareManager()
    hw.lcd = lcd
    return hw


def test_erster_write_schreibt_ganze_zeilen():
    lcd = _FakeLcd()
    hw = _hw(lcd)
    assert hw.write_lcd("L1", "L2", "L3", "L4") is True
    assert len(lcd.aufrufe) == 4
    assert lcd.aufrufe[0] == ((0, 0), "L1".ljust(20))


def test_zweiter_write_schreibt_nur_geaenderten_bereich():
    """Nur die geaenderten Zeichen (Spanne) gehen auf den Bus."""
    lcd = _FakeLcd()
    hw = _hw(lcd)
    z1 = ["T: 12.0C U:45.0", "M:44.0 V:10", "OFF PV:0W Regel", "50% Modus"]
    assert hw.write_lcd(*z1) is True
    lcd.aufrufe.clear()
    z2 = list(z1)
    z2[0] = z1[0].replace("12.0", "12.5")     # Index 6: '0' -> '5'
    assert hw.write_lcd(*z2) is True
    assert lcd.aufrufe == [((0, 6), "5")], lcd.aufrufe


def test_unveraenderte_anzeige_erzeugt_keinen_i2c_verkehr():
    lcd = _FakeLcd()
    hw = _hw(lcd)
    z = ["a", "b", "c", "d"]
    assert hw.write_lcd(*z) is True
    lcd.aufrufe.clear()
    assert hw.write_lcd(*z) is True
    assert lcd.aufrufe == []


def test_fehler_ohne_retry_in_derselben_deadline():
    lcd = _FakeLcd(fehler_ab=1)
    hw = _hw(lcd)
    assert hw.write_lcd("a", "b", "c", "d") is False
    # Genau EIN Versuch: der fruehere Retry (3x mit Pause) riss die
    # 2-s-Deadline des Aufrufers.
    assert lcd.versuche == 1
    assert hw._lcd_reinit_noetig is True
    assert "OSError" in hw._lcd_letzter_fehler
    assert "simulierter I2C-Timeout" in hw._lcd_letzter_fehler
    assert hw._lcd_cache == []


def test_nach_fehler_erfolgt_reinit_und_voller_refresh():
    lcd = _FakeLcd(fehler_ab=1)
    hw = _hw(lcd)
    assert hw.write_lcd("a", "b", "c", "d") is False
    neu = _FakeLcd()
    hw._erstelle_lcd = lambda: neu
    assert hw.write_lcd("a", "b", "c", "d") is True
    assert hw._lcd_reinit_noetig is False
    assert len(neu.aufrufe) == 4, neu.aufrufe   # Cache geleert -> voller Refresh
    assert hw._lcd_letzter_fehler == ""


def test_reinit_fehlschlag_liefert_false(monkeypatch):
    """Ist kein LCD-Objekt da und die Neuinitialisierung scheitert, meldet
    write_lcd False (Fehlerzaehler) statt still 'True'."""
    monkeypatch.setattr(hardware, "CharLCD", object())  # Pi-Fall simulieren
    hw = hardware.HardwareManager()
    hw._erstelle_lcd = lambda: None
    assert hw.write_lcd("a", "b", "c", "d") is False


def test_vollrefresh_flag_wird_bei_erfolg_und_fehler_gesetzt():
    lcd = _FakeLcd()
    hw = _hw(lcd)
    assert hw._lcd_vollrefresh_noetig is True
    assert hw.write_lcd("a", "b", "c", "d") is True
    assert hw._lcd_vollrefresh_noetig is False

    fehler_lcd = _FakeLcd(fehler_ab=1)
    fehler_hw = _hw(fehler_lcd)
    assert fehler_hw.write_lcd("a", "b", "c", "d") is False
    assert fehler_hw._lcd_vollrefresh_noetig is True


def test_ohne_lcd_hardware_ist_write_lcd_harmlos(monkeypatch):
    """Entwicklungs-/Mock-Fall (kein RPLCD installiert): stilles True."""
    monkeypatch.setattr(hardware, "CharLCD", None)
    hw = hardware.HardwareManager()
    assert hw.write_lcd("a", "b", "c", "d") is True
