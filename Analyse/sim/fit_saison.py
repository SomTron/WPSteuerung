"""Saisonaler Speicher-Fit (Sommer/Winter) wie der Oktober-Fit 2026.

Aufruf:
  py -3 Analyse/sim/fit_saison.py sommer
  py -3 Analyse/sim/fit_saison.py winter

Verfahren (identisch zu gemessen_oktober_2026 in thermal_modell.py):
  * 15-min-Intervalle aus der Roh-CSV (Kompressor durchlaufend = Heizphase,
    ausserhalb + ohne Zapfung = Ruhephase).
  * Heizphase: Raten je Schichtungs-Bin (delta = mitte-unten) x 3 Knoten,
    Koordinaten-Suche ueber Leistung, leistung_pro_k, Waermeverteilung,
    verteilung_pro_k und Konvektion.
  * Ruhephase: Verlust-/Konvektionsparameter aus Ruheintervallen.
  * Ausgabe: Parameter als Python-Literal (zum Uebernehmen in
    thermal_modell.py) + Guete.
"""
import collections
import csv as _csv
import math
import os
import re
import statistics as st
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from thermal import Speicher, SpeicherParameter  # noqa: E402

WURZEL = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
QUELLEN = {
    "sommer": os.path.join(
        WURZEL, "Steuerung", "csv log", "heizungsdaten_2026-08.csv"),
    "winter": os.path.join(
        WURZEL, "Steuerung", "csv log", "heizungsdaten.csv"),
}


def lade(pfad):
    """Roh-CSV robust laden (Null-Bytes, beide Kompressor-Kodierungen).

    Format-Irrgarten (befundet an den gelieferten Archiven):
      * 20-Feld-Zeilen: [ts, T_Oben, T_Unten, T_Mittig, T_Boiler, T_Verd,
        Kompressor, ACPower, ...] - der produktive Header.
      * 22-Feld-Zeilen (Juli 2026, alte Firmware): zusaetzliche
        Temperatur-Spalte an Index 6 (steigt bei Kompressor-an auf ~69 C,
        vermutlich Heissgas/Verdampfer#2); Kompressor dann an Index 7
        (0/1), ACPower an Index 8. T_Oben/Unten/Mittig (1-3) und
        T_Verd (5) sind in beiden Formaten gleich belegt.
      * 18/19-Feld-Zeilen (2025er Archive): altes Schema, werden hier
        nicht fuer den Fit verwendet (nur 20/22 werden gelesen).
    Der Loader waehlt die Indizes daher je Zeilenlaenge.
    """
    zeilen = []
    with open(pfad, "r", encoding="utf-8", errors="replace", newline="") as f:
        reader = _csv.reader(f)
        next(reader, None)  # Header ueberspringen
        for row in reader:
            if not row:
                continue
            ts = re.sub(r"\x00+", "", row[0] or "").strip()
            if not ts:
                continue
            try:
                t = datetime.fromisoformat(ts)
            except ValueError:
                continue

            def zahl_idx(idx, _row=row):
                if idx >= len(_row):
                    return None
                v = re.sub(r"\x00+", "", _row[idx] or "").strip()
                try:
                    return float(v)
                except ValueError:
                    return None

            if len(row) >= 22:
                k_idx = 7
            elif len(row) >= 20:
                k_idx = 6
            else:
                continue
            k = zahl_idx(k_idx)
            if k is None:
                roh = re.sub(r"\x00+", "", row[k_idx] or "").strip().upper()
                k = 1.0 if roh in ("1", "EIN", "AN") else 0.0
            zeilen.append(dict(
                t=t, oben=zahl_idx(1), unten=zahl_idx(2), mitte=zahl_idx(3),
                k=k))
    zeilen.sort(key=lambda r: r["t"])
    return zeilen


def _intervalle(zeilen, minuten=15):
    """15-min-Fenster mit Mittelwerten und Kompressor-Anteil."""
    out = collections.OrderedDict()
    for r in zeilen:
        k = r["t"].replace(second=0, microsecond=0)
        k = k.replace(minute=(k.minute // minuten) * minuten)
        out.setdefault(k, []).append(r)
    ser = []
    for k, c in out.items():
        def m(f, _c=c):
            v = [x[f] for x in _c if x[f] is not None]
            return sum(v) / len(v) if v else None
        ser.append(dict(
            t=k, k=sum(1 for x in c if (x["k"] or 0) > 0.5) / len(c),
            unten=m("unten"), mitte=m("mitte"), oben=m("oben")))
    return ser


def _zapfung_dazwischen(ser, i):
    """Grober Zapf-Check: starker Fall im Intervall."""
    if i + 1 >= len(ser):
        return False
    a, b = ser[i], ser[i + 1]
    if a["unten"] is None or b["unten"] is None:
        return True
    return (b["unten"] - a["unten"]) < -2.0 or \
        (b["mitte"] or 0) - (a["mitte"] or 0) < -2.0


def bins_bilden(ser):
    """Heizraten je Schichtungs-Bin (Median ueber Intervalle)."""
    reihen = [(0, 4), (4, 8), (8, 12), (12, 16), (16, 1e9)]
    akku = {b: {"start": [], "rate": [], "n": 0} for b in reihen}
    for i in range(len(ser) - 1):
        a, b = ser[i], ser[i + 1]
        if a["unten"] is None or a["mitte"] is None or a["oben"] is None:
            continue
        if (a["k"] or 0) < 0.99:
            continue
        dt_min = (b["t"] - a["t"]).total_seconds() / 60.0
        if dt_min <= 0 or dt_min > 30:
            continue
        if b["unten"] is None or b["mitte"] is None or b["oben"] is None:
            continue
        if _zapfung_dazwischen(ser, i):
            continue
        h = dt_min / 60.0
        # Nur echte Heizintervalle (wie zielraten): unten muss steigen,
        # sonst sind es Zapf-/Umschaltphasen mit Kompressor-an ohne
        # Waermeeintrag unten - die wuerden den Fit auf ~0 druecken.
        if (b["unten"] - a["unten"]) / h <= 0.2:
            continue
        delta = a["mitte"] - a["unten"]
        for lo, hi in reihen:
            if lo <= delta < hi:
                akku[(lo, hi)]["start"].append((a["unten"], a["mitte"], a["oben"]))
                akku[(lo, hi)]["rate"].append((
                    (b["unten"] - a["unten"]) / h,
                    (b["mitte"] - a["mitte"]) / h,
                    (b["oben"] - a["oben"]) / h))
                akku[(lo, hi)]["n"] += 1
                break
    out = {}
    for bnd, v in akku.items():
        if v["n"] == 0:
            continue
        start = tuple(st.median([s[j] for s in v["start"]]) for j in range(3))
        rate = tuple(st.median([s[j] for s in v["rate"]]) for j in range(3))
        name = f"{bnd[0]:g}-{bnd[1]:g}" if bnd[1] < 1e8 else f">{bnd[0]:g}"
        out[name] = {"start": start, "rate": rate, "n": v["n"]}
    return out


def ruhe_intervalle(ser):
    """Ruheintervalle (Kompressor aus, kein starker Fall)."""
    out = []
    for i in range(len(ser) - 1):
        a, b = ser[i], ser[i + 1]
        if a["unten"] is None or b["unten"] is None:
            continue
        if (a["k"] or 0) > 0.01 or (b["k"] or 0) > 0.01:
            continue
        dt_min = (b["t"] - a["t"]).total_seconds() / 60.0
        if dt_min <= 0 or dt_min > 30:
            continue
        if _zapfung_dazwischen(ser, i):
            continue
        out.append((a, b, dt_min))
    return out


def _rate_modell(parameter, start, dt_min=15.0):
    s = Speicher(parameter, start_unten=start[0], start_mitte=start[1],
                 start_oben=start[2])
    s.schritt(dt_min * 60.0, kompressor_ein=True)
    t = s.temperaturen
    h = dt_min / 60.0
    return ((t["unten"] - start[0]) / h, (t["mitte"] - start[1]) / h,
            (t["oben"] - start[2]) / h)


def _fehler_heiz(p, bins):
    """Robuste Heiz-Guete: Huber-artig begrenzte quadratische Fehler.

    Ein einzelner Bin mit wenigen Intervallen (z. B. Sommer >16 mit
    n=6) darf den Fit nicht dominieren; grosse Abweichungen werden
    auf 25 (K/h)^2 je Knoten gedeckelt.
    """
    q = []
    for mess in bins.values():
        ist = _rate_modell(p, mess["start"])
        for j in range(3):
            fehler = (ist[j] - mess["rate"][j]) ** 2
            q.append(min(fehler, 25.0))
    return math.sqrt(sum(q) / len(q)) if q else 1e9


def _fehler_ruhe(p, ruhe):
    q = []
    for a, b, dt_min in ruhe:
        if a["mitte"] is None or a["oben"] is None or b["mitte"] is None or b["oben"] is None:
            continue
        s = Speicher(p, start_unten=a["unten"], start_mitte=a["mitte"],
                     start_oben=a["oben"])
        s.schritt(dt_min * 60.0, kompressor_ein=False)
        t = s.temperaturen
        q.append((t["unten"] - b["unten"]) ** 2)
        q.append((t["mitte"] - b["mitte"]) ** 2)
        q.append((t["oben"] - b["oben"]) ** 2)
    return math.sqrt(sum(q) / len(q)) if q else 1e9



def _suche(p0, fehler_fn, felder, runden=10):
    best, best_q = p0.kopie(), fehler_fn(p0.kopie())
    for _ in range(runden):
        verbessert = False
        for feld, faktor, minv, maxv in felder:
            for richtung in (faktor, 1.0 / faktor):
                kand = best.kopie()
                neu = min(max(getattr(kand, feld) * richtung, minv), maxv)
                if abs(neu - getattr(kand, feld)) < 1e-9:
                    continue
                setattr(kand, feld, neu)
                q = fehler_fn(kand)
                if q < best_q - 1e-4:
                    best, best_q, verbessert = kand, q, True
        if not verbessert:
            break
    return best, best_q


def main():
    quelle = sys.argv[1] if len(sys.argv) > 1 else "sommer"
    pfad = QUELLEN[quelle]
    print(f"Quelle: {quelle} ({pfad})")
    zeilen = lade(pfad)
    ser = _intervalle(zeilen)
    bins = bins_bilden(ser)
    ruhe = ruhe_intervalle(ser)
    print(f"Zeilen {len(zeilen)}, 15-min-Fenster {len(ser)}, "
          f"Heiz-Bins {sum(v['n'] for v in bins.values())}, Ruheintervalle {len(ruhe)}")
    for name, m in bins.items():
        print(f"  Bin {name}: start={tuple(round(x,1) for x in m['start'])} "
              f"rate={tuple(round(x,2) for x in m['rate'])} n={m['n']}")

    start = SpeicherParameter.gemessen_oktober_2026()
    print(f"\nOktober-Start: Heizfehler={_fehler_heiz(start, bins):.3f} "
          f"Ruhefehler={_fehler_ruhe(start, ruhe[:400]):.3f}")

    felder_heiz = [
        ("heizleistung_w", 1.15, 300.0, 5000.0),
        ("leistung_pro_k", 1.30, 0.0, 200.0),
        ("einspeisung_anteil_unten", 1.20, 0.0, 1.0),
        ("verteilung_pro_k", 1.40, 0.0, 1.0),
        ("konvektion_an_w_k", 1.40, 0.1, 30000.0),
        ("konvektion_oben_an_w_k", 1.40, 0.1, 15000.0),
    ]
    best, q = _suche(start, lambda p: _fehler_heiz(p, bins), felder_heiz)
    print(f"Nach Heizfit: Fehler={q:.3f}")

    felder_ruhe = [
        ("verlust_w_k", 1.25, 0.2, 30.0),
        ("verlust_oben_anteil", 1.30, 0.01, 1.0),
        ("konvektion_aus_w_k", 1.40, 0.0, 400.0),
        ("konvektion_oben_aus_w_k", 1.40, 0.0, 400.0),
        ("umgebung_c", 1.05, 0.0, 30.0),
    ]
    ruhe_sample = ruhe[::max(1, len(ruhe) // 400)][:400] if ruhe else ruhe
    best, q2 = _suche(best, lambda p: _fehler_ruhe(p, ruhe_sample), felder_ruhe)
    print(f"Nach Ruhefit: Fehler={q2:.3f} (Sample {len(ruhe_sample)}/{len(ruhe)})")

    print(f"\n=== {quelle.upper()} PARAMETER ===")
    felder_ausgabe = (
        "volumen_l", "heizleistung_w", "leistung_pro_k", "leistung_referenz_c",
        "einspeisung_anteil_unten", "verteilung_pro_k", "konvektion_an_w_k",
        "konvektion_oben_an_w_k", "konvektion_aus_w_k",
        "konvektion_oben_aus_w_k", "verlust_w_k", "verlust_oben_anteil",
        "umgebung_c", "waerme_verteilt")
    for f in felder_ausgabe:
        print(f"    {f}={getattr(best, f)!r},")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

