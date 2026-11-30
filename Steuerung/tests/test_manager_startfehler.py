"""Manager-Anzeige des letzten Startfehlers (Header-Zeile + Option 27).

Die Datei ``letzter_startfehler.txt`` schreibt startfehler_meldung.py, wenn
die Steuerung VOR dem Logging-Setup scheitert (Befund 30.11.2026). Der
Manager muss sie sichtbar machen - und die Warnung wieder zurueckziehen,
sobald die Steuerung danach wieder lief.
"""
import importlib.util
from datetime import datetime
from pathlib import Path

UPDATER_DIR = Path(__file__).resolve().parents[2] / "Updater"
_SPEC = importlib.util.spec_from_file_location(
    "manager_status_sf", UPDATER_DIR / "manager_status.py"
)
manager_status = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(manager_status)

FEHLER = (
    "2026-11-30 18:24:11 +0100 [Import/Start]\n"
    "Traceback (most recent call last):\n"
    '  File "main.py", line 2077, in <module>\n'
    "ImportError: cannot import name 'build_heizungsdaten_zeile' from 'main_state_io'\n"
)
JETZT = datetime(2026, 11, 30, 18, 30, 0)


def _datei(tmp_path, text=FEHLER):
    pfad = tmp_path / "letzter_startfehler.txt"
    pfad.write_text(text, encoding="utf-8")
    return str(pfad)


def test_bom_in_der_datei_stoert_nicht(tmp_path):
    pfad = tmp_path / "letzter_startfehler.txt"
    pfad.write_bytes(b"\xef\xbb\xbf" + FEHLER.encode("utf-8"))
    s = manager_status.startfehler_status(str(pfad), None, JETZT)
    assert s["startfehler_age"] == "5 min"


def test_keine_datei_ist_keiner(tmp_path):
    s = manager_status.startfehler_status(str(tmp_path / "fehlt.txt"), None, JETZT)
    assert s["startfehler_zustand"] == "keiner"
    assert s["startfehler_age"] == "n/a"


def test_aktueller_fehler_ohne_betriebs_snapshot(tmp_path):
    s = manager_status.startfehler_status(_datei(tmp_path), None, JETZT)
    assert s["startfehler_zustand"] == "aktuell"
    assert s["startfehler_age"] == "5 min"
    assert s["startfehler_phase"] == "Import/Start"
    assert s["startfehler_text"].startswith("ImportError: cannot import name")


def test_fehler_aelter_als_snapshot_gilt_als_behoben(tmp_path):
    # Die Steuerung hat NACH dem Fehler wieder einen Snapshot geschrieben.
    s = manager_status.startfehler_status(
        _datei(tmp_path), "2026-11-30 18:29:50", JETZT
    )
    assert s["startfehler_zustand"] == "behoben"


def test_snapshot_vor_dem_fehler_bleibt_aktuell(tmp_path):
    # Die Steuerung hing in der Neustartschleife: last_state.txt ist alt.
    s = manager_status.startfehler_status(
        _datei(tmp_path), "2026-11-30 16:44:40", JETZT
    )
    assert s["startfehler_zustand"] == "aktuell"


def test_kaputte_datei_warnt_im_zweifel(tmp_path):
    s = manager_status.startfehler_status(_datei(tmp_path, "Muell ohne Zeit\n"), None, JETZT)
    assert s["startfehler_zustand"] == "aktuell"
    assert s["startfehler_age"] == "n/a"


def test_leere_datei_wirft_nicht(tmp_path):
    s = manager_status.startfehler_status(_datei(tmp_path, ""), None, JETZT)
    assert s["startfehler_zustand"] == "aktuell"


def test_text_ist_einzeilig_und_gekuerzt(tmp_path):
    lang = FEHLER.rstrip("\n") + " " + "x" * 300 + "\n"
    s = manager_status.startfehler_status(_datei(tmp_path, lang), None, JETZT)
    assert "\n" not in s["startfehler_text"]
    assert len(s["startfehler_text"]) <= 100


def test_collect_status_nimmt_startfehler_nur_wenn_angegeben(tmp_path):
    fehlt = str(tmp_path / "fehlt")
    ohne = manager_status.collect_status(fehlt, fehlt, fehlt, JETZT)
    assert "startfehler_zustand" not in ohne
    mit = manager_status.collect_status(fehlt, fehlt, fehlt, JETZT, _datei(tmp_path))
    assert mit["startfehler_zustand"] == "aktuell"


def test_main_akzeptiert_viertes_argument(tmp_path, capsys):
    fehlt = str(tmp_path / "fehlt")
    assert manager_status.main([fehlt, fehlt, fehlt, _datei(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "startfehler_zustand=aktuell\n" in out
    assert manager_status.main([fehlt, fehlt]) == 2


def test_menue_verdrahtung():
    text = (UPDATER_DIR / "wp-manager-menu.sh").read_text(encoding="utf-8")
    # Status-Aufruf bekommt die Datei, Header wertet sie aus.
    assert "letzter_startfehler.txt" in text
    assert "status_value startfehler_zustand" in text
    assert 'case "$SF_ZUSTAND" in' in text
    # Menueeintrag und Handler (8 Leerzeichen = Hauptmenue)
    assert 'printf "27) ' in text
    assert "\n        27)\n" in text
    # Loeschen verwirft den Header-Cache und die Drossel-Datei.
    block = text[text.index("\n        27)\n"):]
    block = block[: block.index("\n        0) exit 0")]
    assert "header_verwerfen" in block
    assert "startfehler_meldung.json" in block
    assert "wait_for_key" in block
