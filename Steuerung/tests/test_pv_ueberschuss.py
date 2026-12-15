# -*- coding: utf-8 -*-
"""PV-Ueberschuss-Regel: Eigenverbrauch ab einstellbarer Einspeisung.

Nutzerwunsch 10.11.2026: Der Speicher soll PV-Ueberschuss verheizen, auch wenn
keine Zapf-Etappe (CalcStart) ansteht. Anders als ``Einspeisung`` (Netzlimit
7500 W) und ``PV_mitte``/``PV_unten`` (PV-Erzeugung) misst diese Regel die
EINSPEISUNG (feedinpower) - den echten Ueberschuss nach Hausverbrauch und
Batterieladung.
"""
import os
import sys

import pytest
from pydantic import ValidationError

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from json_config import PVUeberschussConfig  # noqa: E402
from learning_engine import LearningEngine  # noqa: E402
from regel_pv_ueberschuss import evaluate_pv_ueberschuss  # noqa: E402

TEMPS = {"unten": 35.0, "mittig": 40.0, "oben": 45.0}


def _cfg(**kw):
    return PVUeberschussConfig(**kw)


def _eval(cfg=None, feedin=0.0, temps=None, kompressor=False, stunde=13,
          battery=None, start_regel=None):
    return evaluate_pv_ueberschuss(
        cfg or _cfg(), temps or dict(TEMPS), feedin, kompressor, stunde, 19, 8,
        battery_power=battery, lauf_start_regel=start_regel,
    )


def test_start_ab_500_w_einspeisung():
    """Die Auslegung: ab 500 W Ueberschuss heizen."""
    e = _eval(feedin=500.0)
    assert e.name == "PV_Ueberschuss"
    assert e.einschalten is True, e.grund
    assert "500W" in e.grund or "500 W" in e.grund, e.grund


def test_kein_start_unter_der_schwelle():
    e = _eval(feedin=499.0)
    assert e.einschalten is None, e.grund
    assert e.reason_code == "pv_unterbrechung"


def test_nachtsperre_blockiert_standardmaessig():
    e = _eval(feedin=2000.0, stunde=22)
    assert e.aktiv is False
    assert e.einschalten is None
    assert "Nachtsperre" in e.grund


def test_nachtsperre_kann_ueberschrieben_werden():
    e = _eval(_cfg(nachtsperre_ueberschreiben=True), feedin=2000.0, stunde=22)
    assert e.aktiv is True
    assert e.einschalten is True, e.grund


def test_aus_bei_ausschaltgrenze():
    e = _eval(feedin=3000.0, temps={"unten": 48.0, "mittig": 50.0, "oben": 52.0})
    assert e.einschalten is False, e.grund
    assert "48.0C" in e.grund


def test_kein_start_wenn_speicher_oben_voll():
    """Der Regelfuehler ist 'unten' - oben >= 55 C darf nicht gestartet werden."""
    e = _eval(feedin=3000.0, temps={"unten": 35.0, "mittig": 50.0, "oben": 56.0})
    assert e.einschalten is None, e.grund
    assert "oben 56.0C" in e.grund


def test_oben_voll_beendet_einen_laufenden_zyklus():
    e = _eval(feedin=3000.0, temps={"unten": 40.0, "mittig": 50.0, "oben": 56.0},
              kompressor=True)
    assert e.einschalten is False, e.grund


def test_weiterlauf_solange_kein_netzbezug():
    """weiterlauf_ab_watt=0: Ein EIGENER laufender Zyklus bleibt an."""
    e = _eval(feedin=0.0, kompressor=True, start_regel="PV_Ueberschuss")
    assert e.einschalten is True, e.grund
    assert "Weiterlauf" in e.grund
    assert "eigener Lauf" in e.grund


def test_weiterlauf_nur_fuer_eigenen_lauf():
    """BEFUND 10.11.2026, 17:59: Modus 'PV_Ueberschuss' ohne PV-Strom.

    Die Regel hat einen fremden Netz-Notfallstart (CalcStart-Abend) als
    'Weiterlauf' uebernommen, weil `weiterlauf_ab_watt = 0` jede Einspeisung
    >= 0 W akzeptiert. Jetzt laeuft sie nur eigene Zyklen weiter.
    """
    e = _eval(feedin=0.0, kompressor=True, start_regel="CalcStart-Abend")
    assert e.einschalten is None, e.grund
    assert "kein Uebernehmen" in e.grund
    assert "CalcStart-Abend" in e.grund


def test_weiterlauf_ohne_startregel_nicht():
    """Unbekannter Startgrund -> kein Uebernehmen."""
    e = _eval(feedin=0.0, kompressor=True, start_regel=None)
    assert e.einschalten is None, e.grund


def test_einschaltgrenze_verhindert_kurzlauf():
    """Bei unten 44 C lohnt kein Start mehr (Ziel 48, Boiler-Max)."""
    e = _eval(feedin=3000.0, temps={"unten": 44.0, "mittig": 45.0, "oben": 46.0})
    assert e.einschalten is None, e.grund
    assert "Einschaltgrenze" in e.grund


def test_legionellenfahrt_hebt_die_ausschaltgrenze():
    e = evaluate_pv_ueberschuss(
        _cfg(), {"unten": 50.0, "mittig": 52.0, "oben": 55.0}, 3000.0, False,
        13, 19, 8, legionellen_aktiv=True, legionellen_ziel_c=60.0,
    )
    assert e.einschalten is True, e.grund


def test_sensor_fehlt_macht_die_regel_inaktiv():
    e = evaluate_pv_ueberschuss(
        _cfg(), {"mittig": 40.0}, 3000.0, False, 13, 19, 8,
    )
    assert e.aktiv is False
    assert "nicht verfuegbar" in e.grund


def test_inaktive_regel_heisst_inaktiv():
    e = _eval(_cfg(aktiv=False), feedin=5000.0)
    assert e.aktiv is False
    assert "inaktiv" in e.grund


def test_name_aktiviert_die_kurze_pv_mindestlaufzeit():
    """PV_-Praefix -> _ist_pv_gesteuerter_lauf -> pv_min_laufzeit_minuten."""
    import priority_control_logic as pcl

    assert pcl._ist_pv_gesteuerter_lauf("PV_Ueberschuss", None) is True


def test_projektkonfiguration_ist_aktiv_und_bei_500_w():
    import json

    pfad = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "wp_steuerung_parameter.json",
    )
    with open(pfad, encoding="utf-8") as f:
        daten = json.load(f)
    sektion = daten.get("pv_ueberschuss", {})
    assert sektion.get("aktiv") is True, "PV-Ueberschuss-Regel muss aktiv sein"
    assert float(sektion.get("einspeisung_min_watt", 0)) == 500.0
    assert float(sektion.get("einspeisung_min_watt_sommer", 0)) == 5000.0
    assert sektion.get("nachtsperre_ueberschreiben") is False


# --- Saison: Winter 500 W, Sommer 5000 W (Nutzerwunsch 10.11.2026) ---------

def test_sommer_modus_hebt_die_einschaltschwelle():
    """Im Sommer-Modus startet PV_Ueberschuss erst bei 5000 W Einspeisung.

    Hintergrund: Im Winter ist jeder Ueberschuss wertvoll. Im Sommer waere der
    Speicher bei 500 W schon am Vormittag voll, kuehlte bis zum Abend aus und
    die Einspeisung muesste gar nicht begrenzt werden (Netzlimit 7500 W).
    """
    import priority_control_logic as pcl
    from json_config import WPSteuerungConfig

    cfg = WPSteuerungConfig()
    cfg.pv_ueberschuss = PVUeberschussConfig(
        einspeisung_min_watt=500.0,
        einspeisung_min_watt_sommer=5000.0,
        einschalten_bei_c=43.0,
        ausschalten_bei_c=48.0,
    )
    pcl.wende_sommer_offset_an(cfg)
    assert cfg.pv_ueberschuss.einspeisung_min_watt == 5000.0
    # Temperaturgrenzen wie bei den PV-Regeln abgesenkt (Offset -2 K).
    assert cfg.pv_ueberschuss.ausschalten_bei_c == 46.0
    assert cfg.pv_ueberschuss.einschalten_bei_c == 41.0


def test_ohne_sommer_schwelle_bleibt_der_winterwert():
    """0 = im Sommer gilt dieselbe Schwelle wie im Winter (altes Verhalten)."""
    import priority_control_logic as pcl
    from json_config import WPSteuerungConfig

    cfg = WPSteuerungConfig()
    cfg.pv_ueberschuss = PVUeberschussConfig(
        einspeisung_min_watt=500.0,
        einspeisung_min_watt_sommer=0.0,
    )
    pcl.wende_sommer_offset_an(cfg)
    assert cfg.pv_ueberschuss.einspeisung_min_watt == 500.0


def test_sommer_schwelle_kleiner_als_winter_wird_abgelehnt():
    # Pydantic-Model-Validator: ValueError wird zu ValidationError.
    # Der blinde pytest.raises(Exception) haette auch jeden anderen Fehler
    # (Import, Tippfehler) als "bestanden" gewertet.
    with pytest.raises(ValidationError):
        PVUeberschussConfig(einspeisung_min_watt=1000.0,
                            einspeisung_min_watt_sommer=500.0)


# --- Batterieladung zaehlt als Ueberschuss (Nutzerwunsch 10.11.2026) ------
#
# Fall 10.11.2026, 14:47: PV 5285 W, aber Einspeisung 0 W (die Batterie lud).
# Die Regel sah "keinen Ueberschuss" und heizte nicht. Jetzt darf sie auch bei
# Batterieladung starten - aber nur bis zum Minimum-Soll unten, damit die
# Batterie nicht leergesaugt wird.

def test_batterieladung_startet_ohne_einspeisung():
    e = _eval(feedin=0.0, battery=800.0)      # batPower > 0 = Ladung
    assert e.einschalten is True, e.grund
    assert "Batterie laedt 800W" in e.grund
    assert "bis 42.0C" in e.grund


def test_batterieladung_unter_der_schwelle_startet_nicht():
    e = _eval(feedin=0.0, battery=300.0)
    assert e.einschalten is None, e.grund
    assert "keine Aktion" in e.grund


def test_batterie_anlass_heizt_nur_bis_minimum_soll():
    """Bei 42.5 C ist das Minimum-Soll erreicht -> AUS (nicht erst bei 48 C)."""
    e = _eval(feedin=0.0, battery=800.0,
              temps={"unten": 42.5, "mittig": 44.0, "oben": 46.0})
    assert e.einschalten is False, e.grund
    assert "42.0C" in e.grund


def test_fremder_lauf_wird_nicht_auf_batteriegrenze_abgewuergt():
    """Befund 15.12.2026 (Log 13:35:40, cycle=4): PV_Ueberschuss uebernahm
    einen laufenden AdaptivePV-Zyklus (Ziel 48 C) mit Batterieladung und
    beendete ihn bei 42 C -> 13,5-min-Zyklus, danach 15 min Mindestpause
    mit PV-Einspeisung. Ein fremder laufender Zyklus behaelt die normale
    Ausschaltgrenze (48 C); nur ein eigener Batterie-Lauf endet bei 42 C."""
    # Fremder Lauf (AdaptivePV), Batterie laedt, keine Einspeisung:
    # bei 42.5 C weiter EIN bis 48 C (nicht AUS).
    e = _eval(feedin=0.0, battery=800.0, kompressor=True,
              start_regel="AdaptivePV",
              temps={"unten": 42.5, "mittig": 44.0, "oben": 46.0})
    assert e.einschalten is True, e.grund
    assert "bis 48.0C" in e.grund, e.grund
    # Bei 48 C endet er regulaer.
    e2 = _eval(feedin=0.0, battery=800.0, kompressor=True,
               start_regel="AdaptivePV",
               temps={"unten": 48.0, "mittig": 49.0, "oben": 50.0})
    assert e2.einschalten is False, e2.grund
    assert "48.0C" in e2.grund, e2.grund
    # Eigener Batterie-Start: weiterhin 42-C-Grenze.
    e3 = _eval(feedin=0.0, battery=800.0, kompressor=True,
               start_regel="PV_Ueberschuss",
               temps={"unten": 42.5, "mittig": 44.0, "oben": 46.0})
    assert e3.einschalten is False, e3.grund
    assert "42.0C" in e3.grund, e3.grund


def test_szenario_adaptivepv_zyklus_uebernahme_durch_pv_ueberschuss():
    """Der eigentliche Ablauf vom 15.12.2026 als Szenario (Log-Zahlen).

    Der Fehler lag im Zusammenspiel zweier Regeln und war mit Einzel-Tests
    nicht sichtbar: AdaptivePV startet (Einspeisung 820 W), dann absorbiert
    die Batterie den PV-Strom (Einspeisung 0 W, Batterie +3889 W) -> AdaptivePV
    meldet nicht mehr EIN (misst Einspeisung). PV_Ueberschuss uebernimmt den
    laufenden Zyklus und muss dessen Ziel 48 C behalten (nicht 42 C)."""
    from json_config import AdaptivePVConfig
    from regel_adaptive_pv import evaluate_adaptive_pv

    adapt_cfg = AdaptivePVConfig()
    temps_start = {"unten": 36.9, "mittig": 43.4, "oben": 43.8}

    # 13:22 - Start: Einspeisung 820 W >= Schwelle 300 W -> AdaptivePV EIN.
    start = evaluate_adaptive_pv(
        adapt_cfg, temps_start, 820.0, 1464.0, False, 13, 19, 8,
        pv_acpower=4767.0, battery_power=0.0, soc=92.0,
    )
    assert start.einschalten is True, start.grund
    assert "AdaptivePV: PV 820W >= 300W" in start.grund, start.grund

    # 13:26 - Batterie zieht den PV-Strom: Einspeisung 0 W, Batterie +3889 W.
    temps_lauf = {"unten": 38.4, "mittig": 43.4, "oben": 43.8}
    adapt_aus = evaluate_adaptive_pv(
        adapt_cfg, temps_lauf, 0.0, 1464.0, True, 13, 19, 8,
        pv_acpower=4767.0, battery_power=3889.0, soc=92.0,
    )
    assert adapt_aus.einschalten is not True, adapt_aus.grund

    # PV_Ueberschuss uebernimmt den fremden laufenden Zyklus (Startregel
    # AdaptivePV) - dabei gilt die normale Grenze 48 C, nicht die
    # Batterie-Grenze 42 C.
    ueb = _eval(feedin=0.0, battery=3889.0, kompressor=True,
                start_regel="AdaptivePV", temps=temps_lauf)
    assert ueb.einschalten is True, ueb.grund
    assert "bis 48.0C" in ueb.grund, ueb.grund

    # 13:35 - unten 42.0 C: KEIN AUS (das war der Befund: AUS bei 42.0C).
    ueb_42 = _eval(feedin=216.0, battery=3038.0, kompressor=True,
                   start_regel="AdaptivePV",
                   temps={"unten": 42.0, "mittig": 43.5, "oben": 43.9})
    assert ueb_42.einschalten is True, ueb_42.grund

    # Erst bei 48 C endet der Lauf regulaer.
    ueb_48 = _eval(feedin=216.0, battery=3038.0, kompressor=True,
                   start_regel="AdaptivePV",
                   temps={"unten": 48.0, "mittig": 48.5, "oben": 48.9})
    assert ueb_48.einschalten is False, ueb_48.grund


def test_einspeisung_hat_vorrang_und_heizt_bis_48():
    """Echter Einspeise-Ueberschuss -> volles Ziel 48 C, nicht 42 C."""
    e = _eval(feedin=900.0, battery=800.0,
              temps={"unten": 42.0, "mittig": 43.0, "oben": 44.0})
    assert e.einschalten is True, e.grund
    assert "bis 48.0C" in e.grund


def test_batterie_abschaltgrenze_wird_validiert():
    with pytest.raises(ValidationError):
        # Ueber der Ausschaltgrenze (48 C) -> unzulaessig
        PVUeberschussConfig(batterie_ausschalten_bei_c=50.0)


def test_batterie_ladung_null_bedeutet_nur_einspeisung():
    """0 = alte Logik: Batterieladung allein startet nicht."""
    e = _eval(_cfg(batterie_ladung_min_w=0.0), feedin=0.0, battery=5000.0)
    assert e.einschalten is None, e.grund


def test_projektkonfiguration_nutzt_batterieladung_bis_42():
    import json

    pfad = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "wp_steuerung_parameter.json",
    )
    with open(pfad, encoding="utf-8") as f:
        daten = json.load(f)
    sektion = daten["pv_ueberschuss"]
    assert float(sektion["batterie_ladung_min_w"]) == 500.0
    assert float(sektion["batterie_ausschalten_bei_c"]) == 42.0


# --- PV-Dauer-Gate (12.12.2026): gegen 10-Minuten-Zyklen --------------------

def _zyklus(**kw):
    from json_config import ZyklusConfig
    return ZyklusConfig(**kw)


def test_dauer_gate_blockt_kurzstart_bei_schwacher_prognose():
    # 13:45 + 30 min ragt in Stunde 14 (nur 100 W) -> kein Kurzstart.
    e = evaluate_pv_ueberschuss(
        _cfg(), dict(TEMPS), 3000.0, False, 13, 19, 8,
        forecast_hourly_wh={13: 1000.0, 14: 100.0}, now_minute=45,
        zyklus_cfg=_zyklus(),
    )
    assert e.einschalten is None, e.grund
    assert e.reason_code == "pv_dauer_zu_kurz"
    assert "Dauer-Gate" in e.grund


def test_dauer_gate_erlaubt_bei_tragender_prognose():
    e = evaluate_pv_ueberschuss(
        _cfg(), dict(TEMPS), 3000.0, False, 13, 19, 8,
        forecast_hourly_wh={13: 1000.0, 14: 800.0}, now_minute=45,
        zyklus_cfg=_zyklus(),
    )
    assert e.einschalten is True, e.grund


def test_dauer_gate_fail_open_ohne_prognose_und_weiterlauf():
    # Ohne Stundenprognose: fail-open (alter Momentanwert-Start).
    e = evaluate_pv_ueberschuss(
        _cfg(), dict(TEMPS), 3000.0, False, 13, 19, 8,
        forecast_hourly_wh=None, zyklus_cfg=_zyklus(),
    )
    assert e.einschalten is True, e.grund
    # Weiterlauf: Gate greift nicht (Kompressor laeuft bereits).
    e2 = evaluate_pv_ueberschuss(
        _cfg(), dict(TEMPS), 3000.0, True, 13, 19, 8,
        lauf_start_regel="PV_Ueberschuss",
        forecast_hourly_wh={13: 1000.0, 14: 100.0}, now_minute=45,
        zyklus_cfg=_zyklus(),
    )
    assert e2.einschalten is True, e2.grund


def test_dauer_gate_aus_mit_null():
    e = evaluate_pv_ueberschuss(
        _cfg(), dict(TEMPS), 3000.0, False, 13, 19, 8,
        forecast_hourly_wh={13: 1000.0, 14: 100.0}, now_minute=30,
        zyklus_cfg=_zyklus(pv_start_mindestdauer_min=0.0),
    )
    assert e.einschalten is True, e.grund


def test_adaptive_pv_dauer_gate():
    from json_config import AdaptivePVConfig
    from regel_adaptive_pv import evaluate_adaptive_pv
    cfg = AdaptivePVConfig(aktiv=True, base_threshold_watt=300.0)
    temps = {"unten": 35.0, "mittig": 40.0, "oben": 45.0}
    kurz = evaluate_adaptive_pv(
        cfg, temps, 2000.0, 2500.0, False, 13, 19, 8,
        pv_acpower=2000.0, forecast_hourly_wh={13: 1000.0, 14: 100.0},
        now_minute=45, zyklus_cfg=_zyklus(),
    )
    assert kurz.einschalten is None, kurz.grund
    assert kurz.reason_code == "pv_dauer_zu_kurz"
    ok = evaluate_adaptive_pv(
        cfg, temps, 2000.0, 2500.0, False, 13, 19, 8,
        pv_acpower=2000.0, forecast_hourly_wh={13: 1000.0, 14: 800.0},
        now_minute=45, zyklus_cfg=_zyklus(),
    )
    assert ok.einschalten is True, ok.grund


def test_stundenkorrektur_filtert_kleine_prognosen(tmp_path):
    """<50 Wh Prognose darf keinen Quotienten erzeugen (Stunde-08-Fall)."""
    eng = LearningEngine(data_path=str(tmp_path / "lern.json"))
    eng.data.forecast_hourly_deviations = {
        "2026-12-10-08": {"forecast": 21.45, "actual": 398.81, "deviation": 377.0, "n": 60},
        "2026-12-11-08": {"forecast": 30.0, "actual": 300.0, "deviation": 270.0, "n": 60},
        "2026-12-10-12": {"forecast": 1000.0, "actual": 900.0, "deviation": -100.0, "n": 60},
        "2026-12-11-12": {"forecast": 1000.0, "actual": 1100.0, "deviation": 100.0, "n": 60},
        "2026-12-12-12": {"forecast": 1000.0, "actual": 1000.0, "deviation": 0.0, "n": 60},
    }
    faktor = eng.get_stunden_korrekturfaktor()
    assert 8 not in faktor, faktor
    assert faktor[12] == pytest.approx(1.0)
