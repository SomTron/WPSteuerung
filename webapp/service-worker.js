/*
 * Sicherer PWA-Service-Worker:
 * - cachel nur die statische App-Hülle
 * - /status, /history und Steuernachrichten bleiben immer live im Netz
 */
// v9 (07.11.2026): WebApp-Fehler gehen aus jedem Abrufpfad ins
// Steuerungs-Log (1.10.29) - die Huelle muss beim naechsten Besuch neu
// geladen werden, sonst meldet die alte Version weiterhin nur den
// Statusabruf.
// v8 (24.10.2026): Hintergrund-Polling auf 30 s gedrosselt - die Huelle
// muss beim naechsten Besuch neu geladen werden.
// v10 (08.11.2026): WebApp meldet Fehler mit API-Key (1.10.30) und
// escaped HTML in innerHTML-Einbettungen - die Huelle muss neu geladen
// werden, sonst laeuft die alte Fassung weiter.
// v11 (09.11.2026): CalcStart zeigt die berechnete Startzeit und eine
// gemeinsame Etappen-Uebersicht (1.10.31) - die Huelle muss neu geladen
// werden, sonst laeuft die alte Fassung weiter.
// v12 (09.11.2026): CalcStart-Uebersicht steht als eigener Block am Ende der
// Regelliste (1.10.32) - die Huelle muss neu geladen werden, sonst laeuft die
// alte Fassung weiter.
// v21 (11.11.2026): Abweichungs-Regel respektiert "aktiv": false (1.10.41) -
// die Huelle muss neu geladen werden.
// v23 (12.11.2026): "Start" je Etappe enthaelt den Tief-Aufschlag (geplante
// statt nur rechnerischer Heizzeit-Start, 1.10.43) - sonst zeigt die alte
// Huelle weiter "Start 10:15", obwohl um 08:00 gestartet wird.
// v22 (11.11.2026): CalcStart-Etappen weisen den Mittagsstromtief-Aufschlag im
// Puffer aus (1.10.42) - sonst zeigt die alte Huelle weiter "Puffer 1.4 h",
// waehrend die Regel schon "ZU SPAET" meldet.
// v24 (12.11.2026): Die Energiekarte steht wieder in einer eigenen Zeile direkt
// unter der Temperaturkarte - die Huelle muss neu geladen werden.
// v32 (09.12.2026): Keine Inline-Handler mehr (data-action-Delegation) und
// stale-while-revalidate fuer app.js/app.css/vendor - Huelle neu laden,
// sonst laeuft die alte Fassung weiter.
// v33 (10.12.2026): Keine Inline-style-Attribute mehr (Utility-Klassen +
// hidden; dynamische Balkenhoehen per data-bh/data-bp + CSSOM) - Huelle
// neu laden, sonst laeuft die alte Fassung mit style-Attributen weiter.
// v34 (12.12.2026): Heizraten-Trend in der Lernkarte (1.10.56) - Huelle neu
// laden, sonst fehlt der Trend hinter den Saison-Raten.
// v35 (12.12.2026): /errors vom Cache ausgeschlossen (live); statische
// Fehlerkarten ueberleben das renderApp (1.10.57) - Huelle neu laden.
// v36 (12.12.2026): Lernkarte zeigt Zapfzeit + Zielzeit (Zapfzeit -1h)
// (1.10.58) - Huelle neu laden.
// v37 (12.12.2026): CalcStart-Mittag wie Abend gelernt (Mittags-Zapfzeit
// in der Lernkarte, 1.10.59) - Huelle neu laden.
// v38 (13.12.2026): Health-Timeout 10 s gegen SD-Check-Dauer (1.10.60) -
// Huelle neu laden.
// v39 (14.12.2026): Analyse-Timeout 12 s, eigene Poll-Timer fuer
// Health/Analyse/Fehler (1.10.61) - Huelle neu laden.
// v40 (14.12.2026): WebApp-Review-Fixes (1.10.62) inkl. Hammer.js fuer
// Pan/Pinch des Zoom-Plugins (vendor/hammer.min.js) - Huelle neu laden.
// v41 (14.12.2026): Aufraeumen (1.10.63): ein Renderpfad fuer die
// Regelkarten (regelnHtmlBauen), Achsenspreizung mit Einschaltpunkt -
// Huelle neu laden.
// v42 (15.12.2026): Batterie-Richtung + Energiequelle im Energie-Card
// (1.10.64) - Huelle neu laden.
// v43 (15.12.2026): "Einschalten geplant um HH:MM" fuer den naechsten
// anstehenden CalcStart (1.10.65) - Huelle neu laden.
// v44 (15.12.2026): Zielzeit auf Nachtsperren-Beginn als "(Nachtsperre)"
// kennzeichnen (1.10.66) - Huelle neu laden.
// v45 (15.12.2026): CalcStart-Karte zeigt auch ohne Heizbedarf einen Hinweis
// ("Kein Einschalten geplant - Ziel bereits erreicht", 1.10.67) - Huelle neu laden.
// v46 (17.12.2026): CSP-Verstoss-Meldung mit Quelle (sourceFile:Zeile:Spalte,
// Sample) - sonst steht im Log weiter nur "style-src-elem blockiert inline"
// ohne Hinweis, wer das <style>-Element einfuegt (1.10.68) - Huelle neu laden.
// v47 (17.12.2026): Modus-Schalter aktualisieren data-active/aria-checked
// (Bademodus liess sich nicht mehr deaktivieren, 1.10.69) - Huelle neu laden.
// v48 (17.12.2026): Regelkarte stimmig (Gewinner = winner_rule, Fuehler ohne
// Doppel-Prefix, "Kompressor laeuft" bei laufendem Zyklus, 1.10.70) - Huelle
// neu laden.
const CACHE_NAME = 'wp-webapp-shell-v48';
// v31 (02.12.2026): WebApp-Haertung - Null-Guards in Chart-Button-Handlern,
// NaN-Schutz in der Etappen-Uebersicht, escapeHtml escaped ', Chart-Lade-Retry,
// FIFO-Drossel - Huelle neu laden, sonst laeuft die alte Fassung weiter.
const APP_SHELL = [
    './',
    './index.html',
    './app.css',
    './app.js',
    './manifest.json',
    // Chart.js + Zoom-Plugin liegen lokal im Repo (webapp/vendor/). Sie
    // gehoeren zur Huelle: ohne sie fehlt der Temperaturverlauf, und ein
    // zweiter Netzversuch waere noetig - genau das Symptom "laedt erst beim
    // 2. Anlauf". Die Pfade muessen relativ bleiben, damit sie unter
    // demselben Scope wie die Seite liegen.
    './vendor/chart.umd.min.js',
    './vendor/hammer.min.js',
    './vendor/chartjs-plugin-zoom.min.js',
];

// Ein einzelnes fehlendes Asset hat frueher die KOMPLETTE Installation
// gesprengt: cache.addAll() ist alles-oder-nichts und lehnt mit TypeError ab,
// sobald eine Antwort keinen 200er-Status hat (404 oder 429). Firefox meldete
// dann "ServiceWorker script ... encountered an error during installation"
// (17.10.2026). Jetzt wird jede Datei einzeln gecacht - die Huelle bleibt
// nutzbar, auch wenn ein optionales Asset fehlt.
function cacheAppShell(cache) {
    return Promise.all(APP_SHELL.map(url =>
        cache.add(url).catch(err =>
            console.warn('App-Shell nicht gecacht:', url, err)
        )
    ));
}

self.addEventListener('install', event => {
    event.waitUntil(
        caches.open(CACHE_NAME)
            .then(cache => cacheAppShell(cache))
            .then(() => self.skipWaiting())
    );
});

self.addEventListener('activate', event => {
    event.waitUntil(
        caches.keys()
            .then(keys => Promise.all(
                keys.filter(key => key !== CACHE_NAME)
                    .map(key => caches.delete(key))
            ))
            .then(() => self.clients.claim())
    );
});

self.addEventListener('fetch', event => {
    if (event.request.method !== 'GET') return;
    const url = new URL(event.request.url);
    if (url.origin !== self.location.origin) return;

    // Diese Pfade niemals cachen, damit die Anzeige nicht veraltet.
    if (url.pathname === '/status' || url.pathname === '/health' ||
        url.pathname.startsWith('/history') || url.pathname === '/control' ||
        url.pathname === '/command' || url.pathname === '/config' ||
        url.pathname === '/errors' ||
        url.pathname.startsWith('/analysis/') || url.pathname.startsWith('/debug/')) return;

    if (url.pathname === '/' || url.pathname.endsWith('.html') ||
        url.pathname === '/manifest.json') {
        // HTML/Manifest bevorzugt frisch vom Server laden. Bei Offline-Betrieb
        // dient der letzte bekannte App-Stand als Rueckfallebene.
        event.respondWith(
            fetch(event.request, { cache: 'no-store' })
                .then(response => {
                    // NUR erfolgreiche Antworten cachen. Vorher landete jede
                    // Antwort im Cache - auch eine 429 (Rate-Limit) oder ein
                    // 503 ("System not initialized"). Damit war die
                    // Offline-Huelle nach einem einzigen Fehlversuch
                    // vergiftet: der Browser lieferte danach die
                    // Fehlerseite statt der WebApp. Nachgewiesen im
                    // Headless-Browser: cacheStatus 429 statt 200.
                    if (response && response.ok) {
                        const copy = response.clone();
                        caches.open(CACHE_NAME)
                            .then(cache => cache.put(event.request, copy));
                    }
                    return response;
                })
                .catch(() => caches.match(event.request))
        );
        return;
    }

    // Vendor-Bibliotheken (Chart.js, Zoom-Plugin) + app.css/app.js:
    // stale-while-revalidate. Frueher cache-first: eine geaenderte Huelle
    // wurde erst nach einem vergessenen CACHE_NAME-Bump sichtbar - also
    // potentiell nie. Jetzt sofort aus dem Cache antworten UND im
    // Hintergrund frisch laden + Cache aktualisieren; offline bleibt die
    // letzte Fassung die Rueckfallebene. Ohne diesen Zweig waeren die
    // Bibliotheken offline nicht verfuegbar und der Chart fehlte.
    if (url.pathname.startsWith('/vendor/') ||
        url.pathname === '/app.css' || url.pathname === '/app.js') {
        event.respondWith(
            caches.match(event.request).then(cached => {
                const aktualisieren = fetch(event.request).then(response => {
                    if (response && response.ok) {
                        const copy = response.clone();
                        caches.open(CACHE_NAME)
                            .then(cache => cache.put(event.request, copy));
                    }
                    return response;
                }).catch(() => cached);
                event.waitUntil(aktualisieren);
                return cached || aktualisieren;
            })
        );
    }
});
