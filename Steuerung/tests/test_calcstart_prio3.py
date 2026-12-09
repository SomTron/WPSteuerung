"""Prio-3-Regelungspunkte (12/2026): PV-Faktor, Recent-Usage, Zielzeit-Fallback.

1) PV-Faktor: Schwellen durch lineare Interpolation ersetzt - kein
   Sprung von 0.5 auf 1.5 bzw. 1.5 auf 2.0 an einer Forecast-Schwelle.
2) Recent-Usage: Ein frischer Zapfungsabfall verlagert den Start vor
   (Zusatzbedarf), statt ihn wie frueher durch Abzug vom Bedarf zu
   verzoegern. Der aktuelle Speicherzustand enthaelt den Verlust
   bereits; der Aufschlag ist auf 50 % des Drops begrenzt.
3) Nach Zielzeit: Begrenzter Fallback nur bei deutlichem Unten-Defizit
   (>= 5 K) UND freigegebener Quelle / Netzfallback. Kleine
   Restdefizite bleiben ohne Start (keine Dauerstarts bei falsch
   gelernter Zielzeit); die Abweichungs-Regel ist in der ausgelieferten
   Config deaktiviert.
"""
import pytest

from json_config import CalculatedStartConfig
from priority_control import evaluate_calculated_start


def _cfg(**over):
    basis = dict(
        aktiv=True, solltemperatur_c=42.0, target_uhr=17, tmax_c=48.0,
        heizrate_unten_c_h=3.0, heizrate_gesamt_c_h=2.0,
        netz_fallback_erlaubt=False, netz_fallback_ab_uhr=12,
        notfall_mindestdefizit_k=1.0, etappen=[],
    )
    basis.update(over)
    return CalculatedStartConfig(**basis)


def _start(cfg, temps, h, m=0, **kw):
    kw.setdefault("feedin_watt", 0.0)
    kw.setdefault("soc", 50.0)
    return evaluate_calculated_start(cfg, temps, h, m, **kw)


TEMPS = {"unten": 38.0, "mittig": 40.0, "oben": 46.0}
QUELLE_PV = {"feedin_watt": 4000.0, "pv_acpower": 5000.0}


class TestPvFaktorStetig:
    def test_kein_sprung_an_den_schwellen(self):
        cfg = _cfg()
        def puffern(fc):
            r = _start(cfg, TEMPS, 14, 15, forecast_wh_qm=fc, **QUELLE_PV)
            return (r.regel_dict or {}).get("effective_buffer_hours")
        p500 = puffern(500.0)
        p501 = puffern(501.0)
        p1499 = puffern(1499.0)
        p1500 = puffern(1500.0)
        p2999 = puffern(2999.0)
        p3000 = puffern(3000.0)
        # Stetig: Nachbarwerte duerfen nicht um Faktor 2-3 springen.
        # (effective_buffer_hours wird auf 2 Dezimalen gerundet - direkt
        # an der Schwelle duerfen die Nachbarn daher gleich sein.)
        assert p501 < p1500, (p500, p501, p1500)
        assert abs(p501 - p500) < abs(p1500 - p500) * 0.5
        assert abs(p1500 - p1499) < 0.05, (p1499, p1500)
        assert abs(p3000 - p2999) < 0.05, (p2999, p3000)
        assert p1500 < p3000

    def test_endpunkte_bleiben(self):
        cfg = _cfg()
        r400 = _start(cfg, TEMPS, 14, 15, forecast_wh_qm=400.0, **QUELLE_PV)
        r3200 = _start(cfg, TEMPS, 14, 15, forecast_wh_qm=3200.0, **QUELLE_PV)
        assert "bewoelkt" in r400.grund.lower(), r400.grund
        assert "sehr sonnig" in r3200.grund.lower(), r3200.grund


class TestRecentUsageVorzeichen:
    EREIGNIS = [{"timestamp": "2026-09-28T13:57:51", "drop_gesamt_k": 2.0}]

    def test_frischer_abfall_verlagert_den_start_vor(self):
        cfg = _cfg()
        ohne = _start(cfg, TEMPS, 13, 0)
        mit = _start(cfg, TEMPS, 13, 0, recent_usage_events=self.EREIGNIS)
        # 2.0 K * 0.5 = 1.0 K Zusatz / 3.0 K/h = +0.33 h Bedarf (frueher).
        assert (mit.regel_dict or {}).get("hours_needed", 0) > \
            (ohne.regel_dict or {}).get("hours_needed", 0), (ohne.grund, mit.grund)

    def test_ohne_ereignis_keine_aenderung(self):
        cfg = _cfg()
        ohne = _start(cfg, TEMPS, 13, 0)
        leer = _start(cfg, TEMPS, 13, 0, recent_usage_events=[])
        assert (ohne.regel_dict or {}).get("hours_needed") == \
            (leer.regel_dict or {}).get("hours_needed")


class TestNachZielzeitFallback:
    def test_grosses_defizit_mit_pv_startet(self):
        cfg = _cfg(netz_fallback_erlaubt=True)
        r = _start(cfg, {"unten": 30.0, "mittig": 38.0, "oben": 42.0},
                   18, 40, learned_target_hour=18.5, **QUELLE_PV)
        assert r.einschalten is True, r.grund
        assert "begrenzter Fallback" in r.grund, r.grund
        assert (r.regel_dict or {}).get("nach_zielzeit_fallback") is True

    def test_kleines_defizit_startet_nicht(self):
        cfg = _cfg(netz_fallback_erlaubt=True)
        r = _start(cfg, {"unten": 40.0, "mittig": 40.0, "oben": 46.0},
                   18, 40, learned_target_hour=18.5, **QUELLE_PV)
        assert r.einschalten is not True, r.grund
        assert "Nach Zielzeit" in r.grund, r.grund

    def test_grosses_defizit_ohne_quelle_oder_netzfallback_startet_nicht(self):
        cfg = _cfg(netz_fallback_erlaubt=False)
        r = _start(cfg, {"unten": 30.0, "mittig": 38.0, "oben": 42.0},
                   18, 40, learned_target_hour=18.5)
        assert r.einschalten is not True, r.grund
        assert "Nach Zielzeit" in r.grund, r.grund
