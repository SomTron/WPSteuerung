"""P1b (Befund 11.12.2026): Nutzbares Warmwasser statt Einzelfuehler.

Live-Fall 04.12. 19:00 Uhr: oben 42,9 C, mitte 17,1 C, unten 16,6 C -
Fuehler-Ziel "oben erreicht" waere wahr, nutzbar aber nur ~30 l.
"""
import sys
from datetime import datetime, timedelta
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


def test_abend_etappe_untens_fuehler_ziel_bleibt_pflicht_trotz_volumen():
    """Befund 17.12.2026: 171 l nutzbar (>= 120 l) bei unten 28,8 C liess
    CalcStart-Abend "alle Etappenziele erreicht" melden - die WP blieb aus.
    Das Fuehler-Ziel (unten >= 42 C) ist Pflicht; das Volumen kommt dazu.
    """
    rh._ETAPPEN_CACHE.clear()
    temps = {"unten": 28.8, "mittig": 42.1, "oben": 42.7}
    etappe = CalcEtappeConfig(
        name="Abend", temperaturfuehler="unten", solltemperatur_c=42.0,
        nutzbares_volumen_l=120.0)
    stunden, erreichbar = rh._etappen_heizzeit_h(temps, etappe, monat=12)
    assert stunden > 1.0, (
        "unten 28,8 C darf trotz 171 l nutzbar nicht als Ziel erreicht gelten")
    assert erreichbar is True


def test_calcstart_abend_startet_bei_kaltem_unterem_fuehler():
    """Live-Fall 17.12.2026 17:45: Deployment-Config, Ziel 18:00.

    Oben 42,7 / Mitte 42,1 / Unten 28,8 C -> benoetigte Heizzeit 2,0 h >
    0,25 h Restzeit -> CalcStart-Abend muss EIN melden (statt "alle
    Etappenziele erreicht").
    """
    from json_config import WPSteuerungConfigManager
    from regel_calculated_start import evaluate_calculated_start

    mgr = WPSteuerungConfigManager()
    mgr.load_config()
    cfg = mgr.config
    abend = next(e for e in cfg.calculated_start.etappen if e.name == "Abend")
    rh._ETAPPEN_CACHE.clear()
    ergebnis = evaluate_calculated_start(
        cfg.calculated_start,
        {"unten": 28.8, "mitte": 42.1, "mittig": 42.1, "oben": 42.7},
        now_hour=17, now_minute=45,
        nachtsperre_start=cfg.sicherheit.nachtsperre_start,
        nachtsperre_ende=cfg.sicherheit.nachtsperre_ende,
        feedin_watt=-344.0,
        soc=15.0,
        solar_stale=True,
        pv_quelle_erlaubt=False,
        etappen_filter=["abend"],
        name_override="CalcStart-Abend",
        now_month=12,
        netz_fallback_ab_uhr_override=int(
            getattr(abend, "netz_fallback_ab_uhr", 16) or 16),
        boiler_max_fuehler=cfg.sicherheit.boiler_max_fuehler,
        boiler_volumen_l=cfg.boiler_modell.volumen_l,
        boiler_nutztemp_c=cfg.boiler_modell.nutztemp_c,
    )
    assert ergebnis.einschalten is True, ergebnis.grund
    assert "alle Etappenziele erreicht" not in ergebnis.grund


def test_boiler_modell_werte_aus_config():
    """Volumen/Nutztemp kommen aus der Config, nicht hart 300/40."""
    rh._ETAPPEN_CACHE.clear()
    temps = {"unten": 25.0, "mittig": 38.0, "oben": 46.0}
    etappe = CalcEtappeConfig(
        name="Mittag", temperaturfuehler="mitte", solltemperatur_c=40.0,
        nutzbares_volumen_l=150.0)
    # 300 l / 40 C: ~117 l nutzbar -> Bedarf. 200 l / 40 C: ~78 l.
    h300, _ = rh._etappen_heizzeit_h(
        temps, etappe, volumen_l=300.0, nutztemp_c=40.0)
    h200, _ = rh._etappen_heizzeit_h(
        temps, etappe, volumen_l=200.0, nutztemp_c=40.0)
    assert h300 > 0.0 and h200 > 0.0
    # Kleinere Kessel -> weniger Liter bei gleicher Schichtung ->
    # Ziel schwerer erreichbar (nie kuerzer). Diskrete 15-min-
    # Schritte: Gleichheit ist moeglich, "kuerzer" waere falsch.
    assert h200 >= h300
    # Cache-Trennung: gleicher Aufruf liefert denselben Wert.
    h300b, _ = rh._etappen_heizzeit_h(
        temps, etappe, volumen_l=300.0, nutztemp_c=40.0)
    assert h300b == h300


def test_deployment_mittag_volumen_150():
    import json
    from pathlib import Path as _P
    pfad = _P(__file__).resolve().parents[1] / "wp_steuerung_parameter.json"
    daten = json.loads(pfad.read_text(encoding="utf-8"))
    mittag = next(e for e in daten["calculated_start"]["etappen"]
                  if e["name"] == "Mittag")
    assert mittag.get("nutzbares_volumen_l") == 150.0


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


class TestBlindeZeiten:
    """Rueckwaerts lernen (12.12.2026): blinde Episoden getrennt zaehlen."""

    def test_sperre_19_uhr_ist_blind_nicht_tag(self, tmp_path):
        eng = _engine(tmp_path)
        now = datetime.now().replace(hour=19, minute=30, second=0, microsecond=0)
        eng._detect_komfort_verletzung(
            now, t_oben=38.0, nachtsperre_aktiv=True,
            temp_dict={"unten": 16.6, "mittig": 17.1, "oben": 38.0},
        )
        assert len(eng.data.komfort_verletzungen) == 0
        assert len(eng.data.komfort_blind_episoden) == 1
        assert eng.data.komfort_blind_episoden[0]["fenster"] == "Abend"
        assert eng.data.komfort_blind_episoden[0]["art"] == "sperre"

    def test_laufend_mittag_ist_blind_mittag(self, tmp_path):
        eng = _engine(tmp_path)
        now = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
        eng._detect_komfort_verletzung(
            now, t_oben=38.0, nachtsperre_aktiv=False,
            temp_dict={"unten": 30.0, "mittig": 35.0, "oben": 38.0},
            kompressor_ein=True,
        )
        assert len(eng.data.komfort_verletzungen) == 0
        assert len(eng.data.komfort_blind_episoden) == 1
        assert eng.data.komfort_blind_episoden[0]["fenster"] == "Mittag"
        assert eng.data.komfort_blind_episoden[0]["art"] == "laufend"

    def test_cooldown_eine_episode(self, tmp_path):
        eng = _engine(tmp_path)
        base = datetime.now().replace(hour=19, minute=30, second=0, microsecond=0)
        for m in range(10):
            eng._detect_komfort_verletzung(
                base + timedelta(minutes=m), t_oben=38.0,
                nachtsperre_aktiv=True,
                temp_dict={"unten": 16.6, "mittig": 17.1, "oben": 38.0},
            )
        assert len(eng.data.komfort_blind_episoden) == 1

    def test_bonus_ab_schwelle_und_deckel(self, tmp_path):
        eng = _engine(tmp_path)
        jetzt = datetime.now()
        def ep(fenster, tage=0):
            return {"ts": (jetzt - timedelta(days=tage)).isoformat(
                timespec="seconds"), "fenster": fenster, "art": "sperre",
                "oben_c": 38.0, "volumen_l": 10.0, "detail": "x"}
        eng.data.komfort_blind_episoden = [ep("Abend"), ep("Abend"), ep("Abend")]
        # 3 Episoden, Schwelle 3 -> 3*15 = 45 -> Deckel 30.
        assert eng.get_komfort_blind_bonus_min("Abend") == 30.0
        assert eng.get_komfort_blind_bonus_min("Mittag") == 0.0
        eng.data.komfort_blind_episoden = [ep("Abend")]
        assert eng.get_komfort_blind_bonus_min("Abend") == 0.0

    def test_deaktiviert_kein_bonus(self, tmp_path):
        eng = _engine(tmp_path)
        eng.data.config.comfort_blind_aktiv = False
        jetzt = datetime.now()
        eng.data.komfort_blind_episoden = [
            {"ts": jetzt.isoformat(timespec="seconds"), "fenster": "Abend",
             "art": "sperre", "oben_c": 38.0, "volumen_l": 10.0, "detail": "x"}
            for _ in range(5)
        ]
        assert eng.get_komfort_blind_bonus_min("Abend") == 0.0

    def test_startkorrektur_inkl_blind_bonus(self, tmp_path):
        eng = _engine(tmp_path)
        jetzt = datetime.now()
        eng.data.komfort_blind_episoden = [
            {"ts": (jetzt - timedelta(hours=i)).isoformat(timespec="seconds"),
             "fenster": "Abend", "art": "sperre", "oben_c": 38.0,
             "volumen_l": 10.0, "detail": "x"}
            for i in range(3)
        ]
        # EWMA 0 + Bonus 30 (3*15=45 -> Deckel 30), hart gedeckelt 45.
        assert eng.get_start_korrektur_min(0, "Abend") == pytest.approx(30.0)
        assert eng.get_start_korrektur_min(0, "Mittag") == pytest.approx(0.0)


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
