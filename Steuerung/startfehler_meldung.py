"""Meldet Startfehler, die VOR dem Logging-Setup auftreten.

Hintergrund (Befund 30.11.2026): Ein ImportError beim Start von ``main.py``
trat vor ``setup_logging`` auf. Das Programmlog blieb leer, der Traceback
stand nur im Journal, und systemd startete den Dienst alle 10 s neu
(``Restart=always``). Die Anlage war stundenlang ohne Steuerung, ohne dass
jemand etwas bemerkte - auch Telegram (haengt am Logging) schwieg.

Dieses Modul ist deshalb bewusst **nur Standardbibliothek**: es darf bei
keinem kaputten Projektmodul selbst scheitern. Es

  1. schreibt den Traceback in ``letzter_startfehler.txt`` (neben main.py),
  2. sendet einen ``/fail``-Ping mit Traceback an die Healthchecks-URL,
  3. schickt eine Telegram-Nachricht,

und zwar je Fehler hoechstens alle ``DROSSEL_MIN`` Minuten, sonst wuerde
die 10-s-Neustartschleife den Chat fluten. Zugangsdaten werden direkt aus
``config.ini`` gelesen (nicht ueber ConfigManager, der ist selbst Teil des
Imports). Alle Funktionen werfen nie.
"""
from __future__ import annotations

import configparser
import hashlib
import json
import os
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request

_VERZEICHNIS = os.path.dirname(os.path.abspath(__file__))
FEHLER_DATEI = os.path.join(_VERZEICHNIS, "letzter_startfehler.txt")
DROSSEL_DATEI = os.path.join(_VERZEICHNIS, "startfehler_meldung.json")
CONFIG_DATEI = os.path.join(_VERZEICHNIS, "config.ini")

#: Derselbe Fehler wird hoechstens alle so viele Minuten gemeldet.
DROSSEL_MIN = 30.0
#: Timeout je Netzwerkaufruf (Sekunden) und Gesamtwartezeit auf den Versand.
HTTP_TIMEOUT_SEC = 5.0
GESAMT_TIMEOUT_SEC = 12.0
#: So viel Traceback geht in Ping-Body bzw. Telegram-Text.
MAX_TRACE_ZEICHEN = 3000
MAX_TELEGRAM_ZEICHEN = 1500


def _lese_config(pfad: str) -> tuple[str, str, str]:
    """Liefert (healthcheck_url, bot_token, chat_id); leere Strings bei Fehlern."""
    parser = configparser.ConfigParser(interpolation=None)
    try:
        if not parser.read(pfad, encoding="utf-8-sig"):
            return "", "", ""
    except (OSError, configparser.Error):
        return "", "", ""

    def wert(sektion: str, schluessel: str) -> str:
        try:
            text = parser.get(sektion, schluessel, fallback="").strip()
        except configparser.Error:
            return ""
        # Platzhalter aus config.ini.example gelten als "nicht konfiguriert".
        if not text or "YOUR_" in text.upper() or text.startswith("mock_"):
            return ""
        return text

    return (
        wert("Healthcheck", "HEALTHCHECK_URL"),
        wert("Telegram", "BOT_TOKEN"),
        wert("Telegram", "CHAT_ID"),
    )


def _signatur(traceback_text: str) -> str:
    """Stabile Kennung eines Fehlers: letzte Zeile (Typ + Meldung)."""
    zeilen = [z for z in traceback_text.strip().splitlines() if z.strip()]
    letzte = zeilen[-1] if zeilen else ""
    return hashlib.sha1(letzte.encode("utf-8", "replace")).hexdigest()[:16]


def soll_melden(signatur: str, drossel_datei: str = DROSSEL_DATEI,
                jetzt: float | None = None,
                drossel_min: float = DROSSEL_MIN) -> bool:
    """True, wenn dieser Fehler gemeldet werden soll (und merkt sich den Zeitpunkt)."""
    jetzt = time.time() if jetzt is None else jetzt
    try:
        with open(drossel_datei, "r", encoding="utf-8") as f:
            daten = json.load(f)
        if (
            isinstance(daten, dict)
            and daten.get("sig") == signatur
            and 0 <= jetzt - float(daten.get("ts", 0)) < drossel_min * 60
        ):
            return False
    except (OSError, ValueError, TypeError):
        pass
    try:
        tmp = f"{drossel_datei}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"sig": signatur, "ts": jetzt}, f)
        os.replace(tmp, drossel_datei)
    except OSError:
        # Ohne Drossel-Datei lieber melden als schweigen.
        pass
    return True


def _post(url: str, daten: bytes, content_type: str) -> bool:
    try:
        req = urllib.request.Request(
            url, data=daten, method="POST",
            headers={"Content-Type": content_type},
        )
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:  # noqa: S310
            return 200 <= getattr(resp, "status", 200) < 300
    except Exception:  # noqa: BLE001 - Meldung darf nie scheitern
        return False


def _healthcheck_fail(url: str, text: str) -> bool:
    basis = url.rstrip("/")
    for suffix in ("/start", "/fail"):
        if basis.endswith(suffix):
            basis = basis[: -len(suffix)]
    return _post(basis + "/fail", text[-MAX_TRACE_ZEICHEN:].encode("utf-8", "replace"),
                 "text/plain; charset=utf-8")


def _telegram(token: str, chat_id: str, text: str) -> bool:
    daten = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
    return _post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        daten, "application/x-www-form-urlencoded",
    )


def _schreibe_datei(text: str, pfad: str) -> None:
    try:
        with open(pfad, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError:
        pass


def melde_startfehler(
    exc_typ, exc, tb,
    *,
    phase: str = "Start",
    config_datei: str = CONFIG_DATEI,
    fehler_datei: str = FEHLER_DATEI,
    drossel_datei: str = DROSSEL_DATEI,
    jetzt: float | None = None,
) -> bool:
    """Dokumentiert und meldet einen Startfehler. True, wenn gemeldet wurde.

    Wirft nie. Schreibt immer die Fehlerdatei; Netzwerk nur bei neuem
    (nicht gedrosseltem) Fehler.
    """
    try:
        trace = "".join(traceback.format_exception(exc_typ, exc, tb))
        zeitpunkt = time.strftime("%Y-%m-%d %H:%M:%S %z")
        _schreibe_datei(f"{zeitpunkt} [{phase}]\n{trace}", fehler_datei)
        if not soll_melden(_signatur(trace), drossel_datei, jetzt):
            return False

        url, token, chat_id = _lese_config(config_datei)
        letzte_zeile = trace.strip().splitlines()[-1] if trace.strip() else "unbekannt"
        telegram_text = (
            "🛑 WPSteuerung: Startfehler - die Steuerung laeuft NICHT!\n"
            f"Phase: {phase}\n"
            f"{letzte_zeile}\n\n"
            f"{trace[-MAX_TELEGRAM_ZEICHEN:]}\n"
            "Details: journalctl -u wpsteuerung bzw. letzter_startfehler.txt"
        )

        def _senden() -> None:
            if url:
                _healthcheck_fail(url, f"[{phase}] {trace}")
            if token and chat_id:
                _telegram(token, chat_id, telegram_text)

        # Eigener Thread mit Gesamt-Timeout: ein haengender DNS-Lookup darf
        # den (ohnehin kaputten) Start nicht noch weiter aufhalten.
        faden = threading.Thread(target=_senden, daemon=True)
        faden.start()
        faden.join(GESAMT_TIMEOUT_SEC)
        return True
    except Exception:  # noqa: BLE001
        return False


def installiere_excepthook(phase: str = "Import/Start") -> None:
    """Meldet jede unbehandelte Ausnahme (auch beim Import von main.py).

    Wird als Allererstes in main.py installiert. Ctrl+C wird nicht gemeldet;
    der urspruengliche Hook laeuft immer weiter (Traceback im Journal).
    """
    vorher = sys.excepthook

    def _hook(exc_typ, exc, tb):
        try:
            if not issubclass(exc_typ, KeyboardInterrupt):
                melde_startfehler(exc_typ, exc, tb, phase=phase)
        finally:
            vorher(exc_typ, exc, tb)

    sys.excepthook = _hook

