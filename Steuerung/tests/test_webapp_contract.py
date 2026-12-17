"""Statische Verträge für WebApp-Einheiten, Fehleranzeige und PWA."""
from pathlib import Path
import json
import re


WEBAPP = Path(__file__).resolve().parents[2] / "webapp"
NGINX = Path(__file__).resolve().parents[1] / "Nginx-Konfiguration"


def test_forecast_einheiten_werden_korrekt_angezeigt():
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    assert "kWh/m²" in html
    assert "Summe: ${forecastSum.toFixed(0)} Wh/qm" not in html
    assert "Summe: ${forecastSum.toFixed(0)} Wh/m²" in html
    assert "energy.forecast_today" in html
    assert "fmtForecast(energy.forecast_today)" in html
    assert "W/m²" in html
    assert "pvp.peak_wm2" in html
    assert "W/m²" in html


def _webapp_text():
    return ((WEBAPP / "index.html").read_text(encoding="utf-8")
            + (WEBAPP / "app.js").read_text(encoding="utf-8")
            + (WEBAPP / "app.css").read_text(encoding="utf-8")
            + (WEBAPP / "service-worker.js").read_text(encoding="utf-8"))


def test_statische_fehlerkarten_ueberleben_renderapp():
    """renderApp ersetzt #app per innerHTML - die statischen Karten aus
    index.html (error-panel, card-last-error, card-error-history) muessen
    vorher herausgeloest und danach wieder eingehängt werden, sonst sind
    sie samt Listener nach dem ersten Render fuer immer weg (die
    Fehlerleiste/-historie bliebe leer, der Button tot)."""
    text = _webapp_text()
    assert "bewahren" in text
    for karte in ("'error-panel'", "'card-last-error'", "'card-error-history'"):
        assert karte in text, f"{karte} wird nicht bewahrt"
    assert "knoten.remove()" in text
    assert "el.prepend(...bewahren)" in text


def test_kein_html_entity_in_textcontentLetzteZapfung():
    """&rarr; in textContent wird WOERTLICH angezeigt (kein HTML-Parsing) -
    sichtbar als '&rarr;' in der Lernkarte ('Letzte Zapfung'). Echte
    Pfeile gehoeren als Unicode-Zeichen (\\u2192) in textContent."""
    text = _webapp_text()
    schnitt = text.split("lzEl.textContent")[1].split("lzEl.title")[0]
    assert "&rarr;" not in schnitt


def test_card_icon_farben_definiert():
    """Die Templates setzen card-icon blue/green/orange/purple/red/yellow -
    ohne CSS-Regeln faellt jedes Icon auf die blaue Standardfarbe zurueck."""
    text = _webapp_text()
    for farbe in ("blue", "green", "orange", "purple", "red", "yellow"):
        assert f".card-icon.{farbe}" in text, f".card-icon.{farbe} fehlt im CSS"


def test_keine_doppelten_entscheidungsgrunde_im_erstrender():
    """Beim Erst-Render (renderApp) stand erg.grund zweimal in der
    Entscheidungsbox (rule-grund + u-mt4-Div). Seit dem Aufraeumen
    (14.12.2026) gibt es nur noch EINEN Renderpfad fuer die Regelkarten
    (regelnHtmlBauen) - der Grund wird an genau einer Stelle eingesetzt."""
    text = _webapp_text()
    assert text.count("escapeHtml(erg.grund") == 1, (
        "erwartet: genau 1 Stelle (gemeinsamer Renderpfad regelnHtmlBauen)")


def test_learnkarte_zeigt_zapfzeit_und_zielzeit_mit_vorlauf():
    """Lernkarte (12.12.2026): gelernte Zapfzeit UND die wirksame
    CalcStart-Zielzeit (Zapfzeit - 1 h Vorlauf) anzeigen; ohne
    verlaessliche Lernung den 18:00-Rueckfall offen ausweisen."""
    text = _webapp_text()
    assert "learned_target_hour_wirksam" in text
    assert "Zapfzeit -1h" in text
    assert "Rueckfall 18:00" in text


def test_learnkarte_zeigt_mittags_zapfzeit_und_zielzeit_mit_vorlauf():
    """Lernkarte (12.12.2026): CalcStart-Mittag wie Abend - eigene Zeile
    fuer die gelernte Mittags-Zapfzeit (Band 11-17 Uhr) mit Zielzeit
    (Zapfzeit -1h) bzw. Rueckfall 12:00."""
    text = _webapp_text()
    assert 'id="learn-mittag-target"' in text
    assert "learned_mittag_target_hour_wirksam" in text
    assert "Rueckfall 12:00" in text


def test_service_worker_schliesst_errors_aus():
    """Die Fehlerhistorie (/errors) muss live vom Server kommen - der
    Service Worker darf sie nicht aus dem Cache bedienen (sonst zeigt
    die App veraltete/fehlende Fehler und der 'Letzter Fehler'-Kasten
    bleibt leer)."""
    text = _webapp_text()
    assert "url.pathname === '/errors'" in text


def test_control_api_fehler_werden_nicht_als_erfolg_verschluckt():
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    assert "if (!response.ok)" in html
    assert "API-Fehler ' + response.status" in html


def test_webapp_sortiert_regelhistorie_und_sendet_api_key():
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    assert "regelnDaten = (jd.data || []).sort" in html
    assert "function apiHeaders(extra = {})" in html
    assert "X-API-Key" in html
    assert "headers: apiHeaders({ 'Content-Type': 'application/json' })" in html


def test_webapp_zeigt_override_hinweis_im_regel_tooltip():
    """A2: Der Chart-Tooltip nennt den Override, wenn die Handlung von der
    Regel-Empfehlung abwich (Mindestlaufzeit, Debounce, Sicherheit)."""
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    assert "regelOverride: []" in html
    assert "handlung_override" in html
    assert "tooltipOverride: temperatureHistory.regelOverride" in html


def test_webapp_zeigt_datenalter_der_solardaten():
    """B4b: Das Alter der Solax-Livedaten wird sichtbar (5-min-Granularitaet)."""
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    assert 'id="energy-age"' in html
    assert "setText('energy-age', formatAge(energy.solar_age_s))" in html


def test_webapp_nutzt_die_sperr_einstufung_der_api():
    """Normalzustaende (Boiler heiss, planmaessiger Boiler-Max-Abschluss samt
    Kuehlphase) duerfen in der WebApp nicht als Warnung erscheinen. Die
    Einstufung liefert die API als `blocking_kind`; der hartcodierte
    Code-Vergleich bleibt nur als Rueckfall.
    """
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    assert "mode.blocking_kind" in html
    assert "bkKind === 'info' ? 'badge badge-info' : 'badge badge-warning'" in html


def test_mobile_layout_verhindert_globales_horizontales_scrolling():
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    assert "@media (max-width: 600px)" in html
    assert "grid-template-columns: minmax(0, 1fr)" in html
    assert "overflow-wrap: anywhere" in html
    assert "min-width: 0" in html
    assert ".chart-wrapper.horizontal-mode" in html


def test_quick_status_und_skeleton_sind_vorhanden():
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    assert 'class="quick-status"' in html
    assert 'id="quick-compressor"' in html
    assert 'id="quick-rule"' in html
    assert 'class="skeleton wide"' in html
    assert "Betriebsdaten werden geladen" in html


def test_debug_texte_sind_nicht_mehr_sichtbar_und_leerwerte_einheitlich():
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    for debug_text in ("Script loaded!", "API Request...", "Parsing JSON...", "renderApp() called...", "updateValues() called..."):
        assert debug_text not in html
    assert "const NO_DATA = '—'" in html
    # Fehlerpanel wird per hidden ein-/ausgeblendet (keine Inline-Styles
    # mehr - strikte CSP ohne 'unsafe-inline', Punkt 4).
    assert "errorPanel.hidden = true" in html


def test_touch_ziele_und_chart_hinweis_sind_vorhanden():
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    assert "min-height: 44px" in html
    assert "min-width: 44px" in html
    assert "chart-scroll-hint" in html
    assert "Chart horizontal scrollen" in html


def test_status_polling_hat_timeout_und_verhindert_ueberlappung():
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    # Befund 24.10.2026: 8 s lagen unter der realen /status-Dauer auf dem Pi
    # (Warnschwelle der API 3 s, gemessen 3,7 s) - die WebApp brach ab,
    # obwohl die Werte kurz darauf bereitstanden. 12 s puffern Spitzen.
    assert "const STATUS_TIMEOUT_MS = 12000" in html
    assert "if (statusRequestActive) return" in html
    assert "if (analysisRequestActive) return" in html
    assert "analysisRequestActive = false" in html
    assert "new AbortController()" in html
    assert "cache: 'no-store'" in html
    assert "API_CACHE_BUST" not in html


def test_server_meldet_dieselbe_webapp_grenze():
    """Die API-Warnung nennt exakt den Timeout, den die WebApp nutzt.

    Ohne diesen Abgleich driftet `WEBAPP_STATUS_TIMEOUT_SEC` (Logtext) vom
    `STATUS_TIMEOUT_MS` in index.html weg - das Log wuerde dann eine Grenze
    nennen, die der Client gar nicht mehr hat.
    """
    from api import WEBAPP_STATUS_TIMEOUT_SEC

    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    millisekunden = int(WEBAPP_STATUS_TIMEOUT_SEC * 1000)
    assert f"const STATUS_TIMEOUT_MS = {millisekunden}" in html


def test_live_api_und_service_worker_cache_vertraege():
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    worker = (WEBAPP / "service-worker.js").read_text(encoding="utf-8")
    assert "cache: 'no-store'" in html
    # Frueher stand hier fest: "const CACHE_NAME = 'wp-webapp-shell-v3'".
    # Genau das verhinderte die Fehlererkennung: Der Name aendert sich
    # bewusst, sobald index.html sich aendert. Wer den konkreten Wert
    # festschreibt, muss bei jeder WebApp-Aenderung mitziehen - und tut
    # es nicht. Ein vergessenes Update fuehrt dazu, dass der Browser die
    # alte, kaputte Fassung ausliefert und ein harter Reload nicht
    # hilft (05.10.2026).
    #
    # Geprueft wird deshalb das VERSCHRAENKUNGSMUSTER, nicht die Zahl.
    assert re.search(r"const CACHE_NAME = 'wp-webapp-shell-v\d+'", worker), (
        "CACHE_NAME muss eine Versionsziffer tragen, damit eine geaenderte "
        "WebApp den Cache invalidiert"
    )
    assert "fetch(event.request, { cache: 'no-store' })" in worker
    assert "caches.match(event.request)" in worker
    assert "url.pathname === '/status'" in worker
    assert "url.pathname.startsWith('/history')" in worker
    assert "url.pathname === '/health'" in worker
    assert "url.pathname === '/command'" in worker
    assert "url.pathname.startsWith('/debug/')" in worker


def test_webapp_zeigt_health_und_queue_und_offline_status():
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    assert 'id="header-health"' in html
    assert 'id="control-feedback"' in html
    assert "fetchHealth" in html
    assert "/health?ts=" in html
    assert "Steuerung eingeschränkt" in html
    assert "Befehl eingereiht" in html
    assert "showOfflineState" in html
    assert "visibilitychange" in html
    assert "navigator.onLine" in html
    assert "window.addEventListener('online'" in html
    assert "planned_start_hour" in html
    assert "spätestens:" in html
    assert "formatCalcHour" in html


def test_history_quality_und_api_fehlertext_sichtbar():
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    assert "responseError" in html
    assert "quality.partial" in html
    assert "quality.returned_hours" in html
    assert "quality.sampling_seconds" in html
    assert "quality.stale_end_s" in html


def test_analyse_qualitaetskarte_und_abruf_sind_im_webapp_und_service_worker():
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    worker = (WEBAPP / "service-worker.js").read_text(encoding="utf-8")
    assert 'id="analysis-quality-card"' in html
    assert 'id="analysis-quality-status"' in html
    assert 'id="analysis-quality-summary"' in html
    assert "fetchAnalysis" in html
    assert "/analysis/quality?ts=" in html
    assert "function startAnalysisPolling" in html
    assert "analysisPollTimer" in html
    assert "startAnalysisPolling();" in html
    assert "url.pathname.startsWith('/analysis/')" in worker


    nginx = NGINX.read_text(encoding="utf-8")
    assert "location /api/" not in nginx
    assert "location / {" in nginx
    assert "proxy_pass http://127.0.0.1:8000;" in nginx
    assert "proxy_set_header X-API-Key $http_x_api_key;" in nginx
    assert "proxy_connect_timeout 5s;" in nginx
    assert "proxy_read_timeout 30s;" in nginx


    worker = WEBAPP / "service-worker.js"
    assert worker.exists()
    text = worker.read_text(encoding="utf-8")
    assert "url.pathname === '/status'" in text
    assert "url.pathname.startsWith('/history')" in text


# ------------------------------------------------------------- Fehlerhistorie


def test_webapp_hat_letzten_fehler_mit_zeitstempel():
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    assert 'id="card-last-error"' in html
    assert 'id="last-error-text"' in html
    assert 'id="last-error-time"' in html
    assert 'id="last-error-level"' in html
    assert 'id="error-count-24h"' in html


def test_webapp_hat_knopf_fuer_die_fehlerhistorie():
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    assert 'id="btn-error-history"' in html
    assert 'id="card-error-history"' in html
    assert "toggleErrorHistory" in html
    # Der Knopf muss auch wirklich verdrahtet sein.
    assert "btnHisto.addEventListener" in html


def test_webapp_rendert_fehlerhistorie_mit_zeitstempel():
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    assert "renderErrorHistory" in html
    assert "formatErrorTime" in html
    # Zeitstempel je Zeile, nicht nur als Ueberschrift.
    assert "formatErrorTime(e.timestamp)" in html


def test_webapp_fragt_die_fehler_api_ab():
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    assert "/errors?limit=" in html
    assert "fetchErrors" in html


def test_webapp_benutzt_textcontent_fuer_fehlertexte():
    """Logeintrae duerfen kein HTML einschleusen (XSS)."""
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    assert "text.textContent = e.message" in html


def test_webapp_schleust_kein_fremdes_html_ein():
    """Regression: Fremde API-/Logtexte duerfen NIE per innerHTML gesetzt werden.

    Betroffen waren zuvor (Stand vor dieser Aenderung):
    - ``errorData.error``            (Fehler-API / HTTP-Body)
    - ``e.gewinner`` / ``e.grund``   (Entscheidungslog, Regeltexte aus Config)
    - ``system.exclusion_reason``    (Sperrgrund der Steuerung)
    - ``compressor.runtime_current`` (Laufzeitanzeige)

    Alle vier setzen die Werte jetzt per textContent. Statisches Markup bzw.
    durch Number() sanitisiertes Zahlenmaterial (Solarprofil-Balken,
    Regelliste aus der eigenen Konfiguration) bleibt unveraendert.
    """
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))

    for verbot in ("insertAdjacentHTML", "outerHTML", "document.write"):
        assert verbot not in html, f"{verbot} darf nicht verwendet werden"

    # Keine der verbotenen Stellen darf noch mit innerHTML gearbeitet werden.
    # Kommentarzeilen sind ausgenommen - dort wird das Muster nur benannt.
    verbotene_zeilen = [
        z for z in html.splitlines()
        if "innerHTML" in z
        and not z.lstrip().startswith(("//", "*", "/*"))
        and any(feld in z for feld in (
            "e.grund", "e.gewinner", "errorData.error", "exclusion_reason",
            "runtime_current", "e.message", "letzter.message",
        ))
    ]
    assert not verbotene_zeilen, (
        "Fremde Texte per innerHTML gesetzt:\n" + "\n".join(verbotene_zeilen)
    )

    # ...und sie tauchen jetzt als textContent auf.
    assert "fehlerwert.textContent = (errorData && errorData.error)" in html
    assert "liste.replaceChildren(fehlerzeile)" in html
    assert "regelB.textContent = e.gewinner || 'Keine'" in html
    assert "grund.textContent = e.grund || ''" in html
    assert "val.textContent = system.exclusion_reason" in html
    assert "wert.textContent = compressor.runtime_current" in html


def test_webapp_escapt_regelkarten_texte_in_innerhtml():
    """Regelnamen, Detailtexte und Entscheidungsgruende kommen aus der API/Config
    und landen in den Regelkarten per innerHTML (container.innerHTML = rulesHtml
    bzw. setAppHtml). Sie muessen escaped werden - sonst koennte ein Regeltext
    wie ``<img onerror=...>`` HTML/JS einschleusen. Die Etappen-Zeilen waren
    bereits escaped; Name/Detail/Grund beider Renderpfade sind es jetzt auch.
    """
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    # Unescaped darf es nicht mehr geben (beide Renderpfade: Poll-Update + Voll-Render).
    assert "+ r.name +" not in html
    assert "+ detail +" not in html
    assert "+ (erg.grund || '') +" not in html
    # Escaped muss es jetzt sein.
    assert "escapeHtml(r.name)" in html
    assert "escapeHtml(detail)" in html
    assert "escapeHtml(erg.grund || '')" in html


def test_webapp_hat_keine_inline_handler():
    """Keine Inline-Event-Handler (onclick/onload/...) mehr.

    Inline-Handler sind ein CSP-Blocker: Eine strikte Content-Security-Policy
    ohne 'unsafe-inline' wuerde sie alle brechen. Ausserdem koppeln sie die
    Render-Templates an globale Funktionsnamen. Klicks laufen jetzt ueber
    data-action-Attribute + einen zentralen Delegations-Listener.
    Kommentarzeilen (Erlaeuterungen) sind ausgenommen.
    """
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    # Nur echte Inline-ATTRIBUTE (onclick="...") sind gemeint. JS-Property-
    # Zuweisungen (btn.onclick = function ...) sind CSP-sicher und erlaubt -
    # das negative Lookbehind schliesst ein vorangehendes "." (Property) aus.
    zeilen = [
        z for z in html.splitlines()
        if not z.lstrip().startswith(("//", "*", "/*", "<!--"))
        and re.search(r'(?<![\w.])on(click|change|input|submit|load|error|mouse\w*|key\w*|focus|blur)\s*=', z)
    ]
    assert not zeilen, (
        "Inline-Handler gefunden (CSP-Blocker) - bitte data-action + Delegation "
        "nutzen:\n" + "\n".join(zeilen)
    )
    # Die Delegation muss existieren und die Aktionen abdecken.
    assert "document.addEventListener('click'" in html
    assert "closest('[data-action]')" in html
    for aktion in ("reload", "toggle-rule", "reset-zoom", "toggle-horizontal",
                   "toggle-fullscreen", "load-history", "toggle-mode"):
        assert f"data-action=\"{aktion}\"" in html, f"data-action={aktion} fehlt"
        assert f"action === '{aktion}'" in html, f"Delegation kennt {aktion} nicht"
    # Font wird nicht mehr per Inline-onload aktiviert.
    assert 'id="font-inter"' in html
    assert "getElementById('font-inter')" in html


def test_webapp_boiler_volumen_kein_falscher_fallback():
    """Fehlt boiler.volumen_l in der API, darf die WebApp kein erfundenes
    Volumen (frueher: 150 L) anzeigen - sie zeigt dann nur den Prozentwert.
    """
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    assert "boiler.volumen_l ?? 150" not in html
    assert "boiler.volumen_l != null" in html
    assert "' % warm'" in html


def test_chart_fallback_warnt_statt_still_zu_scheitern():
    """Ohne CDN (Chart.js) bekommt der Nutzer eine sichtbare Meldung."""
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    assert "function showChartUnavailable" in html
    assert "function hideChartUnavailable" in html
    assert 'id="chart-unavailable"' in html
    assert "typeof Chart === 'undefined'" in html
    assert "showChartUnavailable(" in html
    assert "role=\"status\"" in html


def test_aria_live_meldet_kompressor_und_regelwechsel():
    """Screenreader brauchen den betrieblich relevanten Zustandswechsel."""
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    for element_id in ("quick-compressor", "quick-rule"):
        zeile = next(z for z in html.splitlines() if f'id="{element_id}"' in z)
        assert 'aria-live="polite"' in zeile, f"{element_id} ohne aria-live"
        assert 'aria-atomic="true"' in zeile, f"{element_id} nicht atomar"


def test_alle_api_aufe_mit_api_key():
    """Jeder API-Aufruf schickt den Key mit - auch die Leserouten.

    Serverseitig ist der Key nur fuer Schreib-/Exportrouten Pflicht, aber
    das mitschleusen haelt die WebApp konsistent und zukunftssicher.
    """
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    import re
    aufrufe = re.findall(r"fetch\(`\$\{API_BASE\}(/[^`?]+)", html)
    assert aufrufe, "keine API-Aufrufe gefunden"
    for pfad in aufrufe:
        block = html.split(f"fetch(`${{API_BASE}}{pfad}", 1)[1][:400]
        assert "apiHeaders(" in block, f"{pfad} schickt keinen API-Key mit"


def test_versionsangabe_ist_eindeutig_und_aktuell():
    """Die Version darf nicht doppelt und veraltet im HTML stehen."""
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    import re
    # Keine veralteten Versionsnummern mehr irgendwo im Dokument - auch nicht
    # in Kommentaren, die beim naechsten Release sonst wieder zur Vorlage
    # eines falschen Werts werden.
    assert "v1.4.0" not in html, "veraltete Version v1.4.0 noch im HTML"
    # Genau EINE Versionsangabe: die APP_VERSION-Konstante.
    assert html.count("const APP_VERSION = ") == 1
    assert 'id="app-version"' in html
    assert "document.title = `WP Steuerung v${APP_VERSION}`" in html
    versionen = re.findall(r"const APP_VERSION = '([\d.]+)'", html)
    assert len(versionen) == 1, f"mehrere APP_VERSION-Angaben: {versionen}"
    # Die Versionsnummer ist mindestens zweistellig (Schema major.minor.patch).
    assert re.fullmatch(r"\d+\.\d+\.\d+", versionen[0]), versionen[0]


def test_fehlerzaehler_zeigt_tail_einschraenkung():
    """Der 24-h-Zaehler darf keine scheinbar vollstaendige Zahl vortaeuschen."""
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    assert "errorData.vollstaendig === false" in html
    assert "(Log-Tail)" in html
    assert "mind. (Log-Tail)" in html
    assert "anzahl.title = nurTail" in html


def test_webapp_belastet_das_status_polling_nicht():
    """Die Fehlerhistorie wird separat, nicht alle 5 s, abgerufen."""
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    assert "const ERROR_INTERVAL_MS = 60000;" in html


def test_service_worker_install_ueberlebt_ein_fehlendes_asset():
    """Regression (17.10.2026): cache.addAll() ist alles-oder-nichts.

    Es lehnt mit TypeError ab, sobald EINE Antwort keinen 200er-Status hat -
    hier war das /manifest.json (404) bzw. zeitweise ein 429 des Rate-Limits.
    Firefox meldete dann "ServiceWorker script at ... for scope ...
    encountered an error during installation", und die WebApp lief ohne
    Offline-Huelle weiter. Jetzt wird jede Datei einzeln gecacht.
    """
    worker = (WEBAPP / "service-worker.js").read_text(encoding="utf-8")
    assert not re.search(r"cache\.addAll\(\s*APP_SHELL\s*\)", worker), (
        "cache.addAll() ist alles-oder-nichts: ein einzelnes fehlendes Asset "
        "oder ein 429 sprengt die komplette Installation"
    )
    assert re.search(r"cache\.add\(url\)\.catch", worker), (
        "Jede Huelle-Datei muss einzeln und fehlertolerant gecacht werden"
    )


def test_manifest_icons_existieren():
    """Das Manifest verwies auf icon-192/512.png - die Dateien fehlten (404).

    Eine PWA ohne ladbare Icons ist nicht installierbar.
    """
    manifest = json.loads((WEBAPP / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["icons"], "Ohne Icons ist die PWA nicht installierbar"
    for icon in manifest["icons"]:
        assert (WEBAPP / icon["src"]).is_file(), f"Icon {icon['src']} fehlt"


# --- Regression: Die WebApp blieb beim 1. Anlauf leer --------------------
#
# Beobachtet: Die WebApp lud "teilweise erst beim 2. Anlauf oder gar
# nicht". Ursache war ein blockierendes <script src="https://cdn..."> im
# <head>: der HTML-Parser wartet auf die CDN-Antwort, bevor er die Seite
# ueberhaupt aufbaut. Ist das CDN langsam oder nicht erreichbar (Pi im WLAN
# ohne Internet, gesperrtes Netz, captive portal), bleibt die Seite komplett
# LEER - kein <div id="app">, kein Skeleton, kein JavaScript. Beim zweiten
# Versuch liegt die Datei im HTTP-Cache und es funktioniert.
#
# Nachgewiesen im Headless-Browser: mit 20 s langsamem CDN war das Dokument
# nach 9 s 774 Bytes lang und enthielt weder #app noch ein Skeleton.
def test_keine_blockierenden_cdn_skripte_im_head():
    """Chart.js/Zoom kommen lokal; kein blockierender CDN-Request im head."""
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    head = html.split("</head>", 1)[0]

    # Nur echte Tags pruefen, nicht den erlaeuternden Kommentar.
    tags = re.findall(r"<script[^>]*\bsrc\s*=[^>]*>", head)
    for tag in tags:
        assert "cdn." not in tag, (
            f"Das Skript {tag} laedt vom CDN. Ein blockierendes Skript im "
            "<head> haelt den HTML-Parser an: ist das CDN langsam oder nicht "
            "erreichbar, bleibt die Seite komplett leer und laedt erst beim "
            "2. Versuch (HTTP-Cache). Chart.js liegt jetzt lokal unter "
            "webapp/vendor/."
        )
        assert "defer" in tag, (
            f"Das Skript {tag} blockiert den HTML-Parser. 'defer' ist Pflicht."
        )

    assert "https://cdn.jsdelivr.net" not in html, (
        "Die WebApp darf keine CDN-Abhaengigkeit mehr haben"
    )


def test_chart_bibliothek_liegt_lokal_vor():
    """Die lokalen Vendor-Dateien muessen im Repo liegen und referenziert sein."""
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    for datei in ("chart.umd.min.js", "hammer.min.js", "chartjs-plugin-zoom.min.js"):
        assert (WEBAPP / "vendor" / datei).is_file(), (
            f"webapp/vendor/{datei} fehlt - ohne die Datei gibt es keinen Chart"
        )
        assert f"vendor/{datei}" in html, (
            f"index.html laedt {datei} nicht lokal ein"
        )


def test_fonts_blockieren_den_aufbau_nicht():
    """Das Font-Stylesheet darf den Erstaufbau nicht blockieren."""
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    head = html.split("</head>", 1)[0]
    # <noscript> gilt nur ohne JavaScript - dort blockiert nichts.
    head = re.sub(r"<noscript>.*?</noscript>", "", head, flags=re.DOTALL)
    # Nur echte Stylesheet-Links, nicht die preconnect-Vorabverbindungen.
    tags = re.findall(r"<link[^>]*rel=[\"']stylesheet[\"'][^>]*>", head, re.DOTALL)
    for tag in tags:
        if "fonts.googleapis" in tag:
            assert 'media="print"' in tag, (
                "Ein synchrones Font-Stylesheet blockiert den Erstaufbau. "
                "Ohne Internet bleibt die Seite weiss. Erwartet wird das "
                "Muster media=\"print\" (Aktivierung per JS ohne Inline-onload)."
            )
            assert "onload=" not in tag, (
                "Inline-onload ist ein CSP-Blocker - die Aktivierung muss per "
                "JS (app.js: font-inter) erfolgen."
            )


def test_status_polling_plant_sich_auch_offline_neu():
    """Regression: Das Status-Polling stoppte, sobald navigator.onLine false war.

    navigator.onLine ist false, sobald das Geraet kein Internet hat - die
    WebApp laeuft aber ueber Tailscale/Cloudflare oder das lokale WLAN
    trotzdem erreichbar. Ohne Neuplanung war die Schleife fuer immer tot:
    die Anzeige blieb beim letzten Stand stehen und aktualisierte sich nie
    wieder (die Verbindung wurde trotzdem als "verbunden" gemeldet).
    """
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    start = html.index("function startStatusPolling")
    # Block bis zum naechsten "function " auf Zeilenanfang.
    rest = html[start + 10:]
    m = re.search(r"\n\s*function\s+\w+\s*\(", rest)
    block = rest[: m.start()] if m else rest
    assert "!navigator.onLine" in block
    assert re.search(
        r"statusPollTimer = window\.setTimeout\(\s*\(\) => startStatusPolling\(\),",
        block,
    ), (
        "startStatusPolling muss sich nach dem Offline-Zweig neu planen, "
        "sonst stirbt die Schleife endgueltig"
    )


def test_polling_wird_im_hintergrund_gedrosselt():
    """W1 (24.10.2026): Versteckter Tab/offline -> 30-s-Takt statt 5 s.

    Bei `document.hidden` wurde zwar kein Request gemacht, der 5-s-Timer
    weckte Browser und Handy aber weiter auf. Jetzt plant der Offline-/
    Hintergrund-Zweig mit `HIDDEN_POLL_INTERVAL_MS`; beim Verstecken wird
    sofort umgeplant, beim Zurueckkehren aktualisiert `visibilitychange`.
    """
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    assert "const STATUS_INTERVAL_MS = 5000" in html
    assert "const HIDDEN_POLL_INTERVAL_MS = 30000" in html

    # startStatusPolling muss den langen Takt im Hintergrund-Zweig nutzen.
    start = html.index("function startStatusPolling")
    rest = html[start + 10:]
    m = re.search(r"\n\s*function\s+\w+\s*\(", rest)
    block = rest[: m.start()] if m else rest
    assert "HIDDEN_POLL_INTERVAL_MS" in block, (
        "Im Hintergrund/Offline muss der 30-s-Takt verwendet werden"
    )

    # Beim Verstecken wird sofort umgeplant (nicht erst nach dem 5-s-Timer).
    handler_start = html.index("addEventListener('visibilitychange'")
    handler_ende = html.index("window.addEventListener('online'", handler_start)
    handler = html[handler_start:handler_ende]
    assert "if (document.hidden)" in handler, (
        "Beim Verstecken muss sofort neu geplant werden"
    )
    assert "startStatusPolling()" in handler


def test_update_values_bricht_bei_fehlendem_element_nicht_ab():
    """Kein ungeschuetzter Element-Zugriff in updateValues().

    Ein TypeError auf null (Element fehlt: alter Cache, umbenannte id, nicht
    gerendertes Card) wuerde den Rest von updateValues abbrechen - die
    Anzeige bliebe halb aktualisiert, waehrend die Verbindung "verbunden"
    gemeldet wurde.
    """
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    start = html.index("function updateValues()")
    end = html.index("function renderApp()", start)
    block = html[start:end]

    # const x = document.getElementById('id');  ->  x.something
    treffer = re.findall(
        r"const\s+(\w+)\s*=\s*document\.getElementById\([^)]*\)\s*;\s*\n\s*\1\.",
        block,
    )
    assert not treffer, (
        "Ungeschuetzte Element-Zugriffe in updateValues() - ein TypeError auf "
        f"null bricht die Aktualisierung ab: {treffer}"
    )


def test_service_worker_cacht_keine_fehlerseiten():
    """Regression: Eine 429/503-Antwort vergiftete die Offline-Huelle.

    Im HTML-Zweig des Service Workers landete JEDE Antwort im Cache - auch
    eine 429 (Rate-Limit) oder ein 503 ("System not initialized"). Nach
    einem einzigen Fehlversuch lieferte der Browser dann die Fehlerseite
    statt der WebApp. Nachgewiesen im Headless-Browser: der Cache-Eintrag
    fuer "/" hatte Status 429 und den Inhalt der Fehlerseite.
    """
    worker = (WEBAPP / "service-worker.js").read_text(encoding="utf-8")
    html_zweig = worker.split("url.pathname === '/manifest.json'")[1]
    html_zweig = html_zweig.split("return;")[0]
    assert "response.ok" in html_zweig, (
        "Der Service Worker darf nur erfolgreiche Antworten cachen - "
        "sonst wird die Offline-Huelle durch eine 429/503 vergiftet"
    )


def test_history_request_hat_timeout_und_abbruch():
    """Regression: Ein haengender /history-Request blockierte die WebApp.

    loadHistory() hatte weder Timeout noch Abort. Ein Request, der auf dem
    Pi haengt (100.000 CSV-Zeilen im 7-Tage-Fenster bei langsamer
    SD-Karte), liess den Chart dauerhaft leer. Und solange ein Request
    lief, blockierte `if (isLoadingHistory) return;` jede weitere
    Auswahl - der Nutzer konnte das Zeitfenster nicht mehr wechseln.
    """
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    assert "const HISTORY_TIMEOUT_MS = 20000" in html
    start = html.index("async function loadHistory(hours)")
    # Block bis zum naechsten Top-Level-Funktionsaufruf. loadHistory
    # enthaelt verschachtelte Funktionsaufrufe (forEach/map), deshalb
    # zaehlt die Klammerbilanz, nicht die naechste "function ".
    depth = 0
    ende = None
    for i in range(start, len(html)):
        if html[i] == "{":
            depth += 1
        elif html[i] == "}":
            depth -= 1
            if depth == 0:
                ende = i
                break
    assert ende, "loadHistory nicht gefunden"
    block = html[start:ende]

    assert "signal: controller.signal" in block, (
        "loadHistory muss den Request abbrechen koennen"
    )
    assert "historyAbortController.abort()" in block, (
        "Ein neuer Aufruf muss den laufenden Request abbrechen"
    )
    assert "if (isLoadingHistory) return;" not in block, (
        "isLoadingHistory darf keinen weiteren Aufruf blockieren - der "
        "Nutzer muss jederzeit das Zeitfenster wechseln koennen"
    )
    assert "error.name !== 'AbortError'" in block, (
        "Ein abgebrochener Request ist kein Fehler und darf keinen leeren "
        "Chart erzeugen"
    )


def test_app_template_div_balance_und_energie_karte():
    """Regression: Die Energiekarte muss unter der Temperaturkarte stehen.

    Ein zusätzliches `</div>` im setAppHtml-Template schloss den Container
    zu früh. Die Energiekarte rutschte dadurch aus dem Grid und wurde nicht
    mehr unter der Temperaturkarte angezeigt. Der Test prüft deshalb sowohl
    die Div-Bilanz des Templates als auch die Reihenfolge der Karten.
    """
    html = ((WEBAPP / "index.html").read_text(encoding="utf-8") + (WEBAPP / "app.js").read_text(encoding="utf-8") + (WEBAPP / "app.css").read_text(encoding="utf-8"))
    start = html.index("setAppHtml(`") + len("setAppHtml(`")
    end = html.index("`);", start)
    template = html[start:end]

    oeffnet = len(re.findall(r"<div\b", template))
    schliesst = len(re.findall(r"</div>", template))
    assert oeffnet == schliesst, (
        f"setAppHtml-Template hat {oeffnet} <div> und {schliesst} </div> - "
        "die Energiekarte kann dadurch aus dem Grid rutschen"
    )

    temperatur = template.index('<div class="card-title">Temperaturen</div>')
    energie = template.index('<div class="card-title">Energie & Solar</div>')
    aktive_regel = template.index("<!-- Aktive Regel (Pareto) -->")
    assert temperatur < energie < aktive_regel, (
        "Die Energiekarte muss direkt nach der Temperaturkarte und vor der "
        "Aktiven Regel stehen"
    )


# --- Punkte 4+5+6 (09.12.2026): CSP, Cache-Header, SW-Update-Strategie --------
def test_shell_header_csp_und_cache_differenziert():
    """Punkte 4+5 (api.py): Die Huelle bekommt CSP + Revalidierung, Live-Daten
    bleiben no-store, die API (/docs) bekommt KEINE CSP (Swagger braucht
    Inline-Skripte). Die Pruefung laeuft gegen die echten Header-Funktionen.
    """
    import api

    assert api._ist_shell_pfad("/")
    assert api._ist_shell_pfad("/app.js")
    assert api._ist_shell_pfad("/vendor/chart.umd.min.js")
    assert api._ist_shell_pfad("/service-worker.js")
    assert not api._ist_shell_pfad("/status")
    assert not api._ist_shell_pfad("/docs")
    assert not api._ist_shell_pfad("/health")

    csp = api._WEBAPP_CSP
    assert "script-src 'self'" in csp
    # Strikte CSP ohne 'unsafe-inline' (Punkt 3, 10.12.2026): Weder Skripte
    # noch Styles duerfen inline sein. Die WebApp nutzt data-action-
    # Delegation (keine Inline-Handler) und Utility-Klassen + hidden
    # (keine style-Attribute; dynamische Hoehen via data-bh/data-bp).
    assert "unsafe-inline" not in csp, (
        "CSP darf kein unsafe-inline enthalten")
    assert "object-src 'none'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "fonts.googleapis.com" in csp and "fonts.gstatic.com" in csp


def test_hsts_nur_https_und_csp_verstoesse_werden_gemeldet():
    """HSTS + CSP-Meldung (10.12.2026):
    - Strict-Transport-Security nur auf HTTPS-Anfragen (direkt oder per
      X-Forwarded-Proto der Proxies) - auf lokalem HTTP faellt sonst die
      Erreichbarkeit fuer ein Jahr weg.
    - securitypolicyviolation in app.js meldet Verstoesse ans Steuerungs-Log
      (zeigeJsFehler -> /debug/clientfehler, gedrosselt).
    """
    from pathlib import Path

    import api

    quelle = Path(api.__file__).read_text(encoding="utf-8-sig")
    assert "Strict-Transport-Security" in quelle
    assert "max-age=31536000" in quelle
    assert 'request.url.scheme == "https"' in quelle
    assert "x-forwarded-proto" in quelle

    # Live-Verhalten: auf HTTP (TestClient-Standard) kommt KEIN HSTS -
    # fail-closed, damit lokales HTTP nicht eingeschraubt wird.
    from fastapi.testclient import TestClient

    client = TestClient(api.app, raise_server_exceptions=False)
    antwort = client.get("/")
    assert antwort.status_code == 200
    assert "strict-transport-security" not in {
        k.lower() for k in antwort.headers
    }, "HSTS darf auf HTTP nicht gesetzt werden"
    assert "content-security-policy" in {k.lower() for k in antwort.headers}

    # CSP-Meldung in der WebApp vorhanden und an den Fehlerpfad gekoppelt.
    app_js = (WEBAPP / "app.js").read_text(encoding="utf-8")
    assert "securitypolicyviolation" in app_js
    assert "CSP-Verstoss:" in app_js
    assert "zeigeJsFehler(" in app_js


def test_csp_meldung_nennt_quelle_und_zeile():
    """Befund 17.12.2026: "style-src-elem blockiert inline" nennt nicht, WER
    das <style>-Element einfuegt. Die Meldung muss deshalb sourceFile,
    Zeile/Spalte und sample mitnehmen - so ist ein von aussen injiziertes
    Element (Browser-Erweiterung/Uebersetzer) von eigenem Code unterscheidbar.
    """
    app_js = (WEBAPP / "app.js").read_text(encoding="utf-8")
    block = app_js[app_js.index("securitypolicyviolation"):]
    block = block[:2000]
    assert "ev.sourceFile" in block
    assert "ev.lineNumber" in block
    assert "ev.columnNumber" in block
    assert "ev.sample" in block
    assert "ev.effectiveDirective" in block


def test_regelkarte_zeige_gewinner_und_entscheidung_stimmig():
    """Befund 17.12.2026: Die Karte "Aktive Regel" war in sich widerspruechlich.

    Sie zeigte als Aktive Regel die Startregel des laufenden Zyklus
    (CalcStart-Abend), als Gewuenschte Regel den aktuellen Gewinner
    (Abweichung) und die Setpoints des Gewinners (40,1/45 C). Die
    Prioritaeten-Liste markierte aber die Startregel als GEWINNER. Dazu kam
    "Fuehler: Fuehler: Unten" (doppeltes Label) und "EINSCHALTEN empfohlen"
    trotz bereits laufendem Kompressor.
    """
    app_js = (WEBAPP / "app.js").read_text(encoding="utf-8")
    # Gewinner-Markierung nutzt den aktuellen Gewinner, nicht die Startregel.
    assert "const isWinner = gewinnerRegel === r.name" in app_js
    assert "const isWinner = aktiveRegel === r.name" not in app_js
    assert "mode.winner_rule !== undefined && mode.winner_rule !== null" in app_js
    assert "Gewinner: ' + gewinnerName" in app_js
    # Fuehler: kein doppelter Prefix, Fuehler der Entscheidungsregel.
    assert "'Fuehler: ' + mode.active_rule_sensor" not in app_js
    assert "function fuehlerAnzeigeName(" in app_js
    assert "ergEntscheidung && ergEntscheidung.temperaturfuehler" in app_js
    # Laufender Kompressor: "Kompressor laeuft" statt "EINSCHALTEN empfohlen".
    update = _funktionsblock(app_js, "function updateValues()")
    assert "else if (isRunning)" in update
    assert "Kompressor läuft" in update


def test_modus_schalter_aktualisieren_data_active():
    """Befund 17.12.2026: Bademodus liess sich in der WebApp nicht mehr
    deaktivieren.

    Der Klick-/Tastatur-Handler liest den Zustand aus `data-active` am
    `.toggle-switch`. Das Attribut wurde nur beim Erst-Render (renderApp)
    gesetzt; updateValues() setzte bei den 5-s-Updates nur die CSS-Klasse des
    inneren Switch. Nach dem Aktivieren blieb `data-active="false"` stehen -
    jeder weitere Klick sendete deshalb erneut `active=true`.
    """
    app_js = (WEBAPP / "app.js").read_text(encoding="utf-8")
    assert "function setzeSchalterZustand(" in app_js
    assert "el.setAttribute('data-active', wert)" in app_js
    assert "el.setAttribute('aria-checked', wert)" in app_js
    # updateValues() spiegelt den Serverstand auf beide Modus-Schalter.
    assert "setzeSchalterZustand('bademodus', !!mode.bath_active)" in app_js
    assert "setzeSchalterZustand('urlaubsmodus', !!mode.holiday_active)" in app_js
    # toggleMode sendet den umgekehrten Zustand und pflegt den Schalter nach.
    block = app_js[app_js.index("async function toggleMode"):][:500]
    assert "const neu = !currentState" in block
    assert "setzeSchalterZustand(modeName, neu)" in block
    assert "sendControl('set_mode', { mode: modeName, active: neu })" in block


def test_webapp_hat_keine_inline_style_elemente():
    """Die WebApp selbst darf keine Inline-Styles erzeugen (strikte CSP ohne
    'unsafe-inline'). Geprueft wird die gesamte Huelle:
    - kein <style>-Element in HTML/JS (das waere ein style-src-elem-Verstoss),
    - kein style-Attribut in HTML-Markup (style-src-attr-Verstoss),
    - kein createElement('style')/setAttribute('style')/cssText im JS.
    Dynamische Balkenhoehen laufen ueber CSSOM (el.style.height = ...) und
    sind CSP-frei; deshalb wird `fillStyle`/`.style.` hier nicht gesucht.
    """
    index_html = (WEBAPP / "index.html").read_text(encoding="utf-8")
    app_js = (WEBAPP / "app.js").read_text(encoding="utf-8")
    app_css = (WEBAPP / "app.css").read_text(encoding="utf-8")
    # JS/CSS-Kommentare entfernen: Doku-Beispiele wie "<style>-Element" sind
    # kein Markup und wuerden die Suche sonst faelschlich treffen.
    js_ohne_kommentare = re.sub(r"/\*.*?\*/", "", app_js, flags=re.DOTALL)
    js_ohne_kommentare = re.sub(r"(?m)^\s*//.*$", "", js_ohne_kommentare)
    css_ohne_kommentare = re.sub(r"/\*.*?\*/", "", app_css, flags=re.DOTALL)

    for name, text in (("index.html", index_html),
                       ("app.js", js_ohne_kommentare),
                       ("app.css", css_ohne_kommentare)):
        assert not re.search(r"<\s*style\b", text, re.IGNORECASE), (
            f"{name} enthaelt ein inline <style>-Element (style-src-elem)")

    # style-Attribut in HTML-Markup der Huelle/Templates. Das Muster trifft
    # nur echte Attribute (`style="..."`/`style='...'`), nicht fillStyle.
    for name, text in (("index.html", index_html),
                       ("app.js", js_ohne_kommentare)):
        assert not re.search(r"<[^>]*\sstyle\s*=\s*[\"']", text, re.IGNORECASE), (
            f"{name} enthaelt ein style-Attribut (style-src-attr)")
    for muster, hinweis in (
        (r"createElement\s*\(\s*[\"'`]style[\"'`]", "createElement('style')"),
        (r"setAttribute\s*\(\s*[\"'`]style[\"'`]", "setAttribute('style', ...)"),
        (r"\.cssText\s*=", "cssText-Zuweisung"),
        (r"insertRule\s*\(", "CSSStyleSheet.insertRule"),
    ):
        assert not re.search(muster, js_ohne_kommentare), (
            f"app.js nutzt {hinweis} - das wuerde die strikte CSP brechen")


def test_service_worker_aktualisiert_huelle_im_hintergrund():
    """Punkt 6: app.js/app.css/vendor werden stale-while-revalidate (nicht
    cache-first) geliefert - eine geaenderte Huelle kommt ohne vergessenen
    CACHE_NAME-Bump an; offline bleibt der Cache die Rueckfallebene.
    """
    worker = (WEBAPP / "service-worker.js").read_text(encoding="utf-8")
    assert "return cached || aktualisieren" in worker
    assert "event.waitUntil(aktualisieren)" in worker
    # Frueheres cache-first-Muster darf nicht wiederkommen.
    assert "if (cached) return cached;" not in worker
    assert re.search(r"const CACHE_NAME = 'wp-webapp-shell-v\d+'", worker)


# --- Review 14.12.2026: WebApp-Befunde -------------------------------------

def _funktionsblock(quelle, signatur):
    """Quelltext einer Funktion ab `signatur` bis zur schliessenden Klammer.

    Die Klammerbilanz zaehlt verschachtelte Aufrufe mit; die Rumpf-Klammer
    wird ausserhalb der Parameterklammer gesucht (wichtig bei
    Default-Parametern wie `params = {}`).
    """
    start = quelle.index(signatur)
    i = start + len(signatur)
    paren = 0
    while i < len(quelle):
        z = quelle[i]
        if z == "(":
            paren += 1
        elif z == ")":
            paren -= 1
        elif z == "{" and paren == 0:
            break
        i += 1
    depth = 0
    for j in range(i, len(quelle)):
        if quelle[j] == "{":
            depth += 1
        elif quelle[j] == "}":
            depth -= 1
            if depth == 0:
                return quelle[start:j + 1]
    raise AssertionError(f"Ende von {signatur} nicht gefunden")


def test_zoom_plugin_braucht_hammer_vor_dem_plugin():
    """Review 14.12.2026: chartjs-plugin-zoom bindet Pan/Pinch nur, wenn beim
    Laden window.Hammer existiert (`a.default && U(...)`). Ohne Hammer waren
    "Ziehen pan" und Pinch wirkungslos, obwohl die Chart-Leiste beides
    ankuendigt. Ausserdem stand in app.js eine Chart.register-Zeile auf einen
    globalen Namen, den es nicht gibt - das UMD-Global heisst ChartZoom, und
    das Plugin registriert sich beim Laden selbst."""
    app_js = (WEBAPP / "app.js").read_text(encoding="utf-8")
    html = (WEBAPP / "index.html").read_text(encoding="utf-8")
    assert (WEBAPP / "vendor" / "hammer.min.js").is_file(), "vendor/hammer.min.js fehlt"
    assert 'src="vendor/hammer.min.js"' in html
    assert html.index("vendor/hammer.min.js") < html.index(
        "vendor/chartjs-plugin-zoom.min.js"), (
        "Hammer.js muss VOR dem Zoom-Plugin geladen werden")
    assert "Chart.register(chartjsPluginZoom)" not in app_js
    assert "typeof chart.resetZoom === 'function'" in app_js


def test_untensensor_kurve_behaelt_ihre_farbe():
    """Review 14.12.2026: highlightActiveSensor setzte die Dataset-Farbe per
    Object.values(sensorColors)[i]. Das Objekt hat VIER Schluessel (mittig und
    mitte doppelt) - Index 2 traf "mitte" und faerbte die Unten-Kurve samt
    Legende gruen statt orange."""
    app_js = (WEBAPP / "app.js").read_text(encoding="utf-8")
    assert "Object.values(sensorColors)" not in app_js
    assert "const sensorReihenFarben = ['#00d4ff', '#51cf66', '#ffa94d'];" in app_js
    assert "borderColor = sensorReihenFarben[i];" in app_js


def test_temperaturbalken_hat_gruene_naehe_klasse():
    """Review 14.12.2026: updateTemperaturBalken setzte in BEIDEN Zweigen
    is-warning; eine is-ok-Klasse fuer "nah am Ziel" fehlte im CSS."""
    app_js = (WEBAPP / "app.js").read_text(encoding="utf-8")
    css = (WEBAPP / "app.css").read_text(encoding="utf-8")
    assert "else if (wert >= ziel - 3.0) balken.classList.add('is-ok');" in app_js
    assert ".temp-bar-fill.is-ok" in css


def test_regelhistorie_wird_mit_abgebrochen():
    """Review 14.12.2026: /history/regeln lief ohne signal. Der
    HISTORY_TIMEOUT_MS deckte den Aufruf nicht ab; bei haengender Route blieb
    loadHistory stehen, nachdem der Chart schon zerstoert war."""
    app_js = (WEBAPP / "app.js").read_text(encoding="utf-8")
    block = _funktionsblock(app_js, "async function loadHistory(hours)")
    idx = block.index("/history/regeln")
    assert "signal: controller.signal" in block[idx:idx + 600], (
        "Der Regel-Historie-Abruf muss am selben AbortController haengen")
    assert "if (historyAbortController !== controller) return;" in block


def test_health_abruf_blockt_auch_force_wenn_er_laeuft():
    """Review 14.12.2026: fetchHealth umging mit force=true den Laufend-Guard
    (fetchErrors/fetchAnalysis tun das nicht) - zwei parallele Antworten
    konnten ueberholen."""
    app_js = (WEBAPP / "app.js").read_text(encoding="utf-8")
    block = _funktionsblock(app_js, "async function fetchHealth(force = false)")
    assert block.index("if (healthRequestActive) return;") < block.index("if (!force")


def test_hintergrund_stopp_gilt_auch_fuer_health_fehler_analyse():
    """Review 14.12.2026: nach > 1 h verstecktem Tab stoppte nur das
    Status-Polling - Health (30 s), Fehler (60 s) und Analyse (5 min) weckten
    den Browser weiter auf, ohne etwas zu tun."""
    app_js = (WEBAPP / "app.js").read_text(encoding="utf-8")
    assert "function pollingImHintergrundBeendet()" in app_js
    for signatur in ("function startHealthPolling", "function startErrorPolling",
                     "function startAnalysisPolling"):
        block = _funktionsblock(app_js, signatur)
        assert "pollingImHintergrundBeendet()" in block, (
            f"{signatur} stoppt nach 1 h Hintergrund nicht")
    # Beim Sichtbarwerden muessen die gestoppten Timer wieder anlaufen.
    sichtbar = app_js[app_js.index("addEventListener('visibilitychange'"):]
    sichtbar = sichtbar[:sichtbar.index("window.addEventListener('online'")]
    assert "startHealthPolling()" in sichtbar
    assert "startErrorPolling()" in sichtbar


def test_regelkarten_haben_nur_einen_renderpfad():
    """Aufraeumen 14.12.2026: renderApp und updateValues bauten die
    Regelkarten je eigenstaendig - mit abweichenden Detailtexten (der
    Erst-Render kannte weder Mindesttemp/Batterie/Einspeisung noch die
    Etappen-Zeilen, sortierte nicht und hatte einen kuerzeren
    Entscheidungsblock). Jetzt baut regelnHtmlBauen() beide."""
    app_js = (WEBAPP / "app.js").read_text(encoding="utf-8")
    assert app_js.count("function regelnHtmlBauen(") == 1
    # Genau eine Stelle baut die Karte, genau eine die Detailtexte je Typ.
    assert app_js.count("rule-card ' + stateClass") == 1
    assert app_js.count("r.typ === 'mindesttemp'") == 1
    assert app_js.count("r.typ === 'calcstart'") == 1
    # Beide Aufrufer nutzen den Helfer.
    render = _funktionsblock(app_js, "function renderApp()")
    update = _funktionsblock(app_js, "function updateValues()")
    assert "regelnHtmlBauen(priority && priority.regeln" in render
    assert "regelnHtmlBauen(priority.regeln, statusData.regel_ergebnisse, gewinnerName)" in update
    # Kein zweiter, eigener Kartenaufbau mehr.
    assert "priority.regeln.map((r, idx)" not in app_js
    assert "const regelnSortiert = priority.regeln" not in app_js
    # Die Uebersicht haengt weiter am Ende der Liste.
    assert ".join('') + calcStartUebersichtHtml(ergebnisse)" in app_js


def test_chart_achse_bezieht_einschaltpunkt_ein():
    """Aufraeumen 14.12.2026: getBoilerRange beruecksichtigte die
    Einschaltpunkt-Linie nicht - bei warmem Boiler lag sie ausserhalb der
    Achse und wirkte wie 'fehlt'. Leere Werte duerfen die Spreizung nicht
    auf 0 ziehen."""
    app_js = (WEBAPP / "app.js").read_text(encoding="utf-8")
    block = _funktionsblock(app_js, "function getBoilerRange()")
    assert "temperatureHistory.sollwerte" in block
    assert "v === ''" in block, "leerer String darf nicht als 0 in die Achse gehen"
    assert "Number.isFinite(n)" in block


def test_webapp_zeigt_einschaltplan_nur_fuer_naechsten_calcstart():
    """Nutzerwunsch 15.12.2026: Auf der CalcStart-Karte steht
    "Einschalten geplant um HH:MM" (berechneter Etappen-Start = Zeitpunkt,
    um das Etappenziel zu erreichen) - aber nur beim NAECHSTEN anstehenden
    CalcStart (vormittags Mittag, nachmittags Abend).

    Nutzerbefund 15.12.2026: Ist der Boiler schon warm genug (kein
    Heizbedarf) oder das Ziel nicht erreichbar, muss trotzdem ein Hinweis
    mit der Zielzeit dort stehen - vorher verschwand die Zeile ganz."""
    app_js = (WEBAPP / "app.js").read_text(encoding="utf-8")
    css = (WEBAPP / "app.css").read_text(encoding="utf-8")
    assert "function naechsterCalcStart(" in app_js
    assert "function jetztStunde()" in app_js
    assert "function einschaltplanHtml(" in app_js
    assert app_js.count(
        'class="rule-einschaltplan u-einschaltplan">Einschalten geplant um ') == 1, (
        "die Zeile darf nur an EINER Stelle gebaut werden")
    # Nur wenn die naechste anstehende Etappe zu dieser Regel gehoert.
    assert "naechsterCalc && naechsterCalc.name === r.name" in app_js
    assert "einschaltplanHtml(naechsteEtappe)" in app_js
    # Ohne Heizbedarf bzw. bei unerreichbarem Ziel: Hinweis statt leerer Karte.
    assert "Kein Einschalten geplant – Ziel " in app_js
    assert " bereits erreicht</div>" in app_js
    assert " nicht erreichbar</div>" in app_js
    assert "u-einschaltplan-neutral" in app_js
    assert ".u-einschaltplan-neutral" in css
    # Etappen-Zeile ohne Heizbedarf: "kein Heizbedarf, Ziel HH:MM".
    assert "function etappenStartText(" in app_js
    assert "kein Heizbedarf, Ziel " in app_js


def test_webapp_kennzeichnet_auf_nachtsperre_gelegte_zielzeit():
    """Nutzerentscheid 15.12.2026: Liegt die gelernte Zapfzeit (minus
    Vorlauf) hinter der Nachtsperre, ist die Zielzeit auf den Sperrenbeginn
    gelegt. Die WebApp kennzeichnet das als "(Nachtsperre)" statt faelschlich
    als "(gelernt)"."""
    app_js = (WEBAPP / "app.js").read_text(encoding="utf-8")
    assert "const zielGekappt = calc && Number.isFinite(_zielRoh)" in app_js
    assert "? ' (Nachtsperre)'" in app_js
    assert "' (gelernt)'" in app_js


def test_webapp_zeigt_batterie_richtung_und_energiequelle():
    """Nutzerwunsch 15.12.2026: Batterie-Leistung mit Richtung
    ("laedt 312 W" / "entlaedt 450 W") statt nur des Vorzeichen-Rohwerts;
    zusaetzlich die aktuelle Energiequelle (PV/Batterie/Netz)."""
    app_js = (WEBAPP / "app.js").read_text(encoding="utf-8")
    assert "function formatBatterieLeistung(" in app_js
    assert "setText('energy-battery', formatBatterieLeistung(energy.battery_power))" in app_js
    assert "'lädt ' + Math.round(w)" in app_js
    assert "'entlädt ' + Math.round(-w)" in app_js
    assert "${formatBatterieLeistung(energy.battery_power)}</span> W" in app_js
    assert 'id="energy-source"' in app_js
    assert "energy.energy_source" in app_js


def test_steuerbefehl_hat_timeout():
    """Review 14.12.2026: sendControl hatte keinen Timeout - ein haengender
    /control-Aufruf blieb fuer den Nutzer stumm (kein Feedback, keine
    Fehlermeldung)."""
    app_js = (WEBAPP / "app.js").read_text(encoding="utf-8")
    block = _funktionsblock(app_js, "async function sendControl(command, params = {})")
    assert "signal: controller.signal" in block
    assert "controller.abort()" in block
    assert "Zeitüberschreitung - Befehl nicht bestätigt" in block


