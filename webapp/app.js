// --- Fehleranzeige UND Log-Meldung (BUGFIX 23.10.2026/07.11.2026) -----
        // Ein Fehler im Renderpfad liess die Oberflaeche stumm leer: alle
        // Werte blieben auf "-", waehrend der Verbindungstext unveraendert
        // stehen blieb. In der Konsole stand die Ursache, auf dem Handy war
        // sie nicht erreichbar. Deshalb wird JEDER Fehler oben in der Leiste
        // angezeigt (und bleibt dort stehen, bis man sie schliesst) UND ins
        // Steuerungs-Log gemeldet. Das ist Diagnose, kein Ersatz fuer
        // try/catch.
        //: Wie oft DERSELBE Fehlertext hoechstens an den Server geht. Der
        //: Server drosselt zusaetzlich auf 5 Minuten (api.py,
        //: `_MELDUNG_DROSSEL_SEC`); hier wird nur der Netzanteil begrenzt -
        //: der Statusabruf laeuft alle 5 s, ein Dauer-Timeout wuerde sonst
        //: 12 POSTs je Minute erzeugen.
        const SERVER_MELDUNG_DROSSEL_MS = 60000;
        //: Text -> Zeitstempel der letzten Servermeldung.
        const _zuletztAnServer = new Map();

        function zeigeJsFehler(text, typ) {
            // 1) IMMER ins STEUERUNGS-LOG melden - unabhaengig davon, ob die
            //    Leiste existiert und ob derselbe Text dort schon steht.
            //    Frueher hing die Meldung am Anzeigepfad: fehlte das Element
            //    (alte gecachte Huelle) oder stand der Text bereits in der
            //    Leiste, war der Fehler im Log unsichtbar.
            meldeAnServer(text, typ);
            // 2) Zusaetzlich sichtbar anzeigen (Diagnose, kein Ersatz fuer
            //    try/catch).
            try {
                const leiste = document.getElementById('js-fehler');
                if (!leiste) return;
                // Dieselbe Meldung nicht wiederholen: Ein dauerhafter
                // Timeout (alle 5 s) wuerde die Leiste sonst endlos fuellen.
                if (leiste.textContent.indexOf(text) !== -1) return;
                const zeit = new Date().toLocaleTimeString();
                const zeilen = (leiste.textContent + '[' + zeit + '] ' + text + '\n')
                    .split('\n');
                // Nur die letzten 15 Meldungen behalten.
                leiste.textContent = zeilen.slice(-16).join('\n');
                leiste.hidden = false;
            } catch (_ignoriert) { /* Anzeige darf nie selbst scheitern */ }
        }

        // Schreibt eine Meldung ins Steuerungs-Log (WARNUNG, s. api.py
        // `/debug/clientfehler`). Auf dem Handy gibt es keine Konsole - ohne
        // diesen Weg bleibt ein Fehler auf dem Geraet des Nutzers.
        // `typ` ist optional und ordnet die Zeile ein ('status', 'historie',
        // 'health', 'analyse', 'errors', 'befehl', 'js').
        function meldeAnServer(text, typ) {
            try {
                const meldung = String(text == null ? '' : text).slice(0, 500);
                const jetzt = Date.now();
                const vorher = _zuletztAnServer.get(meldung);
                if (vorher !== undefined && jetzt - vorher < SERVER_MELDUNG_DROSSEL_MS) {
                    return;  // gerade erst gemeldet - der Server hat sie schon
                }
                _zuletztAnServer.set(meldung, jetzt);
                // #5: FIFO - nur die AELTESTEN Eintraege entfernen, nicht alles
                // leeren. Vorher setzte .clear() die Drossel komplett zurueck -
                // ein Dauerfehler konnte danach kurz mehrfach POSTen.
                while (_zuletztAnServer.size > 50) {
                    const aelteste = _zuletztAnServer.keys().next().value;
                    _zuletztAnServer.delete(aelteste);
                }
                // `API_BASE` wird erst weiter unten per `const` gesetzt. Ein
                // Fehler VOR dieser Zeile wuerde beim Zugriff einen
                // ReferenceError (Temporal Dead Zone) ausloesen - dann gilt
                // der eigene Origin als Rueckfall, statt die Meldung zu
                // verlieren.
                let basis = '';
                try { basis = API_BASE; } catch (_tdz) { basis = ''; }
                fetch((basis || window.location.origin) + '/debug/clientfehler', {
                    method: 'POST',
                    cache: 'no-store',
                    keepalive: true,
                    // apiHeaders(): Der Endpunkt ist seit dem Security-Audit
                    // (11/2026) API-Key-pflichtig. Ohne den Header antwortet der
                    // Server mit 401 (Key gesetzt) bzw. 503 (Key leer) - und die
                    // Meldung waere genau dann unsichtbar, wenn sie gebraucht wird.
                    headers: apiHeaders({ 'Content-Type': 'application/json' }),
                    body: JSON.stringify({
                        meldung: meldung,
                        typ: String(typ || 'webapp').slice(0, 80),
                        seite: String(location.pathname).slice(0, 120),
                        version: (typeof APP_VERSION === 'undefined' ? '?' : APP_VERSION)
                    })
                }).catch(function () { /* Meldung ist Diagnose, kein Muss */ });
            } catch (_ignoriert) { /* niemals selbst scheitern */ }
        }
        window.addEventListener('error', function (ev) {
            const ort = ev.filename ? ' (' + ev.filename.split('/').pop() + ':' + ev.lineno + ')' : '';
            zeigeJsFehler('JS-Fehler: ' + (ev.message || 'unbekannt') + ort, 'js');
        });
        window.addEventListener('unhandledrejection', function (ev) {
            const g = ev.reason;
            zeigeJsFehler('Promise-Fehler: ' + (g && g.message ? g.message : String(g)), 'promise');
        });
        // CSP-Verstoesse sichtbar machen: Seit der strikten CSP (api.py)
        // wuerde ein blockiertes Skript/Style sonst nur in der
        // Browser-Konsole stehen - auf dem Handy unsichtbar. Der Listener
        // meldet wie die uebrigen JS-Fehler ans Steuerungs-Log
        // (zeigeJsFehler -> meldeAnServer, 60-s-Drossel je Text dort).
        // CSP-Verstoss mit Quelle melden (Befund 17.12.2026): Die nackte
        // Meldung "style-src-elem blockiert inline" verraet nicht, WER das
        // <style>-Element einfuegt. `style-src-elem` steht fuer ein inline
        // eingefuegtes <style>-Element (Style-Attribute waeren
        // `style-src-attr`, CSSOM wie `el.style.width = ...` ist CSP-frei).
        // Der eigene Code erzeugt nirgends ein <style>-Element - ohne
        // sourceFile/lineNumber/columnNumber/sample ist aber nicht zu
        // unterscheiden, ob eine Browser-Erweiterung/ein Uebersetzer oder
        // ein alter gecachter Huelle-Stand den Verstoss ausloest.
        window.addEventListener('securitypolicyviolation', function (ev) {
            const direktive = ev.violatedDirective || ev.effectiveDirective || 'unbekannt';
            const blockiert = ev.blockedURI || 'inline';
            const datei = ev.sourceFile ? String(ev.sourceFile).split('/').pop() : '';
            const stelle = datei
                ? ' (' + datei + (ev.lineNumber ? ':' + ev.lineNumber : '')
                    + (ev.columnNumber ? ':' + ev.columnNumber : '') + ')'
                : '';
            const auszug = ev.sample ? ' [' + String(ev.sample).slice(0, 80) + ']' : '';
            zeigeJsFehler(
                'CSP-Verstoss: ' + direktive + ' blockiert ' + blockiert + stelle + auszug,
                'csp'
            );
        });

        const API_BASE = window.location.origin;
        // EINZIGE Versionsangabe der WebApp (Badge + Dokumenttitel).
        // Vorher stand dieselbe Version doppelt im HTML und war veraltet.
        // Bei jedem Release mit dem Log-Verzeichnisnamen abgleichen.
        // 1.10.29: WebApp-Fehler gehen jetzt aus JEDEM Abrufpfad ins
        // Steuerungs-Log (vorher nur Statusabruf/JS-Fehler).
        // 1.10.30: WebApp meldet Fehler mit API-Key (Endpunkt ist seit dem
        // Security-Audit geschuetzt); escapeHtml gegen HTML/JS-Injection.
        // 1.10.41: Abweichungs-Regel respektiert endlich "aktiv": false
        // (das Feld fehlte in der Config und wurde ignoriert).
        // 1.10.43: "Start" ist jetzt die GEPLANTE Einschaltzeit (Ziel minus
        // Heizzeit UND Mittagsstromtief-Aufschlag). Vorher stand dort nur
        // "Ziel minus Heizzeit" (10:15), waehrend die Regel mit Aufschlag
        // rechnete und um 08:00 startete. Ausserdem heisst das Tief jetzt
        // durchgaengig "Mittagsstromtief" (Haushaltsstrom, nicht Zapfungen).
        // 1.10.42: CalcStart-Etappen zeigen den Mittagsstromtief-Aufschlag im
        // Puffer (vorher stand "Puffer 1.4 h" neben "ZU SPAET" der Regel).
        // 1.10.51: Keine Inline-Handler mehr (data-action-Delegation) -
        // Voraussetzung fuer die strikte CSP (api.py); Huelle per
        // Cache-Header + Service-Worker-v32 immer frisch.
        // 1.10.52: CSP-Verstoesse (securitypolicyviolation) werden wie
        // JS-Fehler ans Steuerungs-Log gemeldet; HSTS serverseitig (api.py).
        // 1.10.53: Bade-/Urlaubs-Schalter als role="switch" mit tabindex +
        // aria-checked; Enter/Leertaste schalten wie ein Klick (A11y).
        // 1.10.54: Keine Inline-style-Attribute mehr (Utility-Klassen +
        // hidden; dynamische Balkenhoehen per data-bh/data-bp + CSSOM) -
        // Voraussetzung fuer die strikte CSP ohne 'unsafe-inline'.
        // 1.10.56: Heizraten-Trend in der Lernkarte (letzte N zaehlfaehige
        // Zyklen vs. vorherige N/Basis, Pfeil + %) - macht eine
        // Verschlechterung sichtbar, die der EWMA verschleiert.
        // 1.10.57 (12/2026): Statische Fehlerkarten (error-panel,
        // card-last-error, card-error-history) ueberleben jetzt das
        // renderApp-innerHTML (wurden vorher beim ersten Render samt
        // Listener geloescht); doppelter Entscheidungsgrund im
        // Erst-Render entfernt; Null-Guards in updateConnectionStatus;
        // "&rarr;" in textContent durch echtes Pfeilzeichen ersetzt;
        // doppelte className-Zuweisungen entfernt; tote Funktionen
        // addToHistory/updateChartSollwert entfernt; Card-Icon-Farben
        // (blue/green/...) im CSS definiert.
        // 1.10.58 (12/2026): Lernkarte zeigt gelernte Zapfzeit UND die
        // wirksame CalcStart-Zielzeit (Zapfzeit - 1 h Vorlauf) bzw.
        // "noch nicht verlaesslich (Rueckfall 18:00)".
        // 1.10.59 (12/2026): CalcStart-Mittag wie Abend - Lernkarte zeigt
        // zusaetzlich die gelernte Mittags-Zapfzeit (Band 11-17 Uhr) und
        // ihre wirksame Zielzeit (Zapfzeit -1h, sonst Rueckfall 12:00).
        // 1.10.60 (13.12.2026): Health-Timeout 10 s (der SD-Check im
        // Health-Endpunkt darf die 5-s-Deadline nicht reißen - Befund
        // 13.12.2026, WebApp-Meldung "Health-API Zeitueberschreitung").
        // 1.10.61 (14.12.2026): Analyse-Timeout 12 s; Health/Analyse/
        // Fehler laufen ueber eigene Timer statt nur nach erfolgreichem
        // Statusabruf (Befund 14.12.2026, 10:00-10:03: alle vier Abrufe
        // timeouteten gleichzeitig - ein haengender Statusabruf riss
        // die anderen Polls mit, weil fetchStatus sie startete).
        // 1.10.62 (14.12.2026): WebApp-Review-Befunde behoben:
        // "Unten"-Kurve war nach dem ersten Poll gruen statt orange
        // (Object.values ueber ein Objekt mit doppeltem Farbwert), die
        // Temperaturbalken-Farblogik setzte in beiden Zweigen is-warning
        // (is-ok fehlte im CSS), /history/regeln lief ohne Abbruch/Timeout,
        // fetchHealth-Force umging den Laufend-Guard, das Polling-Stopp
        // nach 1 h Hintergrund galt nur fuers Status-Polling, /control
        // hatte keinen Timeout, und das Zoom-Plugin braucht Hammer.js
        // (vendor/hammer.min.js) fuer Pan/Pinch - die fruehere
        // Chart.register-Zeile zeigte auf einen Namen, den es nicht gibt.
        // 1.10.63 (14.12.2026): Aufraeumen - die doppelte Regelkarten-
        // Renderlogik (renderApp + updateValues) ist jetzt EINE Funktion
        // regelnHtmlBauen(); getBoilerRange bezieht die Einschaltpunkt-
        // Linie in die Achsenspreizung ein.
        // 1.10.64 (15.12.2026): Batterie-Leistung zeigt die Richtung
        // ("laedt 312 W" / "entlaedt 450 W") statt nur des Rohwerts;
        // neue Zeile "Energiequelle" (PV/Batterie/Netz) wie in der
        // Log-Statuszeile.
        // 1.10.65 (15.12.2026): "Einschalten geplant um HH:MM" auf der
        // CalcStart-Karte - nur beim naechsten anstehenden CalcStart
        // (vormittags Mittag, nachmittags Abend), berechnet aus dem
        // Etappen-Start (Ziel minus Heizzeit/Aufschlaege).
        // 1.10.66 (15.12.2026): Auf den Nachtsperren-Beginn gelegte Zielzeit
        // wird als "(Nachtsperre)" statt "(gelernt)" gekennzeichnet.
        // 1.10.67 (15.12.2026): CalcStart-Karte zeigt auch ohne Heizbedarf
        // (Boiler schon warm genug -> alle Etappenziele erreicht) bzw. bei
        // unerreichbarem Ziel den Hinweis "Kein Einschalten geplant - Ziel
        // HH:MM bereits erreicht/nicht erreichbar" und die Etappen-Zeile
        // "kein Heizbedarf, Ziel HH:MM" statt einer sinnlosen Startzeit.
        // 1.10.69 (17.12.2026): Modus-Schalter (Bademodus/Urlaubsmodus)
        // fuehren data-active/aria-checked bei jedem Statusabruf nach; vorher
        // blieb data-active nach dem Aktivieren auf "false" und der Bademodus
        // liess sich in der WebApp nicht mehr deaktivieren.
        // 1.10.70 (17.12.2026): Regelkarte stimmig - "Gewinner" in Liste und
        // Zusammenfassung ist der aktuelle Gewinner (winner_rule) statt der
        // Startregel des laufenden Zyklus, "Fuehler" ohne doppeltes Prefix
        // und zeigt den Fuehler der Entscheidungsregel, "Kompressor laeuft"
        // statt "EINSCHALTEN empfohlen" bei laufendem Zyklus.
        const APP_VERSION = '1.10.70';
        document.title = `WP Steuerung v${APP_VERSION}`;
        document.addEventListener('DOMContentLoaded', () => {
            const versionBadge = document.getElementById('app-version');
            if (versionBadge) versionBadge.textContent = 'v' + APP_VERSION;
        });
        const STATUS_TIMEOUT_MS = 12000;
        const STATUS_INTERVAL_MS = 5000;
        // W1 (24.10.2026): Ist der Tab versteckt oder das Geraet offline,
        // wird nicht alle 5 s aufgewacht - ein Request faellt dort ohnehin
        // aus. Der 30-s-Takt spart Timer-Wakeups, Akku und Pi-Last; beim
        // Zurueckkehren aktualisiert `visibilitychange` sofort.
        const HIDDEN_POLL_INTERVAL_MS = 30000;
        // Backlog-Punkt 3 (OFFENE_BEFUNDE.md): Nach > 1 h verstecktem Tab den
        // Poll ganz aussetzen (keine Timer-Wakeups mehr). Beim Sichtbarwerden
        // startet `visibilitychange` die Schleife sofort neu.
        const HIDDEN_STOP_AFTER_MS = 3600000;
        // 7-Tage-Fenster liest bis zu 100.000 CSV-Zeilen - auf dem Pi
        // ueber eine langsame SD-Karte kann das dauern. 20 s sind grosszuegig,
        // aber endlich: danach bricht der Request ab, statt endlos zu haengen.
        const HISTORY_TIMEOUT_MS = 20000;
        // Optionaler Schreibschutz. Den Key einmalig im Browser hinterlegen:
        // localStorage.setItem('wp_api_key', 'DEIN_KEY');
        const NO_DATA = '—';
        const HEALTH_INTERVAL_MS = 30000;
        const HEALTH_TIMEOUT_MS = 10000;
        const ANALYSIS_INTERVAL_MS = 300000;
        const ANALYSIS_TIMEOUT_MS = 12000;
        const isFiniteNumber = (value) => typeof value === 'number' && Number.isFinite(value);
        const valueOrDash = (value) => value === null || value === undefined || value === '' ? NO_DATA : value;

        // Setzt den Text eines Elements, ohne bei fehlendem Element zu werfen.
        // `document.getElementById(id).textContent` ist ein TypeError, sobald
        // das Element fehlt - und ein TypeError mitten in updateValues bricht
        // den Rest der Aktualisierung ab. Genau daran ist die Anzeige
        // stehen geblieben: Verbindung gemeldet, aber keine Werte mehr.
        // Rueckgabe: true, wenn geschrieben wurde (fuer die Selbstpruefung).
        function setText(id, wert) {
            const el = document.getElementById(id);
            if (!el) {
                if (!setText.gemeldet) {
                    setText.gemeldet = true;
                    console.warn('setText: Element fehlt:', id);
                    // Ins Steuerungs-Log (1.10.29): Ein fehlendes Element ist
                    // die Ursache fuer "Verbindung steht, Werte bleiben leer" -
                    // genau der Befund vom 23.10.2026 (alte gecachte Huelle).
                    meldeAnServer('setText: Element fehlt: ' + id, 'ui');
                }
                return false;
            }
            el.textContent = wert;
            return true;
        }
        setText.gemeldet = false;

        // Escaped einen beliebigen Text fuer die sichere Einbettung in innerHTML.
        // Verhindert, dass aus der API/Config stammende Strings (Regelnamen,
        // Saison, Wochentagskuerzel) HTML/JS einschleusen koennen.
        function escapeHtml(wert) {
            if (wert == null) return '';
            var s = String(wert);
            s = s.split(String.fromCharCode(38)).join(String.fromCharCode(38) + 'amp;');
            s = s.split(String.fromCharCode(60)).join(String.fromCharCode(38) + 'lt;');
            s = s.split(String.fromCharCode(62)).join(String.fromCharCode(38) + 'gt;');
            s = s.split(String.fromCharCode(34)).join(String.fromCharCode(38) + 'quot;');
            // #3: Auch das einfache Anführungszeichen escapen (Defense-in-depth,
            // falls Attribute kuenftig mit einfachen Quotes gebaut werden).
            s = s.split(String.fromCharCode(39)).join(String.fromCharCode(38) + '#39;');
            return s;
        }

        // Formatiert eine Dezimalstunde als "HH:MM" (z. B. 12.25 -> "12:15").
        // Top-Level, weil sowohl die Regelzeilen als auch die gemeinsame
        // CalcStart-Uebersicht sie brauchen.
        function formatCalcHour(value) {
            if (value == null || !Number.isFinite(Number(value))) return NO_DATA;
            const h = Number(value);
            const hour = Math.floor(h);
            const minute = Math.round((h - hour) * 60);
            const carry = minute === 60;
            return String((hour + (carry ? 1 : 0)) % 24).padStart(2, '0') + ':' + String(carry ? 0 : minute).padStart(2, '0');
        }

        // Batterie-Leistung mit Richtung (Nutzerwunsch 15.12.2026): Der
        // Solax-Rohwert allein (+/-) ist nicht selbsterklaerend.
        //   + = laedt, - = entlaedt (energy_source.py).
        // Rueckgabe OHNE Einheit - " W" steht im Template dahinter.
        function formatBatterieLeistung(wert) {
            if (wert == null || wert === '' || !Number.isFinite(Number(wert))) return NO_DATA;
            const w = Number(wert);
            if (w > 0.5) return 'lädt ' + Math.round(w);
            if (w < -0.5) return 'entlädt ' + Math.round(-w);
            return '0';
        }

        // Gemeinsame Etappen-Uebersicht ueber BEIDE CalcStart-Regeln.
        //
        // Nutzerwunsch 09.11.2026. Wichtig: Das ist NUR eine Anzeige. Die
        // Regeln rechnen getrennt (CalcStart-Mittag gegen target_mittag_uhr,
        // CalcStart-Abend gegen die Abendzeit) - die Uebersicht fuehrt die
        // beiden Ergebnisse nebeneinander, damit man beide Etappen mit
        // berechneter Startzeit und Entscheidung auf einen Blick sieht.
        // Sie steht bewusst NICHT in einer Regelzeile, sondern als eigener
        // Block am Ende der Regelliste - sonst liest es sich, als gehoerte
        // die Abend-Etappe zur Mittag-Regel.
        function calcStartUebersichtHtml(regelErgebnisse) {
            const sammel = [];
            ['CalcStart-Mittag', 'CalcStart-Abend'].forEach(function(nm) {
                const erg = (regelErgebnisse || []).find(e => e && e.name === nm);
                const plan = erg && erg.regel_dict && Array.isArray(erg.regel_dict.etappen)
                    ? erg.regel_dict.etappen : [];
                plan.forEach(function(e) { sammel.push({ regel: nm, e: e, ein: erg.einschalten }); });
            });
            if (!sammel.length) return '';
            return '<div class="rule-uebersicht u-uebersicht">' +
                '<div class="u-uebersicht-head">' +
                'CalcStart-Uebersicht: beide Etappen (Anzeige - die Regeln rechnen getrennt)</div>' +
                sammel.map(function(x) {
                    const p = Number(x.e.puffer_h);
                    const pTxt = Number.isFinite(p)
                        ? (p >= 0 ? 'Puffer ' + p.toFixed(1) + ' h' : 'ZU SP&Auml;T ' + Math.abs(p).toFixed(1) + ' h')
                        : '';
                    const fCls = !Number.isFinite(p) ? 'u-text-secondary'
                        : (p < 0 ? 'u-color-bad' : (p < 0.5 ? 'u-color-warn' : 'u-color-ok'));
                    const status = x.ein === true ? ' <span class="u-color-ok u-fw600">EIN</span>'
                        : (x.ein === false ? ' <span class="u-color-bad">AUS</span>' : '');
                    // BUGFIX 11.11.2026: Der Puffer enthaelt jetzt den
                    // Mittagsstromtief-Aufschlag (wie die Regel ihn rechnet).
                    // Ohne diese Zeile war nicht erklaerbar, warum "Puffer
                    // 1.4 h" neben einem "ZU SPAET" der Regel stand.
                    const dip = Number(x.e.dip_aufschlag_h);
                    const dipTxt = (Number.isFinite(dip) && dip > 0)
                        ? ' <span class="u-color-warn">(Mittagsstromtief' +
                          (x.e.dip_label ? ' ' + escapeHtml(x.e.dip_label) : '') +
                          ': Start ' + dip.toFixed(1) + ' h fr&uuml;her)</span>'
                        : '';
                    return '<div class="rule-etappe u-etappe">' +
                        '<span class="u-etappe-name-wide">' + escapeHtml(x.e.name) + status + '</span>' +
                        '<span>' + escapeHtml(etappenStartText(x.e)) + '</span>' +
                        '<span>' + (Number.isFinite(Number(x.e.solltemperatur_c)) ? Number(x.e.solltemperatur_c).toFixed(0) : '?') + '&deg;C ' + escapeHtml(x.e.temperaturfuehler) + '</span>' +
                        '<span class="' + fCls + '">' + pTxt + dipTxt + '</span>' +
                        '</div>';
                }).join('') +
                '<div class="u-hinweis">' +
                'Start = geplanter Einschaltzeitpunkt (Ziel minus Heizzeit und Mittagsstromtief) &middot; ' +
                'Mittagsstromtief = gelernte Stunden mit hohem Haushaltsstrom (Kochen), ' +
                'die nicht als Heizzeit z&auml;hlen &middot; ' +
                'Puffer = Reserve bis zum Ziel nach Abzug des 0,5-h-Sicherheitspuffers (negativ = zu sp&auml;t)</div></div>';
        }

        // Naechster anstehender CalcStart (Nutzerwunsch 15.12.2026): In der
        // WebApp soll NUR bei der naechsten faelligen Etappe stehen, wann
        // eingeschaltet werden muss, um ihr Ziel zu erreichen (vormittags
        // CalcStart-Mittag, nachmittags CalcStart-Abend). "Anstehend" =
        // die wirksame Zielzeit (target_hour) liegt noch vor uns; sind beide
        // vorbei, bleibt die Zeile leer.
        function jetztStunde() {
            const d = new Date();
            return d.getHours() + d.getMinutes() / 60.0;
        }

        function naechsterCalcStart(regelErgebnisse, jetztH) {
            const jetzt = Number.isFinite(jetztH) ? jetztH : jetztStunde();
            const kandidaten = [];
            (regelErgebnisse || []).forEach(function(e) {
                if (!e || typeof e.name !== 'string' || e.name.indexOf('CalcStart') !== 0) return;
                const plan = e.regel_dict || {};
                const etappen = Array.isArray(plan.etappen) ? plan.etappen : [];
                if (!etappen.length) return;
                const et = etappen.find(function(x) { return x && x.dringendste; }) || etappen[0];
                const ziel = Number(plan.target_hour != null ? plan.target_hour
                    : (et && et.ziel_uhr != null ? et.ziel_uhr : NaN));
                if (!Number.isFinite(ziel)) return;
                kandidaten.push({ name: e.name, etappe: et, ziel: ziel });
            });
            if (!kandidaten.length) return null;
            const anstehend = kandidaten
                .filter(function(k) { return k.ziel >= jetzt; })
                .sort(function(a, b) { return a.ziel - b.ziel; });
            return anstehend.length ? anstehend[0] : null;
        }

        // Etappen-Text fuer Detailzeile und Etappen-Liste.
        // Ohne Heizbedarf (hours_needed <= 0, Boiler schon warm genug) oder
        // bei unerreichbarem Ziel gibt es keine sinnvolle Startzeit - dann
        // steht dort der Grund mit der Zielzeit (Nutzerbefund 15.12.2026).
        function etappenStartText(etappe, zielHinweis) {
            const hinweis = zielHinweis || '';
            const ziel = formatCalcHour(etappe.ziel_uhr);
            const bedarf = Number(etappe.hours_needed);
            if (Number.isFinite(bedarf) && bedarf <= 0) {
                return 'kein Heizbedarf, Ziel ' + ziel + hinweis;
            }
            return 'Start ' + formatCalcHour(etappe.start_uhr) + ' → ' + ziel + hinweis;
        }

        // Zeile "Einschalten geplant um HH:MM" bzw. der Hinweis, dass KEIN
        // Start geplant ist (Ziel bereits erreicht / nicht erreichbar).
        // Nutzerbefund 15.12.2026: Bei warmem Boiler verschwand die Zeile
        // bisher ganz - die Karte sagte nichts mehr ueber den geplanten Plan.
        function einschaltplanHtml(etappe) {
            if (!etappe) return '';
            const ziel = formatCalcHour(etappe.ziel_uhr);
            if (etappe.erreichbar === false) {
                return '<div class="rule-einschaltplan u-einschaltplan u-einschaltplan-neutral">' +
                    'Kein Einschalten geplant – Ziel ' + escapeHtml(ziel) +
                    ' nicht erreichbar</div>';
            }
            const bedarf = Number(etappe.hours_needed);
            if (Number.isFinite(bedarf) && bedarf <= 0) {
                return '<div class="rule-einschaltplan u-einschaltplan u-einschaltplan-neutral">' +
                    'Kein Einschalten geplant – Ziel ' + escapeHtml(ziel) +
                    ' bereits erreicht</div>';
            }
            if (!Number.isFinite(Number(etappe.start_uhr))) return '';
            return '<div class="rule-einschaltplan u-einschaltplan">Einschalten geplant um ' +
                escapeHtml(formatCalcHour(etappe.start_uhr)) + '</div>';
        }

        // Baut den Inhalt von #rules-list: Regelkarten (prioritaetssortiert)
        // inklusive Etappen-Zeilen, Entscheidungsgruenden und der gemeinsamen
        // CalcStart-Uebersicht am Ende.
        //
        // EIN Renderpfad fuer den Erst-Render (renderApp) und das Poll-Update
        // (updateValues). Vorher gab es zwei Fassungen mit abweichenden
        // Inhalten: der Erst-Render kannte weder Mindesttemp/Batterie/
        // Einspeisung noch die Etappen-Zeilen, hatte einen kuerzeren
        // Entscheidungsblock und sortierte nicht - bis der erste Poll ihn
        // ersetzte (Aufraeumen 14.12.2026).
        function regelnHtmlBauen(regeln, regelErgebnisse, gewinnerRegel) {
            if (!Array.isArray(regeln)) {
                return '<div class="rule-detail">Keine Konfiguration geladen</div>';
            }
            const ergebnisse = Array.isArray(regelErgebnisse) ? regelErgebnisse : [];
            // Naechster anstehender CalcStart: nur bei ihm erscheint die
            // Zeile "Einschalten geplant um HH:MM" (Nutzerwunsch 15.12.2026).
            const naechsterCalc = naechsterCalcStart(ergebnisse, jetztStunde());
            const regelnSortiert = regeln.slice().sort(function(a, b) { return b.prio - a.prio; });
            return regelnSortiert.map(function(r, idx) {
                // Gewinner der aktuellen Bewertung (nicht die Startregel des
                // laufenden Zyklus - Befund 17.12.2026: die Liste markierte
                // sonst eine andere Regel als "GEWINNER" als die Karte
                // "Gewuenschte Regel" nannte).
                const isWinner = gewinnerRegel === r.name;
                let detail = '';
                let etappenHtml = '';
                let einschaltTxt = '';
                if (r.typ === 'pv') detail = 'Sensor: ' + r.sensor + ' | PV >= ' + r.schwellwert + 'W | ' + r.ein + '-' + r.aus + ' C';
                else if (r.typ === 'komfort') detail = 'Notfall ' + r.notfall + 'C | Komfort ' + r.ein + 'C | MinPV ' + r.min_pvid + 'W';
                else if (r.typ === 'zeitfenster') detail = r.start + '-' + r.ende + ' Uhr | Sensor: ' + (r.sensor || 'mitte') + ' | max ' + r.ein + 'C | PV >= ' + r.min_pv + 'W';
                else if (r.typ === 'abweichung') detail = 'Sensor: ' + r.sensor + ' | Soll ' + r.soll + 'C | +' + r.ein + 'K / -' + r.aus + 'K';
                else if (r.typ === 'wochenende') detail = 'Aktiv: ' + (r.aktiv ? 'Ja' : 'Nein') + ' | Fruehestens ' + r.fruehestens_uhr + ' Uhr';
                else if (r.typ === 'forecast') detail = 'Vorheiz ' + r.vorheiz_c + 'C | max ' + r.max_c + 'C | schlecht<=' + r.schlecht_wmq + ' | gut>=' + r.gut_wmq + ' Wh/qm';
                else if (r.typ === 'adaptivepv') detail = 'Basis ' + r.basis_w + 'W | Sensor: ' + r.sensor + ' | max ' + r.max_c + 'C';
                else if (r.typ === 'calcstart') {
                    const calcErg = ergebnisse.find(e => e && e.name === r.name) || null;
                    const calc = calcErg && calcErg.regel_dict;
                    const planned = calc ? ' | geplant: ' + formatCalcHour(calc.planned_start_hour) : '';
                    const latest = calc ? ' | spätestens: ' + formatCalcHour(calc.spaetester_start_hour) : '';
                    const needed = calc && Number.isFinite(Number(calc.hours_needed)) ? ' | Heizzeit: ' + Number(calc.hours_needed).toFixed(1) + ' h' : '';
                    // Weicht die Zielzeit von der Konfiguration ab, ist es die
                    // GELERNTE Zapfzeit (z. B. Abend 18:53 statt 17:00).
                    const zielGelernt = calc && r.ziel_uhr != null
                        && Math.abs(Number(calc.target_hour) - Number(r.ziel_uhr)) > 0.01;
                    // Liegt die gelernte Zapfzeit (minus Vorlauf) hinter der
                    // Nachtsperre, ist die Zielzeit auf den Sperrenbeginn
                    // GELEGT (z. B. 19:00). Das als "(Nachtsperre)" ausweisen
                    // statt faelschlich als "(gelernt)" (Nutzerentscheid
                    // 15.12.2026).
                    const _zapf = Number(calc && calc.learned_zapf_hour);
                    const _vorlauf = Number(calc && calc.ziel_vorlauf_h);
                    const _zielRoh = Number.isFinite(_zapf)
                        ? Math.max(0, _zapf - (Number.isFinite(_vorlauf) ? _vorlauf : 0))
                        : NaN;
                    const zielGekappt = calc && Number.isFinite(_zielRoh)
                        && Number(calc.target_hour) < _zielRoh - 0.01;
                    const zielHinweis = zielGekappt ? ' (Nachtsperre)'
                        : (zielGelernt ? ' (gelernt)' : '');
                    const etappen = calc && Array.isArray(calc.etappen) ? calc.etappen : [];
                    // "Einschalten geplant um HH:MM" (Nutzerwunsch 15.12.2026):
                    // NUR beim naechsten anstehenden CalcStart (vormittags
                    // Mittag, nachmittags Abend). Die Zeit ist der berechnete
                    // Etappen-Start (Ziel minus Heizzeit/Aufschlaege). Ohne
                    // Heizbedarf (Ziel erreicht) bzw. bei unerreichbarem Ziel
                    // steht dort seit 1.10.67 stattdessen der Hinweis, dass kein
                    // Einschalten geplant ist (Nutzerbefund 15.12.2026).
                    const naechsteEtappe = naechsterCalc && naechsterCalc.name === r.name
                        ? naechsterCalc.etappe : null;
                    einschaltTxt = einschaltplanHtml(naechsteEtappe);
                    if (etappen.length) {
                        // Mehrere Bedarfszeitpunkte (Nutzerentscheidung
                        // 05.11.2026): der Plan steht in
                        // regel_dict.etappen - je Etappe Zielzeit,
                        // berechnete Startzeit (Ziel minus Heizzeit)
                        // und Restpuffer. Die dringendste Etappe
                        // bestimmt die aktuelle Entscheidung.
                        // Nutzerwunsch 09.11.2026: Die BERECHNETE
                        // Startzeit steht jetzt auch im Detailtext
                        // ("Mittag Start 10:30 -> 12:00").
                        // `planned`/`latest` gelten NUR fuer die
                        // Ein-Ziel-Rechnung und zeigen
                        // `max(jetzt, ...)` - bei Etappen sind die
                        // Etappenwerte (Start/spaetestens/Puffer)
                        // die massgebliche Auskunft.
                        // BUGFIX 11.11.2026: Der Etappen-Puffer
                        // enthaelt seit dieser Fassung denselben
                        // Mittagsstromtief-Aufschlag wie die Entscheidung
                        // (vorher zeigte er "Puffer 1.4 h", waehrend
                        // die Regel "ZU SPAET" meldete).
                        // Rohtext mit Unicode-Zeichen: Das Escaping erfolgt
                        // einmalig beim Rendern (escapeHtml(detail)) - hier
                        // NICHT vor-escapen (sonst Doppel-Escaping) und keine
                        // HTML-Entities verwenden (wuerden sonst zu Text).
                        detail = 'Etappen: ' + etappen.map(e => e.name + ' ' + etappenStartText(e, zielHinweis) +
                            ' (' + Number(e.solltemperatur_c).toFixed(0) + '°C ' + e.temperaturfuehler + ')').join(' · ');
                        etappenHtml = '<div class="rule-etappen u-etappen">' +
                            etappen.map(function(e) {
                                const puffer = Number(e.puffer_h);
                                const pufferTxt = Number.isFinite(puffer)
                                    ? (puffer >= 0 ? 'Puffer ' + puffer.toFixed(1) + ' h' : 'ZU SPA&Auml;T ' + Math.abs(puffer).toFixed(1) + ' h')
                                    : '';
                                const farbKlasse = !Number.isFinite(puffer) ? 'u-text-secondary' : (puffer < 0 ? 'u-color-bad' : (puffer < 0.5 ? 'u-color-warn' : 'u-color-ok'));
                                // Mittagsstromtief-Aufschlag offen ausweisen - er
                                // steckt im Puffer und erklaert ein "ZU SPAET".
                                const dip = Number(e.dip_aufschlag_h);
                                const dipTxt = (Number.isFinite(dip) && dip > 0)
                                    ? ' <span class="u-color-warn">(Mittagsstromtief' +
                                      (e.dip_label ? ' ' + escapeHtml(e.dip_label) : '') +
                                      ': Start ' + dip.toFixed(1) + ' h fr&uuml;her)</span>'
                                    : '';
                                return '<div class="rule-etappe u-etappe' +
                                    (e.dringendste ? ' u-etappe-urgent' : '') + '">' +
                                    '<span class="u-etappe-name">' + (e.dringendste ? '&rarr; ' : '') + escapeHtml(e.name) + '</span>' +
                                    '<span>' + escapeHtml(etappenStartText(e, zielHinweis)) + '</span>' +
                                    '<span>' + Number(e.solltemperatur_c).toFixed(0) + '&deg;C ' + escapeHtml(e.temperaturfuehler) + '</span>' +
                                    '<span class="' + farbKlasse + '">' + pufferTxt + dipTxt + '</span>' +
                                    (e.erreichbar === false ? '<span class="u-color-bad">Ziel kaum erreichbar</span>' : '') +
                                    '</div>';
                            }).join('') + '</div>';
                    } else {
                        detail = 'Soll ' + r.soll_c + 'C um ' + r.ziel_uhr + ':00 | max ' + r.max_c + 'C' + planned + latest + needed;
                    }
                }
                else if (r.typ === 'mindesttemp') detail = 'Sensor: ' + r.sensor + ' | >= ' + r.min_c + ' C | ' + r.start + '-' + r.ende + ' Uhr' + (r.nachtsperre_ueberschreiben === false ? ' | respektiert Nachtsperre (kein Nacht-Heizen)' : '');
                else if (r.typ === 'batterie') detail = 'SOC >= ' + r.min_soc + '% | Netzbezug-Grenze ' + r.max_netzbezug_w + ' W';
                else if (r.typ === 'einspeisung') detail = 'Einspeisung >= ' + r.grenze_w + ' W | Weiterlauf ab ' + r.weiterlauf_w + ' W | Aus bei ' + r.aus_c + ' C';
                else if (r.typ === 'ueberschuss') detail = 'Einspeisung >= ' + r.schwelle_w + ' W (Ueberschuss), im Sommer >= ' + r.schwelle_w_sommer + ' W | Batterie laedt >= ' + r.batterie_w + ' W (dann nur bis ' + r.batterie_aus_c + ' C) | Weiterlauf ab ' + r.weiterlauf_w + ' W | Sensor: ' + r.sensor + ' | ' + r.ein + '-' + r.aus + ' C';

                // Entscheidungsdetails aus regel_ergebnisse
                let decisionHtml = '';
                const erg = ergebnisse.find(e => e && e.name === r.name) || null;
                if (erg) {
                    let statusClass = 'decision-keine';
                    let statusText = 'Keine Aktion';
                    if (erg.einschalten === true) { statusClass = 'decision-ein'; statusText = 'EINSCHALTEN'; }
                    else if (erg.einschalten === false) { statusClass = 'decision-aus'; statusText = 'AUSSCHALTEN'; }
                    decisionHtml = '<div class="rule-decision" id="rule-decision-' + idx + '">' +
                        '<div>Status: <span class="' + statusClass + '">' + statusText + '</span>' +
                        ' &middot; Aktiv: ' + (erg.aktiv ? 'Ja' : 'Nein') +
                        (isWinner ? ' &middot; <b>GEWINNER</b>' : '') + '</div>' +
                        '<div class="rule-grund">' + escapeHtml(erg.grund || '') + '</div></div>';
                }

                let stateClass = isWinner ? 'winner' : 'loser';
                if (!isWinner && erg && !erg.aktiv) stateClass = 'inactive';

                return '<div class="rule-card ' + stateClass + '" data-action="toggle-rule" data-rule-idx="' + idx + '">' +
                    '<div class="rule-header"><span class="rule-name">' + (isWinner ? '> ' : '') + escapeHtml(r.name) + '</span><span class="rule-prio">P' + r.prio + '</span></div>' +
                    '<div class="rule-detail">' + escapeHtml(detail) + '</div>' +
                    einschaltTxt +
                    etappenHtml +
                    decisionHtml + '</div>';
            }).join('') + calcStartUebersichtHtml(ergebnisse);
        }

        // Geschwister zu setText, gleiche Begruendung: ein null-Element
        // waere sonst ein TypeError mitten in einer Aktualisierung.
        function setClass(id, wert) {
            const el = document.getElementById(id);
            if (!el) return false;
            el.className = wert;
            return true;
        }

        // Uebersetzt den Fuehler-Schluessel einer Regel ('mitte'/'mittig'/
        // 'unten'/'oben') in die Anzeigeform der Karte.
        function fuehlerAnzeigeName(wert) {
            const s = String(wert || '').trim().toLowerCase();
            if (s === 'mitte' || s === 'mittig') return 'Mittig';
            if (s === 'unten') return 'Unten';
            if (s === 'oben') return 'Oben';
            return '';
        }

        // Setzt die dynamischen Balken-Hoehen (data-bh in px, data-bp in
        // Prozent) per CSSOM nach dem Rendern. Inline-style-Attribute
        // wuerden die strikte CSP (kein style-src-attr 'unsafe-inline')
        // brechen - CSSOM-Zuweisungen sind davon nicht betroffen.
        function wendeBalkenhoehen(wurzel) {
            const basis = wurzel || document;
            if (!basis || typeof basis.querySelectorAll !== 'function') return;
            basis.querySelectorAll('[data-bh]').forEach(function(b) {
                const v = Number(b.getAttribute('data-bh'));
                if (Number.isFinite(v)) b.style.height = v + 'px';
            });
            basis.querySelectorAll('[data-bp]').forEach(function(b) {
                const v = Number(b.getAttribute('data-bp'));
                if (Number.isFinite(v)) b.style.height = v + '%';
            });
        }

        // Fuegt einen Knoten hinter einem vorhandenen Element ein.
        function insertAfter(id, knoten) {
            const el = document.getElementById(id);
            if (!el) return false;
            el.after(knoten);
            return true;
        }

        // setzt den Grundaufbau der App. Bricht renderApp() hier ab, wird
        // ueberhaupt nichts gerendert - deshalb der Hinweis statt eines
        // stillen Abbruchs.
        // Letzter gerenderter Template-Inhalt. Verhindert DOM-Thrash: der
        // Status-Poll laeuft alle 5 s, ein identisches Template (nachts/stabil)
        // wuerde sonst bei jedem Poll DOM, Fokus und Scroll-Position zerstoeren
        // und auf dem Pi CPU kosten. Der Vergleich nutzt den INPUT (nicht
        // el.innerHTML, das der Browser normalisiert und daher nie gleich ist).
        let lastAppHtml = null;
        // Letzter gerenderter Regel-Listen-Inhalt (fuer den getElementById-
        // Pfad in updateValues). Verhindert, dass #rules-list bei jedem 5-s-Poll
        // per innerHTML neu aufgebaut wird (Fokus/Scroll, CPU).
        let lastRulesHtml = null;
        function setAppHtml(html) {
            const el = document.getElementById('app');
            if (!el) {
                console.error('renderApp: Container #app nicht gefunden');
                // Auch ins Steuerungs-Log (1.10.29): ohne #app bleibt die
                // ganze Seite leer - das darf nicht nur in der Konsole stehen.
                meldeAnServer('renderApp: Container #app nicht gefunden', 'ui');
                return false;
            }
            if (html === lastAppHtml) return true;
            // Statische Karten aus index.html (Fehlerpanel + Fehlerkarten)
            // bewahren: renderApp ersetzt #app komplett per innerHTML -
            // ohne diesen Schritt waeren #error-panel, #card-last-error und
            // #card-error-history samt aller Listener nach dem ersten
            // Render verloren (die Elemente existierten dann nie wieder).
            const bewahren = ['error-panel', 'card-last-error',
                'card-error-history']
                .map(function (id) { return document.getElementById(id); })
                .filter(Boolean);
            bewahren.forEach(function (knoten) { knoten.remove(); });
            el.innerHTML = html;
            // Urspruengliche Reihenfolge aus index.html wiederherstellen
            // (Fehlerpanel + Fehlerkarten stehen vor den dynamischen Karten).
            if (bewahren.length) el.prepend(...bewahren);
            lastAppHtml = html;
            return true;
        }

        function apiHeaders(extra = {}) {
            // Der Key wird grundsaetzlich an JEDEN API-Aufruf mitgeschickt.
            // Serverseitig ist er fuer die schreibenden Routen (/config,
            // /command, /control) und - seit dem Security-Audit 11/2026 - auch
            // fuer /errors und die /debug/*-Endpunkte Pflicht (api.py:
            // _check_api_key). Offen bleiben nur die Leserouten /status,
            // /health, /history und /analysis.
            // Durch das mitschleusen bleibt die WebApp aber konsistent und
            // funktionsfaehig, falls eine Leseroute spaeter geschuetzt wird.
            const headers = Object.assign({}, extra);
            const key = localStorage.getItem('wp_api_key');
            if (key) headers['X-API-Key'] = key;
            return headers;
        }

        async function responseError(response, fallback) {
            try {
                const body = await response.json();
                return body.detail || body.message || fallback;
            } catch (_parseError) {
                return fallback;
            }
        }

        let statusData = null;
        let healthData = null;
        let analysisData = null;
        let healthLastCheckedAt = 0;
        let analysisLastCheckedAt = 0;
        let statusPollTimer = null;
        // Zeitpunkt, seit dem der Tab versteckt ist (fuer HIDDEN_STOP_AFTER_MS).
        let hiddenSince = null;
        let chart = null;
        let temperatureHistory = { timestamps: [], oben: [], mittig: [], unten: [], verdampfer: [], sollwerte: [] };
        let currentHistoryHours = 24;
        let isLoadingHistory = false;
        let historyAbortController = null;
        let statusRequestActive = false;
        let statusAbortController = null;
        let healthRequestActive = false;
        let analysisRequestActive = false;
        let analysisPollTimer = null;
        let healthPollTimer = null;
        let errorPollTimer = null;

        function formatAge(seconds) {
            if (!Number.isFinite(seconds)) return NO_DATA;
            if (seconds < 60) return `vor ${Math.round(seconds)} s`;
            if (seconds < 3600) return `vor ${Math.round(seconds / 60)} min`;
            return `vor ${(seconds / 3600).toFixed(1)} h`;
        }

        function updateHealthBadge() {
            const el = document.getElementById('header-health');
            if (!el) return;
            if (!healthData) {
                el.hidden = true;
                updateAntwortzeitBadge();
                return;
            }
            // Die SD-Karte traegt die gesamte Historie. Faellt sie aus, ist
            // das Wichtigste weg - das muss man sehen, auch wenn die
            // Steuerung selbst noch laeuft.
            const sd = healthData.sd_karte;
            const sdProblem = sd && sd.sd_ok === false;
            const healthy = healthData.status === 'ok' && !sdProblem;
            if (sdProblem) {
                el.textContent = 'SD-Karte prüfen!';
                el.className = 'status-badge badge-danger';
                el.title = (sd.hinweise || []).join(' | ');
            } else {
                el.textContent = healthy ? 'Steuerung ok' : 'Steuerung eingeschränkt';
                el.className = 'status-badge ' + (healthy ? 'badge-compressor' : 'badge-compressor off');
                el.title = '';
            }
            el.hidden = false;
            updateAntwortzeitBadge();
        }

        // Backlog-Punkt 2: P95-Antwortzeit des /status sichtbar machen, damit
        // "langsam" VOR dem Timeout auffaellt. Einordnung:
        //   gruen  < Warnschwelle (z. B. 3 s)
        //   gelb   Warnschwelle <= p95 < Timeout (z. B. 12 s)
        //   rot    p95 >= Timeout (die WebApp wuerde abbrechen)
        function updateAntwortzeitBadge() {
            const el = document.getElementById('header-antwortzeit');
            if (!el) return;
            const az = healthData && healthData.status_antwortzeit;
            if (!az || !az.messungen || az.p95_ms === null || az.p95_ms === undefined) {
                el.hidden = true;
                return;
            }
            const p95 = az.p95_ms;
            const warn = az.warnschwelle_ms || 3000;
            const timeout = az.timeout_ms || 12000;
            let klass = 'badge-compressor';
            let text = '⚡ P95 ' + Math.round(p95) + ' ms';
            if (p95 >= timeout) {
                klass = 'badge-danger';
                text = '⚡ P95 ' + Math.round(p95) + ' ms (Timeout)';
            } else if (p95 >= warn) {
                klass = 'badge-night';
                text = '⚡ P95 ' + Math.round(p95) + ' ms (langsam)';
            }
            el.textContent = text;
            el.className = 'status-badge ' + klass;
            el.title = 'Status-Antwortzeit: P95 ' + Math.round(p95) + ' ms, Max '
                + Math.round(az.max_ms) + ' ms, ' + az.messungen + ' Messungen '
                + '(Warnschwelle ' + Math.round(warn) + ' ms, Timeout '
                + Math.round(timeout) + ' ms)';
            el.hidden = false;
        }

        // --- Fehleranzeige -----------------------------------------------------
        // Letzter Fehler mit Zeitstempel sowie Historie auf Knopfdruck.
        // Wird zusammen mit dem Health-Polling aktualisiert, damit das
        // 5-Sekunden-Status-Polling nicht zusaetzlich belastet wird.
        const ERROR_INTERVAL_MS = 60000;
        let errorRequestActive = false;
        let errorLastCheckedAt = 0;
        let errorData = null;
        const ERROR_STUFE_BADGE = {
            'kritisch': 'badge badge-danger',
            'fehler': 'badge badge-danger',
            'warnung': 'badge badge-warning',
            'info': 'badge badge-info',
        };

        function formatErrorTime(iso) {
            if (!iso) return NO_DATA;
            const d = new Date(iso);
            if (isNaN(d.getTime())) return String(iso);
            const pad = (n) => String(n).padStart(2, '0');
            const heute = new Date();
            const gleichTag = d.toDateString() === heute.toDateString();
            const zeit = pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
            if (gleichTag) return 'heute ' + zeit;
            return pad(d.getDate()) + '.' + pad(d.getMonth() + 1) + '.' + d.getFullYear() + ' ' + zeit;
        }

        function updateLastErrorCard() {
            const txt = document.getElementById('last-error-text');
            const zeit = document.getElementById('last-error-time');
            const stufe = document.getElementById('last-error-level');
            const anzahl = document.getElementById('error-count-24h');
            if (!txt || !zeit || !stufe || !anzahl) return;

            if (errorData === null) { txt.textContent = 'Lade …'; return; }
            if (errorData.error) {
                txt.textContent = 'Fehlerhistorie nicht abrufbar';
                zeit.textContent = NO_DATA;
                stufe.textContent = NO_DATA;
                stufe.className = 'info-value';
                anzahl.textContent = NO_DATA;
                return;
            }
            const letzter = errorData.letzter_fehler;
            if (!letzter) {
                txt.textContent = 'Keine Fehler im Log';
                zeit.textContent = NO_DATA;
                stufe.textContent = '✓';
                stufe.className = 'info-value badge badge-compressor';
                anzahl.textContent = '0';
                return;
            }
            txt.textContent = letzter.message;
            zeit.textContent = formatErrorTime(letzter.timestamp);
            stufe.textContent = (letzter.stufe || '').toUpperCase();
            stufe.className = 'info-value ' + (ERROR_STUFE_BADGE[letzter.stufe] || 'badge badge-info');
            // Zaehler der letzten 24 h aus der gelieferten Historie ableiten.
            // ACHTUNG: Der Endpunkt liest aus RAM-Schutzgruenden nur einen
            // Log-Tail (api.py: "vollstaendig": False). Der Zaehler kann daher
            // zu niedrig sein. Statt eine scheinbar vollstaendige Zahl zu
            // zeigen, wird die Abweichung direkt am Wert ausgewiesen.
            const grenze = Date.now() - 24 * 3600 * 1000;
            const letzte24 = (errorData.eintraege || []).filter((e) => {
                const d = new Date(e.timestamp);
                return !isNaN(d.getTime()) && d.getTime() >= grenze;
            });
            const nurTail = errorData.vollstaendig === false;
            // Deckt der Tail den ganzen Tag ab? Sonst ist der Wert zwingend
            // ein Untergrenz und wird als solcher gekennzeichnet.
            const reicht = errorData.zeitraum_von
                ? (new Date(errorData.zeitraum_von).getTime() <= grenze)
                : false;
            anzahl.textContent = String(letzte24.length)
                + (nurTail ? (reicht ? ' (Log-Tail)' : ' mind. (Log-Tail)') : '');
            anzahl.title = nurTail
                ? 'Aus Log-Tail gezaehlt, nicht die vollstaendige 24-h-Historie: '
                  + 'oeffne die Fehlerhistorie fuer Details.'
                : 'Fehler der letzten 24 Stunden';
        }

        function renderErrorHistory() {
            const liste = document.getElementById('error-history-list');
            const quelle = document.getElementById('error-history-source');
            if (!liste) return;
            if (!errorData || errorData.error) {
                // SICHERHEIT: keine innerHTML-Zusammensetzung. errorData.error
                // stammt aus der Fehler-API bzw. dem HTTP-Body und ist
                // fremder Text - mit innerHTML koennte eine Meldung wie
                // '<img src=x onerror=...>' Skriptcode einschleusen. Der Rest
                // der Datei setzt Fehlertexte bereits korrekt per textContent.
                const fehlerzeile = document.createElement('div');
                fehlerzeile.className = 'info-row';
                const fehlerwert = document.createElement('span');
                fehlerwert.className = 'info-value';
                fehlerwert.textContent = (errorData && errorData.error)
                    ? errorData.error : 'Lade …';
                fehlerzeile.appendChild(fehlerwert);
                liste.replaceChildren(fehlerzeile);
                return;
            }
            if (quelle) quelle.textContent = errorData.quelle || NO_DATA;
            const eintraege = errorData.eintraege || [];
            const von = document.getElementById('error-history-range');
            if (von) {
                // Es wird nur ein Tail des Logs gelesen (RAM-Schutz). Der
                // abgedeckte Zeitraum wird offen ausgewiesen, statt eine
                // vollstaendige Historie vorzutaeuschen.
                if (errorData.zeitraum_von) {
                    von.textContent = formatErrorTime(errorData.zeitraum_von)
                        + ' – ' + formatErrorTime(errorData.zeitraum_bis)
                        + (errorData.vollstaendig ? '' : ' (Log-Tail)');
                } else {
                    von.textContent = NO_DATA;
                }
            }
            if (!eintraege.length) {
                const leerzeile = document.createElement('div');
                leerzeile.className = 'info-row';
                const wert = document.createElement('span');
                wert.className = 'info-value';
                wert.textContent = 'Keine Fehler ab Stufe WARNING gefunden.';
                leerzeile.appendChild(wert);
                liste.replaceChildren(leerzeile);
                return;
            }
            // textContent statt innerHTML fuer den Text, damit Logeintrae
            // aus externen Quellen kein HTML einschleusen koennen.
            liste.textContent = '';
            eintraege.forEach((e) => {
                const zeile = document.createElement('div');
                zeile.className = 'info-row u-err-row';

                const zeitEl = document.createElement('span');
                zeitEl.className = 'info-label u-err-time';
                zeitEl.textContent = formatErrorTime(e.timestamp);

                const badge = document.createElement('span');
                badge.className = ERROR_STUFE_BADGE[e.stufe] || 'badge badge-info';
                badge.className += ' u-err-badge';
                badge.textContent = (e.stufe || '').toUpperCase();

                const text = document.createElement('span');
                text.className = 'info-value u-err-text';
                text.textContent = e.message || NO_DATA;

                zeile.appendChild(zeitEl);
                zeile.appendChild(badge);
                zeile.appendChild(text);
                liste.appendChild(zeile);
            });
        }

        async function fetchErrors(force = false) {
            if (errorRequestActive) return;
            if (!force && (Date.now() - errorLastCheckedAt < ERROR_INTERVAL_MS)) return;
            errorRequestActive = true;
            const controller = new AbortController();
            const timeoutId = setTimeout(() => controller.abort(), STATUS_TIMEOUT_MS);
            const histo = document.getElementById('card-error-history');
            const offen = histo && !histo.hidden;
            try {
                const limitSel = document.getElementById('error-history-limit');
                const limit = (offen && limitSel) ? limitSel.value : '100';
                const response = await fetch(`${API_BASE}/errors?limit=${limit}&ts=${Date.now()}`, {
                    signal: controller.signal,
                    cache: 'no-store',
                    headers: apiHeaders()
                });
                if (!response.ok) throw new Error(await responseError(response, 'Fehler-API ' + response.status));
                errorData = await response.json();
                errorLastCheckedAt = Date.now();
                updateLastErrorCard();
                if (offen) renderErrorHistory();
            } catch (error) {
                const fehlerText = error.name === 'AbortError'
                    ? 'Zeitüberschreitung' : (error.message || 'unbekannt');
                errorData = { error: fehlerText };
                updateLastErrorCard();
                // Auch ins Steuerungs-Log (1.10.29): Die Karte zeigt den
                // Fehler nur dem, der gerade hinschaut - die Fehler-API ist
                // aber genau das Werkzeug, mit dem man Problemen nachgeht.
                meldeAnServer('Fehler-API: ' + fehlerText, 'errors');
            } finally {
                clearTimeout(timeoutId);
                errorRequestActive = false;
            }
        }

        function toggleErrorHistory(anzeigen) {
            const karte = document.getElementById('card-error-history');
            if (!karte) return;
            const soll = anzeigen !== undefined
                ? anzeigen : karte.hidden;
            karte.hidden = !soll;
            if (soll) {
                fetchErrors(true).then(renderErrorHistory);
                karte.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
            }
        }

        async function fetchHealth(force = false) {
            // Reihenfolge wie fetchErrors/fetchAnalysis: ein laufender Abruf
            // blockt auch force - sonst koennten zwei Health-Antworten
            // ueberholen und die aeltere den neueren Stand ueberschreiben.
            if (healthRequestActive) return;
            if (!force && (Date.now() - healthLastCheckedAt < HEALTH_INTERVAL_MS)) return;
            healthRequestActive = true;
            const controller = new AbortController();
            const timeoutId = setTimeout(() => controller.abort(), HEALTH_TIMEOUT_MS);
            try {
                const response = await fetch(`${API_BASE}/health?ts=${Date.now()}`, {
                    signal: controller.signal,
                    cache: 'no-store',
                    headers: apiHeaders()
                });
                if (!response.ok) throw new Error(await responseError(response, 'Health API Fehler ' + response.status));
                healthData = await response.json();
                healthLastCheckedAt = Date.now();
                updateHealthBadge();
                updateConnectionStatus(true);
            } catch (error) {
                const fehlerText = error.name === 'AbortError'
                    ? 'Health-API Zeitüberschreitung' : (error.message || 'Health unbekannt');
                healthData = { status: 'degraded', error: fehlerText };
                updateHealthBadge();
                // Ins Steuerungs-Log (1.10.29): Ein nicht erreichbarer
                // Health-Endpunkt ist ein Betriebsproblem, kein reines
                // Anzeigedetail.
                meldeAnServer('Health-API: ' + fehlerText, 'health');
            } finally {
                clearTimeout(timeoutId);
                healthRequestActive = false;
            }
        }

        async function fetchAnalysis(force = false) {
            if (analysisRequestActive) return;
            if (!force && (Date.now() - analysisLastCheckedAt < ANALYSIS_INTERVAL_MS)) return;
            analysisRequestActive = true;
            const controller = new AbortController();
            const timeoutId = setTimeout(() => controller.abort(), ANALYSIS_TIMEOUT_MS);
            try {
                const response = await fetch(`${API_BASE}/analysis/quality?ts=${Date.now()}`, {
                    signal: controller.signal, cache: 'no-store', headers: apiHeaders()
                });
                if (!response.ok) throw new Error(await responseError(response, 'Analyse nicht verfügbar'));
                analysisData = await response.json();
                analysisLastCheckedAt = Date.now();
                updateAnalysisCard();
            } catch (error) {
                analysisData = null;
                const fehlerText = error.name === 'AbortError'
                    ? 'Analyse-Zeitüberschreitung' : (error.message || 'Analyse nicht verfügbar');
                updateAnalysisCard(fehlerText);
                // Ins Steuerungs-Log (1.10.29) - AUSSER 404: ein fehlender
                // Bericht ist kein Fehler der Steuerung, sondern heisst nur,
                // dass `wp-analyse.timer` noch nicht gelaufen ist.
                if (!/404/.test(fehlerText)) {
                    meldeAnServer('Analyse: ' + fehlerText, 'analyse');
                }
            } finally {
                clearTimeout(timeoutId);
                analysisRequestActive = false;
            }
        }

        function updateAnalysisCard(errorText = '') {
            // setText statt direktem Zugriff: fehlt eines der Elemente, waere
            // der direkte Zugriff ein TypeError auf null - und der wuerde die
            // Aktualisierung der Karte abbrechen.
            if (!document.getElementById('analysis-quality-card')) return;
            if (errorText) {
                setText('analysis-quality-status', 'Nicht verfügbar');
                // BUGFIX (22.10.2026): Der Analyse-Bericht entsteht erst
                // durch den Timer `wp-analyse.timer` (taeglich 04:30). Fehlt
                // die Datei, ist das kein Fehler der Steuerung, sondern der
                // Timer laeuft nicht (bzw. wurde noch nie ausgefuehrt).
                // Die nackte Meldung "Nicht verfuegbar" liest sich wie ein
                // Ausfall - der Betreiber soll den Grund kennen.
                setText('analysis-quality-generated',
                    /404/.test(errorText)
                    ? 'Bericht noch nicht erzeugt - der Analyse-Timer (wp-analyse.timer) laeuft taeglich 04:30. Einmalig starten: sudo systemctl start wp-analyse.service'
                    : errorText);
                setText('analysis-quality-summary', NO_DATA);
                setText('analysis-quality-scenarios', NO_DATA);
                setText('analysis-quality-revision', NO_DATA);
                return;
            }
            if (!analysisData) {
                setText('analysis-quality-status', 'Noch kein Bericht');
                setText('analysis-quality-generated', NO_DATA);
                setText('analysis-quality-summary', NO_DATA);
                setText('analysis-quality-scenarios', NO_DATA);
                setText('analysis-quality-revision', NO_DATA);
                return;
            }
            const report = analysisData;
            const sum = report.summary || {};
            setText('analysis-quality-status', report.status === 'ok' ? 'OK' : 'Eingeschränkt');
            setText('analysis-quality-generated', report.generated_at || NO_DATA);
            setText('analysis-quality-summary', `${sum.cycles ?? 0} Zyklen · ${sum.decisions ?? 0} Entscheidungen · ${sum.invalid_rows ?? 0} ungültige Zeilen`);
            const scenario = report.scenarios || {};
            setText('analysis-quality-scenarios', Object.entries(scenario).map(([k, v]) => `${k}: ${v}`).join(' · ') || 'Keine Szenarien erkannt');
            setText('analysis-quality-revision', report.git_revision || 'unbekannt');
        }

        function showOfflineState(online = navigator.onLine) {
            if (!online) {
                updateConnectionStatus(false);
                const errorPanel = document.getElementById('error-panel');
                const errorMsg = document.getElementById('error-message');
                if (errorPanel && errorMsg) {
                    errorMsg.textContent = 'Offline – die WebApp versucht automatisch erneut zu verbinden.';
                    errorPanel.hidden = false;
                }
            }
        }

        async function fetchStatus() {
            if (statusRequestActive) return;
            statusRequestActive = true;
            const errorPanel = document.getElementById('error-panel');
            const errorMsg = document.getElementById('error-message');
            const controller = new AbortController();
            statusAbortController = controller;
            const timeoutId = setTimeout(() => controller.abort(), STATUS_TIMEOUT_MS);

            try {
                const response = await fetch(`${API_BASE}/status?ts=${Date.now()}`, {
                    signal: controller.signal,
                    cache: 'no-store',
                    headers: apiHeaders()
                });
                if (!response.ok) {
                    throw new Error(await responseError(response, 'API-Fehler ' + response.status));
                }

                statusData = await response.json();

                // Nur beim ersten Mal oder wenn die Struktur sich aendert
                if (!document.getElementById('compressor-card')) {
                    renderApp();
                    // Nach dem ersten Rendering auch die dynamischen Werte befuellen.
                    updateValues();
                } else {
                    updateValues();
                    updateSollwertLabel();
                    highlightActiveSensor();
                }

                updateHeader();
                updateQuickStatus();
                fetchHealth();
                fetchAnalysis();
                fetchErrors();
                updateConnectionStatus(true);
                if (errorPanel && errorMsg) {
                    errorPanel.hidden = true;
                    errorMsg.textContent = '';
                }
            } catch (error) {
                // Kein zweites "Statusabruf" im Text: Leiste und Logzeile
                // setzen das Praefix selbst ("Statusabruf: ...").
                const fehlerText = error.name === 'AbortError'
                    ? 'Zeitüberschreitung'
                    : (error.message || 'Unbekannter Fehler');
                if (error.name !== 'AbortError') {
                    console.error('Fehler beim Abrufen der Daten:', error);
                }
                // Auch sichtbar machen: Hier landet AUCH ein Fehler aus
                // renderApp()/updateValues() - dann sind die Daten da, die
                // Anzeige bleibt aber leer.
                zeigeJsFehler('Statusabruf: ' + fehlerText, 'status');
                updateConnectionStatus(false);
                if (errorPanel && errorMsg) {
                    errorMsg.textContent = fehlerText;
                    errorPanel.hidden = false;
                }
            } finally {
                clearTimeout(timeoutId);
                statusRequestActive = false;
                if (statusAbortController === controller) statusAbortController = null;
            }
        }

                async function loadHistory(hours) {
            // Kein Return bei laufendem Request: der Nutzer koennte sonst
            // kein anderes Zeitfenster waehlen, waehrend die Historie laedt.
            // Stattdessen wird der laufende Request verworfen und der neue
            // gewinnt - das ist die erwartete Bedienung.
            if (historyAbortController) {
                historyAbortController.abort();
                historyAbortController = null;
            }
            isLoadingHistory = true;
            currentHistoryHours = hours;

            // Buttons aktualisieren
            document.querySelectorAll('.time-btn').forEach(btn => {
                btn.classList.toggle('active', parseInt(btn.dataset.hours) === hours);
            });

            // Vorhandenen Chart zerstoeren (wichtig: Daten-Reset kommt danach)
            if (chart) {
                chart.destroy();
                chart = null;
            }

            const controller = new AbortController();
            historyAbortController = controller;
            // timeoutId ausserhalb des try deklarieren: der finally-Block
            // muss ihn auch dann erreichen, wenn der Request vor dem
            // setTimeout scheitert (z.B. bei einem Abbruch durch den
            // Nutzer). Sonst wirft der finally-Block selbst.
            let timeoutId = null;
            try {
                // Ohne Timeout haengt der Request auf einem ausgelasteten Pi
                // endlos: die Historie bliebe leer und der Spinner drehte
                // unbegrenzt. 20 s reichen auf dem Pi fuer 100.000
                // CSV-Zeilen (7-Tage-Fenster) bei normaler, aber langsamer
                // SD-Karte.
                timeoutId = setTimeout(() => controller.abort(), HISTORY_TIMEOUT_MS);
                const response = await fetch(`${API_BASE}/history?hours=${hours}&v=${Date.now()}`, {
                    cache: 'no-store',
                    signal: controller.signal,
                    headers: apiHeaders()
                });
                if (!response.ok) {
                    throw new Error(await responseError(response, 'History API Fehler ' + response.status));
                }
                const historyData = await response.json();
                const quality = historyData.quality || {};
                const qualityEl = document.getElementById('history-quality');
                if (qualityEl) {
                    qualityEl.textContent = quality.partial
                        ? 'Historie teilweise verfügbar · ' + (quality.returned_hours ?? 0) + ' h' + (quality.stale_end_s ? ' · Datenende vor ' + formatAge(quality.stale_end_s) : '') + ' · ' + (quality.sampling_seconds ?? 0) + ' s je Punkt'
                        : (quality.sampling_seconds ? 'Historie vollständig · ' + quality.sampling_seconds + ' s je Punkt' : '');
                }

                // Historische Daten laden
                temperatureHistory = {
                    timestamps: [],
                    oben: [],
                    mittig: [],
                    unten: [],
                    verdampfer: [],
                    sollwerte: [],
                    regelIdx: [],
                    regelFarben: [],
                    regelTooltip: [],
                    regelOverride: []
                };

                // Regel-Historie parallel laden (fuer Overlay)
                let regelnDaten = [];
                try {
                    const respR = await fetch(`${API_BASE}/history/regeln?hours=${hours}&limit=1000&v=${Date.now()}`, {
                        headers: apiHeaders(),
                        cache: 'no-store',
                        // Ohne signal lief dieser Aufruf am HISTORY_TIMEOUT_MS
                        // vorbei: bei haengender Route (SD-Stall) blieb
                        // loadHistory stehen, nachdem der Chart bereits
                        // zerstoert war (Review 14.12.2026).
                        signal: controller.signal
                    });
                    if (!respR.ok) {
                        throw new Error(await responseError(respR, 'Regelhistorie nicht verfügbar'));
                    }
                    {
                        const jd = await respR.json();
                        regelnDaten = (jd.data || []).sort((a, b) => {
                            const ta = new Date(a.timestamp).getTime();
                            const tb = new Date(b.timestamp).getTime();
                            return (Number.isNaN(ta) ? 0 : ta) - (Number.isNaN(tb) ? 0 : tb);
                        });
                    }
                } catch (e) {
                    // Abbruch (Zeitfensterwechsel oder Timeout) ist kein Fehler.
                    if (!e || e.name !== 'AbortError') {
                        console.warn('Regel-Historie nicht verfuegbar:', e);
                    }
                }
                // Neuer Zeitfenster-Wunsch hat diesen Aufruf abgebrochen:
                // dann nicht mit halben Daten (ohne Regel-Overlay) weiterbauen.
                if (historyAbortController !== controller) return;

                const namenZuIdx = new Map();
                const idxZuFarbe = [];
                function regelFarbe(name) {
                    if (name === 'Keine' || !name) return 'rgba(128,128,128,0.15)';
                    let h = 0;
                    for (let i = 0; i < name.length; i++) { h = (h * 31 + name.charCodeAt(i)) % 360; }
                    return 'hsla(' + h + ',70%,55%,0.35)';
                }

                historyData.data.forEach(point => {
                    const timestamp = new Date(point.timestamp);
                    const timeStr = hours <= 24
                        ? timestamp.toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' })
                        : timestamp.toLocaleDateString('de-DE', { day: '2-digit', month: '2-digit' }) + ' ' +
                          timestamp.toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' });

                    temperatureHistory.timestamps.push(timeStr);
                    temperatureHistory.oben.push(point.t_oben);
                    temperatureHistory.mittig.push(point.t_mittig);
                    temperatureHistory.unten.push(point.t_unten);
                    temperatureHistory.verdampfer.push(point.t_verd);
                    // Sollwerte direkt aus CSV (Einschaltpunkt-Spalte)
                    temperatureHistory.sollwerte.push(point.einschaltpunkt);
                });

                // Regelverlauf auf die Temperatur-Timestamps abbilden:
                // je Punkt die zuletzt bekannte gewinnende Regel.
                let zeigerR = 0;
                let letzteRegel = 'Keine';
                let letzteOverride = null;
                const parseTs = (s) => new Date(s).getTime();
                historyData.data.forEach(point => {
                    const tsPunkt = parseTs(point.timestamp);
                    while (zeigerR < regelnDaten.length &&
                           parseTs(regelnDaten[zeigerR].timestamp) <= tsPunkt) {
                        letzteRegel = regelnDaten[zeigerR].regel;
                        letzteOverride = regelnDaten[zeigerR].handlung_override || null;
                        zeigerR++;
                    }
                    if (!namenZuIdx.has(letzteRegel)) {
                        namenZuIdx.set(letzteRegel, namenZuIdx.size);
                    }
                    temperatureHistory.regelIdx.push(namenZuIdx.get(letzteRegel));
                    temperatureHistory.regelFarben.push(regelFarbe(letzteRegel));
                    temperatureHistory.regelTooltip.push(letzteRegel);
                    // Override-Hinweis (A2): nennt den Grund, wenn die Handlung
                    // von der Regel-Empfehlung abwich (Mindestlaufzeit/-pause,
                    // Debounce, Sicherheit) - statt eines widerspruechlichen
                    // "-> AUS" bei laufender WP.
                    temperatureHistory.regelOverride.push(letzteOverride);
                });
                window._regelnLegende = Array.from(namenZuIdx.keys());

                // Chart mit den geladenen Daten neu erstellen
                createChart();
                updateSollwertLabel();
                highlightActiveSensor();
            } catch (error) {
                // Ein abgebrochener Request ist kein Fehler: der Nutzer hat
                // ein anderes Zeitfenster gewaehlt, dessen Request laeuft
                // bereits. Da darf kein leerer Chart den gerade geladenen
                // ueberschreiben.
                if (error.name !== 'AbortError') {
                    console.error('Fehler beim Laden der Historie:', error);
                    // Sichtbar UND ins Steuerungs-Log (1.10.29): Ohne die
                    // Historie bleibt der Verlauf leer - das sieht wie "keine
                    // Daten" aus, obwohl /status Werte liefert.
                    zeigeJsFehler('Historie: ' + (error.message || 'unbekannter Fehler'), 'historie');
                    // Fallback: leeren Chart erstellen falls API fehlschlaegt
                    if (!chart) createChart();
                }
            } finally {
                clearTimeout(timeoutId);
                isLoadingHistory = false;
                if (historyAbortController === controller) historyAbortController = null;
            }
        }

                function updateSollwertLabel() {
            if (!statusData || !chart) return;
            const mode = statusData.mode;
            const sensorName = mode.active_rule_sensor || '?';
            chart.data.datasets[4].label = 'Einschaltpunkt (' + sensorName + ')';
            chart.update('none');
        }

        function highlightActiveSensor() {
            if (!statusData || !chart) return;
            const activeSensor = (statusData.mode.active_rule_sensor || '').toLowerCase();
            const sensorMap = { 'oben': 0, 'mittig': 1, 'mitte': 1, 'unten': 2 };
            // Dataset-Reihenfolge in createChart(): 0 Oben, 1 Mitte, 2 Unten.
            // Frueher stand hier eine Object.values-Zeile ueber das Farb-
            // Objekt - das hat aber VIER Schluessel (mittig UND mitte zeigen
            // auf denselben Farbwert). Index 2 traf damit "mitte" und faerbte
            // die Unten-Kurve (samt Legende) gruen statt orange (Review
            // 14.12.2026).
            const sensorReihenFarben = ['#00d4ff', '#51cf66', '#ffa94d'];
            const sensorColorsBright = { 'oben': '#33e0ff', 'mittig': '#7adf85', 'mitte': '#7adf85', 'unten': '#ffb870' };

            // Alle Boiler-Sensoren zuruecksetzen (gedimmt)
            for (let i = 0; i <= 2; i++) {
                chart.data.datasets[i].borderWidth = 1.5;
                chart.data.datasets[i].pointRadius = 0;
                chart.data.datasets[i].borderColor = sensorReihenFarben[i];
                chart.data.datasets[i].order = 2;
            }

            // Aktiven Sensor hervorheben (dick, leuchtend, in front)
            const idx = sensorMap[activeSensor];
            if (idx !== undefined) {
                chart.data.datasets[idx].borderWidth = 3;
                chart.data.datasets[idx].borderColor = sensorColorsBright[activeSensor];
                chart.data.datasets[idx].order = 1;
            } else {
                for (let i = 0; i <= 2; i++) {
                    chart.data.datasets[i].borderWidth = 2;
                }
            }

            chart.update('none');
        }

        // Hinweis: addToHistory/updateChartSollwert (Live-Historie) wurden
        // 12/2026 entfernt - sie wurden nie aufgerufen; der Chart kommt
        // ausschliesslich aus loadHistory() (CSV) und updateSollwertLabel().
                function getBoilerRange() {
                    let min = Infinity, max = -Infinity;
                    // Einschaltpunkt-Linie mit einbeziehen: sonst liegt sie bei
                    // warmem Boiler (z. B. Ist 48 C, Soll 42 C) oder bei sehr
                    // kaltem Speicher ausserhalb der Achse und wirkt wie
                    // "fehlt" (Aufraeumen 14.12.2026). Leere/nicht-numerische
                    // Werte werden uebersprungen.
                    const series = [temperatureHistory.oben, temperatureHistory.mittig,
                        temperatureHistory.unten, temperatureHistory.sollwerte];
                    series.forEach(arr => {
                        (arr || []).forEach(v => {
                            if (v === null || v === undefined || v === '') return;
                            const n = Number(v);
                            if (Number.isFinite(n)) { min = Math.min(min, n); max = Math.max(max, n); }
                        });
                    });
                    if (min === Infinity) { min = 0; max = 60; }
                    const pad = Math.max((max - min) * 0.15, 3);
                    return { min: Math.floor(min - pad), max: Math.ceil(max + pad) };
                }
                function getVerdampferRange() {
                    let min = Infinity, max = -Infinity;
                    temperatureHistory.verdampfer.forEach(v => {
                        if (v !== null && v !== undefined && !isNaN(v)) { min = Math.min(min, v); max = Math.max(max, v); }
                    });
                    if (min === Infinity) { min = -10; max = 15; }
                    const pad = Math.max((max - min) * 0.15, 3);
                    return { min: Math.floor(min - pad), max: Math.ceil(max + pad) };
                }
        function showChartUnavailable(text) {
            const box = document.getElementById('chart-unavailable');
            if (!box) return;
            box.textContent = text;
            box.hidden = false;
        }

        function hideChartUnavailable() {
            const box = document.getElementById('chart-unavailable');
            if (box) box.hidden = true;
        }

        function createChart() {
                    const ctx = document.getElementById('tempChart');
                    if (!ctx) return;
                    // Chart.js kommt vom CDN. Faellt das CDN aus (WLAN/Pi-
                    // Offline), waere der Chart sonst stillschweigend leer -
                    // ohne jede Meldung an den Nutzer. Deshalb explizit
                    // pruefen und sichtbar hinweisen.
                    if (typeof Chart === 'undefined') {
                        showChartUnavailable('Chart-Bibliothek nicht geladen '
                            + '(kein Internet?). Temperaturen und KPI bleiben '
                            + 'sichtbar, der Temperaturverlauf fehlt.');
                        return;
                    }
                    // Zoom-Plugin: registriert sich beim Laden selbst
                    // (chartjs-plugin-zoom.min.js endet mit
                    // Chart.register(J); das UMD-Global heisst "ChartZoom").
                    // Hier stand frueher eine Chart.register-Zeile auf einen
                    // globalen Namen, den es nicht gibt - der ReferenceError
                    // verschwand im leeren catch (Review 14.12.2026).
                    // Pan/Pinch brauchen Hammer.js, das index.html VOR dem
                    // Plugin laedt (vendor/hammer.min.js).
                    hideChartUnavailable();
                    if (chart) chart.destroy();
                    chart = new Chart(ctx, {
                        type: 'line',
                        data: {
                            labels: temperatureHistory.timestamps,
                            datasets: [
                                { label: 'Oben', data: temperatureHistory.oben, borderColor: '#00d4ff', borderWidth: 2, pointRadius: 0, tension: 0.3 },
                                { label: 'Mitte', data: temperatureHistory.mittig, borderColor: '#51cf66', borderWidth: 2, pointRadius: 0, tension: 0.3 },
                                { label: 'Unten', data: temperatureHistory.unten, borderColor: '#ffa94d', borderWidth: 2, pointRadius: 0, tension: 0.3 },
                                { label: 'Verdampfer', data: temperatureHistory.verdampfer, borderColor: '#ff6b6b', borderWidth: 2, pointRadius: 0, tension: 0.3, yAxisID: 'y1' },
                                { label: 'Einschaltpunkt', data: temperatureHistory.sollwerte, borderColor: '#b197fc', borderWidth: 2, borderDash: [8, 4], pointRadius: 0, tension: 0, fill: false, spanGaps: true },
                                ...(temperatureHistory.regelIdx && temperatureHistory.regelIdx.length ? [{
                                    label: 'Aktive Regel',
                                    data: temperatureHistory.regelIdx,
                                    yAxisID: 'yR',
                                    stepped: true,
                                    pointRadius: 0,
                                    borderWidth: 0,
                                    fill: true,
                                    backgroundColor: temperatureHistory.regelFarben,
                                    tooltipContent: temperatureHistory.regelTooltip,
                                    tooltipOverride: temperatureHistory.regelOverride
                                }] : [])
                            ]
                        },
                        options: {
                            responsive: true, maintainAspectRatio: false,
                            plugins: {
                                 zoom: {
                                            pan: { enabled: true, mode: 'x', threshold: 5 },
                                            zoom: {
                                                wheel: { enabled: true, speed: 0.05 },
                                                pinch: { enabled: true },
                                                drag: { enabled: true, backgroundColor: 'rgba(0,212,255,0.08)', borderColor: 'rgba(0,212,255,0.4)', borderWidth: 1 },
                                                mode: 'x'
                                            }
                                        },
                                        legend: { display: true, position: 'top', labels: { color: '#a0a0c0', font: { size: 11 }, usePointStyle: true } },
                                tooltip: { mode: 'index', intersect: false, backgroundColor: 'rgba(22, 33, 62, 0.95)', titleColor: '#fff', bodyColor: '#a0a0c0', borderColor: 'rgba(0, 212, 255, 0.3)', borderWidth: 1,
                                    callbacks: {
                                        label: function(ctx) {
                                            if (ctx.dataset.label === 'Aktive Regel' && ctx.dataset.tooltipContent) {
                                                const regel = 'Regel: ' + ctx.dataset.tooltipContent[ctx.dataIndex];
                                                const ov = ctx.dataset.tooltipOverride
                                                    ? ctx.dataset.tooltipOverride[ctx.dataIndex] : null;
                                                return ov ? [regel, '⚠ ' + ov] : regel;
                                            }
                                            return ctx.dataset.label + ': ' + ctx.parsed.y;
                                        }
                                    }
                                }
                            },
                            scales: {
                                y: { min: getBoilerRange().min, max: getBoilerRange().max, grid: { color: 'rgba(255,255,255,0.05)' }, ticks: { color: '#a0a0c0', callback: v => v + ' °C' }, title: { display: true, text: 'Boiler (°C)', color: '#a0a0c0' } },
                                y1: { position: 'right', min: getVerdampferRange().min, max: getVerdampferRange().max, grid: { display: false }, ticks: { color: '#ff6b6b', callback: v => v + ' °C' }, title: { display: true, text: 'Verdampfer (°C)', color: '#ff6b6b' } },
                                x: { grid: { color: 'rgba(255,255,255,0.05)' }, ticks: { color: '#a0a0c0', maxRotation: 45, minRotation: 45, maxTicksLimit: 20 } },
                                yR: { display: false, min: 0, beginAtZero: true }
                            },
                            interaction: { mode: 'nearest', axis: 'x', intersect: false }
                        }
                    });
                }

                function updateChart() {
                    if (!chart) return;
                    chart.data.labels = temperatureHistory.timestamps;
                    chart.data.datasets[0].data = temperatureHistory.oben;
                    chart.data.datasets[1].data = temperatureHistory.mittig;
                    chart.data.datasets[2].data = temperatureHistory.unten;
                    chart.data.datasets[3].data = temperatureHistory.verdampfer;
                    chart.data.datasets[4].data = temperatureHistory.sollwerte;
                    const yR = getBoilerRange();
                    chart.options.scales.y.min = yR.min;
                    chart.options.scales.y.max = yR.max;
                    const y1R = getVerdampferRange();
                    chart.options.scales.y1.min = y1R.min;
                    chart.options.scales.y1.max = y1R.max;
                    chart.update('none');
                }

                function updateHeader() {
            if (!statusData) return;
            const { compressor, mode } = statusData;
            const isRunning = compressor.status === 'EIN';
            const hComp = document.getElementById('header-compressor');
            if (hComp) {
                hComp.textContent = isRunning ? 'Kompressor EIN' : 'Kompressor AUS';
                hComp.className = 'status-badge badge-compressor' + (isRunning ? '' : ' off');
            }
            const hNight = document.getElementById('header-nightsperre');
            if (hNight) hNight.hidden = !mode.nightsperre_active;
            const hRule = document.getElementById('header-rule');
            if (hRule) {
                if (mode.active_rule) { hRule.textContent = mode.active_rule; hRule.hidden = false; }
                else { hRule.hidden = true; }
            }
        }

        function updateQuickStatus() {
            if (!statusData) return;
            const { temperatures, compressor, mode, energy, system } = statusData;
            const set = (id, value, state = '') => {
                const el = document.getElementById(id);
                if (!el) return;
                el.textContent = value;
                el.className = 'quick-status-value' + (state ? ' ' + state : '');
            };
            const running = compressor.status === 'EIN';
            set('quick-compressor', running ? 'EIN' : 'AUS', running ? 'is-on' : 'is-off');
            set('quick-rule', mode.active_rule || NO_DATA);
            set('quick-mode', mode.current || 'Normal');
            set('quick-solar', energy.solar_stale ? 'Daten veraltet'
                : (isFiniteNumber(energy.pv_generation_w) ? Math.round(Math.max(0, energy.pv_generation_w)) + ' W' : NO_DATA),
                energy.solar_stale ? 'is-warning' : '');
            if (healthData && healthData.status !== 'ok') {
                document.getElementById('connection-status')?.replaceChildren(document.createTextNode('API ok · Steuerung eingeschränkt'));
            }
            set('quick-boiler', isFiniteNumber(temperatures.boiler) ? temperatures.boiler.toFixed(1) + ' °C' : NO_DATA);
            set('quick-soc', isFiniteNumber(energy.soc) ? Math.round(energy.soc) + ' %' : NO_DATA,
                isFiniteNumber(energy.soc) && energy.soc < 20 ? 'is-warning' : '');
            set('quick-feedin', isFiniteNumber(energy.feed_in) ? Math.round(energy.feed_in) + ' W' : NO_DATA,
                isFiniteNumber(energy.feed_in) && energy.feed_in > 0 ? 'is-on' : '');
            const ageText = Number.isFinite(system.last_update_age_s)
                ? formatAge(system.last_update_age_s)
                : (system.last_update || NO_DATA);
            set('quick-updated', ageText, Number.isFinite(system.last_update_age_s) && system.last_update_age_s > 30 ? 'is-warning' : '');
        }

        function updateConnectionStatus(connected) {
            const statusEl = document.getElementById('connection-status');
            const dotEl = document.querySelector('.status-dot');
            if (!statusEl && !dotEl) return;
            if (connected) {
                if (statusEl) statusEl.textContent = healthData && healthData.status !== 'ok'
                    ? 'API ok · Steuerung eingeschränkt'
                    : 'Verbunden';
                if (dotEl) { dotEl.classList.add('u-dot-ok'); dotEl.classList.remove('u-dot-secondary'); }
            } else {
                if (statusEl) statusEl.textContent = 'Verbindung unterbrochen';
                if (dotEl) { dotEl.classList.add('u-dot-secondary'); dotEl.classList.remove('u-dot-ok'); }
            }
        }

        function showControlFeedback(text, isError = false) {
            const el = document.getElementById('control-feedback');
            if (!el) return;
            el.textContent = text;
            el.className = 'status-badge ' + (isError ? 'badge-compressor off' : 'badge-info');
            el.hidden = false;
            window.clearTimeout(showControlFeedback.timer);
            showControlFeedback.timer = window.setTimeout(() => { el.hidden = true; }, 8000);
        }

        async function sendControl(command, params = {}) {
            // Timeout (Review 14.12.2026): ohne Abbruch blieb ein haengender
            // /control-Aufruf stumm - der Nutzer dachte, er haette geschaltet.
            const controller = new AbortController();
            const timeoutId = setTimeout(() => controller.abort(), STATUS_TIMEOUT_MS);
            try {
                const response = await fetch(`${API_BASE}/control?ts=${Date.now()}`, {
                    method: 'POST',
                    signal: controller.signal,
                    headers: apiHeaders({ 'Content-Type': 'application/json' }),
                    body: JSON.stringify({ command, params })
                });
                let result;
                try {
                    result = await response.json();
                } catch (_parseError) {
                    result = null;
                }
                if (!response.ok) {
                    throw new Error(result?.detail || result?.message || ('API-Fehler ' + response.status));
                }
                const beendetDienst = (command === 'notaus' || command === 'notaus_aus');
                if (beendetDienst) {
                    const hinweis = command === 'notaus'
                        ? 'Not-Aus ausgefuehrt. Der Dienst beendet sich, WebApp und Telegram gehen offline. '
                          + 'Wieder annehmen: systemctl restart wpsteuerung, danach die Sperre loesen.'
                        : 'Not-Aus geloest, die Steuerung heizt wieder.';
                    showControlFeedback(hinweis, command !== 'notaus_aus');
                    if (command === 'notaus') return;
                } else {
                    showControlFeedback(result?.status === 'queued'
                        ? 'Befehl eingereiht, der Main-Loop verarbeitet ihn.'
                        : 'Befehl angenommen.');
                }
                await fetchStatus();
                return true;
            } catch (error) {
                const fehlerText = error.name === 'AbortError'
                    ? 'Zeitüberschreitung - Befehl nicht bestätigt'
                    : (error.message || 'Unbekannter API-Fehler');
                console.error('Fehler beim Senden des Befehls:', error);
                // Ins Steuerungs-Log (1.10.29): Ein gescheiterter Befehl ist
                // die wichtigste Fehlerklasse ueberhaupt - der Nutzer denkt,
                // er haette geschaltet, und es ist nichts passiert.
                meldeAnServer('Steuerbefehl: ' + fehlerText, 'befehl');
                showControlFeedback(fehlerText, true);
                const errorPanel = document.getElementById('error-panel');
                const errorMsg = document.getElementById('error-message');
                if (errorPanel && errorMsg) {
                    errorMsg.textContent = fehlerText;
                    errorPanel.hidden = false;
                }
                return false;
            } finally {
                clearTimeout(timeoutId);
            }
        }

        // Visualisiert SOC und Energiefluss (PV / Hausverbrauch / Netzbezug)
        // als Balkendiagramm. Rein informativ - die Regel-Engine rechnet
        // unabhaengig hiervon. Die Balken-Skala ist DYNAMISCH: mindestens
        // 5000 W Grundskala, wird aber automatisch auf den groessten der
        // drei Werte hochgezogen (z. B. 13.000 W bei einer 13-kW-PV-Anlage).
        function updateEnergieBalken(energy) {
            if (!energy) return;

            // SOC-Balken (0..100 %).
            const socBalken = document.getElementById('energy-soc-bar');
            if (socBalken) {
                const soc = isFiniteNumber(energy.soc) ? Math.max(0, Math.min(100, Number(energy.soc))) : 0;
                socBalken.style.width = soc.toFixed(1) + '%';
                socBalken.className = 'temp-bar-fill' + (soc < 20 ? ' is-danger' : (soc < 40 ? ' is-warning' : ''));
            }

            // Energiefluss-Werte (PV, Hausverbrauch, Netzbezug) zuerst lesen,
            // damit die Skala aus dem groessten Wert gebildet werden kann.
            const feed = isFiniteNumber(energy.feed_in) ? Number(energy.feed_in) : 0;
            const netzbezug = feed < 0 ? Math.abs(feed) : 0;
            const pvW = isFiniteNumber(energy.pv_generation_w) ? Math.max(0, Number(energy.pv_generation_w)) : 0;
            const hausW = isFiniteNumber(energy.hausverbrauch_w) ? Math.max(0, Number(energy.hausverbrauch_w)) : 0;

            // Dynamische Skala: mindestens 5000 W, sonst der groesste Wert.
            const maxW = Math.max(5000, pvW, hausW, netzbezug);

            // Energiefluss-Balken (PV, Hausverbrauch, Netzbezug).
            const setzeFluss = (id, wert) => {
                const balken = document.getElementById('energy-flow-' + id);
                const wertEl = document.getElementById('energy-flow-' + id + '-val');
                if (!balken) return;
                const w = isFiniteNumber(wert) ? Math.max(0, Number(wert)) : 0;
                const pct = Math.max(0, Math.min(100, (w / maxW) * 100));
                balken.style.width = pct.toFixed(1) + '%';
                if (wertEl) wertEl.textContent = isFiniteNumber(wert) ? Math.round(wert) + ' W' : NO_DATA;
            };
            setzeFluss('pv', energy.pv_generation_w);
            setzeFluss('haus', energy.hausverbrauch_w);
            setzeFluss('grid', netzbezug);
        }

        // Visualisiert den Abstand der Ist-Temperatur zum Einschaltpunkt
        // als Fortschrittsbalken (0 % = weit weg, 100 % = erreicht) und
        // zeigt einen kompakten Sollwert-Hinweis ("noch X K bis Einschalten").
        // Rein informativ - die Regel-Engine rechnet unabhaengig hiervon.
        function updateTemperaturBalken(temperatures, setpoints) {
            if (!temperatures) return;
            const ziel = isFiniteNumber(setpoints?.einschaltpunkt) ? Number(setpoints.einschaltpunkt) : null;
            const minC = 20.0;   // linke Skala (kalt)
            const maxC = 65.0;   // rechte Skala (heiss, Legionellen)

            const setzeBalken = (sensorId, istId, wert) => {
                const balken = document.getElementById('temp-bar-' + sensorId);
                if (!balken) return;
                if (!isFiniteNumber(wert)) { balken.style.width = '0%'; return; }
                // Prozentuale Position auf der Skala (20..65 C).
                const pct = Math.max(0, Math.min(100, ((wert - minC) / (maxC - minC)) * 100));
                balken.style.width = pct.toFixed(1) + '%';
                // Farbe: nah am Ziel -> gruen, darueber -> orange, weit weg -> blau.
                // Frueher setzten BEIDE Zweige is-warning, eine is-ok-Klasse
                // gab es im CSS nicht (Review 14.12.2026).
                balken.className = 'temp-bar-fill';
                if (ziel !== null) {
                    if (wert >= ziel) balken.classList.add('is-warning');
                    else if (wert >= ziel - 3.0) balken.classList.add('is-ok');
                }
            };

            setzeBalken('oben', 'temp-oben', temperatures.oben);
            setzeBalken('mittig', 'temp-mittig', temperatures.mittig);
            setzeBalken('unten', 'temp-unten', temperatures.unten);

            // Sollwert-Hinweis: Abstand des unteren Fuehlers (Regelfuehler)
            // zum Einschaltpunkt. Nur, wenn beide Werte bekannt sind.
            const hinweis = document.getElementById('temp-target-hint');
            if (hinweis) {
                const unten = temperatures.unten;
                if (isFiniteNumber(unten) && ziel !== null) {
                    const delta = ziel - unten;
                    if (delta <= 0) {
                        hinweis.textContent = '✓ Einschaltpunkt erreicht (' + ziel.toFixed(1) + ' °C)';
                        hinweis.className = 'u-target-ok';
                    } else {
                        hinweis.textContent = 'noch ' + delta.toFixed(1) + ' K bis Einschalten (' + ziel.toFixed(1) + ' °C)';
                        hinweis.className = 'u-text-secondary';
                    }
                } else {
                    hinweis.textContent = '';
                }
            }
        }

                function updateValues() {
            if (!statusData) return;

            const { temperatures, compressor, mode, energy, system, setpoints, priority } = statusData;
            const isRunning = compressor.status === 'EIN';

            // Kompressor
            // setClass/setText statt direktem Zugriff: fehlt ein Element
            // (alter Cache, umbenannte id, nicht gerendertes Card), waere der
            // direkte Zugriff ein TypeError auf null - und der wuerde den Rest
            // von updateValues abbrechen. Genau so blieb die Anzeige
            // unvollstaendig, waehrend die Verbindung "verbunden" blieb.
            setClass('compressor-status', 'badge ' + (isRunning ? 'badge-success' : 'badge-danger'));
            setText('compressor-status', isRunning ? 'AKTIV' : 'AUS');
            setText('runtime-today', compressor.runtime_today);
            const rcr = document.getElementById('runtime-current-row');
            if (isRunning) {
                if (!rcr) {
                    const row = document.createElement('div');
                    row.className = 'info-row'; row.id = 'runtime-current-row';
                    // Nur statisches Markup, der Wert kommt per textContent.
                    const label = document.createElement('span');
                    label.className = 'info-label';
                    label.textContent = 'Aktuelle Laufzeit';
                    const wert = document.createElement('span');
                    wert.className = 'info-value'; wert.id = 'runtime-current';
                    wert.textContent = compressor.runtime_current;
                    row.append(label, wert);
                    insertAfter('runtime-today-row', row);
                } else {
                    setText('runtime-current', compressor.runtime_current);
                }
            } else if (rcr) { rcr.remove(); }
            setClass('compressor-btn', 'btn ' + (isRunning ? 'btn-danger' : 'btn-primary'));
            setText('compressor-btn', isRunning ? 'Ausschalten' : 'Einschalten');
            const btn = document.getElementById('compressor-btn');
            if (btn) btn.onclick = function() { sendControl(isRunning ? 'force_off' : 'force_on'); };

            // Not-Aus: Ausloesen OH Rueckfrage - im Ernstfall darf keine
            // Bestaetigung den Kompressor weiterlaufen lassen. Das Aufheben
            // verlangt dagegen eine Rueckfrage, weil es die Sperre entfernt.
            const notausAktiv = !!(mode && mode.notaus_aktiv);
            const nb = document.getElementById('notaus-btn');
            const nr = document.getElementById('notaus-row');
            const ng = document.getElementById('notaus-reset-group');
            if (nb) {
                nb.hidden = notausAktiv;
                nb.onclick = function() { sendControl('notaus', { grund: 'WebApp' }); };
            }
            if (nr) {
                nr.hidden = !notausAktiv;
                const ni = document.getElementById('notaus-info');
                if (ni) {
                    ni.textContent = (mode.notaus_grund ? mode.notaus_grund : '—')
                        + (mode.notaus_ts ? ' (' + mode.notaus_ts + ')' : '');
                }
            }
            if (ng) {
                ng.hidden = !notausAktiv;
                const rb = document.getElementById('notaus-reset-btn');
                if (rb) {
                    rb.onclick = function() {
                        if (confirm('Not-Aus aufheben? Die Steuerung heizt wieder.')) {
                            sendControl('notaus_aus');
                        }
                    };
                }
            }
            // Bei gesperrtem Zustand darf der normale Einschaltknopf nicht
            // als sinnvolle Alternative erscheinen.
            if (btn) btn.disabled = notausAktiv;

            // Temperaturen
            setText('temp-boiler', temperatures.boiler?.toFixed(1) || NO_DATA);
            setText('temp-oben', temperatures.oben?.toFixed(1) || NO_DATA);
            setText('temp-mittig', temperatures.mittig?.toFixed(1) || NO_DATA);
            setText('temp-unten', temperatures.unten?.toFixed(1) || NO_DATA);
            setText('temp-verdampfer', temperatures.verdampfer?.toFixed(1) || NO_DATA);
            updateTemperaturBalken(temperatures, setpoints);

            // Sollwerte
            setText('setpoint-ein', setpoints?.einschaltpunkt ?? NO_DATA);
            setText('setpoint-aus', setpoints?.ausschaltpunkt ?? NO_DATA);
            setText('setpoint-sicherheit', setpoints?.sicherheits_temp ?? NO_DATA);
            setText('setpoint-verdampfer', setpoints?.verdampfertemperatur ?? NO_DATA);

            // Aktive Regel
            const ruleName = mode.active_rule || 'Keine';
            // Gewinner der aktuellen Bewertung. Nicht verwechseln mit
            // `active_rule`: das ist die Startregel des laufenden Zyklus und
            // kann waehrend des Laufs von einem anderen Gewinner abgeloest
            // werden (Bsp. 17.12.2026: Zyklus von CalcStart-Abend gestartet,
            // Bademodus-Abweichung uebernimmt die Setpoints 40.1/45 C).
            const gewinnerName = (mode.winner_rule !== undefined && mode.winner_rule !== null)
                ? (mode.winner_rule || '')
                : (mode.requested_rule || '');
            setText('rule-name', ruleName);
            setText('rule-requested', mode.requested_rule || mode.winner_rule || '—');
            setText('rule-source', mode.source_at_start || mode.effective_source || '—');
            setText('rule-source-current', mode.source_current || mode.effective_source || '—');
            // Fuehler der Entscheidungsregel - die Zeile heisst bereits
            // "Fuehler", der fruehere Prefix erzeugte "Fuehler: Fuehler: Unten".
            const entscheidungsRegel = gewinnerName || mode.requested_rule || '';
            const ergEntscheidung = (statusData.regel_ergebnisse || []).find(
                function (e) { return e && entscheidungsRegel && e.name === entscheidungsRegel; });
            const sensorEntscheidung = fuehlerAnzeigeName(
                ergEntscheidung && ergEntscheidung.temperaturfuehler);
            setText('rule-sensor', sensorEntscheidung || mode.active_rule_sensor || '');
            const rd = document.getElementById('rule-decision');
            // Normalzustand vs. Stoerung kommt aus der API (`blocking_kind`):
            // "boiler_bereits_warm" und "boiler_max_erreicht" (planmaessiger
            // Abschluss bzw. Kuehlphase danach) sind Info, die harte
            // Boiler-Maximum-Abschaltung bleibt Warnung. Der Code-Vergleich
            // ist nur noch der Rueckfall fuer aeltere API-Antworten.
            const bk = mode.blocking_code || '';
            const bkKind = mode.blocking_kind
                || (bk === 'boiler_bereits_warm' ? 'info' : 'alarm');
            if (mode.blocking_reason) {
                setText('rule-decision', mode.blocking_reason);
                setClass('rule-decision', bkKind === 'info' ? 'badge badge-info' : 'badge badge-warning');
            }
            else if (isRunning) {
                // Laeuft bereits: "EINSCHALTEN empfohlen" war irrefuehrend
                // (Befund 17.12.2026, Karte zeigte es trotz laufendem Zyklus).
                setText('rule-decision', 'Kompressor läuft');
                setClass('rule-decision', 'badge badge-success');
            }
            else if (mode.soll_einschalten) { setText('rule-decision', 'EINSCHALTEN empfohlen'); setClass('rule-decision', 'badge badge-success'); }
            else { setText('rule-decision', 'AUS - kein Bedarf'); setClass('rule-decision', 'badge badge-danger'); }

            // Prioritaeten-Regeln aktualisieren (sortiert nach Prioritaet)
            if (priority && priority.regeln) {
                const container = document.getElementById('rules-list');
                if (container) {
                    const rulesHtml = regelnHtmlBauen(priority.regeln, statusData.regel_ergebnisse, gewinnerName);
                    // Nur neu rendern, wenn sich das Regel-HTML tatsaechlich
                    // geaendert hat (Entscheidung/Wechsel) - sonst bleibt der
                    // DOM (und Fokus/Scroll) bei jedem 5-s-Poll unangetastet.
                    if (rulesHtml !== lastRulesHtml) {
                        container.innerHTML = rulesHtml;
                        lastRulesHtml = rulesHtml;
                    }
                }
            }

            // Entscheidungs-Zusammenfassung ueber der Regelliste
            const sumEl = document.getElementById('rules-summary');
            if (sumEl && statusData && statusData.regel_ergebnisse) {
                const aktive = statusData.regel_ergebnisse.filter(e => e.aktiv);
                const einsCnt = aktive.filter(e => e.einschalten === true).length;
                const ausCnt = aktive.filter(e => e.einschalten === false).length;
                sumEl.textContent = aktive.length + ' Regeln bewerten aktiv · ' + einsCnt +
                    ' wollen heizen · ' + ausCnt + ' sagen AUS' +
                    (gewinnerName ? ' · Gewinner: ' + gewinnerName : '');
            }

            // Selbstlernen anzeigen
            const lrn = statusData.learning || {};
            // BUGFIX (22.10.2026): LERNSTAND anzeigen - wie viele Rohdaten
            // vorliegen und wie weit das Gelernte fortgeschritten ist.
            (() => {
                const stand = lrn.lernstand || {};
                const setze = (id, text, klasse) => {
                    const el = document.getElementById(id);
                    if (!el) return;
                    el.textContent = text;
                    if (klasse) el.className = 'info-value u-text-075 ' + klasse;
                };
                if (!Object.keys(stand).length) {
                    setze('learn-stand', 'keine Daten (Neuinstallation?)');
                    return;
                }
                // Gesamt-Fortschritt: die drei Lernziele und ihre Schwellen.
                const ziele = [
                    { name: 'Stundenprofil', wert: stand.stundenprofil_stunden || 0, ziel: 24 },
                    // Fuer die Tagesbilanz zaehlt die aktuelle SAISON -
                    // nur dann kennt die Steuerung den Verbrauch des
                    // jeweiligen Tages in dieser Jahreszeit.
                    { name: 'Tagesbilanz', wert: stand.tagesbilanz_wochentage_saison || 0, ziel: 7 },
                    { name: 'Prognose-Korrektur', wert: stand.korrektur_stunden || 0, ziel: 12 },
                ];
                const fertig = ziele.filter(z => z.wert >= z.ziel).length;
                const farbKlasse = fertig === 3 ? 'u-color-ok' : (fertig > 0 ? 'u-color-warn' : 'u-text-secondary');
                setze('learn-stand', fertig + '/3 Ziele vollstaendig', farbKlasse);

                const tage = stand.stundenprofil_tage || 0;
                setze('learn-stand-stunden',
                    (stand.stundenprofil_stunden || 0) + ' von 24 Stunden'
                    + (tage ? ' (ueber ' + tage + ' Tage)' : ''),
                    (stand.stundenprofil_stunden || 0) >= 24 ? 'u-color-ok' : '');

                const wtag = stand.tagesbilanz_wochentage_saison || 0;
                const saison = stand.saison || '';
                setze('learn-stand-bilanz',
                    wtag + ' von 7 Wochentagen'
                    + (saison ? ' (' + saison + ')' : '')
                    + (stand.tagesbilanz_tage ? ', ' + stand.tagesbilanz_tage + ' Tage' : ''),
                    wtag >= 7 ? 'u-color-ok' : '');

                // BUGFIX (22.10.2026): Wenn noch kein Ziel erreicht ist,
                // erklaeren, dass das KEIN Fehler ist - die Steuerung
                // nutzt dann noch die Standardwerte. Ohne den Hinweis
                // wirkt die Anzeige wie eine Stoerung.
                const hinweisRow = document.getElementById('learn-stand-hinweis-row');
                const hinweisEl = document.getElementById('learn-stand-hinweis');
                if (hinweisRow && hinweisEl) {
                    if (fertig === 0) {
                        hinweisRow.hidden = false;
                        hinweisEl.textContent = 'Noch kein Ziel erreicht - die Steuerung nutzt'
                            + ' aktuell Standardwerte. Das ist normal nach einem Neustart'
                            + ' und behebt sich mit den Betriebstagen.';
                    } else if (fertig < 3) {
                        hinweisRow.hidden = false;
                        hinweisEl.textContent = 'Ziel noch nicht erreicht - die betroffene'
                            + ' Regel nutzt bis dahin einen Mittelwert statt des'
                            + ' Tagesprofils.';
                    } else {
                        hinweisRow.hidden = true;
                        hinweisEl.textContent = '';
                    }
                }

                const korr = stand.korrektur_stunden || 0;
                setze('learn-stand-korrektur',
                    korr + ' von 12 Stunden',
                    korr >= 12 ? 'u-color-ok' : '');
            })();
            // Start-Korrektur (adaptiv, EWMA) - je Tagtyp UND Etappe.
            // Positiv = Start frueher, negativ = spaeter; 0 = neutral.
            (() => {
                const skEl = document.getElementById('learn-startkorrektur');
                if (!skEl) return;
                const sk = lrn.start_korrektur_min;
                if (!sk || typeof sk !== 'object') {
                    skEl.textContent = 'nicht verfuegbar';
                    return;
                }
                if (sk.aktiv === false) {
                    skEl.textContent = 'inaktiv';
                    skEl.className = 'info-value u-text-075 u-color-secondary';
                    return;
                }
                const fmt = (v) => (v == null ? '—'
                    : (v > 0 ? '+' : '') + Number(v).toFixed(1).replace('.', ',') + ' min');
                const wf = sk.werk || {};
                const we = sk.we || {};
                skEl.textContent = 'Mo-Fr  Mittag ' + fmt(wf.Mittag) + ' · Abend ' + fmt(wf.Abend)
                    + '  |  Sa-So  Mittag ' + fmt(we.Mittag) + ' · Abend ' + fmt(we.Abend);

            })();
            // Lern-Diagnose (Alter, Residuen, Faktor-Saettigung)
            (() => {
                const driftEl = document.getElementById('learn-drift');
                if (!driftEl) return;
                const drift = lrn.lernstand_drift || {};
                const warnungen = Array.isArray(drift.warnungen) ? drift.warnungen : [];
                const details = drift.details || {};
                if (!warnungen.length) {
                    const zAlter = details.alter_letzte_zapfung_tage;
                    const zAlterTxt = (zAlter == null) ? '' : ' · letzte Zapfung vor ' + Number(zAlter).toFixed(0) + 'T';
                    driftEl.textContent = 'OK' + zAlterTxt;
                    driftEl.classList.remove('u-color-warn');
                    return;
                }
                driftEl.textContent = warnungen.join(' · ');
                driftEl.classList.add('u-color-warn');
            })();
            const ltEl = document.getElementById('learn-target');
            if (ltEl) {
                // Gelernte ABEND-Zapfzeit (EWMA). Erst wenn das
                // Qualitaets-Gate sie als verlaesslich bestaetigt
                // (learned_target_hour_wirksam gesetzt), ueberschreibt
                // sie den 18:00-Rueckfall - und dann gilt die wirksame
                // Zielzeit ZAPFZEIT MINUS 1 h Vorlauf (der Speicher muss
                // schon vorher warm sein). Beides wird offen gezeigt.
                const _fmtStunde = (v) => {
                    const hh = Math.floor(v);
                    const mm = Math.round((v - hh) * 60);
                    return String(hh).padStart(2, '0') + ':' + String(mm).padStart(2, '0');
                };
                if (lrn.learned_target_hour != null) {
                    let txt = _fmtStunde(Number(lrn.learned_target_hour)) +
                        ' (' + (lrn.target_hour_samples ?? 0) + ' Zapfungen)';
                    const wirk = lrn.learned_target_hour_wirksam;
                    if (wirk != null && Number.isFinite(Number(wirk))) {
                        const ziel = Math.max(0, Number(wirk) - 1.0);
                        txt += ' · Ziel ' + _fmtStunde(ziel) + ' (Zapfzeit -1h)';
                    } else {
                        txt += ' · noch nicht verlaesslich (Rueckfall 18:00)';
                    }
                    ltEl.textContent = txt;
                }
                // Mittags-Zapfzeit symmetrisch zum Abend (12.12.2026):
                // eigene Lernkarte-Zeile ueber das Learn-Element
                // 'learn-mittag-target' (s. renderApp-Template nicht
                // noetig - wird hier als Hinweis unter der Abend-Zeile
                // angehaengt, wenn das Feld vorhanden ist).
                const lmEl = document.getElementById('learn-mittag-target');
                if (lmEl && lrn.learned_mittag_target_hour != null) {
                    let txt = _fmtStunde(Number(lrn.learned_mittag_target_hour)) +
                        ' (' + (lrn.mittag_target_hour_samples ?? 0) + ' Zapfungen)';
                    const wirkM = lrn.learned_mittag_target_hour_wirksam;
                    if (wirkM != null && Number.isFinite(Number(wirkM))) {
                        const zielM = Math.max(0, Number(wirkM) - 1.0);
                        txt += ' · Ziel ' + _fmtStunde(zielM) + ' (Zapfzeit -1h)';
                    } else {
                        txt += ' · noch nicht verlaesslich (Rueckfall 12:00)';
                    }
                    lmEl.textContent = txt;
                }
                const fw = lrn.learned_evening_window;
                setText('learn-fenster', (fw && fw.length === 2)
                    ? fw[0].toFixed(1).replace('.', ',') + ' - ' + fw[1].toFixed(1).replace('.', ',') + ' Uhr'
                    : 'noch nicht gelernt (<4 Zapfungen)');
                [['winter', 'learn-rate-winter'], ['fruehling', 'learn-rate-fruehling'], ['summer', 'learn-rate-summer'], ['herbst', 'learn-rate-herbst']].forEach(function(p) {
                    const alle = lrn.heat_rates || {};
                    // Altbestand "transition" als Fallback fuer Fruehling/Herbst.
                    const hr = alle[p[0]] || alle['transition'] || {};
                    // Heizraten-Trend (12/2026): letzte N zaehlfaehige Zyklen
                    // vs. vorherige N/Basis - macht Verschlechterung sichtbar,
                    // die der EWMA allein verschleiert. Rot bei Warn-Episode.
                    const trend = ((lrn.heizraten_trend || {}).je_saison || {})[p[0]];
                    let trendTxt = '';
                    if (trend) {
                        const aend = Number(trend.aenderung_prozent || 0);
                        const vorzeichen = aend > 0 ? '+' : '';
                        trendTxt = ' · Trend ' + (trend.pfeil || '') + ' ' + vorzeichen
                            + aend.toFixed(0) + '% (' + Number(trend.mittel_aktuell).toFixed(2)
                            + ' vs. ' + Number(trend.referenz).toFixed(2) + ' °C/h)';
                    }
                    setText(p[1], (hr.avg != null ? Number(hr.avg).toFixed(2) + ' °C/h' : NO_DATA) +
                        ' (n=' + (hr.count ?? 0) + ')' + trendTxt);
                    const rateEl = document.getElementById(p[1]);
                    if (rateEl && trend && trend.warn_aktiv) {
                        rateEl.classList.add('u-color-warn');
                        rateEl.title = 'Heizrate verschlechtert (letzte Zyklen vs. Referenz) - Verdampfer/Filter pruefen?';
                    } else if (rateEl) {
                        rateEl.classList.remove('u-color-warn');
                        rateEl.removeAttribute('title');
                    }
                });
                                setText('learn-counts', (lrn.total_cycles ?? 0) + ' Heizzyklen / ' + (lrn.total_usage_events ?? 0) + ' Zapfungen');
            }

            // Morgen-Zielzeit
            const moEl = document.getElementById('learn-morgen');
            if (moEl) {
                const mSamples = lrn.morning_target_hour_samples ?? 0;
                if (mSamples > 0 && lrn.learned_morning_target_hour != null) {
                    const mh = Math.floor(lrn.learned_morning_target_hour);
                    const mm2 = Math.round((lrn.learned_morning_target_hour - mh) * 60);
                    moEl.textContent = String(mh).padStart(2, '0') + ':' + String(mm2).padStart(2, '0')
                        + ' (' + mSamples + ' Zapfungen)';
                } else {
                    // Noch keine Morgen-Zapfung gelernt -> aussagekraeftiger Hinweis
                    const mDef = lrn.learned_morning_target_hour ?? 7.0;
                    const mh = Math.floor(mDef);
                    const mm2 = Math.round((mDef - mh) * 60);
                    moEl.textContent = 'Default ' + String(mh).padStart(2, '0') + ':' + String(mm2).padStart(2, '0')
                        + ' (noch <3 Morgen-Zapfungen)';
                    moEl.classList.add('u-text-secondary');
                }
            }

            // Forecast-Kalibrierung (Baustein B)
            const fcEl = document.getElementById('learn-fc-ratio');
            if (fcEl) {
                const nFc = lrn.forecast_ratio_samples ?? 0;
                const rFc = Number(lrn.forecast_ratio ?? 1.0);
                if (nFc >= 3 && Math.abs(rFc - 1.0) > 0.005) {
                    fcEl.textContent = 'x' + rFc.toFixed(2).replace('.', ',') + ' (' + nFc + ' Tage)';
                    fcEl.className = 'info-value u-text-075 ' + (rFc < 0.9 ? 'u-color-warn' : (rFc > 1.1 ? 'u-color-green' : ''));
                } else if (nFc > 0) {
                    fcEl.textContent = 'sammelt Daten (' + nFc + '/3 Tage)';
                    fcEl.className = 'info-value u-text-075 u-color-secondary';
                } else {
                    // Noch keine Kalibrierungsdaten -> verständlicher Hinweis
                    fcEl.textContent = 'noch keine Daten (ab 3 Tagen)';
                    fcEl.className = 'info-value u-text-075 u-color-secondary';
                }
            }

            // Forecast-Kalibrierung: Separate Dashboard-Karte ebenfalls befuellen.
            // Ohne diesen Block bleiben die Kalibrierungswerte leer.
            const calibFactorEl = document.getElementById('calib-factor');
            const calibSamplesEl = document.getElementById('calib-samples');
            const calibStatusEl = document.getElementById('calib-status');
            const calibStatusRow = document.getElementById('calib-status-row');
            if (calibFactorEl && calibSamplesEl) {
                const nCalib = Math.max(0, Number(lrn.forecast_ratio_samples) || 0);
                const rCalib = Number(lrn.forecast_ratio);
                const gültig = Number.isFinite(rCalib) && rCalib > 0;
                const faktorText = gültig
                    ? rCalib.toFixed(2).replace('.', ',')
                    : '1,00';
                if (nCalib >= 3) {
                    calibFactorEl.textContent = 'x' + faktorText;
                    if (calibStatusEl) calibStatusEl.textContent = 'aktiv';
                } else if (nCalib > 0) {
                    calibFactorEl.textContent = 'x' + faktorText + ' (sammelt)';
                    if (calibStatusEl) calibStatusEl.textContent = nCalib + '/3 Tage';
                } else {
                    calibFactorEl.textContent = 'x' + faktorText + ' (Default)';
                    if (calibStatusEl) calibStatusEl.textContent = 'wartet auf 20-Uhr-Daten';
                }
                calibSamplesEl.textContent = nCalib + '/3 Tage';
                if (calibStatusEl && calibStatusRow) {
                    calibStatusRow.hidden = false;
                }
            }

            // Quellen-Split (Baustein A)
            const qEl = document.getElementById('learn-quellen');
            if (qEl) {
                const rt = ((lrn.quellen || {}).runtime_sec) || {};
                const total = Object.values(rt).reduce((a, b) => a + (Number(b) || 0), 0);
                if (total > 0) {
                    const pct = k => Math.round((Number(rt[k]) || 0) / total * 100);
                    qEl.textContent = 'PV ' + pct('pv') + '% \u00b7 Batt ' + pct('batterie') + '%'
                        + ' \u00b7 Gemischt ' + pct('gemischt') + '% \u00b7 Netz ' + pct('netz') + '%';
                    qEl.className = (pct('netz') >= 20 || pct('gemischt') >= 30) ? 'info-value u-text-075 u-color-red' : 'info-value u-text-075';
                } else {
                    qEl.textContent = 'noch keine Zyklen';
                }
            }

            // Zu-frueh-Events
            const zfEl = document.getElementById('learn-zufrueh');
            if (zfEl) {
                const z14 = (lrn.quellen || {}).zu_frueh_14d;
                if (z14 != null) {
                    zfEl.textContent = z14 + 'x in 14 Tagen';
                    zfEl.className = z14 > 3 ? 'info-value u-text-075 u-color-red' : 'info-value u-text-075';
                }
            }

            // Letzte Zapfung anzeigen
                        const lzEl = document.getElementById('learn-letzte-zapfung');
                        if (lzEl && lrn.letzte_zapfung) {
                            const ev = lrn.letzte_zapfung;
                            const ts = ev.timestamp ? ev.timestamp.slice(11, 16) : '?';
                            const drop = Number(ev.drop_gesamt_k || 0).toFixed(1);
                            // BUGFIX 07.12.2026: Bisher wurde drop*0.5 (KELVIN)
                            // direkt mit "h"-Label angezeigt. Die Regel rechnet
                            // aber Stunden: hours_needed -= drop*0.5/Rate
                            // (regel_calculated_start.py). Bei 15,7K Abfall und
                            // 5,02 C/h sind ~1,6h gemeint, nicht ~7,9h - die
                            // Anzeige ueberschaetzte die Learning-Wirkung um
                            // den Faktor Rate. Rate = gelernte Heizrate der
                            // aktuellen Saison (wie die Regel), Default 3,0 C/h
                            // wenn noch nicht genuegend Samples.
                            const saisonKey = {
                                winter: 'winter', fruehling: 'transition',
                                herbst: 'transition', sommer: 'summer'
                            }[lrn.saison] || 'winter';
                            const hr = ((lrn.heat_rates || {})[saisonKey] || {});
                            const rate = (Number(hr.count) >= 3 && Number(hr.avg) > 0)
                                ? Number(hr.avg) : 3.0;
                            const nutzen = Math.round((Number(drop) * 0.5 / Math.max(rate, 0.1)) * 10) / 10;
                            const rateStr = rate.toFixed(1).replace('.', ',');
                            lzEl.textContent = ts + ' Uhr \u2192 Abfall ' + drop + 'K (gew.), CalcStart-Einsparung ~' + nutzen + 'h (bei ' + rateStr + ' C/h)';
                            lzEl.title = 'Temp-Verlauf: unten ' + (ev.drop_unten_k ?? '?') + 'K, mitte ' + (ev.drop_mitte_k ?? '?') + 'K, oben ' + (ev.drop_oben_k ?? '?') + 'K';
                        } else if (lzEl) {
                            lzEl.textContent = 'keine erkannte Zapfung';
                        }

                        // Zapfungs-Vorhaltung (BUGFIX 22.10.2026): Nach einer
                        // Zapfung bleibt "unten" sonst kalt. Die Vorhaltung
                        // hebt den Sollwert an, damit die Reserve VOR der
                        // Zapfung im Speicher liegt. Der Endpunkt liefert
                        // die gelernte Menge je Wochentag und die daraus
                        // berechnete Vorhaltung.
                        (() => {
                            const vEl = document.getElementById('learn-zapf-vorhaltung');
                            const hEl = document.getElementById('learn-zapf-hinweis');
                            if (!vEl) return;
                            fetch(`${API_BASE}/debug/zapfvorhaltung?ts=${Date.now()}`, {
                                cache: 'no-store', headers: apiHeaders()
                            }).then(r => r.json()).then(d => {
                                if (!d || !d.verfuegbar) {
                                    vEl.textContent = 'nicht verfuegbar';
                                    if (hEl) hEl.textContent = d && d.grund ? d.grund : '';
                                    return;
                                }
                                const vh = Number(d.vorhaltung_peak_k || 0);
                                if (vh <= 0) {
                                    vEl.textContent = 'inaktiv (noch keine Zapfungen gelernt)';
                                    vEl.className = 'info-value u-text-075 u-color-secondary';
                                } else {
                                    vEl.textContent = '+' + vh.toFixed(1) + 'K  (Soll ' +
                                        Number(d.sollwert_c).toFixed(0) + 'C \u2192 ' +
                                        Number(d.soll_mit_vorhaltung_c).toFixed(1) + 'C)';
                                    const warn = Number(d.soll_mit_vorhaltung_c) > Number(d.boiler_max_c);
                                    vEl.className = warn ? 'info-value u-text-075 u-color-red' : 'info-value u-text-075 u-color-accent';
                                }
                                if (hEl) {
                                    hEl.textContent = d.hinweis || '';
                                    const namen = ['Mo','Di','Mi','Do','Fr','Sa','So'];
                                    const teile = [];
                                    for (const nm of namen) {
                                        const e = (d.je_wochentag || {})[nm];
                                        if (!e || !e.menge_l) continue;
                                        teile.push(nm + ' ' + Number(e.menge_l).toFixed(0) + 'l' +
                                            (e.samples ? ' (n=' + e.samples + ')' : ''));
                                    }
                                    if (teile.length) {
                                        hEl.textContent += ' | Mengen: ' + teile.join(', ');
                                    }
                                }
                            }).catch(() => {
                                vEl.textContent = 'nicht erreichbar';
                                if (hEl) hEl.textContent = 'Der Endpunkt /debug/zapfvorhaltung antwortet nicht.';
                            });
                        })();

                        // PV-Ueberschuss-Profil (Balkendiagramm)
                        const spWrap = document.getElementById('surplus-bars');
            if (spWrap) {
                const prof = statusData.learning && statusData.learning.surplus_profil || {};
                // Tages-Haushaltsbilanz je Wochentag (BUGFIX 21.10.2026).
                // Gelernte Prognose-Korrektur je Stunde (BUGFIX 21.10.2026).
                (() => {
                    const korr = document.getElementById('prognose-korrektur');
                    if (!korr) return;
                    const lrn = statusData.learning || {};
                    const faktoren = lrn.stunden_korrekturfaktor || {};
                    const anzahl = lrn.stunden_abweichung_anzahl || 0;
                    const eintraege = Object.entries(faktoren)
                        .map(([h, f]) => ({ h: Number(h), f: Number(f) }))
                        .filter(x => Number.isFinite(x.h) && Number.isFinite(x.f))
                        .sort((a, b) => a.h - b.h);
                    if (!eintraege.length) {
                        korr.innerHTML = '<span class="u-text-secondary">'
                            + 'Prognose-Korrektur: noch keine Daten'
                            + (anzahl ? ' (' + anzahl + ' Messpunkte, braucht 3 je Stunde)' : '')
                            + '</span>';
                        return;
                    }
                    let html = '<div class="u-color-secondary u-mb3">'
                        + 'Prognose-Korrektur je Stunde (gelernt): Faktor auf die Wetterprognose</div>'
                        + '<div class="u-bar-wrap-korr">';
                    for (const e of eintraege) {
                        // 1.0 = Prognose passt, 0.5 = halb so viel wie prognostiziert
                        const abw = Math.abs(1 - e.f);
                        const h = Math.max(3, Math.round(abw * 30));
                        const farbKlasse = e.f >= 0.95 ? 'u-bar-ok' : (e.f >= 0.6 ? 'u-bar-warn' : 'u-bar-bad');
                        html += '<div class="u-bar-col">'
                            + '<div title="' + e.h + ' Uhr: Faktor ' + e.f.toFixed(2)
                            + ' (Prognose ' + (e.f < 1 ? 'zu optimistisch' : 'zu pessimistisch') + ')"'
                            + ' class="u-bar ' + farbKlasse + '" data-bh="' + h + '" ></div>'
                            + '<div class="u-bar-label-06">'
                            + String(e.h).padStart(2, '0') + '</div></div>';
                    }
                    html += '</div><div class="u-hinweis">'
                        + 'Gr&uuml;n = passt, Orange/Rot = Prognose zu optimistisch. '
                        + 'Der Faktor korrigiert das PV-Fenster-Ende.</div>';
                    korr.innerHTML = html;
                    wendeBalkenhoehen(korr);
                })();

                (() => {
                    const hw = document.getElementById('haushalt-wochentage');
                    if (!hw) return;
                    const lrnD = statusData.learning || {};
                    const profil = lrnD.haushalt_je_wochentag || {};
                    const namen = ['Mo','Di','Mi','Do','Fr','Sa','So'];
                    const saison = lrnD.saison || '';
                    // Schluessel entweder "wd" oder "wd-saison".
                    const teile = [];
                    const nurWochentag = [];
                    for (const [k, w] of Object.entries(profil)) {
                        const teileKey = String(k).split('-');
                        const wd = Number(teileKey[0]);
                        const sais = teileKey.length > 1 ? teileKey[1] : '';
                        const eintrag = { nm: namen[wd] || k, w: Number(w) || 0, sais: sais };
                        teile.push(eintrag);
                        if (!sais) nurWochentag.push(eintrag);
                    }
                    const n = lrnD.haushalt_tage_erfasst || 0;
                    if (!teile.length) {
                        hw.innerHTML = '<span class="u-text-secondary">Haushalt je Wochentag: noch keine Daten'
                            + (n ? ' (' + n + ' Tage erfasst, braucht 2 je Wochentag und Saison)' : ' (sammelt ab dem naechsten Tag)') + '</span>';
                        return;
                    }
                    // Bevorzugt die Werte der aktuellen Saison zeigen.
                    const aktuell = teile.filter(x => x.sais === saison);
                    const gezeigt = aktuell.length ? aktuell : nurWochentag;
                    const hinweis = aktuell.length
                        ? 'Haushalt je Wochentag (' + saison + ', Tagesbilanz, Median):'
                        : 'Haushalt je Wochentag (Tagesbilanz, Median) - noch keine Werte fuer ' + saison + ':';
                    const maxW = Math.max(1, ...gezeigt.map(x => x.w));
                    hw.innerHTML = '<div class="u-color-secondary u-mb3">' + escapeHtml(hinweis) + '</div>'
                        + '<div class="u-bar-wrap-week">'
                        + gezeigt.map(x => {
                            const h = Math.max(4, Math.round(x.w / maxW * 30));
                            return '<div class="u-bar-col">'
                                + '<div title="' + escapeHtml(x.nm) + ' (' + escapeHtml(x.sais || 'alle') + '): ' + Math.round(x.w) + ' Wh" class="u-bar u-bar-accent" data-bh="' + h + '" ></div>'
                                + '<div class="u-bar-label-065">' + escapeHtml(x.nm) + '</div>'
                                + '</div>';
                        }).join('')
                        + '</div>'
                        + (aktuell.length === 0 && nurWochentag.length
                            ? '<div class="u-hinweis">Zeigt die Werte ohne Saisontrennung.</div>'
                            : '');
                    wendeBalkenhoehen(hw);
                })();
                const stunden = Object.keys(prof).map(Number).sort((a, b) => a - b);
                if (!stunden.length) {
                    spWrap.innerHTML = '<div class="u-secondary-075">Noch nicht gelernt - sammelt stuendlichen Hausverbrauch (braucht einige Tage Betrieb).</div>';
                } else {
                    const maxW = Math.max(500, ...stunden.map(h => Number(prof[h]) || 0));
                    let barsHtml = '';
                    for (const h of stunden) {
                        const w = Number(prof[h]) || 0;
                        const hPct = Math.max(4, Math.round(w / maxW * 100));
                        // BUGFIX (21.10.2026): Das Profil misst jetzt den
                        // HAUSVERBRAUCH. Eine Verbrauchsspitze (z.B.
                        // Kochen) ist ein HOHER Wert - vorher galt umgekehrt
                        // ein niedriger Wert als Tief.
                        const tief = w > 800;
                        const farbKlasse = tief ? 'u-bar-bad' : 'u-bar-ok';
                        const textKlasse = tief ? 'u-color-bad' : 'u-color-ok';
                        barsHtml += '<div class="u-bar-col-wide">'
                            + '<div class="u-bar-inner-surplus">'
                            + '<div title="' + h + ' Uhr: ca. ' + Math.round(w) + ' W" class="u-w100 u-bar ' + farbKlasse + ' u-bar-u-radius" data-bp="' + hPct + '"></div></div>'
                            + '<div class="u-bar-label-06 ' + textKlasse + '">' + String(h).padStart(2, '0') + '</div>'
                            + '</div>';
                    }
                    spWrap.innerHTML = '<div class="u-bar-wrap-surplus">' + barsHtml + '</div>';
                    wendeBalkenhoehen(spWrap);
                }
            }

            // Solar-Stale-Warnung
            const staleRow = document.getElementById('energy-stale-row');
            if (staleRow) staleRow.hidden = !energy.solar_stale;

            // Energiebilanz (KPIs)
            const kpi = statusData.kpi || {};
            const heute = kpi.heute || {};
            const woche = kpi.sieben_tage || {};
            const el = (id) => document.getElementById(id);
            if (el('kpi-heute-kwh')) {
                el('kpi-heute-kwh').textContent = (heute.energie_kwh ?? 0).toFixed(1);
                el('kpi-heute-pv').textContent = heute.anteil_pv_batterie_prozent != null
                    ? heute.anteil_pv_batterie_prozent + ' %' : NO_DATA;
                el('kpi-heute-netz').textContent = (heute.netz_kwh ?? 0).toFixed(2) + ' kWh';
                el('kpi-heute-kosten').textContent = (heute.kosten_netz_eur ?? 0).toFixed(2) + ' EUR';
                el('kpi-heute-laufzeit').textContent = Math.round(heute.laufzeit_min ?? 0) + ' min';
                el('kpi-woche-pv').textContent = woche.anteil_pv_batterie_prozent != null
                    ? woche.anteil_pv_batterie_prozent + ' % (' + (woche.energie_kwh ?? 0).toFixed(1) + ' kWh)' : NO_DATA;
                el('kpi-woche-kosten').textContent = (woche.kosten_netz_eur ?? 0).toFixed(2) + ' EUR';
                // Aufschluesselung der Solarquelle + "unklar"-Anteil. Ohne diesen
                // Hinweis war der Solaranteil systematisch zu hoch: frueher wurden
                // Laufzeiten ohne PV-/Batterie-Nachweis pauschal als Solarstrom
                // verbucht (100 % statt ~79 %).
                if (el('kpi-heute-quellen')) {
                    const pvK = heute.pv_kwh ?? 0, battK = heute.batterie_kwh ?? 0,
                          netzK = heute.netz_kwh ?? 0, unklarK = heute.unklar_kwh ?? 0;
                    el('kpi-heute-quellen').textContent =
                        'PV ' + pvK.toFixed(2) + ' | Batt ' + battK.toFixed(2) +
                        ' | Netz ' + netzK.toFixed(2) + ' | unklar ' + unklarK.toFixed(2) + ' kWh';
                }
                if (el('kpi-heute-unklar')) {
                    const unklarMin = heute.unklar_laufzeit_min ?? 0;
                    const unklarPct = heute.anteil_unklar_prozent;
                    el('kpi-heute-unklar').textContent = unklarMin > 0
                        ? Math.round(unklarMin) + ' min / ' + unklarPct + ' % ohne PV-Nachweis'
                        : 'keine';
                }
            }

            // --- Boiler-Vorrat (Punkt A) ---
            const boiler = statusData.boiler || {};
            if (el('boiler-liter')) {
                el('boiler-liter').textContent = Math.round(boiler.liter_warm ?? 0);
                el('boiler-anteil').textContent = boiler.anteil_prozent != null
                    ? boiler.anteil_prozent.toFixed(1) + ' % warm' + (boiler.volumen_l != null ? ' von ' + Math.round(boiler.volumen_l) + ' L' : '') : NO_DATA;
                el('boiler-bar').style.width = Math.min(boiler.anteil_prozent ?? 0, 100) + '%';
            }

            // --- Taktschutz (Punkt D) ---
            const takt = statusData.taktschutz || {};
            if (el('takt-wechsel')) {
                el('takt-wechsel').textContent = takt.wechsel_pro_stunde ?? 0;
                el('takt-grenze').textContent = takt.max_wechsel ?? 8;
                const aktiv = (takt.wechsel_pro_stunde ?? 0) >= (takt.max_wechsel ?? 8);
                el('takt-status').textContent = !takt.aktiv_cfg ? 'Aus'
                    : aktiv ? '⚠ Ruhephase' : 'OK';
                el('takt-status').className = aktiv ? 'info-value u-takt-warn' : 'info-value';
            }

            // --- Komfort-Verletzungen (Punkt B) ---
            const komfort = statusData.komfort || {};
            if (el('learn-komfort')) {
                const v7 = komfort.verletzungen_7d ?? 0;
                el('learn-komfort').textContent = v7 + '/7T'
                    + (komfort.bonus_vorlauf_h > 0 ? ' (+0.5h Vorlauf)' : '');
                el('learn-komfort').className = v7 > 2 ? 'info-value u-color-red' : 'info-value';
            }

            // --- PV-Profil (Punkt E) ---
            const pvp = statusData.pv_profil || {};
            if (el('pv-peak') && pvp.stunden) {
                const peak = pvp.peak_wm2 ?? pvp.peak_watt ?? 0;
                el('pv-peak').textContent = peak.toFixed(0) + ' W/m²';
                const stunden = pvp.stunden;
                el('pv-mittag').textContent = stunden['12'] != null ? stunden['12'].toFixed(0) + ' W/m²' : NO_DATA;
                el('pv-abend').textContent = stunden['17'] != null ? stunden['17'].toFixed(0) + ' W/m²' : NO_DATA;
                
                // Forecast-Daten anzeigen (falls verfügbar)
                if (pvp.forecast_stunden) {
                    const forecastValues = Object.values(pvp.forecast_stunden);
                    const forecastSum = forecastValues.reduce((a,b) => a+b, 0);
                    const forecastPeak = Math.max(...forecastValues);
                    el('pv-forecast').textContent =
                        `Summe: ${forecastSum.toFixed(0)} Wh/m², Peak: ${forecastPeak.toFixed(0)} W/m²`;
                    el('forecast-info-row').hidden = false;
                }
                
                zeichnePvProfil(stunden, pvp.forecast_stunden);
            }

            // PV-Profil-Minichart (gelernt vs Forecast)
            function zeichnePvProfil(stunden, forecastStunde = null) {
                const canvas = document.getElementById('pv-profil-chart');
                if (!canvas) return;
                const ctx = canvas.getContext('2d');
                ctx.clearRect(0, 0, canvas.width, canvas.height);
                const w = canvas.width, h = canvas.height;
                let maxV = 0;
                for (const k in stunden) { if (stunden[k] > maxV) maxV = stunden[k]; }
                if (forecastStunde) {
                    for (const k in forecastStunde) { if (forecastStunde[k] > maxV) maxV = forecastStunde[k]; }
                }
                if (maxV <= 0) return;
                const bw = w / 24;
                for (let i = 0; i < 24; i++) {
                    // Historisches Profil (orange - links)
                    const histV = stunden[String(i)] ?? 0;
                    const histBh = (histV / maxV) * (h - 14);
                    const histGrad = ctx.createLinearGradient(0, h, 0, h - histBh);
                    histGrad.addColorStop(0, '#ff9800');
                    histGrad.addColorStop(1, '#ffc107');
                    ctx.fillStyle = histGrad;
                    ctx.fillRect(i * bw + 1, h - 10 - histBh, (bw - 2) / 2, histBh);

                    // Forecast (blau - rechts)
                    if (forecastStunde) {
                        const forecastV = forecastStunde[String(i)] ?? 0;
                        const forecastBh = (forecastV / maxV) * (h - 14);
                        const forecastGrad = ctx.createLinearGradient(0, h, 0, h - forecastBh);
                        forecastGrad.addColorStop(0, '#22b8cf');
                        forecastGrad.addColorStop(1, '#4dabf7');
                        ctx.fillStyle = forecastGrad;
                        ctx.fillRect(i * bw + 1 + (bw - 2) / 2, h - 10 - forecastBh, (bw - 2) / 2, forecastBh);
                    }

                    if (i % 6 === 0) {
                        ctx.fillStyle = '#888';
                        ctx.font = '9px sans-serif';
                        ctx.fillText(i, i * bw + 2, h - 1);
                    }
                }
            }

            // Letzte Entscheidungen
            const entEl = document.getElementById('entscheidungen-liste');
            if (entEl && statusData.entscheidungen) {
                const liste = statusData.entscheidungen;
                if (!liste.length) {
                    entEl.replaceChildren(Object.assign(
                        document.createElement('div'),
                        { textContent: 'Noch keine Eintraege', className: 'u-text-secondary' }
                    ));
                } else {
                    // SICHERHEIT: pro DOM-Element aufbauen statt innerHTML.
                    // `gewinner`/`grund` stammen aus dem Entscheidungslog
                    // (Regeltexte aus der Konfiguration) und sind fremde Daten -
                    // per innerHTML koennte ein Regelname HTML einschleusen.
                    const frag = document.createDocumentFragment();
                    liste.forEach(function(e) {
                        const zeit = (e.ts || '').split('T')[1] || e.ts;
                        const farbKlasse = e.laeuft ? 'u-color-ok-laeuft' : 'u-text-secondary';
                        const zeile = document.createElement('div');
                        zeile.className = 'u-decision-row';
                        const zeitB = document.createElement('b');
                        zeitB.className = farbKlasse;
                        zeitB.textContent = String(zeit).slice(0, 5);
                        const regelB = document.createElement('b');
                        regelB.textContent = e.gewinner || 'Keine';
                        const zustand = document.createElement('span');
                        zustand.className = e.soll_einschalten ? 'decision-ein' : 'decision-aus';
                        zustand.textContent = e.soll_einschalten ? 'EIN' : 'AUS';
                        const grund = document.createElement('div');
                        grund.className = 'u-decision-grund';
                        grund.textContent = e.grund || '';
                        grund.title = e.grund || '';
                        zeile.append(zeitB, ' ', regelB, ' ', zustand, grund);
                        frag.appendChild(zeile);
                    });
                    entEl.replaceChildren(frag);
                    entEl.scrollTop = entEl.scrollHeight;
                }
            }

            // Modi
            setText('mode-current', mode.current || 'Normal');
            setClass('switch-bath', 'switch' + (mode.bath_active ? ' active' : ''));
            setClass('switch-holiday', 'switch' + (mode.holiday_active ? ' active' : ''));
            // Zustaende fuer Klick-/Tastatur-Handler mitfuehren (Befund 17.12.2026:
            // data-active blieb nach dem Aktivieren auf "false" stehen, der
            // Bademodus war danach nicht mehr deaktivierbar).
            setzeSchalterZustand('bademodus', !!mode.bath_active);
            setzeSchalterZustand('urlaubsmodus', !!mode.holiday_active);
            setClass('switch-solar', 'switch' + (mode.solar_active ? ' active' : ''));
            setClass('switch-night', 'switch' + (mode.nightsperre_active ? ' active' : ''));
            setClass('switch-sommer', 'switch' + (mode.sommer_modus_aktiv ? ' active' : ''));
            setText('sommer-info', mode.sommer_modus_aktiv
                ? 'Temp-Offset: ' + mode.sommer_modus_offset_c + '°C (' + mode.sommer_modus_tage_ueber + '/' + mode.sommer_modus_benoetigte + ' Tage) | PV-Überschuss erst ab ' + (mode.pv_ueberschuss_schwelle_w ?? '?') + ' W'
                : 'Inaktiv (PV-Überschuss ab ' + (mode.pv_ueberschuss_schwelle_w ?? '?') + ' W)');

            // Legionellenprophylaxe (Planung / Status)
            const lgInfo = document.getElementById('legionellen-info');
            const lgDetail = document.getElementById('legionellen-detail');
            const lg = statusData.legionellen;
            if (lgInfo && lg) {
                if (lg.aktiv) {
                    lgInfo.textContent = '🔄 aktiv (Ziel ' + (lg.target_temp_c ?? '60') + '°C)';
                    setText('legionellen-detail', 'Legionellenfahrt laeuft gerade');
                } else if (lg.planned_day) {
                    lgInfo.textContent = '⏰ geplant: ' + lg.planned_day + ' ' + (lg.planned_time || '');
                    setText('legionellen-detail', lg.planned_reason ? ('Start am besten Forecast-Tag · ' + lg.planned_reason) : '');
                } else if (lg.last_done) {
                    lgInfo.textContent = '✓ erledigt: ' + lg.last_done;
                    setText('legionellen-detail', 'Diese Woche abgeschlossen');
                } else {
                    lgInfo.textContent = '— keine Planung';
                    setText('legionellen-detail', '');
                }
            }

            // Energie
            const fmtForecast = value => {
                if (value == null || value === '') return NO_DATA;
                const number = Number(value);
                return Number.isFinite(number) ? number.toFixed(2) + ' kWh/m²' : NO_DATA;
            };
            // setText statt getElementById(...).textContent: fehlt ein Element
            // (alter Cache, umbenannte id, nicht gerendertes Card), waere der
            // direkte Zugriff ein TypeError auf null - und der wuerde den Rest
            // von updateValues abbrechen.
            setText('energy-soc', energy.soc ?? 0);
            setText('energy-battery', formatBatterieLeistung(energy.battery_power));
            // Aktuelle Energiequelle (PV/Batterie/Netz) - dieselbe Quelle wie
            // in der Log-Statuszeile (Nutzerwunsch 15.12.2026).
            setText('energy-source', energy.energy_source || mode.source_current || NO_DATA);
            setText('energy-feedin', energy.feed_in ?? 0);
            setText('energy-ac', energy.ac_power ?? NO_DATA);
            // PV-Erzeugung und Hausverbrauch kommen aus der Gleichstromseite
            // bzw. aus der Bilanz. Ohne diese Zeilen bleiben die Felder nach
            // dem ersten Rendern stehen.
            // BUGFIX: Ein negativer pv_generation_w ist keine echte PV-Erzeugung
            // (Messfehler / Netzbezug). Die Anzeige zeigt dann 0 W + Hinweis.
            const pvWert = isFiniteNumber(energy.pv_generation_w) ? Number(energy.pv_generation_w) : null;
            if (pvWert !== null && pvWert < 0) {
                setText('energy-pv', '0 (Messfehler: ' + Math.round(pvWert) + ' W)');
            } else {
                setText('energy-pv', pvWert !== null ? Math.round(pvWert) : NO_DATA);
            }
            setText('energy-haus', energy.hausverbrauch_w ?? NO_DATA);
            updateEnergieBalken(energy);
            // Datenalter der Solax-Livedaten (B4b): zeigt die ~5-min-Granularitaet
            // des Wechselrichters, auch wenn solar_stale noch False ist.
            setText('energy-age', formatAge(energy.solar_age_s));
            setText('energy-forecast-today', fmtForecast(energy.forecast_today));
            setText('energy-forecast-tomorrow', fmtForecast(energy.forecast_tomorrow));
            setText('energy-forecast-day2', fmtForecast(energy.forecast_day2));
            // Wochenendprognose (Fr/Sa/So) fuer die Legionellenwahl.
            (() => {
                const el = document.getElementById('energy-forecast-wochenende');
                if (!el) return;
                const tage = energy.forecast_tage_wh_m2 || {};
                const namen = ['So','Mo','Di','Mi','Do','Fr','Sa'];
                const teile = Object.entries(tage).map(([d, w]) => {
                    const dt = new Date(d + 'T12:00:00');
                    return { nm: namen[dt.getDay()], w: Number(w) || 0 };
                }).filter(x => x.nm === 'Fr' || x.nm === 'Sa' || x.nm === 'So')
                  .sort((a, b) => a.nm.localeCompare(b.nm));
                el.textContent = teile.length
                    ? teile.map(x => x.nm + ' ' + Math.round(x.w)).join(' / ') + ' Wh'
                    : NO_DATA;
            })();

            // System
            setText('system-update', system.last_update || NO_DATA);
            setText('system-sunrise', energy.sunrise || NO_DATA);
            setText('system-sunset', energy.sunset || NO_DATA);
            if (priority) {
                setText('system-wp-leistung', (priority.wp_leistung || 0) + ' W');
                setText('system-nachtsperre', priority.nachtsperre_aktiv ? (priority.nachtsperre_start || '') + ' - ' + (priority.nachtsperre_ende || '') : 'Inaktiv');
            }
            const errEl = document.getElementById('exclusion-reason-row');
            if (system.exclusion_reason) {
                if (!errEl) {
                    const row = document.createElement('div');
                    row.className = 'info-row'; row.id = 'exclusion-reason-row';
                    // Statisches Markup, Sperrgrund per textContent (fremder Text).
                    const lbl = document.createElement('span');
                    lbl.className = 'info-label';
                    lbl.textContent = 'Fehler';
                    const val = document.createElement('span');
                    val.className = 'info-value badge badge-warning';
                    val.id = 'exclusion-reason';
                    val.textContent = system.exclusion_reason;
                    row.append(lbl, val);
                    insertAfter('system-update-row', row);
                } else {
                    setText('exclusion-reason', system.exclusion_reason);
                }
            } else if (errEl) { errEl.remove(); }
        }

                function renderApp() {
            if (!statusData) return;
            const { temperatures, compressor, mode, energy, system, setpoints, priority } = statusData;
            const isRunning = compressor.status === 'EIN';

            // Regelliste ueber denselben Renderpfad wie das Poll-Update
            // (regelnHtmlBauen). Das erzeugte HTML wird als lastRulesHtml
            // gemerkt, damit das unmittelbar folgende updateValues() die
            // Liste nicht erneut aufbaut (identischer Inhalt).
            const gewinnerRegelRender = (mode.winner_rule !== undefined && mode.winner_rule !== null)
                ? (mode.winner_rule || '')
                : (mode.requested_rule || '');
            const regelnHtml = regelnHtmlBauen(priority && priority.regeln,
                statusData.regel_ergebnisse, gewinnerRegelRender);
            lastRulesHtml = regelnHtml;

            const nachtsperreTxt = priority ? (priority.nachtsperre_start || '') + ' - ' + (priority.nachtsperre_ende || '') : '—';

                        setAppHtml(`
                <div class="grid grid-wide">
                    <div class="card">
                        <div class="chart-header-row">
                            <div class="u-flex">
                                <div class="card-icon blue">📈</div>
                                <div class="card-title">Temperaturverlauf</div>
                            </div>
                            <div class="chart-toolbar u-chart-toolbar-pad">
                                <button class="btn-icon" id="btn-zoom-reset" title="Zoom zurücksetzen" data-action="reset-zoom">⟲</button>
                                <button class="btn-icon" id="btn-horizontal" title="Horizontal-Modus" data-action="toggle-horizontal">↔</button>
                                <button class="btn-icon" id="btn-fullscreen" title="Vollbild" data-action="toggle-fullscreen">⬖</button>
                            </div>
                            <div class="time-range-group">
                                <button class="time-btn${currentHistoryHours === 1 ? ' active' : ''}" data-hours="1" data-action="load-history">1h</button>
                                <button class="time-btn${currentHistoryHours === 6 ? ' active' : ''}" data-hours="6" data-action="load-history">6h</button>
                                <button class="time-btn${currentHistoryHours === 12 ? ' active' : ''}" data-hours="12" data-action="load-history">12h</button>
                                <button class="time-btn${currentHistoryHours === 24 ? ' active' : ''}" data-hours="24" data-action="load-history">24h</button>
                                <button class="time-btn${currentHistoryHours === 48 ? ' active' : ''}" data-hours="48" data-action="load-history">2T</button>
                                <button class="time-btn${currentHistoryHours === 72 ? ' active' : ''}" data-hours="72" data-action="load-history">3T</button>
                                <button class="time-btn${currentHistoryHours === 168 ? ' active' : ''}" data-hours="168" data-action="load-history">7T</button>
                            </div>
                        </div>
                        <div class="chart-wrapper" id="chart-wrapper">
                            <div class="chart-scroll-hint">Chart horizontal scrollen</div>
                            <div class="chart-info">
                                <kbd>Mausrad</kbd> zoomen &middot; <kbd>Ziehen</kbd> pan &middot; <kbd>⟲</kbd> reset
                            </div>
                            <div id="history-quality" class="chart-info" aria-live="polite"></div>
                            <div id="chart-unavailable" class="chart-info u-chart-unavailable" role="status"
                                 hidden></div>
                            <div class="chart-inner">
                                <div class="u-chart-box"><canvas id="tempChart"></canvas></div>
                            </div>
                        </div>
                    </div>
                </div>

                <div class="grid">
                    <!-- Kompressor -->
                    <div class="card" id="compressor-card">
                        <div class="card-header">
                            <div class="card-icon ${isRunning ? 'green' : 'red'}">⚡</div>
                            <div class="card-title">Kompressor</div>
                        </div>
                        <div class="temp-display">
                            <span class="badge ${isRunning ? 'badge-success' : 'badge-danger'}" id="compressor-status">${isRunning ? 'AKTIV' : 'AUS'}</span>
                        </div>
                        <div class="info-row" id="runtime-today-row">
                            <span class="info-label">Laufzeit heute</span>
                            <span class="info-value" id="runtime-today">${compressor.runtime_today}</span>
                        </div>
                        ${isRunning ? '<div class="info-row" id="runtime-current-row"><span class="info-label">Aktuelle Laufzeit</span><span class="info-value" id="runtime-current">' + compressor.runtime_current + '</span></div>' : ''}
                        <div class="button-group">
                            <button class="btn ${isRunning ? 'btn-danger' : 'btn-primary'}" id="compressor-btn">${isRunning ? 'Ausschalten' : 'Einschalten'}</button>
                            <button class="btn btn-notaus" id="notaus-btn">🛑 NOT-AUS</button>
                        </div>
                        <div class="info-row" id="notaus-row" hidden>
                            <span class="info-label">Not-Aus aktiv</span>
                            <span class="info-value" id="notaus-info">—</span>
                        </div>
                        <div class="button-group" id="notaus-reset-group" hidden>
                            <button class="btn btn-primary" id="notaus-reset-btn">🟢 Not-Aus aufheben</button>
                        </div>
                    </div>

                    <!-- Temperaturen -->
                    <div class="card">
                        <div class="card-header">
                            <div class="card-icon orange">🌡️</div>
                            <div class="card-title">Temperaturen</div>
                        </div>
                        <div class="temp-display">
                            <span class="temp-value" id="temp-boiler">${temperatures.boiler?.toFixed(1) || NO_DATA}</span>
                            <span class="temp-unit">°C</span>
                        </div>
                        <div class="temp-label">Boiler oben</div>
                        <div class="temp-target" id="temp-target-hint"></div>
                        <div class="info-row"><span class="info-label">Oben</span><span class="info-value"><span id="temp-oben">${temperatures.oben?.toFixed(1) || NO_DATA}</span> °C</span></div>
                        <div class="temp-bar-row"><div class="temp-bar"><div class="temp-bar-fill" id="temp-bar-oben"></div></div></div>
                        <div class="info-row"><span class="info-label">Mitte</span><span class="info-value"><span id="temp-mittig">${temperatures.mittig?.toFixed(1) || NO_DATA}</span> °C</span></div>
                        <div class="temp-bar-row"><div class="temp-bar"><div class="temp-bar-fill" id="temp-bar-mittig"></div></div></div>
                        <div class="info-row"><span class="info-label">Unten</span><span class="info-value"><span id="temp-unten">${temperatures.unten?.toFixed(1) || NO_DATA}</span> °C</span></div>
                        <div class="temp-bar-row"><div class="temp-bar"><div class="temp-bar-fill" id="temp-bar-unten"></div></div></div>
                        <div class="info-row"><span class="info-label">Verdampfer</span><span class="info-value"><span id="temp-verdampfer">${temperatures.verdampfer?.toFixed(1) || NO_DATA}</span> °C</span></div>
                    </div>
                </div>

                <!-- Eigene Zeile: Die Energiekarte stand vorher im selben Grid
                     wie Kompressor/Temperaturen und wurde auf breiten
                     Bildschirmen neben statt unter der Temperaturkarte
                     angezeigt. -->
                <div class="grid">
                    <!-- Energie & Solar -->
                    <div class="card">
                        <div class="card-header">
                            <div class="card-icon green">🔋</div>
                            <div class="card-title">Energie & Solar</div>
                        </div>
                        <div class="temp-display">
                            <span class="temp-value" id="energy-soc">${energy.soc ?? 0}</span>
                            <span class="temp-unit">%</span>
                        </div>
                        <div class="temp-label">Batterie</div>
                        <div class="temp-bar-row"><div class="temp-bar"><div class="temp-bar-fill" id="energy-soc-bar"></div></div></div>
                        <div class="energy-flow" id="energy-flow">
                            <div class="energy-flow-row"><span class="energy-flow-label">PV-Erzeugung</span><div class="temp-bar"><div class="temp-bar-fill is-pv" id="energy-flow-pv"></div></div><span class="energy-flow-value" id="energy-flow-pv-val">—</span></div>
                            <div class="energy-flow-row"><span class="energy-flow-label">Hausverbrauch</span><div class="temp-bar"><div class="temp-bar-fill is-home" id="energy-flow-haus"></div></div><span class="energy-flow-value" id="energy-flow-haus-val">—</span></div>
                            <div class="energy-flow-row"><span class="energy-flow-label">Netzbezug</span><div class="temp-bar"><div class="temp-bar-fill is-grid" id="energy-flow-grid"></div></div><span class="energy-flow-value" id="energy-flow-grid-val">—</span></div>
                        </div>
                        <div class="info-row"><span class="info-label">Batterie-Leistung</span><span class="info-value"><span id="energy-battery">${formatBatterieLeistung(energy.battery_power)}</span> W</span></div>
                        <div class="info-row"><span class="info-label">Energiequelle</span><span class="info-value" id="energy-source">${escapeHtml(energy.energy_source || mode.source_current || NO_DATA)}</span></div>
                        <div class="info-row"><span class="info-label">Einspeisung</span><span class="info-value"><span id="energy-feedin">${energy.feed_in ?? 0}</span> W</span></div>
                        <div class="info-row"><span class="info-label" title="Tatsächliche Erzeugung der Strings (Gleichstromseite)">PV-Erzeugung</span><span class="info-value"><span id="energy-pv">${energy.pv_generation_w ?? NO_DATA}</span> W</span></div>
                        <div class="info-row"><span class="info-label" title="Alter der Solax-Livedaten. Der Wechselrichter aktualisiert nur etwa alle 5 Minuten (API-Rate-Limit) - Regelentscheidungen nutzen daher bis zu ~5 min alte Werte. Der Stale-Schutz greift erst bei 15 min.">Datenalter (Solar)</span><span class="info-value" id="energy-age">${NO_DATA}</span></div>
                        <div class="info-row"><span class="info-label" title="Was das Haus aktuell aufnimmt">Hausverbrauch</span><span class="info-value"><span id="energy-haus">${energy.hausverbrauch_w ?? NO_DATA}</span> W</span></div>
                        <div class="info-row"><span class="info-label" title="Wechselrichter-Ausgang = Haus + Netz. Nachts rund 250 W, obwohl die Sonne nichts liefert - nicht mit der PV-Erzeugung verwechseln.">Wechselrichter-Ausgang (AC)</span><span class="info-value"><span id="energy-ac">${energy.ac_power ?? NO_DATA}</span> W</span></div>
                        <div class="info-row u-stale-row" id="energy-stale-row" hidden><span class="info-label">⚠ Solar-Daten</span><span class="info-value">veraltet -> PV-Regeln pausiert</span></div>
                        <div class="info-row"><span class="info-label">Prognose Heute</span><span class="info-value" id="energy-forecast-today">${energy.forecast_today != null ? Math.round(energy.forecast_today) + ' Wh' : NO_DATA}</span></div>
                        <div class="info-row"><span class="info-label">Prognose Morgen</span><span class="info-value" id="energy-forecast-tomorrow">${energy.forecast_tomorrow != null ? Math.round(energy.forecast_tomorrow) + ' Wh' : NO_DATA}</span></div>
                        <div class="info-row"><span class="info-label">Prognose Uebermorgen</span><span class="info-value" id="energy-forecast-day2">${energy.forecast_day2 != null ? Math.round(energy.forecast_day2) + ' Wh' : NO_DATA}</span></div>
                    </div>
                </div>

                <div class="grid">
                    <!-- Aktive Regel (Pareto) -->
                    <div class="card">
                        <div class="card-header">
                            <div class="card-icon purple">🎯</div>
                            <div class="card-title">Aktive Regel</div>
                        </div>
                        <div class="temp-display">
                            <span class="temp-value u-rule-name-large" id="rule-name">${escapeHtml(mode.active_rule || 'Keine')}</span>
                        </div>
                        <div class="info-row"><span class="info-label">Gewünschte Regel</span><span class="info-value" id="rule-requested">${escapeHtml(mode.requested_rule || '—')}</span></div>
                        <div class="info-row"><span class="info-label">Quelle beim Start</span><span class="info-value" id="rule-source">${escapeHtml(mode.source_at_start || mode.effective_source || '—')}</span></div>
                        <div class="info-row"><span class="info-label">Aktuell verfügbare Quelle</span><span class="info-value" id="rule-source-current">${escapeHtml(mode.source_current || mode.effective_source || '—')}</span></div>
                        <div class="info-row"><span class="info-label">Fuehler</span><span class="info-value" id="rule-sensor">${escapeHtml(mode.active_rule_sensor || '')}</span></div>
                        <div class="info-row"><span class="info-label">Entscheidung</span><span class="info-value" id="rule-decision"></span></div>
                        <div class="info-row"><span class="info-label">Einschaltpunkt</span><span class="info-value"><span id="setpoint-ein">${setpoints?.einschaltpunkt ?? NO_DATA}</span> °C</span></div>
                        <div class="info-row"><span class="info-label">Ausschaltpunkt</span><span class="info-value"><span id="setpoint-aus">${setpoints?.ausschaltpunkt ?? NO_DATA}</span> °C</span></div>
                        <div class="info-row"><span class="info-label">Sicherheit</span><span class="info-value"><span id="setpoint-sicherheit">${setpoints?.sicherheits_temp ?? NO_DATA}</span> °C</span></div>
                        <div class="info-row"><span class="info-label">Min. Verdampfer</span><span class="info-value"><span id="setpoint-verdampfer">${setpoints?.verdampfertemperatur ?? NO_DATA}</span> °C</span></div>
                    </div>

                                        <!-- Prioritaets-Regeln -->
                    <div class="card">
                        <div class="card-header">
                            <div class="card-icon yellow">🏆</div>
                            <div class="card-title">Prioritaeten</div>
                            <span class="u-rules-hint">Klick = Details</span>
                        </div>
                        <div class="info-row u-rules-summary" id="rules-summary"></div>
<div id="rules-list">${regelnHtml}</div>
                    </div>

                    <!-- Betriebsmodi -->
                    <div class="card">
                        <div class="card-header">
                            <div class="card-icon blue">🎛️</div>
                            <div class="card-title">Betriebsmodi</div>
                        </div>
                        <div class="info-row"><span class="info-label">Modus</span><span class="info-value" id="mode-current">${escapeHtml(mode.current || 'Normal')}</span></div>
                        <div class="toggle-switch" data-action="toggle-mode" data-mode="bademodus" data-active="${mode.bath_active ? 'true' : 'false'}" role="switch" tabindex="0" aria-checked="${mode.bath_active ? 'true' : 'false'}" aria-label="Bademodus umschalten">
                            <span class="toggle-label">Bademodus</span>
                            <div class="switch ${mode.bath_active ? 'active' : ''}" id="switch-bath"></div>
                        </div>
                        <div class="toggle-switch" data-action="toggle-mode" data-mode="urlaubsmodus" data-active="${mode.holiday_active ? 'true' : 'false'}" role="switch" tabindex="0" aria-checked="${mode.holiday_active ? 'true' : 'false'}" aria-label="Urlaubsmodus umschalten">
                            <span class="toggle-label">Urlaubsmodus</span>
                            <div class="switch ${mode.holiday_active ? 'active' : ''}" id="switch-holiday"></div>
                        </div>
                        <div class="toggle-switch">
                            <span class="toggle-label">Solar Ueberschuss</span>
                            <div class="switch ${mode.solar_active ? 'active' : ''}" id="switch-solar"></div>
                        </div>
                        <div class="toggle-switch">
                            <span class="toggle-label">Nachtsperre</span>
                            <div class="switch ${mode.nightsperre_active ? 'active' : ''}" id="switch-night"></div>
                        </div>
                        <div class="toggle-switch">
                            <span class="toggle-label">Sommer-Modus</span>
                            <div class="switch ${mode.sommer_modus_aktiv ? 'active' : ''}" id="switch-sommer"></div>
                        <div class="info-row u-secondary-08" id="sommer-info">${mode.sommer_modus_aktiv ? 'Temp-Offset: ' + mode.sommer_modus_offset_c + '°C (' + mode.sommer_modus_tage_ueber + '/' + mode.sommer_modus_benoetigte + ' Tage) | PV-Überschuss erst ab ' + (mode.pv_ueberschuss_schwelle_w ?? '?') + ' W' : 'Inaktiv (PV-Überschuss ab ' + (mode.pv_ueberschuss_schwelle_w ?? '?') + ' W)'}</div>
                        </div>
                        <!-- Legionellenprophylaxe-Planung (aus state.legionellen_planned_*) -->
                        <div class="info-row"><span class="info-label">🦠 Legionellen</span><span class="info-value" id="legionellen-info">${(statusData.legionellen && statusData.legionellen.aktiv) ? '🔄 aktiv (Ziel ' + (statusData.legionellen.target_temp_c ?? '60') + '°C)' : (statusData.legionellen && statusData.legionellen.planned_day ? '⏰ geplant: ' + escapeHtml(statusData.legionellen.planned_day) + ' ' + escapeHtml(statusData.legionellen.planned_time || '') : (statusData.legionellen && statusData.legionellen.last_done ? '✓ KW ' + escapeHtml(statusData.legionellen.last_done.split('-')[1] || '') : '— keine Planung'))}</span></div>
                        <div class="info-row u-secondary-075" id="legionellen-detail">${(statusData.legionellen && statusData.legionellen.aktiv) ? '' : (statusData.legionellen && statusData.legionellen.planned_reason ? ('Start am besten Forecast-Tag · ' + escapeHtml(statusData.legionellen.planned_reason)) : '')}</div>
                        <!-- Wochenendprognose (BUGFIX 21.10.2026): die Tagesprognose der kommenden
                             Tage. Sie entscheidet, welcher der drei Tage Freitag/Samstag/Sonntag
                             fuer die Legionellenprophylaxe gewaehlt wird - nach UEBERSCHUSS
                             (Prognose minus Hausverbrauch), nicht nach roher Prognose. -->
                        <div class="info-row" title="Tagesprognose der kommenden Tage. Die Legionellenplanung waehlt daraus den Tag mit dem groessten Ueberschuss (Prognose minus Hausverbrauch)."><span class="info-label">Wochenendprognose</span><span class="info-value" id="energy-forecast-wochenende">${(() => { const t = energy.forecast_tage_wh_m2 || {}; const namen = ['So','Mo','Di','Mi','Do','Fr','Sa']; const teile = Object.entries(t).map(([d,w]) => { const dt = new Date(d + 'T12:00:00'); const nm = namen[dt.getDay()]; return nm + ' ' + Math.round(w); }).filter(x => /^(Fr|Sa|So) /.test(x)); return teile.length ? teile.join(' / ') + ' Wh' : NO_DATA; })()}</span></div>
                    </div>

                    <!-- Letzte Entscheidungen -->
                    <div class="card">
                        <div class="card-header">
                            <div class="card-icon yellow">📜</div>
                            <div class="card-title">Letzte Entscheidungen</div>
                        </div>
                        <div id="entscheidungen-liste" class="u-scroll-list">
                            <div class="u-color-secondary">Noch keine Eintraege</div>
                        </div>
                    </div>

                    <!-- Energiebilanz -->
                    <div class="card">
                        <div class="card-header">
                            <div class="card-icon green">🌱</div>
                            <div class="card-title">Ernte (Energiebilanz)</div>
                        </div>
                        <div class="temp-display">
                            <span class="temp-value" id="kpi-heute-kwh">0.0</span>
                            <span class="temp-unit">kWh</span>
                        </div>
                        <div class="temp-label">WP-Energie heute</div>
                        <div class="info-row"><span class="info-label">Anteil PV/Batterie</span><span class="info-value" id="kpi-heute-pv">—</span></div>
                        <div class="info-row"><span class="info-label">Netzanteil heute</span><span class="info-value" id="kpi-heute-netz">0.00 kWh</span></div>
                        <div class="info-row"><span class="info-label">Netzkosten heute</span><span class="info-value" id="kpi-heute-kosten">0.00 EUR</span></div>
                        <div class="info-row"><span class="info-label">Laufzeit heute</span><span class="info-value" id="kpi-heute-laufzeit">0 min</span></div>
                        <div class="info-row"><span class="info-label">7 Tage: PV/Batterie-Anteil</span><span class="info-value" id="kpi-woche-pv">—</span></div>
                        <div class="info-row"><span class="info-label">7 Tage: Netzkosten</span><span class="info-value" id="kpi-woche-kosten">0.00 EUR</span></div>
                        <div class="info-row"><span class="info-label">Quellen heute</span><span class="info-value" id="kpi-heute-quellen">—</span></div>
                        <div class="info-row"><span class="info-label">Ohne PV-Nachweis</span><span class="info-value" id="kpi-heute-unklar">—</span></div>
                    </div>

                    <!-- Selbstlernen -->
                    <div class="card">
                        <div class="card-header">
                            <div class="card-icon blue">🧠</div>
                            <div class="card-title">Selbstlernen</div>
                        </div>
                        <div class="info-row"><span class="info-label">Gelernte Zapf-Zeit (Abend)</span><span class="info-value" id="learn-target">—</span></div>
                        <div class="info-row"><span class="info-label">Gelernte Zapf-Zeit (Mittag)</span><span class="info-value" id="learn-mittag-target">—</span></div>
                        <div class="info-row"><span class="info-label">Abend-Fenster (gelernt)</span><span class="info-value" id="learn-fenster">—</span></div>
                        <div class="info-row"><span class="info-label">Heizrate Winter</span><span class="info-value" id="learn-rate-winter">—</span></div>
                        <div class="info-row"><span class="info-label">Heizrate Fruehling</span><span class="info-value" id="learn-rate-fruehling">—</span></div>
                        <div class="info-row"><span class="info-label">Heizrate Sommer</span><span class="info-value" id="learn-rate-summer">N/A</span></div>
                        <div class="info-row"><span class="info-label">Heizrate Herbst</span><span class="info-value" id="learn-rate-herbst">—</span></div>
                        <div class="info-row"><span class="info-label">Lern-Basis</span><span class="info-value" id="learn-counts">-</span></div>
                        <div class="info-row u-secondary-075">CalcStart richtet die Vorheizung an der gelernten Zapf-Zeit aus; MinTemp-Fenster folgen dem gelernten Abend-Fenster.</div>
                        <div class="info-row"><span class="info-label">Komfort-Verletzungen (7T)</span><span class="info-value" id="learn-komfort">—</span></div>
                        <div class="info-row"><span class="info-label">Morgen-Zapf-Zeit (gelernt)</span><span class="info-value" id="learn-morgen">—</span></div>
                        <div class="info-row"><span class="info-label">Forecast-Kalibrierung</span><span class="info-value" id="learn-fc-ratio">—</span></div>
                        <div class="info-row"><span class="info-label">WW-Quellen (Laufzeit)</span><span class="info-value u-text-075" id="learn-quellen">—</span></div>
                        <div class="info-row"><span class="info-label">Zu fr&uuml;h geheizt (14T)</span><span class="info-value" id="learn-zufrueh">—</span></div>
                                                <div class="info-row"><span class="info-label">Letzte Zapfung</span><span class="info-value u-text-075" id="learn-letzte-zapfung">—</span></div>
                                                <div class="info-row"><span class="info-label">Zapfungs-Vorhaltung</span><span class="info-value u-text-075" id="learn-zapf-vorhaltung">&mdash;</span></div>
                        <div class="info-row"><span class="info-label">Start-Korrektur (gelernt)</span><span class="info-value u-text-075" id="learn-startkorrektur">&mdash;</span></div>
                        <div class="info-row"><span class="info-label">Lern-Diagnose</span><span class="info-value u-text-075" id="learn-drift">&mdash;</span></div>
                                                <div class="info-row u-secondary-075" id="learn-zapf-hinweis"></div>
<!-- BUGFIX (22.10.2026): Der LERNSTAND - wie viele Rohdaten vorliegen
                             und wie weit das Gelernte fortgeschritten ist. Ohne das ist
                             nicht erkennbar, ob die Steuerung wirklich lernt oder
                             auf Defaults faehrt. -->
<div class="u-lernstand-box">
<div class="info-row"><span class="info-label">Lernstand</span><span class="info-value u-text-075" id="learn-stand">&mdash;</span></div>
<div class="info-row"><span class="info-label">Stundenprofil</span><span class="info-value u-text-075" id="learn-stand-stunden">&mdash;</span></div>
<div class="info-row"><span class="info-label">Tagesbilanz (Wochentage)</span><span class="info-value u-text-075" id="learn-stand-bilanz">&mdash;</span></div>
<div class="info-row"><span class="info-label">Prognose-Korrektur</span><span class="info-value u-text-075" id="learn-stand-korrektur">&mdash;</span></div>
<div class="info-row" id="learn-stand-hinweis-row" hidden>
<span class="info-label u-secondary-075">Hinweis</span>
<span class="info-value u-secondary-075" id="learn-stand-hinweis"></span>
</div>
</div>
                                            </div>

                    <!-- PV-Ueberschuss-Profil (gelernt) -->
                    <div class="card">
                        <div class="card-header">
                            <div class="card-icon green">&#128202;</div>
                            <div class="card-title">&Uuml;berschuss-Profil (gelernt)</div>
                        </div>
                        <div id="surplus-bars" class="u-my6"></div>
                        <!-- BUGFIX (21.10.2026): Tages-Haushaltsbilanz je
                             Wochentag. Das Profil oben (stuendliche
                             Netzeinspeisung) unterscheidet KEINE Wochentage
                             und ist kein Tagesprofil - die Legionellenwahl
                             stuetzt sich deshalb auf diese Bilanz. -->
                        <div id="haushalt-wochentage" class="u-box-08"></div>
                        <!-- BUGFIX (21.10.2026): Die gelernten Korrekturfaktoren
                             je Stunde machen sichtbar, OB und WIE stark die
                             Wetterprognose von der Realitaet abweicht. -->
                        <div id="prognose-korrektur" class="u-box-08"></div>
                        <div class="info-row u-secondary-075">HAUSVERBRAUCH je Stunde (gelernt, bei ausgeschalteter WP). BUGFIX 21.10.2026: Das Profil misst jetzt den Hausverbrauch, nicht die Netzeinspeisung - die ist nachts 0 und beschreibt den PV-&Uuml;berschuss, nicht den Haushalt. Rote Balken sind Verbrauchsspitzen (&gt;800 W, z.&nbsp;B. Kochen) - sie verfr&uuml;hen den CalcStart-Sp&auml;test-Start.</div>
                    </div>

                    <!-- Boiler-Fuellstand (Punkt A) -->
                    <div class="card">
                        <div class="card-header">
                            <div class="card-icon orange">🛁</div>
                            <div class="card-title">Boiler-Vorrat</div>
                        </div>
                        <div class="temp-display">
                            <span class="temp-value" id="boiler-liter">0</span>
                            <span class="temp-unit">L</span>
                        </div>
                        <div class="temp-label">Warmwasser &gt; 40&deg;C</div>
                        <div class="info-row"><span class="info-label">Fuellstand</span><span class="info-value" id="boiler-anteil">—</span></div>
                        <div class="progress-bar u-progress">
                            <div id="boiler-bar" class="u-boiler-bar"></div>
                        </div>
                    </div>

                    <!-- Taktschutz + Komfort (Punkte B/D) -->
                    <div class="card">
                        <div class="card-header">
                            <div class="card-icon purple">🛡️</div>
                            <div class="card-title">Taktschutz</div>
                        </div>
                        <div class="info-row"><span class="info-label">Wechsel / Stunde</span><span class="info-value" id="takt-wechsel">0</span></div>
                        <div class="info-row"><span class="info-label">Grenzwert</span><span class="info-value" id="takt-grenze">8</span></div>
                        <div class="info-row"><span class="info-label">Status</span><span class="info-value" id="takt-status">OK</span></div>
                    </div>

                    <!-- PV-Profil (Punkt E) -->
                    <div class="card">
                        <div class="card-header">
                            <div class="card-icon green">☀️</div>
                            <div class="card-title">PV-Profil (gelernt vs Forecast)</div>
                        </div>
                        <div class="info-row"><span class="info-label">Peak-Leistung (&empty;)</span><span class="info-value" id="pv-peak">—</span></div>
                        <div class="info-row"><span class="info-label">Mittags-Erwartung</span><span class="info-value" id="pv-mittag">—</span></div>
                        <div class="info-row"><span class="info-label">Abend-Erwartung (17h)</span><span class="info-value" id="pv-abend">—</span></div>
                        <div class="info-row" id="forecast-info-row" hidden>
                            <span class="info-label">Forecast (stundenscharf)</span>
                            <span class="info-value" id="pv-forecast">—</span>
                        </div>
                        <canvas id="pv-profil-chart" height="90" class="u-canvas-mt"></canvas>
                        <div class="info-row u-legend-row">
                            <span class="info-label">Legende</span>
                            <span class="info-value">
                                <span class="u-swatch u-swatch-orange"></span>gelernt 
                                <span class="u-swatch u-swatch-cyan"></span>Forecast
                            </span>
                        </div>
                    </div>

                    <!-- Forecast-Kalibrierung -->
                    <div class="card">
                        <div class="card-header">
                            <div class="card-icon green">📊</div>
                            <div class="card-title">Forecast-Kalibrierung</div>
                        </div>
                        <div class="info-row">
                            <span class="info-label">Kalibrierungsfaktor</span>
                            <span class="info-value" id="calib-factor">—</span>
                        </div>
                        <div class="info-row">
                            <span class="info-label">Samples</span>
                            <span class="info-value" id="calib-samples">—</span>
                        </div>
                        <div class="info-row" id="calib-status-row" hidden>
                            <span class="info-label">Status</span>
                            <span class="info-value" id="calib-status">—</span>
                        </div>
                        <div class="info-row" id="calib-deviation-row" hidden>
                            <span class="info-label">Abweichung (heute)</span>
                            <span class="info-value" id="calib-deviation">—</span>
                        </div>
                    </div>

                    <!-- Analyse-Qualität -->
                    <div class="card" id="analysis-quality-card">
                        <div class="card-header">
                            <div class="card-icon green">🧪</div>
                            <div class="card-title">Analyse-Qualität</div>
                        </div>
                        <div class="info-row"><span class="info-label">Status</span><span class="info-value" id="analysis-quality-status">Noch kein Bericht</span></div>
                        <div class="info-row"><span class="info-label">Erstellt</span><span class="info-value" id="analysis-quality-generated">—</span></div>
                        <div class="info-row"><span class="info-label">Umfang</span><span class="info-value" id="analysis-quality-summary">—</span></div>
                        <div class="info-row"><span class="info-label">Szenarien</span><span class="info-value" id="analysis-quality-scenarios">—</span></div>
                        <div class="info-row"><span class="info-label">Revision</span><span class="info-value" id="analysis-quality-revision">—</span></div>
                    </div>

                    <!-- System Info -->
                    <div class="card">
                        <div class="card-header">
                            <div class="card-icon blue">ℹ️</div>
                            <div class="card-title">System</div>
                        </div>
                        <div class="info-row" id="system-update-row"><span class="info-label">Letztes Update</span><span class="info-value" id="system-update">${system.last_update || NO_DATA}</span></div>
                        <div class="info-row"><span class="info-label">Sonnenaufgang</span><span class="info-value" id="system-sunrise">${energy.sunrise || NO_DATA}</span></div>
                        <div class="info-row"><span class="info-label">Sonnenuntergang</span><span class="info-value" id="system-sunset">${energy.sunset || NO_DATA}</span></div>
                        <div class="info-row"><span class="info-label">WP Leistung</span><span class="info-value" id="system-wp-leistung">${priority?.wp_leistung || 0} W</span></div>
                        <div class="info-row"><span class="info-label">Nachtsperre</span><span class="info-value" id="system-nachtsperre">${nachtsperreTxt}</span></div>
                    </div>
                </div>
            `);
            // Chart wird jetzt in loadHistory() erstellt, sobald CSV-Daten da sind.
            // #4: Die lokale Chart-Bibliothek kann auf dem Pi langsam laden. Statt
            // nur EINMAL nach 5 s zu versuchen (danach blieb der Chart bei
            // langsamer Lib dauerhaft leer), bis zu 3x im 2-s-Takt nachfassen.
            (() => {
                let versuche = 0;
                const _versucheChart = () => {
                    if (chart) return;
                    versuche += 1;
                    try { createChart(); } catch (_ignoriert) { /* Fehlerleiste */ }
                    if (!chart && versuche < 3) setTimeout(_versucheChart, 2000);
                };
                setTimeout(_versucheChart, 5000);
            })();
        }

                // Aktualisiert den Zustand eines Modus-Schalters (Bademodus/Urlaubsmodus)
        // am DOM. Der Klick-/Tastatur-Handler liest `data-active`, und
        // updateValues() setzte bisher nur die CSS-Klasse des inneren Switch.
        // Befund 17.12.2026: Nach dem Aktivieren blieb data-active="false" -
        // ein erneuter Klick sendete deshalb wieder active=true, der
        // Bademodus liess sich in der WebApp nicht mehr deaktivieren.
        function setzeSchalterZustand(modus, aktiv) {
            const el = document.querySelector(
                '[data-action="toggle-mode"][data-mode="' + modus + '"]');
            if (!el) return false;
            const wert = aktiv ? 'true' : 'false';
            el.setAttribute('data-active', wert);
            el.setAttribute('aria-checked', wert);
            return true;
        }

        async function toggleMode(modeName, currentState) {
            const neu = !currentState;
            // Sofort das Ziel am Schalter hinterlegen: der Statusabruf nach
            // dem Befehl setzt den echten Stand; ein schneller zweiter Klick
            // darf nicht denselben Wert noch einmal senden.
            setzeSchalterZustand(modeName, neu);
            const ok = await sendControl('set_mode', { mode: modeName, active: neu });
            if (ok !== true) {
                // Fehlgeschlagen: Anzeige auf den bekannten Stand zurueck.
                setzeSchalterZustand(modeName, currentState);
            }
        }

        function toggleRuleDetail(ruleId) {
            const el = document.getElementById('rule-decision-' + ruleId);
            if (el) {
                el.classList.toggle('visible');
            }
        }

                // ===== Zoom / Horizontal / Fullscreen Funktionen =====
        function resetChartZoom() {
            // Nur aufrufen, wenn das Zoom-Plugin den Chart wirklich erweitert
            // hat - sonst wirft chart.resetZoom() einen TypeError in die
            // Fehlerleiste (Review 14.12.2026).
            if (chart && typeof chart.resetZoom === 'function') {
                chart.resetZoom();
            }
        }

        function toggleHorizontal() {
            const wrapper = document.getElementById('chart-wrapper');
            const btn = document.getElementById('btn-horizontal');
            // Null-Guards (wie setClass): fehlt das Element (alte gecachte
            // Huelle / umgebautes DOM), waere .classList ein TypeError, der
            // ueber die Fehlerleiste sichtbar wird - hier bewusst stumm bleiben.
            if (!wrapper) return;
            wrapper.classList.toggle('horizontal-mode');
            if (btn) btn.classList.toggle('active');
            if (chart) chart.resize();
        }

        function toggleFullscreen() {
            const wrapper = document.getElementById('chart-wrapper');
            const btn = document.getElementById('btn-fullscreen');
            if (!wrapper) return;
            wrapper.classList.toggle('fullscreen');
            if (btn) btn.classList.toggle('active');
            if (chart) chart.resize();
            if (wrapper.classList.contains('fullscreen')) {
                document.addEventListener('keydown', _fsEscapeHandler);
            } else {
                document.removeEventListener('keydown', _fsEscapeHandler);
            }
        }

        function _fsEscapeHandler(e) {
            if (e.key === 'Escape') {
                const wrapper = document.getElementById('chart-wrapper');
                if (wrapper && wrapper.classList.contains('fullscreen')) {
                    wrapper.classList.remove('fullscreen');
                    const btn = document.getElementById('btn-fullscreen');
                    if (btn) btn.classList.remove('active');
                    if (chart) chart.resize();
                    document.removeEventListener('keydown', _fsEscapeHandler);
                }
            }
        }

        // Zentrale Klick-Delegation statt Inline-onclick-Handler.
        // Inline-Handler (onclick="...") blockieren eine strikte
        // Content-Security-Policy ohne 'unsafe-inline' und koppeln die
        // Render-Templates an globale Funktionsnamen. Stattdessen traegt
        // jedes klickbare Element data-action (+ Parameter als data-*),
        // und EIN Listener am document verteilt die Klicks. Das funktioniert
        // auch fuer dynamisch per innerHTML gerenderte Karten (Regelliste,
        // Voll-Render), ohne an jedem Element neu binden zu muessen.
        document.addEventListener('click', function (ev) {
            const ziel = ev.target && ev.target.closest ? ev.target.closest('[data-action]') : null;
            if (!ziel) return;
            const action = ziel.getAttribute('data-action');
            if (action === 'reload') {
                location.reload();
            } else if (action === 'toggle-rule') {
                toggleRuleDetail(ziel.getAttribute('data-rule-idx'));
            } else if (action === 'reset-zoom') {
                resetChartZoom();
            } else if (action === 'toggle-horizontal') {
                toggleHorizontal();
            } else if (action === 'toggle-fullscreen') {
                toggleFullscreen();
            } else if (action === 'load-history') {
                const stunden = Number(ziel.getAttribute('data-hours'));
                if (Number.isFinite(stunden) && stunden > 0) loadHistory(stunden);
            } else if (action === 'toggle-mode') {
                const modus = ziel.getAttribute('data-mode');
                const aktiv = ziel.getAttribute('data-active') === 'true';
                if (modus) toggleMode(modus, aktiv);
            }
        });

        // Tastatur-Bedienung der umschaltbaren Elemente (role="switch"):
        // Enter/Leertaste loest denselben toggle-mode aus wie ein Klick.
        // Ohne tabindex/role waeren die Schalter fuer Tastatur und
        // Screenreader unsichtbar (reine <div> mit Klick-Handler).
        document.addEventListener('keydown', function (ev) {
            if (ev.key !== 'Enter' && ev.key !== ' ') return;
            const ziel = ev.target && ev.target.closest ? ev.target.closest('[data-action="toggle-mode"]') : null;
            if (!ziel) return;
            ev.preventDefault();
            const modus = ziel.getAttribute('data-mode');
            const aktiv = ziel.getAttribute('data-active') === 'true';
            if (modus) toggleMode(modus, aktiv);
        });

        // Schrift nicht-blockierend laden: Das Stylesheet startet mit
        // media="print" (laedt im Hintergrund) und wird hier auf "all"
        // geschaltet - ohne Inline-onload (CSP-freundlich). Fehlt das
        // Element (alte Huelle), bleibt es beim System-Fallback.
        (function () {
            const fontLink = document.getElementById('font-inter');
            if (!fontLink) return;
            if (fontLink.sheet) {
                fontLink.media = 'all';
                return;
            }
            fontLink.addEventListener('load', function () { fontLink.media = 'all'; });
        })();

        // Eigene Poll-Schleifen fuer Health/Analyse/Fehler (1.10.61):
        // Bisher wurden fetchHealth/fetchAnalysis/fetchErrors NUR nach
        // erfolgreichem fetchStatus im selben Aufruf gestartet. Haengt
        // /status (z. B. SD-Stall um 10:03 am 14.12.2026), timeouteten
        // dadurch alle drei anderen Abrufe gleich mit - obwohl ihre
        // Routen Sekunden auparavant noch schnell antworteten. Jetzt
        // laufen sie auf eigenen Timern; fetchStatus ruft sie weiter
        // opportun (sofort nach Erfolg), aber sie haengen nicht mehr
        // an dessen Erfolg.
        // Backlog-Punkt 3 gilt auch fuer die eigenen Timer (1.10.61): nach > 1 h
        // verstecktem Tab beenden sich Health-/Fehler-/Analyse-Polling genauso
        // wie das Status-Polling. Vorher weckten sie den Browser alle 30 s /
        // 60 s / 5 min weiter auf, ohne einen Request zu machen (Review
        // 14.12.2026). Gestartet werden sie beim Sichtbarwerden bzw. online
        // erneut (visibilitychange, online-Handler).
        function pollingImHintergrundBeendet() {
            return document.hidden && hiddenSince !== null
                && (Date.now() - hiddenSince) >= HIDDEN_STOP_AFTER_MS;
        }

        function startHealthPolling(delay = HEALTH_INTERVAL_MS) {
            window.clearTimeout(healthPollTimer);
            if (pollingImHintergrundBeendet()) { healthPollTimer = null; return; }
            healthPollTimer = window.setTimeout(async () => {
                if (!document.hidden && navigator.onLine) {
                    try { await fetchHealth(true); } catch (e) { /* gemeldet */ }
                }
                startHealthPolling();
            }, delay);
        }

        function startErrorPolling(delay = ERROR_INTERVAL_MS) {
            window.clearTimeout(errorPollTimer);
            if (pollingImHintergrundBeendet()) { errorPollTimer = null; return; }
            errorPollTimer = window.setTimeout(async () => {
                if (!document.hidden && navigator.onLine) {
                    try { await fetchErrors(true); } catch (e) { /* gemeldet */ }
                }
                startErrorPolling();
            }, delay);
        }

        function startAnalysisPolling(delay = ANALYSIS_INTERVAL_MS) {
            window.clearTimeout(analysisPollTimer);
            if (pollingImHintergrundBeendet()) { analysisPollTimer = null; return; }
            // Gleiches Muster wie startStatusPolling: ohne finally kann ein
            // Fehler in fetchAnalysis die Schleife beenden - die Analysekarte
            // bliebe dann bei ihrem letzten Stand stehen.
            analysisPollTimer = window.setTimeout(async () => {
                if (document.hidden || !navigator.onLine) {
                    startAnalysisPolling();
                    return;
                }
                try {
                    await fetchAnalysis(true);
                } catch (err) {
                    console.error('Analyseabruf abgebrochen, Schleife laeuft weiter:', err);
                } finally {
                    startAnalysisPolling();
                }
            }, delay);
        }

        function startStatusPolling(delay = STATUS_INTERVAL_MS) {
            window.clearTimeout(statusPollTimer);
            if (document.hidden || !navigator.onLine) {
                showOfflineState(navigator.onLine);
                // WICHTIG: hier NEU PLANEN und nicht einfach returnen.
                // navigator.onLine ist false, sobald das Geraet kein Internet
                // hat - die WebApp laeuft aber ueber Tailscale/Cloudflare
                // oder das lokale WLAN sehr wohl erreichbar. Ohne Neuplanung
                // stirbt die Schleife hier endgueltig: die Anzeige bleibt beim
                // letzten Stand stehen und aktualisiert sich nie wieder.
                // (startAnalysisPolling verhielt sich schon richtig.)
                // Im Hintergrund/Offline reicht der lange Takt: es wird kein
                // Request gemacht, nur seltener nachgesehen.
                // Backlog-Punkt 3: Nach > 1 h versteckt die Schleife ganz
                // aussetzen (keine weiteren Timer-Wakeups). `visibilitychange`
                // startet sie beim Sichtbarwerden sofort neu.
                if (document.hidden && hiddenSince === null) {
                    hiddenSince = Date.now();
                }
                if (document.hidden && hiddenSince !== null
                    && (Date.now() - hiddenSince) >= HIDDEN_STOP_AFTER_MS) {
                    statusPollTimer = null;
                    return;
                }
                statusPollTimer = window.setTimeout(
                    () => startStatusPolling(), HIDDEN_POLL_INTERVAL_MS);
                return;
            }
            // try/finally ist hier Pflicht, nicht Kosmetik. Ein Fehler in
            // fetchStatus - etwa ein fehlendes DOM-Element, an dem dessen
            // eigener catch-Block dann ebenfalls scheitert - wuerde sonst
            // startStatusPolling nie erreichen. Die Schleife stirbt, die
            // Anzeige bleibt bei ihrem letzten guten Stand stehen und
            // meldet weiter "verbunden". Beobachtet: WebApp zeigte
            // Verbindung, aber keine weiteren Werte mehr.
            statusPollTimer = window.setTimeout(async () => {
                try {
                    await fetchStatus();
                } catch (err) {
                    console.error('Statusabruf abgebrochen, Schleife laeuft weiter:', err);
                } finally {
                    startStatusPolling();
                }
            }, delay);
        }

        // Auto-refresh with visibility/offline awareness (after DOM ready)
        document.addEventListener('DOMContentLoaded', () => {
            // Initial load mit Fehlerbehandlung
            fetchStatus().catch(error => {
                console.error('Initial fetch failed:', error);
                const fehlerText = 'Initial load failed: ' + (error.message || 'Unbekannter Fehler');
                // Ins Steuerungs-Log (1.10.29): Der Startabruf ist der
                // einzige, den der Nutzer als "App laedt nicht" erlebt.
                meldeAnServer(fehlerText, 'status');
                // Zeige Fehler auf der Seite an
                const errorPanel = document.getElementById('error-panel');
                const errorMsg = document.getElementById('error-message');
                if (errorPanel && errorMsg) {
                    errorMsg.textContent = fehlerText;
                    errorPanel.hidden = false;
                }
            }).then(() => {
                // Nach dem ersten Fetch Historie, Analyse und Fehler laden
                loadHistory(currentHistoryHours);
                fetchAnalysis(true);
                fetchErrors(true);
            });

            startStatusPolling();
            startAnalysisPolling();
            startHealthPolling();
            startErrorPolling();

            // Fehlerhistorie: Karten-Button oeffnet/schliesst die Liste.
            const btnHisto = document.getElementById('btn-error-history');
            if (btnHisto) btnHisto.addEventListener('click', () => toggleErrorHistory());
            const btnHistoClose = document.getElementById('btn-error-history-close');
            if (btnHistoClose) btnHistoClose.addEventListener('click', () => toggleErrorHistory(false));
            const btnHistoRefresh = document.getElementById('btn-error-history-refresh');
            if (btnHistoRefresh) {
                btnHistoRefresh.addEventListener('click', () => fetchErrors(true).then(renderErrorHistory));
            }
            const selLimit = document.getElementById('error-history-limit');
            if (selLimit) selLimit.addEventListener('change', () => fetchErrors(true).then(renderErrorHistory));
        });

        document.addEventListener('visibilitychange', () => {
            if (document.hidden) {
                // W1 (24.10.2026): Beim Verstecken sofort auf den langen
                // Hintergrund-Takt umplanen - sonst laeuft der 5-s-Timer
                // noch bis zu einmal weiter, bevor er auf 30 s umstellt.
                // Backlog-Punkt 3: Zeitpunkt merken, ab dem der Poll nach
                // > 1 h Inaktivitaet ausgesetzt wird.
                hiddenSince = Date.now();
                startStatusPolling();
                startAnalysisPolling();
                return;
            }
            // Tab wieder sichtbar: Inaktivitaets-Timer zuruecksetzen und die
            // Schleife sofort neu starten (auch nach > 1 h Inaktivitaet).
            hiddenSince = null;
            if (navigator.onLine) {
                fetchStatus();
                startStatusPolling();
                startAnalysisPolling();
                // Nach > 1 h Hintergrund waren auch diese Timer beendet
                // (pollingImHintergrundBeendet) - hier wieder anlaufen lassen.
                startHealthPolling();
                startErrorPolling();
                fetchErrors();
            }
        });
        window.addEventListener('online', () => {
            fetchStatus();
            startStatusPolling();
            startAnalysisPolling();
            startHealthPolling();
            startErrorPolling();
            fetchErrors(true);
        });
        window.addEventListener('offline', () => {
            showOfflineState(false);
            // Sofort auf den langen Takt umplanen (kein Request solange offline).
            startStatusPolling();
        });

        // Register service worker for PWA
        if ('serviceWorker' in navigator) {
            navigator.serviceWorker.register('service-worker.js')
                .catch(err => {
                    console.error('Service Worker registration failed:', err);
                    // Ins Steuerungs-Log (1.10.29): Ohne Service Worker fehlt
                    // die Offline-Huelle - die App bleibt offline leer, ohne
                    // dass im Betriebslog ein Grund steht.
                    meldeAnServer('Service-Worker-Registrierung: '
                        + (err && err.message ? err.message : String(err)), 'sw');
                });
        }
