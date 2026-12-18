"""
Tests fuer die neuen Anforderungen (Task: Verbesserungen).

Abgedeckt:
1. Debounce-Schaltverzug: soll_einschalten wird erst an die Hardware
   uebergeben, wenn der Gewinner-Moduswechsel per Debounce bestaetigt ist.
2. PV-Mindestlaufzeit entkoppeln: Nach Ablauf der Hardware-Schutzzeit
   (zyklus.pv_min_laufzeit_minuten, 10-15 min) darf ein PV-Einbruch die WP
   abschalten, ohne 60 Minuten Netzbezug zu erzwingen.
3. Legionellen vs. Ueberhitzungsschutz: Waehrend aktiver Legionellenfahrt
   wird ueberhitzung_c dynamisch auf legionellen_max_temp_c angehoben.
"""
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytz
import pytest

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import priority_control_logic as pcl  # noqa: E402
from json_config import WPSteuerungConfig  # noqa: E402

TZ = pytz.timezone("Europe/Berlin")


def _min_state(previous="Keine Regel aktiv"):
    """Kompakter, echter State fuer determine_mode_and_setpoints."""
    cfg = WPSteuerungConfig()
    return SimpleNamespace(
        local_tz=TZ,
        priority_config=cfg,
        bademodus_aktiv=False,
        urlaubsmodus_aktiv=False,
        sommer_modus_aktiv=False,
        legionellen_aktiv=False,
        legionellen_last_done=None,
        legionellen_started_at=None,
        sensors=SimpleNamespace(t_oben=45.0, t_unten=42.0,
                                t_mittig=43.0, t_verd=30.0),
        solar=SimpleNamespace(
            feedinpower=0.0, batpower=0.0, soc=80.0,
            forecast_today=None, forecast_tomorrow=None, forecast_day2=None,
            last_api_call=TZ.localize(datetime(2026, 1, 15, 11, 50)),
        ),
        control=SimpleNamespace(
            kompressor_ein=False,
            previous_modus=previous,
            aktueller_einschaltpunkt=None,
            aktueller_ausschaltpunkt=None,
            active_rule_name=None,
            active_rule_sensor=None,
            komfort_aktiv=False,
            alle_ergebnisse=[],
            _soll_einschalten=False,
            _soll_einschalten_bestaetigt=False,
            _lauf_start_regel=None,
            _pending_modus=None,
            _wechsel_historie=None,
            restart_lockout_until=None,
            boiler_max_blockiert=None,
            blocking_reason=None,
            schichtung_oben_max=None,
            schichtung_oben_start=None,
        ),
        stats=SimpleNamespace(
            last_compressor_on_time=TZ.localize(datetime(2026, 1, 15, 11, 55)),
            last_compressor_off_time=TZ.localize(datetime(2026, 1, 15, 11, 50)),
        ),
    )


# ============================================================
# 1) Debounce-Schaltverzug
# ============================================================
class TestDebounceSchaltverzug:
    @pytest.mark.asyncio
    async def test_erste_bewertung_noch_nicht_an_hardware(self):
        """Gewinner-Wechsel 'Abweichung' pendelt gerade: Nach dem 1. Loop wird
        soll_einschalten NICHT an die Hardware uebergeben (bleibt False)."""
        import priority_control as pc
        from unittest.mock import patch

        state = _min_state()
        gewinner = pc.RegelErgebnis(
            name="Abweichung", prioritaet=47, aktiv=True, einschalten=True,
            grund="Soll 44.0C - unten 40.0C = +4.0K -> EIN",
        )
        with patch("priority_control_logic.bewerte_alle_regeln",
                   return_value=(gewinner, [gewinner])), \
             patch("priority_control_logic.entscheidungs_log.schreibe_eintrag") as log:
            res = await pcl.determine_mode_and_setpoints(state, 40.0, 43.0)

        # Debounce noch nicht bestaetigt -> kein Schaltsignal an HW
        assert res["soll_einschalten"] is False
        assert state.control.previous_modus == "Keine Regel aktiv"
        # Der Log muss ebenfalls die wirksame, nicht die unbestätigte Rohempfehlung speichern.
        assert log.call_args.kwargs["soll_einschalten"] is False

    @pytest.mark.asyncio
    async def test_zweite_bestaetigte_bewertung_schaltet(self):
        """Erst nach der 2. identischen Bewertung (Debounce bestaetigt) wird
        soll_einschalten=True an die Hardware uebergeben und previous_modus
        aktualisiert."""
        import priority_control as pc
        from unittest.mock import patch

        state = _min_state()
        gewinner = pc.RegelErgebnis(
            name="Abweichung", prioritaet=47, aktiv=True, einschalten=True,
            grund="Soll 44.0C - unten 40.0C = +4.0K -> EIN",
        )
        for _loop in (1, 2):
            with patch("priority_control_logic.bewerte_alle_regeln",
                       return_value=(gewinner, [gewinner])):
                res = await pcl.determine_mode_and_setpoints(state, 40.0, 43.0)

        assert res["soll_einschalten"] is True
        assert state.control.previous_modus == "Abweichung"

    @pytest.mark.asyncio
    async def test_ohne_wechsel_sofort_durchgereicht(self):
        """Ohne Wechsel (gleicher Gewinner wie vorher) passiert kein Debounce -
        soll_einschalten wird sofort durchgereicht."""
        import priority_control as pc
        from unittest.mock import patch

        state = _min_state(previous="Abweichung")
        gewinner = pc.RegelErgebnis(
            name="Abweichung", prioritaet=47, aktiv=True, einschalten=True,
            grund="Soll 44.0C - unten 40.0C = +4.0K -> EIN",
        )
        with patch("priority_control_logic.bewerte_alle_regeln",
                   return_value=(gewinner, [gewinner])):
            res = await pcl.determine_mode_and_setpoints(state, 40.0, 43.0)

        assert res["soll_einschalten"] is True
        assert state.control.previous_modus == "Abweichung"


# ============================================================
# 1b) Entscheidungslog-Anreicherung (A1: PV-Erzeugung, A2: Override)
# ============================================================
class TestEntscheidungslogAnreicherung:
    @pytest.mark.asyncio
    async def test_log_reicht_pv_erzeugung_durch(self):
        """A1: Der Log-Aufruf uebergibt die PV-Erzeugung (DC-Seite) - vorher
        stand pv_erzeugung_w im Bestandslog durchgaengig auf null."""
        import priority_control as pc
        from unittest.mock import patch

        state = _min_state(previous="Abweichung")
        state.solar.pv_erzeugung = 2914.0
        state.solar.acpower = 210.0
        gewinner = pc.RegelErgebnis(
            name="Abweichung", prioritaet=47, aktiv=True, einschalten=True,
            grund="Soll 44.0C - unten 40.0C = +4.0K -> EIN",
        )
        with patch("priority_control_logic.bewerte_alle_regeln",
                   return_value=(gewinner, [gewinner])), \
             patch("priority_control_logic.entscheidungs_log.schreibe_eintrag") as log:
            await pcl.determine_mode_and_setpoints(state, 40.0, 43.0)

        kwargs = log.call_args.kwargs
        assert kwargs["pv_erzeugung_watt"] == 2914.0
        assert kwargs["pv_acpower_watt"] == 210.0

    @pytest.mark.asyncio
    async def test_log_meldet_regel_empfehlung_bei_abweichung(self):
        """A2: Gewinner will EIN, aber der Debounce ist noch offen ->
        soll_einschalten=False, regel_empfehlung=True. Damit kann das Log den
        Override ausweisen statt sich zu widersprechen."""
        import priority_control as pc
        from unittest.mock import patch

        state = _min_state()  # previous = "Keine Regel aktiv"
        gewinner = pc.RegelErgebnis(
            name="Abweichung", prioritaet=47, aktiv=True, einschalten=True,
            grund="Soll 44.0C - unten 40.0C = +4.0K -> EIN",
        )
        with patch("priority_control_logic.bewerte_alle_regeln",
                   return_value=(gewinner, [gewinner])), \
             patch("priority_control_logic.entscheidungs_log.schreibe_eintrag") as log:
            await pcl.determine_mode_and_setpoints(state, 40.0, 43.0)

        kwargs = log.call_args.kwargs
        assert kwargs["soll_einschalten"] is False
        assert kwargs["regel_empfehlung"] is True

    @pytest.mark.asyncio
    async def test_log_regel_empfehlung_ist_none_ohne_gewinner(self):
        """A2: Ohne Gewinner-Regel gibt es keine EIN/AUS-Empfehlung (None),
        also auch keinen behaupteten Widerspruch."""
        from unittest.mock import patch

        state = _min_state()
        with patch("priority_control_logic.bewerte_alle_regeln",
                   return_value=(None, [])), \
             patch("priority_control_logic.entscheidungs_log.schreibe_eintrag") as log:
            await pcl.determine_mode_and_setpoints(state, 40.0, 43.0)

        assert log.call_args.kwargs["regel_empfehlung"] is None


# ============================================================
# 2) PV-Mindestlaufzeit entkoppeln
# ============================================================
class TestPvMindestlaufzeitEntkoppelt:
    def _state(self, lauf_start_regel="PV_unten", laufzeit_minuten=12):
        state = _min_state()
        state.control.kompressor_ein = True
        state.control._soll_einschalten = False
        state.control._lauf_start_regel = lauf_start_regel
        state.stats.last_compressor_on_time = (
            datetime.now(state.local_tz) - timedelta(minutes=laufzeit_minuten)
        )
        return state

    @pytest.mark.asyncio
    async def test_pv_lauf_darf_nach_schutzzeit_abschalten(self):
        """PV-Lauf (PV_unten) + 12 min (> Hardware-Schutzzeit 10 min): Ein
        PV-Einbruch darf abschalten, obwohl die volle Mindestlaufzeit 60 min
        waere."""
        state = self._state()
        calls = []

        async def set_status(state, ein, **kwargs):
            calls.append(ein)
            return True

        erg = await pcl.handle_compressor_off(
            state, None, regelfuehler=42.0, ausschaltpunkt=48.0,
            min_laufzeit=timedelta(minutes=60), t_oben=45.0,
            set_kompressor_status_func=set_status, regel_name=None,
        )
        assert erg is True
        assert calls == [False]

    @pytest.mark.asyncio
    async def test_netz_lauf_braucht_volle_mindestlaufzeit(self):
        """'Abweichung' (Netzstrom-Lauf) braucht weiterhin die volle
        Mindestlaufzeit (60 min) - keine Entkopplung."""
        state = self._state(lauf_start_regel="Abweichung")

        async def set_status(state, ein, **kwargs):
            return True

        erg = await pcl.handle_compressor_off(
            state, None, regelfuehler=42.0, ausschaltpunkt=48.0,
            min_laufzeit=timedelta(minutes=60), t_oben=45.0,
            set_kompressor_status_func=set_status, regel_name=None,
        )
        assert erg is False  # Mindestlaufzeit noch nicht erreicht
        assert "Mindestlaufzeit" in (state.control.blocking_reason or "")

    def test_json_mindestlaufzeit_gewinnt_gegen_altes_ini(self):
        """Ein 15-min-INI darf den JSON-Fachwert 60 min nicht verkuerzen."""
        state = self._state(lauf_start_regel="Abweichung")
        state.priority_config.zyklus.mindestlaufzeit_minuten = 60
        effektiv = pcl._effektive_mindestlaufzeit(
            state, timedelta(minutes=15), "Abweichung"
        )
        assert effektiv == timedelta(minutes=60)

    def test_pv_mindestlaufzeit_bleibt_kurzer(self):
        state = self._state(lauf_start_regel="AdaptivePV")
        effektiv = pcl._effektive_mindestlaufzeit(
            state, timedelta(minutes=60), "AdaptivePV"
        )
        assert effektiv == timedelta(minutes=10)


# ============================================================
# 3) Legionellen vs. Ueberhitzungsschutz
# ============================================================
class TestLegionellenUeberhitzungBypass:
    def _state(self, legionellen_aktiv):
        return SimpleNamespace(
            priority_config=SimpleNamespace(
                sicherheit=SimpleNamespace(ueberhitzung_c=58.0),
                legionellen=SimpleNamespace(legionellen_max_temp_c=65.0),
            ),
            legionellen_aktiv=legionellen_aktiv,
        )

    def test_ohne_legionellen_58(self):
        assert pcl._effektive_ueberhitzung_schwelle(
            self._state(legionellen_aktiv=False)
        ) == 58.0

    def test_mit_legionellen_auf_65(self):
        assert pcl._effektive_ueberhitzung_schwelle(
            self._state(legionellen_aktiv=True)
        ) == 65.0

    def test_legionellen_max_kleiner_wird_ignoriert(self):
        state = self._state(legionellen_aktiv=True)
        state.priority_config.legionellen.legionellen_max_temp_c = 50.0
        assert pcl._effektive_ueberhitzung_schwelle(state) == 58.0

    def test_temp_override_loest_bypass_auch_ohne_flag(self):
        """Auch ohne legionellen_aktiv=True (z.B. Neustart/Mock) hebt ein
        gesetzter legionellen_temp_override die Schwelle auf 65 an."""
        state = self._state(legionellen_aktiv=False)
        state.legionellen_temp_override = 65.0
        assert pcl._effektive_ueberhitzung_schwelle(state) == 65.0

    def test_bestaetigte_legionellen_wunschregel_nutzt_sicheres_limit_vor_start(self):
        """Vor dem Hardware-Start darf der Standard-58C-Schutz die bestaetigte
        Legionellenregel nicht bei 45C abwuergen. Andere Schutzpfade bleiben."""
        state = self._state(legionellen_aktiv=False)
        state.control = SimpleNamespace(requested_rule_name="Legionellen")
        assert pcl._effektive_ueberhitzung_schwelle(state) == 65.0


# ============================================================
# Wochentags-Gate fuer den Legionellen-Start (Freitag-Sonntag)
# ============================================================
class TestLegionellenWochentagsGate:
    """Legionellen soll NUR an Freitag/Samstag/Sonntag starten (bester
    Forecast-Tag). Heute=Donnerstag/Mittwoch darf NIE starten."""

    def _cfg(self, **overrides):
        from json_config import LegionellenConfig
        base = dict(
            aktiv=True, prioritaet=90, target_temp_c=60.0,
            legionellen_max_temp_c=65.0, probezeit_minuten=15,
            bevorzugter_tag=4,  # Freitag
            letzter_tag=6,      # Sonntag
            start_uhr=8.0, spaeteste_start_uhr=16,
        )
        base.update(overrides)
        return LegionellenConfig(**base)

    def _temps(self):
        return {"oben": 45.0, "unten": 35.0, "mittig": 40.0}

    def test_mittwoch_geblockt(self):
        from priority_control import evaluate_legionellen
        # 2025-06-11 = Mittwoch
        now = datetime(2025, 6, 11, 8, 0)
        erg = evaluate_legionellen(self._cfg(), self._temps(), now)
        assert erg.einschalten is None
        assert "Nur Start an" in erg.grund

    def test_donnerstag_geblockt(self):
        from priority_control import evaluate_legionellen
        # 2025-06-12 = Donnerstag
        now = datetime(2025, 6, 12, 8, 0)
        erg = evaluate_legionellen(self._cfg(), self._temps(), now)
        assert erg.einschalten is None

    def test_freitag_erlaubt(self):
        from priority_control import evaluate_legionellen
        # 2025-06-13 = Freitag
        now = datetime(2025, 6, 13, 8, 0)
        erg = evaluate_legionellen(
            self._cfg(), self._temps(), now, pv_leistung=500.0
        )
        assert erg.einschalten is True
        assert "Starte mit PV" in erg.grund

    def test_geplanter_tag_samstag_erlaubt_nur_diesen(self):
        """legeionellen_planned_tag=5 (Samstag): Start NUR am Samstag.
        Freitag bleibt geblockt trotz erlaubtem Fenster."""
        from priority_control import evaluate_legionellen
        freitag = datetime(2025, 6, 13, 8, 0)  # Freitag
        samstag = datetime(2025, 6, 14, 8, 0)  # Samstag
        # Freitag (=4) != geplanter Tag 5 -> kein Start
        erg_fr = evaluate_legionellen(
            self._cfg(), self._temps(), freitag,
            legionellen_planned_tag=5,
        )
        assert erg_fr.einschalten is None
        assert "Start erst am geplanten Tag" in erg_fr.grund
        # Samstag (=5) == geplanter Tag 5 -> Start
        erg_sa = evaluate_legionellen(
            self._cfg(), self._temps(), samstag,
            legionellen_planned_tag=5, pv_leistung=500.0,
        )
        assert erg_sa.einschalten is True

    def test_geplanter_tag_freitag_erlaubt_freitag(self):
        from priority_control import evaluate_legionellen
        freitag = datetime(2025, 6, 13, 8, 0)  # Freitag
        erg = evaluate_legionellen(
            self._cfg(), self._temps(), freitag,
            legionellen_planned_tag=4, pv_leistung=500.0,
        )
        assert erg.einschalten is True


class TestLegionellenUeberhitzungCheckSafety:
    def _safety_state(self, kompressor_ein):
        return SimpleNamespace(
            local_tz=TZ,
            priority_config=SimpleNamespace(
                sicherheit=SimpleNamespace(
                    ueberhitzung_c=58.0, max_temp_c=48.0,
                ),
                legionellen=SimpleNamespace(legionellen_max_temp_c=65.0),
            ),
            legionellen_aktiv=True,
            control=SimpleNamespace(blocking_reason=None,
                                    kompressor_ein=kompressor_ein),
            # Der Verdampfer-Schutz ist seit dem BUGFIX vom 21.10.2026 wieder
            # aktiv (vorher seit dem 02.09.2026 tot). Der Test braucht daher
            # eine vollstaendige Config und einen Verdampferwert oberhalb
            # der Eisfrei-Grenze (6 C) - sonst blockiert der Verdampfer und
            # der Test prueft nicht mehr das Ueberhitzungsverhalten.
            config=SimpleNamespace(Heizungssteuerung=SimpleNamespace(
                VERDAMPFERTEMPERATUR=6.0,
                VERDAMPFER_RESTART_TEMP=9.0,
                SICHERHEITS_TEMP=58.0,
            )),
            sensors=SimpleNamespace(t_oben=45.0, t_unten=35.0,
                                     t_mittig=40.0, t_verd=15.0,
                                     t_boiler=45.0),
            verdampfer_blocked=False,
            verdampfer_shutdowns=[],
            legionellen_temp_override=None,
        )

    @pytest.mark.asyncio
    async def test_ueberhitzung_unter_bypass_kein_abschalten(self):
        """62C waehrend Legionellen (Bypass 65): kein Abschalten - Schutz ist
        dynamisch angehoben."""
        from unittest.mock import AsyncMock

        state = self._safety_state(kompressor_ein=False)
        setter = AsyncMock(return_value=None)
        erg = await pcl.check_safety_limits(
            None, state, t_oben=62.0, t_unten=40.0, t_mittig=50.0, t_verd=15.0,
            set_kompressor_status_func=setter,
        )
        assert erg is True
        setter.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_ueber_legionellen_max_wird_abgeschaltet(self):
        from unittest.mock import AsyncMock

        state = self._safety_state(kompressor_ein=True)
        setter = AsyncMock(return_value=None)
        await pcl.check_safety_limits(
            None, state, t_oben=66.0, t_unten=40.0, t_mittig=50.0, t_verd=15.0,
            set_kompressor_status_func=setter,
        )
        assert "UEBERHITZUNG" in state.control.blocking_reason
        # BEFUND 31.10.2026: Der Abschaltung wird ein stabiler Endgruende-Code
        # mitgegeben - vorher entstand in der Zyklus-CSV der Freitext und
        # `cycle_logging._end_code` machte daraus `unbekannt`.
        setter.assert_awaited_once_with(
            state, False, force=True, end_grund="uebertemperatur"
        )


# ============================================================
# 4) Schichtungs-Warmstart: oben heiss, unten/mitte kalt
# ============================================================
class TestSchichtungWarmstartAbschalten:
    """Nach dem Legionellenmodus ist oben zu heiss, unten/mitte kuehlen aus.
    Die WP darf einschalten (mit Obergrenze) und muss bei Erreichen der
    Obergrenze stoppen, statt weiter die obere Schicht zu uebertreiben.
    Hinweis: Die Testwerte liegen bewusst UNTER der Ueberhitzungsschwelle
    (58C), damit die Schichtungs-Prüfung sauber isoliert wird - in der
    Realitaet hat sich der Boiler nach der Legionellenfahrt bereits
    abgekuehlt, bevor unten wieder heizt."""

    def _state(self, oben_max, oben_start=50.0, kompressor_ein=True):
        state = _min_state(previous="Abweichung")
        state.control.kompressor_ein = kompressor_ein
        state.control.schichtung_oben_max = oben_max
        state.control.schichtung_oben_start = oben_start
        state.stats.last_compressor_on_time = (
            datetime.now(state.local_tz) - timedelta(minutes=20)
        )
        return state

    @pytest.mark.asyncio
    async def test_aus_wenn_oben_grenze_erreicht(self):
        """Oben erreicht die dynamische Obergrenze -> Abschalten trotz laufender
        Mindestlaufzeit (Schutz vor Uebertreiben der oberen Schicht)."""
        state = self._state(oben_max=51.0)  # Start 50, +1K Grenze
        calls = []

        async def set_status(state, ein, **kwargs):
            calls.append(ein)
            return True

        erg = await pcl.handle_compressor_off(
            state, None, regelfuehler=38.0, ausschaltpunkt=48.0,
            min_laufzeit=timedelta(minutes=60), t_oben=51.2,
            set_kompressor_status_func=set_status, regel_name=None,
        )
        assert erg is True
        assert calls == [False]
        assert "Schichtungs-Obergrenze" in state.control.blocking_reason
        # Obergrenze wurde zurueckgesetzt
        assert state.control.schichtung_oben_max is None

    @pytest.mark.asyncio
    async def test_laeuft_weiter_unterhalb_grenze(self):
        """Unterhalb der Obergrenze laeuft der Kompressor normal weiter."""
        state = self._state(oben_max=51.0)
        calls = []

        async def set_status(state, ein, **kwargs):
            calls.append(ein)
            return True

        erg = await pcl.handle_compressor_off(
            state, None, regelfuehler=38.0, ausschaltpunkt=48.0,
            min_laufzeit=timedelta(minutes=60), t_oben=50.5,
            set_kompressor_status_func=set_status, regel_name=None,
        )
        assert erg is False  # nicht abschalten
        assert calls == []

    @pytest.mark.asyncio
    async def test_ohne_grenze_kein_effekt(self):
        """Ohne gesetzte Obergrenze (normaler Lauf) kein Schichtungs-Stopp."""
        state = _min_state(previous="Abweichung")
        state.control.kompressor_ein = True
        state.stats.last_compressor_on_time = (
            datetime.now(state.local_tz) - timedelta(minutes=20)
        )
        calls = []

        async def set_status(state, ein, **kwargs):
            calls.append(ein)
            return True

        erg = await pcl.handle_compressor_off(
            state, None, regelfuehler=38.0, ausschaltpunkt=48.0,
            min_laufzeit=timedelta(minutes=60), t_oben=50.5,
            set_kompressor_status_func=set_status, regel_name=None,
        )
        assert erg is False
        assert calls == []


class TestSchichtungWarmstartSpiegelung:
    """determine_mode_and_setpoints spiegelt die Obergrenze aus dem
    Gewinner-regel_dict nach state.control."""

    @pytest.mark.asyncio
    async def test_obergrenze_wird_gespiegelt(self):
        import priority_control as pc
        from unittest.mock import patch

        state = _min_state()
        gewinner = pc.RegelErgebnis(
            name="Abweichung", prioritaet=47, aktiv=True, einschalten=True,
            grund="... Schichtungs-Start erlaubt (Obergrenze oben 61.0C) -> EIN",
            regel_dict={
                "schichtung_oben_max": 61.0,
                "schichtung_oben_start": 60.0,
                "schichtung_max_steig_k": 1.0,
            },
        )
        with patch("priority_control_logic.bewerte_alle_regeln",
                   return_value=(gewinner, [gewinner])):
            await pcl.determine_mode_and_setpoints(state, 40.0, 43.0)

        assert state.control.schichtung_oben_max == 61.0
        assert state.control.schichtung_oben_start == 60.0

    @pytest.mark.asyncio
    async def test_ohne_regel_dict_bleibt_none(self):
        import priority_control as pc
        from unittest.mock import patch

        state = _min_state()
        gewinner = pc.RegelErgebnis(
            name="Abweichung", prioritaet=47, aktiv=True, einschalten=True,
            grund="Soll 44.0C - unten 40.0C = +4.0K -> EIN",
        )
        with patch("priority_control_logic.bewerte_alle_regeln",
                   return_value=(gewinner, [gewinner])):
            await pcl.determine_mode_and_setpoints(state, 40.0, 43.0)

        assert state.control.schichtung_oben_max is None
