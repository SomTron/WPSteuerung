"""Tests: Lernen aus Zapfverhalten -> dynamische Regelzeiten.

Betriebsvorgabe: "die Steuerung soll auch aus dem Zapfverhalten lernen und
die Zeiten anpassen."

1. LearningEngine.get_learned_evening_window(): frueheste/spaeteste
   Abend-Zapfung der letzten 14 Tage inkl. Vor-/Nachlauf.
2. MindestTemp-Eintrag mit fenster_aus_lernen=True nutzt das gelernte
   Fenster (mit Klemmung: max 2h frueher, max 1h spaeter als konfiguriert).
"""
import os
import sys
from datetime import datetime, timedelta

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import pytest  # noqa: E402

from json_config import WPSteuerungConfig  # noqa: E402
from learning_engine import LearningEngine  # noqa: E402
import priority_control as pc  # noqa: E402


def baue_engine_mit_zapfungen(stunden_liste, basis=None):
    """Erzeugt eine Engine mit synthetischen usage_events."""
    engine = LearningEngine(data_path=":memory:")  # wird nie gespeichert (kein update)
    if basis is None:
        basis = datetime(2026, 1, 15, 12, 0)
    events = []
    for i, stunde in enumerate(stunden_liste):
        ts = basis - timedelta(days=i % 10) + timedelta(hours=stunde)
        events.append({
            "timestamp": ts.isoformat(),
            "temp_before": 45.0,
            "temp_after": 43.0,
            "drop_k": 2.0,
        })
    engine.data.usage_events = events
    return engine


# ── get_learned_evening_window ──

def test_fenster_aus_vollen_daten():
    now = datetime(2026, 1, 15, 12, 0)
    # Zapfungen zwischen 19.0 und 20.5 an verschiedenen Tagen
    stunden = []
    for tag in range(7):
        stunden.extend([19.0 + tag * 0.0, 20.5])
    engine = LearningEngine.__new__(LearningEngine)  # ohne _load
    from learning_engine import LearningData
    engine.data = LearningData(
        cycles=[], heat_rates={}, usage_events=[],
        learned_target_hour=19.0, target_hour_samples=10, version=2,
    )
    events = []
    for tag in range(7):
        d = now - timedelta(days=tag)
        for stunde in (19.25, 20.75):
            ts = d.replace(hour=int(stunde), minute=int((stunde % 1) * 60))
            events.append({
                "timestamp": ts.isoformat(),
                "temp_before": 45.0, "temp_after": 43.0, "drop_k": 2.0,
            })
    engine.data.usage_events = events

    fenster = engine.get_learned_evening_window(now=now)
    assert fenster is not None
    start, ende = fenster
    # frueheste Zapfung 19:15 - 1.5h Vorlauf = 17:45
    assert abs(start - 17.75) < 0.01
    # spaeteste Zapfung 20:45 + 0.75h Nachlauf = 21:30
    assert abs(ende - 21.5) < 0.01


def test_zu_wenige_samples_liefert_none():
    now = datetime(2026, 1, 15, 12, 0)
    engine = baue_engine_mit_zapfungen([19.5])  # nur 1 Event
    assert engine.get_learned_evening_window(now=now) is None


def test_alte_events_zaehlen_nicht():
    now = datetime(2026, 1, 15, 12, 0)
    engine = LearningEngine.__new__(LearningEngine)
    from learning_engine import LearningData
    engine.data = LearningData(
        cycles=[], heat_rates={}, usage_events=[],
        learned_target_hour=19.0, target_hour_samples=5, version=2,
    )
    alt = now - timedelta(days=30)
    events = []
    for tag in range(6):
        ts = alt - timedelta(days=tag)
        events.append({"timestamp": ts.isoformat(), "temp_before": 45.0,
                       "temp_after": 43.0, "drop_k": 2.0})
    engine.data.usage_events = events
    assert engine.get_learned_evening_window(now=now, tage=14) is None


# ── MindestTemp mit gelerntem Fenster ──

def bewerte_mindest(temp_dict, now_hour, learned=None):
    config = WPSteuerungConfig()
    for eintrag in config.mindest_temp.eintraege:
        if eintrag.name == "Abend-Mitte":
            eintrag.fenster_aus_lernen = True
    return pc.evaluate_mindesttemp(
        config.mindest_temp, temp_dict, now_hour,
        config.sicherheit.nachtsperre_start, config.sicherheit.nachtsperre_ende,
        learned_evening_window=learned,
    ), config


def test_gelerntes_fenster_erweitert_abendfenster():
    """Gelernt: Zapfungen ab 18.5h -> Fenster darf schon um 16 Uhr starten."""
    ergebnisse, config = bewerte_mindest(
        {"mittig": 39.0}, now_hour=16,
        learned=(16.5, 22.3),
    )
    e = next(x for x in ergebnisse if "Abend-Mitte" in x.name)
    assert e.einschalten is True
    assert "gelernt" in e.grund


def test_statisch_ohne_gelerntes_fenster():
    """Ohne Lernwert gilt das konfigurierte Fenster (17-22)."""
    ergebnisse, _ = bewerte_mindest({"mittig": 39.0}, now_hour=16, learned=None)
    e = next(x for x in ergebnisse if "Abend-Mitte" in x.name)
    assert not e.aktiv
    assert "17-22" in e.grund


def test_klemmung_max_2h_frueher():
    """Sehr fruehe Zapfungen (13.9h): Start wird auf 15 Uhr geklemmt
    (max. 2h vor dem konfigurierten Start 17 Uhr), nicht weiter vorgezogen."""
    ergebnisse, _ = bewerte_mindest({"mittig": 39.0}, now_hour=15, learned=(13.9, 21.0))
    e = next(x for x in ergebnisse if "Abend-Mitte" in x.name)
    # Fenster 15-21 -> um 15 Uhr aktiv, Garantie greift
    assert e.aktiv and e.einschalten is True
    assert "15-" in e.grund and "gelernt" in e.grund


def test_klemmung_max_1h_spaeter():
    """Sehr spaete Zapfungen (23.4h) verlaengern Ende nur bis 23."""
    ergebnisse, _ = bewerte_mindest({"mittig": 39.0}, now_hour=22, learned=(18.0, 23.4))
    e = next(x for x in ergebnisse if "Abend-Mitte" in x.name)
    assert e.einschalten is True  # 22 < 23 -> im Fenster


# ── Integration: pcl reicht gelerntes Fenster durch ──

@pytest.mark.asyncio
async def test_pcl_uebergibt_gelerntes_abendfenster():
    from types import SimpleNamespace
    import pytz
    from unittest.mock import patch as mock_patch
    import priority_control_logic as pcl

    TZ = pytz.timezone("Europe/Berlin")
    config = WPSteuerungConfig()
    config.calculated_start.aktiv = False
    # Abend-Mitte auf Lernen stellen
    for eintrag in config.mindest_temp.eintraege:
        if eintrag.name == "Abend-Mitte":
            eintrag.fenster_aus_lernen = True

    state = SimpleNamespace(
        local_tz=TZ,
        priority_config=config,
        bademodus_aktiv=False,
        urlaubsmodus_aktiv=False,
        sommer_modus_aktiv=False,
        legionellen_aktiv=False,
        legionellen_last_done=None,
        legionellen_started_at=None,
        sensors=SimpleNamespace(t_oben=43.0, t_unten=41.0, t_mittig=42.0, t_verd=30.0),
        solar=SimpleNamespace(feedinpower=0.0, batpower=1200.0, soc=95.0,
                              forecast_today=None, forecast_tomorrow=None,
                              forecast_day2=None),
        control=SimpleNamespace(
            kompressor_ein=False, previous_modus="Normalmodus",
            aktueller_einschaltpunkt=None, aktueller_ausschaltpunkt=None,
            active_rule_name=None, active_rule_sensor=None,
            komfort_aktiv=False, alle_ergebnisse=[], _soll_einschalten=False,
        ),
    )

    class _MockEngine:
        def update(self, now, temp_dict, compressor_is_on, **kwargs):
            pass

        def get_learned_heating_rate(self, month, sensor):
            return None

        def get_learned_target_hour(self):
            return None

        def get_learned_evening_window(self):
            return (16.5, 22.3)

    with mock_patch.object(pcl, 'now_for', return_value=TZ.localize(datetime(2026, 1, 15, 12, 0))):
        result = await pcl.determine_mode_and_setpoints(
            state, 41.0, 42.0, learning_engine=_MockEngine(),
        )

    abend = next(e for e in result["alle_ergebnisse"] if "Abend-Mitte" in e.name)
    # Um 12 Uhr inaktiv, ABER mit dem GELERNTEN Fenster 16-23 im Grundtext:
    assert "gelernt" in abend.grund
    assert "16-23" in abend.grund


# ── Nr. 7 (12/2026): Zielzeit-Bänder, Tagtyp, Perzentil-Fenster ──

def _zapfe_nr7(engine, start):
    """Eine steile Zapfung an ``start`` (unten faellt stark)."""
    temps_vor = {"unten": 43.0, "mittig": 47.0, "oben": 47.5}
    temps_nach = {"unten": 27.0, "mittig": 46.5, "oben": 46.5}
    engine.update(start, temps_vor, False)
    engine.update(start + timedelta(minutes=1), temps_nach, False)
    engine.update(start + timedelta(minutes=8), temps_nach, False)


def test_nr7_mittags_zapfung_lernt_keine_abend_zielzeit(tmp_path):
    """13-Uhr-Zapfung darf die Abend-Zielzeit nicht Richtung Mittag ziehen.

    Seit 12.12.2026 lernt sie stattdessen die EIGENE Mittags-Zielzeit
    (Band 11-17 Uhr) - der Abend-EWMA bleibt unberuehrt."""
    eng = LearningEngine(data_path=str(tmp_path / "lern.json"))
    _zapfe_nr7(eng, datetime(2026, 10, 19, 13, 0))   # Montag 13:00
    assert eng.data.target_hour_samples == 0
    assert eng.data.mittag_target_hour_samples >= 1
    # Kein verlaesslicher Abend-Lernwert -> None (Rueckfall 18:00).
    assert eng.get_learned_target_hour() is None
    # Mittag-EWMA gestartet, aber unter der Gate-Schwelle (6) -> None.
    assert eng.get_learned_mittag_target_hour() is None


def test_mittag_zielzeit_override_nur_bei_verlaesslicher_lage(tmp_path):
    """Mittag symmetrisch zum Abend: 12:00 bleibt Rueckfall, bis genug
    aktuelle, plausible, eng gestreute Mittags-Zapfungen (11-17 Uhr)
    die gelernte Zeit tragen."""
    eng = LearningEngine(data_path=str(tmp_path / "lern.json"))
    jetzt = datetime(2026, 12, 12, 12, 0)  # Samstag
    basis = datetime(2026, 12, 11, 13, 0)  # Freitag
    for i in range(8):
        ts = basis - timedelta(days=i)
        if ts.weekday() >= 5:
            ts -= timedelta(days=2)
        eng.data.usage_events.append({
            "timestamp": ts.isoformat(), "plausibel": True})
    eng.data.learned_mittag_target_hour = 13.0
    eng.data.mittag_target_hour_samples = 8
    eng.data.learned_mittag_target_hour_werk = 13.0
    eng.data.mittag_target_hour_samples_werk = 8
    assert eng.get_learned_mittag_target_hour(0, now=jetzt) == pytest.approx(13.0)

    # Zu wenige passende Events -> None (Rueckfall 12:00) trotz EWMA.
    eng.data.usage_events = eng.data.usage_events[:3]
    assert eng.get_learned_mittag_target_hour(0, now=jetzt) is None

    # Weite Streuung -> unzuverlaessig -> Rueckfall.
    eng.data.usage_events = []
    for h in (11.0, 11.5, 12.0, 13.0, 14.0, 15.5, 16.0, 16.5):
        ts = jetzt.replace(hour=int(h), minute=int((h % 1) * 60))
        eng.data.usage_events.append({
            "timestamp": ts.isoformat(), "plausibel": True})
    assert eng.get_learned_mittag_target_hour(0, now=jetzt) is None


def test_mittag_zapfung_lernt_eigenen_ewma_getrennt_vom_abend(tmp_path):
    """Drei Mittags-Zapfungen fuellen nur den Mittag-EWMA - kein
    Abend-/Morgen-Sample, und umgekehrt."""
    eng = LearningEngine(data_path=str(tmp_path / "lern.json"))
    for d in range(3):
        _zapfe_nr7(eng, datetime(2026, 10, 19, 13, 0) + timedelta(days=d))
    assert eng.data.mittag_target_hour_samples >= 3
    assert eng.data.target_hour_samples == 0
    assert eng.data.morning_target_hour_samples == 0
    assert eng.data.learned_mittag_target_hour == pytest.approx(13.0, abs=0.2)


def test_nr7_abend_zapfung_lernt_zielzeit(tmp_path):
    eng = LearningEngine(data_path=str(tmp_path / "lern.json"))
    for d in range(3):
        _zapfe_nr7(eng, datetime(2026, 10, 19, 18, 30) + timedelta(days=d))
    assert eng.data.target_hour_samples >= 3
    # Nur 3 Samples < Override-Schwelle (6): None -> Rueckfall 18:00.
    assert eng.get_learned_target_hour() is None


def test_zielzeit_override_nur_bei_verlaesslicher_lage(tmp_path):
    """18:00 bleibt Rueckfall, bis genug aktuelle, plausible, eng
    gestreute Abend-Zapfungen die gelernte Zeit tragen (12.12.2026)."""
    eng = LearningEngine(data_path=str(tmp_path / "lern.json"))
    jetzt = datetime(2026, 12, 12, 12, 0)  # Samstag (fester Bezugspunkt)
    # 8 plausible Werktags-Zapfungen 18:30 in den letzten Tagen (Mo-Fr).
    basis = datetime(2026, 12, 11, 18, 30)  # Freitag
    for i in range(8):
        ts = basis - timedelta(days=i)
        if ts.weekday() >= 5:  # Wochenende ueberspringen -> nur Werktag
            ts -= timedelta(days=2)
        eng.data.usage_events.append({
            "timestamp": ts.isoformat(), "plausibel": True})
    eng.data.learned_target_hour = 18.5
    eng.data.target_hour_samples = 8
    eng.data.learned_target_hour_werk = 18.5
    eng.data.target_hour_samples_werk = 8
    assert eng.get_learned_target_hour(0, now=jetzt) == pytest.approx(18.5)

    # Zu wenige passende Events -> None (Rueckfall 18:00) trotz EWMA.
    eng.data.usage_events = eng.data.usage_events[:3]
    assert eng.get_learned_target_hour(0, now=jetzt) is None

    # Weite Streuung (16-23 Uhr) -> unzuverlaessig -> Rueckfall.
    eng.data.usage_events = []
    for h in (16.2, 17.0, 18.0, 18.5, 19.0, 22.5, 23.0, 23.5):
        ts = jetzt.replace(hour=int(h), minute=int((h % 1) * 60))
        eng.data.usage_events.append({
            "timestamp": ts.isoformat(), "plausibel": True})
    assert eng.get_learned_target_hour(0, now=jetzt) is None

    # Alte Events (>30 Tage) -> Rueckfall.
    eng.data.usage_events = []
    for i in range(8):
        ts = jetzt - timedelta(days=40 + i)
        eng.data.usage_events.append({
            "timestamp": ts.replace(hour=18, minute=30).isoformat(),
            "plausibel": True})
    assert eng.get_learned_target_hour(0) is None


def test_nr7_tagtyp_getrennt(tmp_path):
    eng = LearningEngine(data_path=str(tmp_path / "lern.json"))
    # Je 6 plausible Events (Gate-Schwelle) direkt gesetzt - Werktag
    # 18:30, Wochenende 20:00, in der Nah-Vergangenheit. (Die Engine-
    # Zapferkennung ist hier nicht der Gegenstand; das Gate zaehlt die
    # persistierten plausiblen Events im passenden Tagtyp.)
    jetzt = datetime.now()
    _montag = jetzt.replace(hour=18, minute=30, second=0, microsecond=0)
    while _montag.weekday() != 0:
        _montag -= timedelta(days=1)
    _samstag = _montag - timedelta(days=2)
    _samstag = _samstag.replace(hour=20, minute=0)
    for d in range(6):  # 6 Werktage: Mo-Fr + naechster Montag
        _tag = _montag + timedelta(days=d if d < 5 else 7)
        eng.data.usage_events.append({
            "timestamp": _tag.isoformat(), "plausibel": True})
        eng.data.usage_events.append({
            "timestamp": (_samstag + timedelta(days=d * 7)).isoformat(),
            "plausibel": True})
    eng.data.learned_target_hour_werk = 18.5
    eng.data.target_hour_samples_werk = 6
    eng.data.learned_target_hour_we = 20.0
    eng.data.target_hour_samples_we = 6
    assert eng.get_learned_target_hour(0) == pytest.approx(18.5)
    assert eng.get_learned_target_hour(5) == pytest.approx(20.0)
    assert eng.get_learned_target_hour(0) < eng.get_learned_target_hour(5)


def test_nr7_perzentil_fenster_ignoriert_ausreisser(tmp_path):
    eng = LearningEngine(data_path=str(tmp_path / "lern.json"))
    # 9x 18:30 + ein Ausreisser 16:05 -> 10-Perzentil bleibt bei 18:30.
    basis = datetime(2026, 10, 5, 18, 30)
    for i in range(9):
        ts = basis + timedelta(days=i)
        eng.data.usage_events.append({
            "timestamp": ts.strftime("%Y-%m-%dT%H:%M:%S"), "plausibel": True})
    ts = basis.replace(hour=16, minute=5) + timedelta(days=9)
    eng.data.usage_events.append({
        "timestamp": ts.strftime("%Y-%m-%dT%H:%M:%S"), "plausibel": True})
    fenster = eng.get_learned_evening_window(now=datetime(2026, 10, 20, 12, 0))
    assert fenster is not None
    # frueheste = P10 (18.5) - 1.5 Vorlauf = 17.0 (nicht min-basiert 16.0)
    assert fenster[0] == pytest.approx(17.0, abs=0.1), fenster

