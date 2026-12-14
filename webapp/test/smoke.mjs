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
    'calcStartUebersichtHtml', 'regelnHtmlBauen', 'createChart', 'updateChart',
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

if (fehlgeschlagen) {
    process.exit(1);
}
console.log('Smoke-Test ok: app.js laedt fehlerfrei, Kernfunktionen vorhanden.');