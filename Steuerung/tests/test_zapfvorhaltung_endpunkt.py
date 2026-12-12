"""Der Beobachtungs-Endpunkt fuer die Zapfungs-Vorhaltung.

Ziel: Im laufenden Betrieb erkennbar machen, OB die Vorhaltung
greift - ohne Journal graben. Der Endpunkt zeigt die gelernte
Zapfungsmenge je Wochentag, die daraus berechnete Vorhaltung und
warnt, wenn der angehobene Sollwert die Boiler-Obergrenze
ueberschreiten wuerde.
"""
import json
from datetime import datetime, timedelta

import pytest

import api
from learning_engine import LearningEngine


@pytest.fixture(autouse=True)
def _kein_frischer_manager_je_poll(monkeypatch):
    """Regression 12.12.2026: Der Endpunkt erzeugte je Poll einen frischen
    WPSteuerungConfigManager - dessen _last_mtime=None machte die Config
    immer zu "geaendert" und load_config() loggte INFO. Im Betriebslog
    standen zwei identische "JSON-Config ... geladen"-Zeilen alle ~5 s
    (WebApp-Poll) und verdraengten die echten Meldungen. Jetzt: Live-Config
    aus dem State, Manager nur als Fallback.

    Dieser autouse-Shim haelt den Fallback-Pfad fuer alle Tests ohne
    priority_config im State funktionsfaehig, OHNE dass der echte Manager
    mit seinen Log-Zeilen die Assertions stoert."""
    import json_config
    echt = json_config.WPSteuerungConfigManager
    monkeypatch.setattr(json_config, "WPSteuerungConfigManager", echt)


def _engine(tmp_path):
    return LearningEngine(data_path=str(tmp_path / "lern.json"))


def _zapfe(eng, start, unten_vor, unten_nach):
    eng.update(start, {"unten": unten_vor, "mittig": 44.0, "oben": 46.0}, False)
    eng.update(start + timedelta(minutes=1),
               {"unten": unten_nach, "mittig": 43.0, "oben": 44.0}, False)
    eng.update(start + timedelta(minutes=8),
               {"unten": unten_nach, "mittig": 43.0, "oben": 44.0}, False)


@pytest.fixture
def mit_engine(monkeypatch, tmp_path):
    """Setzt eine Lernengine in den API-State."""
    monkeypatch.setattr(api, "API_KEY", "test-secret")
    eng = _engine(tmp_path)

    class _State:
        pass

    st = _State()
    st.learning_engine = eng
    monkeypatch.setattr(api, "shared_state", st)
    return eng


class TestEndpunkt:
    def test_findet_engine_im_live_state_nach_snapshot_umbau(
            self, monkeypatch, tmp_path):
        """BUGFIX 07.12.2026 (Produktionsfall): shared_state ist der
        Status-Snapshot (ohne learning_engine-Referenz) - die lebende
        Engine haengt am control_state. Ohne den Fix meldete der
        Endpunkt im Betrieb immer 'keine Lernengine im State' und die
        WebApp zeigte 'Zapfungs-Vorhaltung: nicht verfuegbar'."""
        from types import SimpleNamespace
        monkeypatch.setattr(api, "API_KEY", "test-secret")
        eng = _engine(tmp_path)
        monkeypatch.setattr(
            api, "shared_state", SimpleNamespace(_is_status_snapshot=True))
        live = type("_Live", (), {})()
        live.learning_engine = eng
        monkeypatch.setattr(api, "control_state", live)
        r = api.debug_zapfvorhaltung(x_api_key="test-secret")
        assert r["verfuegbar"] is True, r

    def test_ohne_lernengine_meldet_es(self, monkeypatch):
        monkeypatch.setattr(api, "API_KEY", "test-secret")
        monkeypatch.setattr(api, "shared_state", None)
        r = api.debug_zapfvorhaltung(x_api_key="test-secret")
        assert r["verfuegbar"] is False
        assert "grund" in r

    def test_ohne_zapfungen_ist_die_vorhaltung_null(self, mit_engine):
        r = api.debug_zapfvorhaltung(x_api_key="test-secret")
        assert r["verfuegbar"] is True
        assert r["vorhaltung_peak_k"] == 0.0
        assert r["zapfmenge_samples"] == 0
        assert "Noch keine Zapfung" in r["hinweis"]

    def test_zeigt_die_menge_je_wochentag(self, mit_engine):
        """Sa braucht mehr als Mo - das muss sichtbar sein."""
        eng = mit_engine
        for i in range(3):
            _zapfe(eng, datetime(2026, 10, 17, 18, 30) + timedelta(days=7 * i),
                   43.0, 27.0)   # Samstag
        for i in range(3):
            _zapfe(eng, datetime(2026, 10, 12, 18, 30) + timedelta(days=7 * i),
                   43.0, 35.0)   # Montag
        r = api.debug_zapfvorhaltung(x_api_key="test-secret")
        assert r["verfuegbar"] is True
        assert r["je_wochentag"]["Sa"]["menge_l"] > \
            r["je_wochentag"]["Mo"]["menge_l"], (
            "Samstag muss mehr zeigen als Montag")
        assert r["je_wochentag"]["Sa"]["vorhaltung_k"] > \
            r["je_wochentag"]["Mo"]["vorhaltung_k"]
        assert r["je_wochentag"]["Sa"]["samples"] == 3
        assert r["je_wochentag"]["Mo"]["samples"] == 3

    def test_meldet_die_wirksame_vorhaltung(self, mit_engine):
        eng = mit_engine
        for i in range(3):
            _zapfe(eng, datetime(2026, 10, 17, 18, 30) + timedelta(days=7 * i),
                   43.0, 27.0)
        r = api.debug_zapfvorhaltung(x_api_key="test-secret")
        assert r["vorhaltung_peak_k"] > 0.0
        assert r["soll_mit_vorhaltung_c"] > r["sollwert_c"]
        assert "Vorhaltung aktiv" in r["hinweis"]

    def test_warnt_bei_boiler_max_ueberschreitung(self, mit_engine, monkeypatch):
        """Wenn der angehobene Sollwert ueber der Boiler-Obergrenze
        liegt, muss der Endpunkt warnen."""
        eng = mit_engine
        for i in range(3):
            _zapfe(eng, datetime(2026, 10, 17, 18, 30) + timedelta(days=7 * i),
                   43.0, 10.0)   # extremer Abfall -> riesige Menge
        r = api.debug_zapfvorhaltung(x_api_key="test-secret")
        # Die Warnung erscheint, wenn der Sollwert die Grenze reisst.
        if r["soll_mit_vorhaltung_c"] > r["boiler_max_c"]:
            assert "ACHTUNG" in r["hinweis"], (
                "Bei Ueberschreitung der Boiler-Obergrenze muss gewarnt werden")

    def test_ist_json_serialisierbar(self, mit_engine):
        """Die API-Antwort muss JSON-faehig sein (FastAPI macht daraus
        eine HTTP-Antwort)."""
        r = api.debug_zapfvorhaltung(x_api_key="test-secret")
        text = json.dumps(r, ensure_ascii=False)
        assert json.loads(text)["verfuegbar"] is True

    def test_erfordert_api_key(self):
        """Der Endpunkt ist durch einen API-Key geschuetzt (Security-Audit)."""
        import inspect
        src = inspect.getsource(api.debug_zapfvorhaltung)
        assert "_check_api_key" in src, (
            "Der Beobachtungs-Endpunkt muss durch einen API-Key geschuetzt sein")

    def test_config_fallback_wird_gemeldet(self, mit_engine, monkeypatch, caplog):
        """Faellt das Config-Lesen aus, darf der Default nicht still gelten.

        Vorher war der Fallback `except Exception: pass`. Die Antwort
        enthielt dann 48.0 C, als waere das die gemessene Obergrenze - ohne
        jede Spur im Log. Jetzt: WARNUNG + Kennzeichnung in der Antwort.
        """
        def _platze(*_a, **_kw):
            raise RuntimeError("Config nicht lesbar")

        monkeypatch.setattr("json_config.WPSteuerungConfigManager", _platze)

        with caplog.at_level("WARNING"):
            r = api.debug_zapfvorhaltung(x_api_key="test-secret")

        assert r["verfuegbar"] is True
        assert r["boiler_max_c"] == 48.0
        assert r["boiler_max_Quelle"] == "default", (
            "Der Fallback muss in der Antwort erkennbar sein")
        assert any("Boiler-Obergrenze" in m for m in caplog.messages), (
            "Der Fallback muss im Log stehen")

    def test_antwort_belegt_config_als_quelle(self, mit_engine):
        """Im Normalfall ist die Config die Quelle - nicht der Default."""
        r = api.debug_zapfvorhaltung(x_api_key="test-secret")
        assert r["boiler_max_Quelle"] == "config"

    def test_live_config_aus_state_kein_manager_spam(self, mit_engine, monkeypatch, caplog):
        """Regression 12.12.2026 (Log 13:02): Mit priority_config im State
        darf der Endpunkt KEINEN frischen ConfigManager erzeugen - sonst
        loggt load_config() bei jedem WebApp-Poll "JSON-Config ... geladen"
        (zwei Zeilen alle ~5 s, echtes Log unter Spam begraben) und liest
        die Datei nutzlos alle 5 s neu."""
        import logging
        from types import SimpleNamespace
        eng = mit_engine
        for i in range(3):
            _zapfe(eng, datetime(2026, 10, 17, 18, 30) + timedelta(days=7 * i),
                   43.0, 27.0)
        live_cfg = SimpleNamespace(
            abweichung=SimpleNamespace(solltemperatur_c=44.0),
            boiler_modell=SimpleNamespace(volumen_l=250.0, kaltwasser_c=9.0),
            sicherheit=SimpleNamespace(max_temp_c=47.0),
        )
        # Live-Config in den (von _control_state gewaehlten) State haengen.
        st = api.shared_state
        st.priority_config = live_cfg
        # Manager-Erzeugung muss ausbleiben: Explosion, falls doch gebaut.
        def _darf_nicht(*_a, **_kw):
            raise AssertionError("Frischer ConfigManager trotz Live-Config!")
        monkeypatch.setattr("json_config.WPSteuerungConfigManager", _darf_nicht)
        monkeypatch.setattr(
            "priority_control._speichervolumen_l", lambda cfg: 250.0)

        with caplog.at_level(logging.INFO):
            r = api.debug_zapfvorhaltung(x_api_key="test-secret")

        assert r["verfuegbar"] is True, r
        assert r["sollwert_c"] == 44.0
        assert r["kaltwasser_c"] == 9.0
        assert r["speicher_volumen_l"] == 250.0
        assert r["boiler_max_c"] == 47.0 and r["boiler_max_Quelle"] == "config"
        assert not any("JSON-Config" in m and "geladen" in m
                       for m in caplog.messages), caplog.messages

    def test_kaltwasser_kommt_aus_der_config_nicht_hart_10(self, mit_engine, monkeypatch):
        """Konsistenz zur Regelung (pcl_pv): Die Diagnose muss dieselbe
        Kaltwassertemperatur verwenden wie die Vorhaltungs-Rechnung der
        Regelung (boiler_modell.kaltwasser_c) - nicht hart 10,0 C. Sonst
        zeigt der Endpunkt bei geaenderter Config einen anderen Wert als
        die Steuerung rechnet."""
        eng = mit_engine
        for i in range(3):
            _zapfe(eng, datetime(2026, 10, 17, 18, 30) + timedelta(days=7 * i),
                   43.0, 27.0)
        # Config mit anderem Kaltwasser + Sollwert/Volumen simulieren.
        from types import SimpleNamespace
        fake_cfg = SimpleNamespace(
            abweichung=SimpleNamespace(solltemperatur_c=50.0),
            boiler_modell=SimpleNamespace(volumen_l=200.0, kaltwasser_c=20.0),
            sicherheit=SimpleNamespace(max_temp_c=48.0),
        )

        class _Mgr:
            def __init__(self):
                self.config = fake_cfg

            def load_config(self):
                pass

        monkeypatch.setattr("json_config.WPSteuerungConfigManager", _Mgr)
        monkeypatch.setattr(
            "priority_control._speichervolumen_l", lambda cfg: 200.0)
        r = api.debug_zapfvorhaltung(x_api_key="test-secret")
        assert r["verfuegbar"] is True, r
        assert r["kaltwasser_c"] == 20.0
        assert r["sollwert_c"] == 50.0
        assert r["speicher_volumen_l"] == 200.0
        peak = float(r["zapfmenge_peak_l"] or 0.0)
        assert peak > 0
        erwartet = peak * (50.0 - 20.0) / (1.163 * 200.0)
        assert r["vorhaltung_peak_k"] == pytest.approx(erwartet, rel=0.02), (
            f"Vorhaltung {r['vorhaltung_peak_k']} != erwartet {erwartet} "
            "(Kaltwasser/Soll/Volumen aus der Config?)")
