"""Router fuer die PWA-App-Huelle und vendorte Fremdbibliotheken.

Aus `api.py` ausgelagert (Router-Split). Die Routenfunktionen greifen zur
Laufzeit ueber ``api.<name>`` auf den gemeinsamen Zustand zu (statt ihn zu
importieren). Grund: die Tests patchen ``api._webapp_dir`` per
``monkeypatch.setattr`` - ein ``from api import _webapp_dir`` wuerde den
gepatchten Wert nicht sehen. Über das Modul-Attribut bleibt das Patchen
wirksam.
"""
import os

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, Response

import api

router = APIRouter()

# PWA-Huelle an der WURZEL ausliefern.
# Der Service Worker muss dort liegen, wo er steuern soll: index.html
# registriert ihn relativ ('service-worker.js'), bei der Seiten-URL '/' ist das
# also /service-worker.js. Vorher lag die Huelle nur unter /static - Firefox
# brach die Registrierung mit "ServiceWorker script ... encountered an error
# during installation" ab (404, application/json). Gleiches galt fuer
# manifest.json und die Icons.
_APP_SHELL_FILES = {
    "service-worker.js": "application/javascript",
    "manifest.json": "application/manifest+json",
    "icon-192.png": "image/png",
    "icon-512.png": "image/png",
    # CSS/JS der WebApp (aus index.html ausgelagert). Ohne diese Routen
    # lieferte /app.css und /app.js ein 404 - die Seite blieb unformatiert
    # bzw. leer (genau der Befund: "GET /app.js 404").
    "app.css": "text/css",
    "app.js": "application/javascript",
}


@router.get("/", response_class=HTMLResponse)
def serve_index():
    """Serve the main dashboard HTML page."""
    index_path = os.path.join(api._webapp_dir, "index.html")
    if os.path.isfile(index_path):
        return FileResponse(index_path, media_type="text/html")
    raise HTTPException(status_code=404, detail="Webapp not found")


@router.get("/index.html", response_class=HTMLResponse)
def serve_index_html():
    """Serve the main dashboard HTML page (direct URL)."""
    return serve_index()


def _serve_app_shell(filename: str):
    """Liefert eine Datei der App-Huelle aus webapp/ mit korrektem MIME-Typ."""
    path = os.path.join(api._webapp_dir, filename)
    if os.path.isfile(path):
        return FileResponse(path, media_type=_APP_SHELL_FILES[filename])
    raise HTTPException(status_code=404, detail=f"{filename} not found")


# HEAD fuer die Huelle freigeben: In dieser FastAPI-Version (0.140) schaltet
# @app.get HEAD nicht mit frei - /status und / antworten deshalb auf HEAD mit
# "405 Method Not Allowed (allow: GET)". Fuer die Huelle ist HEAD aber
# praktisch, weil curl -I und Uptime-Monitoring damit pruefen; /docs und
# /openapi.json koennen es ebenfalls (GET, HEAD).
@router.api_route("/service-worker.js", methods=["GET", "HEAD"])
def serve_service_worker():
    """Service Worker unter '/' - sonst hat er keinen Scope fuer die App."""
    return _serve_app_shell("service-worker.js")


@router.api_route("/manifest.json", methods=["GET", "HEAD"])
def serve_manifest():
    """PWA-Manifest (Name, Icons, display=standalone)."""
    return _serve_app_shell("manifest.json")


@router.api_route("/icon-192.png", methods=["GET", "HEAD"])
def serve_icon_192():
    """PWA-Icon 192x192."""
    return _serve_app_shell("icon-192.png")


@router.api_route("/icon-512.png", methods=["GET", "HEAD"])
def serve_icon_512():
    """PWA-Icon 512x512."""
    return _serve_app_shell("icon-512.png")


@router.api_route("/app.css", methods=["GET", "HEAD"])
def serve_app_css():
    """Stylesheet der WebApp (aus index.html ausgelagert)."""
    return _serve_app_shell("app.css")


@router.api_route("/app.js", methods=["GET", "HEAD"])
def serve_app_js():
    """JavaScript der WebApp (aus index.html ausgelagert)."""
    return _serve_app_shell("app.js")


@router.api_route("/favicon.ico", methods=["GET", "HEAD"])
def serve_favicon():
    """Browser fragt /favicon.ico - wir liefern das 192-px-Icon (als PNG)."""
    return _serve_app_shell("icon-192.png")


# --- Lokale Fremd-Bibliotheken (Chart.js + Zoom-Plugin) --------------------
#
# index.html laedt Chart.js und das Zoom-Plugin ueber "vendor/..." aus dem
# eigenen Repo statt vom CDN. Grund: ein blockierendes <script src="https://
# cdn..."> im <head> haelt den HTML-Parser an, bis die Antwort da ist. Ist das
# CDN langsam oder gar nicht erreichbar (Pi im WLAN ohne Internet, gesperrtes
# Netz, captive portal), bleibt die Seite komplett LEER - kein <div id="app">,
# kein Skeleton, kein JavaScript. Beim zweiten Versuch liegt die Datei im
# HTTP-Cache und es funktioniert: genau das Symptom "laedt erst beim 2. Anlauf".
#
# Die Dateien liegen daher im Repo und werden direkt ausgeliefert. Beide
# Endpunkte sind bewusst GET/HEAD (wie die restliche Huelle) und werden
# NICHT ins Rate-Limit gezaehlt - ein 429 wuerde den Chart erneut killen.
_VENDOR_FILES = {
    "chart.umd.min.js": "application/javascript",
    "chartjs-plugin-zoom.min.js": "application/javascript",
    # Hammer.js (Review 14.12.2026): Pflicht-Abhaengigkeit des Zoom-Plugins
    # fuer Pan/Pinch. Ohne Hammer ueberspringt das Plugin den Hammer-Zweig
    # (`a.default && U(...)`) - Ziehen und Pinch waren wirkungslos, obwohl
    # die WebApp beides ankuendigt. Muss VOR dem Plugin geladen werden.
    "hammer.min.js": "application/javascript",
}


def _serve_vendor(filename: str):
    """Liefert eine vendorte Bibliothek aus webapp/vendor/ aus."""
    if filename not in _VENDOR_FILES:
        raise HTTPException(status_code=404, detail=f"{filename} not found")
    vendor_dir = os.path.join(api._webapp_dir, "vendor")
    path = os.path.join(vendor_dir, filename)
    if os.path.isfile(path):
        return FileResponse(path, media_type=_VENDOR_FILES[filename])
    raise HTTPException(status_code=404, detail=f"{filename} not found")


@router.api_route("/vendor/chart.umd.min.js", methods=["GET", "HEAD"])
def serve_chart_js():
    """Chart.js lokal - ohne CDN-Abhaengigkeit."""
    return _serve_vendor("chart.umd.min.js")


@router.api_route("/vendor/chartjs-plugin-zoom.min.js", methods=["GET", "HEAD"])
def serve_chart_zoom_js():
    """chartjs-plugin-zoom lokal - ohne CDN-Abhaengigkeit."""
    return _serve_vendor("chartjs-plugin-zoom.min.js")


@router.api_route("/vendor/hammer.min.js", methods=["GET", "HEAD"])
def serve_hammer_js():
    """Hammer.js lokal - Pan/Pinch fuer chartjs-plugin-zoom."""
    return _serve_vendor("hammer.min.js")


@router.api_route("/vendor/chart.umd.js.map", methods=["GET", "HEAD"])
def serve_chart_map():
    """Source-Map zu Chart.js.

    Die ausgelieferte chart.umd.min.js enthaelt einen
    ``//# sourceMappingURL=chart.umd.js.map``-Hinweis. Der Browser PARST die
    Antwort als JSON - ein leerer 204-Body erzeugt daher einen
    "JSON.parse: unexpected end of data"-Fehler. Da die echte Map nicht im
    Repo liegt, wird eine GUELTIGE minimale (leere) Source-Map als JSON
    geliefert: kein 404, kein Parse-Fehler.
    """
    vendor_dir = os.path.join(api._webapp_dir, "vendor")
    path = os.path.join(vendor_dir, "chart.umd.js.map")
    if os.path.isfile(path):
        return FileResponse(path, media_type="application/json")
    leer = '{"version":3,"sources":[],"names":[],"mappings":""}'
    return Response(content=leer, media_type="application/json", status_code=200)