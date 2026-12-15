"""Tests: CalcStart x Nachtsperre-Konflikt (Bugfix #3).

Vorher: Eine Zielzeit innerhalb/hinter der Nachtsperre machte die Regel
STUMM - sie feuerte nie, ohne dass irgendwo eine Warnung erschien.
"""
import os
import sys
from datetime import datetime
from types import SimpleNamespace
import logging

import pytz
import pytest

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from priority_control import (  # noqa: E402
    calcstart_nachtsperre_konflikt,
    evaluate_calculated_start,
)
from priority_control_logic import determine_mode_and_setpoints  # noqa: E402
from json_config import CalculatedStartConfig, WPSteuerungConfig  # noqa: E402


# ── Unit-Tests der reinen Prueffunktion ─────────────────────────────────

def test_zielzeit_innerhalb_nachtsperre_ist_tot():
    """target=6 Uhr, Sperre 19-8: Regel kann nie feuern -> tot."""
    tot, letzte, hinweis = calcstart_nachtsperre_konflikt(6.0, 19, 8)
    assert tot is True
    assert letzte is None
    assert "nie aktiv" in hinweis


def test_zielzeit_vor_nachtsperre_ist_gesund():
    """target=17 Uhr, Sperre 19-8 (Default): kein Konflikt, kein Hinweis."""
    tot, letzte, hinweis = calcstart_nachtsperre_konflikt(17.0, 19, 8)
    assert tot is False
    assert hinweis == ""
    assert letzte == 16  # letzte volle Stunde vor Ziel


def test_zielzeit_hinter_nachtsperre_wird_abgekappt():
    """target=20 Uhr, Sperre ab 19: Zielzeit wird auf Sperrenbeginn 19:00 gelegt."""
    tot, letzte, hinweis = calcstart_nachtsperre_konflikt(20.0, 19, 8)
    assert tot is False
    assert letzte == 18
    assert "Sperrenbeginn 19:00" in hinweis, hinweis
    assert "gelegt" in hinweis, hinweis


def test_mittagssperre_kappt_vormittags_heizen_ab():
    """Nicht-ueber-Mitternacht-Sperre (8-14): target=10 -> Sperrenbeginn 8:00."""
    tot, _, hinweis = calcstart_nachtsperre_konflikt(10.0, 8, 14)
    assert tot is False
    assert "Sperrenbeginn 8:00" in hinweis, hinweis


def test_leere_sperre_macht_nie_tot():
    """start==ende -> Sperre wirkungslos: jede Zielzeit erreichbar."""
    tot, _, hinweis = calcstart_nachtsperre_konflikt(6.0, 8, 8)
    assert tot is False
    assert hinweis == ""


# ── Regel-Annotation: Grund-Text bei Nachtsperre ────────────────────────

def test_regel_grund_warnt_bei_toter_zielzeit():
    cfg = CalculatedStartConfig(target_uhr=6)  # Default-Sperre 19-8
    res = evaluate_calculated_start(cfg, {"unten": 30.0, "mitte": 35.0}, now_hour=22,
                                    now_minute=0, nachtsperre_start=19, nachtsperre_ende=8)
    assert res.aktiv is False
    assert "Nachtsperre aktiv" in res.grund
    assert "nie aktiv" in res.grund


def test_regel_grund_ohne_konflikt_bleibt_kurz():
    cfg = CalculatedStartConfig(target_uhr=17)  # gesunde Default-Kombi
    res = evaluate_calculated_start(cfg, {"unten": 30.0, "mitte": 35.0}, now_hour=22,
                                    now_minute=0, nachtsperre_start=19, nachtsperre_ende=8)
    assert res.grund == "Nachtsperre aktiv"


# ── Integration: pcl warnt einmalig pro Konfigurationsstand ─────────────

class FakeLearningEngine:
    """Lern-Engine mit steuerbarem Ziel-Stundenwert."""
    ziel = None

    def update(self, **kwargs):
        pass

    def get_learned_heating_rate(self, monat, sensor):
        return 3.0

    def get_learned_target_hour(self):
        return type(self).ziel


def baue_pcl_state():
    tz = pytz.timezone("Europe/Berlin")
    now = datetime.now(tz)
    return SimpleNamespace(
        local_tz=tz,
        priority_config=WPSteuerungConfig(),
        sensors=SimpleNamespace(t_oben=45.0, t_unten=40.0, t_mittig=42.0, t_verd=25.0),
        control=SimpleNamespace(
            kompressor_ein=False, previous_modus=None,
            aktueller_einschaltpunkt=44.0, aktueller_ausschaltpunkt=48.0,
            active_rule_name=None, active_rule_sensor=None,
            komfort_aktiv=False, alle_ergebnisse=[], _soll_einschalten=False,
        ),
        solar=SimpleNamespace(feedinpower=0.0, forecast_today=None, forecast_tomorrow=None,
                              forecast_day2=None, last_api_call=now),
        config=SimpleNamespace(Urlaubsmodus=SimpleNamespace(URLAUBSABSENKUNG=5.0)),
        bademodus_aktiv=False,
        urlaubsmodus_aktiv=False,
        legionellen_aktiv=False,
        legionellen_last_done=None,
        legionellen_started_at=None,
    )


@pytest.mark.asyncio
async def test_pcl_warnt_bei_toter_calcstart_config(caplog):
    """Config-Zielzeit 6 Uhr + Sperre bis 8: ERROR-Warnung muss erscheinen."""
    state = baue_pcl_state()
    state.priority_config.calculated_start.target_uhr = 6

    with caplog.at_level(logging.ERROR):
        await determine_mode_and_setpoints(state, 40.0, 42.0)

    assert any("nie aktiv werden" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_pcl_keine_warnung_bei_gesunder_config(caplog):
    """Default-Zielzeit 17 Uhr: keine CalcStart-Warnung."""
    state = baue_pcl_state()

    with caplog.at_level(logging.WARNING):
        await determine_mode_and_setpoints(state, 40.0, 42.0)

    assert not any("CalcStart" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_pcl_gelernte_zielzeit_loest_neue_warnung_aus(caplog):
    """Lern-Engine schiebt Ziel in die Sperre -> INFO 'Zielzeit auf
    Sperrenbeginn gelegt' einmal je Lage; EWMA-Drift -> keine Wiederholung.

    Befund 11.12.2026: Die Signatur enthielt die ROHE EWMA-Zielzeit.
    Sie driftete staendig (19,08 -> 21,53 Uhr), also warnte der Guard
    bei jeder Drift neu (19 Meldungen in 5 Tagen). Jetzt zaehlt die
    gekappte (wirksame) Zielzeit - 21,0 und 22,5 Uhr sind dieselbe
    Lage (Sperrenbeginn 19) und loesen keine neue Meldung aus.
    Seit 15.12.2026 ist das Legen der Zielzeit auf den Sperrenbeginn
    gewolltes Verhalten -> INFO statt WARNING.
    """
    state = baue_pcl_state()
    FakeLearningEngine.ziel = 21.0  # hinter Nachtsperren-Beginn (19)

    with caplog.at_level(logging.INFO):
        await determine_mode_and_setpoints(state, 40.0, 42.0, learning_engine=FakeLearningEngine())
        erste = sum(1 for r in caplog.records if "Sperrenbeginn" in r.message)
        assert erste >= 1

        await determine_mode_and_setpoints(state, 40.0, 42.0, learning_engine=FakeLearningEngine())
        zweite = sum(1 for r in caplog.records if "Sperrenbeginn" in r.message)
        assert zweite == erste  # gleiche Signatur -> einmal

        FakeLearningEngine.ziel = 22.5  # EWMA-Drift, aber gleiche gekappte Lage
        await determine_mode_and_setpoints(state, 40.0, 42.0, learning_engine=FakeLearningEngine())
        dritte = sum(1 for r in caplog.records if "Sperrenbeginn" in r.message)
        assert dritte == zweite  # stabile Signatur -> keine Wiederholung


# ── Wirksame Zielzeit: Kappung an der Nachtsperre ────────────────────────

from regel_helpers import calcstart_wirksame_zielzeit  # noqa: E402


def test_wirksame_zielzeit_kappt_abend_ziel_hinter_sperre():
    """Live-Befund: gelernte Zielzeit 21,53 bei Sperre ab 19 -> 19."""
    assert calcstart_wirksame_zielzeit(21.53, 19, 8) == 19.0
    assert calcstart_wirksame_zielzeit(19.08, 19, 8) == 19.0
    assert calcstart_wirksame_zielzeit(19.0, 19, 8) == 19.0


def test_wirksame_zielzeit_gesunde_ziele_unberuehrt():
    """Ziele vor der Sperre und Morgen-Ziele (in der Sperre) bleiben."""
    assert calcstart_wirksame_zielzeit(17.0, 19, 8) == 17.0
    assert calcstart_wirksame_zielzeit(18.99, 19, 8) == 18.99
    # Morgen-Ziel 7:00 liegt IN der Sperre, ist aber eine Zielzeit
    # fuer den naechsten Morgen - darf NICHT auf 19:00 gekappt werden.
    assert calcstart_wirksame_zielzeit(7.0, 19, 8) == 7.0
    assert calcstart_wirksame_zielzeit(2.0, 19, 8) == 2.0


def test_wirksame_zielzeit_nicht_ueber_mitternacht_sperre():
    """Nicht-ueber-Mitternacht-Sperre 8-14: kein Kappen (Tages-Sperre)."""
    # Ziel 10 Uhr liegt IN der Tag-Sperre. Kappen auf deren Beginn
    # (8:00) waere falsch - die Sperre trifft das Tagesziel selbst;
    # der Konflikt-Helfer meldet das stattdessen.
    assert calcstart_wirksame_zielzeit(10.0, 8, 14) == 10.0
    assert calcstart_wirksame_zielzeit(12.0, 8, 14) == 12.0


def test_calcstart_rechnet_abends_gegen_19_statt_21_uhr():
    """Regression: Mit Ziel 21:00 plant die Regel gegen 19:00 (Sperrenbeginn).

    Vor dem Fix wartete die Regel auf 21:00, die Nachtsperre schnitt
    um 19:00 ab. Jetzt muss um 18:30 bereits 'ZU SPAET' greifen,
    weil zur gekappten Zielzeit 19:00 nur noch 0,5 h bleibt.
    """
    cfg = CalculatedStartConfig(
        target_uhr=17, solltemperatur_c=42.0, netz_fallback_erlaubt=True,
        netz_fallback_ab_uhr=12,
    )
    res = evaluate_calculated_start(
        cfg, {"unten": 20.0, "mitte": 25.0, "oben": 40.0},
        now_hour=18, now_minute=30,
        nachtsperre_start=19, nachtsperre_ende=8,
        learned_target_hour=21.25,
        feedin_watt=0.0,
    )
    assert res.regel_dict is not None
    # Ziel-Vorlauf: wirksam waere 21:25 - 1 h = 20:25 - wird an der
    # Sperre (19:00) gekappt; die Zapfzeit bleibt im Dict sichtbar.
    assert res.regel_dict["target_hour"] == 19.0
    assert res.regel_dict["learned_zapf_hour"] == 21.25
    assert "Nachtsperren-Beginn 19:00" in res.grund, res.grund


# ── Review 15.12.2026: Format der Zielzeit + Vorlauf im Guard ────────────

def test_nachtsperre_hinweis_formatiert_stunden_als_uhrzeit():
    """Review 15.12.2026: Der Hinweis zeigte die EWMA-Zielzeit als
    'Zielzeit 20.64:00' (Dezimalstunden mit ':00' angehaengt) statt '20:38'."""
    tot, letzte, hinweis = calcstart_nachtsperre_konflikt(20.64, 19, 8)
    assert tot is False
    assert "20:38" in hinweis, hinweis
    assert "20.64" not in hinweis, hinweis

    tot, _, hinweis = calcstart_nachtsperre_konflikt(6.5, 19, 8)
    assert tot is True
    assert "6:30" in hinweis, hinweis
    assert "6.5" not in hinweis, hinweis


@pytest.mark.asyncio
async def test_pcl_guard_prueft_wirksame_zielzeit_mit_vorlauf(caplog):
    """Review 15.12.2026: Der Guard verglich die gelernte ZAPFZEIT mit der
    Nachtsperre, obwohl die Regel mit Zapfzeit minus Vorlauf (1 h) plant.
    Zapfzeit 20:00 -> wirksame Zielzeit 19:00 = Sperrenbeginn: keine Meldung."""
    state = baue_pcl_state()
    FakeLearningEngine.ziel = 20.0

    with caplog.at_level(logging.INFO):
        await determine_mode_and_setpoints(
            state, 40.0, 42.0, learning_engine=FakeLearningEngine())

    assert not any("Sperrenbeginn" in r.message for r in caplog.records), (
        [r.message for r in caplog.records if "CalcStart" in r.message])


@pytest.mark.asyncio
async def test_pcl_info_nennt_wirksame_zielzeit_und_gelernte_zapfzeit(caplog):
    """Die Meldung zeigt die wirksame Zielzeit (Zapfzeit - Vorlauf) und nennt
    die Herkunft - damit ist bei 'abends' erkennbar, woher die Zeit kommt.
    Seit 15.12.2026 INFO: die Zielzeit wird auf den Sperrenbeginn gelegt."""
    state = baue_pcl_state()
    FakeLearningEngine.ziel = 20.64  # Zapfzeit 20:38

    with caplog.at_level(logging.INFO):
        await determine_mode_and_setpoints(
            state, 40.0, 42.0, learning_engine=FakeLearningEngine())

    treffer = [r for r in caplog.records if "Sperrenbeginn" in r.message]
    assert treffer, "keine Meldung"
    assert treffer[0].levelno == logging.INFO, treffer[0].levelname
    msg = treffer[0].message
    assert "19:00" in msg, msg                # Sperrenbeginn
    assert "19:38" in msg, msg                # wirksame Zielzeit 20:38 - 1h
    assert "20.64" not in msg, msg            # keine Dezimalstunden mehr
    assert "gelernte Zapfzeit 20:38" in msg, msg
    assert "1h Vorlauf" in msg, msg
