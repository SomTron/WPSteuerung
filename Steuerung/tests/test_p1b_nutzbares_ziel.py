"""P1b (Befund 11.12.2026): Nutzbares Warmwasser statt Einzelfuehler.

Live-Fall 04.12. 19:00 Uhr: oben 42,9 C, mitte 17,1 C, unten 16,6 C -
Fuehler-Ziel "oben erreicht" waere wahr, nutzbar aber nur ~30 l.
"""
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from learning_engine import LearningEngine  # noqa: E402
from json_config import CalcEtappeConfig, CalculatedStartConfig  # noqa: E402
import regel_helpers as rh  # noqa: E402


# ── Etappe: nutzbares Volumen als Ziel ───────────────────────────────────

def test_etappe_mit_nutzvolumen_plant_laenger_als_oben_heiss():
    """Geschichtet kalt unten: Volumen-Ziel braucht Heizzeit, oben-Ziel nicht."""
    rh._ETAPPEN_CACHE.clear()
    temps = {"unten": 16.6, "mittig": 17.1, "oben": 42.9}
    etappe_oben = CalcEtappeConfig(
        name="Abend", temperaturfuehler="oben", solltemperatur_c=40.0)
    etappe_vol = CalcEtappeConfig(
        name="Abend", temperaturfuehler="oben", solltemperatur_c=40.0,
        nutzbares_volumen_l=120.0)
    stunden_oben, erreichbar_oben = rh._etappen_heizzeit_h(temps, etappe_oben)
    stunden_vol, _ = rh._etappen_heizzeit_h(temps, etappe_vol)
    # Oben ist schon >= 40 C -> 0 h. Volumen-Ziel (<120 l nutzbar) braucht Zeit.
    assert stunden_oben == 0.0 and erreichbar_oben is True
    assert stunden_vol > 0.0


def test_etappe_ohne_nutzvolumen_unveraendert():
    """Ohne nutzbares_volumen_l bleibt das Fuehler-Ziel massgeblich."""
    rh._ETAPPEN_CACHE.clear()
    temps = {"unten": 30.0, "mittig": 35.0, "oben": 42.0}
    etappe = CalcEtappeConfig(
        name="Abend", temperaturfuehler="unten", solltemperatur_c=42.0)
    stunden, _ = rh._etappen_heizzeit_h(temps, etappe)
    assert stunden > 0.0  # unten noch nicht auf Soll


def test_config_nutzvolumen_validierung():
    with pytest.raises(ValueError):
        CalcEtappeConfig(name="Abend", nutzbares_volumen_l=-5.0)
    cfg = CalculatedStartConfig(
        etappen=[CalcEtappeConfig(name="Abend", nutzbares_volumen_l=120.0)])
    assert cfg.etappen[0].nutzbares_volumen_l == 120.0


# ── Komfortverletzung: nutzbares Volumen statt nur oben ─────────────────

def _engine(tmp_path):
    return LearningEngine(data_path=str(tmp_path / "lern.json"))


def test_verletzung_trotz_warmem_oben(tmp_path):
    """oben 42,9 C warm, aber nutzbar praktisch leer -> Verletzung."""
    eng = _engine(tmp_path)
    now = datetime.now().replace(hour=19, minute=0, second=0, microsecond=0)
    eng._detect_komfort_verletzung(
        now, t_oben=42.9, nachtsperre_aktiv=False,
        temp_dict={"unten": 16.6, "mittig": 17.1, "oben": 42.9},
    )
    assert len(eng.data.komfort_verletzungen) == 1


def test_keine_verletzung_bei_volem_speicher(tmp_path):
    """Alles warm -> kein Ereignis, auch mit temp_dict."""
    eng = _engine(tmp_path)
    now = datetime.now().replace(hour=19, minute=0, second=0, microsecond=0)
    eng._detect_komfort_verletzung(
        now, t_oben=48.0, nachtsperre_aktiv=False,
        temp_dict={"unten": 44.0, "mittig": 46.0, "oben": 48.0},
    )
    assert len(eng.data.komfort_verletzungen) == 0


def test_rueckfall_ohne_temp_dict(tmp_path):
    """Ohne temp_dict gilt weiter die alte oben-Logik."""
    eng = _engine(tmp_path)
    now = datetime.now().replace(hour=19, minute=0, second=0, microsecond=0)
    eng._detect_komfort_verletzung(now, t_oben=38.5, nachtsperre_aktiv=False)
    assert len(eng.data.komfort_verletzungen) == 1
    eng2 = _engine(tmp_path + "x") if False else LearningEngine(
        data_path=str(tmp_path / "lern2.json"))
    eng2._detect_komfort_verletzung(
        now, t_oben=41.0, nachtsperre_aktiv=False)
    assert len(eng2.data.komfort_verletzungen) == 0
