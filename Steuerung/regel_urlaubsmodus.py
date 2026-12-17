"""Eigener Steuermodus fuer die Abwesenheit.

Der Urlaubsmodus verhindert neue Heizstarts, ohne einen bereits laufenden
Zyklus gewaltsam zu beenden. Der Notfallschutz bleibt hoeher priorisiert.
"""
from rule_types import RegelErgebnis


def evaluate_urlaubsmodus(
    aktiv: bool, kompressor_ein: bool, prioritaet: int
) -> RegelErgebnis:
    """Blockiert neue Starts, waehrend ein laufender Zyklus normal endet."""
    result = RegelErgebnis(
        name="Urlaubsmodus",
        prioritaet=prioritaet,
        aktiv=aktiv,
    )
    if not aktiv:
        result.grund = "Urlaubsmodus deaktiviert"
        return result

    if kompressor_ein:
        # Keine klare Aktion: Die bisherigen Heizregeln duerfen den laufenden
        # Zyklus normal beenden oder weiterfuehren. Neue Starts sind danach
        # ueber diesen Modus blockiert.
        result.einschalten = None
        result.grund = (
            "Urlaubsmodus: laufender Zyklus wird normal beendet; "
            "keine neuen Heizstarts"
        )
    else:
        # Die vom Aufrufer uebergebene Prioritaet liegt unmittelbar unter dem
        # Notfallschutz. Ein kalter Boiler wird dadurch nicht aus dem Netz
        # nachgeheizt, waehrend der Notfallschutz weiter Vorrang hat.
        result.einschalten = False
        result.grund = "Urlaubsmodus: keine neuen Heizstarts"
    return result
