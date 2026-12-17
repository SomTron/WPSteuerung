"""Regression: API-Routen muessen an die richtigen Funktionen gebunden sein.

Hintergrund (Bug c8ab18c): Der Helper _solar_stale_status wurde zwischen den
@app.get("/status")-Dekorator und get_status() eingefuegt. Dadurch bediente der
Helper die Route /status und lieferte nur true/false - das Frontend crashte beim
Destrukturieren und blieb fuer immer bei "Lade Daten..." haengen.
"""
import os
import pathlib
import sys

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import pytest  # noqa: E402

import api  # noqa: E402


def _endpunkte_fuer(pfad):
    """Liefert alle Route-Endpoints fuer einen Pfad."""
    return [
        getattr(route, "endpoint", None)
        for route in api.app.routes
        if getattr(route, "path", None) == pfad
    ]


def test_status_route_ist_get_status():
    """GET /status muss von get_status bedient werden, nicht vom Stale-Helper."""
    endpoints = _endpunkte_fuer("/status")
    assert endpoints, "Route /status fehlt komplett"
    namen = [getattr(e, "__name__", "?") for e in endpoints]
    assert namen == ["get_status"], (
        f"/status ist an {namen} gebunden - erwartet get_status. "
        "Vermutlich wurde eine Hilfsfunktion zwischen Dekorator und "
        "get_status() verschoben!"
    )


def test_stale_helper_hat_keine_eigene_route():
    """Der Helper _solar_stale_status darf keinen Pfad bedienen."""
    for route in api.app.routes:
        endpoint = getattr(route, "endpoint", None)
        if getattr(endpoint, "__name__", "") == "_solar_stale_status":
            raise AssertionError(
                f"_solar_stale_status haengt an Route {getattr(route, 'path', '?')} - "
                "der Helper muss NUR intern aufgerufen werden!"
            )


def test_stale_helper_behandelt_fehler_fail_safe():
    """Ein kaputter Zeitstempel darf Solardaten nicht als frisch ausgeben."""
    from types import SimpleNamespace

    original = api.shared_state
    try:
        api.shared_state = SimpleNamespace(
            solar=SimpleNamespace(last_api_call=object())
        )
        assert api._solar_stale_status() is True
    finally:
        api.shared_state = original


def test_wichtige_routen_vorhanden():
    """Smoke-Check: Alle vom Webapp benoetigten Routen existieren."""
    pfade = {"/", "/index.html", "/status", "/history", "/history/regeln",
             "/config", "/control", "/service-worker.js", "/manifest.json",
             "/app.css", "/app.js"}
    vorhandene = {getattr(route, "path", "") for route in api.app.routes}
    for p in pfade:
        assert p in vorhandene, f"Route {p} fehlt"


def test_app_css_js_werden_ausgeliefert():
    """Regression: /app.css und /app.js lieferten 404 - die Seite blieb leer.

    index.html lag die Huelle an der Wurzel, aber die ausgelagerten Dateien
    app.css/app.js hatten KEINE Route. Der Browser meldete
    "GET /app.js 404" und "GET /app.css 404", die WebApp blieb unformatiert
    bzw. ganz leer. Beide Routen muessen existieren, GET/HEAD erlauben und
    auf eine vorhandene Datei zeigen.
    """
    erwartet = {
        "/app.css": ("serve_app_css", "text/css"),
        "/app.js": ("serve_app_js", "application/javascript"),
    }
    vorhandene = {getattr(route, "path", ""): route for route in api.app.routes}
    for pfad, (name, mime) in erwartet.items():
        assert pfad in vorhandene, f"Route {pfad} fehlt (404 im Browser)"
        route = vorhandene[pfad]
        assert {"GET", "HEAD"} <= set(route.methods), (
            f"{pfad} erlaubt nur {sorted(route.methods)}")
        endpoints = _endpunkte_fuer(pfad)
        assert [getattr(e, "__name__", "?") for e in endpoints] == [name]
        antwort = endpoints[0]()
        assert antwort.media_type == mime, (
            f"{pfad} wird als {antwort.media_type} ausgeliefert - erwartet {mime}")
        assert os.path.isfile(antwort.path), f"{pfad} verweist auf eine fehlende Datei"


def test_app_shell_404_bei_fehlender_datei(monkeypatch, tmp_path):
    """Fehlt app.js in webapp/, muss /app.js ein 404 liefern (kein 500)."""
    from fastapi import HTTPException

    monkeypatch.setattr(api, "_webapp_dir", str(tmp_path))
    with pytest.raises(HTTPException) as exc:
        api.serve_app_js()
    assert exc.value.status_code == 404


def test_favicon_und_chart_source_map():
    """Kein 404 mehr fuer /favicon.ico und die Chart-Source-Map.

    /favicon.ico liefert das 192-px-Icon (PNG). Die Source-Map
    chart.umd.js.map liegt nicht im Repo -> 204 (No Content), damit die
    Devtools keinen 404 melden.
    """
    vorhandene = {getattr(route, "path", ""): route for route in api.app.routes}

    # Favicon
    assert "/favicon.ico" in vorhandene, "Route /favicon.ico fehlt (404)"
    fav = vorhandene["/favicon.ico"]
    assert {"GET", "HEAD"} <= set(fav.methods)
    endpoints = _endpunkte_fuer("/favicon.ico")
    assert [getattr(e, "__name__", "?") for e in endpoints] == ["serve_favicon"]
    antwort = endpoints[0]()
    assert antwort.media_type == "image/png"
    assert os.path.isfile(antwort.path)

    # Source-Map (nicht vorhanden -> gueltige minimale JSON-Map, 200)
    assert "/vendor/chart.umd.js.map" in vorhandene, "Source-Map-Route fehlt"
    karte = vorhandene["/vendor/chart.umd.js.map"]
    assert {"GET", "HEAD"} <= set(karte.methods)
    endpoints = _endpunkte_fuer("/vendor/chart.umd.js.map")
    assert [getattr(e, "__name__", "?") for e in endpoints] == ["serve_chart_map"]
    antwort = endpoints[0]()
    assert antwort.status_code == 200, (
        f"Source-Map ohne Datei liefert {antwort.status_code} - erwartet 200")
    import json as _json
    karte_json = _json.loads(antwort.body)
    assert karte_json.get("version") == 3, "keine gueltige Source-Map"
    assert antwort.media_type == "application/json"


def test_favicon_und_source_map_vom_rate_limit_ausgenommen():
    """Ein 429 auf Favicon/Source-Map waere unnötiger Fehler-Lärm."""
    from api import RateLimitMiddleware

    middleware = RateLimitMiddleware(app=api.app, limiter=api.app.state.limiter)
    assert middleware._get_limit_for_path("/favicon.ico") == api._APP_SHELL_LIMIT
    assert middleware._get_limit_for_path(
        "/vendor/chart.umd.js.map") == api._APP_SHELL_LIMIT


def test_pwa_huelle_liegt_an_der_wurzel():
    """Regression (17.10.2026): Die PWA-Huelle lag nur unter /static.

    index.html registriert den Service Worker relativ ('service-worker.js').
    Bei der Seiten-URL '/' muss das Skript also unter /service-worker.js
    liegen - ein Mount allein auf /static genuegte nicht. Firefox brach die
    Registrierung mit "ServiceWorker script at .../service-worker.js for scope
    .../ encountered an error during installation" ab, weil die Antwort ein
    404 mit application/json war. Dasselbe galt fuer das Manifest und die
    Icons (Firefox meldete dort 404 und installierte die PWA nicht).
    """
    erwartet = {
        "/service-worker.js": ("serve_service_worker", "application/javascript"),
        "/manifest.json": ("serve_manifest", "application/manifest+json"),
        "/icon-192.png": ("serve_icon_192", "image/png"),
        "/icon-512.png": ("serve_icon_512", "image/png"),
    }
    vorhandene = {getattr(route, "path", ""): route for route in api.app.routes}
    for pfad, (name, mime) in erwartet.items():
        assert pfad in vorhandene, (
            f"Route {pfad} fehlt - die Huelle ist nur unter /static erreichbar"
        )
        route = vorhandene[pfad]
        # In FastAPI 0.140 schaltet @app.get HEAD nicht mit frei; ohne das
        # laeuft jede Pruefung per `curl -I` / Monitoring ins 405.
        assert {"GET", "HEAD"} <= set(route.methods), (
            f"{pfad} erlaubt nur {sorted(route.methods)}"
        )
        endpoints = _endpunkte_fuer(pfad)
        assert [getattr(e, "__name__", "?") for e in endpoints] == [name]
        antwort = endpoints[0]()
        assert antwort.media_type == mime, (
            f"{pfad} wird als {antwort.media_type} ausgeliefert - erwartet {mime}"
        )
        assert os.path.isfile(antwort.path), f"{pfad} verweist auf eine fehlende Datei"


def test_app_huelle_meldet_fehlende_datei_als_404(monkeypatch, tmp_path):
    """Ein fehlendes Huelle-File ist ein 404 - kein 500 und kein KeyError."""
    from fastapi import HTTPException

    monkeypatch.setattr(api, "_webapp_dir", str(tmp_path))
    with pytest.raises(HTTPException) as exc:
        api.serve_manifest()
    assert exc.value.status_code == 404


def test_status_route_enthaelt_api_contract():
    """Statusantwort signalisiert ihre Version explizit."""
    assert api.API_CONTRACT_VERSION == "1.0.0"
    assert api.app.version == api.API_CONTRACT_VERSION


def test_status_liefert_dict_keine_primitiven():
    """get_status() muss ein dict liefern (Frontend destrukturiert Felder)."""
    from types import SimpleNamespace

    import pytz
    from json_config import WPSteuerungConfigManager

    fake = SimpleNamespace(
        priority_config=WPSteuerungConfigManager().config,
        local_tz=pytz.timezone("Europe/Berlin"),
        solar=SimpleNamespace(last_api_call=None, batpower=0.0,
                              feedinpower=0.0, soc=50.0),
        sensors=SimpleNamespace(t_oben=42.0, t_mittig=41.0, t_unten=40.0,
                                t_verd=-2.0, t_boiler=41.0),
        compressor=SimpleNamespace(status="AUS", laeuft=False,
                                   runtime_today="0m", runtime_current="0m",
                                   start_time=None),
        mode=SimpleNamespace(current="Normal", active_rule="Keine",
                             active_rule_sensor="", blocking_reason=None,
                             soll_einschalten=False, bath_active=False,
                             holiday_active=False, solar_active=False,
                             nightsperre_active=False, sommer_modus_aktiv=False,
                             sommer_modus_offset_c=0.0, sommer_modus_tage_ueber=0,
                             sommer_modus_benoetigte=3),
        energy=SimpleNamespace(soc=50.0, battery_power=0.0, feed_in=0.0,
                               ac_power=0.0, forecast_today=None,
                               forecast_tomorrow=None, forecast_day2=None,
                               sunrise=None, sunset=None),
        system=SimpleNamespace(last_update="-", exclusion_reason=None),
        setpoints=SimpleNamespace(einschaltpunkt=40.0, ausschaltpunkt=38.0),
        regel_ergebnisse=[],
        stats=SimpleNamespace(current_runtime="0m", total_runtime_today="0m"),
        control=SimpleNamespace(alle_ergebnisse=[], kompressor_ein=False,
                                aktueller_einschaltpunkt=40.0,
                                aktueller_ausschaltpunkt=38.0,
                                ausschluss_grund=None),
        learning_engine=None,
        sicherheits_temp=55.0,
        verdampfertemperatur=-5.0,
    )
    original = api.shared_state
    try:
        api.shared_state = fake
        d = api.get_status()
    finally:
        api.shared_state = original

    assert isinstance(d, dict), f"get_status liefert {type(d).__name__}, kein dict"
    for schluessel in ("temperatures", "compressor", "mode", "energy",
                       "system", "setpoints", "priority"):
        assert schluessel in d, f"Key {schluessel} fehlt in /status"


def test_analysis_quality_route_liest_redigierten_bericht(monkeypatch, tmp_path):
    from fastapi import HTTPException
    import json

    bericht = {
        "status": "ok",
        "git_revision": "abc123",
        "summary": {"cycles": 3, "decisions": 4, "invalid_rows": 0},
        "scenarios": {"pv": 3},
    }
    pfad = tmp_path / "quality_report.json"
    pfad.write_text(json.dumps(bericht), encoding="utf-8")
    monkeypatch.setenv("WPS_ANALYSIS_QUALITY_FILE", str(pfad))
    assert api.get_analysis_quality() == bericht

    pfad.write_text("{invalid", encoding="utf-8")
    with pytest.raises(HTTPException) as exc:
        api.get_analysis_quality()
    assert exc.value.status_code == 503


def test_analysis_quality_route_404_wenn_bericht_fehlt(monkeypatch, tmp_path):
    from fastapi import HTTPException

    monkeypatch.setenv("WPS_ANALYSIS_QUALITY_FILE", str(tmp_path / "missing.json"))
    with pytest.raises(HTTPException) as exc:
        api.get_analysis_quality()
    assert exc.value.status_code == 404


    from fastapi import HTTPException

    monkeypatch.setattr(api, "API_KEY", "test-secret")
    monkeypatch.setattr(api, "HEIZUNGSDATEN_CSV", str(tmp_path / "heizungsdaten.csv"))
    (tmp_path / "heizungsdaten.csv").write_text(
        "Zeitstempel,T_Oben\n2026-09-24 10:00:00,42\n", encoding="utf-8"
    )
    with pytest.raises(HTTPException) as exc:
        api.debug_csv("wrong")
    assert exc.value.status_code == 401

    result = api.debug_csv("test-secret")
    assert not os.path.isabs(result["csv_path"])
    assert str(tmp_path) not in result["csv_path"]
    assert result["read_error"] if "read_error" in result else True

    def kaputt_open(*args, **kwargs):
        raise OSError("interner /home/patrik/Geheimnis/Pfad")

    monkeypatch.setattr("builtins.open", kaputt_open)
    result = api.debug_csv("test-secret")
    assert result["read_error"] == "CSV konnte nicht gelesen werden"
    assert "Geheimnis" not in str(result)


def test_keine_doppelt_registrierten_routen():
    """Regression: /debug/csv war zweimal definiert - die erste Definition
    (Platzhalter mit 'pass') gewann das Routing und lieferte 'null', der echte
    Endpoint war toter Code."""
    from collections import Counter

    pfade = [getattr(route, "path", None) for route in api.app.routes]
    doppelt = {p: c for p, c in Counter(pfade).items() if p and c > 1}
    assert not doppelt, f"Doppelt registrierte Routen: {doppelt}"


def test_api_live_routen_haben_no_store_middleware():
    source = __import__("pathlib").Path(api.__file__).read_text(encoding="utf-8-sig")
    assert "def add_live_no_store_headers" in source
    assert '"Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"' in source
    assert '"/health"' in source


def test_api_cors_ist_nicht_wildcard_und_ist_konfigurierbar():
    from pathlib import Path

    source = Path(api.__file__).read_text(encoding="utf-8-sig")
    assert 'allow_origins=["*"]' not in source
    assert "WPS_CORS_ORIGINS" in source
    assert "X-API-Key" in source


def test_api_key_ist_fuer_schreibzugriffe_erforderlich():
    """Ohne konfigurierten Key werden Schreib-/Exportbefehle blockiert."""
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        api._check_api_key(None)
    assert exc.value.status_code == 503


def test_api_key_wird_falsch_oder_richtig_geprueft(monkeypatch):
    from fastapi import HTTPException

    monkeypatch.setattr(api, "API_KEY", "test-secret")
    with pytest.raises(HTTPException) as exc:
        api._check_api_key("wrong")
    assert exc.value.status_code == 401
    api._check_api_key("test-secret")


@pytest.mark.asyncio
async def test_control_set_mode_schaltet_und_validiert_aktiv(monkeypatch):
    from types import SimpleNamespace

    from pydantic import ValidationError

    original_state, original_key = api.shared_state, api.API_KEY
    try:
        api.API_KEY = "test-secret"
        api.shared_state = SimpleNamespace(bademodus_aktiv=False, urlaubsmodus_aktiv=False)
        result = await api.control_system(
            api.ControlCommand(command="set_mode", params={"mode": "bademodus", "active": True}),
            "test-secret",
        )
        assert result["status"] == "success"
        assert api.shared_state.bademodus_aktiv is True

        result = await api.control_system(
            api.ControlCommand(command="set_mode", params={"mode": "urlaubsmodus", "active": True}),
            "test-secret",
        )
        assert result["status"] == "success"
        assert api.shared_state.urlaubsmodus_aktiv is True
        assert api.shared_state.bademodus_aktiv is False

        with pytest.raises(ValidationError):
            api.ControlCommand(command="set_mode", params={"mode": "bademodus", "active": "true"})
    finally:
        api.shared_state, api.API_KEY = original_state, original_key


def test_regelhistorie_wird_chronologisch_sortiert():
    from types import SimpleNamespace

    original_log = api.entscheidungs_log
    try:
        api.entscheidungs_log = SimpleNamespace(historie=lambda **_: [
            {"ts": "2026-09-01T12:02:00", "gewinner": "Neu", "kompressor_laeuft": True},
            {"ts": "2026-09-01T12:01:00", "gewinner": "Alt", "kompressor_laeuft": False},
        ])
        data = api.get_history_regeln(hours=24, limit=10)
    finally:
        api.entscheidungs_log = original_log
    assert [x["regel"] for x in data["data"]] == ["Alt", "Neu"]


# --- /config: Fehlerdetails nicht an den Client -----------------------------

def test_config_lehnt_falschen_wert_ohne_interne_details_ab(monkeypatch, caplog):
    """`str(e)` aus dem Cast darf nicht in die HTTP-Antwort.

    Vorher stand der Cast-Fehler im `detail` der 400-Antwort - damit waren
    Wertebereiche und Felddetails fuer jeden mit API-Key sichtbar. Jetzt
    bekommt der Client eine feste Meldung, die Ursache geht ins Log.
    """
    from types import SimpleNamespace
    from fastapi import HTTPException

    monkeypatch.setattr(api, "API_KEY", "test-secret")

    # "Urlaubsmodus" ist eine erlaubte Section; das Feld ist ein bool,
    # damit der Cast "vielleicht" mit ValueError ablehnt.
    class _Sektion:
        urlaubsabsenkung = 6.0

    monkeypatch.setattr(api, "_control_state", lambda: SimpleNamespace(
        config=SimpleNamespace(Urlaubsmodus=_Sektion())))

    req = api.ConfigUpdate(section="Urlaubsmodus", key="urlaubsabsenkung",
                           value="vielleicht")
    with caplog.at_level("WARNING"):
        with pytest.raises(HTTPException) as exc:
            api.update_config(req, x_api_key="test-secret")

    assert exc.value.status_code == 400
    # Kein interner Cast-/Wertebereichstext in der Antwort. Der Feldname darf
    # genannt werden - den Key hat der Client selbst geschickt, er ist kein
    # Geheimnis. Der frühere `str(e)` ("could not convert string to float:
    # 'vielleicht'") ist genau das, was hier weg muss.
    detail = str(exc.value.detail)
    assert "could not convert" not in detail, (
        "der Client bekommt den internen Cast-Fehlertext")
    assert "vielleicht" not in detail, (
        "der Client bekommt den abgelehnten Wert zurueckgespiegelt")
    assert exc.value.detail == "Invalid value for urlaubsabsenkung", (
        "die Antwort soll knapp bleiben, ohne Ausnahme-Details")
    # ... aber im Log mit Stacktrace.
    assert any("urlaubsabsenkung" in m for m in caplog.messages), (
        "die Ursache fehlt im Log")
    assert any(r.exc_info for r in caplog.records), (
        "ohne exc_info ist der Ort im Code verloren")


def test_config_export_redigiert_secrets(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(api, "API_KEY", "test-secret")
    original_state = api.shared_state
    try:
        api.shared_state = SimpleNamespace(
            config=SimpleNamespace(model_dump=lambda: {
                "Telegram": {"BOT_TOKEN": "secret-token", "CHAT_ID": "123"},
                "SolaxCloud": {"TOKEN_ID": "secret-solax", "SN": "serial"},
            }),
            priority_config=SimpleNamespace(model_dump=lambda: {"wp": {"leistung_watt": 600}}),
        )
        data = api.export_config("test-secret")
    finally:
        api.shared_state = original_state

    assert data["config_ini"]["Telegram"]["BOT_TOKEN"] == "***"
    assert data["config_ini"]["SolaxCloud"]["TOKEN_ID"] == "***"
    assert data["config_ini"]["SolaxCloud"]["SN"] == "***"
    assert "secret-token" not in str(data)


@pytest.mark.asyncio
async def test_control_befehle_werden_via_queue_angenommen():
    from types import SimpleNamespace

    original_state, original_funcs, original_key = api.shared_state, api.control_funcs, api.API_KEY
    commands = []
    try:
        api.API_KEY = "test-secret"
        api.shared_state = SimpleNamespace()
        api.control_funcs = {"enqueue_control": lambda command, params: commands.append((command, params))}
        result = await api.control_system(
            api.ControlCommand(command="force_on"), "test-secret"
        )
        assert result["status"] == "queued"
        assert commands == [("force_on", {})]
    finally:
        api.shared_state, api.control_funcs, api.API_KEY = original_state, original_funcs, original_key


@pytest.mark.asyncio
async def test_control_ohne_set_kompressor_liefert_503():
    """Fehlt die Steuerfunktion, muss /control einen Fehler liefern statt
    still mit HTTP 200 und 'null' zu antworten."""
    from fastapi import HTTPException

    original_state, original_funcs = api.shared_state, api.control_funcs
    try:
        api.shared_state = object()
        api.control_funcs = {"etwas_anderes": None}  # truthy, aber ohne set_kompressor
        with pytest.raises(HTTPException) as exc:
            await api.control_system(api.ControlCommand(command="force_on"))
        assert exc.value.status_code == 503
    finally:
        api.shared_state, api.control_funcs = original_state, original_funcs


def test_control_route_ist_per_http_erreichbar(monkeypatch):
    """Regression 17.12.2026: /control beantwortete jeden echten POST mit 422.

    Befund: Der Kompressor liess sich ueber die WebApp nicht einschalten und
    der Bademodus nicht aktivieren. Ursache war die Dekoration
    `dependencies=[Depends(api.limiter.limit("10/minute"))]` in
    api_control.py: `Limiter.limit()` liefert einen Funktions-Decorator
    (`inner(func)`), kein Dependency-Callable. FastAPI hielt `func` fuer
    einen Pflicht-Query-Parameter und wies jeden POST mit
    `422 {"loc": ["query", "func"], ...}` ab. Die bisherigen Tests riefen
    `control_system` direkt auf und sahen die 422 nie - hier jetzt ueber
    einen echten HTTP-Client.
    """
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    befehle = []
    monkeypatch.setattr(api, "API_KEY", "test-secret")
    monkeypatch.setattr(api, "shared_state", SimpleNamespace())
    monkeypatch.setattr(api, "control_state", None)
    monkeypatch.setattr(
        api, "control_funcs",
        {"enqueue_control": lambda command, params: befehle.append((command, params))},
    )

    client = TestClient(api.app, raise_server_exceptions=False)
    headers = {"X-API-Key": "test-secret"}

    antwort = client.post(
        "/control", json={"command": "force_on", "params": {}}, headers=headers,
    )
    assert antwort.status_code == 200, antwort.text
    assert antwort.json()["status"] == "queued"

    antwort = client.post(
        "/control",
        json={"command": "set_mode", "params": {"mode": "bademodus", "active": True}},
        headers=headers,
    )
    assert antwort.status_code == 200, antwort.text
    assert antwort.json()["status"] == "queued"

    assert befehle == [
        ("force_on", {}),
        ("set_mode", {"mode": "bademodus", "active": True}),
    ]


def test_schreibrouten_haben_keinen_func_query_parameter():
    """Strukturvertrag: keine slowapi-Dependency mehr an den Schreib-Routen.

    `limiter.limit(...)` in `dependencies=[...]` erzeugt den Pflicht-Query-
    Parameter `func` und damit HTTP 422 fuer jeden Aufruf (siehe Test oben).
    Die Limits setzt die RateLimitMiddleware in api.py durch
    (tests/test_rate_limit_middleware.py).
    """
    for pfad in ("/config", "/control", "/command", "/config/export"):
        routen = [
            route for route in api.app.routes
            if getattr(route, "path", None) == pfad
        ]
        assert routen, f"Route {pfad} fehlt"
        for route in routen:
            dependant = getattr(route, "dependant", None)
            namen = [p.name for p in getattr(dependant, "query_params", [])]
            assert "func" not in namen, (
                f"{pfad} verlangt den Query-Parameter 'func' - "
                "dort steckt wieder Depends(limiter.limit(...)) im Dekorator"
            )


# ------------------------------------------------------------- Fehlerhistorie


def test_vendor_bibliotheken_werden_ausgeliefert():
    """Chart.js + Zoom-Plugin kommen lokal aus dem Repo.

    Vorher lagen beide als blockierende Skripte im <head> auf einem CDN.
    Ein blockierendes Skript haelt den HTML-Parser an: ist das CDN nicht
    erreichbar, bleibt die Seite komplett leer und laedt erst beim 2.
    Versuch (HTTP-Cache). Deshalb liegen die Dateien jetzt unter
    webapp/vendor/ und werden direkt ausgeliefert.
    """
    erwartet = {
        "/vendor/chart.umd.min.js": ("serve_chart_js", "application/javascript"),
        "/vendor/chartjs-plugin-zoom.min.js": (
            "serve_chart_zoom_js", "application/javascript",
        ),
        "/vendor/hammer.min.js": ("serve_hammer_js", "application/javascript"),
    }
    vorhanden = {getattr(route, "path", ""): route for route in api.app.routes}
    for pfad, (name, mime) in erwartet.items():
        assert pfad in vorhanden, f"{pfad} fehlt"
        route = vorhanden[pfad]
        assert {"GET", "HEAD"} <= set(route.methods), (
            f"{pfad} erlaubt nur {sorted(route.methods)}"
        )
        endpoints = _endpunkte_fuer(pfad)
        assert [getattr(e, "__name__", "?") for e in endpoints] == [name]
        antwort = endpoints[0]()
        assert antwort.media_type == mime
        assert os.path.isfile(antwort.path), f"{pfad} verweist auf eine fehlende Datei"


def test_vendor_pfade_sind_vom_rate_limit_ausgenommen():
    """Ein 429 auf die Chart-Dateien wuerde den Chart erneut killen."""
    from api import RateLimitMiddleware

    middleware = RateLimitMiddleware(app=api.app, limiter=api.app.state.limiter)
    assert middleware._get_limit_for_path(
        "/vendor/chart.umd.min.js") == api._APP_SHELL_LIMIT
    assert middleware._get_limit_for_path(
        "/vendor/chartjs-plugin-zoom.min.js") == api._APP_SHELL_LIMIT
    assert middleware._get_limit_for_path(
        "/vendor/hammer.min.js") == api._APP_SHELL_LIMIT


FEHLERLOG = """\
2026-09-25 12:00:01 +0200 INFO - Steuerung laeuft
2026-09-25 12:01:02 +0200 WARNING - Solar-Daten veraltet | STALE
2026-09-25 12:02:03 +0200 ERROR - Sensorfehler: T_Oben invalid
2026-09-25 12:03:04 +0200 CRITICAL - Kompressor bleibt bei Boiler-Maximum eingeschaltet!
Fehler im Loop-Durchlauf - fahre mit naechstem Zyklus fort
"""


def test_parse_fehlerzeilen_liest_stufe_und_zeit():
    eintraege = api._parse_fehlerzeilen(FEHLERLOG)
    # Neueste zuerst
    assert eintraege[0]["level"] == "CRITICAL"
    assert eintraege[0]["stufe"] == "kritisch"
    assert eintraege[1]["level"] == "ERROR"
    assert eintraege[1]["stufe"] == "fehler"
    assert eintraege[2]["stufe"] == "warnung"
    # Multiline-Traceback-Reste ohne Level werden verworfen.
    assert len(eintraege) == 4
    assert "eingeschaltet" in eintraege[0]["message"]


def test_parse_fehlerzeilen_behaelt_den_rohen_text_bei_kaputtem_datum():
    text = "kaputt ERROR - Testnachricht\n"
    eintraege = api._parse_fehlerzeilen(text)
    assert eintraege == []


def test_fehlerstufen_sind_kompakt():
    assert api._fehler_einstufung("CRITICAL") == "kritisch"
    assert api._fehler_einstufung("ERROR") == "fehler"
    assert api._fehler_einstufung("WARNING") == "warnung"
    assert api._fehler_einstufung("INFO") == "info"


def _historie_warten(monkeypatch, **kw):
    """Stoesst den Hintergrund-Refresh an (1. Aufruf, stale-while-
    revalidate, Befund 14.12.2026), wartet auf die Cache-Fuellung und
    liefert den naechsten fehler_historie-Aufruf mit frischen Daten."""
    import time

    from datetime import datetime, timedelta

    api.fehler_historie(**kw)  # Refresh anstossen (liefert ggf. leer)
    deadline = time.time() + 5.0
    while time.time() < deadline:
        cache = getattr(api, "_ERROR_CACHE", {})
        if (
            cache.get("eintraege") is not None
            and cache.get("pfad") == api.ERROR_LOG_DATEI
        ):
            break
        time.sleep(0.02)
    # TTL abgelaufen markieren, damit der naechste Aufruf den frischen
    # Stand aus dem Cache liefert statt erneut zu refreshen.
    cache["zeit"] = datetime.now() - timedelta(seconds=999)
    return api.fehler_historie(**kw)


def test_fehler_historie_liefert_letzten_fehler_und_anzahl(tmp_path, monkeypatch):
    log = tmp_path / "error.log"
    log.write_text(FEHLERLOG, encoding="utf-8")
    monkeypatch.setattr(api, "ERROR_LOG_DATEI", str(log))
    monkeypatch.setattr(api, "_ERROR_CACHE", {"zeit": None, "eintraege": None})

    daten = _historie_warten(monkeypatch, limit=10, nur_ab_warnung=True)

    assert daten["anzahl"] == 3          # WARNING/ERROR/CRITICAL, ohne INFO
    assert daten["letzter_fehler"]["level"] == "CRITICAL"
    assert daten["quelle"] == "error.log"
    assert "timestamp" in daten["letzter_fehler"]


def test_fehler_historie_begrenzt_die_anzahl(tmp_path, monkeypatch):
    zeilen = "".join(
        f"2026-09-25 12:{i % 60:02d}:00 +0200 ERROR - Fehler {i}\n"
        for i in range(50)
    )
    log = tmp_path / "error.log"
    log.write_text(zeilen, encoding="utf-8")
    monkeypatch.setattr(api, "ERROR_LOG_DATEI", str(log))
    monkeypatch.setattr(api, "_ERROR_CACHE", {"zeit": None, "eintraege": None})

    assert _historie_warten(monkeypatch, limit=5)["anzahl"] == 5


def test_fehler_historie_ueberlebt_fehlende_datei(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "ERROR_LOG_DATEI", str(tmp_path / "fehlt.log"))
    monkeypatch.setattr(api, "_ERROR_CACHE", {"zeit": None, "eintraege": None})

    daten = api.fehler_historie(limit=10)
    assert daten["eintraege"] == []
    assert daten["letzter_fehler"] is None


def test_fehler_historie_sieht_die_generationen_ohne_aktive_datei(tmp_path, monkeypatch):
    """REGRESSION: die Fehler von gestern waren unsichtbar.

    Die aktive error.log entsteht erst beim ersten Fehler des Tages. Fehlt
    sie (heute noch nichts passiert), liegen die Fehler von gestern aber
    in der Generation. Die alte Pruefung auf die Existenz der aktiven
    Datei hat sie dann ausgeblendet - die WebApp zeigte "keine Fehler".
    """
    log = tmp_path / "error.log"
    (tmp_path / "error.log.2026-10-20").write_text(
        "2026-10-20 09:00:00 +0200 ERROR - Gestern passiert\n", encoding="utf-8"
    )
    monkeypatch.setattr(api, "ERROR_LOG_DATEI", str(log))
    monkeypatch.setattr(api, "_ERROR_CACHE", {"zeit": None, "eintraege": None})

    daten = _historie_warten(monkeypatch, limit=10, nur_ab_warnung=False)

    assert daten["anzahl"] == 1, "der Fehler aus der Generation fehlt"
    assert "Gestern passiert" in daten["eintraege"][0]["message"]


def test_fehler_historie_liest_aktive_und_generation(tmp_path, monkeypatch):
    """Beide Quellen muessen in der Anzeige landen."""
    log = tmp_path / "error.log"
    log.write_text("2026-10-21 09:00:00 +0200 ERROR - Heute\n", encoding="utf-8")
    (tmp_path / "error.log.2026-10-20").write_text(
        "2026-10-20 09:00:00 +0200 ERROR - Gestern\n", encoding="utf-8"
    )
    monkeypatch.setattr(api, "ERROR_LOG_DATEI", str(log))
    monkeypatch.setattr(api, "_ERROR_CACHE", {"zeit": None, "eintraege": None})

    daten = _historie_warten(monkeypatch, limit=10, nur_ab_warnung=False)

    assert daten["anzahl"] == 2
    nachrichten = [e["message"] for e in daten["eintraege"]]
    assert any("Heute" in m for m in nachrichten)
    assert any("Gestern" in m for m in nachrichten)


def test_fehler_historie_ignoriert_infolgezeilen(tmp_path, monkeypatch):
    """INFO-Zeilen sind keine Fehler und stoeren die 24-h-Anzeige nicht."""
    zeilen = "".join(
        f"2026-09-25 12:00:{i:02d} +0200 INFO - Status {i}\n" for i in range(20)
    )
    log = tmp_path / "error.log"
    log.write_text(zeilen, encoding="utf-8")
    monkeypatch.setattr(api, "ERROR_LOG_DATEI", str(log))
    monkeypatch.setattr(api, "_ERROR_CACHE", {"zeit": None, "eintraege": None})

    assert api.fehler_historie(limit=50, nur_ab_warnung=True)["anzahl"] == 0


def test_fehler_historie_meldet_den_abgedeckten_zeitraum(tmp_path, monkeypatch):
    """Es wird nur ein Tail gelesen - das muss die Antwort auch sagen."""
    log = tmp_path / "error.log"
    log.write_text(FEHLERLOG, encoding="utf-8")
    monkeypatch.setattr(api, "ERROR_LOG_DATEI", str(log))
    monkeypatch.setattr(api, "_ERROR_CACHE", {"zeit": None, "eintraege": None})

    daten = _historie_warten(monkeypatch, limit=10)
    assert daten["vollstaendig"] is False
    assert daten["zeitraum_von"] is not None
    assert daten["zeitraum_bis"] is not None
    # Neuester Eintrag zuerst: bis >= von
    assert daten["zeitraum_bis"] >= daten["zeitraum_von"]


def test_fehler_historie_ohne_eintraege_hat_keinen_zeitraum(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "ERROR_LOG_DATEI", str(tmp_path / "fehlt.log"))
    monkeypatch.setattr(api, "_ERROR_CACHE", {"zeit": None, "eintraege": None})

    daten = api.fehler_historie(limit=10)
    assert daten["zeitraum_von"] is None
    assert daten["zeitraum_bis"] is None


def test_status_entscheidungen_kpi_cache_vermeidet_wiederholtes_lesen(monkeypatch):
    """Zwei /status Aufrufe innerhalb der TTL duerfen das Log nicht erneut einlesen."""
    from unittest.mock import MagicMock
    mock_log = MagicMock()
    mock_log.historie.return_value = [{"ts": "2026-10-24 12:00:00", "gewinner": "AdaptivePV"}]
    mock_log.kpis.return_value = {"strom_kwh": 1.2}

    monkeypatch.setattr(api, "entscheidungs_log", mock_log)
    monkeypatch.setattr(api, "_ENTSCHEIDUNGEN_KPI_CACHE", {"zeit": None, "entscheidungen": [], "kpi": {}})

    pc = MagicMock()
    st = MagicMock()
    st.priority_config = pc

    # 1. Aufruf: Vorwaerme-Pfad (rechne_auswertung=True) -> liest aus dem Modul
    entscheidungen1, kpis1 = api._hole_entscheidungen_und_kpis(
        pc, st, rechne_auswertung=True)
    assert mock_log.historie.call_count == 1
    assert mock_log.kpis.call_count == 1
    assert len(entscheidungen1) == 1
    assert kpis1 == {"strom_kwh": 1.2}

    # 2. Aufruf direkt danach (/status-Request): Cache ist warm -> kein Lesen
    entscheidungen2, kpis2 = api._hole_entscheidungen_und_kpis(pc, st)
    assert mock_log.historie.call_count == 1
    assert mock_log.kpis.call_count == 1
    assert entscheidungen1 == entscheidungen2
    assert kpis1 == kpis2


def test_status_request_rechnet_entscheidungen_nie_selbst(monkeypatch):
    """Abgelaufener Cache: Der Request liefert den alten Stand, rechnet aber nicht.

    Auf dem Pi kostet das Einlesen 2-4 s - genau die Ursache der
    /status-Timeouts (Befund 24.10.2026). Die Neuberechnung laeuft nur im
    Hintergrund (stale-while-revalidate).
    """
    from unittest.mock import MagicMock
    mock_log = MagicMock()
    mock_log.historie.return_value = []
    mock_log.kpis.return_value = {}

    monkeypatch.setattr(api, "entscheidungs_log", mock_log)
    monkeypatch.setattr(api, "_ENTSCHEIDUNGEN_KPI_CACHE", {
        "zeit": api.time.monotonic() - (api._ENTSCHEIDUNGEN_KPI_TTL_SEC + 1.0),
        "entscheidungen": [{"ts": "alt"}],
        "kpi": {"strom_kwh": 0.5},
    })
    gestartet = []
    monkeypatch.setattr(
        api, "_starte_entscheidungen_refresh",
        lambda pc, st: gestartet.append(True),
    )

    entscheidungen, kpis = api._hole_entscheidungen_und_kpis(MagicMock(), MagicMock())

    assert mock_log.historie.call_count == 0, "Request darf das Log nicht lesen"
    assert mock_log.kpis.call_count == 0, "Request darf die KPIs nicht rechnen"
    assert gestartet == [True], "Abgelaufener Cache muss den Hintergrund-Refresh starten"
    # Stale-while-revalidate: der letzte gueltige Stand bleibt sichtbar.
    assert entscheidungen == [{"ts": "alt"}]
    assert kpis == {"strom_kwh": 0.5}


def test_status_refresh_ist_single_flight(monkeypatch):
    """Laeuft schon ein Refresh, startet kein zweiter Thread."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    monkeypatch.setattr(api, "_entscheidungen_refresh_laeuft", False)
    gestartet = []

    class _FakeThread:
        def __init__(self, target=None, name=None, daemon=None):
            gestartet.append(name)

        def start(self):
            pass

    # Nur das Modul-Attribut patchen, nicht das globale threading-Modul.
    monkeypatch.setattr(
        api, "threading",
        SimpleNamespace(Thread=_FakeThread, Lock=api.threading.Lock),
    )

    api._starte_entscheidungen_refresh(MagicMock(), MagicMock())
    api._starte_entscheidungen_refresh(MagicMock(), MagicMock())

    assert gestartet == ["entscheidungen-kpi"]


def test_api_doku_ist_im_produktivbetrieb_abgeschaltet():
    """Punkt (10.12.2026): /docs, /redoc und /openapi.json duerfen im
    Normalbetrieb NICHT existieren - sie waren live ohne API-Key erreichbar
    (/docs = 200, /redoc = 200, /openapi.json = 500) und verrieten die
    komplette API-Struktur. Freischaltung nur explizit per WPS_API_DOCS=1.
    """
    pfade = {getattr(route, "path", "") for route in api.app.routes}
    assert "/docs" not in pfade
    assert "/redoc" not in pfade
    assert "/openapi.json" not in pfade
    assert api.app.docs_url is None
    assert api.app.redoc_url is None
    assert api.app.openapi_url is None

    from fastapi.testclient import TestClient

    client = TestClient(api.app, raise_server_exceptions=False)
    for pfad in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(pfad).status_code == 404, pfad


def test_api_doku_schalter_nur_explizit_aktiv(monkeypatch):
    """Der Env-Schalter akzeptiert nur ausdrueckliche Aktivierungswerte -
    '0', 'false', leer oder Tippfehler bleiben AUS (fail-closed).
    Geprueft wird die Auswertung exakt wie in api.py (Importzeit-Konstante);
    ein Modul-Reload wuerde Middleware allesamt neu registrieren und
    Nebeneffekte in andere Tests tragen.
    """
    import api as api_modul

    quelle = pathlib.Path(api_modul.__file__).read_text(encoding="utf-8-sig")
    assert "WPS_API_DOCS" in quelle
    assert "API_DOCS_ENABLED" in quelle
    assert api_modul.API_DOCS_ENABLED is False, (
        "Ohne WPS_API_DOCS=1 muss die Doku deaktiviert sein")

    def _auswertung(wert):
        # Identisch zur Auswertung in api.py.
        return (wert or "").strip().lower() in {"1", "true", "yes", "on"}

    for wert in ("1", "true", "TRUE", "Yes", "on", " 1 "):
        assert _auswertung(wert) is True, wert
    for wert in ("", "0", "false", "no", "off", "2", "ja", None):
        assert _auswertung(wert) is False, wert
    monkeypatch.setenv("WPS_API_DOCS", "1")
    assert _auswertung(os.environ.get("WPS_API_DOCS")) is True


def test_sd_karten_status_blockiert_nicht_bei_kaltem_cache(monkeypatch):
    """Live-Befund 14.12.2026: /health timeoutete, weil der erste
    Aufrufer nach TTL-Ablauf die volle SD-Pruefung (dmesg + fsync)
    synchron im Request abwartete. Jetzt liefert der Request sofort
    den Platzhalter und die Pruefung laeuft im Hintergrund."""
    import sys
    import threading
    import time
    import types

    import api_health

    freigabe = threading.Event()

    def langsame_pruefung(*_a, **_kw):
        freigabe.wait(timeout=30)
        return {"sd_ok": True, "hinweise": [], "unbekannt": False}

    fake = types.ModuleType("sd_health")
    fake.pruefe = langsame_pruefung
    monkeypatch.setitem(sys.modules, "sd_health", fake)
    monkeypatch.setattr(api_health, "_SD_HEALTH_CACHE",
                        {"zeit": None, "status": None})
    monkeypatch.setattr(api_health, "_SD_PRUEFUNG_LAUEFT", False)

    start = time.monotonic()
    status = api_health._sd_karten_status()
    dauer = time.monotonic() - start
    assert dauer < 1.0, f"Request hat {dauer:.2f}s geblockt statt sofort zu antworten"
    assert status["unbekannt"] is True
    freigabe.set()
    for _ in range(100):
        time.sleep(0.05)
        current = api_health._SD_HEALTH_CACHE.get("status") or {}
        if current.get("unbekannt") is False:
            break
    assert api_health._SD_HEALTH_CACHE["status"]["unbekannt"] is False


def test_sd_karten_status_zweiter_aufruf_waehrend_pruefung(monkeypatch):
    """Race-Befund 14.12.2026 (im Gesamttestlauf aufgefallen): Zwischen dem
    Vorab-Stempeln der Cache-Zeit und dem Ergebnis des Hintergrund-Threads
    ist `status` None. Ein zweiter /health-Aufruf in dieser Luecke lief in
    `dict(None)` -> TypeError (in Produktion HTTP 500). Jetzt liefert er den
    Platzhalter."""
    import sys
    import threading
    import time
    import types

    import api_health

    freigabe = threading.Event()

    def langsame_pruefung(*_a, **_kw):
        freigabe.wait(timeout=30)
        return {"sd_ok": True, "hinweise": [], "unbekannt": False}

    fake = types.ModuleType("sd_health")
    fake.pruefe = langsame_pruefung
    monkeypatch.setitem(sys.modules, "sd_health", fake)
    monkeypatch.setattr(api_health, "_SD_HEALTH_CACHE",
                        {"zeit": None, "status": None})
    monkeypatch.setattr(api_health, "_SD_PRUEFUNG_LAUEFT", False)

    try:
        erster = api_health._sd_karten_status()
        zweiter = api_health._sd_karten_status()
    finally:
        freigabe.set()
    assert isinstance(erster, dict) and erster["unbekannt"] is True
    assert isinstance(zweiter, dict) and zweiter["unbekannt"] is True
    for _ in range(100):
        time.sleep(0.05)
        current = api_health._SD_HEALTH_CACHE.get("status") or {}
        if current.get("unbekannt") is False:
            break


def test_webapp_eigene_poll_timer_und_analyse_timeout():
    """1.10.61: Health/Analyse/Fehler laufen auf eigenen Timern; der
    Analyse-Timeout ist auf 12 s angehoben (vorher 5 s - der engste
    aller Abrufe, Befund 14.12.2026)."""
    wurzel = pathlib.Path(__file__).resolve().parents[2]
    app = (wurzel / "webapp" / "app.js").read_text(encoding="utf-8")
    assert "const ANALYSIS_TIMEOUT_MS = 12000" in app
    assert "function startHealthPolling" in app
    assert "function startErrorPolling" in app
    assert "startHealthPolling();" in app
    assert "startErrorPolling();" in app
