"""Gemeinsame Logik fuer die sich ausschließenden Bedienmodi."""

MODI = {"bademodus", "urlaubsmodus"}


def setze_modus(state: object, modus: str, aktiv: bool) -> bool:
    """Setzt einen Modus und deaktiviert bei Aktivierung den anderen Modus.

    Deaktivieren ist bewusst unabhaengig: Ein laufender Urlaubsmodus wird
    dadurch nicht durch das Deaktivieren des Bademodus beendet und umgekehrt.
    """
    if modus not in MODI:
        return False

    if aktiv:
        if modus == "bademodus":
            state.urlaubsmodus_aktiv = False
            state.bademodus_aktiv = True
        else:
            state.bademodus_aktiv = False
            state.urlaubsmodus_aktiv = True
    elif modus == "bademodus":
        state.bademodus_aktiv = False
    else:
        state.urlaubsmodus_aktiv = False
    return True


def erzwinge_modus_ausschliesslichkeit(state: object) -> None:
    """Bereinigt alte, inkonsistente States mit beiden aktiven Modi.

    Der Urlaubsmodus hat bei einem solchen Altstand Vorrang, weil er neue
    Heizstarts blockiert. Neu aktivierte Modi werden bereits durch
    ``setze_modus`` exklusiv gesetzt.
    """
    if getattr(state, "urlaubsmodus_aktiv", False):
        state.bademodus_aktiv = False
