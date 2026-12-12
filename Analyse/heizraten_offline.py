# -*- coding: utf-8 -*-
"""Offline-Heizraten aus heizungsdaten-CSVs - Verschlechterung erkennen.

Nachbau der Live-Gates der LearningEngine auf den Rohdaten (~13-s-Takt):
Kompressor-Zyklen >= 30 min, Anstieg unten >= 0,5 K, Sensoren ok - und
Zusatz Offline: keine Zapfung WAeHREND des Laufs. Die CSV kennt keine
Usage-Events; als Proxy gilt ein Intervall mit d(unten) <= -1,0 K oder ein
kumulativer Rueckgang vom Lauf-Maximum > 2,0 K (eine echte Zapfung zieht
"unten" um mehrere K herunter, ruhiges Heizen nicht). Der Proxy ist
groeber als die Live-Erkennung - die Auswertung ist ein FRUEHINDIKATOR,
kein Ersatz fuer den Live-Trend (der in der Steuerung persistiert wird).

Vergleiche je Saison und Monat: letzte 10 vs. vorherige 10, erste 10 vs.
letzte 10 (Langzeit), letzter voller Monat vs. Vormonat. Roh-Raten aus
Endpunktmessung liegen systematisch ueber der Live-EWMA (Glaettung +
Sprungdeckel) - vergleichbar ist die RELATIVE Aenderung, nicht der
Absolutwert. Saesonale Aussentemperatur (Winter: COP/Eis) kann eine
Verschlechterung vortaeuschen - darum Saison- und Monatsvergleiche.

Aufruf:
    python Analyse/heizraten_offline.py [CSV-Datei|Verzeichnis ...]
Ohne Argument: Steuerung/csv log/heizungsdaten*.csv im Repo. Gleiche
Inhalte (Kopien in logs/) werden per SHA-256 dedupliziert; ueberlappende
Zyklen (gleiche Startzeit) einmal gezaehlt.
"""
import csv
import glob
import hashlib
import os
import statistics
import sys
from collections import defaultdict
from datetime import datetime

MIN_DAUER_MIN = 30.0
MIN_ANSTIEG_K = 0.5
ZAPF_SCHRITT_K = -1.0
ZAPF_RUECKGANG_K = 2.0
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_VERZ = os.path.join(REPO, "Steuerung", "csv log")


def _f(w):
    try:
        return float(str(w).replace(",", ".").strip())
    except (TypeError, ValueError):
        return None


def _ts(w):
    try:
        return datetime.strptime(str(w).strip()[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _an(r):
    return str(r.get("Kompressor", "")).strip() in (
        "1", "EIN", "ein", "True", "true")


def _saison(m):
    return {12: "winter", 1: "winter", 2: "winter", 3: "fruehling",
            4: "fruehling", 5: "fruehling", 6: "summer", 7: "summer",
            8: "summer", 9: "herbst", 10: "herbst", 11: "herbst"}[m]


def dateien_sammeln(pfade):
    """CSV-Dateien -> disjunkte Auswahl (identische Inhalte einmal)."""
    gesehen, auswahl = {}, []
    for p in pfade:
        kandidaten = sorted(glob.glob(os.path.join(p, "heizungsdaten*.csv"))) \
            if os.path.isdir(p) else [p]
        for datei in kandidaten:
            if not os.path.isfile(datei):
                continue
            with open(datei, "rb") as fh:
                h = hashlib.sha256(fh.read(1 << 20)).hexdigest()[:16]
            if h in gesehen:
                continue
            gesehen[h] = datei
            auswahl.append(datei)
    return auswahl


def zyklen_aus_datei(pfad):
    """Kompressor-Zyklen einer CSV (Start/Ende/unten/Zapf-Proxy)."""
    zeilen = []
    with open(pfad, encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            t = _ts(r.get("Zeitstempel"))
            if t:
                zeilen.append((t, r))
    zeilen.sort(key=lambda x: x[0])
    zyklen, lauf, vorher_unten, max_unten, zapf = [], None, None, None, False
    for t, r in zeilen:
        unten = _f(r.get("T_Unten"))
        if _an(r):
            if lauf is None:
                lauf = {"start": t, "unten_start": unten}
                max_unten, zapf = unten, False
            if unten is not None:
                if vorher_unten is not None and (unten - vorher_unten) <= ZAPF_SCHRITT_K:
                    zapf = True
                if max_unten is None or unten > max_unten:
                    max_unten = unten
                elif max_unten - unten > ZAPF_RUECKGANG_K:
                    zapf = True
            vorher_unten = unten
        elif lauf is not None:
            lauf["ende"] = t
            lauf["unten_ende"] = unten
            lauf["zapf_proxy"] = zapf
            zyklen.append(lauf)
            lauf, vorher_unten, max_unten = None, None, None
    return zyklen


def auswerten(pfade):
    """(Dateien, alle deduplizierten Zyklen, zaehlfaehige Zyklen mit Rate)."""
    dateien = dateien_sammeln(pfade)
    alle = []
    for d in dateien:
        try:
            alle.extend(zyklen_aus_datei(d))
        except OSError as e:
            print(f"WARNUNG: {d} nicht lesbar ({e})", file=sys.stderr)
    alle.sort(key=lambda z: z["start"])
    dedup, gesehen = [], set()
    for z in alle:
        schluessel = (z["start"].isoformat(), z["unten_start"])
        if schluessel in gesehen:
            continue
        gesehen.add(schluessel)
        dedup.append(z)
    zaehlbar = []
    for z in dedup:
        dauer_min = (z["ende"] - z["start"]).total_seconds() / 60.0
        if dauer_min < MIN_DAUER_MIN or z["zapf_proxy"]:
            continue
        u0, u1 = z["unten_start"], z["unten_ende"]
        if u0 is None or u1 is None or (u1 - u0) < MIN_ANSTIEG_K:
            continue
        zaehlbar.append({**z, "dauer_min": dauer_min,
                         "rate": (u1 - u0) / (dauer_min / 60.0),
                         "saison": _saison(z["start"].month),
                         "monat": z["start"].strftime("%Y-%m")})
    return dateien, dedup, zaehlbar


def _mittel(w):
    return statistics.fmean(w) if w else None


def _vergleich(label, neu, alt):
    if neu is None or alt is None or not alt:
        return f"{label}: (keine Daten)"
    d = (neu - alt) / alt * 100.0
    pfeil = "^" if d > 5 else ("v" if d < -5 else "=")
    return f"{label}: {neu:.2f} vs. {alt:.2f} C/h ({d:+.1f} %, Pfeil {pfeil})"


def _vergleich_monate(monat_alt, monat_neu, nach_monat):
    alt, neu = nach_monat[monat_alt], nach_monat[monat_neu]
    d = (_mittel(neu) - _mittel(alt)) / _mittel(alt) * 100.0
    print(f"   {monat_neu} vs. {monat_alt}: {_mittel(neu):.2f} vs. "
          f"{_mittel(alt):.2f} C/h ({d:+.1f} %, n={len(neu)}/{len(alt)})")


def main(argv):
    pfade = argv[1:] or [DEFAULT_VERZ]
    dateien, alle, zaehlbar = auswerten(pfade)
    print("=" * 78)
    print("LOKALE HEIZRATEN-AUSWERTUNG (CSV, ohne Zapfung im Lauf, >=30 min)")
    print("=" * 78)
    for d in dateien:
        print(f"  Datei: {d} ({os.path.getsize(d) / 1e6:.1f} MB)")
    if not alle:
        print("Keine Kompressor-Zyklen gefunden.")
        return 1
    print(f"\nZyklen gesamt (dedupliziert): {len(alle)}  "
          f"Zeitraum: {alle[0]['start']} .. {alle[-1]['start']}")
    print(f"Zaehlfaehig (offline-Gates):    {len(zaehlbar)}")
    if not zaehlbar:
        print("Keine zaehlfaehigen Zyklen.")
        return 1
    nach_saison, nach_monat = defaultdict(list), defaultdict(list)
    for z in zaehlbar:
        nach_saison[z["saison"]].append(z["rate"])
        nach_monat[z["monat"]].append(z["rate"])
    for saison in ("winter", "fruehling", "summer", "herbst"):
        raten = nach_saison.get(saison, [])
        if not raten:
            continue
        print(f"\n-- Saison: {saison} (n={len(raten)}) --")
        print(f"   {_vergleich('letzte10 vs vorherige10', _mittel(raten[-10:]), _mittel(raten[-20:-10]) if len(raten) >= 20 else None)}")
        print(f"   {_vergleich('letzte10 vs erste10 (Langzeit)', _mittel(raten[-10:]), _mittel(raten[:10]))}")
        print(f"   Median: {statistics.median(raten):.2f} C/h | "
              f"Spanne {min(raten):.2f}..{max(raten):.2f} C/h | "
              f">6 C/h: {sum(1 for r in raten if r > 6.0)}")
    monate = sorted(nach_monat)
    kandidaten = [m for m in monate if len(nach_monat[m]) >= 14]
    if len(kandidaten) >= 2:
        print("\n-- Letzter voller Monat vs. Vormonat --")
        _vergleich_monate(kandidaten[-2], kandidaten[-1], nach_monat)
    print("\n-- Monatsmittel (zaehlfaehige Zyklen) --")
    for monat in monate:
        r = nach_monat[monat]
        print(f"   {monat}: n={len(r):3d}  Mittel {_mittel(r):5.2f} C/h  "
              f"Median {statistics.median(r):5.2f} C/h")
    gesamt = [z["rate"] for z in zaehlbar]
    print("\n-- Gesamt --")
    print(f"   {_vergleich('letzte10 vs erste10', _mittel(gesamt[-10:]), _mittel(gesamt[:10]))}")
    print(f"   {_vergleich('letzte10 vs vorherige10', _mittel(gesamt[-10:]), _mittel(gesamt[-20:-10]) if len(gesamt) >= 20 else None)}")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
