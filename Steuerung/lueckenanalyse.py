"""Test-Lueckenanalyse: welche Produktionsmodule werden von keinem Test
(noch nicht einmal transitiv) erreicht?

Die README nennt diese Analyse als Pflicht vor dem Sammeln neuer
Test-Kandidaten. Frueher lief sie manuell; dieses Skript automatisiert sie.

Aufruf (aus Steuerung/):
    python lueckenanalyse.py

Auswertung: Ein Modul gilt als "abgedeckt", wenn es direkt von einem Test
importiert wird ODER transitiv ueber den Import-Graphen von einem solchen
Modul erreichbar ist. So fallen z. B. die regel_*-Module nicht als Luecke
auf, obwohl kein Test sie direkt importiert - sie haengen an priority_control.

Exitcode 0 = keine Luecke, 1 = mindestens ein Modul ohne Erreichung.
"""
import io
import os
import re
import sys
from collections import defaultdict, deque

STEUERUNG = os.path.dirname(os.path.abspath(__file__))
TESTS = os.path.join(STEUERUNG, "tests")

# Keine Produktionsmodule: dieses Skript selbst, Setup-/Simulations-Dateien.
SKIP_FILES = {"lueckenanalyse", "setup_logging", "config_simulation"}


def _produktionsmodule() -> list:
    return [
        n[:-3]
        for n in sorted(os.listdir(STEUERUNG))
        if n.endswith(".py")
        and n[:-3] not in SKIP_FILES
        and os.path.isfile(os.path.join(STEUERUNG, n))
    ]


def _importierte_texte() -> dict:
    """Liefert {modul: quelltext} fuer alle Produktionsmodule."""
    return {
        mod: io.open(os.path.join(STEUERUNG, mod + ".py"), encoding="utf-8").read()
        for mod in _produktionsmodule()
    }


def _baue_graph(texte: dict) -> dict:
    prod_set = set(texte)
    graph = defaultdict(set)
    for mod, text in texte.items():
        for m in re.finditer(r"^\s*import\s+([A-Za-z_]\w*)", text, re.M):
            if m.group(1) in prod_set:
                graph[mod].add(m.group(1))
        for m in re.finditer(r"^\s*from\s+([A-Za-z_]\w*)\s+import", text, re.M):
            if m.group(1) in prod_set:
                graph[mod].add(m.group(1))
    return graph


def _test_seed(prod_set: set) -> set:
    test_text = ""
    for name in os.listdir(TESTS):
        if name.startswith("test_") and name.endswith(".py"):
            test_text += io.open(os.path.join(TESTS, name), encoding="utf-8").read() + "\n"
    seed = set()
    for m in re.finditer(r"^\s*import\s+([A-Za-z_]\w*)", test_text, re.M):
        if m.group(1) in prod_set:
            seed.add(m.group(1))
    for m in re.finditer(r"^\s*from\s+([A-Za-z_]\w*)\s+import", test_text, re.M):
        if m.group(1) in prod_set:
            seed.add(m.group(1))
    return seed


def analysiere() -> list:
    """Gibt die Liste der Module ohne (transitive) Test-Erreichung zurueck."""
    texte = _importierte_texte()
    graph = _baue_graph(texte)
    seed = _test_seed(set(texte))
    erreicht = set(seed)
    q = deque(seed)
    while q:
        cur = q.popleft()
        for dep in graph[cur]:
            if dep not in erreicht:
                erreicht.add(dep)
                q.append(dep)
    return [m for m in texte if m not in erreicht]


def main() -> int:
    texte = _importierte_texte()
    luecken = analysiere()
    print(f"Produktionsmodule: {len(texte)}")
    print(f"ECHTE Luecken (nirgends erreichbar): {len(luecken)}")
    for mod in luecken:
        print("  -", mod)
    return 1 if luecken else 0


if __name__ == "__main__":
    sys.exit(main())