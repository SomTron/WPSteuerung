"""Regression: Alte Fehlerlog-Refreshes duerfen keinen neuen Cache ueberschreiben."""
import os
import sys

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import api  # noqa: E402
import api_health  # noqa: E402


def _eintrag(marke):
    return {
        "timestamp": marke,
        "level": "ERROR",
        "stufe": "fehler",
        "message": marke,
    }


def test_alter_refresh_ueberschreibt_neuen_cache_nicht(monkeypatch):
    jobs = []

    class FakeThread:
        def __init__(self, target, name, daemon):
            self.target = target

        def start(self):
            jobs.append(self.target)

    monkeypatch.setattr(api_health._threading, "Thread", FakeThread)
    monkeypatch.setattr(api_health, "_ERROR_REFRESH_LAUEFT", False)
    monkeypatch.setattr(api_health, "_ERROR_REFRESH_GENERATION", 0)
    monkeypatch.setattr(api_health, "_ERROR_REFRESH_CACHE", None)
    monkeypatch.setattr(api_health, "_ERROR_REFRESH_PFAD", None)
    monkeypatch.setattr(api, "_ERROR_CACHE", {"zeit": None, "eintraege": None})
    monkeypatch.setattr(api, "ERROR_LOG_DATEI", "alt.log")
    monkeypatch.setattr(
        api_health, "_read_error_tail", lambda pfad=None: [_eintrag(pfad or "alt")]
    )

    api_health._fehler_refresh_starten()
    assert len(jobs) == 1
    # Unveraenderter Kontext: weiterhin nur ein Job.
    api_health._fehler_refresh_starten()
    assert len(jobs) == 1

    # Cache und Pfad wechseln waehrend der alte Job noch offen ist.
    monkeypatch.setattr(api, "_ERROR_CACHE", {"zeit": None, "eintraege": None})
    monkeypatch.setattr(api, "ERROR_LOG_DATEI", "neu.log")
    api_health._fehler_refresh_starten()
    assert len(jobs) == 2

    jobs[1]()  # neuer Job schreibt "neu.log"
    assert api._ERROR_CACHE["pfad"] == "neu.log"
    jobs[0]()  # alter Job darf nichts mehr ueberschreiben
    assert api._ERROR_CACHE["pfad"] == "neu.log"
    assert api._ERROR_CACHE["eintraege"][0]["message"] == "neu.log"
