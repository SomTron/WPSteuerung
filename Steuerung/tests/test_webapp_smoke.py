"""Laufzeit-Smoke-Test fuer die WebApp (app.js).

Die bisherigen WebApp-Tests pruefen nur Quelltext-Muster. Dieser Test fuehrt
app.js in Node mit einem DOM-Stub aus und faengt damit Lade-/Laufzeitfehler
(Syntax, top-level TypeError, fehlende Browser-Global) ab, BEVOR sie ins echte
System gelangen. Uebersprungen, wenn node nicht verfuegbar ist.
"""
import pathlib
import shutil
import subprocess

import pytest

WEBAPP = pathlib.Path(__file__).resolve().parent.parent.parent / "webapp"
SMOKE = WEBAPP / "test" / "smoke.mjs"


def test_app_js_laeuft_ohne_laufzeitfehler():
    node = shutil.which("node")
    if not node:
        pytest.skip("node nicht verfuegbar - Smoke-Test uebersprungen")
    assert SMOKE.exists(), f"Smoke-Test fehlt: {SMOKE}"
    res = subprocess.run(
        [node, str(SMOKE)],
        capture_output=True, text=True, timeout=60,
    )
    assert res.returncode == 0, (
        "app.js hat einen Lade-/Laufzeitfehler (Seite bliebe leer):\n"
        f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    )