"""
JSON-basierte Konfiguration für die Pareto-optimierte WP-Steuerung.

Lädt Parameter aus wp_steuerung_parameter.json und stellt sie
als typsichere Pydantic-Modelle bereit.
"""

import json
import logging
import os
from typing import List, Optional
from pydantic import BaseModel, Field, model_validator

from constants import (
    DEFAULT_BOILER_MAX_C,
    DEFAULT_KALTWASSER_C,
    DEFAULT_PV_ARRAY_SIZE_QM,
    DEFAULT_SPEICHER_VOLUMEN_L,
)


class WPConfig(BaseModel):
    """Wärmepumpen-Grundkonfiguration."""
    leistung_watt: int = Field(default=600, description="Nennleistung der WP in Watt")
    pv_array_size_qm: float = Field(default=DEFAULT_PV_ARRAY_SIZE_QM, description="Größe der PV-Anlage in m² für Forecast-Überschuss-Berechnung")
    typ: str = Field(default="binaer_ein_aus", description="Steuerungstyp: binaer_ein_aus oder modulierend")


class ZyklusConfig(BaseModel):
    """Zeitliche Zyklen."""
    interval_minuten: int = Field(default=15, description="Hauptloop-Intervall in Minuten")
    mindestlaufzeit_minuten: int = Field(default=60, description="Minimale Kompressor-Laufzeit in Minuten")
    mindestpausenzeit_minuten: int = Field(default=15, description="Minimale Pause zwischen Einschaltungen in Minuten")
    pv_min_laufzeit_minuten: int = Field(
        default=10,
        description=("PV-Mindestlaufzeit: Nach dieser Hardware-Schutzzeit darf ein "
                     "PV-Einbruch die WP abschalten, statt die volle Mindestlaufzeit "
                     "(Netzstrom) zu erzwingen (10-15 min)."),
    )
    pv_weiterlauf_abschalt_delay_min: float = Field(
        default=3.0,
        description=("Weiterlauf-Band (Empfehlung 3.2): Kurze PV-Einbrueche "
                     "(Wolke, <Delay) beenden einen laufenden PV-Zyklus nicht "
                     "sofort - verhindert 10-Minuten-Takte an der Obergrenze. "
                     "0 = deaktiviert."),
    )
    # PV-Dauer-Gate gegen 10-Minuten-Zyklen (12.12.2026): Ein NEU-Start
    # von PV_Ueberschuss/AdaptivePV braucht die Stundenprognose fuer die
    # naechsten N Minuten (mind. Schwelle), nicht nur den Momentanwert.
    # Fail-open ohne Stundenprognose; Weiterlauf/Legionellen unveraendert.
    pv_start_mindestdauer_min: float = Field(
        default=30.0,
        description=(
            "PV-Neustart-Gate: Stundenprognose muss fuer die naechsten "
            "Minuten Ueberschuss erwarten (Default 30). 0 = aus "
            "(Momentanwert genuegt). Nur Neu-Starts, kein Weiterlauf."
        ),
    )
    pv_start_mindestdauer_watt: float = Field(
        default=300.0,
        description=(
            "Mindestprognose (W, kalibriert) je Stunde im Dauer-Gate. "
            "0 = Schwelle des Forecast-PV-Fensters (pv_fenster_min_w)."
        ),
    )


class SicherheitConfig(BaseModel):
    """Sicherheitsparameter."""
    nachtsperre_start: int = Field(default=19, description="Nachtsperre Start-Stunde (0-23)")
    nachtsperre_ende: int = Field(default=8, description="Nachtsperre Ende-Stunde (0-23)")
    max_temp_c: float = Field(default=DEFAULT_BOILER_MAX_C, description="Maximale Boiler-Temperatur (°C)")
    ueberhitzung_c: float = Field(default=58.0, description="Überhitzungsschutz (°C)")
    # `notfall_c` wurde entfernt (Befund 05.11.2026): von keiner Regel gelesen,
    # nur noch fuer Altkonfigurationen vorhanden. Der Notfallschutz entscheidet
    # ueber `notfallschutz.einschalten_bei_c`. Pydantic ignoriert das Feld in
    # alten JSONs (extra=ignore), daher ist das Entfernen abwaertskompatibel.

    boiler_max_fuehler: str = Field(
        default="unten",
        description=(
            "Bezugsfuehler fuer das Boiler-Maximum. Deployment 'unten', weil "
            "das die GERE GELTE Groesse ist: alle Heizregeln (Komfort, PV, "
            "AdaptivePV, Abweichung) steuern nach 'unten'. "
            "'max' (heissester Fuehler) ist bei diesem Boiler FALSCH: der "
            "obere Fuehler traegt die Schichtung UND die bewusst erzeugte "
            "Waerme der Legionellenprophylaxe (60 C). Er steht nach jedem "
            "Legionellenlauf stundenlang ueber 48 C - mit 'max' sperrt die "
            "Ein-Sperre dann jede Heizung, bis der Oberfühler unter "
            "(max_temp_c - ein_abstand) faellt (Beobachtung 28.09.: oben "
            "55 C, unten 22.8 C -> 'Boiler-Max-Naehe', nie eingeschaltet). "
            "Der Schutz fuer den oberen Fuehler ist ueberhitzung_c (58 C). "
            "Weitere Werte: unten/mittig/oben."
        ),
    )
    boiler_max_hysterese_k: float = Field(default=2.0, description="Nach einem Maximum-Abschalten erst wieder einschalten, wenn der Bezugsfuehler <= max_temp_c - Hysterese ist")
    boiler_max_ein_abstand_k: float = Field(default=2.0, description="Kein Einschalten, wenn der Bezugsfuehler bereits naeher als dieser Abstand an max_temp_c heranreicht (verhindert Kurzlaufe am Limit)")
    legionellen_nachlauf_min: float = Field(
        default=180.0,
        description=(
            "Minuten NACH dem Ende der Legionellenprophylaxe, in denen das "
            "Boiler-Maximum auf legionellen_max_temp_c (65 C) angehoben "
            "bleibt. Grund: Nach der Prophylaxe ist der Boiler bewusst sehr "
            "heiss (Log 28.09.: oben 57.8 C waehrend unten 23.7 C) - ohne "
            "Nachlauf wuerde das 48-C-Limit sofort den naechsten Lauf "
            "abwuergen und der Boiler kaeme nie wieder auf Solltemperatur."
        ),
    )

    # --- Vorausschauende Overshoot-Vermeidung (Empfehlung 3.1) ---
    # EIN-Antizipation: Nur einschalten, wenn der freie Hub bis zum
    # Ausschaltpunkt reicht, um die Mindestlaufzeit inkl. Reserve zu fuellen.
    # Verhindert die gemessenen 6-10-Minuten-Kurzschlaeufe am Limit, die sonst
    # zwangslaeufig in einen Laufzeit-Bruch + Kuehlphase laufen.
    start_vorhersage_aktiv: bool = Field(
        default=True,
        description="EIN-Antizipation aktiv (Hub/Rate vs. Mindestlaufzeit)",
    )
    start_vorhersage_ausnahme_regeln: List[str] = Field(
        default_factory=list,
        description=(
            "Regeln, die von der Start-Antizipation ausgenommen sind. "
            "Die Mindest-Temperatur-Garantien brauchen das: bei ~4,3 K/h "
            "Heizrate und 1,0 K freiem Hub rechnet die Antizipation 15 min "
            "gegen 60 min Mindestlaufzeit - der Start wird immer blockiert "
            "und die Abendgarantie laeuft nie (Befund 20.10.2026, "
            "Analyse/sim: Abendminimum 36,6 C statt 41,9 C)."
        ),
    )
    start_vorhersage_puffer_min: float = Field(
        default=1.0,
        description="Reserve auf die erwartete Laufzeit (min)",
    )
    # Befund Oktober 2026: Die Start-Antizipation rechnete fuer PV-Laeufe gegen
    # `pv_min_laufzeit_minuten` (10 min). Bei ~20 C/h Heizrate reichen schon
    # 3,5 K Hub - der Start wurde freigegeben und 9-14 min spaeter vom
    # Boiler-Maximum abgewuergt. Fuer die Start-ERLAUBNIS gilt daher eine
    # eigene, laengere Messlatte: der freie Hub muss diese Mindestlaufzeit
    # rechtfertigen. Netz-Laeufe bleiben bei ihrer (hoeheren) Mindestlaufzeit.
    start_vorhersage_mindestlaufzeit_min: float = Field(
        default=25.0,
        description=(
            "Mindesthub fuer die Start-Antizipation (min). Der freie Hub bis "
            "zum Ausschaltpunkt muss mindestens so lange reichen. "
            "0 = aus (alte Logik gegen pv_min_laufzeit_minuten)."
        ),
    )
    start_vorhersage_niedrig_confidence: float = Field(
        default=0.4, description="Konfidenz unterhalb dieses Werts = niedrig",
    )
    start_vorhersage_hoch_confidence: float = Field(
        default=0.7, description="Konfidenz ab diesem Werts = hoch",
    )
    start_vorhersage_niedrig_zusatzpuffer_min: float = Field(
        default=2.0,
        description="Zusatzpuffer bei niedriger Heizraten-Konfidenz (min)",
    )
    rate_fallback_c_h: float = Field(
        default=12.0,
        description="Fallback-Heizrate wenn keine Messung vorliegt (°C/h)",
    )
    # AUS-Vorhersage: Abschaltung BEVOR die Mindestlaufzeit den Fuehler ueber
    # die Obergrenze treiben kann (Rate prognostiziert den Nachlauf).
    overshoot_vorhersage_aktiv: bool = Field(
        default=True,
        description="AUS-Vorhersage aktiv (prognostizierter Nachlauf bis Limit)",
    )
    overshoot_rate_schwelle_c_h: float = Field(
        default=12.0,
        description="Erst ab dieser Heizrate wird der Nachlauf vorausberechnet (°C/h)",
    )
    overshoot_reserve_k: float = Field(
        default=0.8,
        description="Sicherheitsabstand zur Obergrenze fuer die Abschaltprognose (K)",
    )
    # Befund 18.10.2026: Die AUS-Vorhersage feuert nur, wenn die Regel ihren
    # Ausschaltpunkt erreicht hat - der Lauf ist also erfuellt. Liegt die
    # Prognose nur knapp ueber dem Limit, ist das ein planmaessiges Ende
    # (INFO, kein Telegram). Erst bei deutlicher Ueberschreitung wird gewarnt.
    overshoot_warn_zusatz_k: float = Field(
        default=2.0,
        description=(
            "Ab dieser Ueberschreitung der Prognose gilt die Abschaltung als "
            "Warnung/Alarm; darunter nur als planmaessiges Ende (K)"
        ),
    )

    @model_validator(mode="after")
    def _pruefe_sicherheit(self):
        if self.boiler_max_fuehler not in ("unten", "mittig", "oben", "max"):
            raise ValueError(
                f"boiler_max_fuehler muss 'max', 'unten', 'mittig' oder 'oben' "
                f"sein, nicht '{self.boiler_max_fuehler}'"
            )
        if self.legionellen_nachlauf_min < 0:
            raise ValueError("legionellen_nachlauf_min darf nicht negativ sein")
        if self.boiler_max_hysterese_k < 0:
            raise ValueError("boiler_max_hysterese_k darf nicht negativ sein")
        if self.boiler_max_ein_abstand_k < 0:
            raise ValueError("boiler_max_ein_abstand_k darf nicht negativ sein")
        if self.start_vorhersage_niedrig_confidence < 0 or self.start_vorhersage_hoch_confidence > 1:
            raise ValueError("Start-Vorhersage-Konfidenz muss zwischen 0 und 1 liegen")
        if self.start_vorhersage_niedrig_confidence >= self.start_vorhersage_hoch_confidence:
            raise ValueError("Niedrige Konfidenz muss kleiner als hohe Konfidenz sein")
        if self.start_vorhersage_puffer_min < 0 or self.start_vorhersage_niedrig_zusatzpuffer_min < 0:
            raise ValueError("Start-Vorhersage-Puffer dürfen nicht negativ sein")
        if not (20.0 <= self.max_temp_c <= 70.0):
            raise ValueError(f"max_temp_c={self.max_temp_c} ausserhalb des plausiblen Bereichs (20-70 C)")
        if self.max_temp_c > self.ueberhitzung_c:
            raise ValueError(
                f"max_temp_c ({self.max_temp_c}) darf den Ueberhitzungsschutz "
                f"({self.ueberhitzung_c}) nicht uebersteigen"
            )
        return self

class NotfallschutzConfig(BaseModel):
    """Notfallschutz (Prio 110): Reiner Schutzleiter der Brauchwasser-Temperatur.

    Gegenueber dem frueheren Komfort-Notfall eigenstaendig ausgeloest:
    Greift ohne weitere Bedingungen vor ALLEN Sperren (Wochenende, Nachtsperre).
    Entscheidet nur bei (drohender) Untertemperatur - im Normalbetrieb ist er
    stumm und blockt andere Regeln nie.
    """
    aktiv: bool = Field(default=True, description="Notfallschutz aktiv")
    prioritaet: int = Field(default=110, description="Prioritaet (hoechste Regel, vor Wochenende=100)")
    einschalten_bei_c: float = Field(default=36.0, description="Einschalten wenn Nutz-Wassertemperatur <= (Cel)" )
    ausschalten_bei_c: float = Field(default=38.0, description="Setpoint: ab Erreichen endet die Notfall-Heizung (Cel)")
    temperaturfuehler: str = Field(
        default="auto",
        description="Notfall-Fühler: auto=oben→mittig→unten (erster gültiger), oben, mittig, unten oder alle (kältester)",
    )
    bis_uhr: Optional[int] = Field(
        default=None,
        description=(
            "Spaetester Zeitpunkt (Stunde), bis zu dem der Notfallschutz "
            "laufen darf. None/0 = ganze Nacht. Nutzerwunsch 28.09.2026: 22. "
            "Eine aktive Legionellenfahrt ist NICHT betroffen - sie muss ihr "
            "Ziel erreichen und kann mehrere Stunden dauern."
        ),
    )
    mindestlaufzeit_min: float = Field(
        default=10.0,
        description=(
            "Mindestlaufzeit eines Notfallschutz-Laufs (min). BEFUND "
            "09.11.2026: Der Notfallschutz endet PLANMAESSIG am "
            "Ausschaltpunkt des oberen Fuehlers (38 C). Bei 3,7 K Hub und "
            "6 C/h sind das ~37 min - die normale Mindestlaufzeit (60 min) "
            "ist dort nicht erreichbar, jeder Lauf endete als "
            "Laufzeit-Bruch. Die kurze eigene Schutzzeit verhindert nur das "
            "sofortige Abwuergen; Boiler-Max und Mindestpause bleiben. "
            "0 = normale Mindestlaufzeit verwenden."
        ),
    )
    nacht_mindestdauer_min: float = Field(
        default=30.0,
        description=(
            "Mindestdauer (min), die ein EIGENER Notfall-Lauf im "
            "Tages-Cutoff-Fenster (bis_uhr..Nachtende) laufen darf, bevor "
            "der Cutoff ihn hart beendet. BEFUND B9 (Nacht 01./02.12.2026): "
            "Mit sofortigem Cutoff nach der 10-min-eigenen Mindestzeit "
            "taktete die Anlage bei leerem Speicher die ganze Nacht "
            "(19x 10,2 min an / 15 min aus), weil die Untertemperatur-"
            "Ausnahme (<= einschalten_bei_c) sofort wieder einschaltete. "
            "Erst nach Ablauf dieser Dauer greift der Cutoff hart; die "
            "38-C-Hysterese bleibt unveraendert. 0 = sofortiger Cutoff "
            "(altes Verhalten)."
        ),
    )

    @model_validator(mode="after")
    def _pruefe_notfallschutz(self):
        if self.einschalten_bei_c >= self.ausschalten_bei_c:
            raise ValueError("einschalten_bei_c muss kleiner als ausschalten_bei_c sein")
        if not 0.0 <= float(self.nacht_mindestdauer_min) <= 120.0:
            raise ValueError("nacht_mindestdauer_min muss zwischen 0 und 120 liegen")
        if not 0.0 <= float(self.mindestlaufzeit_min) <= 120.0:
            raise ValueError("mindestlaufzeit_min muss zwischen 0 und 120 liegen")
        if not (-20.0 <= self.einschalten_bei_c < self.ausschalten_bei_c <= 80.0):
            raise ValueError("Notfallschutz-Temperaturen ausserhalb plausiblen Bereichs")
        if self.einschalten_bei_c >= self.ausschalten_bei_c:
            raise ValueError("Notfallschutz-Ein-/Ausschaltschwelle ungueltig")
        if not (20.0 <= self.einschalten_bei_c <= 50.0):
            raise ValueError("notfallschutz: einschalten_bei_c ausserhalb 20-50 C")
        if self.temperaturfuehler not in {"auto", "oben", "mittig", "unten", "alle"}:
            raise ValueError(
                "notfallschutz.temperaturfuehler muss 'auto', 'oben', "
                "'mittig', 'unten' oder 'alle' sein"
            )
        if self.bis_uhr is not None and not (0 <= int(self.bis_uhr) <= 23):
            raise ValueError(
                "notfallschutz.bis_uhr muss zwischen 0 und 23 liegen"
            )
        return self

class WochenendeConfig(BaseModel):
    """Wochenende-Einstellungen."""
    aktiv: bool = Field(default=True, description="Wochenendmodus aktiv")
    fruehestens_uhr: int = Field(default=9, description="Frühester Einschaltzeitpunkt am Wochenende")
    prioritaet: int = Field(default=100, description="Prioritaet der Sperre (blockierend, hoechste)")


class PVRegel(BaseModel):
    """Eine einzelne PV-Steuerungsregel (Backup bei fehlendem Forecast)."""
    name: str = Field(default="PV Regel", description="Eindeutiger Name der Regel")
    prioritaet: int = Field(default=78, description="Priorität (Backup auf AdaptivPV-Niveau)")
    pv_schwelle_watt: float = Field(default=200.0, description="Minimale PV-Leistung zum Einschalten (W)")
    temperaturfuehler: str = Field(default="mitte", description="Welcher Fühler: oben/mitte/unten")
    einschalten_bei_c: float = Field(default=40.0, description="Einschalten bei Temperatur <= (°C)")
    ausschalten_bei_c: float = Field(default=45.0, description="Ausschalten bei Temperatur >= (°C)")
    weiterlaufen_ab_pv_watt: float = Field(default=50.0, description="Weiterlaufen ab PV-Leistung (W)")


    @model_validator(mode="after")
    def _plausibel(self):
        """Einschaltpunkt muss unter dem Ausschaltpunkt liegen."""
        if self.einschalten_bei_c >= self.ausschalten_bei_c:
            raise ValueError(
                f"pv_regel '{self.name}': einschalten_bei_c ({self.einschalten_bei_c}) "
                f"muss kleiner als ausschalten_bei_c ({self.ausschalten_bei_c}) sein"
            )
        if self.pv_schwelle_watt < 0:
            raise ValueError("pv_schwelle_watt darf nicht negativ sein")
        return self


class KomfortConfig(BaseModel):
    """Komfort-Regel: Hält zusätzliche Wärme, sofern PV verfügbar ist.

    Der reine Notfall-Schutz (<=36C, auch nachts) ist in die eigenstaendige
    Regel `Notfallschutz` (Prio 110) ausgkoppelt.
    """
    prioritaet: int = Field(default=60, description="Priorität")
    aktiv: bool = Field(
        default=False,
        description=(
            "False = Regel abgeschaltet. Grund (Befund aus dem "
            "Entscheidungslog 18.09.-01.10.2026): die Regel startete bei "
            "min_pv_fuer_komfort_watt=50 W, also auch bei 81 W - fuer eine "
            "600-W-Waermepumpe sind das rund 87 % Netzanteil. Sie war die "
            "EINZIGE Regel, die im Spalt zwischen 50 W und der AdaptivePV-"
            "Schwelle (300 W) ueberhaupt einleitete: 2 EIN-Zeilen, 0 von 73 "
            "Zyklen als Hauptgewinner, 0 min Laufzeit. Die zeitbezogene "
            "Steuerung uebernehmen CalcStart und MinTemp (Mittag-Mitte ab "
            "09:00, Abend-Mitte gelernt)."
        ),
    )
    komfort_einschalten_bei_c: float = Field(default=38.0, description="Komfort: Einschalten bei (°C)")
    ausschalten_bei_c: float = Field(default=42.0, description="Ausschalten bei (°C)")
    min_pv_fuer_komfort_watt: float = Field(default=50.0, description="Minimale PV für Komfort-Heizen (W)")


class MindestTempEintrag(BaseModel):
    """Eine Mindest-Temperatur-Garantie fuer einen Fuehler in einem Zeitfenster."""
    name: str = Field(default="Eintrag", description="Anzeigename (z.B. 'Mittag-Oben')")
    temperaturfuehler: str = Field(default="oben", description="'oben', 'mitte' oder 'unten'")
    min_temp_c: float = Field(default=42.0, description="Mindesttemperatur (°C)")
    start_uhr: int = Field(default=11, description="Fenster-Start (Stunde, 0-23)")
    ende_uhr: int = Field(default=16, description="Fenster-Ende (Stunde, exklusiv)")
    hysterese_k: float = Field(default=0.0, description="Ausschalten erst bei min_temp_c + K")
    fenster_aus_lernen: bool = Field(
        default=False,
        description=("Zeitfenster dynamisch aus dem gelernten Abend-Zapfverhalten "
                     "anpassen (max. 2h frueher Start, max. 1h spaeteres Ende)"),
    )
    nachtsperre_ueberschreiben: bool = Field(
        default=True,
        description=("True: Garantie feuert auch innerhalb der Nachtsperre "
                     "(alter Komfort-Vorrang). False: Regel bleibt waehrend der "
                     "Nachtsperre stumm - die Garantie gilt nur BIS zum Sperren-"
                     "Beginn, danach wird nicht mehr nachgeheizt (kein Netzstrom "
                     "in der Nacht, z.B. nach dem Abend-Duschen)."),
    )


    @model_validator(mode="after")
    def _plausibel(self):
        """Fenster und Temperaturgrenzen muess Sinn ergeben."""
        if self.ende_uhr <= self.start_uhr:
            raise ValueError(
                f"mindest_temp '{self.name}': ende_uhr ({self.ende_uhr}) muss "
                f"groesser als start_uhr ({self.start_uhr}) sein"
            )
        if not (20.0 <= self.min_temp_c <= 55.0):
            raise ValueError(f"mindest_temp '{self.name}': min_temp_c ausserhalb 20-55 C")
        if not (0.0 <= self.hysterese_k <= 10.0):
            raise ValueError("mindest_temp: hysterese_k muss zwischen 0 und 10 K liegen")
        return self


class MindestTempConfig(BaseModel):
    """Mindest-Temperatur-Garantien: Der Boiler darf zu definierten Zeiten
    nicht zu kalt sein (Komfort-Vorrang vor Sparziele), auch waehrend der
    Nachtsperre - innerhalb der konfigurierten Fenster."""
    aktiv: bool = Field(default=True, description="Regel aktiv")
    prioritaet: int = Field(default=65, description="Priorität (ueber Komfort, unter PV)")
    eintraege: List[MindestTempEintrag] = Field(
        default_factory=lambda: [
            MindestTempEintrag(name="Frueh-Mitte", temperaturfuehler="mitte",
                               min_temp_c=38.0, start_uhr=6, ende_uhr=8,
                               fenster_aus_lernen=True, hysterese_k=2.0),
            # Mittags-Garantie auf `mittig` (Nutzerentscheidung 28.09.2026):
            # Der obere Fuehler bleibt waehrend des Nachmittags oft ueber der
            # Boiler-Max-Grenze und wuerde als Mittags-Soll nie ausschlagen -
            # `mittig` ist der stabile Indikator fuer die Trinkwassertemperatur.
            MindestTempEintrag(name="Mittag-Mitte", temperaturfuehler="mitte",
                               min_temp_c=42.0, start_uhr=11, ende_uhr=16,
                               hysterese_k=0.0),
            MindestTempEintrag(name="Abend-Mitte", temperaturfuehler="mitte",
                               min_temp_c=42.0, start_uhr=17, ende_uhr=22,
                               hysterese_k=0.0),
        ],
        description="Garantierte Mindesttemperaturen",
    )


class BatterieConfig(BaseModel):
    """Batterie-Regel: Heizen mit Hausbatterie-Strom, solange die Batterie
    genug geladen ist und das Haus keinen Strom aus dem Netz bezieht.
    Priorisierung: PV-Direkt > Batterie > Netz."""
    aktiv: bool = Field(default=True, description="Regel aktiv")
    prioritaet: int = Field(default=75, description="Priorität (unter den PV-Regeln)")
    temperaturfuehler: str = Field(default="unten", description="Regelfühler")
    einschalten_bei_c: float = Field(default=41.0, description="Einschalten bei (°C)")
    ausschalten_bei_c: float = Field(default=42.0, description="Ausschalten bei (°C)")
    min_soc_prozent: float = Field(default=90.0, description="Batterie mind. so voll (%)")
    min_batterieleistung_watt: float = Field(
        default=50.0,
        description="Mindestentladeleistung (W) für Batterie-Heizen; 0=keine zusätzliche Prüfung",
    )
    max_netzbezug_watt: float = Field(
        default=-50.0,
        description="Heizen nur wenn Einspeisung >= Wert (W); <0 = kleiner Netzkauftoleranz",
    )
    soc_hysterese_prozent: float = Field(
        default=2.0,
        description=(
            "SOC-Hysterese gegen Flattern an der Grenzkante: Waehrend der "
            "Kompressor laeuft, genuegt (min_soc_prozent - Hysterese) zum "
            "Weiterlauf; ein 1%-SOC-Ticken schaltet nicht mehr ab."
        ),
    )

    # Dynamische Reserve (Punkt C): Bei gutem Morgen-Forecast darf die
    # Batterie tiefer entladen werden als min_soc_prozent.
    entlastung_ab_wh: float = Field(
        default=2000.0,
        description=(
            "Ab dieser Tagesprognose (Wh/qm) greift die dynamische SOC-Entlastung. "
            "Vorher stand hier fest 2000.0 in evaluate_batterie; 0 = nie."
        ),
    )
    entlastung_max_prozent: float = Field(
        default=15.0,
        description="Maximale Absenkung der SOC-Reserve bei Top-Forecast (%-Punkte)",
    )
    min_soc_absolut: float = Field(
        default=10.0,
        description="Harte Untergrenze der dynamischen SOC-Reserve (%)",
    )


    @model_validator(mode="after")
    def _plausibel(self):
        """SOC-Grenzen und Temperatur-Hysterese pruefen."""
        if self.einschalten_bei_c >= self.ausschalten_bei_c:
            raise ValueError("batterie: einschalten_bei_c < ausschalten_bei_c erforderlich")
        if not (0.0 <= self.min_soc_prozent <= 100.0):
            raise ValueError("batterie: min_soc_prozent ausserhalb 0-100")
        if self.min_batterieleistung_watt < 0:
            raise ValueError("batterie: min_batterieleistung_watt darf nicht negativ sein")
        return self


class EinspeisungConfig(BaseModel):
    """Einspeise-Begrenzungs-Regel (PV-Shaping): Nutzt Ueberschuss, der sonst
    (gegen das Netzlimit von z.B. 7500W) eingespeist wuerde.

    Einschalten sobald die Einspeisung die Grenze erreicht; der Kompressor
    laeuft dann weiter (mit Abschlag, da er selbst ~600W zieht), solange die
    Einspeisung ueber weiterlauf_ab_watt bleibt."""
    aktiv: bool = Field(default=True, description="Regel aktiv")
    prioritaet: int = Field(default=85, description="Prioritaet (glatte Kaskade: 110/100/90/85/78/75)")
    einspeisegrenze_watt: float = Field(
        default=7500.0, description="Einspeisen ab so viel Watt -> Heizung an (Netzlimit)",
    )
    weiterlauf_ab_watt: float = Field(
        default=6500.0, description="Weiterlaufen solange Einspeisung >= Wert (WP zieht ~600W)",
    )
    temperaturfuehler: str = Field(default="unten", description="Regelfühler")
    ausschalten_bei_c: float = Field(default=48.0, description="Ausschalten bei (°C)")
    # Befund Oktober 2026: Diese Regel hatte gar keine Einschalthysterese - sie
    # startete bei unten 44,9 C und lief nur 9 min bis 48,0 C (Boiler-Max).
    # Einschalten ist jetzt nur noch unterhalb von `einschalten_bis_c` erlaubt;
    # der Weiterlauf eines laufenden Zyklus bleibt davon unberuehrt.
    einschalten_bis_c: float = Field(
        default=43.0,
        description="Einschalten nur unterhalb dieser Temperatur (Regelfuehler, °C)",
    )
    # Schutz des oberen Speicherbereichs: Der Boiler-Max-Fuehler ist 'unten',
    # deshalb sah die Regel den Speicher als kalt, obwohl oben bereits kurz vor
    # der Ueberhitzung (58 C) stand (Log 12.10.2026: Start bei oben 57,1 C).
    oben_max_start_c: float = Field(
        default=55.0,
        description="Kein Start, wenn der Obere Fuehler so heiss oder heisser ist (°C)",
    )


    @model_validator(mode="after")
    def _plausibel(self):
        """Weiterlauf-Abschlag muss unter der Einschalt-Grenze liegen."""
        if self.weiterlauf_ab_watt > self.einspeisegrenze_watt:
            raise ValueError(
                "einspeisung: weiterlauf_ab_watt > einspeisegrenze_watt "
                "(Weiterlauf wuerde nie greifen)"
            )
        if not (30.0 <= self.ausschalten_bei_c <= 50.0):
            raise ValueError("einspeisung: ausschalten_bei_c ausserhalb 30-50 C")
        if not (0.0 < self.einschalten_bis_c < self.ausschalten_bei_c):
            raise ValueError(
                "einspeisung: einschalten_bis_c muss zwischen 0 und "
                "ausschalten_bei_c liegen"
            )
        return self


class PVUeberschussConfig(BaseModel):
    """PV-Ueberschuss-Regel: heizt bei Einspeisung, unabhaengig vom Zeitplan.

    Nutzerwunsch 10.11.2026: Der Speicher soll den PV-Ueberschuss verheizen,
    auch wenn keine Zapf-Etappe (CalcStart) ansteht - ab einer einstellbaren
    Einspeise-Grenze (Auslegung 500 W). Damit steigt der Eigenverbrauch,
    statt spaeter am Abend mit Netzstrom auf Soll zu gehen.

    Abgrenzung zu den bestehenden Regeln:
      * ``Einspeisung`` (Prio 85) ist die Netzlimit-Begrenzung ab 7500 W.
      * ``PV_mitte``/``PV_unten`` (Prio 78) messen die PV-ERZEUGUNG und sind
        bei vorhandenem Forecast als Backup inaktiv.
      * Diese Regel misst die EINSPEISUNG (feedinpower) - also den echten
        Ueberschuss nach Hausverbrauch und Batterieladung.
    """
    aktiv: bool = Field(default=True, description="Regel aktiv")
    prioritaet: int = Field(
        default=77,
        description=(
            "Prioritaet. 77 = unter PV_mitte/PV_unten und AdaptivePV (78, die "
            "Forecast-/Erzeugungsregeln behalten Vorrang), ueber Batterie (75), "
            "MinTemp (65) und Abweichung (47). Hoeher setzen, wenn der "
            "Ueberschuss Vorrang vor dem Zeitplan (CalcStart 82) haben soll."
        ),
    )
    einspeisung_min_watt: float = Field(
        default=500.0,
        description="Einschalten ab dieser Netzeinspeisung (W) - echter Ueberschuss",
    )
    einspeisung_min_watt_sommer: float = Field(
        default=5000.0,
        description=(
            "Einschaltschwelle im SOMMER-MODUS (W). 0 = gleiche Schwelle wie "
            "im Winter. Nutzerwunsch 10.11.2026: Im Sommer soll die "
            "Einspeisung erst dann verheizt werden, wenn sie wirklich "
            "begrenzt werden muesste - der Speicher bleibt sonst schon am "
            "Vormittag voll und kuehlt bis zum Abend wieder aus."
        ),
    )
    weiterlauf_ab_watt: float = Field(
        default=0.0,
        description=(
            "Weiterlaufen, solange die Einspeisung >= Wert bleibt (W). 0 = "
            "solange kein Netzbezug noetig ist (die WP zieht selbst ~600 W)."
        ),
    )
    temperaturfuehler: str = Field(default="unten", description="Regelfuehler")
    einschalten_bei_c: float = Field(
        default=43.0,
        description="Einschalten nur unterhalb dieser Temperatur (Regelfuehler, °C)",
    )
    ausschalten_bei_c: float = Field(default=48.0, description="Ausschalten bei (°C)")
    oben_max_start_c: float = Field(
        default=55.0,
        description="Kein Start, wenn der obere Fuehler so heiss oder heisser ist (°C)",
    )
    nachtsperre_ueberschreiben: bool = Field(
        default=False,
        description=(
            "True = Regel darf auch waehrend der Nachtsperre starten. Sinnvoll "
            "nur, wenn nachts Einspeisung moeglich ist (z.B. Batterie)."
        ),
    )
    batterie_ladung_min_w: float = Field(
        default=500.0,
        description=(
            "Nutzerwunsch 10.11.2026: Laedt die Hausbatterie mit mindestens "
            "so viel Leistung (W), gilt das ebenfalls als Ueberschuss - die "
            "Regel startet dann auch bei 0 W Einspeisung. 0 = nur Einspeisung "
            "zaehlt."
        ),
    )
    batterie_ausschalten_bei_c: float = Field(
        default=42.0,
        description=(
            "Ausschaltgrenze, wenn der Lauf NUR wegen der Batterieladung "
            "laeuft (kein Einspeise-Ueberschuss): nur bis zum Minimum-Soll "
            "unten heizen, damit die Batterie nicht leer gelutscht wird."
        ),
    )

    @model_validator(mode="after")
    def _plausibel(self):
        if self.temperaturfuehler not in ("oben", "mittig", "mitte", "unten"):
            raise ValueError(
                "pv_ueberschuss: temperaturfuehler muss oben/mittig/unter sein"
            )
        if not (0.0 <= self.einspeisung_min_watt <= 20000.0):
            raise ValueError("pv_ueberschuss: einspeisung_min_watt ausserhalb 0-20000 W")
        if not (0.0 <= self.einspeisung_min_watt_sommer <= 20000.0):
            raise ValueError(
                "pv_ueberschuss: einspeisung_min_watt_sommer ausserhalb 0-20000 W"
            )
        if (
            self.einspeisung_min_watt_sommer > 0.0
            and self.einspeisung_min_watt_sommer < self.einspeisung_min_watt
        ):
            raise ValueError(
                "pv_ueberschuss: einspeisung_min_watt_sommer darf nicht kleiner "
                "als einspeisung_min_watt sein (Sommer soll spaeter starten)"
            )
        if self.weiterlauf_ab_watt > self.einspeisung_min_watt:
            raise ValueError(
                "pv_ueberschuss: weiterlauf_ab_watt > einspeisung_min_watt "
                "(der Weiterlauf wuerde nie greifen)"
            )
        if not (30.0 <= self.ausschalten_bei_c <= 50.0):
            raise ValueError("pv_ueberschuss: ausschalten_bei_c ausserhalb 30-50 C")
        if not (0.0 < self.einschalten_bei_c < self.ausschalten_bei_c):
            raise ValueError(
                "pv_ueberschuss: einschalten_bei_c muss zwischen 0 und "
                "ausschalten_bei_c liegen"
            )
        if not (0.0 <= self.batterie_ladung_min_w <= 20000.0):
            raise ValueError(
                "pv_ueberschuss: batterie_ladung_min_w ausserhalb 0-20000 W"
            )
        if not (0.0 < self.batterie_ausschalten_bei_c <= self.ausschalten_bei_c):
            raise ValueError(
                "pv_ueberschuss: batterie_ausschalten_bei_c muss zwischen 0 "
                "und ausschalten_bei_c liegen (nur bis zum Minimum-Soll heizen). "
                "Die Einschalthysterese fuer den Batterie-Anlass wird intern "
                "1 K unter diesem Wert gehalten."
            )
        if self.prioritaet < 1:
            raise ValueError("pv_ueberschuss: prioritaet muss >= 1 sein")
        return self


class ZeitfensterConfig(BaseModel):
    """Zeitfenster-Regel: Heizt zu bestimmten Uhrzeiten."""
    aktiv: bool = Field(default=True, description="Regel aktiv")
    prioritaet: int = Field(default=53, description="Priorität")
    start_uhr: int = Field(default=6, description="Start-Stunde (0-23)")
    ende_uhr: int = Field(default=16, description="Ende-Stunde (0-23)")
    modus: str = Field(default="einschalten", description="Modus: einschalten oder ausschalten")
    temperaturfuehler: str = Field(default="mitte", description="Welcher Fühler: oben/mitte/unten")
    max_temp_fuer_einschalten_c: float = Field(default=50.0, description="Einschalten wenn Temp <= (°C)")
    min_pv_watt: float = Field(default=0.0, description="Minimale PV-Leistung (W)")

    @model_validator(mode="after")
    def _plausibel(self):
        if not (0 <= self.start_uhr <= 23 and 0 <= self.ende_uhr <= 23):
            raise ValueError("zeitfenster: Uhrzeiten muessen zwischen 0 und 23 liegen")
        if self.ende_uhr <= self.start_uhr:
            raise ValueError("zeitfenster: ende_uhr muss groesser als start_uhr sein")
        if self.modus not in {"einschalten", "ausschalten"}:
            raise ValueError("zeitfenster.modus muss einschalten oder ausschalten sein")
        if self.temperaturfuehler not in {"oben", "mitte", "unten"}:
            raise ValueError("zeitfenster.temperaturfuehler ungueltig")
        if not (20.0 <= self.max_temp_fuer_einschalten_c <= 70.0):
            raise ValueError("zeitfenster.max_temp_fuer_einschalten_c ausserhalb 20-70 C")
        if self.min_pv_watt < 0:
            raise ValueError("zeitfenster.min_pv_watt darf nicht negativ sein")
        return self


class AbweichungConfig(BaseModel):
    """Abweichungsregel: Hält Temperatur nahe am Sollwert."""
    aktiv: bool = Field(
        default=True,
        description=(
            "BEFUND 11.11.2026: Das Feld fehlte - ein 'aktiv: false' in der "
            "JSON wurde still ignoriert (die Regel lief immer)."
        ),
    )
    prioritaet: int = Field(default=47, description="Priorität")
    solltemperatur_c: float = Field(default=42.0, description="Basis-/Komfortziel ohne Solarstrom (°C)")
    temperaturfuehler: str = Field(default="unten", description="Welcher Fühler: oben/mitte/unten")
    einschalten_bei_abweichung_k: float = Field(default=3.0, description="Einschalten bei Abweichung >= (K)")
    ausschalten_bei_abweichung_k: float = Field(default=0.0, description="Ausschalten bei Abweichung <= (K); 0 = exakt am Ziel")
    schichtung_min_oben_c: float = Field(default=42.0, description="2-Zonen-Schichtungs-Check: Nicht einschalten wenn oben >= (°C), vermeidet Netzstrom-Start bei Zapfen")
    schichtung_erlaube_start: bool = Field(
        default=False,
        description=("False = fail-safe: bei warmem Ober (oben >= schichtung_min_oben_c) "
                     "darf eingeschaltet werden, wenn unten deutlich zu kalt. "
                     "Dass die obere Schicht weiter steigt, wird ueber "
                     "schichtung_max_steig_k begrenzt (Handle in handle_compressor_off). "
                     "False = alte Logik (blockt komplett)."),
    )
    schichtung_max_steig_k: float = Field(
        default=1.0,
        description=("Maximale erlaubte Temperatursteigerung oben waehrend eines "
                     "Schichtungs-Startlaufs (K). Obergrenze = oben bei Start + Wert."),
    )




    quelle_warten: bool = Field(
        default=True,
        description="True = Einschalten nur mit PV/Batterie (ausser Tiefenschutz)",
    )
    pv_einspeisung_min_watt: float = Field(
        default=50.0, description="Als Quelle zaehlt echte Netzeinspeisung ab (W)",
    )
    soc_min_prozent: float = Field(
        default=90.0, description="...oder Hausbatterie mindestens so voll (%)",
    )
    batterie_entladung_min_watt: float = Field(
        default=50.0, description="Als Quelle zaehlt echte Batterieentladung ab (W)",
    )
    max_netzbezug_watt: float = Field(
        default=-50.0,
        description="Batterie-Quelle nur solange Einspeisung >= Wert (kein Netzkauf)",
    )
    schichtung_netz_fallback_erlaubt: bool = Field(
        default=False,
        description="Warmstart bei warmer oberer Schicht nur mit Netz, wenn explizit erlaubt",
    )
    schichtung_netz_max_oben_c: float = Field(
        default=45.0,
        description=(
            "Obergrenze fuer den Netz-Warmstart bei warmer oberer Schicht: "
            "liegt `oben` darueber, ist der Speicher insgesamt zapfwarm und ein "
            "Netz-Start nur zum Nachheizen des kalten Bodens wird NICHT mehr "
            "zugelassen - die Regel wartet dann auf PV/Batterie. "
            "0 = alte Logik (keine Beschraenkung). Befund aus dem "
            "Entscheidungslog 18.09.-01.10.2026: am 30.09. lief ein "
            "Netz-Vorheizlauf 06:00-08:37 bei unten 20,8 C, waehrend oben "
            "46,7 C stand und um 10:09 die PV mit 2,5 kW genau diese Arbeit "
            "gratis gemacht haette."
        ),
    )
    netz_notfall_offset_k: float = Field(
        default=8.0,
        description="Tiefenschutz: Netz erlaubt wenn Fuehler <= Soll - Offset (K)",
    )
    # --- PV-Warten-Overlay (Netzstromverzicht bei guter Tagesprognose) ---
    # Statt morgens mit Netzstrom vorzuheizen, wartet die Abweichungs-Regel bei
    # guter Tagesprognose auf die erwartete PV-Sonne (bekaempft die 7x gemessenen
    # "ZU FRUEH"-Events: Netz-Heizen, kurz darauf kommt PV-Ueberschuss).
    pv_warten_aktiv: bool = Field(
        default=True,
        description="True = PV-Warten-Overlay aktiv (bei guter Tagesprognose)",
    )
    pv_warten_forecast_schwelle_wh_qm: float = Field(
        default=2500.0,
        description="Abweichung wartet erst ab dieser effektiven Tagesprognose (Wh/m2)",
    )
    pv_warten_bis_uhr: int = Field(
        default=12,
        description="Netz spielt wieder normal ab 13 Uhr (Stunde exklusiv)",
    )
    pv_warten_unten_min_c: float = Field(
        default=20.0,
        description="Echt-Kalt-Schutz: unter dieser Fuehler-Temperatur sofort netzheizen",
    )
    # --- Wetterlage-abhaengige Aufhebung des Quellen-Gates ---
    # "Auf PV warten" ist nur sinnvoll, wenn heute tatsaechlich PV kommt. Bei
    # trueber Wetterlage (weniger als `quelle_warten_min_forecast_wh_qm` Wh/m2
    # Tagesprognose) wuerde die Regel sonst den ganzen Tag auf eine Sonne
    # warten, die nicht kommt - der Speicher laeuft kalt und die Heizung
    # uebernimmt nur noch der Notfallschutz. Deshalb: unterhalb dieser
    # Schwelle wird direkt mit Netzstrom geheizt (der PV-Verzicht gilt ja
    # ohnehin nur bei guter Prognose, siehe pv_warten_forecast_schwelle_wh_qm).
    quelle_warten_min_forecast_wh_qm: float = Field(
        default=1500.0,
        description=(
            "Unterhalb dieser effektiven Tagesprognose (Wh/m2) wird nicht mehr "
            "auf PV gewartet, sondern mit Netzstrom geheizt. 0 = nie aufheben."
        ),
    )

    @model_validator(mode="after")
    def _plausibel(self):
        """AUS-Schwelle muss unter der EIN-Schwelle liegen (Hysterese)."""
        if self.ausschalten_bei_abweichung_k >= self.einschalten_bei_abweichung_k:
            raise ValueError(
                "abweichung: ausschalten_bei_abweichung_k muss kleiner als "
                "einschalten_bei_abweichung_k sein"
            )
        if not (20.0 <= self.solltemperatur_c <= 55.0):
            raise ValueError("abweichung: solltemperatur_c ausserhalb 20-55 C")
        return self


class ForecastConfig(BaseModel):
    """Prognose-Regel: Vorheizen bei schlechter Solar-Prognose, sparen bei guter."""
    prioritaet: int = Field(default=57, description="Prioritaet")
    aktiv: bool = Field(default=True, description="Regel aktiv")
    temperaturfuehler: str = Field(default="mitte", description="Welcher Fuehler: oben/mitte/unten")
    fc_schwelle_hoch_wh: float = Field(default=3000.0, description="Prognose ueber Wert = guter Solartag (Wh/qm)")
    fc_schwelle_niedrig_wh: float = Field(default=800.0, description="Prognose unter Wert = schlechter Solartag (Wh/qm)")
    t_vorheiz_ab_c: float = Field(default=42.0, description="Vorheizen wenn Temp kleiner gleich (Grad C)")
    tmax_c: float = Field(default=48.0, description="Maximale PV-/Solar-Vorheiztemperatur (Grad C)")
    vorheiz_start_uhr: int = Field(default=8, description="Vorheiz-Fenster Start-Stunde")
    vorheiz_ende_uhr: int = Field(default=19, description="Vorheiz-Fenster Ende-Stunde")
    sparen_start_uhr: int = Field(default=11, description="Spar-Fenster Start-Stunde")
    sparen_ende_uhr: int = Field(default=15, description="Spar-Fenster Ende-Stunde")

    # Energie-Quellen-Gate fuer das Vorheizen: Die Regel war quellenblind und
    # heizte notfalls mit Netzstrom. Default jetzt: nur echte PV-Einspeisung
    # oder volle Hausbatterie ohne Netzkauf; vorheiz_netz_erlaubt=True stellt
    # das alte Verhalten wieder her.
    pv_einspeisung_min_watt: float = Field(
        default=50.0,
        description="Vorheizen ab dieser echten Netzeinspeisung (W)",
    )
    soc_min_prozent: float = Field(
        default=90.0,
        description="...oder Hausbatterie mindestens so voll (%)",
    )
    batterie_entladung_min_watt: float = Field(
        default=50.0, description="Vorheizen mit Batterie erst ab dieser Entladung (W)",
    )
    vorheiz_max_netzbezug_watt: float = Field(
        default=-50.0,
        description="Batterie-Quelle nur solange Einspeisung >= Wert (kein Netzkauf)",
    )
    vorheiz_netz_erlaubt: bool = Field(
        default=False,
        description="True = Vorheizen notfalls auch mit Netzstrom (altes Verhalten)",
    )

    # ── PV-Fenster (Nutzerfrage 18.10.2026) ───────────────────────────────
    # "Sollte nicht nach dem Sonnenuntergang geregelt werden, sondern nach dem
    # PV-Forecast? Wenn der fuer den spaeten Nachmittag wenig Einstrahlung
    # vorhersagt, ist der Sonnenuntergang irrelevant - in dem waere er ja
    # automatisch enthalten." Richtig: das Fenster kommt aus der STUENDLICHEN
    # Prognose (state.solar.forecast_hourly_wm2 x Modulflaeche, kalibriert mit
    # dem gelernten fc_ratio). Darin steckt der Sonnenuntergang automatisch,
    # zusaetzlich aber die Bewoelkung.
    pv_fenster_aktiv: bool = Field(
        default=True,
        description=(
            "Master-Schalter fuer das PV-Fenster-Gate: True = das Gate wird "
            "benutzt (ausserhalb des Fensters zaehlt die PV-Momentanmessung "
            "nicht mehr als Quelle, dann heizt nur noch die Batterie). "
            "False = das Gate wird nicht benutzt, die PV zaehlt immer als "
            "Quelle. Achtung: Das ist NICHT die Fensterlage - die ergibt sich "
            "aus der stuendlichen Prognose (letzte Stunde >= "
            "pv_fenster_min_w)."
        ),
    )
    pv_fenster_min_w: float = Field(
        default=300.0,
        description=(
            "Ab dieser erwarteten PV-Leistung (kalibrierte Stundenprognose, W) "
            "gilt eine Stunde als PV-Fenster"
        ),
    )
    pv_fenster_reserve_min: float = Field(
        default=30.0,
        description=(
            "Vorlauf vor dem Ende des PV-Fensters, bis zu dem Spaetest- und "
            "Schichtungs-Starts noch als PV-gedeckt gelten (min)"
        ),
    )
    pv_fenster_messung_min_w: float = Field(
        default=1000.0,
        description=(
            "BEFUND 10.11.2026: Liefert die Anlage mindestens so viel "
            "PV-Erzeugung (W), gilt das Gate auch dann als offen, wenn die "
            "PROGNOSE das Fenster schon geschlossen hat. Die Messung schlaegt "
            "die Vorhersage - sonst warten alle Regler auf eine Quelle, die "
            "es gibt (Log 10.11.2026 14:47: Prognose 'keine Stunde mehr "
            ">= 300 W', real 5285 W, Speicher blieb kalt). 0 = aus."
        ),
    )


    @model_validator(mode="after")
    def _plausibel(self):
        """Schlecht-Schwelle muss unter der Gut-Schwelle liegen."""
        if self.fc_schwelle_niedrig_wh >= self.fc_schwelle_hoch_wh:
            raise ValueError(
                f"forecast: fc_schwelle_niedrig_wh ({self.fc_schwelle_niedrig_wh}) "
                f"muss kleiner als fc_schwelle_hoch_wh ({self.fc_schwelle_hoch_wh}) sein"
            )
        return self


class AdaptivePVConfig(BaseModel):
    """Adaptive-PV-Regel: PV-Schwelle passt sich an Temperatur und Prognose an.

    Bei vorhandenem Forecast ist sie die EXKLUSIVE PV-Heizregel; die
    statischen PV-Regeln (PV_unten/PV_mitte) dienen nur als Backup bei
    fehlendem Forecast.
    """
    prioritaet: int = Field(default=78, description="Prioritaet (Backup-Basis, gleiche Stufe wie PV_*)")
    aktiv: bool = Field(default=True, description="Regel aktiv")
    exklusiv_mit_forecast: bool = Field(
        default=True,
        description=("True = sobald Forecast-Daten da sind, steuern die "
                     "statischen PV-Regeln NICHT mehr (nur AdaptivePV). Ohne "
                     "Forecast sind PV_* das Backup."),
    )
    base_threshold_watt: float = Field(default=300.0, description="Basis-PV-Schwelle (W)")
    temperaturfuehler: str = Field(default="unten", description="Fuehler: oben/mitte/unten")
    tmax_c: float = Field(default=48.0, description="Maximale Temperatur (Grad C)")
    # Befund Oktober 2026: Die EIN-Grenze war implizit `tmax_c - 3` (45 C). Starts
    # bei 43,4-43,9 C liefen so nur 9-14 min, bis der Bezugsfuehler (unten) das
    # 48-C-Boiler-Maximum erreichte. Jetzt explizit (Default 43 C), konsistent
    # mit den statischen PV-Regeln (42/48).
    einschalten_bis_c: float = Field(
        default=43.0,
        description="Hysterese: EIN nur unterhalb dieser Temperatur (Grad C)",
    )
    # Schutz des oberen Speicherbereichs analog zur Einspeisungs-Regel: Der
    # Boiler-Max-Fuehler ist 'unten', der obere Fuehler kann bereits heiss sein.
    oben_max_start_c: float = Field(
        default=55.0,
        description="Kein Start, wenn der Obere Fuehler so heiss oder heisser ist (°C)",
    )
    t_aggressiv_kalt_c: float = Field(default=35.0, description="Schwelle x0.5 wenn Temp unter Wert (Grad C)")
    t_normal_kalt_c: float = Field(default=38.0, description="Schwelle x0.7 wenn Temp unter Wert (Grad C)")
    fc_schwelle_gut_wh: float = Field(default=4000.0, description="Prognose >= Wert (Wh/qm): Schwelle x1.5 (konservativer)")
    fc_schwelle_schlecht_wh: float = Field(default=1000.0, description="Prognose <= Wert (Wh/qm): Schwelle x0.5 (PV jetzt nutzen)")
    # Hysterese-Sparen (Empfehlung 3.2): Bei sehr guter HEUTE-Prognose wird die
    # Einschaltgrenze (einschalten_bis_c) um sparen_hysterese_k gesenkt -> die
    # WP startet tiefer und laeuft laenger (kuehle bis 44 statt bis 45 C).
    sparen_hysterese_k: float = Field(
        default=1.0,
        description="Senkung der EIN-Grenze bei guter Tagesprognose (K), 0 = aus",
    )
    hysterese_forecast_schwelle_wh_qm: float = Field(
        default=2500.0,
        description="Ab dieser HEUTE-Prognose wird gespart (Wh/m2)",
    )
    # Untergrenze der dynamischen PV-Schwelle. Die Multiplikatoren fuer
    # Temperatur (x0.5/x0.7) und Prognose (x0.5) stapelten sich im Log vom
    # 18.09.-01.10.2026 auf bis zu 75 W (300 x 0.5 x 0.5). Bei 75 W
    # Ueberschuss zieht die WP aber rund 600 W - der Start kam rechnerisch
    # zu ueber 80 % aus dem Netz, also genau nicht der Zweck der PV-Regel.
    min_start_watt: float = Field(
        default=300.0,
        description=("Untere Grenze der dynamischen PV-Schwelle (W). "
                     "Verhindert Starts, bei denen die WP mehr aus dem Netz "
                     "zieht als die PV deckt. 0 = keine Untergrenze."),
    )
    # Obergrenze der dynamischen PV-Schwelle. `min_start_watt` begrenzt nur
    # nach unten - nach oben blieb die Schwelle unbegrenzt. Bei
    # t_normal_kalt (x0.7) und guter Prognose (x1.5) ergibt sich
    # 300 x 0.7 x 1.5 = 315 W: bei 7 kW PV eine Ausloeseschwelle, die jede
    # Wolke ausloest. Die Regel ist damit an beiden Enden unkalibriert.
    max_start_watt: float = Field(
        default=1500.0,
        description=("Obere Grenze der dynamischen PV-Schwelle (W). Bei sehr "
                     "guter Prognose wird bewusst konservativ geschwaellt, aber "
                     "nicht bis unter den tatsaechlichen Solarueberschuss. "
                     "0 = keine Obergrenze."),
    )
    # Die Temperatur- und die Prognosestufe werden nicht gestapelt, sondern
    # begrenzt kombiniert: das STAERKERE Signal gewinnt. Stapeln ergab bis zu
    # x0.175 (Beispiel: leicht kalt und bewoelkt), wodurch auch die
    # Untergrenze griff und die eigentliche Temperaturinformation verloren ging.
    max_kombinationsfaktor: float = Field(
        default=0.5,
        description=("Begrenzt die gemeinsame Wirkung von Temperatur- und "
                     "Prognosestufe (Wert 0.5 = hoechstens die halbe Basis). "
                     "1 = volles Stapeln wie zuvor."),
    )

    @model_validator(mode="after")
    def _plausibel(self):
        if self.temperaturfuehler not in {"oben", "mitte", "unten"}:
            raise ValueError("adaptive_pv.temperaturfuehler ungueltig")
        if not (0.0 < self.base_threshold_watt <= 10000.0):
            raise ValueError("adaptive_pv.base_threshold_watt ausserhalb 0-10000 W")
        if not (self.t_aggressiv_kalt_c < self.t_normal_kalt_c < self.tmax_c):
            raise ValueError("adaptive_pv: t_aggressiv < t_normal < tmax erforderlich")
        if self.fc_schwelle_schlecht_wh > self.fc_schwelle_gut_wh:
            raise ValueError("adaptive_pv: fc_schwelle_schlecht muss <= fc_schwelle_gut sein")
        if not (0.0 <= self.sparen_hysterese_k < 10.0):
            raise ValueError("adaptive_pv.sparen_hysterese_k ausserhalb 0-10 K")
        if not (0.0 < self.einschalten_bis_c < self.tmax_c):
            raise ValueError(
                "adaptive_pv: einschalten_bis_c muss zwischen 0 und tmax_c liegen"
            )
        if not (0.0 <= self.min_start_watt <= 10000.0):
            raise ValueError("adaptive_pv.min_start_watt ausserhalb 0-10000 W")
        if not (0.0 <= self.max_start_watt <= 10000.0):
            raise ValueError("adaptive_pv.max_start_watt ausserhalb 0-10000 W")
        if (
            self.min_start_watt > 0.0
            and self.max_start_watt > 0.0
            and self.min_start_watt > self.max_start_watt
        ):
            raise ValueError("adaptive_pv: min_start_watt darf nicht groesser als max_start_watt sein")
        if not (0.0 < self.max_kombinationsfaktor <= 1.0):
            raise ValueError("adaptive_pv.max_kombinationsfaktor ausserhalb (0, 1]")
        return self


class CalcEtappeConfig(BaseModel):
    """Ein Etappenziel fuer die berechnete Startzeit (Nutzerentscheidung 05.11.2026).

    Warum Etappen statt eines einzigen Ziels: Der Speicher hat MEHRERE
    Bedarfszeitpunkte. Gemessen an 170 Zapfungen (01.10.-05.11.2026):
    Schwerpunkt 18-21 Uhr (116 Ereignisse), zweiter Schwerpunkt 13 Uhr
    (17 Ereignisse). Ein einzelnes Ziel (Abend) laesst den Mittag offen -
    bisher deckte das die zeitgesteuerte Mindesttemperatur ab, die aber
    ab 11 Uhr stumpf auf 42 C heizte, obwohl `mitte` um 13 Uhr ohnehin
    bei 46,9 C liegt (nur 5,7 % der Zeit unter 40 C).

    Die Heizzeit je Etappe wird per Vorwaertssimulation des kalibrierten
    Speichermodells bestimmt - nicht aus einer Rate, weil die Rate vom
    Schichtungsabstand abhaengt (siehe SpeicherParameter.gemessen_oktober_2026).
    """

    name: str = Field(default="Etappe", description="Anzeigename (z.B. 'Mittag')")
    ziel_uhr: Optional[float] = Field(
        default=None,
        description=(
            "Zielzeit als Stunde (0-23.99, z.B. 13.0). None = gelernte "
            "Zapfzeit (learned_target_hour) bzw. calculated_start.target_uhr."
        ),
    )
    solltemperatur_c: float = Field(
        default=42.0, description="Zieltemperatur am gewaehlten Fuehler (Grad C)"
    )
    temperaturfuehler: str = Field(
        default="unten", description="'unten', 'mitte' oder 'oben'"
    )
    # P1b (Befund 11.12.2026): Optional nutzbares Warmwasser-Volumen
    # (>= nutztemp_c, Boiler-Modell) als Etappenziel statt nur Fuehlerwert.
    # Grund: Am Abend war oben heiss, unten/mitte kalt (04.12. 19:00 Uhr:
    # oben 42,9 / mitte 17,1 / unten 16,6 C) - die Zapf-Garantie braucht
    # nutzbare ENERGIE ueber die Schichtung, nicht einen Einzelfuehler.
    # None = altes Fuehler-Ziel (solltemperatur_c am temperaturfuehler).
    nutzbares_volumen_l: Optional[float] = Field(
        default=None,
        description=(
            "Optionales Ziel: nutzbares Warmwasser >= nutztemp_c in "
            "Litern (Boiler-Modell). None = Fuehler-Ziel wie bisher."
        ),
    )
    puffer_h: float = Field(
        default=0.5,
        description="Sicherheitszuschlag auf die berechnete Heizzeit (h)",
    )
    netz_fallback_ab_uhr: Optional[int] = Field(
        default=None,
        description=(
            "Freigabestunde fuer den Netz-Fallback DIESER Etappe (0-23). "
            "None = globaler calculated_start.netz_fallback_ab_uhr."
        ),
    )

    @model_validator(mode="after")
    def _plausibel(self):
        if self.ziel_uhr is not None and not (0.0 <= self.ziel_uhr <= 23.99):
            raise ValueError("etappe: ziel_uhr ausserhalb 0-23.99")
        if not (20.0 <= self.solltemperatur_c <= 65.0):
            raise ValueError("etappe: solltemperatur_c ausserhalb 20-65 C")
        if self.temperaturfuehler not in ("unten", "mitte", "oben"):
            raise ValueError("etappe: temperaturfuehler muss unten/mitte/oben sein")
        if self.nutzbares_volumen_l is not None and not (
            0.0 <= self.nutzbares_volumen_l <= 1000.0
        ):
            raise ValueError("etappe: nutzbares_volumen_l ausserhalb 0-1000 l")
        if not (0.0 <= self.puffer_h <= 6.0):
            raise ValueError("etappe: puffer_h ausserhalb 0-6 h")
        if self.netz_fallback_ab_uhr is not None and not (
            0 <= int(self.netz_fallback_ab_uhr) <= 23
        ):
            raise ValueError("etappe: netz_fallback_ab_uhr ausserhalb 0-23")
        return self


class CalculatedStartConfig(BaseModel):
    """Startzeit-Regel: Berechnet optimalen Einschaltzeitpunkt fuer Zieltemperatur."""
    prioritaet: int = Field(default=82, description="Prioritaet")
    aktiv: bool = Field(default=True, description="Regel aktiv")
    solltemperatur_c: float = Field(default=42.0, description="Zieltemperatur (Grad C); PV-Regeln dürfen bis 48 Grad weiterheizen")
    target_uhr: int = Field(default=17, description="Zielzeit (Stunde) - typische Zapfzeit (Abend)")
    # Vorlauf vor der gelernten Zapfzeit (12.12.2026, Nutzerentscheid):
    # Die gelernte Abend-Zapfzeit ist der Zeitpunkt, zu dem die Zapfung
    # ERWARTET wird - der Speicher muss aber schon VORHER warm sein, weil
    # die echte Zapfung vom Mittelwert abweichen kann (Streuung, frueheres
    # Duschen) und die Heizzeit schaetzt. Deshalb gilt als wirksame
    # Zielzeit: gelernte Zapfzeit minus dieser Vorlauf (Default 1.0 h).
    # Die konfigurierte Etappen-Zielzeit (Abend 18:00 / Mittag 12:00)
    # bleibt der Rueckfall OHNE Abzug. 0 = Zielzeit = Zapfzeit (altes
    # Verhalten). Gilt symmetrisch fuer Abend- und Mittags-Zapfzeit.
    ziel_vorlauf_h: float = Field(
        default=1.0,
        description=(
            "Vorlauf (h) vor der gelernten Zapfzeit: wirksame CalcStart-"
            "Zielzeit = gelernte Zapfzeit - ziel_vorlauf_h. Gilt nur fuer "
            "die verlaesslich gelernte Abend- und Mittags-Zapfzeit "
            "(Qualitaets-Gate), nicht fuer die konfigurierte "
            "Rueckfall-Zielzeit. 0 = kein Abzug."
        ),
    )
    target_mittag_uhr: int = Field(default=12, description="Zielzeit (Stunde) - Mittags-Zapfzeit")
    heizrate_unten_c_h: float = Field(default=3.0, description="Geschaetzte Heizrate unten (Grad C/h)")
    heizrate_gesamt_c_h: float = Field(default=2.0, description="Geschaetzte Heizrate gesamt (Grad C/h)")
    tmax_c: float = Field(default=48.0, description="Maximale Temperatur (Grad C)")
    # Befund 15.10.2026: Um 18:37 meldete die Regel "ZU SPAET! Zeitablauf ->
    # EIN (Notfall)", obwohl oben 48,4 C und mitte 48,0 C auf Soll standen und
    # unten nur 0,44 K fehlten. Ein Notfall-Start bei Zeitablauf ist nur dann
    # berechtigt, wenn wirklich ein spuerbares Defizit vorliegt.
    notfall_mindestdefizit_k: float = Field(
        default=1.0,
        description=(
            "Kein Notfall-Start bei Zeitablauf, wenn oben UND mitte bereits "
            "auf Soll stehen und unten weniger als dieser Wert fehlt (K). "
            "0 = aus (alte Logik)."
        ),
    )

    # Energie-Quellen-Gate: Frueh startet CalcStart nur mit PV/Batterie.
    # Ohne Quelle wartet die Regel bis zum ERRECHNETEN Spaetest-Start
    # (Zielzeit minus berechnete Heizzeit minus spaetstart_puffer_h) - erst
    # dann darf auch Netzstrom die Zapf-Garantie retten.
    pv_einspeisung_min_watt: float = Field(
        default=50.0, description="Fruehstart ab dieser echten Netzeinspeisung (W)",
    )
    soc_min_prozent: float = Field(
        default=90.0, description="...oder Hausbatterie mindestens so voll (%)",
    )
    max_netzbezug_watt: float = Field(
        default=-50.0,
        description="Batterie-Quelle nur solange Einspeisung >= Wert (kein Netzkauf)",
    )
    batterie_entladung_min_watt: float = Field(
        default=50.0, description="Fruehstart mit Batterie erst ab dieser Entladung (W)",
    )
    netz_fallback_erlaubt: bool = Field(
        default=False, description="Spaetest-/Notfallstart im Zielbereich mit Netz erlauben",
    )
    netz_fallback_ab_uhr: int = Field(
        default=12, description="Netzfallback fruehestens ab dieser Stunde (0-23)",
    )
    notfall_unten_c: float = Field(
        default=32.0, description="Unter dieser Temperatur bleibt der Notfallstart mit Netz erlaubt (C)",
    )
    spaetstart_puffer_h: float = Field(
        default=0.5,
        description="Sicherheitszuschlag (h) auf die berechnete Heizzeit fuer den Spaetest-Start ohne Quelle",
    )
    # Der Schluesselname `mittagstief_*` ist historisch: gemeint ist das
    # MITTAGSSTROMTIEF, also die gelernten Stunden mit hohem HAUSVERBRAUCH
    # (Kochen) - nicht die Zapfungen. Umbenannt wurde nur die Anzeige; ein
    # neuer JSON-Schluessel wuerde die ausgelieferte Config brechen.
    mittagstief_schwelle_w: float = Field(
        default=800.0,
        description=(
            "Mittagsstromtief: Ab diesem HAUSVERBRAUCH (W) gilt eine Stunde "
            "als Verbrauchsspitze (z.B. Kochen) und zaehlt nur teilweise "
            "als Heizzeit. BUGFIX 21.10.2026: Das gelernte Profil "
            "misst jetzt den Hausverbrauch statt der Einspeisung - "
            "die Schwelle musste daher von 250 W (Einspeisung) auf "
            "einen Verbrauchswert angehoben werden."
        ),
    )
    mittagstief_relativ_faktor: float = Field(
        default=1.4,
        description=(
            "Mittagsstromtief: Eine Stunde ist nur dann ein Tief, wenn ihr "
            "Verbrauch auch ueber dem Median der Tagesstunden (6-22 Uhr) mal "
            "diesem Faktor liegt. Sonst gilt eine konstante Grundlast (z.B. "
            "1095 W) als Dauer-Tief, CalcStart rechnet den Aufschlag mehrfach "
            "und startet Stunden zu frueh aus dem Netz. 0 = nur absolute "
            "Schwelle (alte Logik)."
        ),
    )
    mittagstief_faktor: float = Field(
        default=0.75,
        description=(
            "Aufschlag je Mittagsstromtief-Stunde: Eine Tief-Stunde zaehlt "
            "nur zu diesem Anteil (0,75) als Heizzeit - der Start verfrueht "
            "sich entsprechend, damit die WP waehrend des Tiefs pausieren "
            "kann. Frueher hart 0.75 im Code (regel_helpers/"
            "regel_calculated_start). 0 = Tief ignorieren, 1 = voll zaehlen."
        ),
    )
    nutzung_fenster_h: float = Field(
        default=2.0,
        description=(
            "Wie lange (h) ein Zapfungs-Abfall den Start vorverlegt. Wird "
            "zusaetzlich begrenzt: sobald nach der Zapfung ein Heizzyklus "
            "lief, gilt der Verlust als ausgeglichen und faellt heraus."
        ),
    )
    netz_solltemperatur_c: float = Field(
        default=0.0,
        description=(
            "Reduzierter Sollwert fuer den Start MIT Netzstrom, wenn keine "
            "PV/Batterie verfuegbar ist (Nutzerwunsch 28.09.2026). 0 = "
            "deaktiviert (alte Logik: ohne Quelle wird gewartet). Beispiel 38: "
            "Ohne PV wird nur noch bis 38 C vorgeheizt statt bis 42 C - das "
            "spart Netzstrom und der Start wird spaeter, aber die Zapfgarantie "
            "faellt nicht aus."
        ),
    )
    netz_einschalten_ab_k: float = Field(
        default=1.0,
        description=(
            "Mindestdefizit zum Netz-Sollwert, bevor der Netz-Start ohne Quelle "
            "ueberhaupt sinnvoll ist. Verhindert, dass die WP fuer 0.5 K "
            " Netzstrom verbrennt."
        ),
    )
    # Prognose-Stufen fuer den Puffer-Faktor. Vorher standen 3000/1500/500
    # fest im Code von evaluate_calculated_start - eine Aenderung an
    # `forecast.fc_schwelle_hoch_wh` wirkte daher auf CalcStart NICHT
    # (nachgerechnet: Schwellwert auf 9999 gesetzt, CalcStart-Ergebnis
    # unveraendert). Drei Regel-Familien benutzten drei verschiedene
    # Schwellensaetze: Forecast 3000/800, AdaptivePV 4000/1000,
    # CalcStart 3000/1500/500.
    fc_schwelle_sehr_sonnig_wh: float = Field(
        default=3000.0,
        description=("Ab dieser Tagesprognose (Wh/qm) zaehlt CalcStart vollen "
                      "Puffer (Faktor 2.0) - an einem sehr sonnigen Tag ist "
                      "kein Grund zu hetzen."),
    )
    fc_schwelle_sonnig_wh: float = Field(
        default=1500.0,
        description=("Ab dieser Tagesprognose halber Puffer-Faktor (1.5)."),
    )
    fc_schwelle_bewoelkt_wh: float = Field(
        default=500.0,
        description=("Unter dieser Tagesprognose halbiert sich der Puffer "
                      "(0.5) - lieber frueher mit dem vorhandenen Solar."),
    )
    etappen: List[CalcEtappeConfig] = Field(
        default_factory=list,
        description=(
            "Etappenziele (Nutzerentscheidung 05.11.2026). LEER = altes "
            "Verhalten mit EINEM Ziel (solltemperatur_c/target_uhr). Ist die "
            "Liste gefuellt, rechnet die Regel fuer jede Etappe per "
            "Vorwaertssimulation die Heizzeit und entscheidet nach der "
            "DRINGENDSTEN (kleinster Restpuffer)."
        ),
    )


    @model_validator(mode="after")
    def _plausibel(self):
        """Zielzeit im gueltigen Bereich, Ziel unter Sicherheitslimit."""
        if not (0 <= self.target_uhr <= 23):
            raise ValueError("calculated_start: target_uhr ausserhalb 0-23")
        if not (20.0 <= self.solltemperatur_c <= 55.0):
            raise ValueError("calculated_start: solltemperatur_c ausserhalb 20-55 C")
        if self.tmax_c <= self.solltemperatur_c:
            raise ValueError("calculated_start: tmax_c muss ueber solltemperatur_c liegen")
        if not (0 <= self.netz_fallback_ab_uhr <= 23):
            raise ValueError("calculated_start: netz_fallback_ab_uhr ausserhalb 0-23")
        if not (0.0 <= self.nutzung_fenster_h <= 24.0):
            raise ValueError("calculated_start: nutzung_fenster_h ausserhalb 0-24 h")
        if not (0.0 <= self.ziel_vorlauf_h <= 6.0):
            raise ValueError("calculated_start: ziel_vorlauf_h ausserhalb 0-6 h")
        if not (-50.0 <= self.notfall_unten_c <= self.solltemperatur_c):
            raise ValueError("calculated_start: notfall_unten_c muss zwischen -50 und Ziel liegen")
        if not (0.0 <= self.netz_solltemperatur_c < self.solltemperatur_c):
            raise ValueError(
                "calculated_start: netz_solltemperatur_c muss 0 (aus) oder "
                "kleiner als solltemperatur_c sein"
            )
        if self.netz_einschalten_ab_k < 0:
            raise ValueError("calculated_start: netz_einschalten_ab_k nicht negativ")
        if self.notfall_mindestdefizit_k < 0:
            raise ValueError("calculated_start: notfall_mindestdefizit_k nicht negativ")
        if not (0.0 <= self.mittagstief_faktor <= 1.0):
            raise ValueError(
                "calculated_start: mittagstief_faktor muss zwischen 0 und 1 liegen")
        return self


class BademodusConfig(BaseModel):
    """Bademodus: Erhoeht die Zieltemperatur fuer heisses Brauchwasser."""
    solltemperatur_erhoehung_c: float = Field(default=3.0, description="Zieltemperatur-Erhoehung im Bademodus (K)")


class SommerModusConfig(BaseModel):
    """Sommer-Modus: Reduziert Zieltemperaturen bei mehrtaegiger guter PV-Prognose.

    Wenn fuer mehrere Tage hintereinander viel PV-Strom prognostiziert wird,
    macht es keinen Sinn, den Boiler jeden Tag auf 48°C aufzuheizen.
    Stattdessen werden die Solltemperaturen um temperatur_offset_c gesenkt,
    da ja jeden Tag genug PV-Strom zum Heizen zur Verfuegung steht.
    """
    aktiv: bool = Field(default=True, description="Sommer-Modus aktiv")
    mindest_prognose_wh: float = Field(default=2000.0, description="Mindest-Prognose pro Tag (Wh/qm)")
    benoetigte_tage: int = Field(default=3, description="Wieviele Tage hintereinander gut sein muessen")
    temperatur_offset_c: float = Field(default=-3.0, description="Temperatur-Offset (°C)")
    pv_ausschalt_offset_c: float = Field(
        default=-2.0,
        description="Zusaetzlicher Offset auf die PV-Ausschaltpunkte (Buffer nicht voll aufladen)",
    )
    pv_einschalt_offset_c: float = Field(
        default=-2.0,
        description="Offset auch auf die PV-Einschaltpunkte (synchron, z.B. 42->40C) "
                    "- verhindert schrumpfende Hysterese und Takten",
    )


class KomfortVerletzungConfig(BaseModel):
    """Automatische Komfort-Erkennung (Punkt B): Faellt der oberste Fuehler
    unter grenz_c (ausserhalb der Nachtsperre), zaehlt das als Komfort-
    Verletzung und laesst das Lernen sanft nachziehen."""
    aktiv: bool = Field(default=True, description="Wachter aktiv")
    grenz_c: float = Field(default=40.0, description="Darunter gilt Warmwasser als zu kalt (C)")
    max_pro_tag: int = Field(default=3, description="Max. gezaehlte Verletzungen pro Tag")

    @model_validator(mode="after")
    def _pruefe(self):
        if not (20.0 <= self.grenz_c <= 55.0):
            raise ValueError(f"komfort_verletzung.grenz_c={self.grenz_c} ausserhalb 20-55 C")
        if self.max_pro_tag < 1:
            raise ValueError("max_pro_tag muss >= 1 sein")
        return self


class TaktschutzConfig(BaseModel):
    """Adaptiver Taktschutz (Punkt D): Schaltet der Regelwechsel zu oft hin
    und her, wird die Mindestpause zwischen zwei Starts verlaengert."""
    aktiv: bool = Field(default=True, description="Taktschutz aktiv")
    max_wechsel_pro_stunde: int = Field(default=8, description="Ab so vielen Entscheidungswechseln/h greift die Ruhephase")
    dauer_minuten: int = Field(default=120, description="Dauer der Ruhephase ab Ausloesung (Minuten)")
    zusatz_pause_minuten: int = Field(default=15, description="Zusaetzliche Mindestpause waehrend der Ruhephase")

    @model_validator(mode="after")
    def _pruefe(self):
        if self.max_wechsel_pro_stunde < 2:
            raise ValueError("max_wechsel_pro_stunde muss >= 2 sein")
        if self.dauer_minuten < 5:
            raise ValueError("dauer_minuten muss >= 5 sein")
        if self.zusatz_pause_minuten < 0:
            raise ValueError("zusatz_pause_minuten darf nicht negativ sein")
        return self


class BoilerModellConfig(BaseModel):
    """Boiler-Fuellstandsmodell (Punkt A): Schaetzt aus den drei Fuehlern,
    wie viel nutzbares Warmwasser noch im Speicher ist."""
    # Volumen/Kaltwasser: zentrale Fallback-Defaults (constants.py).
    # Produktiv gilt der Wert aus wp_steuerung_parameter.json (300 l).
    volumen_l: float = Field(default=DEFAULT_SPEICHER_VOLUMEN_L, description="Boiler-Gesamtvolumen (Liter)")
    nutztemp_c: float = Field(default=40.0, description="Temperatur, ab der Wasser als 'warm' zaehlt (C)")
    kaltwasser_c: float = Field(default=DEFAULT_KALTWASSER_C, description="Frischwasser-/Kaltwassertemperatur (C)")

    @model_validator(mode="after")
    def _pruefe(self):
        if not (20.0 <= self.volumen_l <= 1000.0):
            raise ValueError(f"boiler_modell.volumen_l={self.volumen_l} ausserhalb 20-1000 l")
        if not (30.0 <= self.nutztemp_c <= 60.0):
            raise ValueError(f"nutztemp_c={self.nutztemp_c} ausserhalb 30-60 C")
        if not (0.0 <= self.kaltwasser_c <= 25.0):
            raise ValueError(f"kaltwasser_c={self.kaltwasser_c} ausserhalb 0-25 C")
        if self.kaltwasser_c >= self.nutztemp_c:
            raise ValueError("kaltwasser_c muss unter nutztemp_c liegen")
        return self


class LegionellenConfig(BaseModel):
    """Legionellenprophylaxe: Einmal pro Woche Boiler auf 60°C aufheizen.

    Bevorzugt Freitag; falls PV-Prognose am Samstag/Sonntag besser,
    werden diese Tage gewählt. Spätestens Sonntag muss aufgeheizt sein.
    Während der Prophylaxe wird max_temp_c auf legionellen_max_temp_c erhöht.
    """
    aktiv: bool = Field(default=True, description="Legionellenprophylaxe aktiv")
    prioritaet: int = Field(default=90, description="Priorität (zwischen Wochenende=100 und Einspeisung=83)")
    target_temp_c: float = Field(default=60.0, description="Zieltemperatur für die Prophylaxe (°C)")
    legionellen_max_temp_c: float = Field(default=65.0, description="Temporäres max_temp_c während der Prophylaxe (°C)")
    bevorzugter_tag: int = Field(default=4, description="Bevorzugter Wochentag (0=Montag..6=Sonntag, 4=Freitag)")
    letzter_tag: int = Field(default=6, description="Spätester Tag für die Prophylaxe (6=Sonntag)")
    start_uhr: int = Field(default=8, description="Früheste Startstunde am Tag")
    spaeteste_start_uhr: int = Field(default=12, description="Späteste Startstunde (muss bis dahin begonnen haben)")
    max_duration_hours: int = Field(
        default=24,
        description=(
            "Maximale Laufzeit der Legionellenfahrt (Stunden); 0 hebt das "
            "Zeitlimit auf (nur die Sicherheitsgrenzen bleiben wirksam)"
        ),
    )
    erforderliche_wh_qm: float = Field(default=800.0, description="Mindest-PV-Prognose Wh/qm für den bevorzugten Tag")
    mindest_prognose_wh_qm: float = Field(default=800.0, description="Mindestprognose für einen planbaren Legionellen-Tag (Wh/qm)")
    tagwechsel_ab_diff_wh_qm: float = Field(default=300.0, description="Mindestvorsprung eines alternativen PV-Tages (Wh/qm)")
    pv_prognose_schwelle_gut: float = Field(default=2000.0, description="PV-Prognose >= diesem Wert gilt als 'guter PV-Tag' (Wh/qm)")
    # NUTZERANFORDERUNG (25.10.2026): Ein einmaliges Erreichen von 60 C unten
    # plus eine Halteprobe von mindestens 55 C ueber 10 min reicht. Vorher
    # wurde die Zieltemperatur 30 min lang GEHALTEN und dabei weitergeheizt
    # (bis 65 C). Jetzt stoppt das Heizen beim Erreichen der Zieltemperatur;
    # die Probe prueft nur noch, dass der Speicher die Mindesttemperatur
    # 10 min lang haelt.
    probezeit_minuten: int = Field(
        default=10,
        description=(
            "Haltezeit der Legionellen-Halteprobe nach einmaligem Erreichen "
            "der Zieltemperatur. Waehrend der Probe wird NICHT weitergeheizt."
        ),
    )
    probezeit_min_temp_c: float = Field(
        default=55.0,
        description=(
            "Mindesttemperatur unten, die waehrend der Halteprobe gehalten "
            "werden muss (C). Faellt sie darunter, wird erneut auf die "
            "Zieltemperatur geheizt."
        ),
    )
    pv_start_min_watt: float = Field(default=500.0, description="Mindest-PV-Leistung für Start der Legionellenfahrt (W)")
    batterie_start_min_watt: float = Field(default=50.0, description="Mindest-Batterieleistung für Start der Legionellenfahrt (W)")
    batterie_start_min_soc_prozent: float = Field(default=90.0, description="Mindest-SOC für Batterie-Start der Legionellenfahrt (%)")
    max_netzbezug_watt: float = Field(default=-50.0, description="PV/Batterie gelten nur ohne relevanten Netzkauf (W)")
    # Hygiene-Frist: So viele Tage darf die Prophylaxe maximal auf eine
    # PV-taugliche Gelegenheit warten. Danach wird sie auch ohne erneuerbare
    # Quelle mit Netzstrom durchgefuehrt - in PV-armen Winterwochen wuerde
    # sie sonst vollstaendig ausfallen und 60 C werden nie erreicht.
    max_tage_ohne_lauf: int = Field(
        default=14,
        description=(
            "Hygiene-Frist in Tagen: nach so vielen Tagen ohne erfolgreichen "
            "Lauf wird die Prophylaxe auch ohne PV/Batterie gestartet. "
            "0 = unbegrenzt warten (altes Verhalten)."
        ),
    )
    # Nachtsperren-Fertigstellung nur fuer Netzstart (12.12.2026):
    # Mit PV/Batterie wird auch dann gestartet, wenn 60 C + Halteprobe
    # voraussichtlich erst nach der Sperre erreicht werden - die Fahrt
    # wird an der Sperre als Nachversuch vorgemerkt und morgen
    # fortgesetzt. Nur der reine Netz-/Hygiene-Notfallstart wird bei
    # sicherer Sperr-Ueberschreitung auf den naechsten Tag verschoben
    # (kein sinnloser Netz-Kurzstart vor 19 Uhr). False = Gate aus.
    netz_start_nur_vor_sperre: bool = Field(
        default=True,
        description=(
            "True: Reiner Netzstart (Hygiene-Notfall) nur, wenn Ziel + "
            "Halteprobe voraussichtlich vor der Nachtsperre fertig "
            "werden. PV-/Batteriestarts sind davon ausgenommen."
        ),
    )
    fertigmeldung_rate_c_h: float = Field(
        default=0.0,
        description=(
            "Heizrate unten (C/h) fuer die Sperren-Fertigstellungs-"
            "prognose. 0 = gelernte Rate (RuleContext), Fallback 2.0."
        ),
    )


    @model_validator(mode="after")
    def _pruefe_legionellen(self):
        if not (0 <= self.bevorzugter_tag <= 6):
            raise ValueError(f"bevorzugter_tag muss zwischen 0 (Mo) und 6 (So) sein, nicht {self.bevorzugter_tag}")
        if not (0 <= self.letzter_tag <= 6):
            raise ValueError(f"letzter_tag muss zwischen 0 (Mo) und 6 (So) sein, nicht {self.letzter_tag}")
        if self.bevorzugter_tag > self.letzter_tag:
            raise ValueError(f"bevorzugter_tag ({self.bevorzugter_tag}) muss <= letzter_tag ({self.letzter_tag}) sein")
        if not (40.0 <= self.target_temp_c <= 80.0):
            raise ValueError(f"target_temp_c={self.target_temp_c} ausserhalb 40-80 C")
        if self.legionellen_max_temp_c <= self.target_temp_c:
            raise ValueError("legionellen_max_temp_c muss > target_temp_c sein")
        if not (0 <= self.start_uhr <= 23):
            raise ValueError(f"start_uhr={self.start_uhr} ausserhalb 0-23")
        if self.mindest_prognose_wh_qm > self.pv_prognose_schwelle_gut:
            raise ValueError("mindest_prognose_wh_qm darf nicht groesser als die Gut-Schwelle sein")
        if self.erforderliche_wh_qm > self.pv_prognose_schwelle_gut:
            raise ValueError("erforderliche_wh_qm darf nicht groesser als die Gut-Schwelle sein")
        # Nutzeranforderung 16.10.2026: Das 8-h-Limit brach eine Fahrt bei
        # unten 55,9 C (Ziel 60 C) ab, die kurz vor dem Ziel stand (4 C/h,
        # Start bei 23,6 C). Das Limit ist der reine Notausstieg gegen einen
        # endlos laufenden Lauf - die Sicherheitsgrenzen (Boiler-Max 65 C,
        # Ueberhitzungsschutz) sind davon unabhaengig. Deshalb darf es deutlich
        # weiter sein und per 0 ganz entfallen.
        if not (0 <= self.max_duration_hours <= 48):
            raise ValueError(
                f"max_duration_hours={self.max_duration_hours} ausserhalb 0-48 "
                "(0 = kein Zeitlimit)"
            )
        if not (0 <= self.probezeit_minuten <= 240):
            raise ValueError("probezeit_minuten muss zwischen 0 und 240 liegen")
        if not (40.0 <= self.probezeit_min_temp_c < self.target_temp_c):
            raise ValueError(
                "probezeit_min_temp_c muss zwischen 40 C und der "
                f"Zieltemperatur ({self.target_temp_c} C) liegen, nicht "
                f"{self.probezeit_min_temp_c}"
            )
        if not (0 <= self.erforderliche_wh_qm <= 20000):
            raise ValueError("erforderliche_wh_qm ausserhalb 0-20000 Wh/qm")
        if not (0 <= self.mindest_prognose_wh_qm <= 20000):
            raise ValueError("mindest_prognose_wh_qm ausserhalb 0-20000 Wh/qm")
        if not (0 <= self.pv_prognose_schwelle_gut <= 20000):
            raise ValueError("pv_prognose_schwelle_gut ausserhalb 0-20000 Wh/qm")
        if not (0 <= self.tagwechsel_ab_diff_wh_qm <= 20000):
            raise ValueError("tagwechsel_ab_diff_wh_qm ausserhalb 0-20000 Wh/qm")
        if self.pv_start_min_watt < 0 or self.batterie_start_min_watt < 0:
            raise ValueError("Startleistungen fuer PV/Batterie duerfen nicht negativ sein")
        if not (0 <= self.batterie_start_min_soc_prozent <= 100):
            raise ValueError("batterie_start_min_soc_prozent ausserhalb 0-100")
        if not (self.max_netzbezug_watt <= 0):
            raise ValueError("max_netzbezug_watt muss <= 0 sein")
        if not (self.start_uhr <= self.spaeteste_start_uhr <= 23):
            raise ValueError("spaeteste_start_uhr muss zwischen start_uhr und 23 liegen")
        if not (0 <= self.max_tage_ohne_lauf <= 90):
            raise ValueError("max_tage_ohne_lauf ausserhalb 0-90 Tagen")
        return self


class KpiConfig(BaseModel):
    """Konfiguration fuer die Energiebilanz-Anzeige (Webapp-Karte 'Ernte')."""
    strompreis_eur_kwh: float = Field(default=0.35, description="Netzstrompreis (EUR/kWh)")
    wp_leistung_watt_fallback: float = Field(default=600.0, description="Fallback-WP-Leistung")


class WPSteuerungConfig(BaseModel):
    """Gesamtkonfiguration der Pareto-optimierten WP-Steuerung."""
    beschreibung: str = Field(default="WP Steuerung")
    wp: WPConfig = Field(default_factory=WPConfig)
    zyklus: ZyklusConfig = Field(default_factory=ZyklusConfig)
    sicherheit: SicherheitConfig = Field(default_factory=SicherheitConfig)
    notfallschutz: NotfallschutzConfig = Field(default_factory=NotfallschutzConfig)
    wochenende: WochenendeConfig = Field(default_factory=WochenendeConfig)
    pv_regeln: List[PVRegel] = Field(default_factory=list)
    komfort: KomfortConfig = Field(default_factory=KomfortConfig)
    zeitfenster: ZeitfensterConfig = Field(default_factory=ZeitfensterConfig)
    abweichung: AbweichungConfig = Field(default_factory=AbweichungConfig)
    forecast: ForecastConfig = Field(default_factory=ForecastConfig)
    adaptive_pv: AdaptivePVConfig = Field(default_factory=AdaptivePVConfig)
    calculated_start: CalculatedStartConfig = Field(default_factory=CalculatedStartConfig)
    sommer_modus: SommerModusConfig = Field(default_factory=SommerModusConfig)
    bademodus: BademodusConfig = Field(default_factory=BademodusConfig)
    mindest_temp: MindestTempConfig = Field(default_factory=MindestTempConfig)
    batterie: BatterieConfig = Field(default_factory=BatterieConfig)
    einspeisung: EinspeisungConfig = Field(default_factory=EinspeisungConfig)
    # Nutzerwunsch 10.11.2026: Eigenverbrauch - heizt ab 500 W Einspeisung,
    # unabhaengig von den Zapf-Etappen (CalcStart).
    pv_ueberschuss: PVUeberschussConfig = Field(
        default_factory=PVUeberschussConfig
    )
    legionellen: LegionellenConfig = Field(default_factory=LegionellenConfig)


    kpi: KpiConfig = Field(default_factory=KpiConfig)
    komfort_verletzung: KomfortVerletzungConfig = Field(default_factory=KomfortVerletzungConfig)
    taktschutz: TaktschutzConfig = Field(default_factory=TaktschutzConfig)
    boiler_modell: BoilerModellConfig = Field(default_factory=BoilerModellConfig)

    @model_validator(mode="after")
    def _pruefe_globale_kaskade(self):
        # Mehrere Regeln teilen sich gewollt Prioritaeten; geprueft wird daher
        # die Sicherheitsreihenfolge, nicht globale Eindeutigkeit.
        kaskade = [
            ("Notfallschutz", self.notfallschutz.prioritaet),
            ("Wochenende", self.wochenende.prioritaet),
            ("Legionellen", self.legionellen.prioritaet),
            ("Einspeisung", self.einspeisung.prioritaet),
            ("CalcStart", self.calculated_start.prioritaet),
            ("AdaptivePV", self.adaptive_pv.prioritaet),
            ("Batterie", self.batterie.prioritaet),
            ("MinTemp", self.mindest_temp.prioritaet),
            ("Komfort", self.komfort.prioritaet),
            ("Forecast", self.forecast.prioritaet),
            ("Zeitfenster", self.zeitfenster.prioritaet),
            ("Abweichung", self.abweichung.prioritaet),
        ]
        for (links_name, links_prio), (rechts_name, rechts_prio) in zip(
                kaskade, kaskade[1:], strict=False):
            if links_prio <= rechts_prio:
                raise ValueError(
                    f"Prioritaet {links_name}={links_prio} muss groesser als "
                    f"{rechts_name}={rechts_prio} sein"
                )

        # BUGFIX (11.11.2026): PV_Ueberschuss und die PV_*-Regeln standen
        # NICHT in der Kaskade - ihre Prioritaet war damit ungeprueft.
        # Nachgewiesen: PV_Ueberschuss=200 wurde akzeptiert, obwohl der
        # Notfallschutz (110) dann nicht mehr gewinnen kann. Der Schutzleiter
        # waere durch einen Tippfehler in der JSON-Config aushebbar gewesen.
        #
        # Bewusst KEINE feste Position in der Kaskade: laut Dokumentation darf
        # PV_Ueberschuss ueber CalcStart (82) gesetzt werden, wenn der
        # Ueberschuss Vorrang vor dem Zeitplan haben soll. Geprueft wird
        # deshalb nur die Sicherheitsinvariante - keine Regel darf den
        # Notfallschutz erreichen.
        notfall_prio = self.notfallschutz.prioritaet
        ausserhalb_der_kaskade = [
            ("PV_Ueberschuss", self.pv_ueberschuss.prioritaet),
        ]
        for index, regel in enumerate(self.pv_regeln):
            name = f"pv_regeln[{index}]"
            if getattr(regel, "name", ""):
                name += f" ({regel.name})"
            ausserhalb_der_kaskade.append((name, regel.prioritaet))

        for name, prio in ausserhalb_der_kaskade:
            if prio < 1:
                raise ValueError(f"Prioritaet {name}={prio} muss mindestens 1 sein")
            if prio >= notfall_prio:
                raise ValueError(
                    f"Prioritaet {name}={prio} muss kleiner als der "
                    f"Notfallschutz ({notfall_prio}) sein - sonst kann die "
                    f"Regel den Schutzleiter ueberstimmen"
                )

        if not self.zyklus.mindestpausenzeit_minuten >= 5:
            raise ValueError("Mindestpause muss mindestens 5 Minuten betragen")
        if self.sicherheit.nachtsperre_start == self.sicherheit.nachtsperre_ende:
            raise ValueError("Nachtsperre Start und Ende duerfen nicht identisch sein")
        return self


class WPSteuerungConfigManager:
    """Lädt und verwaltet die JSON-Konfiguration."""

    def __init__(self, config_path: str = "wp_steuerung_parameter.json"):
            # Pfad relativ zum Verzeichnis dieser Datei (json_config.py) aufloesen
            # So wird die Config immer gefunden, egal aus welchem Ordner der Prozess startet
            _script_dir = os.path.dirname(os.path.abspath(__file__))
            self.config_path = os.path.join(_script_dir, config_path)
            self.config: WPSteuerungConfig = WPSteuerungConfig()
            self._last_mtime: Optional[float] = None

    def load_config(self) -> bool:
        """
        Lädt die JSON-Konfiguration.
        Gibt True zurück, wenn sich die Config geändert hat.
        """
        try:
            if not os.path.exists(self.config_path):
                logging.warning(f"JSON-Config '{self.config_path}' nicht gefunden. Verwende Defaults.")
                return False

            current_mtime = os.path.getmtime(self.config_path)
            if current_mtime == self._last_mtime:
                return False  # Keine Änderung

            with open(self.config_path, 'r', encoding='utf-8') as f:
                raw = json.load(f)

            self.config = WPSteuerungConfig(**raw)
            self._last_mtime = current_mtime
            logging.info(f"JSON-Config '{self.config_path}' geladen: {self.config.beschreibung}")
            return True

        except json.JSONDecodeError as e:
            logging.error(f"JSON-Syntaxfehler in '{self.config_path}': {e}")
            return False
        except Exception as e:
            logging.error(f"Fehler beim Laden der JSON-Config: {e}")
            return False

    def get(self) -> WPSteuerungConfig:
        """Gibt die aktuelle Konfiguration zurück."""
        return self.config

    def has_changed(self) -> bool:
        """Prüft, ob sich die Datei seit dem letzten Laden geändert hat."""
        if not os.path.exists(self.config_path):
            return False
        current_mtime = os.path.getmtime(self.config_path)
        return current_mtime != self._last_mtime

    def reload_if_changed(self) -> bool:
        """Lädt die Config neu, wenn sich die Datei geändert hat."""
        if self.has_changed():
            return self.load_config()
        return False
