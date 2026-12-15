// Laufzeit-Smoke-Test fuer die WebApp (app.js).
//
// WARUM: Die bisherigen WebApp-Tests pruefen NUR Quelltext-Muster (contract).
// Ein echter Lade-/Laufzeitfehler in app.js (Syntax, top-level TypeError, eine
// fehlende Browser-Global) fiel damit NICHT auf - die Seite blieb leer, ohne
// Fehlermeldung. Dieser Test fuehrt app.js in einer Node-VM mit einem DOM-Stub
// aus und prueft, dass es OHNE Exception laedt und die Kernfunktionen definiert.
//
// Aufruf: node webapp/test/smoke.mjs  (Exit 0 = ok, != 0 = Fehler)
import vm from 'node:vm';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const APP_JS = path.resolve(__dirname, '..', 'app.js');
const code = fs.readFileSync(APP_JS, 'utf8');

// --- Minimaler DOM-/Browser-Stub -------------------------------------------
function makeEl() {
    const el = {
        classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } },
        style: {},
        addEventListener() {}, removeEventListener() {},
        appendChild() {}, after() {}, remove() {}, insertBefore() {},
        getAttribute() { return null; }, setAttribute() {}, removeAttribute() {},
        querySelector() { return makeEl(); }, querySelectorAll() { return []; },
        closest() { return null; }, focus() {}, click() {},
        getContext() { return {}; },
        textContent: '', innerHTML: '', innerText: '', value: '', title: '', className: '',
        dataset: {}, children: [], childNodes: [], firstChild: null, lastChild: null,
        parentNode: null, nextSibling: null, previousSibling: null,
        width: 0, height: 0, offsetWidth: 0, offsetHeight: 0,
    };
    return el;
}

const location = { origin: 'https://example.test', pathname: '/', href: 'https://example.test/' };
const documentStub = {
    title: '',
    hidden: false,
    visibilityState: 'visible',
    getElementById() { return makeEl(); },
    querySelector() { return makeEl(); },
    querySelectorAll() { return []; },
    createElement() { return makeEl(); },
    createTextNode() { return makeEl(); },
    addEventListener() {}, removeEventListener() {}, dispatchEvent() { return true; },
    body: makeEl(),
    head: makeEl(),
    documentElement: makeEl(),
};
const storageStub = {
    _d: {},
    getItem(k) { return Object.prototype.hasOwnProperty.call(this._d, k) ? this._d[k] : null; },
    setItem(k, v) { this._d[k] = String(v); },
    removeItem(k) { delete this._d[k]; },
    clear() { this._d = {}; },
};
const navigatorStub = { onLine: true, userAgent: 'node-smoke', language: 'de', languages: ['de'] };
async function fetchStub() {
    return { ok: true, status: 200, json: async () => ({}), text: async () => '' };
}

const windowStub = {
    location,
    document: documentStub,
    localStorage: storageStub,
    navigator: navigatorStub,
    addEventListener() {}, removeEventListener() {}, dispatchEvent() { return true; },
    setTimeout() { return 0; }, clearTimeout() {},
    setInterval() { return 0; }, clearInterval() {},
    requestAnimationFrame() { return 0; }, cancelAnimationFrame() {},
    matchMedia() { return { matches: false, addEventListener() {}, addListener() {} }; },
    fetch: fetchStub,
    console,
    Chart: undefined,
};

const sandbox = {
    window: windowStub,
    document: documentStub,
    localStorage: storageStub,
    navigator: navigatorStub,
    location,
    fetch: fetchStub,
    console,
    setTimeout: () => 0,
    clearTimeout: () => {},
    setInterval: () => 0,
    clearInterval: () => {},
    requestAnimationFrame: () => 0,
    cancelAnimationFrame: () => {},
    // Chart bewusst NICHT definieren -> createChart zeigt den Fallback-Hinweis.
};
sandbox.globalThis = sandbox;
sandbox.self = windowStub;

// --- Ausfuehren -------------------------------------------------------------
let fehlgeschlagen = false;
try {
    vm.createContext(sandbox);
    vm.runInContext(code, sandbox, { filename: 'app.js', timeout: 10000 });
} catch (err) {
    fehlgeschlagen = true;
    console.error('FEHLER beim Ausfuehren von app.js:', err && err.stack ? err.stack : err);
}

// --- Kernfunktionen muessen definiert sein ---------------------------------
const pflicht = [
    'setText', 'setClass', 'escapeHtml', 'formatCalcHour',
    'calcStartUebersichtHtml', 'regelnHtmlBauen', 'naechsterCalcStart',
    'einschaltplanHtml', 'etappenStartText',
    'createChart', 'updateChart',
    'startStatusPolling', 'startAnalysisPolling',
    'toggleHorizontal', 'toggleFullscreen', 'meldeAnServer', 'zeigeJsFehler',
];
const fehlend = pflicht.filter((name) => typeof sandbox[name] !== 'function');
if (fehlend.length) {
    fehlgeschlagen = true;
    console.error('Fehlende Kernfunktionen:', fehlend.join(', '));
}

// --- escapeHtml muss gefaehrliche Zeichen neutralisieren -------------------
if (typeof sandbox.escapeHtml === 'function') {
    const s = sandbox.escapeHtml('<b>"x"</b>');
    // Die rohen Zeichen duerfen nach dem Escapen nicht mehr im Ergebnis stehen
    // (sie erscheinen als &lt; &gt; &quot; &#39;).
    for (const roh of ['<', '>', '"', "'"]) {
        if (s.indexOf(roh) !== -1) {
            fehlgeschlagen = true;
            console.error('escapeHtml laesst gefaehrliches Zeichen durch:', roh, '->', s);
        }
    }
}

// --- naechsterCalcStart: nur die naechste anstehende Etappe ----------------
// Nutzerwunsch 15.12.2026: "Einschalten geplant um HH:MM" steht nur beim
// naechsten anstehenden CalcStart (vormittags Mittag, nachmittags Abend).
if (typeof sandbox.naechsterCalcStart === 'function') {
    const csMittag = { name: 'CalcStart-Mittag', regel_dict: { target_hour: 12.0,
        etappen: [{ name: 'Mittag', ziel_uhr: 12.0, start_uhr: 10.75,
                    hours_needed: 1.25, dringendste: true }] } };
    const csAbend = { name: 'CalcStart-Abend', regel_dict: { target_hour: 18.0,
        etappen: [{ name: 'Abend', ziel_uhr: 18.0, start_uhr: 16.5,
                    hours_needed: 1.5, dringendste: true }] } };
    const proben = [
        [9.5, 'CalcStart-Mittag', 10.75],
        [14.0, 'CalcStart-Abend', 16.5],
        [19.0, null, null],
    ];
    for (const [jetzt, name, start] of proben) {
        const k = sandbox.naechsterCalcStart([csMittag, csAbend], jetzt);
        const istName = k ? k.name : null;
        const istStart = k && k.etappe ? k.etappe.start_uhr : null;
        if (istName !== name || istStart !== start) {
            fehlgeschlagen = true;
            console.error('naechsterCalcStart(' + jetzt + ') falsch:', istName, istStart);
        }
    }
    if (sandbox.naechsterCalcStart([], 9.5) !== null
        || sandbox.naechsterCalcStart([{ name: 'CalcStart-Mittag', regel_dict: {} }], 9.5) !== null) {
        fehlgeschlagen = true;
        console.error('naechsterCalcStart muss ohne Etappen null liefern');
    }
}

// --- CalcStart-Hinweis auch ohne Heizbedarf (15.12.2026) -------------------
// Nutzerbefund: Bei warmem Boiler (kein Heizbedarf) verschwand die Zeile
// "Einschalten geplant um HH:MM" ganz - jetzt steht dort ein Hinweis mit
// der Zielzeit, und die Etappen-Zeile nennt "kein Heizbedarf".
if (typeof sandbox.einschaltplanHtml === 'function') {
    const geplant = sandbox.einschaltplanHtml({ ziel_uhr: 17.0, start_uhr: 16.25,
        hours_needed: 0.75, erreichbar: true });
    if (geplant.indexOf('Einschalten geplant um 16:15') === -1) {
        fehlgeschlagen = true;
        console.error('einschaltplanHtml: geplanter Start fehlt:', geplant);
    }
    const erreicht = sandbox.einschaltplanHtml({ ziel_uhr: 17.0, start_uhr: 17.0,
        hours_needed: 0, erreichbar: true });
    if (erreicht.indexOf('Kein Einschalten geplant') === -1
        || erreicht.indexOf('17:00') === -1
        || erreicht.indexOf('bereits erreicht') === -1) {
        fehlgeschlagen = true;
        console.error('einschaltplanHtml: Hinweis "bereits erreicht" fehlt:', erreicht);
    }
    const unerr = sandbox.einschaltplanHtml({ ziel_uhr: 17.0, start_uhr: 9.0,
        hours_needed: 8.0, erreichbar: false });
    if (unerr.indexOf('Kein Einschalten geplant') === -1
        || unerr.indexOf('nicht erreichbar') === -1) {
        fehlgeschlagen = true;
        console.error('einschaltplanHtml: Hinweis "nicht erreichbar" fehlt:', unerr);
    }
    if (sandbox.einschaltplanHtml(null) !== '') {
        fehlgeschlagen = true;
        console.error('einschaltplanHtml(null) muss leer sein');
    }
}
if (typeof sandbox.etappenStartText === 'function') {
    const t0 = sandbox.etappenStartText({ ziel_uhr: 17.0, start_uhr: 16.25,
        hours_needed: 0.75 }, '');
    if (t0 !== 'Start 16:15 → 17:00') {
        fehlgeschlagen = true;
        console.error('etappenStartText: Start/Ziel falsch:', t0);
    }
    const t1 = sandbox.etappenStartText({ ziel_uhr: 17.0, start_uhr: 17.0,
        hours_needed: 0 }, ' (gelernt)');
    if (t1 !== 'kein Heizbedarf, Ziel 17:00 (gelernt)') {
        fehlgeschlagen = true;
        console.error('etappenStartText: kein Heizbedarf falsch:', t1);
    }
}

// --- regelnHtmlBauen: CalcStart-Karte ohne Heizbedarf ------------------------
// Uhrzeit fest auf 09:00 setzen, damit die Abend-Etappe sicher "anstehend" ist.
if (typeof sandbox.regelnHtmlBauen === 'function') {
    const alterJetzt = sandbox.jetztStunde;
    sandbox.jetztStunde = function() { return 9.0; };
    try {
        const regeln = [{ name: 'CalcStart-Abend', prio: 82, typ: 'calcstart',
            soll_c: 42, ziel_uhr: 17, max_c: 48 }];
        const ergebnisse = [{ name: 'CalcStart-Abend', aktiv: true,
            einschalten: null,
            grund: 'CalcStart: alle Etappenziele erreicht (1 Etappen geprueft)',
            regel_dict: { target_hour: 17.0, hours_needed: 0.0,
                etappen: [{ name: 'Abend', ziel_uhr: 17.0, start_uhr: 17.0,
                            solltemperatur_c: 42.0, temperaturfuehler: 'unten',
                            hours_needed: 0.0, puffer_h: 2.0,
                            erreichbar: true }] } }];
        const html = sandbox.regelnHtmlBauen(regeln, ergebnisse, null);
        if (html.indexOf('Kein Einschalten geplant') === -1
            || html.indexOf('bereits erreicht') === -1
            || html.indexOf('kein Heizbedarf') === -1
            || html.indexOf('17:00') === -1) {
            fehlgeschlagen = true;
            console.error('regelnHtmlBauen: Hinweis ohne Heizbedarf fehlt:', html.slice(0, 500));
        }
    } finally {
        sandbox.jetztStunde = alterJetzt;
    }
}

if (fehlgeschlagen) {
    process.exit(1);
}
console.log('Smoke-Test ok: app.js laedt fehlerfrei, Kernfunktionen vorhanden.');