# -*- coding: utf-8 -*-
"""
Tests fuer api.build_mode_payload().

Regression: Das Webinterface zeigte den Sommer-Modus immer als 'Inaktiv',
weil api.py die Werte unter state.control suchte. Sie liegen aber am
State-Root bzw. in der Priority-Config.
"""
import os
import sys
from types import SimpleNamespace

import pytz

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from api import build_mode_payload


def baue_vollen_state():
    """State mit allen vom Builder gelesenen Attributen."""
    control = SimpleNamespace(
        previous_modus="Normalmodus",
        solar_ueberschuss_aktiv=False,
        active_rule_name=None,
        active_rule_sensor=None,
        blocking_reason=None,
        _soll_einschalten=False,
    )
    return SimpleNamespace(
        control=control,
        local_tz=pytz.timezone("Europe/Berlin"),
        urlaubsmodus_aktiv=False,
        bademodus_aktiv=False,
        sommer_modus_aktiv=True,
        sommer_modus_zaehler=3,
        priority_config=SimpleNamespace(
            sommer_modus=SimpleNamespace(
                temperatur_offset_c=-3.0,
                benoetigte_tage=3,
            )
        ),
    )


class TestWirksameUeberschussSchwelle:
    """Nutzerwunsch 10.11.2026: Die WebApp muss zeigen, welche Schwelle gilt."""

    @staticmethod
    def _state(sommer_aktiv, winter=500.0, sommer=5000.0):
        state = baue_vollen_state()
        state.sommer_modus_aktiv = sommer_aktiv
        state.priority_config.pv_ueberschuss = SimpleNamespace(
            einspeisung_min_watt=winter,
            einspeisung_min_watt_sommer=sommer,
        )
        return state

    def test_sommer_aktiv_nutzt_die_sommer_schwelle(self):
        payload = build_mode_payload(self._state(True), priority_info_override={})
        assert payload["pv_ueberschuss_schwelle_w"] == 5000.0

    def test_sommer_inaktiv_nutzt_die_winter_schwelle(self):
        payload = build_mode_payload(self._state(False), priority_info_override={})
        assert payload["pv_ueberschuss_schwelle_w"] == 500.0

    def test_sommer_schwelle_null_faellt_auf_winter_zurueck(self):
        payload = build_mode_payload(
            self._state(True, sommer=0.0), priority_info_override={}
        )
        assert payload["pv_ueberschuss_schwelle_w"] == 500.0


class TestSommerModusImModePayload:

    def test_werte_kommen_aus_den_richtigen_quellen(self):
        """KERN-TEST: aktiv/zaehler vom State-Root, offset/tage aus der Config."""
        payload = build_mode_payload(baue_vollen_state(), priority_info_override={})

        assert payload["sommer_modus_aktiv"] is True
        assert payload["sommer_modus_tage_ueber"] == 3
        assert payload["sommer_modus_benoetigte"] == 3
        assert payload["sommer_modus_offset_c"] == -3.0

    def test_inaktiver_modus_und_nullzaehler(self):
        state = baue_vollen_state()
        state.sommer_modus_aktiv = False
        state.sommer_modus_zaehler = 0

        payload = build_mode_payload(state, priority_info_override={})

        assert payload["sommer_modus_aktiv"] is False
        assert payload["sommer_modus_tage_ueber"] == 0

    def test_fehlende_attribute_liefern_sichere_defaults(self):
        """Alter/teilweiser State darf keinen Crash verursachen."""
        payload = build_mode_payload(SimpleNamespace(), priority_info_override=None)

        assert payload["sommer_modus_aktiv"] is False
        assert payload["sommer_modus_tage_ueber"] == 0
        assert payload["sommer_modus_benoetigte"] == 3
        assert payload["sommer_modus_offset_c"] == 0.0
        # Ohne PV-Ueberschuss-Config gibt es keine wirksame Schwelle.
        assert payload["pv_ueberschuss_schwelle_w"] == 0.0
        assert payload["current"] == ""
        assert payload["nightsperre_active"] is False

    def test_nightsperre_aus_priority_info(self):
        payload = build_mode_payload(
            baue_vollen_state(),
            priority_info_override={"nachtsperre_aktiv": True},
        )
        assert payload["nightsperre_active"] is True

    def test_regel_und_quellen_status_sind_getrennt(self):
        state = baue_vollen_state()
        state.control.kompressor_ein = True
        state.control.active_rule_name = "Abweichung"
        state.control.effective_rule_name = "Abweichung"
        state.control.requested_rule_name = "Legionellen"
        state.control.source_at_start = "PV"
        state.control.source_current = "Batterie"
        state.control.effective_source = "PV"

        payload = build_mode_payload(state, priority_info_override={})
        assert payload["active_rule"] == "Abweichung"
        assert payload["requested_rule"] == "Legionellen"
        assert payload["source_at_start"] == "PV"
        assert payload["source_current"] == "Batterie"
        assert payload["effective_source"] == "PV"

    def test_laufende_regel_bleibt_wirksam_aber_aus_status_fehlt(self):
        state = baue_vollen_state()
        state.control.kompressor_ein = False
        state.control.active_rule_name = "Abweichung"
        state.control.effective_rule_name = "Abweichung"
        state.control.requested_rule_name = "Legionellen"
        state.control.source_at_start = "PV"
        state.control.source_current = "Netz"
        payload = build_mode_payload(state, priority_info_override={})
        assert payload["active_rule"] == ""
        assert payload["effective_rule"] == ""
        assert payload["requested_rule"] == "Legionellen"
        assert payload["source_at_start"] == "—"
        assert payload["source_current"] == "Netz"

    def test_winner_rule_ist_der_aktuelle_gewinner(self):
        """Befund 17.12.2026: Die WebApp braucht den Gewinner der aktuellen
        Bewertung getrennt von der Startregel des laufenden Zyklus
        (active_rule) und von der wartenden Wunschregel (requested_rule)."""
        state = baue_vollen_state()
        state.control.kompressor_ein = True
        state.control.active_rule_name = "CalcStart-Abend"
        state.control.effective_rule_name = "CalcStart-Abend"
        state.control.requested_rule_name = "Abweichung"
        state.control.winner_rule_name = "Abweichung"

        payload = build_mode_payload(state, priority_info_override={})
        assert payload["active_rule"] == "CalcStart-Abend"
        assert payload["requested_rule"] == "Abweichung"
        assert payload["winner_rule"] == "Abweichung"

        # Ohne Gewinner (nur wartende Regel) bleibt winner_rule leer.
        state2 = baue_vollen_state()
        state2.control.requested_rule_name = "Abweichung"
        state2.control.winner_rule_name = None
        assert build_mode_payload(state2, priority_info_override={})["winner_rule"] == ""
        # Alter/teilweiser State ohne Feld stuerzt nicht ab.
        assert build_mode_payload(SimpleNamespace(), priority_info_override=None)["winner_rule"] == ""

    def test_webapp_erwartete_schluessel_vorhanden(self):
        """Der Vertrag mit webapp/index.html (sommer-info-Zeile)."""
        erwartet = {
            "sommer_modus_aktiv", "sommer_modus_offset_c",
            "sommer_modus_tage_ueber", "sommer_modus_benoetigte",
        }
        payload = build_mode_payload(baue_vollen_state())
        fehlen = erwartet - set(payload.keys())
        assert not fehlen, f"Webapp-benoetigte Schluessel fehlen: {fehlen}"
