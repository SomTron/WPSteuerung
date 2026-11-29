// ESLint-Flat-Config (ESLint 9) fuer die statische WebApp.
// Laeuft ohne Build: `npm run lint` prueft app.js und service-worker.js.
// Ziel: echte Fehler fangen (undef. Variablen, doppelte Keys, unerreichbarer
// Code), ohne den Bestand mit Stilkram zu fluten. Deshalb sind die
// etablierten Browser-Globals gesetzt und no-unused-vars nur "warn".
module.exports = [
    {
        files: ["app.js", "service-worker.js"],
        languageOptions: {
            ecmaVersion: 2022,
            sourceType: "script",
            globals: {
                // Browser-/Web-APIs (die Dateien laufen im Browser bzw. SW).
                document: "readonly", window: "readonly", navigator: "readonly",
                console: "readonly", fetch: "readonly", localStorage: "readonly",
                sessionStorage: "readonly", location: "readonly", history: "readonly",
                screen: "readonly", alert: "readonly", confirm: "readonly",
                prompt: "readonly", performance: "readonly",
                setTimeout: "readonly", clearTimeout: "readonly",
                setInterval: "readonly", clearInterval: "readonly",
                requestAnimationFrame: "readonly", cancelAnimationFrame: "readonly",
                AbortController: "readonly", Response: "readonly", Request: "readonly",
                Headers: "readonly", URL: "readonly", Blob: "readonly",
                FormData: "readonly", FileReader: "readonly", CustomEvent: "readonly",
                Event: "readonly", Chart: "readonly", chartjsPluginZoom: "readonly",
                // Eingebaute JS-Objekte (nur die, die ESLint nicht kennt).
                Number: "readonly", Math: "readonly", JSON: "readonly",
                Date: "readonly", String: "readonly", Boolean: "readonly",
                Array: "readonly", Object: "readonly", RegExp: "readonly",
                Error: "readonly", Promise: "readonly", parseInt: "readonly",
                parseFloat: "readonly", isNaN: "readonly", isFinite: "readonly",
                encodeURIComponent: "readonly", decodeURIComponent: "readonly",
                // Service-Worker-spezifisch.
                self: "readonly", caches: "readonly",
            },
        },
        rules: {
            "no-undef": "error",
            "no-redeclare": "error",
            "no-unreachable": "error",
            "no-dupe-keys": "error",
            "no-dupe-args": "error",
            "no-cond-assign": "error",
            "no-self-assign": "error",
            "no-unsafe-negation": "error",
            "use-isnan": "error",
            "valid-typeof": "error",
            "no-constant-condition": "warn",
            // no-unused-vars ist hier bewusst AUS: viele Funktionen werden aus
            // Template-onclick-Handlern aufgerufen (ESLint sieht das nicht) und
            // absichtlich ungenutzte Variablen tragen ein "_"-Praefix. Der echte
            // Nutzen liegt in no-undef & den anderen Fehlerregeln.
            "no-unused-vars": "off",
        },
    },
];