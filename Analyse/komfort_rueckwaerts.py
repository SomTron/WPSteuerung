# -*- coding: utf-8 -*-
"""Rueckwaerts-Lernen aus den CSV-Logs: Wann fiel 'oben' unter 40 C?

Live zaehlt die Komfort-Erkennung Verletzungen nur bei ausgeschaltetem
Kompressor und ausserhalb der Nachtsperre (19-8 Uhr) - ausgerechnet zur
Haupt-Duschzeit ab 19 Uhr wird nichts gezaehlt. Dieses Skript zaehlt die
Episoden offline aus den CSVs nach, getrennt nach Kompressor an/aus und
Tageszeit, und rechnet je Episode das nutzbare Volumen (300 l, >=40 C).
Legionellen-Fahrten (Modus oder oben>=55 C) sind keine Verletzungen.

Aufruf: python Analyse\\komfort_rueckwaerts.py [csv_pfade...]
"""

import glob
import os
import statistics
import sys
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "Steuerung"))

import pandas as pd  # noqa: E402
from boiler_modell import schaetze_warmwasser  # noqa: E402

NUTZTEMP_C = 40.0
VOLUMEN_L = 300.0
UNTER40_C = 40.0


def _spalten(df):
    cols = {c.lower(): c for c in df.columns}

    def finde(*namen):
        for n in namen:
            if n in cols:
                return cols[n]
        return None

    return {
        "zeit": finde("zeitstempel", "timestamp", "zeit"),
        "oben": finde("t_oben", "oben"),
        "mittig": finde("t_mittig", "t_mitte", "mittig", "mitte"),
        "unten": finde("t_unten", "unten"),
        "komp": finde("kompressor", "komp_ein", "kompressor_ein"),
        "modus": finde("modus", "active_rule", "regel"),
        "acp": finde("acpower", "ac_power"),
        "feed": finde("feedinpower", "feedin"),
        "soc": finde("soc"),
    }


def lade(pfade):
    frames = []
    for p in pfade:
        try:
            df = pd.read_csv(p, low_memory=False)
        except Exception as exc:  # noqa: BLE001
            print(f"Uebersprungen {p}: {exc}")
            continue
        if df.empty:
            continue
        sp = _spalten(df)
        if sp["zeit"] is None or sp["oben"] is None:
            print(f"Uebersprungen {p}: keine Zeit/Ober-Spalte ({list(df.columns)[:12]})")
            continue

        def num(name, _df=df, _sp=sp):
            return pd.to_numeric(_df[_sp[name]], errors="coerce") if _sp[name] else None

        frames.append(pd.DataFrame({
            "ts": pd.to_datetime(df[sp["zeit"]], errors="coerce"),
            "oben": num("oben"), "mittig": num("mittig"), "unten": num("unten"),
            "komp": df[sp["komp"]] if sp["komp"] else None,
            "modus": df[sp["modus"]].astype(str) if sp["modus"] else None,
            "acp": num("acp"), "feed": num("feed"), "soc": num("soc"),
        }))
    if not frames:
        return None
    ges = pd.concat(frames, ignore_index=True)
    ges = ges.dropna(subset=["ts", "oben"]).sort_values("ts")
    ges = ges.drop_duplicates(subset=["ts", "oben", "mittig", "unten"])
    return ges.reset_index(drop=True)


def _komp_an(wert):
    if wert is None:
        return False
    return str(wert).strip().lower() in ("true", "1", "1.0", "ein", "on", "yes")


def fenster(h):
    if 8 <= h < 11:
        return "Morgen 08-11"
    if 11 <= h < 14:
        return "Mittag 11-14"
    if 14 <= h < 17:
        return "Nachmittag 14-17"
    if 17 <= h < 19:
        return "Abend 17-19"
    if 19 <= h < 22:
        return "Duschen 19-22 (Sperre)"
    return "Nacht 22-08 (Sperre)"


def episoden(sub):
    """Zusammenhaengende Bloecke mit oben<40; Luecke >30 min trennt."""
    eps = []
    buf = []
    letzte = None
    for idx, row in sub.iterrows():
        ts = row["ts"]
        if buf and (ts - letzte).total_seconds() > 1800:
            eps.append(buf)
            buf = []
        if row["oben"] < UNTER40_C:
            buf.append(idx)
        elif buf:
            eps.append(buf)
            buf = []
        letzte = ts
    if buf:
        eps.append(buf)
    return eps


def _vol(r):
    if pd.isna(r.get("mittig")) and pd.isna(r.get("unten")):
        return None
    try:
        v, _a = schaetze_warmwasser(
            {"unten": None if pd.isna(r["unten"]) else float(r["unten"]),
             "mittig": None if pd.isna(r["mittig"]) else float(r["mittig"]),
             "oben": float(r["oben"])},
            volumen_l=VOLUMEN_L, nutztemp_c=NUTZTEMP_C)
        return float(v)
    except Exception:  # noqa: BLE001
        return None


def main(argv):
    basis = os.path.dirname(os.path.abspath(__file__))
    if len(argv) > 1:
        pfade = argv[1:]
    else:
        pfade = sorted(glob.glob(os.path.join(
            basis, "..", "logs", "csv_2026-12-11", "csv_log", "heizungsdaten*.csv")))
        extra = os.path.join(basis, "..", "logs", "heizungsdaten_10.2026.csv")
        if os.path.exists(extra):
            pfade.append(extra)
    print("Dateien:", [os.path.basename(p) for p in pfade])
    df = lade(pfade)
    if df is None or df.empty:
        print("Keine Daten geladen.")
        return 1
    # Plausible Zeitraeume: Uhr-Reset (1970) und Altdaten vor der
    # aktuellen Steuerungsgeneration wuerden jede Statistik verfaelschen.
    df = df[(df["ts"] >= "2026-08-01") & (df["ts"] <= "2027-01-01")]
    df = df.reset_index(drop=True)
    tage = max(df["ts"].dt.date.nunique(), 1)
    print(f"Zeilen {len(df)}  Zeitraum {df['ts'].min()} .. {df['ts'].max()}  Tage {tage}")

    if df["modus"].notna().any():
        leg = df["modus"].str.contains("egionell", case=False, na=False)
    else:
        leg = pd.Series(False, index=df.index)
    df["legionelle"] = leg | (df["oben"] >= 55.0)
    df["komp_an"] = df["komp"].apply(_komp_an)
    df["stunde"] = df["ts"].dt.hour

    unter = df[(df["oben"] < UNTER40_C) & (~df["legionelle"])].copy()
    print(f"\nZeilen oben<40C (ohne Legionelle): {len(unter)} "
          f"({len(unter)/max(len(df),1)*100:.1f} %)")
    print("\n--- nach Stunde: gesamt / Kompressor aus / an ---")
    gesamt_h = df.groupby("stunde").size()
    aus_h = unter[~unter["komp_an"]].groupby("stunde").size()
    an_h = unter[unter["komp_an"]].groupby("stunde").size()
    for h in range(24):
        tot = int(gesamt_h.get(h, 0))
        aus = int(aus_h.get(h, 0))
        an = int(an_h.get(h, 0))
        ant = (aus + an) / tot * 100 if tot else 0.0
        print(f"  {h:02d}h: {aus+an:6d} ({ant:4.1f} %)  aus {aus:6d}  an {an:6d}")

    print("\n--- Episoden (oben<40 zusammenhaengend, Luecke>30min trennt) ---")
    zeilen = []
    for buf in episoden(unter):
        sub = unter.loc[buf]
        if sub.empty:
            continue
        vols = [v for v in (_vol(r) for _i, r in sub.iterrows()) if v is not None]
        zeilen.append({
            "start": sub["ts"].iloc[0],
            "dauer_min": (sub["ts"].iloc[-1] - sub["ts"].iloc[0]).total_seconds() / 60.0,
            "fenster": fenster(int(sub["stunde"].iloc[0])),
            "oben_min": float(sub["oben"].min()),
            "unten_min": float(sub["unten"].min()) if sub["unten"].notna().any() else None,
            "komp_anteil": float(sub["komp_an"].mean()),
            "vol_start_l": vols[0] if vols else None,
            "vol_min_l": min(vols) if vols else None,
            "feed_max_w": float(sub["feed"].max()) if sub["feed"].notna().any() else None,
            "soc_max": float(sub["soc"].max()) if sub["soc"].notna().any() else None,
        })
    print(f"Episoden gesamt {len(zeilen)} ({len(zeilen)/tage:.2f}/Tag)")
    nach = defaultdict(list)
    for z in zeilen:
        nach[z["fenster"]].append(z)
    for name in ["Morgen 08-11", "Mittag 11-14", "Nachmittag 14-17",
                 "Abend 17-19", "Duschen 19-22 (Sperre)", "Nacht 22-08 (Sperre)"]:
        lst = nach.get(name, [])
        if not lst:
            print(f"  {name}: 0")
            continue
        aus_lst = [z for z in lst if z["komp_anteil"] < 0.5]
        vmin = [z["vol_min_l"] for z in lst if z["vol_min_l"] is not None]
        vtxt = f" VolMin-Median {statistics.median(vmin):.0f} l" if vmin else ""
        print(f"  {name}: {len(lst)} ({len(lst)/tage:.2f}/Tag), davon aus "
              f"{len(aus_lst)}, Median-Dauer "
              f"{statistics.median([z['dauer_min'] for z in lst]):.0f} min{vtxt}")

    print("\n--- Kompressor AUS (echte Unterversorgung), laengste 25 ---")
    for z in sorted([z for z in zeilen if z["komp_anteil"] < 0.5],
                    key=lambda z: -z["dauer_min"])[:25]:
        print(f"  {z['start']} {z['fenster']:24s} {z['dauer_min']:6.0f} min "
              f"oben_min {z['oben_min']:4.1f} unten_min "
              f"{None if z['unten_min'] is None else round(z['unten_min'])} "
              f"Vol {z['vol_start_l']}/{z['vol_min_l']} l "
              f"FeedMax {z['feed_max_w']} SOCmax {z['soc_max']}")
    print("\n--- Zusatz: nutzbares Volumen < 45 l (Live-Verletzungsschwelle) je Fenster ---")
    # Volumen fuer alle Zeilen ausserhalb der Legionelle ( Stichprobe je
    # Minute reicht: 10-s-Takt wuerde dieselbe Minute sechsmal zaehlen).
    sample = unter.iloc[::6].copy()
    sample["vol"] = float("nan")
    for _i, r in sample.iterrows():
        v = _vol(r)
        if v is not None:
            sample.loc[_i, "vol"] = v
    sample["fenster"] = sample["stunde"].apply(lambda h: fenster(int(h)))
    # Nenner: alle Minuten des Fensters (Stichprobe aus Gesamtdaten)
    alle_s = df.iloc[::6].copy()
    alle_s["fenster"] = alle_s["stunde"].apply(lambda h: fenster(int(h)))
    nenner = alle_s.groupby("fenster").size()
    for name in ["Morgen 08-11", "Mittag 11-14", "Nachmittag 14-17",
                 "Abend 17-19", "Duschen 19-22 (Sperre)"]:
        sub = sample[(sample["fenster"] == name) & (sample["vol"] < 45.0)]
        aus_sub = sub[~sub["komp_an"]]
        n = int(nenner.get(name, 0))
        print(f"  {name}: {len(sub)} Min-Stichproben <45 l "
              f"({len(sub)/n*100 if n else 0:.1f} % des Fensters), "
              f"davon Kompressor aus {len(aus_sub)}")

    print("\n--- Kompressor AN (heizt, bleibt aber <40 C oben) ---")
    for z in sorted([z for z in zeilen if z["komp_anteil"] >= 0.5],
                    key=lambda z: -z["dauer_min"])[:15]:
        print(f"  {z['start']} {z['fenster']:24s} {z['dauer_min']:6.0f} min "
              f"oben_min {z['oben_min']:4.1f} VolMin {z['vol_min_l']} l")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
