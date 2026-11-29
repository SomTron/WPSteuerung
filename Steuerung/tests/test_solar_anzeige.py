"""Tests: Die Solarwerte in Status und WebApp sind die echten.

Anlass war `PV=330W` um 23:07 Uhr im Telegram-Menue. Nachts liefert
die Gleichstromseite 0 W, die Wechselstromseite dagegen rund 250 W -
`ACPower` ist der Wechselrichterausgang (Haus + Netz), nicht die
Erzeugung.

Gemessen auf dem Pi, Stundenmittel der Betriebsdaten:

    Stunde   DC (W)   AC (W)
    0-4          0    224-250
    9         2914      352
    12        6881     6749

Die WebApp zeigte bislang gar keine Erzeugung, nur den AC-Wert unter
dem Namen "AC-Leistung". Damit war die entscheidende Groesse im Bild
der Anlage unsichtbar.
"""

import os
import re

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
WEBAPP = os.path.join(ROOT, 'webapp', 'index.html')
API = os.path.join(ROOT, 'Steuerung', 'api_status.py')


def _webapp():
    basis = os.path.dirname(WEBAPP)
    with open(WEBAPP, encoding='utf-8') as fh:
        text = fh.read()
    for name in ('app.js', 'app.css'):
        with open(os.path.join(basis, name), encoding='utf-8') as fh:
            text += fh.read()
    return text


def _api():
    with open(API, encoding='utf-8') as fh:
        return fh.read()


def test_status_liefert_die_erzeugung():
    """Ohne diesen Feldnamen kann kein Client die Erzeugung anzeigen."""
    text = _api()
    assert '"pv_generation_w"' in text, (
        "die API liefert die PV-Erzeugung nicht - jeder Client zeigt "
        "weiterhin nur den Wechselrichterausgang"
    )
    assert '"hausverbrauch_w"' in text
    assert '"pv_ueberschuss_w"' in text


def test_erzeugung_und_ac_bleiben_getrennt():
    """Zusammengefasst waere der Unterschied spaeter nicht mehr rekonstruierbar."""
    text = _api()
    assert '"ac_power"' in text, "der AC-Wert fehlt (er wird weiter genutzt)"
    # Zwei verschiedene Felder, keines ersetzt das andere.
    assert '"pv_generation_w"' in text and '"ac_power"' in text


def test_webapp_hat_feld_fuer_die_erzeugung():
    text = _webapp()
    assert 'id="energy-pv"' in text, "kein Feld fuer die PV-Erzeugung"
    assert 'PV-Erzeugung' in text


def test_webapp_aktualisiert_die_erzeugung_bei_jedem_poll():
    """Ein nur einmal gerendertes Feld zeigt dauerhaft den ersten Wert.

    updateValues() setzt die Felder bei jedem Poll. Fehlt eine Zeile,
    bleibt der Wert aus dem initialen Rendern stehen - ohne Fehlermeldung.
    """
    text = _webapp()
    for feld in ('energy-pv', 'energy-haus', 'energy-ac'):
        # setText() oder der direkte Zugriff - beides aktualisiert.
        # Nur setText() faengt fehlende Elemente ab.
        geschrieben = (f"setText('{feld}'" in text
                       or f"getElementById('{feld}')" in text)
        assert geschrieben, (
            f"{feld} wird beim Rendern befuellt, aber bei keinem Poll "
            "aktualisiert - es zeigte dauerhaft den ersten Wert"
        )
    assert 'energy.pv_generation_w' in text
    assert 'energy.hausverbrauch_w' in text


def test_webapp_beschriftet_den_ac_wert_eindeutig():
    """"AC-Leistung" wird leicht als PV gelesen - gerade nachts."""
    text = _webapp()
    assert 'Wechselrichter-Ausgang' in text, (
        "der AC-Wert ist nicht eindeutig beschriftet"
    )
    assert re.search(r'>\s*AC-Leistung\s*<', text) is None, (
        "die alte, mehrdeutige Beschriftung ist noch aktiv"
    )


def test_kein_feld_beschriftet_den_ac_wert_als_pv():
    """Die alte Falle: ein AC-Wert unter der Aufschrift PV."""
    text = _webapp()
    # Erlaubt: "PV-Erzeugung" mit dem Erzeugungswert.
    # Verboten: der AC-Wert direkt unter "PV".
    zeilen = [z for z in text.splitlines() if 'energy-ac' in z]
    for zeile in zeilen:
        if 'title=' in zeile or "getElementById('energy-ac')" in zeile:
            continue
        assert '>PV<' not in zeile and '>PV ' not in zeile, zeile.strip()[:90]


# ---------- Die Anzeige darf nie einfrieren ----------

def test_pollschleife_terminiert_auch_bei_fehler():
    """Beobachtet: WebApp meldete "verbunden", zeigte aber keine Werte mehr.

    `startStatusPolling` rief `await fetchStatus(); startStatusPolling();`
    ohne Schutz. Wirft fetchStatus - etwa weil dessen eigener catch-Block
    an einem fehlenden DOM-Element scheitert -, wird startStatusPolling
    nie erreicht. Die Schleife ist dann beendet, der letzte gute Stand
    bleibt stehen, und die Verbindungsanzeige meldet weiter Verbindung.

    Der try/finally ist die eigentliche Heilung: danach kann kein Fehler
    in der Aktualisierung die Schleife beenden.
    """
    text = _webapp()
    start = text.find("function startStatusPolling(")
    assert start != -1, "startStatusPolling nicht gefunden"
    rumpf = text[start:text.find("\n        function ", start + 10)]
    if not rumpf:
        rumpf = text[start:start + 1400]

    assert "await fetchStatus();" in rumpf
    # Ohne finally kann startStatusPolling() unerreicht bleiben.
    assert "finally" in rumpf, (
        "die Pollschleife terminiert nicht zuverlaessig - ein Fehler in "
        "fetchStatus wuerde sie dauerhaft beenden"
    )
    # Und sie muss auch im Fehlerfall neu terminiert werden.
    finally_idx = rumpf.find("finally")
    nachher = rumpf[finally_idx:]
    assert "startStatusPolling()" in nachher, (
        "im finally wird die naechste Runde nicht geplant"
    )


def _script_block():
    """Der JavaScript-Teil zwischen den script-Tags."""
    text = _webapp()
    return text[text.find("<script>") + 8:text.rfind("</script>")]


def test_script_block_ist_balanciert():
    """Fängt fehlerhafte Ersetzungen, bevor sie auf den Pi gehen.

    Beim Umstellen von `document.getElementById(...).innerHTML = ` auf
    `setAppHtml(` wurde der Abschluss nicht mitgezogen: ein oeffnender
    Klammer, aber weiterhin ein schliessendes Backtick-Semikolon. Die
    Syntaxpruefung des Browsers faellt das erst zur Laufzeit, und auf dem
    Pi heisst das: nichts wird gerendert.

    Deshalb die Bilanz hier - sie hat den Fehler beim selben Durchlauf
    gefangen, in dem er entstanden ist.

    Reihenfolge ist wichtig: erst Kommentare, dann Template-Literale,
    dann normale Strings, zuletzt Zeilenkommentare. Sonst frisst die
    `//`-Regel bei "http://" den Rest der Zeile und ein dann
    unterminierter String verschluckt Zeilen mit Klammern.
    """
    b = re.sub(r"/\*.*?\*/", "", _script_block(), flags=re.S)
    b = re.sub(r"`(?:\\.|[^`\\])*`", "``", b)
    b = re.sub(r"'(?:\\.|[^'\\])*'", "''", b)
    b = re.sub(r'"(?:\\.|[^"\\])*"', '""', b)
    b = re.sub(r"//[^\n]*", "", b)
    for oeffn, zu in (("(", ")"), ("{", "}"), ("[", "]")):
        differenz = b.count(oeffn) - b.count(zu)
        assert differenz == 0, (
            f"{oeffn}{zu} unausgeglichen ({differenz:+d}) - die Syntax ist "
            "gebrochen und die Seite rendert nicht"
        )


def test_alle_direkten_textcontent_zugriffe_sind_ersetzt():
    """Kein `getElementById(x).textContent` mehr ausserhalb der Helfer.

    Jeder solche Zugriff ist ein TypeError, sobald das Element fehlt -
    und ein TypeError mitten in updateValues bricht den Rest ab.
    """
    text = _webapp()
    start = text.find("function setText(")
    ende = text.find("\n        function ", start + 10)
    ausserhalb = text[:start] + text[ende if ende != -1 else len(text):]
    # Kommentare erst entfernen: die Erklaerung von setText erwaehnt das
    # Muster im Klartext und wuerde sonst als Treffer gewertet.
    ausserhalb = re.sub(r"//[^\n]*", "", ausserhalb)
    ausserhalb = re.sub(r"/\*.*?\*/", "", ausserhalb, flags=re.S)
    treffer = re.findall(
        r"getElementById\([^()]*\)\s*\.\s*(?:textContent|className|after|innerHTML)",
        ausserhalb,
    )
    assert not treffer, (
        f"{len(treffer)} ungeschuetzte Zugriffe: {treffer[:5]}"
    )


def test_settext_vertraegt_fehlende_elemente():
    """Ein fehlendes Element darf nicht den Rest der Aktualisierung abbrechen."""
    text = _webapp()
    assert "function setText(id, wert)" in text, "setText fehlt"
    assert "if (!el)" in text, "setText faellt nicht bei fehlendem Element ab"
    assert "console.warn" in text, (
        "ein fehlendes Element wird nicht gemeldet - genau daran ist die "
        "Anzeige still stehen geblieben"
    )
    # Der Energieblock nutzt setText statt direktem .textContent auf null.
    start = text.find("// Energie")
    end = text.find("// System", start)
    block = text[start:end if end != -1 else start + 3000]
    assert "document.getElementById('energy-pv').textContent" not in block, (
        "der Energieblock greift weiterhin direkt auf moeglicherweise "
        "fehlende Elemente zu"
    )
    assert "setText('energy-pv'" in block