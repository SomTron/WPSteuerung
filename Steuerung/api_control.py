"""Router fuer Config, Control, Command und Config-Export (Router-Split).

Gemeinsamer Zustand (shared_state, control_funcs, _control_state, _check_api_key,
_redact_config, limiter) wird zur Laufzeit ueber ``api.<name>`` gelesen, damit
die ``monkeypatch.setattr(api, ...)``-Tests wirksam bleiben.
"""
import logging
import math
from typing import Optional

from fastapi import APIRouter, Header, HTTPException

import api
from modi import setze_modus

router = APIRouter()

# Hinweis Rate-Limiting (Befund 17.12.2026): Hier stand bisher
# `dependencies=[Depends(api.limiter.limit("10/minute"))]`. `Limiter.limit()`
# liefert aber einen Funktions-Decorator (`inner(func)`), kein
# Dependency-Callable: FastAPI hielt `func` fuer einen Pflicht-Query-Parameter
# und beantwortete JEDEN echten HTTP-POST auf /control, /config, /command
# (und GET /config/export) mit HTTP 422 ("query.func Field required").
# In der WebApp kamen Kompressor-Ein/Aus und Bademodus deshalb nie an - die
# Tests riefen die Endpunkte direkt auf und sahen die 422 nie.
# Das Limit wird vollstaendig von der eigenen RateLimitMiddleware in api.py
# durchgesetzt (10/min fuer /control, /command, /config; 30/min fuer
# /config/export; eigener Zaehler je API-Key) - siehe
# tests/test_rate_limit_middleware.py. Deshalb hier keine slowapi-Dependency
# mehr (sie waere ohnehin eine Doppelzaehlung mit der Middleware).


@router.post("/config")
def update_config(
    config: "api.ConfigUpdate",
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
):
    api._check_api_key(x_api_key)
    state = api._control_state()
    if not state:
        raise HTTPException(status_code=503, detail="System not initialized")

    section_obj = getattr(state.config, config.section, None)
    if not section_obj:
        raise HTTPException(status_code=404, detail=f"Section {config.section} not found")

    if not hasattr(section_obj, config.key):
        raise HTTPException(status_code=404, detail=f"Key {config.key} not found in section {config.section}")

    try:
        current_value = getattr(section_obj, config.key)
        new_value = config.value

        if isinstance(current_value, bool):
            if config.value.strip().lower() not in {"true", "false", "1", "0"}:
                raise ValueError("Boolean muss true/false oder 1/0 sein")
            new_value = config.value.strip().lower() in {"true", "1"}
        elif isinstance(current_value, int):
            new_value = int(config.value)
        elif isinstance(current_value, float):
            new_value = float(config.value)
            if not math.isfinite(new_value):
                raise ValueError("Wert muss endlich sein")

        setattr(section_obj, config.key, new_value)
    except ValueError as e:
        logging.warning(
            "Ungültiger Wert für %s.%s: %s",
            config.section, config.key, e, exc_info=True,
        )
        raise HTTPException(
            status_code=400,
            detail=f"Invalid value for {config.key}",
        ) from e

    return {
        "status": "success",
        "persisted": False,
        "message": f"Updated {config.section}.{config.key} to {new_value} (nur für diese Laufzeit)",
    }


@router.post("/control")
async def control_system(
    cmd: "api.ControlCommand",
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
):
    api._check_api_key(x_api_key)
    state = api._control_state()
    if not state:
        raise HTTPException(status_code=503, detail="System not initialized")

    if cmd.command == "set_mode":
        enqueue = (api.control_funcs or {}).get("enqueue_control")
        if enqueue is not None:
            try:
                enqueue(cmd.command, cmd.params or {})
            except RuntimeError as exc:
                raise HTTPException(status_code=429, detail=str(exc)) from exc
            return {"status": "queued", "message": f"{cmd.params['mode']} queued"}
        mode = cmd.params["mode"]
        active = cmd.params["active"]
        if not setze_modus(state, mode, active):
            raise HTTPException(status_code=422, detail="Unbekannter Modus")
        return {"status": "success", "message": f"{mode} set to {active}"}

    if not api.control_funcs:
        raise HTTPException(status_code=503, detail="System not initialized")

    enqueue = api.control_funcs.get("enqueue_control")
    if enqueue is not None:
        try:
            enqueue(cmd.command, cmd.params or {})
        except RuntimeError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        return {"status": "queued", "message": f"{cmd.command} queued for main loop"}

    if "set_kompressor" not in api.control_funcs:
        raise HTTPException(status_code=503, detail="Control function not available")
    await api.control_funcs["set_kompressor"](
        state, cmd.command == "force_on", force=True,
        end_grund="api_manuell" if cmd.command == "force_off" else None,
    )
    return {"status": "success", "message": f"{cmd.command} accepted"}


@router.get("/config/export")
def export_config(
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
):
    """Exportkonfiguration ohne Secrets."""
    api._check_api_key(x_api_key)
    state = api._control_state()
    if not state:
        raise HTTPException(status_code=503, detail="System not initialized")

    try:
        return {
            "config_ini": api._redact_config(
                state.config.model_dump()
                if hasattr(state.config, "model_dump") else {}
            ),
            "priority_config": api._redact_config(
                state.priority_config.model_dump()
                if hasattr(state.priority_config, "model_dump") else {}
            ),
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Konfiguration konnte nicht exportiert werden") from exc


@router.post("/command")
async def handle_command(
    cmd: "api.ControlCommand",
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
):
    """Legacy-Kommandoroute; für set_mode bleibt /control kanonisch."""
    api._check_api_key(x_api_key)
    if not api._control_state():
        raise HTTPException(status_code=503, detail="System not initialized")

    if cmd.command == "set_mode":
        return await control_system(cmd, x_api_key)

    raise HTTPException(status_code=400, detail="Unknown command")