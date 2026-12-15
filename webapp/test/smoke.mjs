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

if (fehlgeschlagen) {
    process.exit(1);
}
console.log('Smoke-Test ok: app.js laedt fehlerfrei, Kernfunktionen vorhanden.');