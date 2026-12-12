# -*- coding: utf-8 -*-
# Teil 2: Zeitfenster + Zeilen-Zeitstempel-Helfer (wird beim Erstellen angehaengt).
"""Gesamt-Analyse-Paket: alle Datenarten in EINEM ZIP - fuer eine Zeitspanne.

Anlass (Dezember 2026): Die Manager-Optionen 9/14/16/18/21 laden jede
Datenart einzeln hoch. Fuer eine Auswertung ueber einen Zeitraum musste man
fuenf Uploads fahren und die Teile von Hand wieder zusammensuchen. Option 28
baut daraus ein Paket: Betriebs-/Error-Log, Heizdaten-CSV,
Entscheidungslog (inkl. Tages-KPIs), Zyklus-CSV und Lernstand in einem
beliebigen Zeitfenster, plus ``MANIFEST.json``.

Variabel statt fest "letzter Monat" - weil die Spanne der Auswertung folgt
("letzte 7 Tage" nach einem Vorfall, "letzter Monat" fuer den Monatsvergleich,
ein bestimmter Monat fuer die Rueckschau). Eingabe des Managers: Zahl =
letzte N Tage (Default 30), ``JJJJ-MM`` = dieser Kalendermonat.

Ehrlichkeit der Abdeckung: Nicht jede Datenart reicht gleich weit zurueck.
Betriebs-/Error-Log rotieren nach 14 Tagen / 60 MB (logging_config), das
Entscheidungslog nach 8 Generationen a ~8 MB (Tages-KPIs ueberleben 90 Tage),
CSV und Zyklen werden monatlich archiviert und wachsen unbegrenzt. Das
Manifest nennt je Datenart das tatsaechlich enthaltene Zeitfenster - aus den
Inhalten selbst gelesen, nicht aus dem Wunschfenster. Ein Paket "letzter
Monat" enthaelt deshalb beim Log nur die letzten ~14 Tage, und das steht
dann so drin, statt einen Monat zu behaupten.

Version/Revision im Paket: Entscheidungslog (``rev`` je Zeile) und Zyklen-CSV
(``rev``-Spalte) tragen die Git-Revision je Eintrag. Das Betriebslog traegt
sie nur in der Startzeile je Neustart ("Start WPSteuerung | GitHub-Rev: ..."),
die Heizdaten-CSV gar keine (20-Spalten-Vertrag). Das Manifest ersetzt diese
Luecken: Es scannt je Datei die enthaltenen Revisionen und nennt die aktuelle
Revision (`code_revision`), Host und Erzeugungszeit.

Aufruf als Skript (vom WP-Manager, Option 28):
    python3 gesamtpaket.py --von 2026-11-12 --bis 2026-12-12 \
        --out-dir /tmp/x --label gesamtanalyse --max-bytes 209715200
    (--von/--bis fehlen = Default-Fenster: letzte 30 Tage)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import socket
import sys
import zipfile
from datetime import date, datetime, time, timedelta
from typing import Dict, List, Optional, Tuple

import code_revision
from datenbestand import ART_ORDNER, bestand, kompressionsfaktor, nach_budget

_RE_LOG_TS = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})")
_RE_MONAT = re.compile(r"^(\d{4})-(\d{2})$")
_RE_REV_TEXT = re.compile(r"GitHub-Rev:\s*([0-9a-f]{7,40}\+?)")
_RE_REV_JSON = re.compile(r'"rev"\s*:\s*"([^"]+)"')
_HASH_CHUNK = 1024 * 1024


# ------------------------------------------------------------------ Zeit

def fenster_fuer(
    angabe: str, heute: Optional[date] = None
) -> Tuple[datetime, datetime]:
    """Eingabe -> [von, bis). Zahl = letzte N Tage, JJJJ-MM = Kalendermonat.

    Leer/ungueltig faellt auf die letzten 30 Tage zurueck (der Manager
    validiert vorher; das ist nur die Netz-Untergrenze). Rueckgabe ist naive
    Lokalzeit (wie alle Log-Zeitstempel auf dem Pi): 00:00 des ersten Tags
    bis 00:00 des Tages NACH dem letzten Tag.
    """
    heute = heute or date.today()
    text = (angabe or "").strip()
    treffer = _RE_MONAT.match(text)
    if treffer:
        jahr, monat = int(treffer.group(1)), int(treffer.group(2))
        if 1 <= monat <= 12:
            start = date(jahr, monat, 1)
            ende = date(jahr + (monat == 12), monat % 12 + 1, 1)
            return (datetime.combine(start, time.min),
                    datetime.combine(ende, time.min))
    try:
        tage = int(text)
        if tage <= 0:
            raise ValueError
    except ValueError:
        tage = 30
    start_tag = heute - timedelta(days=tage - 1)
    return (datetime.combine(start_tag, time.min),
            datetime.combine(heute + timedelta(days=1), time.min))


def _parse_ts_roh(roh: str) -> Optional[datetime]:
    """'2026-12-11 19:00:03' oder ISO (ggf. mit Z/Offset) -> naive datetime."""
    text = (roh or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1]
    try:
        wert = datetime.fromisoformat(text)
    except ValueError:
        return None
    if wert.tzinfo is not None:
        wert = wert.replace(tzinfo=None)
    return wert


def _log_zeile_ts(zeile: str) -> Optional[datetime]:
    treffer = _RE_LOG_TS.match(zeile)
    if not treffer:
        return None
    return _parse_ts_roh(f"{treffer.group(1)} {treffer.group(2)}")


def _csv_zeile_ts(zeile: str, spalte: int) -> Optional[datetime]:
    teile = zeile.rstrip("\r\n").split(",")
    if len(teile) <= spalte:
        return None
    return _parse_ts_roh(teile[spalte])


def _semikolon_zeile_ts(zeile: str, spalte: int) -> Optional[datetime]:
    teile = zeile.rstrip("\r\n").split(";")
    if len(teile) <= spalte:
        return None
    return _parse_ts_roh(teile[spalte])


def _jsonl_zeile_ts(zeile: str) -> Optional[datetime]:
    try:
        eintrag = json.loads(zeile)
    except (ValueError, TypeError):
        return None
    if not isinstance(eintrag, dict):
        return None
    return _parse_ts_roh(str(eintrag.get("ts") or eintrag.get("tag") or ""))


# ------------------------------------------------------------------meta

def _sha256(pfad: str) -> str:
    h = hashlib.sha256()
    with open(pfad, "rb") as f:
        while True:
            block = f.read(_HASH_CHUNK)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def _revisionen_in_datei(pfad: str, art: str, max_n: int = 8) -> List[str]:
    """Git-Revisionen, die IN der Datei stecken (bis max_n verschiedene).

    Quellen je Datenart: Betriebs-/Error-Log die Startzeile ("GitHub-Rev:"),
    Entscheidungslog das "rev"-Feld je Zeile, Zyklen-CSV die rev-Spalte
    (letzte Spalte - als ; getrennt). Heizdaten-CSV/Lernstand tragen keine
    Revision: leere Liste - ehrlich, statt zu raten. Das Manifest nennt dann
    die aktuelle Revision des Pakets, und der Zeitraum grenzt die Datei ein.
    """
    gefunden: List[str] = []
    try:
        with open(pfad, encoding="utf-8-sig", errors="replace") as f:
            for zeile in f:
                treffer = None
                if art in ("log", "errorlog"):
                    m = _RE_REV_TEXT.search(zeile)
                    treffer = m.group(1) if m else None
                elif art == "jsonl":
                    m = _RE_REV_JSON.search(zeile)
                    treffer = m.group(1) if m else None
                elif art == "zyklen" and "update_star=" not in zeile:
                    # rev ist die letzte Spalte der Zyklen-CSV (siehe
                    # cycle_logging); Kopfzeile + Altzeilen ohne Wert fallen
                    # als "rev"/leer heraus.
                    spalten = zeile.rstrip("\r\n").split(";")
                    if len(spalten) >= 2:
                        roh = spalten[-1].strip().strip('"')
                        if roh and roh != "rev" and roh != "unbekannt":
                            treffer = roh if re.fullmatch(
                                r"[0-9a-f]{7,40}\+?", roh) else None
                if treffer and treffer not in gefunden:
                    gefunden.append(treffer)
                    if len(gefunden) >= max_n:
                        break
    except OSError:
        return []
    return gefunden


def _rein_text(zeile: str, art: str, erste: bool) -> bool:
    """True = Kopf-/Meta-Zeile, die immer mitdarf (CSV-Kopfzeile)."""
    if not erste:
        return False
    if art == "csv":
        return "Zeitstempel" in zeile or "T_Oben" in zeile
    if art == "zyklen":
        return zeile.startswith("start")
    return False


# ------------------------------------------------------------- Slicing

def _ts_fuer_zeile(zeile: str, art: str, erste: bool) -> Optional[datetime]:
    """Zeitstempel einer Datenzeile je nach Art - oder None (Kopf/Deko)."""
    if art in ("log", "errorlog"):
        return _log_zeile_ts(zeile)
    if art == "csv":
        if erste and _rein_text(zeile, art, True):
            return None
        return _csv_zeile_ts(zeile, 0)
    if art == "zyklen":
        if erste and _rein_text(zeile, art, True):
            return None
        return _semikolon_zeile_ts(zeile, 0)
    if art == "jsonl":
        return _jsonl_zeile_ts(zeile)
    return None


def _datei_ins_zip(zf: zipfile.ZipFile, pfad: str, arcname: str,
                   art: str, von: datetime, bis: datetime) -> dict:
    """Packt EINE Datei ins ZIP - bei zeitgestempelten Arten nur das Fenster.

    Rueckgabe: Manifest-Daten zur Datei (Zeilen, Zeitraum, Revs, SHA-256 der
    ORIGINALdatei - die Pruefsumme beschreibt die Quelle, nicht den Schnitt;
    der Schnitt ist ueber zeilen_im_fenster/zeitraum nachvollziehbar).
    """
    info: dict = {
        "datei": os.path.basename(pfad),
        "art": art,
        "zeilen_gesamt": 0,
        "zeilen_im_fenster": 0,
        "zeitraum": None,
        "revisionen": [],
        "sha256": "",
    }
    try:
        info["sha256"] = _sha256(pfad)
    except OSError:
        pass
    info["revisionen"] = _revisionen_in_datei(pfad, art)

    if art == "lern":
        # Lernstand ist ein Zeitpunkt-Snapshot ohne Zeilenzeit - komplett,
        # wenn seine mtime im Fenster liegt.
        try:
            mtime = datetime.fromtimestamp(os.path.getmtime(pfad))
        except OSError:
            mtime = None
        if mtime is not None and von <= mtime < bis:
            zf.write(pfad, arcname)
            info["zeilen_gesamt"] = info["zeilen_im_fenster"] = 1
        return info

    zeilen: List[str] = []
    erster_ts: Optional[datetime] = None
    letzter_ts: Optional[datetime] = None
    gesamt = 0
    im_fenster = 0
    try:
        with open(pfad, encoding="utf-8-sig", errors="replace") as f:
            for nr, zeile in enumerate(f):
                gesamt += 1
                ts = _ts_fuer_zeile(zeile, art, nr == 0)
                if ts is None:
                    if nr == 0 and _rein_text(zeile, art, True):
                        zeilen.append(zeile)
                    continue
                if erster_ts is None:
                    erster_ts = ts
                letzter_ts = ts
                if von <= ts < bis:
                    zeilen.append(zeile)
                    im_fenster += 1
    except OSError:
        return info
    info["zeilen_gesamt"] = gesamt
    info["zeilen_im_fenster"] = im_fenster
    if erster_ts is not None and letzter_ts is not None:
        info["zeitraum"] = [erster_ts.isoformat(), letzter_ts.isoformat()]
    # Nur ins ZIP, wenn das Fenster Daten aus dieser Datei enthaelt: eine
    # Datei, die komplett vor/nach dem Fenster liegt (z. B. das CSV-Archiv
    # aus 2025 bei einem 2026-Fenster), wuerde sonst als leere Huelle mit
    # Kopfzeile mitreisen und das Manifest verwaessern. Sie bleibt als
    # Manifest-Eintrag mit zeilen_im_fenster=0 sichtbar - ehrlich und klein.
    if im_fenster or (art == "lern" and info["zeilen_im_fenster"]):
        zf.writestr(arcname, "".join(zeilen))
    return info


# ------------------------------------------------------------- Paketbau

# (art, Schluessel im quellen-Dict) - Reihenfolge = Pack-Reihenfolge.
_ARTEN: Tuple[Tuple[str, str], ...] = (
    ("log", "log"),
    ("errorlog", "errorlog"),
    ("csv", "csv"),
    ("jsonl", "jsonl"),
    ("zyklen", "zyklen"),
    ("lern", "lern"),
)


def baue_paket(von: datetime, bis: datetime, ziel_verzeichnis: str,
               label: str, quellen: Dict[str, str],
               suchverzeichnisse: Optional[List[str]] = None,
               max_bytes: Optional[int] = None,
               budget: Optional[int] = None) -> dict:
    """Buendelt alle Datenarten des Fensters [von, bis) in ZIP-Archive.

    quellen: {"log": pfad, "errorlog": pfad, "csv": pfad, "jsonl": pfad,
              "zyklen": pfad, "lern": pfad} - leer=ueberspringen. Das
    Error-Log gehoert zur Art "errorlog"; fehlt der Schluessel, wird es aus
    dem Log-Pfad abgeleitet (error.log im selben Verzeichnis).

    Jede Datenart wird zusaetzlich per Budget beschnitten (aelteste Dateien
    fallen weg, wie bei den Einzel-Uploads) - aber jede Art bleibt fuer sich
    erhalten, und das Manifest sagt, was fehlt. Grosse Pakete werden wie
    bisher auf mehrere ZIPs verteilt; das Manifest steht im ERSTEN Archiv.

    Rueckgabe: {"archive": [...], "manifest": {...}, "roh_bytes": int,
    "archiv_bytes": int}. Wirft FileNotFoundError, wenn gar keine Quelle
    existiert (der Manager meldet das dann sauber statt ein leeres ZIP zu
    uebertragen).
    """
    suchverzeichnisse = suchverzeichnisse or []
    quellen = dict(quellen or {})
    if not quellen.get("errorlog") and quellen.get("log"):
        kandid = os.path.join(os.path.dirname(os.path.abspath(quellen["log"])),
                               "error.log")
        if os.path.isfile(kandid):
            quellen["errorlog"] = kandid

    # Bestand je Art einsammeln und per Budget beschneiden (aelteste weg).
    pro_art: Dict[str, List[str]] = {}
    weggelassen: Dict[str, List[str]] = {}
    for art, _schluessel in _ARTEN:
        pfad = quellen.get(art) or quellen.get(_schluessel) or ""
        if art == "zyklen" and not pfad:
            # Analyse-Laeufe unter logs/ duerfen nicht verloren gehen,
            # auch wenn die laufende zyklen.csv fehlt.
            dateien = bestand("zyklen", "", suchverzeichnisse)
        elif pfad:
            dateien = bestand(art, pfad, suchverzeichnisse)
        else:
            dateien = []
        if budget:
            dateien, weg = nach_budget(dateien, budget)
            if weg:
                weggelassen[art] = [os.path.basename(w) for w in weg]
        pro_art[art] = dateien
    if not any(pro_art.values()):
        raise FileNotFoundError(
            "Keine Datenquellen gefunden (Log/CSV/Entscheidungslog/Zyklen/"
            "Lernstand fehlen alle) - Paket nicht baubar.")

    os.makedirs(ziel_verzeichnis, exist_ok=True)
    alle_dateien = [d for _art, _s in _ARTEN for d in pro_art[_art]]
    roh_limit = None
    if max_bytes:
        faktor = kompressionsfaktor(alle_dateien)
        roh_limit = int(max_bytes * faktor * 0.9)

    manifest: dict = {
        "paket": "gesamtanalyse",
        "erzeugt_am": datetime.now().isoformat(timespec="seconds"),
        "host": socket.gethostname(),
        "revision_aktuell": code_revision.kennung(),
        "fenster": {"von": von.isoformat(), "bis_exklusiv": bis.isoformat(),
                    "angabe": label},
        "arten": {},
        "weggelassen_budget": weggelassen,
    }
    archive: List[str] = []
    roh_summe = 0
    zf: Optional[zipfile.ZipFile] = None
    aktuell: Optional[str] = None
    roh_aktuell = 0

    def _neu() -> None:
        nonlocal zf, aktuell, roh_aktuell
        basis = os.path.join(ziel_verzeichnis, f"{label}.zip")
        aktuell = basis if not archive else os.path.join(
            ziel_verzeichnis, f"{label}-{len(archive) + 1}.zip")
        zf = zipfile.ZipFile(aktuell, "w", zipfile.ZIP_DEFLATED,
                             compresslevel=9)
        roh_aktuell = 0

    def _schliessen() -> None:
        nonlocal zf, aktuell
        if zf is not None:
            zf.close()
            archive.append(aktuell or "")
            zf = None
            aktuell = None

    try:
        for art, _schluessel in _ARTEN:
            dateien = pro_art[art]
            if not dateien:
                manifest["arten"][art] = {"vorhanden": False, "dateien": []}
                continue
            ordner = ART_ORDNER.get(art, art)
            eintraege: List[dict] = []
            for voll in dateien:
                groesse = _roh_groesse(voll)
                if roh_limit is not None and zf is not None \
                        and roh_aktuell + groesse > roh_limit:
                    _schliessen()
                if zf is None:
                    _neu()
                if zf is None:  # pragma: no cover - _neu() setzt zf immer
                    raise RuntimeError("ZIP konnte nicht geoeffnet werden")
                eltern = os.path.basename(
                    os.path.dirname(os.path.abspath(voll))) or "root"
                eltern = eltern.replace(" ", "_")
                arcname = f"{ordner}/{eltern}/{os.path.basename(voll)}"
                eintrag = _datei_ins_zip(zf, voll, arcname, art, von, bis)
                eintraege.append(eintrag)
                roh_aktuell += groesse
                roh_summe += groesse
                if max_bytes and aktuell and _roh_groesse(aktuell) > max_bytes:
                    raise ValueError(
                        f"Archiv ueberschreitet das Limit "
                        f"({_roh_groesse(aktuell)} > {max_bytes} Bytes)")
            manifest["arten"][art] = {
                "vorhanden": True,
                "dateien": eintraege,
                "zeilen_im_fenster": sum(
                    e["zeilen_im_fenster"] for e in eintraege),
            }
        # Manifest ins ERSTE Archiv (vor dem Schliessen nachschieben).
        if zf is None:
            _neu()
        if zf is None:  # pragma: no cover - _neu() setzt zf immer
            raise RuntimeError("ZIP konnte nicht geoeffnet werden")
        manifest_text = json.dumps(manifest, indent=2, ensure_ascii=False)
        zf.writestr("MANIFEST.json", manifest_text)
    finally:
        _schliessen()

    return {
        "archive": archive,
        "manifest": manifest,
        "roh_bytes": roh_summe,
        "archiv_bytes": sum(_roh_groesse(a) for a in archive),
    }


def _roh_groesse(datei: str) -> int:
    try:
        return os.path.getsize(datei)
    except OSError:
        return 0


def _menschen_bytes(wert: int) -> str:
    wert_f = float(wert)
    for einheit, faktor in (("GB", 1024 ** 3), ("MB", 1024 ** 2), ("KB", 1024)):
        if wert_f >= faktor:
            return f"{wert_f / faktor:.1f} {einheit}"
    return f"{int(wert_f)} B"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Gesamt-Analyse-Paket (alle Datenarten, ein Zeitfenster)")
    parser.add_argument("--von", default="", help="Fensterstart JJJJ-MM-TT")
    parser.add_argument("--bis", default="",
                        help="Fensterende JJJJ-MM-TT (exklusiv)")
    parser.add_argument("--angabe", default="",
                        help="Manager-Eingabe (N Tage oder JJJJ-MM) - "
                             "nur fuer das Manifest")
    parser.add_argument("--pfad-log", default="")
    parser.add_argument("--pfad-errorlog", default="")
    parser.add_argument("--pfad-csv", default="")
    parser.add_argument("--pfad-jsonl", default="")
    parser.add_argument("--pfad-zyklen", default="")
    parser.add_argument("--pfad-lern", default="")
    parser.add_argument("--suchverzeichnis", action="append", default=[])
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--label", default="gesamtanalyse")
    parser.add_argument("--max-bytes", type=int, default=0)
    parser.add_argument("--budget", type=int, default=0)
    args = parser.parse_args(argv)

    if args.von or args.bis:
        try:
            von = (datetime.fromisoformat(args.von) if args.von
                   else fenster_fuer("30")[0])
            bis = (datetime.fromisoformat(args.bis) if args.bis
                   else fenster_fuer("30")[1])
        except ValueError as exc:
            print(f"Fehler: ungueltiges Fenster ({exc})", file=sys.stderr)
            return 1
    else:
        von, bis = fenster_fuer(args.angabe or "30")

    quellen = {
        "log": args.pfad_log,
        "errorlog": args.pfad_errorlog,
        "csv": args.pfad_csv,
        "jsonl": args.pfad_jsonl,
        "zyklen": args.pfad_zyklen,
        "lern": args.pfad_lern,
    }
    try:
        ergebnis = baue_paket(
            von, bis, args.out_dir, args.label, quellen,
            suchverzeichnisse=args.suchverzeichnis,
            max_bytes=args.max_bytes or None,
            budget=args.budget or None)
    except (OSError, ValueError) as exc:
        print(f"Fehler: {exc}", file=sys.stderr)
        return 1

    # stdout: die Archive (eine pro Zeile) - wie bei datenbestand.py.
    for pfad in ergebnis["archive"]:
        print(pfad)
    manifest = ergebnis["manifest"]
    info = (f"Fenster {von.date()} bis {bis.date()} | "
            f"{_menschen_bytes(ergebnis['roh_bytes'])} roh, "
            f"{_menschen_bytes(ergebnis['archiv_bytes'])} komprimiert | "
            f"Rev aktuell: {manifest['revision_aktuell']}")
    for art, daten in manifest["arten"].items():
        if daten.get("vorhanden"):
            revs = sorted({r for d in daten["dateien"]
                           for r in d.get("revisionen") or []})
            info += (f"\n  {art}: {daten['zeilen_im_fenster']} Zeilen im "
                     f"Fenster"
                     f"{' | Revs: ' + ', '.join(revs[:5]) if revs else ''}")
        else:
            info += f"\n  {art}: NICHT vorhanden"
    if manifest.get("weggelassen_budget"):
        info += ("\n  Budget weggelassen: " +
                 "; ".join(f"{a}: {len(w)}" for a, w in
                           manifest["weggelassen_budget"].items()))
    print(info, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
