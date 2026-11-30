"""Regressionstest: main.py muss auch als Skript (`python main.py`) importierbar sein.

Befund 30.11.2026: Die ausgelagerten Module (main_state_io, main_phases,
main_diagnose) machen `import main`. Beim Start als Skript heisst das Modul
`__main__` - ohne Alias wurde main.py ein zweites Mal geladen und scheiterte
mit ImportError (nur im Journal, nichts im Programmlog). Die uebrigen Tests
importieren `main` als normales Modul und sehen den Fehler nicht.
"""
import os
import subprocess
import sys
import textwrap

STEUERUNG = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def test_main_als_skript_laedt_ohne_importfehler():
    # Fuehrt main.py unter dem Namen __main__ aus, aber ohne den
    # Start-Block: wir pruefen nur, dass alle Importe (inkl. der
    # zirkulaeren `import main` der Helfer-Module) durchlaufen und
    # `main` und `__main__` dasselbe Modul sind.
    code = textwrap.dedent(
        """
        import sys
        src = open("main.py", encoding="utf-8").read()
        marker = 'if __name__ == "__main__":\\n    signal.signal'
        assert marker in src
        src = src.split(marker)[0]
        mod = type(sys)("__main__")
        mod.__file__ = "main.py"
        sys.modules["__main__"] = mod
        exec(compile(src, "main.py", "exec"), mod.__dict__)
        assert sys.modules["main"] is mod, "main-Alias fehlt"
        import main_state_io, main_phases, main_diagnose
        assert main_state_io.main is mod
        assert main_phases.main is mod
        assert main_diagnose.main is mod
        print("OK")
        """
    )
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    ergebnis = subprocess.run(
        [sys.executable, "-c", code],
        cwd=STEUERUNG, env=env, capture_output=True, text=True, timeout=120,
    )
    assert ergebnis.returncode == 0, ergebnis.stderr[-2000:]
    assert "OK" in ergebnis.stdout
