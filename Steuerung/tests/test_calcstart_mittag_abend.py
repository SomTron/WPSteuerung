# -*- coding: utf-8 -*-
"""CalcStart-Mittag und CalcStart-Abend sind getrennte Regeln (09.11.2026).

Betriebslog 09.11.2026, 09:57:

    [ 82] EIN CalcStart-Mittag: CalcStart: ZU SPAET! Zeitablauf
          (2.1h bis 12:00 < 3.8h) -> EIN (Notfall)
    [ 82] EIN CalcStart-Abend:  CalcStart: ZU SPAET! Zeitablauf
          (2.1h bis 12:00 < 3.8h) -> EIN (Notfall)

Beide Regeln trugen denselben Text - und damit dasselbe Ziel. Zwei Ursachen:

  * ``ziel_uhr`` kam aus ``learned_target_hour`` (der gelernten
    ABEND-Zapfzeit, Default 17:00); der uebergebene ``target_mittag_uhr``
    kam nie an, weil im else-Zweig ``calc_cfg.target_uhr`` stand.
  * Der Etappenplan lief fuer BEIDE Regeln ueber alle Etappen und waehlte
    die dringendste (Mittag, 12:00).

Jetzt bewertet jede Regel nur ihre eigene Etappe und ihre eigene Zielzeit.
"""
import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import priority_control as pc  # noqa: E402
from json_config import WPSteuerungConfig  # noqa: E402

_CFG = WPSteuerungConfig(
    **json.load(
        open(
            os.path.join(os.path.dirname(pc.__file__), "wp_steuerung_parameter.json"),
            encoding="utf-8",
        )
    )
)
CALC = _CFG.calculated_start

# Log-Situation 09.11.2026, 09:57 (Puffer 2 h 3 min bis 12:00)
TEMPS = {"unten": 23.1, "mittig": 26.4, "oben": 34.6}
MIT_PV = {
    "feedin_watt": 4000.0,
    "pv_acpower": 5000.0,
    "forecast_wh_qm": 2042.0,
    "learned_heating_rate_unten": 3.0,
    "learned_heating_rate_gesamt": 2.0,
}


def _calc(name, ziel, gelernt=17.0, stunde=9, minute=57):
    return pc.evaluate_calculated_start(
        CALC, TEMPS, stunde, minute,
        learned_target_hour=gelernt,
        name_override=name,
        target_uhr_override=ziel,
        etappen_filter=[name.split("-", 1)[1].lower()],
        **MIT_PV,
    )


def test_mittag_rechnet_gegen_die_mittagszeit():
    """``target_mittag_uhr`` muss ankommen (12:00, nicht die Abendzeit)."""
    assert CALC.target_mittag_uhr == 12, "Ausgangslage der Projektkonfiguration"
    e = _calc("CalcStart-Mittag", CALC.target_mittag_uhr)
    assert e.regel_dict["target_hour"] == 12.0, e.grund
    assert "12:00" in e.grund, e.grund


def test_abend_rechnet_gegen_die_abendzeit():
    assert CALC.target_uhr == 18, "Abend-Zielzeit gemaess Nutzerentscheid 18:00"
    assert [et for et in CALC.etappen if et.name == "Abend"][0].ziel_uhr == 18.0
    # Gelernt 18:00 (Zapfzeit) - wirksam mit 1 h Vorlauf = 17:00. Die
    # Zapfzeit bleibt im Grund/Dict sichtbar (learned_zapf_hour).
    e = _calc("CalcStart-Abend", CALC.target_uhr, gelernt=18.0)
    assert e.regel_dict["target_hour"] == 17.0, e.grund
    assert e.regel_dict["learned_zapf_hour"] == 18.0, e.grund
    assert "17:00" in e.grund, e.grund


def test_die_beiden_regeln_tragen_nicht_mehr_denselben_text():
    mittag = _calc("CalcStart-Mittag", CALC.target_mittag_uhr)
    abend = _calc("CalcStart-Abend", CALC.target_uhr)
    assert mittag.grund != abend.grund, (
        f"beide Regeln melden denselben Text: {mittag.grund!r}")
    # Der Mittag ist um 09:57 knapp (2,1 h bis 12:00), der Abend nicht.
    assert "12:00" in mittag.grund
    assert "12:00" not in abend.grund


def test_jede_regel_bewertet_nur_ihre_eigene_etappe():
    """Sonst waehlt der Plan in beiden Regeln die dringendste Etappe."""
    mittag = _calc("CalcStart-Mittag", CALC.target_mittag_uhr)
    abend = _calc("CalcStart-Abend", CALC.target_uhr)
    assert [e["name"] for e in mittag.regel_dict["etappen"]] == ["Mittag"]
    assert [e["name"] for e in abend.regel_dict["etappen"]] == ["Abend"]


def test_gelernte_abendzeit_gilt_nicht_fuer_den_mittag():
    """Die gelernte ABEND-Zapfzeit gilt NICHT fuer den Mittag - der
    Mittag nutzt seinen EIGENEN Kanal (12.12.2026). Ohne Mittags-Lernung
    bleibt er beim konfigurierten Rueckfall 12:00."""
    e = _calc("CalcStart-Mittag", CALC.target_mittag_uhr, gelernt=18.5)
    assert e.regel_dict["target_hour"] == 12.0, e.grund
    assert "18:30" not in e.grund, e.grund
    assert e.regel_dict.get("learned_zapf_hour") is None, e.grund


def test_gelernte_mittagszeit_korrigiert_den_mittag():
    """Verlaesslich gelernte Mittags-Zapfzeit (13:00) ueberschreibt den
    12:00-Rueckfall - wirksam ist Zapfzeit minus 1 h Vorlauf (= 12:00).
    Die Zapfzeit bleibt in Dict/Grund sichtbar; die Abend-Zapfzeit
    darf den Mittag NICHT veraendern."""
    mittag = _calc("CalcStart-Mittag", CALC.target_mittag_uhr, gelernt=18.5)
    assert mittag.regel_dict["target_hour"] == 12.0, mittag.grund
    e = pc.evaluate_calculated_start(
        CALC, TEMPS, 9, 57, learned_target_hour=18.5,
        learned_mittag_target_hour=13.0,
        name_override="CalcStart-Mittag",
        target_uhr_override=CALC.target_mittag_uhr,
        etappen_filter=["mittag"], **MIT_PV)
    assert e.regel_dict["target_hour"] == 12.0, e.grund
    assert e.regel_dict["learned_zapf_hour"] == 13.0, e.grund
    assert e.regel_dict["ziel_vorlauf_h"] == 1.0, e.grund
    assert "13:00" in e.grund, e.grund
    assert "12:00" in e.grund, e.grund


def test_gelernte_mittagszeit_ohne_vorlauf():
    """ziel_vorlauf_h=0 stellt auch fuer den Mittag das alte Verhalten
    wieder her (Zapfzeit = Zielzeit)."""
    cfg = CALC.model_copy(update={"ziel_vorlauf_h": 0.0})
    e = pc.evaluate_calculated_start(
        cfg, TEMPS, 9, 57, learned_target_hour=18.5,
        learned_mittag_target_hour=13.0,
        name_override="CalcStart-Mittag",
        target_uhr_override=CALC.target_mittag_uhr,
        etappen_filter=["mittag"], **MIT_PV)
    assert e.regel_dict["target_hour"] == 13.0, e.grund


def test_gelernte_abendzeit_korrigiert_den_abend():
    """Verlaesslich gelernte Abendzeit ueberschreibt den 18:00-Rueckfall.
    (Das Qualitaets-Gate sitzt in der LearningEngine - hier wird ein
    bereits gepruefter Lernwert uebergeben.)

    Ziel-Vorlauf (12.12.2026): Die wirksame Zielzeit ist Zapfzeit minus
    1 h (18:30 -> 17:30), weil der Speicher schon VOR der erwarteten
    Zapfung warm sein muss. Die Zapfzeit bleibt im Text sichtbar."""
    e = _calc("CalcStart-Abend", CALC.target_uhr, gelernt=18.5)
    assert e.regel_dict["target_hour"] == 17.5, e.grund
    assert e.regel_dict["learned_zapf_hour"] == 18.5, e.grund
    assert e.regel_dict["ziel_vorlauf_h"] == 1.0, e.grund
    assert "17:30" in e.grund, e.grund


def test_ohne_vorlauf_gilt_die_zapfzeit_selb():
    """ziel_vorlauf_h=0 stellt das alte Verhalten wieder her (Zapfzeit
    = Zielzeit)."""
    cfg = CALC.model_copy(update={"ziel_vorlauf_h": 0.0})
    e = pc.evaluate_calculated_start(
        cfg, TEMPS, 9, 57, learned_target_hour=18.5,
        name_override="CalcStart-Abend",
        target_uhr_override=CALC.target_uhr,
        etappen_filter=["abend"], **MIT_PV)
    assert e.regel_dict["target_hour"] == 18.5, e.grund
    assert e.regel_dict["ziel_vorlauf_h"] == 0.0, e.grund


def test_gelernte_zielzeit_gilt_auch_im_etappenplan():
    """Review 14.12.2026: Der Etappenplan (Anzeige) rechnete mit der
    KONFIGURIERTEN Etappen-Zielzeit (18:00), waehrend die Regel mit der
    gelernten Zapfzeit minus Vorlauf entschied (17:30). Die WebApp zeigte
    dann "Start ... -> 18:00 (gelernt)" und einen zu grossen Puffer. Jetzt
    gilt dieselbe Zielzeit fuer Anzeige und Entscheidung."""
    abend = _calc("CalcStart-Abend", CALC.target_uhr, gelernt=18.5)
    assert abend.regel_dict["target_hour"] == 17.5, abend.grund
    et = abend.regel_dict["etappen"][0]
    assert et["ziel_uhr"] == 17.5, et
    # Start/Puffer werden mit derselben Zielzeit gerechnet.
    assert et["start_uhr"] == round(
        17.5 - et["hours_needed"] - et.get("dip_aufschlag_h", 0.0)
        - et.get("start_korrektur_h", 0.0), 2), et

    # Ohne verlaessliche Lernung bleibt es bei der konfigurierten 18:00.
    ohne = _calc("CalcStart-Abend", CALC.target_uhr, gelernt=None)
    assert ohne.regel_dict["target_hour"] == 18.0
    assert ohne.regel_dict["etappen"][0]["ziel_uhr"] == 18.0

    # Mittag symmetrisch: Zapfzeit 13:30 -> wirksam 12:30.
    mittag = pc.evaluate_calculated_start(
        CALC, TEMPS, 9, 57, learned_target_hour=18.5,
        learned_mittag_target_hour=13.5,
        name_override="CalcStart-Mittag",
        target_uhr_override=CALC.target_mittag_uhr,
        etappen_filter=["mittag"], **MIT_PV)
    assert mittag.regel_dict["target_hour"] == 12.5, mittag.grund
    assert mittag.regel_dict["etappen"][0]["ziel_uhr"] == 12.5


def test_ohne_etappenfilter_bleibt_der_plan_vollstaendig():
    """Aufrufer ohne Etappen-Zuordnung sehen weiterhin alle Etappen."""
    e = pc.evaluate_calculated_start(
        CALC, TEMPS, 9, 57, learned_target_hour=17.0, **MIT_PV)
    assert [x["name"] for x in e.regel_dict["etappen"]] == ["Mittag", "Abend"]
