"""Tests fuer startfehler_meldung: Fehler VOR dem Logging-Setup duerfen nicht still bleiben.

Befund 30.11.2026: ImportError beim Start von main.py - nur im Journal, das
Programmlog blieb leer, die Anlage stand stundenlang ohne Steuerung.
Hier wird NICHTS echt gesendet (urlopen wird ersetzt).
"""
import os
import subprocess
import sys
import textwrap

import pytest

import startfehler_meldung as sm

STEUERUNG = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

CONFIG = textwrap.dedent(
    """
    [Healthcheck]
    HEALTHCHECK_URL = https://hc-ping.com/abc-123/start

    [Telegram]
    BOT_TOKEN = 123:TOKEN
    CHAT_ID = 42
    """
)


@pytest.fixture
def pfade(tmp_path):
    cfg = tmp_path / "config.ini"
    cfg.write_text(CONFIG, encoding="utf-8")
    return {
        "config_datei": str(cfg),
        "fehler_datei": str(tmp_path / "fehler.txt"),
        "drossel_datei": str(tmp_path / "drossel.json"),
    }


@pytest.fixture
def aufrufe(monkeypatch):
    liste = []

    def fake_post(url, daten, content_type):
        liste.append((url, daten.decode("utf-8")))
        return True

    monkeypatch.setattr(sm, "_post", fake_post)
    return liste


def _fehler():
    try:
        raise ImportError("cannot import name 'x' from 'y'")
    except ImportError:
        return sys.exc_info()


def test_meldet_healthcheck_fail_und_telegram(pfade, aufrufe):
    assert sm.melde_startfehler(*_fehler(), phase="Test", jetzt=1000.0, **pfade) is True
    urls = [u for u, _ in aufrufe]
    # /start wird entfernt, /fail angehaengt
    assert "https://hc-ping.com/abc-123/fail" in urls
    assert any(u.startswith("https://api.telegram.org/bot123:TOKEN/sendMessage") for u in urls)
    tg = next(d for u, d in aufrufe if "telegram" in u)
    assert "chat_id=42" in tg and "ImportError" in tg
    with open(pfade["fehler_datei"], encoding="utf-8") as f:
        assert "ImportError" in f.read()


def test_gleicher_fehler_wird_gedrosselt(pfade, aufrufe):
    assert sm.melde_startfehler(*_fehler(), jetzt=1000.0, **pfade) is True
    anzahl = len(aufrufe)
    # 10 s spaeter (systemd-Neustart): keine zweite Meldung
    assert sm.melde_startfehler(*_fehler(), jetzt=1010.0, **pfade) is False
    assert len(aufrufe) == anzahl
    # nach Ablauf der Drossel wieder
    spaeter = 1000.0 + sm.DROSSEL_MIN * 60 + 1
    assert sm.melde_startfehler(*_fehler(), jetzt=spaeter, **pfade) is True
    assert len(aufrufe) == 2 * anzahl


def test_anderer_fehler_wird_sofort_gemeldet(pfade, aufrufe):
    sm.melde_startfehler(*_fehler(), jetzt=1000.0, **pfade)
    try:
        raise ValueError("etwas anderes")
    except ValueError:
        andere = sys.exc_info()
    assert sm.melde_startfehler(*andere, jetzt=1010.0, **pfade) is True


def test_platzhalter_config_sendet_nichts(tmp_path, aufrufe):
    cfg = tmp_path / "config.ini"
    cfg.write_text(
        "[Healthcheck]\nHEALTHCHECK_URL = https://hc-ping.com/YOUR_UUID_HERE\n"
        "[Telegram]\nBOT_TOKEN = YOUR_BOT_TOKEN_HERE\nCHAT_ID = YOUR_CHAT_ID_HERE\n",
        encoding="utf-8",
    )
    assert sm._lese_config(str(cfg)) == ("", "", "")
    sm.melde_startfehler(
        *_fehler(), config_datei=str(cfg),
        fehler_datei=str(tmp_path / "f.txt"), drossel_datei=str(tmp_path / "d.json"),
    )
    assert aufrufe == []
    assert (tmp_path / "f.txt").exists()  # lokal wird trotzdem dokumentiert


def test_fehlende_config_wirft_nicht(tmp_path, aufrufe):
    assert sm._lese_config(str(tmp_path / "gibts_nicht.ini")) == ("", "", "")


def test_netzfehler_wirft_nicht(pfade, monkeypatch):
    def kaputt(*a, **k):
        raise OSError("kein Netz")

    monkeypatch.setattr(sm.urllib.request, "urlopen", kaputt)
    assert sm.melde_startfehler(*_fehler(), jetzt=1.0, **pfade) is True


def test_excepthook_ruft_urspruenglichen_hook_und_meldet(pfade, monkeypatch):
    gemeldet, original = [], []
    monkeypatch.setattr(sys, "excepthook", lambda *a: original.append(a[0]))
    monkeypatch.setattr(sm, "melde_startfehler", lambda *a, **k: gemeldet.append(a[0]))
    sm.installiere_excepthook("Import")
    sys.excepthook(ImportError, ImportError("x"), None)
    sys.excepthook(KeyboardInterrupt, KeyboardInterrupt(), None)
    assert gemeldet == [ImportError]  # Ctrl+C wird nicht gemeldet
    assert original == [ImportError, KeyboardInterrupt]


def test_echter_importfehler_wird_als_skript_gemeldet(tmp_path):
    """Ende-zu-Ende: ein Skript mit kaputtem Import erzeugt die Fehlerdatei."""
    code = textwrap.dedent(
        f"""
        import sys
        sys.path.insert(0, {STEUERUNG!r})
        import startfehler_meldung as sm
        sm.FEHLER_DATEI = {str(tmp_path / 'fehler.txt')!r}
        sm.DROSSEL_DATEI = {str(tmp_path / 'drossel.json')!r}
        sm.CONFIG_DATEI = {str(tmp_path / 'keine.ini')!r}
        # Defaults der Funktion sind beim Definieren gebunden -> Hook neu bauen
        _orig = sm.melde_startfehler
        sm.melde_startfehler = lambda *a, **k: _orig(
            *a, fehler_datei=sm.FEHLER_DATEI, drossel_datei=sm.DROSSEL_DATEI,
            config_datei=sm.CONFIG_DATEI, **k)
        sm.installiere_excepthook()
        import modul_das_es_nicht_gibt
        """
    )
    ergebnis = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60
    )
    assert ergebnis.returncode == 1
    assert "ModuleNotFoundError" in ergebnis.stderr  # Journal-Traceback bleibt
    inhalt = (tmp_path / "fehler.txt").read_text(encoding="utf-8")
    assert "modul_das_es_nicht_gibt" in inhalt


def test_main_installiert_hook_vor_allen_projekt_importen():
    """Der Hook muss VOR dem ersten Projektimport in main.py stehen."""
    with open(os.path.join(STEUERUNG, "main.py"), encoding="utf-8") as f:
        quelle = f.read()
    hook = quelle.index("installiere_excepthook()")
    assert hook < quelle.index("from config_manager import")
    assert hook < quelle.index("import asyncio")
    assert "_melde_startfehler(" in quelle
